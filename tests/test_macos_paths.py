"""An imitated Mac: no /proc, no timeout(1), no bwrap, BSD date / stat / sed. Install, `avalon setup`'s quota reading and scheduler ticks
run for real in it: a read-only card starts, a write card is refused with the sandbox reason. Where Python also says it is a Mac, Claude's
cards need the token file and a sandbox that holds. Plus the start rules without PSI, and
the same decisions as before with it. A job that outlives a tick is left alone, or stopped at its time limit."""
import _util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import demo
import messages
import public_export
import scheduler
from rules import evaluate, start
from steps import procs
from test_first_quest import CLAUDE, ENFORCE
import test_mac_sandbox
from test_public_boot import GUARD

LIMIT_S = 60
REPORT = "'REPORT_BEGIN' + chr(10) + 'It says hello.' + chr(10) + 'REPORT_END'"
HOLD = '''if answer is None:
    while os.path.exists(os.environ['FAKE_HOLD']): time.sleep(0.02)'''
TOOLS = 'sh bash git python3 cat cp mv rm mkdir mktemp chmod dirname basename ln ls readlink id tr head tail cmp env grep nice sleep'
# the host's /proc is mounted elsewhere for this stand-in only; it knows the one form that both systems accept
PS = '''#!/usr/bin/env python3
import os, sys
if sys.argv[1:] != ['-axo', 'pid=,ppid=,pgid=,stat=']: sys.exit('ps: illegal option')
for p in filter(str.isdigit, os.listdir('PROCFS')):
    try: f = open(f'PROCFS/{p}/stat').read().rsplit(')', 1)[1].split()
    except OSError: continue
    print(p, f[1], f[2], f[0] + 's')
'''
BSD = {     # the GNU forms fail the way they do on a Mac
    'uname': 'echo Darwin', 'launchctl': '[ "$1" != print ]',
    'date': 'case "$*" in *-d*|*%N*|*--*) echo "date: illegal option" >&2; exit 1 ;; esac; exec /usr/bin/date "$@"',
    'stat': 'case "$1" in -f) exec /usr/bin/stat -c %s "$3" ;; esac; echo "stat: illegal option" >&2; exit 1',
    'sed': 'case "$1" in -i|-r|-z|--*) echo "sed: illegal option" >&2; exit 1 ;; esac; exec /usr/bin/sed "$@"'}
CARD = {'status': 'todo', 'added': demo.NOW, 'project': 'avalon-sample', 'priority': 'P1', 'grade': 'simple', 'origin': 'test',
        'note': 'Read README.md.', 'contract': {'allowed_paths': ['README.md'], 'done_when': 'it is done', 'verify': 'read it'},
        'brief': {'what': 'Read the introduction.', 'why': 'A first card.', 'steps': ['Read.', 'Write.', 'Report.'],
                  'see': ['A short answer.'], 'scope': 'Only the introduction.'}}


def box(tmp):
    """bwrap arguments: this host's programs and `tmp`, and neither /proc nor a sandbox program."""
    out = ['--ro-bind', '/usr', '/usr', '--ro-bind', '/etc', '/etc', '--dev', '/dev', '--unshare-net', '--bind', tmp, tmp,
           '--ro-bind', '/proc', f'{tmp}/procfs']
    for d in ('bin', 'sbin', 'lib', 'lib64'):
        if os.path.islink(f'/{d}'):
            out += ['--symlink', f'usr/{d}', f'/{d}']
        elif os.path.isdir(f'/{d}'):
            out += ['--ro-bind', f'/{d}', f'/{d}']
    if os.path.exists('/usr/bin/bwrap'):
        out += ['--ro-bind', '/dev/null', '/usr/bin/bwrap']
    if os.path.isdir('/usr/local/libexec'):
        out += ['--tmpfs', '/usr/local/libexec']
    return [shutil.which('bwrap') or 'bwrap', *out]


def box_works():
    try:
        return subprocess.run([*box(tempfile.gettempdir()), 'sh', '-c', '[ ! -e /proc ]'], capture_output=True, timeout=20).returncode == 0
    except OSError:
        return False


