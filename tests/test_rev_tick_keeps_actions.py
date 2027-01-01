"""rev-scheduler R1: a late failure in tick() must not lose the actions the tick already performed.
Real case 2026-12-07 16:45: the tick reverted a merge, then a lazily imported module came from the reverted tree
(DualRun without policy_hash) and the tick died before writing scheduler-actions.jsonl."""
import _util  # noqa: F401
import json, os, tempfile, unittest
from unittest import mock

import scheduler
from rules import tick_log

CFG = _util.fixture_config('scheduler.json', load=True)
NOW = 1_800_000_000


class OldDualRun:                       # the class as it was before policy_hash existed (reverted tree)
    def decided(self, *a): pass
    def card(self, *a): pass
    def finish(self): pass


class TickKeepsActions(unittest.TestCase):
    def run_tick(self, tmp, **patches):
        import quest_runner
        backlog = os.path.join(tmp, 'tasks.json')
        with open(backlog, 'w') as f:
            json.dump({'tasks': [{'id': 'kid', 'status': 'todo', 'priority': 'P1', 'source': 'arthur', 'added': NOW - 100}]}, f)
        snap = {'quests': scheduler._quests([{'id': 'kid', 'status': 'todo', 'priority': 'P1', 'source': 'arthur', 'added': NOW - 100}]),
                'running': [], 'unmerged_count': 0, 'quota_ok': {'claude': True}, 'quota_waste': False, 'psi_cpu': 1.0, 'psi_mem': 0.0,
                'deploy_busy': False, 'now': NOW, 'data_at': NOW - 60, 'taipei_hm': '14:00', 'ready_to_merge': [], 'ready_to_deploy': []}
        rolled = {'id': 'kid', 'action': 'park', 'step': 'parked', 'reason': 'tests on main after merge failed (1); reverted abc', 'rolled_back': True}
        ctx = [mock.patch.object(scheduler, '_state', side_effect=lambda n: os.path.join(tmp, n)),
               mock.patch.object(scheduler, 'BACKLOG', backlog), mock.patch.object(scheduler, 'build_snapshot', return_value=snap),
               mock.patch.object(scheduler, 'load_config', return_value=CFG),
               mock.patch.object(quest_runner, 'advance_all', return_value=[rolled]),
               mock.patch.object(quest_runner, 'active', return_value=[]), mock.patch.object(scheduler, 'adoptable', return_value=[]),
               mock.patch.object(scheduler, 'drain_recount', side_effect=lambda s, t=None: s),
               mock.patch('sys.stderr')]
        ctx += [mock.patch.object(scheduler, k, v) for k, v in patches.items()]
        for c in ctx:
            self.enterContext(c)
        try:
            return scheduler.tick(), None
        except Exception as e:
            return None, e

    def rows(self, tmp):
        try:
            with open(os.path.join(tmp, 'scheduler-actions.jsonl')) as f:
                return [json.loads(line) for line in f]
        except OSError:
            return []

    def test_rollback_is_logged_when_a_lazy_module_is_from_another_version(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        acts, err = self.run_tick(tmp, _dual=lambda cfg, now: OldDualRun())
        self.assertIn(('kid', 'park'), [(r['id'], r['action']) for r in self.rows(tmp)],
                      f'the rollback of this tick is missing from scheduler-actions.jsonl (tick raised: {err!r})')

    def raising(self, **patches):
        """A tick that dies in reserve_watch, long after the cards were advanced."""
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        acts, err = self.run_tick(tmp, reserve_watch=mock.Mock(side_effect=RuntimeError('late')), **patches)
        self.assertEqual((acts, str(err)), (None, 'late'))              # the error itself is not swallowed
        return [(r['id'], r['action'], r['cause'], r['policy_hash']) for r in self.rows(tmp)]

    def test_a_tick_that_raises_late_still_logs_once_with_the_version_of_the_rules(self):
        self.assertEqual(self.raising(_dual=lambda cfg, now: mock.Mock(policy_hash=lambda: 'h1')), [('kid', 'park', 'test_fail', 'h1')])

    def test_version_unknown_when_the_dual_run_is_missing(self):
        self.assertEqual(self.raising(_dual=lambda cfg, now: None), [('kid', 'park', 'test_fail', 'unknown')])

    def test_a_normal_tick_logs_each_action_once(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        _, err = self.run_tick(tmp)
        self.assertIsNone(err)
        self.assertEqual([r['action'] for r in self.rows(tmp)].count('park'), 1)

    def test_modules_of_the_tick_are_loaded_before_the_cards_are_advanced(self):
        order = []
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(tick_log, 'load_late', side_effect=lambda: order.append('load')))
        self.run_tick(tmp, _check_resumed_scope=lambda *a: order.append('advance') or [])
        self.assertEqual(order, ['load', 'advance'])

    def test_a_module_that_cannot_be_loaded_is_skipped(self):
        with mock.patch.object(tick_log, 'LATE', ('no_such_module', 'rules.holds')), \
             mock.patch.object(tick_log.importlib, 'import_module', side_effect=[ImportError('gone'), None]) as load:
            tick_log.load_late()
        self.assertEqual(load.call_count, 2)


if __name__ == '__main__':
    unittest.main()
