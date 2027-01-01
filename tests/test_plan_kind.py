"""Where the cards of an approved plan go (steps/plan_kind.py): into the goal and project of the plan card, or where the draft itself says."""
import _util  # noqa: F401  replaces HOME first
import json, os, unittest
from unittest import mock

import goals, quest_runner as qr
from steps import plan_kind
import test_pipelines_report_plan as P
from test_pipelines_report_plan import ONE, TWO
from test_quest_runner import NOW, plan_text, task


class Places(P.Base):
    go, decide, cards = P.PlanKind.go, P.PlanKind.decide, P.PlanKind.cards

    def setUp(self):
        super().setUp()
        self.t = task(kind='plan')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [self.t]}, f)
        self.enterContext(mock.patch('rules.proposals._mode', side_effect=lambda: self.mode))
        qr.start(self.t, self.cfg, NOW)
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(os.path.dirname(self.backlog), 'private')}))
        self.mode = 'auto'
        self.g, self.other = (goals.create(name, 'arthur')['id'] for name in ('Run a marathon', 'Learn to sail'))
        for gid in (self.g, self.other):
            goals.add_milestone(gid, {'name': 'Base', 'short': 'base', 'state': 'now', 'needs': []}, 'arthur', 'setup')
        goals.add_milestone(self.g, {'name': 'Race', 'short': 'race', 'state': 'next', 'needs': [], 'quests': ['t1']}, 'arthur', 'setup')

    def edit(self, **fields):
        with open(self.backlog) as f:
            d = json.load(f)
        next(t for t in d['tasks'] if t['id'] == 't1').update(fields)
        with open(self.backlog, 'w') as f:
            json.dump(d, f)

    def spawn(self, *drafts):
        """The whole pipeline for these drafts; {title: (goal, milestone, project)} of the new cards."""
        self.go(0, plan_text(list(drafts))), self.go()
        while (qr.load('t1') or {}).get('step') in ('approve', 'spawn'):
            self.assertTrue(self.go()[0], 'waits for an approval')
        return self.places()

    def places(self):
        return {t['title']: (t.get('goal'), t.get('milestone'), t.get('project')) for t in self.cards().values() if t.get('planned_by') == 't1'}

    def test_cards_of_a_listed_plan_stay_in_its_goal(self):
        self.assertEqual(self.spawn(ONE, TWO), dict.fromkeys((ONE['title'], TWO['title']), (self.g, 1, None)))
        for card in (t for t in self.cards().values() if t.get('planned_by')):
            self.assertIsNone(goals.hold(card))
            goals.set_switch(self.g, False, 'arthur', 'stop')
            self.assertEqual(goals.hold(card)[1]['goal'], self.g)
            goals.set_switch(self.g, True, 'arthur', 'go on')

    def test_a_goal_and_a_project_written_in_a_draft_win(self):
        cards = [dict(ONE, goal=self.other, milestone=0), dict(TWO, project='side'), dict(ONE, title='Third', goal=self.other), dict(ONE, title='Fourth', goal='gone', milestone=0),
                 dict(ONE, title='Fifth', goal=self.g), dict(ONE, title='Sixth', goal=self.g, milestone=0)]
        plan_kind.write_cards({'id': 't1'}, self.t, cards, NOW)
        self.assertEqual(self.places(), {ONE['title']: (self.other, 0, None), TWO['title']: (self.g, 1, 'side'), 'Third': (self.other, None, None),
                                         'Fourth': (self.g, 1, None), 'Fifth': (self.g, 1, None), 'Sixth': (self.g, 0, None)})

    def test_a_draft_for_another_goal_or_project_waits_for_the_owner_in_every_mode(self):
        for mode in ('auto', 'model'):
            for there in ({'goal': self.other}, {'project': 'side'}):
                with self.subTest(mode=mode, there=there), mock.patch('rules.proposals._review_vendor', side_effect=AssertionError('no model decides this')):
                    self.mode = mode
                    st = {'id': 't1', 'step': 'approve', 'round': 1, 'history': [], 'draft': json.dumps({'cards': [dict(ONE, **there)]})}
                    self.assertTrue(plan_kind._elsewhere(st, self.t, self.cfg))
                    with mock.patch.object(qr, 'save'):
                        self.assertIsNone(plan_kind._decision(st, NOW, plan_kind._elsewhere(st, self.t, self.cfg)))
        self.assertFalse(plan_kind._elsewhere({'id': 't1', 'draft': json.dumps({'cards': [ONE, dict(TWO, goal=self.g, project='core')]})}, self.t, self.cfg))
        self.mode = 'auto'
        self.go(0, plan_text([dict(ONE, goal=self.other)])), self.go()
        self.assertEqual(self.go(), (None, 'approve'))
        self.decide()
        self.go(), self.go()
        self.assertEqual(self.places(), {ONE['title']: (self.other, None, None)})

    def test_a_plan_card_that_moves_after_the_approval_needs_the_owner_again(self):
        draft = plan_text([TWO, dict(ONE, goal=self.g)])
        self.go(0, draft), self.go()
        self.assertEqual(self.go()[1], 'spawn')                                 # auto: the draft names the goal of the plan card
        self.edit(goal=self.other)                                              # the scheduler still holds the card as it was
        self.assertEqual(self.go()[1], 'approve')
        self.assertEqual((self.places(), plan_kind.approved(qr.load('t1'))), ({}, False))       # not even the card that stays
        self.assertEqual(self.go(), (None, 'approve'))
        self.decide()
        self.assertEqual(self.go()[1], 'spawn')
        self.go()
        self.assertEqual(self.places(), {TWO['title']: (self.other, None, None), ONE['title']: (self.g, None, None)})

    def test_an_approval_of_the_owner_holds_when_the_plan_card_moves(self):
        self.mode = 'manual'
        self.go(0, plan_text([dict(ONE, goal=self.g)])), self.go(), self.decide()
        self.assertEqual(self.go()[1], 'spawn')
        self.edit(goal=self.other)
        self.go()
        self.assertEqual(self.places(), {ONE['title']: (self.g, None, None)})

    def test_the_approval_list_names_the_other_goal_or_project(self):
        from avalon import rule_proposals
        st = {'id': 't1', 'draft': json.dumps({'cards': [ONE, dict(TWO, goal=self.other, project='side')]})}
        with mock.patch.object(plan_kind, 'waiting', return_value=[('t1', st)]):
            self.assertEqual(rule_proposals._plans()[0]['cards'], [ONE['title'], f'{TWO["title"]} (goal: {self.other}) (project: side)'])

    def test_an_unknown_project_in_a_draft_goes_back_to_the_planner(self):
        for name in ('nowhere', '', 7, ['core']):
            probs = plan_kind.problems({'id': 't1', 'draft': json.dumps({'cards': [dict(ONE, project=name)]})}, self.t, self.cfg)[1]
            self.assertEqual((len(probs), 'unknown project' in probs[0]), (1, True), probs)

    def test_the_goal_the_plan_card_has_now_counts(self):
        self.edit(goal=self.other, milestone=0)                                 # while the scheduler still holds the card as it was
        plan_kind.write_cards({'id': 't1'}, self.t, [ONE], NOW)
        self.assertEqual(self.places(), {ONE['title']: (self.other, 0, None)})
        self.edit(goal=self.g, milestone=1)
        plan_kind.write_cards({'id': 't1'}, self.t, [ONE], NOW)                 # a second run changes no card that is there
        self.assertEqual(self.places(), {ONE['title']: (self.other, 0, None)})

    def test_a_missing_or_broken_goal_never_stops_the_cards(self):
        with open(os.path.join(goals.goals_dir(), self.g, 'milestones.json'), 'w') as f:
            f.write('{"milestones": [')
        self.assertEqual(self.spawn(dict(ONE, goal='gone')), {ONE['title']: (None, None, None)})

    def test_a_plan_of_no_goal_passes_on_none(self):
        goals.edit_milestone(self.g, 1, {'quests': []}, 'arthur', 'setup')
        self.assertEqual(self.spawn(ONE), {ONE['title']: (None, None, None)})


if __name__ == '__main__':
    unittest.main()