@unittest.skipUnless(box_works(), 'bwrap cannot hide /proc here')
class ImitatedMac(unittest.TestCase):
    def setUp(self):
        self.tmp = t = os.path.realpath(tempfile.mkdtemp(prefix='avalon-mac-'))
        self.addCleanup(shutil.rmtree, t, True)
        home, self.root, source = f'{t}/home', f'{t}/R&D/avalon', f'{t}/source'
        self.core, self.state, self.calls = f'{self.root}/core', f'{self.root}/state', f'{t}/calls'
        os.makedirs(f'{t}/bin')
        for name in TOOLS.split():
            os.symlink(shutil.which(name, path='/usr/bin:/bin') or self.fail(name), f'{t}/bin/{name}')
        for name, body in BSD.items():
            self.write(f'{t}/bin/{name}', f'#!/bin/sh\n{body}\n', 0o755)
        self.write(f'{t}/bin/ps', PS.replace('PROCFS', f'{t}/procfs'), 0o755)
        guard = "if os.path.basename(os.path.dirname(os.getcwd())) != 'worktrees':"      # a report reads the project folder itself
        self.assertIn(guard, CLAUDE)
        self.write(f'{home}/.local/bin/claude', CLAUDE.replace(guard, guard.replace('if ', "if 'plan' not in args and ")).replace("'VERDICT: ACCEPT'", REPORT)
                   .replace('if answer is None:', HOLD, 1), 0o755)
        self.write(f'{t}/guard/sitecustomize.py', GUARD)
        reset = lambda h: time.strftime('%b %d, %I:%M%p (UTC)', time.gmtime(demo.NOW + h * 3600))     # noqa: E731
        self.env = {'PATH': f'{home}/.local/bin:{t}/bin', 'HOME': home, 'TMPDIR': t, 'LANG': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1',
                    'PYTHONPATH': f'{t}/guard', 'BOOT_BAD': f'{t}/none', 'BOOT_LOG': f'{t}/refused', 'BOOT_NOW': str(demo.NOW),
                    'FAKE_CALLS': self.calls, 'FAKE_LINE': 'x', 'FAKE_HOLD': f'{t}/hold',
                    'FAKE_USAGE': f'Current session: 10% used · resets {reset(3)}\nCurrent week (all models): 10% used · resets {reset(72)}'}
        for rel, (_, data) in public_export.worktree_tree(_util.CORE).items():
            if rel == 'orchestration/scheduler.json':       # a busy test host must not block the start
                data = json.dumps(dict(json.loads(data), load_per_cpu_max=1000)).encode()
            self.write(f'{source}/{rel}', data, 0o755 if os.access(f'{_util.CORE}/{rel}', os.X_OK) else 0o644)
        git = ['git', '-C', source, '-c', 'user.name=t', '-c', 'user.email=t@localhost']
        for cmd in (['git', 'init', '-q', '-b', 'main', source], [*git, 'add', '-A', '-f'], [*git, 'commit', '-q', '-m', 'x']):
            subprocess.run(cmd, check=True, timeout=LIMIT_S)
        self.run_ok('sh', 'install.sh', '--dir', self.root, '--repo', source, '--no-services', cwd=source)
        self.run_ok('python3', '-c', ENFORCE, cwd=f'{self.core}/orchestration')

    def write(self, path, data, mode=0o644):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        Path(path).write_bytes(data if isinstance(data, bytes) else data.encode())
        os.chmod(path, mode)

    def run_ok(self, *cmd, cwd=None):
        r = subprocess.run([*box(self.tmp), '--chdir', cwd or self.core, *cmd], env=self.env, capture_output=True, text=True,
                           timeout=LIMIT_S, stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 0, f'{cmd}\n{r.stdout}\n{r.stderr}')
        self.assertNotRegex(r.stdout + r.stderr, 'Traceback|illegal option')
        return r.stdout

    def prompts(self):
        return [c for c in map(json.loads, Path(self.calls).read_text().splitlines()) if c['prompt']]

    def until(self, ready):
        end = time.monotonic() + LIMIT_S
        while not ready():
            self.assertLess(time.monotonic(), end, 'waited too long')
            time.sleep(0.02)

    def start(self, **card):
        """The only card in the list; one tick; then wait for the detached job to write its exit code. → (step, exit code, log)"""
        self.write(f'{self.core}/backlog/tasks.json', json.dumps({'tasks': [dict(CARD, **card)]}))
        run = Path(self.state, 'quest-runs', card['id'] + '.json')
        said, shadow = self.run_ok('python3', 'orchestration/scheduler.py', 'tick'), Path(self.state, 'shadow_decisions.jsonl')
        self.assertTrue(run.exists(), f'never started: {said}\n{shadow.read_text() if shadow.exists() else ""}')
        st = json.loads(run.read_text())
        rc = Path(st['log'] + '.rc')
        self.until(rc.exists)
        run.unlink()                                # frees the slot for the next card
        return st['step'], rc.read_text().strip(), Path(st['log']).read_text()

    def test_setup_reads_quota_then_only_the_read_only_card_runs(self):
        steps = 'import sys; sys.path.insert(0, "orchestration"); import setup_cli as s; s.make_sample_project(); print(s.read_roster())'
        self.assertEqual(self.run_ok('python3', '-c', steps).strip(), 'None')        # None = every ready tool has a usable quota reading
        step, rc, log = self.start(id='a' * 16, title='Report: what the introduction says', kind='report')
        self.assertEqual((step, rc), ('compute', '0'), log)
        self.assertIn('It says hello.', log)
        self.assertEqual(len(self.prompts()), 1)
        step, rc, log = self.start(id='b' * 16, title='Add a line to the introduction')
        self.assertEqual((step, rc, 'bwrap not found' in log), ('build', '1', True), log)
        self.assertEqual(len(self.prompts()), 1, 'the refused write card reached the model')

    def test_claude_cards_on_darwin_need_the_token_and_a_sandbox_that_holds(self):
        self.run_ok('python3', '-c', 'import sys; sys.path.insert(0, "orchestration"); import setup_cli as s; s.make_sample_project(); s.read_roster()')
        exe, log, token = f'{self.tmp}/bin/sandbox-exec', f'{self.tmp}/sandbox.log', f'{self.env["HOME"]}/.config/avalon/claude-worker-token'
        fake = ''.join(f'os.environ[{k!r}] = {v!r}\n' for k, v in self.env.items() if k.startswith('FAKE_'))      # the sandbox drops them on purpose
        good = test_mac_sandbox.STAND_IN.replace('PYTHON', '/usr/bin/env python3').replace('TESTS', self.tmp).replace('LOG', log).replace('BWRAP', 'none')
        good = good.replace("if 'none' ==", fake + "if 'none' ==")
        shutil.copy(f'{_util.CORE}/tests/_sbpl.py', self.tmp)
        self.write(f'{self.tmp}/guard/sitecustomize.py', GUARD + "\nimport types\nsys.platform = 'darwin'\n"
                   'sys.modules["_scproxy"] = types.SimpleNamespace(_get_proxy_settings=dict, _get_proxies=dict)\n')
        code = Path(self.core, 'skills/dispatch/mac_sandbox.py')
        self.write(str(code), code.read_text().replace("'/usr/bin/sandbox-exec'", repr(exe), 1))
        report = dict(title='Report: what the introduction says', kind='report')
        for n, (box_text, has_token, reason) in enumerate(((None, True, 'sandbox-exec not found'), (good, False, 'because the macOS sandbox was not applied: no Claude sign-in for workers: run `claude setup-token`'), (test_mac_sandbox.NOTHING, True, 'did not hold'))):
            self.write(exe, box_text, 0o755) if box_text else None
            self.write(token, 'fake-token-for-the-tests-0001', 0o600) if has_token else os.path.exists(token) and os.remove(token)
            step, rc, said = self.start(id=str(n) * 16, **report)
            self.assertEqual((rc, reason in said), ('1', True), said)
        self.assertFalse(os.path.exists(self.calls) and self.prompts(), 'a refused card reached the model')
        self.write(exe, good, 0o755)
        for n, (card, step) in enumerate(((report, 'compute'), ({'title': 'Add a line to the introduction'}, 'build'))):
            got, rc, said = self.start(id=str(5 + n) * 16, **card)
            self.assertEqual((got, rc), (step, '0'), said)
            self.assertEqual(len(self.prompts()), n + 1)
        self.assertEqual(Path(log).read_text().split(), ['proof', 'job'] * 2)

    def test_enter_runs_the_command_with_the_token_and_the_private_home(self):
        b, ms = test_mac_sandbox.Base(), test_mac_sandbox.ms
        b.setUp()
        self.addCleanup(b.doCleanups)
        wt = b.worktree(test_mac_sandbox.ODD)[1]
        log = f'{b.top}/log'
        exe = b.stand_in(log)
        say = ('import json, os, subprocess, sys\ndef t(f):\n    try: return bool(f())\n    except OSError: return False\n'
               f'h = {b.home!r}\n'
               'print(json.dumps({"token": os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"), "leak": os.environ.get("GITHUB_TOKEN"), "home": os.environ["HOME"],\n'
               ' "ssh": t(lambda: os.listdir(h + "/.ssh")), "wrote": t(lambda: open("new file", "w").write("x")), "cwd": os.getcwd(),\n'
               ' "tokenfile": t(lambda: open(h + "/.config/avalon/claude-worker-token").read()), "argv": sys.argv[1:],\n'
               ' "git": subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True).stdout}))\n')
        b.write(f'{b.home}/.ssh/id', 'x')
        b.write(f'{b.home}/.local/share/claude/versions/2', f'#!{sys.executable}\n{say}', 0o755)
        env = {**b.outer, 'HOME': b.home, 'GITHUB_TOKEN': 's', 'AVALON_STATE': f'{b.home}/.avalon/state', 'AVALON_TESTS_RUNNING': '1'}
        code = ('import sys; sys.path.insert(0, %r); import mac_sandbox as m\nm.SANDBOX_EXEC = %r\n'
                'c = m.wrap(["claude", "-p", "x y"], %r, managed="/nonexistent")\nassert c[2] == "enter"\nm.enter(c[3], c[4], c[7:], %r, proven=c[5])'
                % (os.path.dirname(ms.__file__), exe, wt, exe))
        r = subprocess.run([sys.executable, '-c', code], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = json.loads(r.stdout)
        self.assertEqual(got.pop('argv')[:2], ['-p', 'x y'])
        self.assertTrue(got.pop('home').startswith(b.base))
        self.assertEqual(got, {'token': 'fake-token-for-the-tests-0001', 'leak': None, 'ssh': False, 'wrote': True, 'cwd': wt, 'tokenfile': False,
                               'git': '?? "new file"\n'})
        self.assertTrue(os.path.exists(f'{wt}/new file'))
        with open(log) as f:
            self.assertEqual(f.read().split(), ['proof', 'job'])

    def test_a_job_that_outlives_a_tick(self):
        def tick(after_s):
            self.env['BOOT_NOW'] = str(demo.NOW + after_s)
            self.run_ok('python3', 'orchestration/scheduler.py', 'tick')
            return json.loads(run.read_text()) if run.exists() else {}
        self.run_ok('python3', '-c', 'import sys; sys.path.insert(0, "orchestration"); import setup_cli as s; s.make_sample_project(); s.read_roster()')
        card = dict(CARD, id='c' * 16, title='Report: what the introduction says', kind='report')
        run = Path(self.state, 'quest-runs', card['id'] + '.json')
        self.write(f'{self.core}/backlog/tasks.json', json.dumps({'tasks': [card]}))
        self.write(self.env['FAKE_HOLD'], '')
        first = tick(0)
        self.addCleanup(procs._sweep, first['pid'])
        self.until(self.prompts)
        later = tick(60)
        self.assertEqual((later['pid'], later['step'], len(self.prompts())), (first['pid'], 'compute', 1))      # not taken for dead
        tree = {first['pid'], *procs._session_tree(first['pid'])}
        self.assertGreater(len(tree), 2)
        tick(24 * 3600)                             # far past its limit: the whole tree is stopped, the vendor's program too
        self.until(lambda: not [k for k, f in procs._procs() if k in tree and f[0] != 'Z'])

    def test_quota_script_by_hand(self):
        """No arguments (bash 3.2 on a Mac refuses an empty array), and a plain reason when the stand-in is missing."""
        self.run_ok('bash', 'skills/claude-usage/claude-usage.sh')
        os.remove(f'{self.root}/venv/bin/timeout')
        r = subprocess.run([*box(self.tmp), 'bash', f'{self.core}/skills/claude-usage/claude-usage.sh'], env=self.env,
                           capture_output=True, text=True, timeout=LIMIT_S)
        self.assertEqual(r.returncode, 2)
        self.assertIn('run install.sh again', r.stderr)


class WithoutProc(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(procs, 'PROC', '/nonexistent'))

    def test_finds_and_stops_a_job(self):
        p = subprocess.Popen(['bash', '-c', 'set -m; sleep 600 & echo $!; wait'], start_new_session=True, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        self.addCleanup(subprocess.run, ['pkill', '-KILL', '-s', str(p.pid)], timeout=LIMIT_S)      # also when a check below fails
        child = int(p.stdout.readline())            # its own process group, the same session
        self.assertTrue(procs._alive(p.pid) and procs._alive(child))
        self.assertLessEqual({p.pid, child}, set(procs._session_tree(p.pid)))
        procs._sweep(p.pid)
        self.assertEqual(p.wait(LIMIT_S), -signal.SIGKILL)
        self.assertFalse(procs._alive(p.pid) or procs._alive(None))

    def test_a_failing_ps_is_not_an_empty_list(self):
        with mock.patch.object(procs.subprocess, 'run', side_effect=subprocess.CalledProcessError(1, 'ps')), self.assertRaises(OSError):
            list(procs._procs())


class PressureRules(unittest.TestCase):
    HEAD = {'id': 'H', 'priority': 'P1', 'state': 'queued'}
    RULES = [r for r in start.start_rules() if r.id in ('pressure_unknown', 'cpu', 'memory')]

    def why(self, cfg=None, **got):
        """The reason from the live gate; the rule engine must give the same one."""
        snap = {'now': 1000, 'quota_ok': {'claude': True}, 'quests': [self.HEAD], 'running': [], **got}
        old = scheduler._gate(self.HEAD, None, snap, cfg or {}, {'H': self.HEAD}, 0, {}, set())
        new = evaluate(self.RULES, snap, self.HEAD, cfg or {})
        self.assertEqual(old, new['detail'] if old else None)
        self.assertEqual(new['decision'] == 'deny', bool(old), new)
        return old

    def test_with_psi_nothing_changes(self):
        for cpu in (None, 0, 19.9, 20, 80):
            for mem in (None, 0, 9.9, 10, 50):
                want = ('host pressure unknown' if cpu is None or mem is None else f'CPU pressure {cpu} >= 20' if cpu >= 20
                        else f'memory pressure {mem} >= 10' if mem >= 10 else None)
                self.assertEqual(self.why(psi_cpu=cpu, psi_mem=mem), want)
                if cpu is not None or mem is not None:      # any PSI reading wins over the load
                    self.assertEqual(self.why(psi_cpu=cpu, psi_mem=mem, load_per_cpu=99), want)

    def test_load_stands_in_without_psi(self):
        none = {'psi_cpu': None, 'psi_mem': None}
        self.assertIsNone(self.why(**none, load_per_cpu=0.99))
        said = self.why(**none, load_per_cpu=1.0)
        self.assertEqual(said, 'CPU pressure 1.0 >= 1.0 (1-minute load per CPU; this system has no pressure readings)')
        self.assertIsNone(self.why({'load_per_cpu_max': 2}, **none, load_per_cpu=1.5))
        self.assertEqual(messages._enrich({'summary': said}, 0, None)['reason_code'], 'cpu')       # the board says it in plain words

    def test_load_is_read_only_when_the_system_has_no_psi(self):
        with mock.patch('os.getloadavg', return_value=(6.0, 0, 0)), mock.patch('os.cpu_count', return_value=8):
            self.assertEqual(procs.host_pressure(None, None, '/nonexistent')['load_per_cpu'], 0.75)
            self.assertNotIn('load_per_cpu', procs.host_pressure(None, None, _util.CORE))      # there, but unreadable: still unknown
        self.assertEqual(procs.host_pressure(3.0, 3.0, '/nonexistent'), {'psi_cpu': 3.0, 'psi_mem': 3.0})

    def test_a_load_just_under_the_limit_is_not_rounded_up_to_it(self):
        for load, want in ((7.96875, None), (8.0, 'CPU pressure 1.0 >= 1.0'), (11.03, 'CPU pressure 1.38 >= 1.0')):
            with mock.patch('os.getloadavg', return_value=(load, 0, 0)), mock.patch('os.cpu_count', return_value=8):
                said = self.why(**procs.host_pressure(None, None, '/nonexistent'))
            self.assertEqual(said and said.split(' (')[0], want)


if __name__ == '__main__':
    unittest.main()
