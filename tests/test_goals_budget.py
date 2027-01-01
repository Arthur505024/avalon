"""The weekly budget as a circuit breaker: add up the goal's cards in API-equivalent dollars, weeks in the owner's time zone, off at the limit.
One notice; a new week does not switch it on again; the budget may be changed but not removed."""
import _util
import datetime, json, os, shutil, tempfile, unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import _api
import config_store as cs
import goals
from avalon import api_tokens as tk, api_v1

TPE = ZoneInfo('Asia/Taipei')


def ts(y, m, d, h=12, tz=TPE):
    return datetime.datetime(y, m, d, h, tzinfo=tz).timestamp()


def row(qid, t, usd):
    return {'request': qid, 'ts': t, 'to': 'claude', 'usd': usd}


EQUIV = lambda r: (r['usd'], 'test')  # noqa: E731


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class WithGit(unittest.TestCase):
    """One skip for both classes below."""


class BudgetTest(WithGit):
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

    def test_the_notice_names_both_ways_to_go_on(self):
        now = ts(2026, 12, 9)
        words = self.check(now, [row('A', now - 100, 5.5)])[0]['message']
        self.assertIn('Raise weekly_budget above $5.50 or wait until Monday 2026-12-14 (Asia/Taipei), then switch it on.', words)
        self.assertNotIn('until you switch it on', words)

    def test_next_week_begins_on_a_monday_of_the_owner(self):
        self.assertEqual(goals.next_week(ts(2026, 12, 7, 3), 'Asia/Taipei'), '2026-12-14')
        self.assertEqual(goals.next_week(ts(2026, 12, 7, 3), 'Europe/London'), '2026-12-07')       # still Sunday there
        self.assertEqual(goals.next_week(ts(2026, 10, 21), 'Europe/London'), '2026-10-26')          # the clocks change on the 25th: this week is an hour longer


