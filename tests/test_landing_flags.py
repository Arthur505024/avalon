"""What belongs to one landing (the owner's confirmation, installed timers) or to one run (the one re-run after a timeout) does not
survive into the next one after a rollback or a resume."""
import _util  # noqa: F401
import unittest
from unittest import mock

import quest_runner as qr
import rescue
import test_quest_runner as T

NOW = T.NOW


class StickyFlags(T.Base):
    VISUAL = dict(T.CONTRACT, confirm_before_deploy=True)
    TIMER = dict(T.CONTRACT, post_merge=[{'action': 'install_user_timer', 'name': 'x'}])

    def redo(self, st):
        """Rolled back, then resumed at build and built again: the state goes through the real resume and launch code."""
        qr._keep_reverted_branch(st, NOW)
        rescue._move_back(st, 'build', 'again', NOW)
        with mock.patch.object(qr, '_redo_reverted', return_value=None):
            qr._launch_build(st, T.task(), self.cfg, NOW, ('claude', 'sonnet'))
        return st

    def test_a_redone_visual_change_is_confirmed_again(self):
        self.built()
        st = qr.load('t1')
        st.update(step='deploy', merge_sha='2226035', confirmed=True)
        st = self.redo(st)
        self.assertEqual(qr._to_deploy(st, T.task(contract=self.VISUAL), NOW), 'confirm')

    def test_a_redone_card_installs_its_timer_again(self):
        self.built()
        st = qr.load('t1')
        st.update(step='deploy', merge_sha='2226035', post_applied=True, post_timers=[['x', 'new', 'abc123']])
        st = self.redo(st)
        st.update(step='post', pid=None)
        n = len(self.launches)
        a = qr._step_post(st, T.task(contract=self.TIMER), self.cfg, {}, NOW)
        self.assertEqual((a['action'], len(self.launches)), ('post', n + 1), a)

    def test_a_resumed_card_gets_its_one_rerun_after_a_suite_timeout(self):
        self.built()
        st = qr.load('t1')
        st.update(tt_done=True, refresh_fix=1)
        rescue._move_back(st, 'scope', 'limit raised', NOW, round=1)
        self.assertFalse(st.get('tt_done'))
        self.assertFalse(st.get('refresh_fix'))

    def test_a_failed_revert_clears_the_yes_and_the_tested_tree_too(self):
        self.built()
        st = qr.load('t1')
        st.update(step='verify', merge_sha='2226035', confirmed=True, post_applied=True, main_tree=['t', 's'], full_verified='t', full_tree=[1, 'log'])
        self.git['revert'] = None                                # git revert exits 1
        a = qr._undo_merge(st, 'tests failed', '', NOW)
        self.assertIn('REVERT FAILED', a['reason'])
        self.assertEqual({'confirmed', 'post_applied', 'main_tree', 'full_verified', 'full_tree'} & set(st), set())

    def test_a_new_landing_starts_without_the_last_ones_yes_and_timers(self):
        self.built()
        self.set_state(step='merge', wt=T.WT, files=['orchestration/foo.py'], confirmed=True, post_applied=True, undo_timers=True,
                       post_timers=[['x', 'new', 'abc123']], main_tree=['t', 's'], full_verified='t', full_tree=[1, 'log'])
        self.assertEqual(self.step()['action'], 'merge')
        left = {'confirmed', 'post_applied', 'undo_timers', 'post_timers', 'main_tree', 'full_verified', 'full_tree'} & set(qr.load('t1'))
        self.assertEqual(left, set())


if __name__ == '__main__':
    unittest.main()
