"""Owner waits give up capacity and keep an answer across a failed state write."""
import _util  # noqa: F401
from unittest import mock

import owner_wait
import paths
import scheduler
from test_confirm_before_deploy import ConfirmState, VISUAL
from test_quest_runner import Base, NOW, WT, qr, task


class OwnerWait(ConfirmState, Base):
    def test_confirm_retries_after_deploy_state_write_fails(self):
        self.built()
        self.set_state(step='confirm', merge_sha='2226035', wt=WT)
        card = task(contract=VISUAL)
        self.assertEqual(self.step(card)['action'], 'park')
        self.assertTrue(owner_wait.answer_visual(paths.STATE, 't1', 'confirm', ''))
        save = qr.save

        def fail_deploy_save(run):
            if run['step'] == 'deploy':
                raise OSError('could not save deploy state')
            save(run)

        with mock.patch.object(qr, 'save', side_effect=fail_deploy_save):
            action, = qr.advance_all({'t1': card}, self.cfg, now=NOW + 1)
        self.assertEqual(action['action'], 'wait')
        self.assertTrue(owner_wait.answered(paths.STATE, 't1'))
        self.assertEqual(qr.load('t1')['owner_step'], 'confirm')
        action, = qr.advance_all({'t1': card}, self.cfg, now=NOW + 2)
        self.assertEqual(action['action'], 'advance')
        run = qr.load('t1')
        self.assertEqual((run['step'], run['merge_sha'], run['wt']), ('deploy', '2226035', WT))
        self.assertFalse(owner_wait.answered(paths.STATE, 't1'))

    def test_declared_waits_are_free_while_a_park_move_is_pending(self):
        with mock.patch.dict(qr.pipelines.OWNER_WAITS, {'approve': 'awaiting_approval'}):
            self.assertEqual(scheduler.live_occupants([{'id': 't1'}], {'t1': 'approve'}, {}), {})