class SwitchOnTest(WithGit):
    """Switching on over the API with the real files: a goal that has used up its budget stays off, and the answer says how to go on."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.enterContext(patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'private')}))
        self.enterContext(patch('estimate.equiv_usd', EQUIV))
        self.now = ts(2026, 12, 9)
        self.ctx = {'tokens': os.path.join(self.tmp, 'tokens.json'), 'backlog': os.path.join(self.tmp, 'tasks.json'), 'state_dir': self.tmp, 'now': self.now}
        _api.switch_all()
        self.gid = goals.create('Ship the garden app', 'arthur')['id']
        goals.patch_settings(self.gid, {'weekly_budget': 5}, 'arthur', 'budget 5')
        self.tasks = [{'id': 'A', 'goal': self.gid}, {'id': 'X'}]
        self.put('tasks.json', json.dumps({'tasks': self.tasks}))
        self.spend(5.5)

    def put(self, name, text):
        with open(os.path.join(self.tmp, name), 'w') as f:
            f.write(text)

    def spend(self, usd):
        self.put('dispatch.jsonl', ''.join(json.dumps(r) + '\n' for r in (row('A', self.now - 100, usd), row('X', self.now - 100, 40))))

    def call(self, method, path, body, secret=None):
        return api_v1.handle(method, f'/api/v1/goals/{self.gid}{path}', {'Authorization': f'Bearer {secret}'} if secret else {},
                             json.dumps(body).encode(), True, lambda: not secret, self.ctx)

    def ways(self):
        return [('PUT', '/switch', {'on': True, 'why': 'go on'}), ('PATCH', '', {'on': True})]

    def state(self):
        return goals.switch_state(goals.read(self.gid)['goal'])

    def check(self):
        return goals.check_budgets(self.tasks, self.ctx['now'] + 60, state_dir=self.tmp)

    def test_switching_on_over_the_budget_is_refused_and_says_how_to_go_on(self):
        for reason in ('budget', 'owner'):                          # whoever switched it off
            self.check() if reason == 'budget' else goals.set_switch(self.gid, False, 'arthur', 'pause')
            before = self.state()
            self.assertEqual((before['on'], before['reason']), (False, reason))
            for way in self.ways():
                with self.subTest(reason=reason, way=way[0]):
                    code, out = self.call(*way)
                    self.assertEqual((code, len(out['errors']), out['errors'][0]['path']), (422, 1, 'on'))
                    self.assertEqual(out['errors'][0]['message'], 'Ship the garden app stays off: it spent $5.50 of its $5 weekly budget since Monday')
                    self.assertEqual(out['errors'][0]['hint'], 'Raise weekly_budget above $5.50 or wait until Monday 2026-12-14 (Asia/Taipei), then switch it on.')
                    self.assertEqual(out['errors'][0]['over_budget'], {'spent': 5.5, 'budget': 5, 'highest': 60, 'monday': '2026-12-14', 'tz': 'Asia/Taipei',
                                                                       'name': 'Ship the garden app'})
                    self.assertEqual(self.state(), before)
                    self.assertIsNotNone(goals.hold(self.tasks[0]))              # nothing starts

    def test_a_raised_budget_lets_it_go_on_and_the_next_check_leaves_it_on(self):
        self.check()
        self.assertEqual(self.call('PATCH', '', {'weekly_budget': 5.5})[0], 200)    # not above the sum
        self.assertEqual([self.call(*way)[0] for way in self.ways()], [422, 422])
        self.assertEqual(self.call('PATCH', '', {'weekly_budget': 5, 'on': True})[1]['errors'][0]['over_budget']['budget'], 5)
        self.assertEqual(self.call('PATCH', '', {'weekly_budget': 61, 'on': True})[1]['errors'][0]['path'], 'weekly_budget')
        self.assertEqual(self.call('PATCH', '', {'weekly_budget': 'ten', 'on': True})[0], 422)
        self.assertEqual(self.call('PATCH', '', {'weekly_budget': 6})[1]['on'], False)
        for way in (*self.ways(), ('PATCH', '', {'weekly_budget': 7, 'on': True})):
            self.assertEqual(self.call(*way)[0], 200)
            self.assertEqual((self.check(), self.state()['on']), ([], True))
            goals.set_switch(self.gid, False, 'arthur', 'pause')

    def test_a_new_week_lets_it_go_on(self):
        self.check()
        for way in self.ways():
            self.ctx['now'] = ts(2026, 12, 13, 23)                  # late on Sunday
            self.assertEqual(self.call(*way)[0], 422)
            self.ctx['now'] = ts(2026, 12, 14, 0)
            self.assertEqual(self.call(*way)[0], 200)
            self.assertEqual((self.check(), self.state()['on']), ([], True))
            goals.set_switch(self.gid, False, 'arthur', 'pause')

    def test_a_tick_that_began_last_week_does_not_undo_it(self):
        self.check()
        monday = ts(2026, 12, 14, 0)
        for way in self.ways():
            with self.subTest(way=way[0]):
                self.ctx['now'] = monday + 1
                self.assertEqual(self.call(*way)[0], 200)
                self.assertEqual(goals.check_budgets(self.tasks, monday - 1, state_dir=self.tmp), [])
                self.assertTrue(self.state()['on'])
                rows = [row('A', monday + 2, 6)]                    # what is spent in the new week still counts
                self.assertEqual(len(goals.check_budgets(self.tasks, monday + 60, rows, state_dir=self.tmp)), 1)

    def test_a_time_zone_changed_before_the_write_counts(self):
        self.check()
        self.ctx['now'] = ts(2026, 12, 13, 20, ZoneInfo('UTC'))     # Monday in Taipei, still Sunday in UTC
        real = goals.this_week

        def read_then_move(*a, **k):
            week = real(*a, **k)
            goals.set_all(True, 'arthur', 'moved', tz='UTC')
            return week
        for way in self.ways():
            with self.subTest(way=way[0]):
                goals.set_all(True, 'arthur', 'home', tz='Asia/Taipei')
                with patch('goals.this_week', read_then_move):
                    code, out = self.call(*way)
                self.assertEqual(code, 422)
                over = out['errors'][0]['over_budget']
                self.assertEqual((over['spent'], over['monday'], over['tz']), (5.5, '2026-12-14', 'UTC'))
                self.assertFalse(self.state()['on'])

    def test_over_the_highest_budget_only_the_new_week_is_offered(self):
        goals.patch_settings(self.gid, {'weekly_budget': 60}, 'arthur', 'more')
        self.spend(62)
        self.check()
        self.assertEqual(self.call(*self.ways()[0])[1]['errors'][0]['hint'],
                         '$60 is the highest budget, so wait until Monday 2026-12-14 (Asia/Taipei), then switch it on.')

    def test_an_unreadable_sum_does_not_lock_the_goal(self):
        for name, text in (('tasks.json', '{broken'), ('tasks.json', '[]'), ('tasks.json', None), ('dispatch.jsonl', None)):
            for way in self.ways():
                with self.subTest(name=name, text=text, way=way[0]):
                    goals.set_switch(self.gid, False, 'arthur', 'pause')
                    self.put(name, text) if text else os.path.exists(p := os.path.join(self.tmp, name)) and os.remove(p)
                    with patch('sys.stderr'):
                        self.assertEqual(self.call(*way)[0], 200)
                    self.assertTrue(self.state()['on'])
            self.put('tasks.json', json.dumps({'tasks': self.tasks}))

    def test_the_sum_is_read_outside_the_lock_and_only_to_switch_on(self):
        held, real = [], goals.week_spend

        def spend(*a, **k):
            held.append(getattr(goals._held, 'on', False))
            return real(*a, **k)
        self.check()
        with patch('goals.week_spend', spend):
            self.assertEqual(self.call('PUT', '/switch', {'on': False, 'why': 'pause'})[0], 200)
            self.assertEqual(self.call('PATCH', '', {'name': 'Garden'})[0], 200)
            self.assertEqual(held, [])
            self.assertEqual([self.call(*way)[0] for way in self.ways()], [422, 422])
        self.assertEqual(held, [False, False])

    def test_a_token_still_cannot_switch_on(self):
        self.check()
        secret = tk.create('t', ['goals:write'], {'core': ['hub-web/']}, path=self.ctx['tokens'])[1]
        self.assertEqual([self.call(*way, secret=secret)[0] for way in self.ways()], [403, 403])


if __name__ == '__main__':
    unittest.main()
