"""Cards that grow out of a goal's quest (children of a heavy one, its fix and replacement children, follow-ups) stay in that goal and project:
their spend counts in the weekly budget, the goal's switch holds them and its vendor limits apply."""
import _util  # noqa: F401  replaces HOME first
import json, os, unittest
from unittest import mock

import goals, quest_requests, quest_runner as qr, requests
import test_quest_runner as T


class Inherited(T.Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(os.path.dirname(self.backlog), 'private'),
                                                       'AVALON_REQUESTS_DIR': os.path.join(os.path.dirname(self.backlog), 'requests')}))
        self.g = goals.create('Run a marathon', 'arthur')['id']
        goals.add_milestone(self.g, {'name': 'Base', 'short': 'base', 'state': 'now', 'needs': []}, 'arthur', 'setup')
        self.mom = T.task(grade='heavy', goal=self.g, milestone=0, project='shop')
        self.write([self.mom])

    def write(self, tasks):
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': tasks}, f)

    def tasks(self):
        return json.load(open(self.backlog))['tasks']

    def test_children_of_a_heavy_quest_stay_in_goal_and_project(self):
        kid = qr.write_children(self.mom, [T.CARD], T.NOW)[0]
        card = next(t for t in self.tasks() if t['id'] == kid)
        self.assertEqual((card.get('goal'), card.get('milestone'), card.get('project')), (self.g, 0, 'shop'))
        rows = [{'request': kid, 'ts': T.NOW, 'to': 'claude', 'usd': 50}]
        out = goals.check_budgets(self.tasks(), T.NOW, rows, lambda r: (r['usd'], 'test'), state_dir=os.path.dirname(self.backlog))
        self.assertEqual([n['spent'] for n in out], [50])                       # the breaker sees what the children spend
        self.assertIsNotNone(goals.hold(card))                                  # and now holds them

    def test_the_goals_vendor_limit_applies_to_children(self):
        goal = goals.read(self.g)['goal']
        goals.write(self.g, 'goal.json', {**goal, 'vendors': ['gemini']}, 'arthur', 'only gemini')
        kid = qr.write_children(self.mom, [T.CARD], T.NOW)[0]
        gid = goals.goal_of(next(t for t in self.tasks() if t['id'] == kid))
        self.assertEqual(goals.vendor_allowed(gid, 'claude'), (False, 'goal_vendor_not_allowed'))

    def test_fix_child_stays_in_goal_and_project(self):
        kid = qr.write_fix_child(self.mom, 'page is empty', 1, T.CFG, T.NOW)
        card = next(t for t in self.tasks() if t['id'] == kid)
        self.assertEqual((card.get('goal'), card.get('milestone'), card.get('project')), (self.g, 0, 'shop'))

    def test_replacement_child_stays_in_goal_and_project(self):
        old = T.task(id='old1', parent=self.mom['id'])
        req = quest_requests._Move.__new__(quest_requests._Move)
        req.tasks, req.now = {self.mom['id']: self.mom, 'old1': old}, T.NOW
        card = req._replacement(self.mom['id'], 'old1', 'again')
        self.assertEqual((card.get('goal'), card.get('milestone'), card.get('project')), (self.g, 0, 'shop'))

    def follow(self, parent):
        st = {'id': 't1', 'merge_sha': 'abc', 'followups': [{'text': 'BLOCKER: docs/demo-mode.md lacks a line (could be a follow-up)', 'files': ['docs/demo-mode.md']}]}
        said = []
        requests.open_followups(st, parent, T.NOW, self.backlog, lambda *a: said.append(a), lambda *a: said.append(a))
        return next((t for t in self.tasks() if t.get('followup_of') == 't1'), said)

    def test_follow_up_card_stays_in_the_goal(self):
        parent = T.task(goal=self.g, milestone=0)
        self.write([parent])
        card = self.follow(parent)
        self.assertEqual((card.get('goal'), card.get('milestone')), (self.g, 0))

    def test_follow_up_is_still_opened_when_the_goal_is_gone(self):
        parent = T.task(goal='gone', milestone=3)
        self.write([parent])
        card = self.follow(parent)
        self.assertEqual((card.get('followup_of'), card.get('goal')), ('t1', None))

    def test_follow_up_keeps_the_goal_when_only_the_milestone_is_gone(self):
        parent = T.task(goal=self.g, milestone=7)
        self.write([parent])
        card = self.follow(parent)
        self.assertEqual((card.get('goal'), card.get('milestone')), (self.g, None))


if __name__ == '__main__':
    unittest.main()
