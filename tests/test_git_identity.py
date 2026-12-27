"""The engine commits with its own git identity, so a repository without user.name can merge; a failed merge quotes git's own words."""
import _util  # noqa: F401  replaces HOME first
import os, subprocess, tempfile, unittest
from unittest import mock

import quest_runner as qr

CLEAN = {k: v for k, v in os.environ.items() if not k.startswith(('GIT_AUTHOR', 'GIT_COMMITTER'))}


def sh(*a, cwd, env=None):
    return subprocess.run(list(a), cwd=cwd, env=env or CLEAN, capture_output=True, text=True)


class GitIdentity(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.t.name, 'home')
        os.makedirs(self.home)
        self.env = dict(CLEAN, HOME=self.home, XDG_CONFIG_HOME=os.path.join(self.home, 'x'), GIT_CONFIG_NOSYSTEM='1')
        self.repo = os.path.join(self.t.name, 'repo')
        os.makedirs(self.repo)
        g = lambda *a: sh('git', *a, cwd=self.repo, env=self.env)
        g('init', '-q', '-b', 'main')
        # the test's own commits carry an identity; the repository and the global settings have none
        ident = ['-c', 'user.name=t', '-c', 'user.email=t@t']
        open(os.path.join(self.repo, 'a.txt'), 'w').write('a\n')
        g('add', '-A'); g(*ident, 'commit', '-qm', 'init')
        g('checkout', '-q', '-b', 'avalon/wt-aaaa1111')
        open(os.path.join(self.repo, 'b.txt'), 'w').write('b\n')
        g('add', '-A'); g(*ident, 'commit', '-qm', 'branch work')
        g('checkout', '-q', 'main')
        open(os.path.join(self.repo, 'c.txt'), 'w').write('c\n')
        g('add', '-A'); g(*ident, 'commit', '-qm', 'main moves')
        self.g = g

    def tearDown(self):
        self.t.cleanup()

    def test_no_identity_configured(self):
        self.assertNotEqual(self.g('config', 'user.name').returncode, 0)
        with mock.patch.dict(os.environ, self.env, clear=True):
            r = subprocess.run(['git', *qr.GIT_ID, '-C', self.repo, 'merge', '--no-ff', '--no-edit', '-m', 'm', 'avalon/wt-aaaa1111'],
                               capture_output=True, text=True, env=qr._git_env())
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(self.g('log', '-1', '--format=%an <%ae>').stdout.strip(),
                             f'{qr.ENGINE_GIT_NAME} <{qr.ENGINE_GIT_EMAIL}>')
            # _git (merging main into the branch, ordinary commits) needs no identity either
            self.assertIsNotNone(qr._git('commit', '--allow-empty', '-qm', 'x', cwd=self.repo))

    def test_without_engine_identity_fails(self):
        r = sh('git', '-C', self.repo, 'merge', '--no-ff', '--no-edit', '-m', 'm', 'avalon/wt-aaaa1111', cwd=self.repo, env=self.env)
        self.assertNotEqual(r.returncode, 0)

    def test_git_why_quotes_stderr(self):
        r = subprocess.CompletedProcess([], 128, stdout='', stderr='Committer identity unknown\n\n*** Please tell me who you are.\nRun\n')
        self.assertTrue(qr._git_why(r).startswith('Committer identity unknown / *** Please tell me'))


if __name__ == '__main__':
    unittest.main()
