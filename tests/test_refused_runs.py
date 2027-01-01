"""A test run that the sandbox refused never started: the card is parked with the reason. No round, no way back to the builder, no undone merge."""
import _util  # noqa: F401
import os, unittest
from unittest import mock

import pipelines
import quest_runner as qr
import test_quest_runner as T
import test_sandbox

WHY = 'x/.git does not point to this work copy: the work copy was tampered with'


class RefusedRuns(T.Base):
    def refused(self, sandbox=f'refused: {WHY}', **st):
        self.set_state(**st, sandbox=sandbox)
        self.finish('t1', test_sandbox.REFUSED, f'[sandbox] NOT RUN: {WHY}\n')
        n, self.cmds[:] = len(self.launches), []
        return self.step(), len(self.launches) - n

    def parked(self, a, started, round_=1):
        self.assertEqual((a['action'], a.get('rolled_back'), a['cause'], started), ('park', None, 'guard', 0), a)
        self.assertIn(WHY, a['reason'])
        self.assertIn(WHY, self.backlog_task()['paused_reason'])
        self.assertEqual([c for c in self.cmds if 'revert' in c], [])
        st = qr._path('t1', ('parked',))
        self.assertTrue(os.path.exists(st))
        self.assertEqual(qr.rjson(st)['round'], round_)
        return qr.rjson(st)

    def test_branch_tests(self):
        self.built()
        self.parked(*self.refused())

    def test_comparison_on_main_after_a_sync(self):
        self.built()
        self.parked(*self.refused(refresh_tests=['test_a.A.test_b'], refresh_head='abc', refresh_running=True))

    def test_verify_keeps_the_merge_when_the_exit_code_comes_late(self):
        """The shell has not written its exit code when the tick asks: no later tick may take the 97 for a failed test."""
        self.built()
        for phase in (None, 'baseline'):
            with self.subTest(phase=phase):
                self.setUp()
                self.built()
                self.set_state(step='verify', merge_sha='2226035', main_copy=True, verify_phase=phase, verify_tests=['test_a.A.test_b'], sandbox=f'refused: {WHY}')
                n, self.cmds[:] = len(self.launches), []
                self.assertIsNone(qr._rc(qr.load('t1')))
                with mock.patch.object(qr, '_detached_wt', return_value=('/x', None)) as copies, mock.patch.object(qr, '_undo_merge') as undo, \
                        mock.patch.object(qr, '_kill'):
                    st = self.parked(self.step(), len(self.launches) - n)
                undo.assert_not_called()
                self.assertEqual([c.args[1] for c in copies.call_args_list], (['baseline'] if phase else []) + ['main'])
                self.assertEqual(st['merge_sha'], '2226035')

    def test_verify_keeps_the_merge_in_every_phase(self):
        for phase in (None, 'rerun', 'baseline'):
            with self.subTest(phase=phase):
                self.setUp()
                self.built()
                with mock.patch.object(qr, '_detached_wt', return_value=('/x', None)) as copies:
                    st = self.parked(*self.refused(step='verify', merge_sha='2226035', main_copy=True, verify_phase=phase, verify_tests=['test_a.A.test_b']))
                self.assertEqual([c.args[1] for c in copies.call_args_list], (['baseline'] if phase == 'baseline' else []) + ['main'])
                self.assertEqual(st['merge_sha'], '2226035')

    def test_suite_before_a_deploy(self):
        self.built()
        with mock.patch.object(qr, '_detached_wt', return_value=('/x', None)):
            self.parked(*self.refused(step='deploy', deploy_phase='tests', merge_sha='2226035'))

    def test_overall_check_opens_no_fix_card(self):
        self.built()
        self.parked(*self.refused(step='final', final_mode='cmd', children=['k1']))

    def test_report_check(self):
        self.built()
        self.parked(*self.refused(step='check-report', kind='report'))

    def test_the_same_line_and_code_from_a_test_are_a_failed_test(self):
        self.built()
        a, _ = self.refused(sandbox='isolated: network: loopback only')
        self.assertNotEqual(a['cause'], 'guard')
        self.assertIsNone(test_sandbox.not_run({'step': 'deploy', 'sandbox': f'refused: {WHY}'}))      # deploy.sh is not a test run

    def test_every_step_with_the_test_slot_is_wrapped(self):
        for kind in pipelines.PIPELINES:
            for name in pipelines.steps_using('test', kind):
                step, _, mode = ('check-report', '', '') if name == 'check-report' else name.partition('-')
                if step != 'merge':                                          # it starts the tests as step test or verify
                    self.assertTrue(test_sandbox.runs_tests({'step': step, 'deploy_phase': mode, 'final_mode': mode}), name)
        for st in ({'step': 'deploy'}, {'step': 'final', 'final_mode': 'review'}, {'step': 'post'}, {'step': 'build'}, {'step': 'review'}):
            self.assertFalse(test_sandbox.runs_tests(st), st)


if __name__ == '__main__':
    unittest.main()
