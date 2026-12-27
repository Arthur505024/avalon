"""Renames: the old path counts. The scope check sees a file moved out of a folder it may not touch; the rollback brings it back."""
import _util  # noqa: F401
import os, shutil, subprocess, tempfile, unittest
from unittest import mock

import deploy_guard
import quest_runner as qr
import rescue
from test_revert_redo import git, put

CODE = 'wt-1234abcd'


class RenameScope(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_STATE': os.path.join(tmp, 'state'), 'AVALON_WORKTREES': os.path.join(tmp, 'wts')}))
        shutil.rmtree(qr.state_dir(), ignore_errors=True)
        self.repo, self.wt = os.path.join(tmp, 'repo'), os.path.join(tmp, 'wts', CODE)
        os.makedirs(os.path.join(self.repo, 'orchestration'))
        git(self.repo, 'init', '-q', '-b', 'main')
        put(os.path.join(self.repo, 'orchestration/a.py'), ''.join(f'line {i}\n' for i in range(20)))
        put(os.path.join(self.repo, 'orchestration/b.py'), ''.join(f'other {i}\n' for i in range(20)))
        git(self.repo, 'add', '.'), git(self.repo, 'commit', '-qm', 'base')
        git(self.repo, 'worktree', 'add', '-q', '-b', f'avalon/{CODE}', self.wt)
        for t in ('quest_runner._finish_task', 'quest_runner.observability.close', 'quest_ledger.record_close', 'quest_k.calibrate'):
            self.enterContext(mock.patch(t, return_value=None))
        self.enterContext(mock.patch.object(qr, 'MAIN', self.repo))
        self.st = {'id': 'q1', 'kind': 'change', 'step': 'merge', 'round': 1, 'history': [], 'repo': self.repo, 'project': 'core',
                   'wt': CODE, 'wt_path': self.wt, 'pid': None, 'log': None, 'files': ['orchestration/a.py'], 'max_diff': 200}

    def commit_on_card(self, rel, text):
        put(os.path.join(self.wt, rel), text)
        git(self.wt, 'add', '-A'), git(self.wt, 'commit', '-qm', 'card change')

    # ---- a rename takes a file out of a folder the contract does not allow ----
    def test_scope_check_sees_the_source_of_a_rename(self):
        os.makedirs(os.path.join(self.wt, 'skills'))
        git(self.wt, 'mv', 'orchestration/b.py', 'skills/b.py'), git(self.wt, 'commit', '-qm', 'move')
        why, files = qr.scope_check(self.st, ['skills/'])
        self.assertIsNotNone(why, files)
        self.assertIn('orchestration/b.py', why)

    # ---- resume at review: the branch must still change exactly what the last scope check recorded ----
    def drift(self, *files):
        return rescue._scope_drift(dict(self.st, files=list(files)), rescue._branch_changed(self.st))

    def test_resume_sees_a_file_moved_after_the_scope_check(self):
        self.commit_on_card('orchestration/b.py', 'edited\n')
        self.assertIsNone(self.drift('orchestration/b.py'))
        git(self.wt, 'reset', '-q', '--hard', 'main')
        os.makedirs(os.path.join(self.wt, 'skills'))
        git(self.wt, 'mv', 'orchestration/b.py', 'skills/b.py'), git(self.wt, 'commit', '-qm', 'move')
        self.assertIn('skills/b.py', self.drift('orchestration/b.py'))
        self.assertIsNone(self.drift('orchestration/b.py', 'skills/b.py'))

    def test_resume_keeps_a_wanted_deletion_and_ignores_built_files(self):
        git(self.wt, 'rm', '-q', 'orchestration/b.py'), git(self.wt, 'commit', '-qm', 'delete')
        self.assertIsNone(self.drift('orchestration/b.py'))
        os.makedirs(os.path.join(self.wt, 'hub-web'))
        self.commit_on_card(sorted(qr.BUILD_OUTPUTS)[0], 'built\n')
        self.assertIsNone(self.drift('orchestration/b.py'))
        self.commit_on_card('orchestration/new.py', 'x\n')
        self.assertIn('orchestration/new.py', self.drift('orchestration/b.py'))


class Fallback(unittest.TestCase):
    def test_restore_brings_back_a_file_that_was_renamed(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        repo = os.path.join(tmp, 'repo'); os.makedirs(os.path.join(repo, 'hub-web'))
        git(repo, 'init', '-q', '-b', 'main')
        put(os.path.join(repo, 'hub-web/a.js'), ''.join(f'line {i}\n' for i in range(30)))
        put(os.path.join(repo, 'hub-web/s.py'), 'one\n'); put(os.path.join(repo, 'notes.md'), 'x\n')
        git(repo, 'add', '.'), git(repo, 'commit', '-qm', 'good')
        good = git(repo, 'rev-parse', 'HEAD')
        git(repo, 'mv', 'hub-web/a.js', 'hub-web/b.js')
        put(os.path.join(repo, 'hub-web/s.py'), 'two\n'); put(os.path.join(repo, 'notes.md'), 'y\n')
        git(repo, 'commit', '-qam', 'card: rename the script')
        put(os.path.join(repo, 'notes.md'), 'z\n')                    # not a deploy path: skipped by the plan, so the revert conflicts
        git(repo, 'commit', '-qam', 'notes only')
        with mock.patch.object(deploy_guard, 'REPO', repo), mock.patch.object(deploy_guard, 'STATE', tmp), \
                mock.patch.object(deploy_guard, 'LAST_GOOD', os.path.join(tmp, 'lg')), mock.patch.dict(os.environ, {
                    'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}):
            deploy_guard.write_last(good, [])
            did, notes = deploy_guard.rollback()
        self.assertTrue(did, notes)
        self.assertEqual(git(repo, 'diff', '--name-status', good, 'HEAD', '--', 'hub-web'), '', notes)


if __name__ == '__main__':
    unittest.main()
