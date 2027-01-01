"""The weekly budget breaker and the off switch work for every goal, also beside (or inside) a goal whose files are not as they should be."""
import _util  # noqa: F401  replaces HOME first
import contextlib, io, json, os, shutil, tempfile, unittest
from unittest.mock import patch

import goals

NOW = 1_800_000_000                                     # pinned; the middle of a week


class BreakerIsolated(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.enterContext(patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'private')}))
        self.first, self.other = (goals.create(s, 'arthur')['id'] for s in ('A first goal', 'Ship the garden app'))     # checked in this order
        self.good = goals.read(self.first)['goal']
        self.tasks = [{'id': 'F', 'goal': self.first}, {'id': 'O', 'goal': self.other}]
        self.rows = [{'request': q, 'ts': NOW - 100, 'to': 'claude', 'usd': 6} for q in ('F', 'O')]

    def raw(self, text=None, **change):
        with open(os.path.join(goals.goals_dir(), self.first, 'goal.json'), 'w') as f:
            f.write(json.dumps({**self.good, **change}) if text is None else text)

    def trip(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            out = goals.check_budgets(self.tasks, NOW, self.rows, lambda r: (r['usd'], 'test'), state_dir=self.tmp)
        return {n['goal'] for n in out}, err.getvalue()

    def test_a_goal_without_a_budget_uses_the_default_and_does_not_stop_the_others(self):
        self.raw(weekly_budget=None)
        self.assertEqual(self.trip(), ({self.first, self.other}, ''))
        self.assertFalse(goals.read(self.first)['goal']['on'])

    def test_a_broken_goal_is_named_and_does_not_stop_the_others(self):
        for broken in ({'conversation': 'what'}, {'weekly_budget': 'two'}, {'text': '{"id": '}, {'text': '[]'}):    # against the schema, then not a goal at all
            with self.subTest(broken):
                if not goals.read(self.other)['goal']['on']:
                    goals.set_switch(self.other, True, 'arthur', 'again')
                self.raw(**broken)
                hit, err = self.trip()
                self.assertEqual(hit, {self.other})
                self.assertIn(f'budget check of goal {self.first} failed, its budget is NOT enforced', err)

    def test_a_goal_that_lost_its_main_file_is_named(self):
        os.remove(os.path.join(goals.goals_dir(), self.first, 'goal.json'))
        os.makedirs(os.path.join(goals.goals_dir(), 'empty'))
        hit, err = self.trip()
        self.assertEqual(hit, {self.other})
        self.assertEqual([x.split(' failed')[0] for x in err.splitlines()], [f'budget check of goal {self.first}'])     # not _all.json, not the empty folder

    def test_a_budget_raised_during_the_check_counts(self):
        real, raised = goals.week_spend, []

        def spend(gid, *a):
            out = real(gid, *a)
            if gid == self.first and not raised:
                raised.append(goals.patch_settings(gid, {'weekly_budget': 10}, 'arthur', 'more'))
            return out
        with patch.object(goals, 'week_spend', spend):
            self.assertEqual(self.trip(), ({self.other}, ''))
        g = goals.read(self.first)['goal']
        self.assertEqual((len(raised), g['on'], g['weekly_budget']), (1, True, 10))
        with open(os.path.join(self.tmp, goals.NOTICES)) as f:
            self.assertEqual([json.loads(x)['goal'] for x in f], [self.other])

    def test_a_goal_over_one_of_its_limits_can_still_be_switched_off(self):
        goals.put_instructions(self.first, 'word ' * 600, 'arthur', 'long')
        self.raw(limits={**goals.LIMITS, 'instructions': 300})                  # as if the estimate or the limit had changed since
        self.assertEqual(self.trip(), ({self.first, self.other}, ''))           # by the budget
        goals.set_switch(self.first, True, 'arthur', 'go on')
        goals.set_switch(self.first, False, 'arthur', 'stop')                   # by the owner
        self.assertEqual(goals.switch_state(goals.read(self.first)['goal'])['reason'], 'owner')
        with self.assertRaises(goals.cs.SettingsError):                         # a new limit below what is there is still refused
            goals.patch_settings(self.first, {'limits': {'instructions': 400}}, 'arthur', 'lower')


if __name__ == '__main__':
    unittest.main()
