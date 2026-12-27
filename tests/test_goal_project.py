"""A goal can name the project it works on: its planning run reads that repository and every card it opens changes it, not Avalon itself.
A goal without one works on Avalon, as before."""
import _util  # noqa: F401  moves HOME first
import json, os, subprocess, tempfile, unittest
from unittest.mock import patch

import config_store as cs
import goals, goals_plan as gp, projects, quest_requests, quest_runner as qr, requests
from steps import goal_plan as goal_steps
import test_goals_api as api_tests
from avalon import api_tokens as tk

NOW = 1_000_000_000
DRAFT = {'title': 'Count items', 'kind': 'write', 'why': 'wanted', 'what': 'add a count', 'estimate': '$1', 'after': [],
         'contract': {'done_when': 'count() returns the number of items', 'allowed_paths': ['cart/count.py'], 'verify': 'python3 -m unittest'}}


class GoalProject(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.shop = os.path.join(tmp, 'shop')
        os.makedirs(os.path.join(self.shop, 'cart'))
        open(os.path.join(self.shop, 'cart', '__init__.py'), 'w').close()
        for cmd in (['init', '-q', '-b', 'main'], ['add', '-A'], ['-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-qm', 'one']):
            subprocess.run(['git', '-C', self.shop, *cmd], check=True, capture_output=True)
        self.backlog = os.path.join(tmp, 'tasks.json')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': []}, f)
        self.enterContext(patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(tmp, 'private'), 'AVALON_REQUESTS_DIR': os.path.join(tmp, 'requests')}))
        self.enterContext(patch('nightly.BACKLOG', self.backlog))
        cs.write('projects.json', {**cs.read('projects.json', projects.FILE), 'shop': {'repo': self.shop, 'test': 'python3 -m unittest'}}, 't', 'shop')
        self.g = goals.create('A better shop', 'arthur')['id']

    def cards(self):
        return json.load(open(self.backlog))['tasks']

    def opened(self):
        """One planning run with one draft that fits the shop's repository only, opened: (planning card, opened card)."""
        gp.start_run(self.g, 'manual', 'arthur', now=NOW, backlog=self.backlog)
        run = gp.record(self.g, {'questions': [], 'drafts': [DRAFT], 'milestones': []}, 'manual', {}, 0, 'planner', 'plan', now=NOW, backlog=self.backlog)
        self.assertEqual(run['dropped'], [])
        gp.open_draft(self.g, gp.waiting(self.g)[0]['id'], 'arthur', 'open', backlog=self.backlog)
        return self.cards()

    def test_planning_run_and_cards_belong_to_the_goals_project(self):
        goals.patch_settings(self.g, {'project': 'shop'}, 'arthur', 'works on the shop')
        plan_card, card = self.opened()
        self.assertEqual((plan_card['project'], card['project'], card['goal']), ('shop', 'shop', self.g))
        for t in (plan_card, card):                                     # what the runner makes of it: the shop's folder, not Avalon's
            self.assertIsNone(qr._set_project(st := {}, t))
            self.assertEqual(st['repo'], self.shop)
        self.assertIn('project: shop', goal_steps.inputs(self.g, self.backlog)['goal'])

    def test_children_of_its_heavy_card_stay_there(self):
        mom = {'id': 'm1', 'title': 'Big', 'status': 'todo', 'grade': 'heavy', 'project': 'shop',
               'contract': {'done_when': 'x', 'allowed_paths': ['cart/'], 'verify': 'python3 -m unittest'}}
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [mom]}, f)
        with patch.object(qr, 'BACKLOG', self.backlog):
            kid = qr.write_children(mom, [{'title': 'Step', 'grade': 'simple', 'done_when': 'x', 'allowed_paths': ['cart/count.py'],
                                           'verify': 'python3 -m unittest', 'max_diff_lines': 50}], NOW)[0]
        self.assertIsNone(qr._set_project(st := {}, next(t for t in self.cards() if t['id'] == kid)))
        self.assertEqual(st['repo'], self.shop)
        new = quest_requests.child_card(mom, 'r1', 'Again', '', NOW, 'owner:replacement')      # replacement child
        self.assertEqual(new['project'], 'shop')

    def test_goal_without_a_project_works_on_avalon_as_before(self):
        self.assertIsNone(goals.project_of(self.g))
        gp.start_run(self.g, 'manual', 'arthur', now=NOW, backlog=self.backlog)
        self.assertNotIn('project', self.cards()[0])
        kept, dropped = gp.check_plan({'questions': {}, 'milestones': {}, 'drafts': {0: DRAFT}}, [], now=NOW)
        self.assertIn('cart/ does not exist', dropped[0]['reason'])     # Avalon's own repository has no such folder

    def test_unknown_project_is_refused_and_a_removed_one_does_not_lock_the_goal(self):
        with self.assertRaises(cs.SettingsError) as e:
            goals.patch_settings(self.g, {'project': 'shpo'}, 'arthur', 'typo')
        self.assertEqual((e.exception.errors[0]['path'], 'shop' in e.exception.errors[0]['hint']), ('project', True))
        goals.patch_settings(self.g, {'project': 'shop'}, 'arthur', 'works on the shop')
        with patch.object(projects, 'load', return_value={'core': {}}):
            goals.set_switch(self.g, False, 'arthur', 'pause')          # still possible
            goals.patch_settings(self.g, {'weekly_budget': 3}, 'arthur', 'budget')
            run = gp.record(self.g, {'questions': [], 'drafts': [DRAFT], 'milestones': []}, 'manual', {}, 0, 'planner', 'plan', now=NOW, backlog=self.backlog)
        self.assertIn('unknown project', run['dropped'][0]['reason'])
        goals.patch_settings(self.g, {'project': None}, 'arthur', 'back to Avalon')
        self.assertIsNone(goals.project_of(self.g))

    def test_check_step_parks_when_the_project_is_gone(self):
        goals.patch_settings(self.g, {'project': 'shop'}, 'arthur', 'works on the shop')
        with patch.object(projects, 'load', return_value={'core': {}}), patch.object(qr, 'park', side_effect=lambda st, why, now: why):
            self.assertIn('unknown project', goal_steps._step_check({'id': 'p1'}, {'id': 'p1', 'goal': self.g}, {}, None, NOW))


class TokenDrafts(api_tests.Base):
    def test_a_tokens_project_list_is_asked_for_the_drafts_project(self):
        path = self.ctx['tokens']
        tid = tk.create('d', ['quests:create'], {'core': ['cart/']}, path=path)[0]
        with patch.object(requests, 'submit') as submit, self.assertRaises(tk.DraftDenied) as e:
            tk.submit_draft(tid, path, project='shop', allowed_paths=['cart/count.py'], request_id='r', title='t', note='n')
        self.assertIn('project shop', str(e.exception))
        submit.assert_not_called()


if __name__ == '__main__':
    unittest.main()
