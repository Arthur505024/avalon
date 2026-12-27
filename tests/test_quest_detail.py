import _util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import quest_detail

server = _util.load('quest_detail_server', f'{_util.CORE}/hub-web/server.py')
LEDGER = {'v': 1, 'id': 'q1', 'steps': [{'step': 'build', 'round': 1, 'provider': 'claude', 'equiv_usd': 0.5}],
          'equiv_usd_total': 0.5, 'dirty': False}


class QuestDetailTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.dir = Path(workspace.name)
        self.backlog = self.dir / 'tasks.json'

    def write(self, rel, obj):
        path = self.dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj), encoding='utf-8')

    def card(self, **extra):
        return {'id': 'q1', 'title': 'Fix the thing', 'priority': 'P1', 'grade': 'simple', 'status': 'todo',
                'note': 'PRIVATE NOTE', 'contract': {'done_when': 'it works', 'allowed_paths': ['a.py'], 'verify': 'run it',
                                                     'not_doing': 'nothing else', 'secret_field': 'x', 'sealed_at': 1796350000}, **extra}

    def detail(self, qid='q1'):
        return quest_detail.detail(qid, str(self.dir), str(self.backlog))

    def test_contract_is_whitelisted_and_private_note_is_not_in_contract(self):
        self.write('tasks.json', {'tasks': [self.card()]})
        card = self.detail()
        self.assertEqual(card['contract']['done_when'], 'it works')
        self.assertEqual(card['contract']['allowed_paths'], ['a.py'])
        self.assertNotIn('secret_field', card['contract'])
        self.assertEqual(card['note'], 'PRIVATE NOTE')
        self.assertIsNone(card['run'])
        self.assertIsNone(card['ledger'])

    def test_note_drops_trailer_scans_and_cuts(self):
        def note(text):
            self.write('tasks.json', {'tasks': [{**self.card(), 'note': text}]})
            return self.detail()['note']
        self.assertEqual(note('body\nregion: x\nmore\n\norigin: claude-code\nregion: hub\nreply_to: '), 'body\nregion: x\nmore')
        self.assertEqual(note('body\nregion: hub\n\norigin: a\nregion: hub\nreply_to: '), 'body\nregion: hub')
        self.assertEqual(note('edit a/b.py now'), 'edit [path] now')
        self.assertEqual(note('key ' + 'AKIA' + 'ABCDEFGHIJKLMNOP'), '[redacted]')
        self.assertEqual(note('x' * 5000), 'x' * 3000 + '…')
        self.assertIsNone(note('  \norigin: a'))
        self.write('tasks.json', {'tasks': [{k: v for k, v in self.card().items() if k != 'note'}]})
        self.assertIsNone(self.detail()['note'])

    def test_unknown_or_malformed_id_is_none(self):
        self.write('tasks.json', {'tasks': [self.card()]})
        self.assertIsNone(self.detail('nope'))
        self.assertIsNone(self.detail('../quest-board'))
        self.assertIsNone(self.detail('a/b'))

    def test_missing_backlog_still_finds_a_run_record(self):
        self.write('quest-runs/done/q1.json', {'id': 'q1', 'step': 'done', 'round': 1, 'history': []})
        card = self.detail()
        self.assertEqual(card['title'], 'q1')
        self.assertEqual(card['run']['where'], 'done')

    def test_rounds_review_and_parked_reason_from_run_history(self):
        history = [{'ts': 1, 'step': 'build', 'round': 1, 'event': 'launch', 'detail': 'claude sonnet'},
                   {'ts': 2, 'step': 'review', 'round': 2, 'event': 'retry', 'detail': 'x' * 5000},
                   {'ts': 3, 'step': 'parked', 'round': 2, 'event': 'park', 'detail': 'parked at round 2: still failing'}]
        self.write('tasks.json', {'tasks': [self.card(status='paused', paused_reason='Paused: still failing')]})
        self.write('quest-runs/parked/q1.json', {'id': 'q1', 'step': 'parked', 'round': 2, 'max_rounds': 2, 'history': history,
                                                  'blockers': ['BLOCKER: wrong'], 'log': '/private/log'})
        card = self.detail()
        self.assertEqual([r['round'] for r in card['rounds']], [1, 2])
        self.assertIsNone(card['rounds'][1]['events'][0]['detail'])   # a retry reason cut to its tail is not shown
        self.assertEqual(card['review'], {'verdict': 'REJECT', 'blockers': ['BLOCKER: wrong'], 'reviewed': True, 'plain': None})
        self.assertEqual(card['parked_reason'], 'Paused: still failing')
        self.assertNotIn('/private/log', json.dumps(card))

    def test_no_verdict_review_never_leaks_note_or_log_text(self):
        leak = 'PRIVATE NOTE from backlog and <home>/.cache/logs/q1.review.r1.log'
        history = [{'ts': 1, 'step': 'review', 'round': 1, 'event': 'retry', 'detail': f'review REJECT; fix these blockers:\n{leak}'},
                   {'ts': 2, 'step': 'parked', 'round': 1, 'event': 'park',
                    'detail': f'parked at round 1: second review still REJECT: no verdict in review output; {leak}'}]
        self.write('tasks.json', {'tasks': [self.card(note='plain', status='paused', paused_reason=f'second review still REJECT: {leak}')]})
        self.write('quest-runs/parked/q1.json', {'id': 'q1', 'step': 'parked', 'round': 1, 'history': history,
                                                  'blockers': [f'no verdict in review output; {leak}']})
        text = json.dumps(self.detail())
        for piece in ('PRIVATE NOTE', '<home>/.cache', 'q1.review.r1.log'):
            self.assertNotIn(piece, text)
        self.assertEqual(self.detail()['review']['blockers'], ['review gave no verdict'])

    def test_brief_result_and_plain_review_reason(self):
        brief = {'what': '加白話說明', 'why': '看得懂', 'steps': ['a', 'b', 'c', 'd', 'e', 'f'], 'see': ['x' * 400], 'scope': '不改畫面'}
        self.write('tasks.json', {'tasks': [self.card(brief=brief, result={'done': ['做了一件事'], 'check': '任務板'})]})
        self.write('quest-runs/q1.json', {'id': 'q1', 'step': 'build', 'round': 1, 'history': [], 'review_plain': '少了一個測試 a/b'})
        card = self.detail()
        self.assertEqual(card['brief']['steps'], ['a', 'b', 'c', 'd', 'e'])
        self.assertEqual(card['brief']['see'], ['x' * 300 + '…'])
        self.assertEqual(card['result'], {'done': ['做了一件事'], 'check': '任務板'})
        self.assertEqual(card['review']['plain'], '少了一個測試 a/b')

    def test_no_brief_result_or_plain_reason_is_none(self):
        self.write('tasks.json', {'tasks': [self.card()]})
        self.write('quest-runs/q1.json', {'id': 'q1', 'step': 'build', 'round': 1, 'history': []})
        card = self.detail()
        self.assertEqual((card['brief'], card['result'], card['review']['plain']), (None, None, None))

    def test_secret_looking_plain_review_reason_is_redacted(self):
        self.write('tasks.json', {'tasks': [self.card()]})
        self.write('quest-runs/q1.json', {'id': 'q1', 'step': 'build', 'round': 1, 'history': [],
                                          'review_plain': 'key ' + 'AKIA' + 'ABCDEFGHIJKLMNOP'})
        self.assertEqual(self.detail()['review']['plain'], '[redacted]')

    def test_free_text_is_one_short_scanned_line_without_paths(self):
        secret = 'AKIA' + 'ABCDEFGHIJKLMNOP'
        self.write('tasks.json', {'tasks': [self.card()]})
        self.write('quest-runs/q1.json', {'id': 'q1', 'step': 'build', 'round': 1, 'blockers': ['BLOCKER: bad edit in a/b/c.py ' + 'z' * 500],
                                          'history': [{'ts': 1, 'step': 'build', 'event': 'note', 'detail': f'key {secret}\nsecond line'}]})
        card = self.detail()
        self.assertEqual(card['rounds'][0]['events'][0]['detail'], '[redacted]')
        blocker = card['review']['blockers'][0]
        self.assertIn('[path]', blocker)
        self.assertNotIn('a/b/c.py', blocker)

    def test_many_paths_become_one_count_and_a_whole_retry_reason_stays(self):
        self.write('tasks.json', {'tasks': [self.card()]})
        self.write('quest-runs/q1.json', {'id': 'q1', 'step': 'build', 'round': 1, 'history': [
            {'ts': 1, 'step': 'build', 'event': 'note', 'detail': 'changed a/b.py c/d.py, e/f.py'},
            {'ts': 2, 'step': 'build', 'event': 'note', 'detail': 'edited a/b.py only'},
            {'ts': 3, 'step': 'build', 'event': 'retry', 'detail': 'tests failed\nsecond'},
            {'ts': 4, 'step': 'build', 'event': 'retry', 'detail': 'trings ' + 'y' * 400}]})
        details = [e['detail'] for e in self.detail()['rounds'][0]['events']]
        self.assertEqual(details, ['changed 3 files', 'edited [path] only', 'tests failed', None])

    def test_accepted_review_and_ledger_from_run_record(self):
        self.write('tasks.json', {'tasks': [self.card()]})
        self.write('quest-runs/done/q1.json', {'id': 'q1', 'step': 'done', 'round': 1, 'ledger': LEDGER,
                                               'history': [{'ts': 1, 'step': 'merge', 'round': 1, 'event': 'accepted'}]})
        card = self.detail()
        self.assertEqual(card['review']['verdict'], 'ACCEPT')
        self.assertEqual(card['ledger']['equiv_usd_total'], 0.5)

    def test_ledger_falls_back_to_the_last_event_line(self):
        self.write('tasks.json', {'tasks': [self.card()]})
        (self.dir / 'quest-events.jsonl').write_text('\n'.join([
            json.dumps({'id': 'q2', 'field': 'ledger', 'ledger': {'equiv_usd_total': 9}}),
            json.dumps({'id': 'q1', 'field': 'status', 'to': 'done'}),
            'not json q1 "ledger"',
            json.dumps({'id': 'q1', 'field': 'ledger', 'ledger': LEDGER})]) + '\n', encoding='utf-8')
        self.assertEqual(self.detail()['ledger']['equiv_usd_total'], 0.5)

    def test_ledger_shows_approx_pct_from_calibrated_k(self):
        self.write('tasks.json', {'tasks': [self.card()]})
        led = {**LEDGER, 'equiv_usd_by_provider': {'claude': 1.0}, 'quota_delta_pct': {'claude': {'5h': 10}}}
        self.write('quest-runs/done/q1.json', {'id': 'q1', 'step': 'done', 'ledger': led, 'history': []})
        self.assertNotIn('approx_pct', self.detail()['ledger'])                    # no k yet: nothing guessed
        self.write('quest-k.json', {'k': {'claude': {'5h': {'value': 10}}}})
        self.assertEqual(self.detail()['ledger']['approx_pct'], {'claude': {'5h': 10.0}})

    def test_open_mothership_shows_spend_so_far_with_children(self):
        self.write('tasks.json', {'tasks': [self.card()]})
        self.write('quest-runs/q1.json', {'id': 'q1', 'step': 'children', 'started': 1000, 'children': ['k1', 'k2'],
                                          'history': [{'ts': 1100, 'step': 'plan', 'event': 'plan-launch'}]})
        (self.dir / 'dispatch.jsonl').write_text(json.dumps({'ts': 1101, 'request': 'q1', 'mode': 'read', 'to': 'local',
                                                             'model': 'local', 'usage': {'input': 1}}) + '\n', encoding='utf-8')
        (self.dir / 'quest-events.jsonl').write_text(json.dumps({'id': 'k1', 'field': 'ledger', 'ledger': {'equiv_usd_total': 2.0}}) + '\n',
                                                     encoding='utf-8')
        with patch('estimate.equiv_usd', return_value=(0.4, 'ok')):
            led = self.detail()['ledger']
        self.assertEqual([s['step'] for s in led['steps']], ['plan'])
        self.assertEqual((led['equiv_usd_total'], led['children_usd_total'], led['total_with_children']), (0.4, 2.0, 2.4))
        self.assertEqual((led['children_unpriced'], led['children_priced'], led['children_count']), (['k2'], 1, 2))

    def test_closed_old_mothership_ledger_gets_rollup_on_read(self):
        self.write('tasks.json', {'tasks': [self.card()]})
        self.write('quest-runs/done/q1.json', {'id': 'q1', 'step': 'done', 'ledger': LEDGER, 'children': ['k1'], 'history': []})
        (self.dir / 'quest-events.jsonl').write_text(json.dumps({'id': 'k1', 'field': 'ledger', 'ledger': {'equiv_usd_total': 3.0}}) + '\n',
                                                     encoding='utf-8')
        led = self.detail()['ledger']
        self.assertEqual((led['equiv_usd_total'], led['total_with_children'], led['children_unpriced']), (0.5, 3.5, []))


    def test_old_closed_mothership_names_plan_on_read(self):
        self.write('tasks.json', {'tasks': [self.card()]})
        old = {'equiv_usd_total': 0.39, 'steps': [{'step': 'review', 'ts': 1101, 'equiv_usd': 0.39}],
               'children_usd_total': 1.0, 'total_with_children': 1.39}          # the stored totals are old: calculated again when read
        self.write('quest-runs/done/q1.json', {'id': 'q1', 'step': 'done', 'ledger': old, 'children': ['k1'],
                                               'history': [{'ts': 1100, 'event': 'plan-launch'}]})
        (self.dir / 'quest-events.jsonl').write_text(json.dumps({'id': 'k1', 'field': 'ledger', 'ledger': {'equiv_usd_total': 3.0}}) + '\n',
                                                     encoding='utf-8')
        led = self.detail()['ledger']
        self.assertEqual([s['step'] for s in led['steps']], ['plan'])
        self.assertEqual((led['own_by_step'], led['total_with_children']), ({'plan': 0.39}, 3.39))

