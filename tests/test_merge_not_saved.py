"""The merge finished but the scheduler was stopped before it wrote the state: the next tick finds the merge and verifies it."""
import _util  # noqa: F401
import os, shutil, subprocess, tempfile, unittest
from unittest import mock

import quest_runner as qr
from test_revert_redo import git, put

NOW = 1_800_000_000
CODE = 'wt-1234abcd'


class MergeNotSaved(unittest.TestCase):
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

    def merge_like_dispatch(self):
        git(self.repo, 'merge', '--no-ff', '--no-edit', '-m', f"Merge branch 'avalon/{CODE}'", f'avalon/{CODE}')
        git(self.repo, 'worktree', 'remove', '--force', self.wt)
        git(self.repo, 'branch', '-D', f'avalon/{CODE}')
        return git(self.repo, 'rev-parse', 'HEAD')

    # ---- merged, then killed before the state file was written ----
    def test_merge_finished_but_state_not_saved(self):
        self.commit_on_card('orchestration/a.py', 'new\n')
        self.st['refreshed'] = 1                               # already in sync with main
        qr.save(self.st)
        real = qr.run

        def run(cmd, **kw):
            if cmd[1:3] == ['wt', 'merge']:
                self.merge_like_dispatch()
                raise KeyboardInterrupt                        # the tick is killed after the merge, before the state is written
            return real(cmd, **kw)
        with mock.patch.object(qr, 'run', run), self.assertRaises(KeyboardInterrupt):
            qr._merge_with_slot(qr.load('q1'), NOW, None)
        sha = git(self.repo, 'rev-parse', 'HEAD')
        st = qr.load('q1')
        launched = []
        with mock.patch.object(qr, 'launch', side_effect=lambda *a, **k: launched.append(1)):
            a = qr._merge_with_slot(st, NOW, None)
        self.assertNotEqual(a['action'], 'park', a)
        self.assertEqual((st['step'], st['merge_sha'], launched), ('verify', sha, [1]))

    def merge_again(self, st, on_merge):
        """One merge step with a stand-in for the merge command -> (action, how often the command ran, suites started)."""
        real, ran, launched = qr.run, [], []

        def run(cmd, **kw):
            if cmd[1:3] == ['wt', 'merge']:
                ran.append(1)
                return on_merge(cmd)
            return real(cmd, **kw)
        with mock.patch.object(qr, 'run', run), mock.patch.object(qr, 'launch', side_effect=lambda *a, **k: launched.append(1)):
            return qr._merge_with_slot(st, NOW, None), len(ran), len(launched)

    def test_new_work_on_the_branch_is_merged_not_taken_for_the_old_merge(self):
        base = git(self.repo, 'rev-parse', 'HEAD')
        self.commit_on_card('orchestration/a.py', 'new\n')
        old = self.merge_like_dispatch()
        git(self.repo, 'worktree', 'add', '-q', '-b', f'avalon/{CODE}', self.wt)
        self.commit_on_card('orchestration/b.py', 'reworked\n')
        self.st.update(refreshed=1, merging=base)
        a, ran, launched = self.merge_again(self.st, lambda cmd: self.merge_like_dispatch() and subprocess.CompletedProcess(cmd, 0, '', ''))
        self.assertEqual((ran, launched, self.st['step']), (1, 1, 'verify'), a)
        self.assertNotEqual(self.st['merge_sha'], old)

    def test_main_not_readable_when_the_merge_began_finds_nothing(self):
        self.commit_on_card('orchestration/a.py', 'new\n')
        self.merge_like_dispatch()                              # an older landing of the same work copy
        self.st.update(refreshed=1, merging='')
        a, ran, _ = self.merge_again(self.st, lambda cmd: subprocess.CompletedProcess(cmd, 1, '', 'branch not found'))
        self.assertEqual((a['action'], ran), ('park', 1))

    def test_command_that_fails_after_the_merge_is_not_a_failed_merge(self):
        self.commit_on_card('orchestration/a.py', 'new\n')
        self.st['refreshed'] = 1

        def fails_late(cmd):
            git(self.repo, 'merge', '--no-ff', '--no-edit', '-m', f"Merge branch 'avalon/{CODE}'", f'avalon/{CODE}')
            return subprocess.CompletedProcess(cmd, 1, '', 'Traceback')      # the branch is still there, its tip is in main
        a, _, launched = self.merge_again(self.st, fails_late)
        self.assertEqual((a['action'], launched, self.st['merge_sha']), ('merge', 1, git(self.repo, 'rev-parse', 'HEAD')))

    def test_git_error_right_after_the_merge_is_retried_and_finds_it(self):
        self.commit_on_card('orchestration/a.py', 'new\n')
        self.st['refreshed'] = 1
        qr.save(self.st)
        real = qr._merge_with_slot

        def step(st, *a):
            with mock.patch('steps.merge_verify._merge_point', side_effect=subprocess.TimeoutExpired('git', 60)):
                return self.merge_again(st, lambda cmd: self.merge_like_dispatch() and subprocess.CompletedProcess(cmd, 0, '', ''))
        with mock.patch.dict(qr.STEPS, {'merge': step}):
            acts = qr.advance_all({'q1': {'id': 'q1'}}, {}, {}, NOW)
        self.assertEqual([a['action'] for a in acts], ['wait'], acts)
        st = qr.load('q1')
        with mock.patch.object(qr, 'launch'):
            real(st, NOW, None)
        self.assertEqual((st['step'], st['merge_sha']), ('verify', git(self.repo, 'rev-parse', 'HEAD')))

if __name__ == '__main__':
    unittest.main()
