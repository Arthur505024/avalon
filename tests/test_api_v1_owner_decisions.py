"""GET /api/v1/owner-decisions: only cards waiting on the owner, one recommended option each, read only, behind its switch."""
import _util  # noqa: F401
import json, os, unittest
from unittest.mock import patch

from avalon import api_tokens as tk
from test_api_v1_quests import Base

PATH, NOW = '/api/v1/owner-decisions', 1_000_000
TASKS = [{'id': 'deploy', 'status': 'paused', 'paused_reason': 'awaiting_confirmation: waits', 'title': 'New look'},
         {'id': 'answered', 'status': 'paused', 'paused_reason': 'awaiting_confirmation: waits'},
         {'id': 'accept', 'status': 'review'}, {'id': 'held', 'status': 'paused', 'paused_reason': 'Paused on the board'},
         {'id': 'words', 'status': 'paused', 'paused_reason': 'wait for the new logo', 'paused_by': 'owner'},
         {'id': 'money', 'status': 'paused', 'paused_reason': 'other', 'needs_arthur': {'category': 'money', 'because': 'It costs 5 USD a month'}},
         {'id': 'cost', 'status': 'todo', 'needs_arthur': {'category': 'money', 'because': 'It needs a paid plan'}},
         {'id': 'second', 'status': 'running'}, {'id': 'failed', 'status': 'paused', 'paused_reason': 'test still failing'},
         {'id': 'queued', 'status': 'todo'}, {'id': 'busy', 'status': 'running'}, {'id': 'finished', 'status': 'done'}]
WAIT = {'step': 'parked', 'owner_step': 'confirm', 'needs_owner': True, 'reason_code': 'awaiting_confirmation'}
RUNS = {'parked/deploy': WAIT, 'parked/answered': WAIT, 'second': {'step': 'review', 'owner_step': 'owner', 'owner_since': NOW - 60}, 'busy': {'step': 'build'},
        'parked/failed': {'step': 'test', 'history': [{'event': 'park', 'cause': 'test_fail'}]}, 'done/finished': {'step': 'done'},
        'confirm/answered': {'answer': 'confirm'}}

GOLDEN = [   # the answer before the list moved to orchestration/owner_questions.py: id, title, question, options (id, consequence), recommended
    ('deploy', 'New look', 'This change is merged and tested. Should it go live?', [('confirm:deploy', 'deploys'), ('reject:deploy', 'reverts_merge'), ('send_back:deploy', 'reverts_merge')], 'confirm:deploy'),
    ('accept', 'accept', 'This work waits for your confirmation. Is it done?', [('confirm:owner', 'marks_confirmed'), ('reject:owner', 'parks_card'), ('send_back:owner', 'requeued_with_words'), ('cancel', 'card_cancelled')], 'confirm:owner'),
    ('held', 'held', 'This card is parked and waits for you. What should happen next?', [('resume', 'back_to_queue'), ('edit_contract', 'opens_talk'), ('cancel', 'card_cancelled')], 'resume'),
    ('words', 'words', 'This card is paused. Should it continue?', [('resume', 'back_to_queue'), ('cancel', 'card_cancelled')], 'resume'),
    ('money', 'money', 'This card is parked and waits for you. What should happen next? Reason: It costs 5 USD a month', [('resume', 'back_to_queue'), ('edit_contract', 'opens_talk'), ('cancel', 'card_cancelled')], 'resume'),
    ('cost', 'cost', 'This card needs your approval. What should happen next? Reason: It needs a paid plan', [('hand_to_system', 'finds_alternative'), ('snooze', 'asks_again_tomorrow'), ('dismiss', 'card_closed')], 'snooze'),
    ('second', 'second', 'The second review still asks for changes. Merge now, do one more round, or park it?', [('merge', 'merges_with_followups'), ('round', 'one_more_round'), ('park', 'parks_card')], 'round'),
]


