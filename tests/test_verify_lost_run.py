"""Verify step: a run that is not there (resumed at verify, reboot, runner crash after the merge) is not a test failure."""
import _util  # noqa: F401
import unittest
from unittest import mock

import quest_runner as qr
import rescue
import test_quest_runner as T


class LostVerifyRun(T.Base):
    def merged(self):
        self.built()
        self.set_state(step='merge', wt=T.WT, files=['orchestration/foo.py'])
        self.step()
        self.assertEqual(qr.load('t1')['step'], 'verify')

    def reverts(self):
        return [c for c in self.cmds if 'revert' in c]

    def test_resumed_at_verify_without_a_run_starts_the_tests(self):
        self.merged()
        self.set_state(pid=None, log=None)                        # what rescue.resume(..., 'verify') writes
        n = len(self.launches)
        a = self.step(now=T.NOW + 3600)
        self.assertEqual(self.reverts(), [], a)
        self.assertEqual(len(self.launches), n + 1)
        self.assertEqual(qr.load('t1')['step'], 'verify')

    def test_verify_run_lost_in_a_reboot_runs_again_once(self):
        self.merged()
        n = len(self.launches)
        with mock.patch.object(qr, '_alive', return_value=False):
            a = self.step(now=T.NOW + 30)
        self.assertEqual(self.reverts(), [], a)
        self.assertEqual(len(self.launches), n + 1)

    def test_runner_error_after_the_merge_does_not_park_unverified_code(self):
        self.built()
        self.set_state(step='merge', wt=T.WT, files=['orchestration/foo.py'])
        with mock.patch.object(qr, 'launch', side_effect=AttributeError("'str' object has no attribute 'get'")):
            acts = qr.advance_all({'t1': T.task()}, self.cfg, {}, T.NOW)
        self.assertNotIn('park', [a['action'] for a in acts], acts)
        st = qr.load('t1')
        self.assertEqual((st['step'], st['merge_sha']), ('verify', '2226035'))
        n = len(self.launches)
        qr.advance_all({'t1': T.task()}, self.cfg, {}, T.NOW + 60)
        self.assertEqual(len(self.launches), n + 1)
        self.assertEqual(self.reverts(), [])

    def lost(self, now):
        with mock.patch.object(qr, '_alive', return_value=False):
            return self.step(now=now)

    def test_run_lost_in_a_reboot_after_the_time_limit_runs_again_and_only_a_second_loss_reverts(self):
        self.merged()
        n, late = len(self.launches), T.NOW + 10 * qr.TEST_S
        self.assertEqual((self.lost(late)['action'], self.reverts()), ('verify', []))
        self.assertEqual(len(self.launches), n + 1)
        with open(qr.load('t1')['log'], 'w') as f:
            f.write('FAIL: test_x (test_other.X.test_x)\n')     # cut off half way: not a result that names every failure
        self.assertEqual(self.lost(late * 2)['action'], 'park')
        self.assertEqual((len(self.reverts()), len(self.launches)), (1, n + 1))

    def test_a_run_that_really_times_out_is_not_a_lost_run(self):
        self.merged()
        self.assertEqual(self.step(now=T.NOW + 10 * qr.TEST_S)['action'], 'park')
        self.assertEqual(len(self.reverts()), 1)

    TID = 'test_other.X.test_x'

    def to_rerun(self):
        self.merged()
        self.finish('t1', 1, f'FAIL: test_x ({self.TID})\nFAILED (failures=1)\n')
        self.step(now=T.NOW + 10)
        self.assertEqual(qr.load('t1')['verify_phase'], 'rerun')

    def assert_repeats(self, phase, now):
        n = len(self.launches)
        a = self.step(now=now)
        self.assertEqual((a['action'], self.reverts(), len(self.launches)), ('verify', [], n + 1), a)
        self.assertIn(f'-k {self.TID}', self.launches[-1]['sh'])
        self.assertEqual(qr.load('t1')['verify_phase'], phase)

    def test_stopped_in_the_rerun_or_the_comparison_repeats_that_part(self):
        self.to_rerun()
        for i, phase in enumerate(('rerun', 'baseline'), 1):
            with self.subTest(phase):
                rescue._move_back(st := qr.load('t1'), 'verify', 'again', T.NOW)
                self.assertIsNone(st['log'])
                self.set_state(verify_phase=phase)
                self.assert_repeats(phase, T.NOW + 100 * i)

    def test_a_part_whose_start_failed_is_repeated_not_judged_by_the_log_before(self):
        self.to_rerun()
        self.finish('t1', 1, f'FAIL: test_x ({self.TID})\nFAILED (failures=1)\n')     # the rerun fails too: the comparison is next
        with mock.patch.object(qr, 'launch', side_effect=OSError('no more processes')):
            qr.advance_all({'t1': T.task()}, self.cfg, {}, T.NOW + 20)
        st = qr.load('t1')
        self.assertEqual((st['step'], st['verify_phase'], st['log']), ('verify', 'baseline', None))
        self.assert_repeats('baseline', T.NOW + 30)

    def test_a_suite_that_can_never_start_is_reverted_the_third_time(self):
        self.merged()
        self.set_state(pid=None, log=None)
        with mock.patch.object(qr, 'launch', side_effect=AttributeError('broken')):
            acts = [qr.advance_all({'t1': T.task()}, self.cfg, {}, T.NOW + i)[0]['action'] for i in range(3)]
        self.assertEqual((acts, len(self.reverts())), (['wait', 'wait', 'park'], 1))

    def test_resumed_at_verify_after_the_merge_was_undone_does_not_pass(self):
        self.merged()
        self.set_state(pid=None, log=None)
        self.git['rev-list'] = 'abc9999\n'                       # main has a commit that reverts the merge
        n = len(self.launches)
        a = self.step(now=T.NOW + 60)
        self.assertEqual((a['action'], len(self.launches), self.reverts()), ('park', n, []))
        self.assertIn('merge undone', a['reason'])

if __name__ == '__main__':
    unittest.main()
