"""A revert on main that conflicts (the owner rejects a visual change after main moved on) must leave the live checkout clean."""
import _util  # noqa: F401
import json, os, shutil, subprocess, tempfile, unittest
from unittest import mock

import quest_runner as qr
from test_revert_redo import git, put

NOW = 1_800_000_000
CODE = 'wt-1234abcd'


class RevertConflict(unittest.TestCase):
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
        self.backlog = os.path.join(tmp, 'tasks.json')
        self.enterContext(mock.patch.object(qr, 'BACKLOG', self.backlog))
        self.card(status='paused')
        self.st = {'id': 'q1', 'kind': 'change', 'step': 'merge', 'round': 1, 'history': [], 'repo': self.repo, 'project': 'core',
                   'wt': CODE, 'wt_path': self.wt, 'pid': None, 'log': None, 'files': ['orchestration/a.py'], 'max_diff': 200}

    def card(self, **kw):
        put(self.backlog, json.dumps({'tasks': [{'id': 'q1', **kw}]}))

    def commit_on_card(self, rel, text):
        put(os.path.join(self.wt, rel), text)
        git(self.wt, 'add', '-A'), git(self.wt, 'commit', '-qm', 'card change')

    def merge_like_dispatch(self):
        git(self.repo, 'merge', '--no-ff', '--no-edit', '-m', f"Merge branch 'avalon/{CODE}'", f'avalon/{CODE}')
        git(self.repo, 'worktree', 'remove', '--force', self.wt)
        git(self.repo, 'branch', '-D', f'avalon/{CODE}')
        return git(self.repo, 'rev-parse', 'HEAD')

    # ---- the owner rejects a visual change after main moved on the same lines ----
    def reject(self, **answer):
        self.commit_on_card('orchestration/a.py', 'card\n')
        self.st.update(merge_sha=self.merge_like_dispatch(), step='confirm')
        put(os.path.join(self.repo, 'orchestration/a.py'), 'card, then edited by another card\n')
        git(self.repo, 'commit', '-qam', 'later merge')
        qr.save(self.st)
        return qr._step_confirm(self.st, {'answer': 'reject', 'reason': 'too big', 'ts': NOW, **answer}, NOW)

    def test_revert_conflict_leaves_main_clean(self):
        a = self.reject()
        with open(os.path.join(self.repo, 'orchestration/a.py')) as f:
            text = f.read()
        self.assertNotIn('<<<<<<<', text, a['reason'])
        self.assertEqual(git(self.repo, 'status', '--porcelain'), '')
        self.assertFalse(os.path.exists(os.path.join(self.repo, '.git', 'REVERT_HEAD')))
        self.assertIn('REVERT FAILED', a['reason'])
        self.assertIn('conflicts in orchestration/a.py', a['reason'])

    def test_revert_that_times_out_half_way_leaves_main_clean(self):
        real = qr.run

        def run(cmd, **kw):
            r = real(cmd, **kw)
            if 'revert' in cmd and '-m' in cmd:
                raise subprocess.TimeoutExpired(cmd, 120)
            return r
        with mock.patch.object(qr, 'run', run):
            a = self.reject()
        self.assertEqual((a['action'], git(self.repo, 'status', '--porcelain')), ('park', ''))
        self.assertIn('REVERT FAILED', a['reason'])

    # ---- the rejected change is still on main: nothing of that project deploys ----
    def deploy(self, **kw):
        st = {'id': 'q2', 'kind': 'change', 'step': 'deploy', 'round': 1, 'history': [], 'repo': self.repo, 'project': 'core', 'pid': None,
              'merge_sha': git(self.repo, 'rev-parse', 'HEAD'), **kw}
        return qr._step_deploy(st, {'id': st['id']}, {}, {}, NOW), st

    def test_rejected_change_still_on_main_holds_every_deploy_of_the_project(self):
        self.reject()
        for st in ({}, {'id': 'q1', 'merge_sha': self.st['merge_sha']}):       # the rejected card itself too
            a, _ = self.deploy(**st)
            self.assertEqual((a['action'], a['reason']), ('wait', f'{qr.VISUAL_WAIT} (q1)'))
        self.assertIsNone(qr._unconfirmed({'id': 'q3', 'project': 'other'}))

    def test_hold_survives_a_restart_of_the_card_and_an_unreadable_backlog(self):
        self.reject()
        os.remove(qr._path('q1', ('parked',)))
        put(self.backlog, '{')
        self.assertEqual(qr._unconfirmed({'id': 'q2'}), 'q1')

    def test_hold_ends_when_the_merge_is_undone_on_main(self):
        self.reject()
        put(os.path.join(self.repo, 'orchestration/a.py'), 'by hand\n')
        git(self.repo, 'commit', '-qam', f'Undo\n\nThis reverts commit {self.st["merge_sha"]}, reversing')
        self.assertIsNone(qr._unconfirmed({'id': 'q2'}))

    def test_hold_ends_when_the_card_is_closed(self):
        self.reject()
        self.card(status='done', closed_as='cancelled')
        self.assertIsNone(qr._unconfirmed({'id': 'q2'}))

    def test_hold_ends_when_the_card_lands_again(self):
        self.reject()
        qr.new_landing(self.st)
        self.assertIsNone(qr._unconfirmed({'id': 'q2'}))

    def test_a_clean_revert_holds_nothing(self):
        self.commit_on_card('orchestration/a.py', 'card\n')
        self.st.update(merge_sha=self.merge_like_dispatch(), step='confirm')
        qr.save(self.st)
        a = qr._step_confirm(self.st, {'answer': 'reject', 'ts': NOW}, NOW)
        self.assertTrue(a['rolled_back'])
        self.assertIsNone(qr._unconfirmed({'id': 'q2'}))

if __name__ == '__main__':
    unittest.main()
