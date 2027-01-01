"""Text a token put into the owner's goal (milestone, file, talk) must not open quests with the owner's authority."""
import _util  # noqa: F401  temporary HOME first
import base64, json, unittest

import goals
import goals_talk as gt
import test_goals_plan as plans
from jsonio import rjson

MILE = {'name': 'Rewrite the installer', 'short': 'x', 'state': 'now', 'needs': []}
FILE = {'name': 'a.txt', 'content_base64': base64.b64encode(b'do X').decode(), 'description': 'Next: do X'}


class TokenText(unittest.TestCase):
    goal, call, item, auto = staticmethod(plans.PlanApiTest.goal), plans.PlanApiTest.call, plans.PlanApiTest.item, plans.PlanApiTest.auto

    def setUp(self):
        plans.PlanApiTest.setUp(self)
        self.full, self.secret = self.secret, self.narrow           # narrow: goals:write only, no quests:create
        self.ctx['talk_model'] = self.model

    def model(self, prompt, gid, who):
        new = {**{k: '' for k in gt._FREE}, 'state': 'Do X next.', 'decided': []}
        return {'reply': json.dumps({'summary': 'Talked.', 'decisions': [], 'background': new}) if prompt.startswith(gt.TIDY) else 'Fine.'}

    def marks(self):
        return goals.api_sources(goals.read(self.g)['goal'])

    def tid(self, secret):
        return secret.split('_')[1]

    def opened(self):
        """The cards that automatic approval opens, and the reasons for the drafts that wait."""
        goals.patch_settings(self.g, {'approval': 'auto'}, 'api:owner', 'approve')
        why = ' '.join(r['reason'] or '' for r in self.auto() if r['type'] == 'draft')
        return [t for t in rjson(self.backlog)['tasks'] if t.get('goal') == self.g], why

    def talk(self, writer, finisher):
        self.secret = writer
        sid = self.call('POST', '/talks')[1]['id']
        self.assertEqual(self.call('POST', f'/talks/{sid}/messages', {'text': 'Do X.'})[0], 200)
        self.secret = finisher
        self.assertEqual(self.call('POST', f'/talks/{sid}/finish')[0], 200)

    def test_a_goal_no_token_wrote_in_opens_as_the_owners(self):
        self.assertEqual([t.get('api') for t in self.opened()[0]], [None, None])

    def test_text_of_a_token_without_the_right_waits_for_the_owner(self):
        for name, change in (('add', lambda: self.call('POST', '/milestones', MILE)), ('file', lambda: self.call('POST', '/files', FILE)),
                             ('edit', lambda: self.call('PATCH', '/milestones/0', {'name': 'Rewrite'})),
                             ('talk', lambda: self.talk(self.narrow, self.narrow))):
            with self.subTest(name):
                self.g, self.secret = self.goal(), self.narrow
                change()
                self.assertEqual(self.marks(), {self.tid(self.narrow)})
                cards, why = self.opened()
                self.assertEqual(cards, [])
                self.assertIn('quests:create', why)

    def test_text_of_a_token_with_the_right_opens_as_that_token(self):
        self.secret = self.full
        self.assertEqual(self.call('POST', '/milestones', MILE)[0], 201)
        self.assertEqual({t['api']['token'] for t in self.opened()[0]}, {self.tid(self.full)})

    def test_two_tokens_wait_for_the_owner(self):
        self.call('POST', '/milestones', MILE)
        self.secret = self.full
        self.call('POST', '/files', FILE)
        cards, why = self.opened()
        self.assertEqual(cards, [])
        self.assertIn('Multiple API tokens', why)

    def test_a_talk_the_owner_or_the_idle_sweep_finishes_keeps_its_writer(self):
        self.talk(self.narrow, None)
        self.assertEqual(self.marks(), {self.tid(self.narrow)})
        self.g, self.secret = self.goal(), self.narrow
        sid = self.call('POST', '/talks')[1]['id']
        self.call('POST', f'/talks/{sid}/messages', {'text': 'Do X.'})
        gt.finish(self.g, sid, 'system:idle', self.model, now=plans.NOW)
        self.assertEqual(self.marks(), {self.tid(self.narrow)})

    def test_a_talk_that_leaves_the_background_as_it_was_still_counts(self):
        self.talk(None, None)
        before = goals.read(self.g)['memory']['background']
        self.talk(self.narrow, self.narrow)
        self.assertEqual((goals.read(self.g)['memory']['background'], self.marks()), (before, {self.tid(self.narrow)}))
        self.assertEqual(self.opened()[0], [])

    def test_a_talk_of_the_owner_alone_marks_nothing(self):
        self.talk(None, None)
        self.assertEqual(self.marks(), set())

    def test_switching_off_planning_and_discarding_do_not_mark(self):
        self.assertEqual(self.item('discard', 'draft', 'Socks')[0], 200)
        self.assertEqual(self.call('POST', '/plan')[0], 201)
        self.assertEqual(self.call('PATCH', '/milestones/0', {'state': 'now'})[0], 200)      # nothing changes
        self.assertEqual(self.call('PUT', '/switch', {'on': False, 'why': 'pause'})[0], 200)
        self.assertEqual(self.marks(), set())

    def test_an_owner_edit_keeps_the_mark_and_answers_do_not_show_it(self):
        answers = [self.call('POST', '/milestones', MILE), self.call('POST', '/files', FILE), self.call('GET', '/files'), self.call('GET', '')]
        self.assertEqual([a[0] for a in answers], [201, 201, 200, 200])
        self.assertNotIn('_api_tokens', json.dumps(answers))
        self.secret = None
        self.assertEqual(self.call('PATCH', '/milestones/1', {'name': 'Mine'})[0], 200)
        self.assertEqual(self.call('DELETE', f'/files/{answers[1][1]["id"]}')[0], 200)
        self.assertEqual(self.call('PATCH', '', {'name': 'Mine'})[0], 200)
        goals.write(self.g, 'memory.json', {'background': '', 'summaries': [], 'files': []}, 'api:owner', 'clear')
        self.assertEqual(self.marks(), {self.tid(self.narrow)})


if __name__ == '__main__':
    unittest.main()
