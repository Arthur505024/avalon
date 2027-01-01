"""The 24-hour pause after a sandbox failure: a wrong --dir must not start it, and it ends as soon as the sandbox works.
A fake claude in a temporary HOME; no real agent and no real sandbox is started."""
import _util  # first: swaps HOME
import argparse, json, os, shutil, subprocess, sys, tempfile, unittest
from types import SimpleNamespace
from unittest.mock import patch

NOW = 2_000_000_000
DISPATCH = f'{_util.CORE}/skills/dispatch/dispatch'
CLAUDE = '''#!/bin/sh
[ "$2" = /usage ] && echo "Current session: 1% used"
[ "$1 $2" = "auth --help" ] && echo "Usage: claude auth"
[ "$1 $2" = "auth status" ] && echo '{"loggedIn": true}'
exit 0
'''


class MissingFolder(unittest.TestCase):
    def test_a_missing_folder_does_not_pause_claude(self):
        home = tempfile.mkdtemp(prefix='pause-test-')
        self.addCleanup(shutil.rmtree, home, True)
        os.makedirs(f'{home}/.local/bin')
        with open(f'{home}/.local/bin/claude', 'w') as f:
            f.write(CLAUDE)
        os.chmod(f'{home}/.local/bin/claude', 0o755)
        env = _util.safe_env(home, AVALON_CORE=_util.CORE, AVALON_ROOT=f'{home}/root', AVALON_STATE=f'{home}/state')
        for mode in ('work', 'read'):
            r = subprocess.run([sys.executable, DISPATCH, 'ask', 'claude', '--from', 'codex', '--mode', mode, '--dir', f'{home}/no-such', '--json', '--', 'x'],
                               capture_output=True, text=True, env=env, timeout=120)
            got = json.loads(r.stdout or '{}')
            self.assertIs(got.get('ok'), False, r.stderr[-300:])
            self.assertIn('no-such', got['reply'])
            self.assertNotIn('24', got['reply'].replace(home, ''))
        self.assertFalse(os.path.exists(f'{home}/state/dispatch-runtime/read-guard.json'))


class PauseEnds(unittest.TestCase):
    def ask(self, works, to='claude', before_job=True):
        d = _util.load('dispatch_pause', DISPATCH)
        tmp = tempfile.mkdtemp(prefix='pause-test-')
        self.addCleanup(shutil.rmtree, tmp, True)
        with patch.object(d, 'STATE', tmp), patch.object(d, 'READ_GUARD', f'{tmp}/rg.json'), \
                patch.object(d.claude_sandbox, 'works', lambda *a: works), patch.object(d.time, 'time', lambda: NOW), \
                patch.object(d, 'who', side_effect=SystemExit('reached who')):
            d.write_guard({'grok': {'failed_at': 5}, to: {'failed_at': NOW - 60, 'before_job': before_job}})
            a = argparse.Namespace(to=to, dir=tmp, mode='work', kind='write', task='x', model=None, resume=None, worktree=False, use_worktree=None,
                                   conductor=False, json=False, timeout=60, verifying=False, public=False, frm='test', allow_self=False)
            with patch.dict(os.environ, {'AVALON_DISPATCH_DEPTH': '0'}), self.assertRaises(SystemExit) as e:
                d.cmd_ask(a)
            return str(e.exception), d.read_guard()

    def test_pause_ends_when_the_sandbox_works_again(self):
        said, guard = self.ask(works=True)
        self.assertEqual(said, 'reached who')
        self.assertEqual(guard, {'grok': {'failed_at': 5}})

    def test_pause_stays_while_the_sandbox_does_not_work(self):
        said, guard = self.ask(works=False)
        self.assertIn('暫停', said)
        self.assertIn('claude', guard)

    def test_only_a_pause_from_before_a_job_can_end_early(self):
        for to, before_job in (('claude', False), ('codex', True)):      # the job itself failed; a vendor's own sandbox needs its verification
            said, guard = self.ask(True, to, before_job)
            self.assertIn('暫停', said)
            self.assertIn(to, guard)

    def test_works_opens_the_sandbox_without_a_job(self):
        cs = _util.load('dispatch_pause', DISPATCH).claude_sandbox
        for code, want in ((0, True), (1, False)):
            with patch.object(cs, 'find_bwrap', lambda: '/x/bwrap'), \
                    patch.object(cs.subprocess, 'run', return_value=SimpleNamespace(returncode=code, stdout='', stderr='')) as run:
                self.assertIs(cs.works(), want)
                self.assertEqual((run.call_args[0][0][0], run.call_args[0][0][-1]), ('/x/bwrap', 'claude'))
        with patch.object(cs, 'find_bwrap', lambda: None):
            self.assertFalse(cs.works())


if __name__ == '__main__':
    unittest.main()
