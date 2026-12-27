"""A goal never plans the same work twice: what already waits for the owner, and cards outside every milestone, are shown to the planner and refused a second time."""
import _util  # noqa: F401  replaces HOME first
import json, os, pathlib, unittest

import goals, goals_plan as gp
import test_goals_plan as P
from steps import goal_plan as goal_steps

D, M, NOW, Q = P.D, P.M, P.NOW, P.Q


class PlanRepeat(unittest.TestCase):
    def setUp(self):
        P.GoalsPlanTest.setUp(self)
        self.g = goals.create('Run a marathon', 'arthur')['id']
        goals.add_milestone(self.g, {'name': 'Base', 'short': 'base', 'state': 'now', 'needs': []}, 'arthur', 'setup')

    def run_plan(self, i=0, **k):
        plan = {'questions': [Q], 'drafts': [{**D, 'contract': {**D['contract'], 'allowed_paths': ['docs/demo-mode.md']}}], 'milestones': [M], **k}
        return gp.record(self.g, plan, 'manual', {}, 0, 'planner', 'x', now=NOW + i, backlog=self.backlog)

    def test_a_second_run_does_not_leave_the_same_items_waiting_again(self):
        self.run_plan()
        second = self.run_plan(60, questions=[{**Q, 'text': ' which  day works?'}])
        self.assertEqual([w['type'] for w in gp.waiting(self.g)], ['question', 'draft', 'milestone'])
        self.assertEqual(second['proposed'], [])
        self.assertEqual({d['type'] for d in second['dropped']}, {'question', 'draft', 'milestone'})
        self.assertTrue(all('already waits' in d['reason'] for d in second['dropped']), second['dropped'])

    def test_the_owner_cannot_open_the_same_work_twice(self):
        self.run_plan()
        self.run_plan(60)
        cards = [gp.open_draft(self.g, w['id'], 'arthur', 'go', backlog=self.backlog, state_dir=os.path.join(self.tmp, 'requests'))
                 for w in gp.waiting(self.g) if w['type'] == 'draft']
        self.assertEqual(len(cards), 1)

    def test_a_milestone_that_exists_is_not_added_again(self):
        run = self.run_plan(milestones=[{'action': 'add', 'name': 'base', 'short': 'b', 'reason': 'r'}])
        self.assertIn('already is a milestone', run['dropped'][0]['reason'])

    def test_the_planner_sees_waiting_items_and_cards_without_a_milestone(self):
        self.run_plan()
        pathlib.Path(self.backlog).write_text(json.dumps({'tasks': [
            {'id': 'aaaa1111', 'title': 'Draw the route map', 'status': 'done', 'goal': self.g},
            {'id': 'bbbb2222', 'title': 'Unrelated', 'status': 'done'}]}))
        text = '\n'.join(goal_steps.inputs(self.g, self.backlog).values())
        self.assertIn('Draw the route map [done]', text)
        self.assertIn('Buy shoes', text)
        self.assertIn('Which day works?', text)
        self.assertNotIn('Unrelated', text)


if __name__ == '__main__':
    unittest.main()
