"""Argument errors of skills/dispatch/dispatch: with --json, stdout always has parsable {"ok": false}; and the exit codes of `wt active`.
No AI tool is ever called: child processes get a temporary HOME and only the system PATH (no claude, agy or gemini),
and AVALON_DISPATCH_DEPTH is at its limit, so even a call with valid arguments stops before a launch."""
import _util  # replaces HOME first
import json, os, shutil, subprocess, sys, tempfile, unittest

DISPATCH = f'{_util.CORE}/skills/dispatch/dispatch'


class DispatchCase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix='dispatch-test-')
        self.addCleanup(shutil.rmtree, self.home, True)

    def run_d(self, *args, stdin='', **env):
        e = _util.safe_env(self.home, AVALON_DISPATCH_DEPTH='9')
        e.update(env)
        return subprocess.run([sys.executable, DISPATCH, *args], input=stdin, capture_output=True, text=True, timeout=60, env=e)

    def assertJsonFailure(self, r, contains=None):
        self.assertNotEqual(r.returncode, 0, r.stdout)
        try:
            d = json.loads(r.stdout)
        except ValueError:
            self.fail(f'stdout is not JSON: {r.stdout!r} (stderr: {r.stderr[-300:]!r})')
        self.assertIs(d.get('ok'), False)
        self.assertTrue(d.get('reply'))
        if contains:
            self.assertIn(contains, d['reply'])
        return d


class TestAskArgumentErrors(DispatchCase):
    def test_worktree_needs_work_mode(self):
        self.assertJsonFailure(self.run_d('ask', 'gemini', 'x', '--from', 'claude', '--worktree', '--json'), '--worktree')

    def test_use_worktree_needs_work_mode(self):
        self.assertJsonFailure(self.run_d('ask', 'gemini', 'x', '--from', 'claude', '--use-worktree', 'wt-0123abcd', '--json'), '--use-worktree')

    def test_use_worktree_and_worktree_exclusive(self):
        self.assertJsonFailure(self.run_d('ask', 'gemini', 'x', '--from', 'claude', '--mode', 'work', '--worktree',
                                          '--use-worktree', 'wt-0123abcd', '--json'))

    def test_bad_wt_code(self):
        for code in ('wt-xyz', 'wt-0123ABCD', '../wt-0123abcd', 'wt-0123abcd0'):
            self.assertJsonFailure(self.run_d('ask', 'gemini', 'x', '--from', 'claude', '--mode', 'work', '--use-worktree', code, '--json'), 'worktree')

    def test_worktree_dir_not_git_root(self):
        os.makedirs(f'{self.home}/plain')
        self.assertJsonFailure(self.run_d('ask', 'gemini', 'x', '--from', 'claude', '--mode', 'work', '--worktree',
                                          '--dir', f'{self.home}/plain', '--json'))
        self.assertJsonFailure(self.run_d('ask', 'gemini', 'x', '--from', 'claude', '--mode', 'work', '--worktree',
                                          '--dir', f'{self.home}/missing', '--json'))

    def test_missing_from(self):
        self.assertJsonFailure(self.run_d('ask', 'gemini', 'x', '--json'), '--from')

    def test_unknown_agent(self):
        self.assertJsonFailure(self.run_d('ask', 'nobody', 'x', '--from', 'claude', '--json'))

    def test_arthur_only_from_console(self):
        self.assertJsonFailure(self.run_d('ask', 'gemini', 'x', '--from', 'arthur', '--json'), 'arthur')

    def test_self_dispatch_needs_allow_self(self):
        self.assertJsonFailure(self.run_d('ask', 'gemini', 'x', '--from', 'gemini', '--json'), '--allow-self')

    def test_depth_guard_stops_valid_request(self):
        """With valid arguments, the depth limit stops the call before an AI tool starts (this also protects the other tests in this file)."""
        self.assertJsonFailure(self.run_d('ask', 'gemini', 'x', '--from', 'claude', '--json'))

    def test_task_from_stdin(self):
        self.assertJsonFailure(self.run_d('ask', 'gemini', '-', '--json', stdin='hello'), '--from')

    def test_without_json_message_goes_to_stderr(self):
        r = self.run_d('ask', 'gemini', 'x')
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, '')
        self.assertIn('--from', r.stderr)

    def test_argparse_error_with_json(self):
        """Errors caught by argparse itself (a missing task, a wrong --mode) must give JSON too."""
        self.assertJsonFailure(self.run_d('ask', 'gemini', '--from', 'claude', '--json'))
        self.assertJsonFailure(self.run_d('ask', 'gemini', 'x', '--from', 'claude', '--mode', 'bogus', '--json'))


HOLDER = '''
import fcntl, os, sys
os.makedirs(os.path.dirname(sys.argv[1]), exist_ok=True)
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
print("locked", flush=True)
sys.stdin.read()
'''


class TestWtActive(DispatchCase):
    def test_unknown_code_is_idle(self):
        r = self.run_d('wt', 'active', 'wt-0123abcd')
        self.assertEqual((r.returncode, r.stdout.strip()), (1, 'idle'))

    def test_bad_code_rejected(self):
        r = self.run_d('wt', 'active', 'wt-nothex!')
        self.assertNotEqual(r.returncode, 0)
        self.assertNotEqual(r.stdout.strip(), 'active')

    def test_active_while_locked(self):
        marker = f'{self.home}/{_util.STATE_REL}/wt-active/wt-89abcdef'
        p = subprocess.Popen([sys.executable, '-c', HOLDER, marker], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(p.stdout.readline().strip(), 'locked')
            r = self.run_d('wt', 'active', 'wt-89abcdef')
            self.assertEqual((r.returncode, r.stdout.strip()), (0, 'active'))
        finally:
            p.stdin.close()
            p.wait(timeout=10)
            p.stdout.close()
        r = self.run_d('wt', 'active', 'wt-89abcdef')
        self.assertEqual((r.returncode, r.stdout.strip()), (1, 'idle'))


class TestLiveCoreGuard(DispatchCase):
    """Work mode may not edit the live folder (default CORE in paths): exit 2; allowed cases stop at the depth limit with exit 1."""
    def ask(self, *extra, d=_util.PATH_DEFAULTS['CORE'], mode='work'):
        return self.run_d('ask', 'gemini', 'x', '--from', 'claude', '--mode', mode, '--dir', d, *extra)

    @_util.skipUnless('orchestration/paths_host.py')
    def test_blocked(self):
        for d in (_util.PATH_DEFAULTS['CORE'], _util.PATH_DEFAULTS['CORE'] + '/hub-web'):
            r = self.ask(d=d)
            self.assertEqual(r.returncode, 2, r.stderr)
            self.assertIn('--worktree', r.stderr)
            self.assertFalse(os.path.exists(f'{self.home}/dispatch-active'))
        self.assertEqual(json.loads(self.ask('--json').stdout)['ok'], False)

    def test_not_blocked(self):
        os.makedirs(f'{self.home}/other')
        for r in (self.ask('--worktree'), self.ask('--conductor'), self.ask(mode='read'), self.ask(d=f'{self.home}/other')):
            self.assertNotEqual(r.returncode, 2, r.stderr)
            self.assertNotIn('CONDUCTOR.md', r.stderr)


if __name__ == '__main__':
    unittest.main()
