"""The commit check must not stop the commit of an automatic rollback, or the site stays half rolled back."""
import _util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, f'{_util.CORE}/orchestration')
import deploy_guard as dg


class RollbackCommitsIgnoreHooks(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp(prefix='dg-hooks-')
        self.addCleanup(shutil.rmtree, self.repo, True)
        run = lambda *a: subprocess.run(['git', '-C', self.repo, *a], capture_output=True, text=True, check=True)
        run('init', '-q')
        run('config', 'user.email', 't@example.invalid'); run('config', 'user.name', 't')
        open(f'{self.repo}/f', 'w').write('1\n')
        run('add', 'f'); run('-c', 'core.hooksPath=/dev/null', 'commit', '-q', '-m', 'first')
        hooks = f'{self.repo}/hooks'
        os.makedirs(hooks)
        with open(f'{hooks}/commit-msg', 'w') as f:
            f.write('#!/bin/sh\necho "blocked by the commit check" >&2\nexit 1\n')
        os.chmod(f'{hooks}/commit-msg', 0o755)
        run('config', 'core.hooksPath', hooks)
        self.run_git = run

    def test_commit_and_revert_get_through_a_refusing_hook(self):
        open(f'{self.repo}/f', 'w').write('2\n')
        blocked = subprocess.run(['git', '-C', self.repo, 'commit', '-q', '-m', 'x', '--', 'f'], capture_output=True, text=True)
        self.assertNotEqual(blocked.returncode, 0)                    # an ordinary commit really is stopped
        with mock.patch.object(dg, 'REPO', self.repo):
            dg.git('commit', '-q', '-m', 'Rollback: restore', '--', 'f', check=True)
            head = dg.git('rev-parse', 'HEAD').stdout.strip()
            self.assertEqual(dg.git('revert', '--no-edit', head).returncode, 0)
        self.assertEqual(open(f'{self.repo}/f').read(), '1\n')

    def test_other_git_commands_are_untouched(self):
        with mock.patch.object(dg.subprocess, 'run') as run:
            run.return_value = mock.Mock(returncode=0, stdout='', stderr='')
            dg.git('status', '--short')
            self.assertNotIn('core.hooksPath=/dev/null', run.call_args.args[0])
            dg.git('commit', '-m', 'x')
            self.assertIn('core.hooksPath=/dev/null', run.call_args.args[0])


class ListenerGate(unittest.TestCase):
    def test_state_check_reports_why_it_sent_no_token(self):
        import paths
        token = paths.local_token(create=True)
        response = mock.Mock(status=200)
        response.__enter__ = lambda self: self
        response.__exit__ = lambda *args: False
        with mock.patch.dict(os.environ, {'AVALON_CHECK_LISTENER': '1'}):
            with mock.patch.object(dg.time, 'sleep'):
                with mock.patch.object(paths, '_listen_uids', return_value={os.getuid()}):
                    with mock.patch('urllib.request.urlopen', return_value=response) as urlopen:
                        ours = dg.run_checks(['state2'])
                    self.assertTrue(ours['state2'][0], ours['state2'])
                    self.assertEqual(urlopen.call_count, 2)
                    self.assertEqual(urlopen.call_args.args[0].get_header('X-avalon-local'), token)
                with mock.patch.object(paths, '_listen_uids', return_value={os.getuid() + 1}):
                    with mock.patch('urllib.request.urlopen') as urlopen:
                        foreign = dg.run_checks(['state2'])
                    urlopen.assert_not_called()
                    self.assertFalse(foreign['state2'][0])
                    self.assertIn('another account', foreign['state2'][1])
                    self.assertNotIn(token, foreign['state2'][1])
                with mock.patch.object(paths, '_listen_uids', return_value=set()):
                    with mock.patch('urllib.request.urlopen') as urlopen:
                        down = dg.run_checks(['state2'])
                    urlopen.assert_not_called()
                    self.assertFalse(down['state2'][0])
                    self.assertIn('the site is down', down['state2'][1])
                    self.assertNotIn(token, down['state2'][1])


if __name__ == '__main__':
    unittest.main()
