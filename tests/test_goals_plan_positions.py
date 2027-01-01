"""A draft that names a milestone position the goal does not have is dropped with that reason; an old one still waiting never blocks a reorder."""
import _util  # noqa: F401  replaces HOME first
import json, os, unittest

import goals, goals_plan as gp
import test_goals_plan as P
from steps import goal_plan as goal_steps


class Positions(unittest.TestCase):
    def setUp(self):
        P.GoalsPlanTest.setUp(self)
        self.g = goals.create('Run a marathon', 'arthur')['id']
        for n in 'AB':
            goals.add_milestone(self.g, {'name': n, 'short': n, 'state': 'now', 'needs': []}, 'arthur', 'setup')
        self.reorder = {'action': 'reorder', 'order': [1, 0], 'reason': 'r'}

    def test_draft_past_the_last_milestone_is_dropped(self):
        run = gp.record(self.g, {'drafts': [{**P.D, 'milestone': 5}]}, 'manual', {}, 0, 'p', 'x', now=P.NOW)
        self.assertEqual(gp.waiting(self.g), [])
        self.assertIn('milestone 5 is not a position', run['dropped'][0]['reason'])

    def test_a_milestone_added_during_the_run_does_not_make_a_bad_position_good(self):
        now = goals.milestones_of(self.g)
        plan = json.loads(goal_steps.remap(json.dumps({'drafts': [{**P.D, 'milestone': 1}]}), [['A', 'A']], now))
        self.assertIn('not a position', gp.parse(plan, len(now))[1][0]['reason'])

    def test_an_old_waiting_draft_with_a_bad_position_does_not_block_a_reorder(self):
        gp.record(self.g, {'drafts': [P.D], 'milestones': [self.reorder]}, 'manual', {}, 0, 'p', 'x', now=P.NOW)
        p = os.path.join(goals.goals_dir(), self.g, gp.FILE)
        with open(p) as f:
            doc = json.load(f)
        next(w for w in doc['waiting'] if w['type'] == 'draft')['item']['milestone'] = 5
        with open(p, 'w') as f:
            json.dump(doc, f)
        gp.accept_milestone_change(self.g, next(w['id'] for w in gp.waiting(self.g) if w['type'] == 'milestone'), 'arthur', 'ok')
        self.assertEqual([m['name'] for m in goals.milestones_of(self.g)], ['B', 'A'])

    def test_a_milestone_added_and_moved_after_the_proposal_keeps_its_place(self):
        for to, want in ((0, ['C', 'B', 'A']), (1, ['B', 'C', 'A'])):
            with self.subTest(to=to):
                self.setUp()
                gp.record(self.g, {'drafts': [{**P.D, 'milestone': 0}], 'milestones': [self.reorder, {'action': 'mark', 'index': 1, 'state': 'done', 'reason': 'r'}]},
                          'manual', {}, 0, 'p', 'x', now=P.NOW)
                goals.add_milestone(self.g, {'name': 'C', 'short': 'C', 'state': 'now', 'needs': [0]}, 'arthur', 'more')
                goals.edit_milestone(self.g, 2, {'position': to}, 'arthur', 'move')
                draft, swap, mark = [w['id'] for w in gp.waiting(self.g)]
                gp.accept_milestone_change(self.g, swap, 'arthur', 'ok')
                self.assertEqual([m['name'] for m in goals.milestones_of(self.g)], want)
                self.assertEqual([w['item'].get('milestone', w['item'].get('index')) for w in gp.waiting(self.g)], [want.index('A'), want.index('B')])
                self.assertEqual(goals.milestones_of(self.g)[want.index('C')]['needs'], [want.index('A')])
                gp.accept_milestone_change(self.g, mark, 'arthur', 'ok')
                self.assertEqual(goals.milestones_of(self.g)[want.index('B')]['state'], 'done')


if __name__ == '__main__':
    unittest.main()
