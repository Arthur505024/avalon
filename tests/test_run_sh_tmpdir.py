"""Every run of tests/run.sh has one temporary folder (TMPDIR) and deletes it at the end, also after TERM and KILL."""
import _util  # noqa: F401  (temporary HOME)
import json, os, shutil, signal, subprocess, tempfile, threading, unittest

RUN_SH = os.path.join(_util.CORE, 'tests', 'run.sh')

TINY = '''import json, os, signal, tempfile, unittest
class T(unittest.TestCase):
    def test_make(self):
        made = tempfile.mkdtemp(prefix='leak-')
        with open(os.environ['MARK'] + '.part', 'w') as f:
            json.dump({'tmpdir': os.environ.get('TMPDIR'), 'made': made}, f)
        os.rename(os.environ['MARK'] + '.part', os.environ['MARK'])
        if os.environ.get('BLOCK'):
            signal.pause()
'''


def wait_for(cond, limit=60):
    """Wait until the condition holds (looks at the state, no fixed sleep); returns False on a timeout."""
    tick = threading.Event()
    for _ in range(int(limit / 0.02)):
        if cond():
            return True
        tick.wait(0.02)
    return cond()


class RunShTmpdir(unittest.TestCase):
    def setUp(self):
        self.box = tempfile.mkdtemp(prefix='runsh-')
        self.addCleanup(shutil.rmtree, self.box, True)
        repo = os.path.join(self.box, 'repo', 'tests')
        os.makedirs(repo)
        shutil.copy(RUN_SH, repo)                   # run as a lone copy: no test slot around it, only this small test file
        with open(os.path.join(repo, 'test_tiny.py'), 'w') as f:
            f.write(TINY)
        self.sh = os.path.join(repo, 'run.sh')
        self.outer = os.path.join(self.box, 'outer')  # outer TMPDIR: run.sh makes its own folder in here
        os.makedirs(self.outer)
        self.mark = os.path.join(self.box, 'mark.json')

    def start(self, block):
        env = _util.safe_env(os.path.join(self.box, 'home'), TMPDIR=self.outer, MARK=self.mark,
                             **({'BLOCK': '1'} if block else {}))
        p = subprocess.Popen(['bash', self.sh, 'tests/test_tiny.py'], env=env, start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(lambda: p.poll() is None and os.killpg(p.pid, signal.SIGKILL))
        self.addCleanup(p.wait)
        self.addCleanup(p.stdout.close)
        return p

    def marker(self):
        self.assertTrue(wait_for(lambda: os.path.exists(self.mark)), 'tiny test never ran')
        with open(self.mark) as f:
            m = json.load(f)
        run = os.path.dirname(m['tmpdir'])
        self.assertEqual(os.path.dirname(run), self.outer)
        self.assertTrue(os.path.basename(run).startswith('avalon-tests-'))
        self.assertEqual(m['tmpdir'], os.path.join(run, 'tmp'))
        self.assertTrue(m['made'].startswith(m['tmpdir'] + os.sep))   # tempfile lands in that folder
        self.made = m['made']
        return run

    def assert_clean(self, run):
        self.assertTrue(wait_for(lambda: not os.path.exists(run)), f'per-run folder left behind: {run}')
        self.assertEqual(os.listdir(self.outer), [])

    def test_normal_exit_removes_run_folder(self):
        p = self.start(block=False)
        out = p.stdout.read().decode(errors='replace')
        self.assertEqual(p.wait(), 0, out)
        run = self.marker()
        self.assertFalse(os.path.exists(run))       # normal end: deleted before it returns
        self.assertEqual(os.listdir(self.outer), [])

    def test_term_removes_run_folder(self):
        p = self.start(block=True)
        run = self.marker()
        self.assertTrue(os.path.isdir(self.made))
        os.killpg(p.pid, signal.SIGTERM)
        p.wait()
        self.assert_clean(run)

    def test_kill_removes_run_folder(self):
        p = self.start(block=True)
        run = self.marker()
        self.assertTrue(os.path.isdir(self.made))
        os.killpg(p.pid, signal.SIGKILL)            # scheduler timeout: SIGKILL for the whole group, so the trap does not run
        p.wait()
        self.assert_clean(run)


if __name__ == '__main__':
    unittest.main()
