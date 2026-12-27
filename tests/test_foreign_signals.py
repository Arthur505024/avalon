"""A test never signals a process it did not start (tests/_util.py), and made-up process numbers are ones no system gives out.
12-25: three CI runs ended with exit code 137 because 4000 + n was a real number there: the parent of the suite itself."""
import _util
import ast, glob, os, re, signal, subprocess, sys, unittest, unittest.mock

import quest_runner as qr

IN_TEXT = re.compile(r"""\b\w*(?:pid|pgid|ppid|sid)s?\\?['"]?\]?\s*[=:]\s*[\[({]?\s*(\d[\d_]*)\b(?!\s*<<)|/proc/(\d+)|\{d\}/(\d+)\.json""")
NAME = re.compile(r'(?:^|_)(?:pid|pgid|ppid|sid)s?$')
CALL = re.compile(r'^(?:FakeProc|_?kill|killpg|_sweep|_session_tree|_group_pids|_group_alive)$')


def _name(n):
    n = n.slice if isinstance(n, ast.Subscript) else n
    return str(getattr(n, 'id', None) or getattr(n, 'attr', None) or getattr(n, 'value', ''))


def made_up(source):
    """[(line, number)] of process numbers written by hand that a system can give out: 2 up to NO_PID - 1. Sums on top of NO_PID are fine."""
    hit = {(i, int(n)) for i, line in enumerate(source.splitlines(), 1) for m in IN_TEXT.finditer(line) for n in m.groups() if n}
    for n in ast.walk(ast.parse(source)):
        values = []
        if isinstance(n, ast.Dict):
            values = [v for k, v in zip(n.keys, n.values) if k and NAME.search(_name(k))]
        elif isinstance(n, ast.Call):
            values = [k.value for k in n.keywords if NAME.search(k.arg or '')] + (n.args[:1] if CALL.search(_name(n.func)) else [])
        elif isinstance(n, ast.Assign):
            values = [n.value] if any(NAME.search(_name(t)) for t in n.targets) else []
        for v in values:
            if isinstance(v, (ast.Constant, ast.BinOp, ast.List, ast.Tuple)) and 'NO_PID' not in ast.dump(v) and '<<' not in ast.unparse(v):
                hit |= {(v.lineno, c.value) for c in ast.walk(v) if isinstance(c, ast.Constant) and type(c.value) is int}
    return sorted(h for h in hit if 1 < h[1] < _util.NO_PID)