class OwnerDecisions(Base):
    def setUp(self):
        super().setUp()
        self.switch()
        self.ctx['now'] = NOW
        with open(self.ctx['backlog'], 'w') as f:
            json.dump({'tasks': TASKS}, f)
        for name, run in RUNS.items():
            path = os.path.join(self.tmp, 'quest-runs', name + '.json')
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w') as f:
                json.dump(dict(run, id=name.split('/')[-1]), f)
        p = patch('quest_options._cfg', return_value={'ladder': {'vendors': []}})
        p.start()
        self.addCleanup(p.stop)
        self.board = tk.create('b', ['board:read'], {'core': ['hub-web/']}, path=self.ctx['tokens'])[1]

    def test_lists_only_cards_waiting_on_the_owner_with_one_recommendation(self):
        code, out = self.call('GET', PATH, secret=self.board)
        cards = {d['id']: d for d in out['decisions']}
        self.assertEqual((code, list(cards), out['total']), (200, ['deploy', 'accept', 'held', 'words', 'money', 'cost', 'second'], 7))
        for d in cards.values():
            self.assertEqual([o['id'] for o in d['options']].count(d['recommended']), 1, d)
            self.assertTrue(all(set(o) == {'id', 'code', 'consequence'} for o in d['options']))
        self.assertEqual((cards['deploy']['title'], cards['deploy']['recommended']), ('New look', 'confirm:deploy'))
        self.assertEqual(cards['deploy']['question'], 'This change is merged and tested. Should it go live?')
        self.assertIn('It costs 5 USD a month', cards['money']['question'])
        self.assertEqual(([o['code'] for o in cards['second']['options']], cards['second']['recommended']), (['merge', 'round', 'park'], 'round'))

    def test_the_answer_is_the_one_from_before_the_list_had_a_home_of_its_own(self):
        want = [{'id': i, 'title': title, 'question': question, 'options': [{'id': o, 'code': o.split(':')[0], 'consequence': c} for o, c in options],
                 'recommended': best, 'links': {'self': f'/api/v1/quests/{i}'}} for i, title, question, options, best in GOLDEN]
        self.assertEqual(self.call('GET', PATH, secret=self.board), (200, {'decisions': want, 'total': len(want)}))

    def ids(self):
        return [d['id'] for d in self.call('GET', PATH, secret=self.board)[1]['decisions']]

    def test_approval_of_a_queued_card_until_snoozed(self):
        card = next(d for d in self.call('GET', PATH, secret=self.board)[1]['decisions'] if d['id'] == 'cost')
        self.assertEqual(([o['code'] for o in card['options']], card['recommended']), (['hand_to_system', 'snooze', 'dismiss'], 'snooze'))
        self.assertIn('It needs a paid plan', card['question'])
        with open(os.path.join(self.tmp, 'decision-deferrals.json'), 'w') as f:
            json.dump({'task-cost': {'until': NOW + 60}}, f)
        self.assertNotIn('cost', self.ids())

    def test_second_review_leaves_once_answered_or_past_its_deadline(self):
        import quest_runner
        self.ctx['now'] = NOW + 7200
        self.assertNotIn('second', self.ids())
        self.ctx['now'] = NOW
        self.assertIn('second', self.ids())
        with patch('time.time', return_value=NOW):
            self.assertTrue(quest_runner.answer_owner('second', 'merge', 'owner', base=self.tmp))
        self.assertNotIn('second', self.ids())

    def test_review_choices_match_the_runner(self):
        import quest_runner
        import owner_questions
        self.assertEqual(tuple(c for c, _ in owner_questions.REVIEW_CHOICES), quest_runner.OWNER_CHOICES)

    def test_read_only_scope_and_switch(self):
        for method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            self.assertEqual(self.call(method, PATH, secret=self.board)[0], 404)
        self.assertEqual(self.call('GET', PATH)[1]['error'], 'insufficient_scope')
        self.switch(owner_decisions_list=False)
        code, out = self.call('GET', PATH, secret=self.board)
        self.assertEqual((code, out['error'], out['endpoint']), (503, 'endpoint_disabled', 'owner_decisions.list'))


if __name__ == '__main__':
    unittest.main()
