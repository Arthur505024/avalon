"""Exit code 0 without a work copy: read NEEDS_SCOPE first. The time is fixed as in the other scope tests."""
import _util  # noqa: F401
import json, unittest
from unittest import mock
import quest_runner as qr, test_scope_widen as tw

ASK = 'NEEDS_SCOPE: orchestration/rescue.py — classify\n'


class ExitZeroNoWorktree(unittest.TestCase):
    def setUp(self):
        self.box = tw.ScopeWiden('test_widen_cap_parks'); self.addCleanup(self.box.doCleanups); self.box.setUp()

    def go(self, text, rc=0, **fields):
        st = self.box.built(text); st.update(fields)
        if rc == 0:
            return st, self.box.step(st)
        with mock.patch.object(qr, 'poll', return_value=rc):
            return st, self.box.step(st)

    def test_scope_rebuilds_same_round(self):
        st, a = self.go(ASK)
        self.assertEqual((a['action'], st['step'], st['round']), ('advance', 'build', 1))
        self.assertIn('orchestration/rescue.py', self.box.launches[0]['allowed'])
        self.assertEqual(self.box.card()['contract']['allowed_paths'][-1], 'orchestration/rescue.py')

    def test_cap_parks_with_scope_reason(self):
        n = qr.SCOPE_WIDEN_MAX
        st, a = self.go(''.join(f'NEEDS_SCOPE: orchestration/new_{i}.py — need\n' for i in range(n + 1)), rescuer_why='do X', review_blockers='B')
        self.assertEqual((a['action'], st['round'], self.box.launches), ('park', 1, []))
        self.assertIn(f'needs scope: orchestration/new_{n}.py', a['reason'])
        self.assertFalse({'rescuer_why', 'review_blockers'} & json.load(open(qr._path('sw1', ('parked',)))).keys())

    def test_rebuild_keeps_rescuer_and_blockers(self):
        seen, outer = {}, qr._launch_build
        def launch(st, *a, **k):
            seen.update(why=st.get('rescuer_why'), block=st.get('review_blockers'))
            return outer(st, *a, **k)
        with mock.patch.object(qr, '_launch_build', side_effect=launch):
            st, a = self.go(ASK, rescuer_why='keep it', review_blockers='BLOCKER: open')
        self.assertEqual((a['action'], st['round'], seen.get('why'), seen.get('block')), ('advance', 1, 'keep it', 'BLOCKER: open'))
        prompt = qr.build_prompt(self.box.task, st)
        self.assertTrue('keep it' in prompt and 'BLOCKER: open' in prompt)

    def test_no_request_retries(self):
        st, a = self.go('done\n', rescuer_why='do X', review_blockers='B')
        self.assertEqual((a['action'], st['round'], 'exited 0 (no worktree in output)' in a['reason']), ('retry', 2, True))
        self.assertFalse({'rescuer_why', 'review_blockers'} & st.keys())

    def test_nonzero_timeout_and_quota_unchanged(self):
        st, a = self.go(ASK, rc=1)
        self.assertEqual((a['action'], st['round'], 'exited 1 (no worktree in output)' in a['reason']), ('retry', 2, True))
        st, a = self.go(ASK, rc=124)
        self.assertEqual((a.get('cause'), st['round']), ('build_timeout', 1))
        with mock.patch.object(qr, 'is_quota_exhausted', return_value=True), \
             mock.patch.object(qr, '_enter_waiting_quota', return_value={'action': 'wait'}) as waited:
            st, a = self.go(ASK, rescuer_why='do X')
        self.assertEqual((a['action'], st.get('rescuer_why'), waited.called), ('wait', 'do X', True))
        self.assertNotIn('orchestration/rescue.py', self.box.card()['contract']['allowed_paths'])