class ForeignSignals(unittest.TestCase):
    def test_own_children_groups_and_orphans_can_be_stopped(self):
        p = subprocess.Popen(['sleep', '60'], start_new_session=True)
        self.addCleanup(p.wait)
        os.killpg(p.pid, signal.SIGKILL)
        self.assertEqual(p.wait(10), -signal.SIGKILL)
        out = subprocess.run(['bash', '-c', 'setsid sleep 60 >/dev/null 2>&1 & echo $!'], capture_output=True, text=True, timeout=10)
        os.kill(int(out.stdout), signal.SIGKILL)            # its parent is gone: an orphan of this test

    def test_a_dead_orphan_nobody_collected_is_not_a_stranger(self):
        """The runner sweeps a list of numbers it noted earlier; one of them may have died a moment ago."""
        p = subprocess.Popen(['true'])
        self.addCleanup(p.wait)
        os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)         # dead, still listed
        self.assertTrue(_util._marked(p.pid))

    def test_a_process_above_or_beside_the_test_is_refused_and_lives(self):
        """An inner test process tries to kill its parent, its sibling, and the group of both. All of them are ours, so nothing else is at risk."""
        inner = ('import sys; sys.path.insert(0, sys.argv[1]); import _util, os, signal\n'
                 'for f, n in ((os.kill, os.getppid()), (os.kill, int(sys.argv[2])), (os.killpg, os.getpgrp()), (os.kill, os.getpid())):\n'
                 '    try: f(n, signal.SIGKILL); print("sent")\n'
                 '    except _util.ForeignSignal as e: print("refused", f.__name__) if f"os.{f.__name__}({n}, SIGKILL) would hit process " in str(e) else print(e)\n'
                 'os.kill(os.getppid(), 0); print("asked")\n')
        sh = 'sleep 60 & s=$!; "$0" -c "$1" "$2" $s; kill -0 $s && echo sibling lives; kill -9 $s'
        out = subprocess.run(['bash', '-c', sh, sys.executable, inner, os.path.join(_util.CORE, 'tests')], capture_output=True, text=True,
                             start_new_session=True, timeout=60)
        self.assertEqual(out.stdout.split('\n')[:6], ['refused kill', 'refused kill', 'refused killpg', 'refused kill', 'asked', 'sibling lives'], out.stderr)

    def test_a_younger_stranger_is_refused_too(self):
        """Started after the inner test process, by somebody else: its line also ends at an ancestor, like an orphan's, but it has no mark."""
        inner = ('import sys; sys.path.insert(0, sys.argv[1]); import _util, os, signal\nprint("up", flush=True); n = int(input())\n'
                 'try: os.kill(n, signal.SIGKILL); print("sent")\nexcept _util.ForeignSignal: print("refused")\n')
        p = subprocess.Popen([sys.executable, '-c', inner, os.path.join(_util.CORE, 'tests')], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.assertEqual(p.stdout.readline(), 'up\n')
        stranger = subprocess.Popen(['sleep', '60'])
        self.addCleanup(stranger.wait)
        self.addCleanup(stranger.kill)
        self.assertEqual(p.communicate(f'{stranger.pid}\n', timeout=60)[0], 'refused\n')
        self.assertIsNone(stranger.poll())

    def test_everything_and_the_own_group_are_refused(self):
        with unittest.mock.patch.object(signal, 'SIGKILL', signal.SIGURG):        # harmless should the guard ever fail
            for call, n in ((os.kill, -1), (os.kill, 0), (os.killpg, 0), (os.killpg, 1), (os.killpg, os.getpgrp())):
                with self.subTest(call=call.__name__, n=n), self.assertRaises(_util.ForeignSignal):
                    call(n, signal.SIGKILL)

    def test_the_sweep_of_a_finished_step_names_the_test_instead_of_killing_the_suite(self):
        """The code path of 12-25: the runner sweeps what a finished test step left behind, and the step's made-up number is our parent."""
        inner = ('import sys; sys.path.insert(0, sys.argv[1]); import _util, os\nfrom steps import procs\n'
                 'try: procs._sweep(os.getppid()); print("swept")\nexcept _util.ForeignSignal: print("refused")\n')
        sh = 'sleep 60 & s=$!; "$0" -c "$1" "$2"; kill -0 $s && echo sibling lives; kill -9 $s; :'
        out = subprocess.run(['bash', '-c', sh, sys.executable, inner, os.path.join(_util.CORE, 'tests')], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.stdout.split('\n')[:2], ['refused', 'sibling lives'], out.stderr)

    def test_made_up_numbers_belong_to_nobody(self):
        self.assertFalse(os.path.exists(f'/proc/{_util.NO_PID + 1}'))
        with self.assertRaises(ProcessLookupError):
            os.kill(_util.NO_PID + 1, signal.SIGKILL)
        self.assertEqual(qr._session_tree(_util.NO_PID + 1), [])
        bad = []
        for folder in ('tests', 'orchestration/tests'):
            for path in sorted(glob.glob(os.path.join(_util.CORE, folder, '*.py'))):
                with open(path, encoding='utf-8') as f:
                    bad += [f'{os.path.relpath(path, _util.CORE)}:{i}: {n}' for i, n in made_up(f.read())]
        self.assertEqual(bad, [], 'a made-up process number is _util.NO_PID + n:\n' + '\n'.join(bad))

    def test_a_new_made_up_number_is_found(self):
        n = 4000 + 242
        for text in (f'st.update(pid={n})', f"st = {{'pid': {n}}}", f"st['pid'] = {n}", f'return FakeProc({n} + len(x))', f'mock.Mock(pid=len(x) + {n})',
                     f'os.killpg({n}, 9)', f'child_pid = {n}', f'pids = [1, {n}]', f"open('/proc/{n}/stat')", f"x = 'pid={n}'"):
            self.assertEqual(made_up(text), [(1, n)], text)
        for text in ('st.update(pid=1)', f'st.update(pid=_util.NO_PID + {n})', 'st.update(pid=1 << 30)', 'os.killpg(p.pid, 9)', 'pid = None'):
            self.assertEqual(made_up(text), [], text)


if __name__ == '__main__':
    unittest.main()
