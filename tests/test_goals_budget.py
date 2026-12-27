"""The weekly budget as a circuit breaker: add up the goal's cards in API-equivalent dollars, weeks in the owner's time zone, off at the limit.
One notice; a new week does not switch it on again; the budget may be changed but not removed."""
import _util
import datetime, json, os, shutil, tempfile, unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import config_store as cs
import goals

TPE = ZoneInfo('Asia/Taipei')


def ts(y, m, d, h=12, tz=TPE):
    return datetime.datetime(y, m, d, h, tzinfo=tz).timestamp()


def row(qid, t, usd):
    return {'request': qid, 'ts': t, 'to': 'claude', 'usd': usd}


EQUIV = lambda r: (r['usd'], 'test')  # noqa: E731


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class BudgetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        p = patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'private')})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.gid = goals.create('Ship the garden app', 'arthur')['id']
        goals.patch_settings(self.gid, {'weekly_budget': 5}, 'arthur', 'budget 5')
        self.tasks = [{'id': 'A', 'goal': self.gid}, {'id': 'B', 'goal': self.gid}, {'id': 'X'}]

    def check(self, now, rows):
        return goals.check_budgets(self.tasks, now, rows, EQUIV, state_dir=self.tmp)

    def notices(self):
        p = os.path.join(self.tmp, goals.NOTICES)
        return [json.loads(x) for x in open(p)] if os.path.exists(p) else []

    def test_week_boundary_follows_owner_time_zone(self):
        mon = ts(2026, 12, 7, 0)                                   # Monday 00:00 in Taipei
        self.assertEqual(goals.week_start(ts(2026, 12, 9), 'Asia/Taipei'), mon)
        self.assertEqual(goals.week_start(mon, 'Asia/Taipei'), mon)
        self.assertEqual(goals.week_start(mon - 1, 'Asia/Taipei'), ts(2026, 11, 30, 0))
        # Monday 03:00 in Taipei is still Sunday in London, so London's week began on the Monday before
        self.assertEqual(goals.week_start(ts(2026, 12, 7, 3), 'Europe/London'),
                         datetime.datetime(2026, 11, 30, tzinfo=ZoneInfo('Europe/London')).timestamp())
        rows = [row('A', mon - 60, 4), row('A', mon + 60, 1), row('B', mon + 120, 2), row('X', mon + 60, 9)]
        self.assertEqual(goals.week_spend(self.gid, self.tasks, ts(2026, 12, 9), rows, EQUIV, 'Asia/Taipei'), (3, {'A': 1, 'B': 2}))
        goals.set_all(True, 'arthur', 'owner lives in London', tz='Europe/London')
        self.assertEqual(goals.week_spend(self.gid, self.tasks, ts(2026, 12, 7, 3), rows, EQUIV)[0], 7)   # the row late on Sunday counts too

    def test_breaker_switches_off_once_and_records_notice(self):
        now = ts(2026, 12, 9)
        self.assertEqual(self.check(now, [row('A', now - 100, 2), row('X', now - 50, 40)]), [])
        self.assertTrue(goals.read(self.gid)['goal']['on'])
        rows = [row('A', now - 100, 2), row('B', now - 50, 3.5)]
        out = self.check(now, rows)
        self.assertEqual(len(out), 1)
        self.assertEqual((out[0]['goal'], out[0]['spent'], out[0]['quests'], out[0]['for']), (self.gid, 5.5, {'A': 2, 'B': 3.5}, 'owner'))
        sw = goals.switch_state(goals.read(self.gid)['goal'])
        self.assertEqual((sw['on'], sw['reason'], sw['log'][-1]['by'], sw['log'][-1]['spent']), (False, 'budget', 'ai: budget breaker', {'A': 2, 'B': 3.5}))
        self.assertEqual(goals.hold({'id': 'A', 'goal': self.gid})[1], {'goal': self.gid, 'switch': 'goal', 'reason': 'budget'})
        self.assertEqual(self.check(now + 60, rows + [row('A', now + 30, 1)]), [])      # already off: no second notice
        self.assertEqual(len(self.notices()), 1)

    def test_no_automatic_reenable_in_new_week(self):
        now = ts(2026, 12, 9)
        self.check(now, [row('A', now - 100, 6)])
        nxt = ts(2026, 12, 15)                                     # Tuesday of the next week: spending is back to zero
        self.assertEqual(self.check(nxt, [row('A', now - 100, 6)]), [])
        self.assertFalse(goals.read(self.gid)['goal']['on'])
        goals.set_switch(self.gid, True, 'arthur', 'new week, go on')
        self.assertEqual(self.check(nxt, [row('A', now - 100, 6)]), [])
        self.assertTrue(goals.read(self.gid)['goal']['on'])

    def test_budget_changes_in_range_but_cannot_be_removed(self):
        goals.patch_settings(self.gid, {'weekly_budget': 60}, 'arthur', 'more')
        for bad in (None, 0, 61, 1):
            with self.assertRaises(cs.SettingsError):
                goals.patch_settings(self.gid, {'weekly_budget': bad}, 'arthur', 'x')
        self.assertEqual(goals.read(self.gid)['goal']['weekly_budget'], 60)


if __name__ == '__main__':
    unittest.main()
