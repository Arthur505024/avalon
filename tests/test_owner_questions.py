"""One list of what waits for the owner (orchestration/owner_questions.py, GET /api/ui/waiting): every card in exactly one group, what he put
off is no question, and each question says what silence does, what it holds up and which answers are final."""
import _util  # noqa: F401
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import owner_questions as oq
import quest_board
import quest_options
import quest_runner
from steps import review
from avalon import decisions, ui_routes

NOW = 1_800_000_000
CONFIRM = {'step': 'parked', 'owner_step': 'confirm', 'needs_owner': True, 'reason_code': 'awaiting_confirmation', 'confirm_since': NOW - 7200,
           'confirm_links': ['/design/x.html', 'https://example.com/a', 'javascript:alert(1)']}


class OwnerQuestions(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tasks, self.parked, self.queued, self.deploy = [], [], [], []
        self.enterContext(patch.object(quest_options, '_cfg', return_value={'ladder': {'vendors': []}, 'review': {'owner_default_h': 2}}))

    def card(self, qid, status='paused', run=None, where='parked', **extra):
        self.tasks.append({'id': qid, 'title': f'Card {qid}', 'status': status, 'priority': 'P2', **extra})
        if run is not None:
            path = self.state / 'quest-runs' / where / f'{qid}.json'
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({'id': qid, **run}))

    def stuck(self, qid, cause='test_fail', reason='cap_reached', **extra):
        self.card(qid, run={'step': 'test', 'wt': 'w', 'history': [{'event': 'launch', 'step': 'build', 'agent': 'x'}, {'event': 'park', 'cause': cause, 'ts': NOW - 500}]},
                  paused_reason=extra.pop('paused_reason', 'tests failed'), **extra)
        self.parked.append({'id': qid, 'holder': {'who': 'avalon', 'reason': reason}})

    def ask(self, now=NOW):
        (self.state / 'tasks.json').write_text(json.dumps({'tasks': self.tasks}))
        (self.state / 'quest-board.json').write_text(json.dumps({'lanes': {'parked': self.parked, 'queued': self.queued, 'deploy': self.deploy}}))
        with patch('time.time', return_value=now):
            code, got = ui_routes.READS['waiting'](ui_routes.Site(str(self.state), str(self.state / 'tasks.json'), '', None), 'owner', '')
        self.assertEqual(code, 200)
        json.dumps(got)
        return got

    def one_of_each(self):
        self.card('look', run=CONFIRM)
        self.card('accept', status='review')
        self.card('second', status='running', where='', run={'step': 'review', 'owner_step': 'owner', 'owner_since': NOW - 60, 'owner_question': {'why': review.OWNER_WHY['chain'], 'blockers': ['The date is wrong', '']}})
        self.card('money', status='todo', needs_arthur={'category': 'money', 'because': 'It needs a paid plan'})
        self.card('spend', paused_reason='other', needs_arthur={'category': 'money', 'because': 'It costs 5 USD a month'})
        self.card('mom', paused_reason='child cancelled: kid', paused_by='owner', children=['kid', 'kid2'])
        self.card('kid', status='done', closed_as='cancelled', parent='mom')
        self.card('kid2', status='todo', parent='mom')
        self.stuck('stuck')
        self.card('later', paused_reason={'owner': 'arthur', 'text': 'Later: after the holidays'})
        self.card('mine', paused_reason='wait for the logo', paused_by='owner')
        self.card('board', paused_reason='Paused on the board')
        self.card('blocked', paused_reason='x', blocked_on={'owner': 'arthur', 'text': 'He brings the hardware'})
        self.card('retry', paused_reason='tests failed', run={'step': 'test', 'history': [{'event': 'park', 'cause': 'test_fail'}]})
        self.parked.append({'id': 'retry', 'holder': {'who': 'auto', 'reason': 'retry'}})
        self.stuck('follower', reason='predecessor_stuck')
        self.card('live', status='done', where='done', run={'step': 'done'})
        self.card('busy', status='running', where='', run={'step': 'build'})
        self.card('queued', status='todo')

    def test_every_card_is_in_one_group_and_what_he_put_off_is_no_question(self):
        self.one_of_each()
        got = self.ask()
        asked, held = {q['quest']['id']: q for q in got['asked']}, [c['quest']['id'] for c in got['on_hold']['cards']]
        self.assertEqual({k: (q['kind'], q['code'], q['params']) for k, q in asked.items()}, {
            'look': ('confirm', 'confirm.deploy', {}), 'accept': ('confirm', 'confirm.owner', {}), 'second': ('review', 'review.chain', {}),
            'money': ('approval', 'approval.money', {'category': 'money'}), 'spend': ('parked', 'parked.approval', {'category': 'money'}),
            'mom': ('child', 'child', {'child': 'kid'}), 'stuck': ('parked', 'parked.test_fail', {})})
        self.assertEqual((held, got['on_hold']['count']), (['later', 'mine', 'board', 'blocked'], 4))
        self.assertEqual(len(got['asked']), len(asked))
        self.assertEqual({q['kind'] for q in got['asked']}, set(got['covers']))
        self.assertEqual(got['not_covered'], ['goals', 'signins', 'rules', 'handed_over'])
        self.assertEqual((asked['second']['said'], asked['money']['said'], got['on_hold']['cards'][0]['said']),
                         (['The date is wrong'], ['It needs a paid plan'], ['Later: after the holidays']))
        self.assertEqual((asked['look']['links'], asked['look']['since'], asked['stuck']['since']), (['/design/x.html', 'https://example.com/a'], NOW - 7200, NOW - 500))
        for q in got['asked']:
            self.assertEqual(sum(o['recommended'] for o in q['options']), 1, q['quest']['id'])

    def test_what_happens_without_an_answer(self):
        self.one_of_each()
        asked = {q['quest']['id']: q for q in self.ask()['asked']}
        self.assertEqual((asked['second']['without_answer'], asked['second']['answer_by']), ({'code': 'one_more_round', 'at': NOW - 60 + 7200}, NOW - 60 + 7200))
        self.assertEqual({k: q['without_answer'] for k, q in asked.items() if k != 'second'}, dict.fromkeys(set(asked) - {'second'}, {'code': 'nothing', 'at': None}))
        self.assertNotIn('second', [q['quest']['id'] for q in self.ask(NOW - 60 + 7200)['asked']])            # the question closed by itself

    def test_the_most_urgent_first_then_what_holds_up_the_most(self):
        self.card('look', run=CONFIRM)
        self.card('look2', run=dict(CONFIRM, confirm_since=NOW - 9000))
        self.stuck('chain')
        self.stuck('repair', incident='site-7', source='heal')
        self.stuck('undone', paused_reason=f'tests on main after merge failed (1); {"test_x " * 60}; REVERT FAILED: conflicts in a.py')      # behind the part that is shown
        self.stuck('red', test_fix='test_x', priority='P0')
        self.card('second', status='running', where='', run={'step': 'review', 'owner_step': 'owner', 'owner_since': NOW - 60})
        self.stuck('old')
        self.deploy += [{'id': 'd1', 'reason': f'{quest_board.VISUAL_WAIT} (look)'}]
        self.queued += [{'id': 'n1', 'blocked_by': {'code': 'chain_parked', 'params': {'after': 'chain'}}}, {'id': 'other', 'blocked_by': {'code': 'quota', 'params': {'after': 'old'}}}]
        for qid, after in (('d1', []), ('n1', ['chain']), ('n2', ['n1']), ('n3', ['n2', 'chain']), ('gone', ['n1'])):
            self.card(qid, status='done' if qid == 'gone' else 'todo', after=after)
        got = {q['quest']['id']: q for q in self.ask()['asked']}
        self.assertEqual([(k, q['urgency'], q['blocks']) for k, q in got.items()], [
            ('repair', 'now', 0), ('undone', 'now', 0), ('red', 'now', 0), ('second', 'today', 0), ('chain', 'today', 3), ('look2', 'today', 1), ('look', 'today', 1), ('old', 'whenever', 0)])

    def test_a_paused_follower_and_the_mothership_are_blocked_too_but_not_what_comes_after_a_merged_card(self):
        self.stuck('kid', parent='mom')
        self.card('mom', status='running', where='', run={'step': 'children'}, children=['kid'])
        self.card('after-mom', status='todo', after=['mom'])
        self.card('follower', paused_reason='chain predecessor kid parked')
        self.card('look', run=CONFIRM)
        self.card('held', status='running', where='', run={'step': 'deploy'})
        self.card('free', status='todo', after=['held'])
        self.deploy.append({'id': 'held', 'reason': f'{quest_board.VISUAL_WAIT} (look)'})
        self.assertEqual({q['quest']['id']: (q['blocks'], q['urgency']) for q in self.ask()['asked']}, {'kid': (3, 'today'), 'look': (1, 'today')})

    def test_questions_of_the_same_kind_project_and_reason_share_a_group(self):
        for qid, extra in (('a', {}), ('b', {}), ('c', {'project': 'site'}), ('d', {'cause': 'timeout'})):
            self.stuck(qid, **extra)
        group = {q['quest']['id']: q['group'] for q in self.ask()['asked']}
        self.assertEqual(group['a'], group['b'])
        self.assertEqual(len(set(group.values())), 3)

    def test_which_answers_are_final_comes_from_one_table(self):
        self.one_of_each()
        asked = {q['quest']['id']: {o['id']: o for o in q['options']} for q in self.ask()['asked']}
        say = lambda q, o: tuple(asked[q][o][k] for k in ('take_back', 'touches', 'confirm', 'words'))  # noqa: E731
        self.assertEqual(say('look', 'confirm:deploy'), ('no', ['production'], 'second_press', 'no'))
        self.assertEqual(say('look', 'send_back:deploy'), ('no', [], 'second_press', 'must'))
        self.assertEqual(say('second', 'merge'), ('no', ['production'], 'second_press', 'may'))
        self.assertEqual(say('second', 'round'), ('no', [], 'second_press', 'may'))
        self.assertEqual(say('accept', 'send_back:owner'), ('until_used', [], 'none', 'must'))
        self.assertEqual(say('spend', 'resume'), ('until_used', ['money'], 'second_press', 'no'))
        self.assertEqual(say('money', 'dismiss'), ('no', [], 'second_press', 'no'))
        self.assertIsNone(asked['money']['dismiss']['send'])                                     # answered on the site's decision card, not here
        self.assertEqual({k: o['send'] for k, o in asked['mom'].items() if o['code'] == 'cancel'},
                         {'cancel:cancel': {'option': 'cancel', 'children': 'cancel'}, 'cancel:detach': {'option': 'cancel', 'children': 'detach'}})
        self.assertEqual((asked['stuck']['cancel']['take_back'], asked['stuck']['cancel']['take_back_s'], asked['stuck']['cancel']['confirm']), ('until_time', 600, 'none'))
        unknown = oq._option({'id': 'x', 'code': 'x', 'consequence': 'something_new'}, None)
        self.assertEqual((unknown['take_back'], unknown['confirm']), ('no', 'second_press'))

    def test_undoing_a_change_that_installed_timers_touches_production(self):
        self.card('timer', run=dict(CONFIRM, post_timers=[['nightly', 'new', 't']]))
        got = {o['code']: (o['touches'], o['confirm']) for o in self.ask()['asked'][0]['options']}
        self.assertEqual(got, dict.fromkeys(('confirm', 'reject', 'send_back'), (['production'], 'second_press')))

    def test_the_first_answer_to_a_second_review_is_the_one_that_counts(self):
        self.card('second', status='running', where='', run={'step': 'review', 'owner_step': 'owner', 'owner_since': NOW - 60})
        self.assertEqual({o['take_back'] for o in self.ask()['asked'][0]['options']}, {'no'})
        with patch('time.time', return_value=NOW), patch('scheduler.load_config', return_value={}):
            self.assertEqual([quest_runner.answer_owner('second', c, 'owner', base=str(self.state)) for c in ('round', 'park')], [True, False])

    def test_a_card_he_chose_to_park_is_on_hold_before_and_after_the_rescue_gave_up(self):
        chose = [{'event': 'owner-choice', 'detail': 'park by owner: later', 'ts': NOW - 90}, {'event': 'park', 'cause': 'review_reject', 'ts': NOW - 90}]
        self.card('chosen', paused_reason='the owner chose park after second review REJECT: later', run={'step': 'parked', 'wt': 'w', 'history': chose})
        for holder in ({'who': 'auto', 'reason': 'retry'}, {'who': 'avalon', 'reason': 'not_rescuable'}):
            self.parked[:] = [{'id': 'chosen', 'holder': holder}]
            got = self.ask()
            self.assertEqual((got['asked'], [c['quest']['id'] for c in got['on_hold']['cards']]), ([], ['chosen']), holder)
        self.card('again', paused_reason='tests failed', run={'step': 'parked', 'wt': 'w', 'history': [*chose, {'event': 'rescue'}, {'event': 'park', 'cause': 'test_fail', 'ts': NOW}]})
        self.parked.append({'id': 'again', 'holder': {'who': 'avalon', 'reason': 'cap_reached'}})
        self.assertEqual([q['quest']['id'] for q in self.ask()['asked']], ['again'])                          # it went on since, and stopped by itself

    def test_a_card_that_waits_for_two_questions_counts_for_both(self):
        self.stuck('a')
        self.stuck('b')
        self.card('next', status='todo', after=['a', 'b', 'live'])
        self.card('live', status='done', where='done', run={'step': 'done'})
        self.queued.append({'id': 'next', 'blocked_by': {'code': 'chain_parked', 'params': {'after': 'a'}}})
        for qid, project in (('look', 'site'), ('look2', 'site'), ('other', 'shop')):
            self.card(qid, run=CONFIRM, project=project)
        self.card('held', status='running', where='', run={'step': 'deploy'}, project='site')
        self.deploy.append({'id': 'held', 'reason': f'{quest_board.VISUAL_WAIT} (look)'})
        self.assertEqual({q['quest']['id']: (q['blocks'], q['urgency']) for q in self.ask()['asked']},
                         {**dict.fromkeys(('a', 'b', 'look', 'look2'), (1, 'today')), 'other': (0, 'whenever')})

    def test_an_approval_waits_since_its_card_was_made(self):
        need = {'category': 'money', 'because': 'It needs a paid plan'}
        self.card('look', run=CONFIRM)
        self.card('pay', status='todo', needs_arthur=need, added=NOW - 86400)
        self.card('heal', status='todo', needs_arthur=need, added=NOW - 86400, source='heal')          # may have been asked long after the card was made
        self.assertEqual([(q['quest']['id'], q['since']) for q in self.ask()['asked']], [('pay', NOW - 86400), ('look', NOW - 7200), ('heal', None)])

    def test_second_reviews_with_another_reason_are_another_group(self):
        for qid, why in (('r1', 'chain'), ('r2', 'followups'), ('r3', 'chain'), ('r4', None)):
            self.card(qid, status='running', where='', run={'step': 'review', 'owner_step': 'owner', 'owner_since': NOW - 60, 'owner_question': {'why': review.OWNER_WHY.get(why)}})
        self.assertEqual({q['quest']['id']: q['group'] for q in self.ask()['asked']},
                         {'r1': 'review.chain:core', 'r2': 'review.followups:core', 'r3': 'review.chain:core', 'r4': 'review:core'})

    def test_the_table_knows_every_outcome_the_options_can_have(self):
        src = Path(quest_options.__file__).read_text(encoding='utf-8')
        made = set(re.findall(r"_opt\('\w+', '(\w+)'", src)) | {c for pair in re.findall(r"'(\w+)' if (?:phase|step)\b.*? else '(\w+)'", src) for c in pair} | {c for _, c in oq.REVIEW_CHOICES} | set(oq.APPROVAL.values())
        self.assertGreater(len(made), 16)
        self.assertEqual(made - {'restores_card'} - set(oq.OUTCOMES), set())                     # restores_card = Undo itself, never a question
        self.assertEqual(tuple(c for c, _ in oq.REVIEW_CHOICES), quest_runner.OWNER_CHOICES)
        self.assertEqual({decisions.HAND, decisions.SNOOZE, decisions.DISMISS}, set(oq.APPROVAL))

    def test_what_could_not_be_read_is_not_covered(self):
        got = oq.questions(str(self.state), str(self.state / 'none.json'), NOW, decisions.build)
        self.assertEqual((got['asked'], got['on_hold']['count'], got['covers']), ([], 0, []))
        self.assertEqual(got['not_covered'], [*oq.COVERS, *oq.NOT_COVERED])
        (self.state / 'tasks.json').write_text('{"tasks": []}')
        got = oq.questions(str(self.state), str(self.state / 'tasks.json'), NOW, decisions.build)
        self.assertEqual((got['covers'], got['not_covered'][0]), (['confirm', 'review', 'approval', 'child'], 'parked'))         # no snapshot yet


if __name__ == '__main__':
    unittest.main()
