"""Rescue and board resume of a card that is already merged, or that was merged and rolled back."""
import _util  # noqa: F401
import json, os, unittest
from unittest import mock

import quest_runner as qr
import rescue
import scheduler
from test_revert_redo import NOW, RevertRedoTests, git, put

CFG = _util.fixture_config('scheduler.json', load=True)


class Merged(RevertRedoTests):
    """Same repository as the redo tests: the card is merged, its branch and work copy are gone."""

    def park(self, why, cause, ts=NOW):
        self.st['kind'] = 'change'
        qr.save(self.st)
        qr.park(self.st, why, ts, cause=cause)
        put(self.backlog, json.dumps({'tasks': [{'id': 'q1', 'status': 'paused', 'paused_reason': why, 'grade': 'simple', 'priority': 'P1'}]}))

    def rescue(self, now):
        with mock.patch.object(scheduler, 'dispatch_running', return_value=[]), mock.patch.object(scheduler, 'in_quiet', return_value=False):
            return rescue._tick(now, CFG, self.backlog, set())

    def test_deploy_timeout_is_rescued_at_deploy(self):
        self.st.update(step='deploy')
        self.park('deploy failed (timeout): phase: checks', None)
        acts = self.rescue(NOW + rescue.TRANSIENT_WAIT_S + 60)
        self.assertEqual([(a['action'], a['step']) for a in acts], [('rescue', 'deploy')], acts)
        self.assertEqual(qr.load('q1')['step'], 'deploy')

    def test_which_unfinished_deploys_come_back(self):
        """Exit 3, a timeout and a dead process come back; exit 1 and a suite that really failed stay with a person."""
        suite = 'NOT DEPLOYED: full suite on main failed before deploy (%s); nothing was restarted: rollback forbidden'
        for why, back in (('deploy failed (3): NOT DEPLOYED: rehearsal failed', True), ('deploy failed (died): rollback', True),
                          (suite % 'timeout', True), (suite % 'died', True), (suite % 1, False), ('deploy failed (1): x', False)):
            with self.subTest(why):
                self.st.update(step='deploy', history=[], full_verified='tree')
                self.park(why, None)
                self.assertNotIn('rescue', [a['action'] for a in self.rescue(NOW + rescue.TRANSIENT_WAIT_S - 60)])
                acts = [a for a in self.rescue(NOW + rescue.TRANSIENT_WAIT_S + 60) if a['action'] == 'rescue']
                self.assertEqual([a['step'] for a in acts], ['deploy'] if back else [], acts)
                if back:
                    self.assertNotIn('full_verified', qr.load('q1'))
                    self.st = qr.load('q1')
                os.path.exists(rescue._p('rescue.json')) and os.remove(rescue._p('rescue.json'))

    def test_a_merge_that_was_taken_out_is_not_landed(self):
        self.st.update(step='deploy')
        self.park('deploy failed (3): NOT DEPLOYED: rehearsal failed', None)
        self.assertTrue(rescue.landed(self.st))
        with mock.patch('deploy_guard.read_reverted', return_value={'reverted': [self.st['merge_sha']]}):
            self.assertFalse(rescue.landed(self.st))              # files restored by a rollback: no revert commit on main
        git(self.repo, 'revert', '--no-edit', '-m', '1', self.st['merge_sha'])
        self.assertFalse(rescue.landed(self.st))

    def test_manual_resume_at_deploy_after_main_moved(self):
        self.st.update(step='deploy')
        self.park('deploy failed (3): NOT DEPLOYED: unit tests failed', None)
        self._other_commit('c.txt')
        with mock.patch.object(scheduler, 'dispatch_running', return_value=[]):
            acts = rescue.resume('q1', 'deploy', 'main_moved', 'main is green again', 'test', force=True, now=NOW + 60, cfg=CFG, backlog=self.backlog)
        self.assertEqual((acts[0]['action'], acts[0]['step']), ('resume', 'deploy'), acts)

    def test_board_resume_of_a_merged_card_goes_to_deploy(self):
        self.st.update(step='deploy')
        self.park('deploy failed (3): NOT DEPLOYED: rehearsal failed', None)
        with mock.patch.object(scheduler, 'dispatch_running', return_value=[]):
            acts = rescue.resume('q1', 'scope', 'flaky_check', 'again', 'Arthur', force=True, now=NOW + 60, cfg=CFG, backlog=self.backlog, locked=True)
        self.assertEqual(acts[0]['step'], 'deploy')

    def test_a_deploy_that_took_the_site_down_is_left_to_a_person(self):
        self.st.update(step='deploy')
        self.park('deploy failed (1): ROLLBACK NOT POSSIBLE', None)
        self.assertFalse(rescue.landed(self.st))

    def test_its_own_revert_is_not_a_fix_on_main(self):
        self._fail_verify()                     # tests failed on main, merge reverted, parked at NOW
        self.st['history'][-1]['ts'] = NOW - 1  # the tick's clock is read before git writes the revert commit (12-22 e3b1aeda: 07:50:41 vs :42)
        self.assertEqual(rescue.main_advanced(self.st, NOW - 1)[0], False)
        os.environ['GIT_COMMITTER_DATE'] = f'@{NOW + 60} +0000'
        self._other_commit('c.txt')
        self.assertEqual(rescue.main_advanced(self.st, NOW - 1)[0], True)

    def test_board_resume_of_a_rolled_back_card_reaches_the_redo(self):
        self._fail_verify()
        with mock.patch.object(scheduler, 'dispatch_running', return_value=[]):
            rescue.resume('q1', 'scope', 'owner_request', 'again', 'Arthur', force=True, now=NOW + 60, cfg=CFG, backlog=self.backlog, locked=True)
        qr.save(dict(qr.load('q1'), max_diff=200))
        def check(allowed):
            return scheduler._check_resumed_scope(qr, {'q1': {'id': 'q1', 'contract': {'allowed_paths': allowed}}}, NOW + 61)
        self.assertEqual(check(['a.txt', 'b.txt']), [])
        self.assertTrue(qr.load('q1')['reapply_sha'])
        self.assertEqual([a['action'] for a in check(['a.txt'])], ['park'])     # the strict check still holds after the redo


for n in [n for n in dir(RevertRedoTests) if n.startswith('test')]:
    setattr(Merged, n, None)                    # only the fixture is reused
del RevertRedoTests

if __name__ == '__main__':
    unittest.main()