class QuestDetailRouteTest(unittest.TestCase):
    def test_only_the_owner_reads_a_card_and_unknown_is_404(self):
        with TemporaryDirectory() as temp, patch.object(server, 'STATE_DIR', temp), patch.object(server, 'BACKLOG', f'{temp}/tasks.json'):
            Path(temp, 'tasks.json').write_text(json.dumps({'tasks': [{'id': 'q1', 'title': 'T'}]}), encoding='utf-8')
            handler = Mock(path='/api/quest/q1')
            handler.who.return_value = ('local', True)
            server.Handler.do_GET(handler)
            self.assertEqual(handler._send.call_args.args[0], 403)
            handler.who.return_value = ('owner', True)
            server.Handler.do_GET(handler)
            status, payload, _ = handler._send.call_args.args
            self.assertEqual((status, json.loads(payload)['title']), (200, 'T'))
            handler.path = '/api/quest/missing'
            server.Handler.do_GET(handler)
            self.assertEqual(handler._send.call_args.args[0], 404)



class OwnerActionsTest(QuestDetailTest):
    def test_owner_actions_match_the_request_rule_and_words_are_scanned(self):
        import quest_requests
        token = 'ghp_' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8'
        cases = [(self.card(status='done', origin_words=['ok', token, 'y' * 900]), True),
                 (self.card(status='done', confirmed_at=1), True), (self.card(status='done', closed_as='expired'), True),
                 (self.card(status='done'), False), (self.card(), True)]
        for task, has_run in cases:
            (self.dir / 'quest-runs' / 'done' / 'q1.json').unlink(missing_ok=True)
            self.write('tasks.json', {'tasks': [task]})
            if has_run:
                self.write('quest-runs/done/q1.json', {'id': 'q1', 'history': []})
            card = self.detail()
            self.assertEqual(card['owner_actions'], quest_requests.owner_actions(task, 'done' if has_run else None))
        self.write('tasks.json', {'tasks': [cases[0][0]]})
        self.write('quest-runs/done/q1.json', {'id': 'q1', 'history': []})
        card = self.detail()
        self.assertEqual(card['owner_actions'], {'can_confirm': True, 'can_send_back': True})
        self.assertEqual(card['origin_words'][:2], ['ok', '[redacted]'])
        self.assertEqual(len(card['origin_words'][2]), 500)
        self.write('tasks.json', {'tasks': [self.card(status='done', origin_words=[str(i) for i in range(30)])]})
        self.assertEqual(self.detail()['origin_words'], [str(i) for i in range(10, 30)])

if __name__ == '__main__':
    unittest.main()
