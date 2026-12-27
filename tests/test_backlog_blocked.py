"""Only waits that need an action from the owner appear in Needs you."""
import _util  # replaces HOME first
import fcntl
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SERVER = f'{_util.CORE}/hub-web/server.py'
os.environ.pop('HUB_WEB_PORT', None)
srv = _util.load('avalon_server_blocked', SERVER)


class TestBacklogBlocked(unittest.TestCase):
    def test_web_card_insert_serializes_snapshot_with_scheduler_close(self):
        import nightly
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp, 'tasks.json'))
            nightly.wjson(path, {'tasks': [{'id': 'old', 'status': 'todo'}]})

            from concurrent.futures import ThreadPoolExecutor
            from threading import Event
            started, snapshot_read = Event(), Event()

            def read(name):
                data = nightly.rjson(name)
                snapshot_read.set()
                return data

            def insert():
                started.set()
                srv._backlog_write(lambda rows: rows.append({'id': 'new'}))

            with patch.multiple(srv, BACKLOG=path, read_json=read), ThreadPoolExecutor(1) as pool:
                with open(path + '.lock', 'a') as scheduler_lock:
                    fcntl.flock(scheduler_lock, fcntl.LOCK_EX)
                    future = pool.submit(insert)
                    self.assertTrue(started.wait(2))
                    self.assertFalse(snapshot_read.wait(0.1), 'web read before scheduler committed')
                    nightly.update_task('old', status='done', ok=True, summary='landed', path=path)
                future.result(timeout=2)
            old, new = nightly.rjson(path)['tasks']
            self.assertEqual((old['status'], old['last_run']['summary'], new['id']), ('done', 'landed', 'new'))

    def test_blocked_owner(self):
        cases = {
            'arthur': [
                {'owner': 'arthur', 'text': 'hardware'},
                'pReSs RuN to continue', 'Waiting for ARTHUR', 'Waiting for YOU',
                'Waiting for YOUR input', 'APPROVE the change', 'DECIDE whether to continue',
                'CONFIRM the change', 'SIGN IN first', 'Provide an ANSWER',
                '等你回覆', '請同意', '請決定', '請確認', '請登入',
                'review a larger fix', 'review the branch', 'merge the branch by hand',
                'a root fix (see the check)', 'run as root: example command',
                'look at the problem', 'check the deploy', 'a Discord webhook URL',
                'save it in Vault', 'apply by hand', '手動處理', '合併分支', '等看過', '需要 root 權限',
                'The continued run did not finish. Press Run to continue from where it stopped.',
                'Stopped near the 5-hour limit with work left. Press Run to continue from its list of what is unfinished.',
                'Auto-continue paused after 2 handoffs; still unfinished. Press Run to continue from where it stopped.',
                'Handoff failed (OSError); check the console log before continuing. Press Run to continue.',
                'The working copy for this task is gone (merged or discarded). Press Run to start over.',
            ],
            'system': [
                {'owner': 'system', 'text': 'Arthur'},
                {'owner': 'other', 'text': 'Arthur'}, {},
                'waiting for hardware delivery', 'waiting for cross-vendor review',
                'quota resets Thursday', 'young systems', 'investigate the failure',
            ],
            None: [None, ''],
        }
        for expected, values in cases.items():
            for value in values:
                with self.subTest(value=value):
                    self.assertEqual(srv.blocked_owner(value), expected)

    def test_blocked_owner_with_heal_task(self):
        task = {'source': 'heal'}
        cases = [
            ('investigate the failure', 'arthur'),
            ('find the root cause', 'arthur'),
            ('waiting for quota reset', 'system'),
            ('waiting for CROSS-VENDOR review', 'system'),
            ({'owner': 'system', 'text': 'review the branch'}, 'system'),
            ({'owner': 'arthur', 'text': 'waiting for quota reset'}, 'arthur'),
            (None, None),
        ]
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(srv.blocked_owner(value, task), expected)

    def test_backlog_returns_derived_fields_without_rewriting_file(self):
        tasks = [
            {'id': 'aaaaaa', 'title': 'Hardware', 'status': 'todo',
             'blocked_on': 'waiting for hardware delivery'},
            {'id': 'bbbbbb', 'title': 'Change', 'status': 'todo',
             'blocked_on': {'owner': 'arthur', 'text': 'Review the change'}},
            {'id': 'cccccc', 'title': 'Finished', 'status': 'done', 'blocked_on': None},
            {'id': 'dddddd', 'title': 'Ready', 'status': 'todo'},
            {'id': 'eeeeee', 'title': 'Self-heal could not fix: example', 'status': 'todo',
             'source': 'heal', 'blocked_on': 'investigate the failure'},
        ]
        with tempfile.TemporaryDirectory() as core, patch.object(srv, 'CORE', core):
            path = Path(core, 'backlog', 'tasks.json')
            path.parent.mkdir()
            original = json.dumps({'tasks': tasks}, indent=2).encode()
            path.write_bytes(original)
            self.assertEqual(srv.backlog(), [
                dict(tasks[0], blocked_owner='system', blocked_text='waiting for hardware delivery'),
                dict(tasks[1], blocked_on='Review the change', blocked_owner='arthur',
                     blocked_text='Review the change'),
                dict(tasks[2], blocked_owner=None, blocked_text=''),
                dict(tasks[3], blocked_owner=None, blocked_text=''),
                dict(tasks[4], blocked_owner='arthur', blocked_text='investigate the failure'),
            ])
            self.assertEqual(path.read_bytes(), original)


class TestDecisions(unittest.TestCase):
    need = {'category': 'access', 'because': '只有你能授權使用備份。'}

    def test_cards_require_a_decision_and_exclude_deferred_items(self):
        issues = [{'owner': 'arthur', 'text': 'Routine check'},
                  {'owner': 'arthur', 'text': 'Review permissions', 'needs_arthur': self.need}]
        task = {'id': '180ffe', 'title': 'Review the backup', 'status': 'review',
                'note': 'Previous attempt failed.', 'needs_arthur': self.need}
        proposal = {'id': 'proposal1', 'title': 'Change protected policy'}
        checker = lambda item: ['policy.json'] if item is proposal else []
        build = lambda deferrals, now: srv.decisions.build(issues, [task], [proposal], deferrals, now, checker)
        cards = build({}, 100)
        self.assertEqual(len(cards), 3)
        self.assertEqual(cards[1]['what_happened'], 'Writing this card…')
        self.assertIn('Previous attempt failed.', cards[1]['details'])
        self.assertEqual(cards[1]['options'], [])
        for key, item, inputs in srv.decisions.candidates(issues, [task], [proposal], checker):
            if key.startswith('task-'):
                item.update(decision=srv.decisions.fallback(inputs),
                            decision_src_hash=srv.decisions.card_writer.source_hash(inputs))
        self.assertEqual(build({}, 100)[1]['options'][0]['act'], 'backlog.set')
        deferred = {cards[0]['id']: {'until': 200}}
        self.assertEqual(len(build(deferred, 199)), 2)
        self.assertEqual(len(build(deferred, 200)), 3)

    def test_task_actions_save_snooze_and_requeue(self):
        task = {'id': '180ffe', 'title': 'Review the backup', 'status': 'todo', 'kind': 'write',
                'blocked_on': {'owner': 'arthur', 'text': 'Review the change'}, 'needs_arthur': self.need}
        task_id = 'task-' + task['id']
        state = {'issues': [], 'improve': {'proposals': []}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'backlog', 'tasks.json')
            path.parent.mkdir()
            path.write_text(json.dumps({'tasks': [task]}))
            with patch.multiple(srv, CORE=tmp, BACKLOG=str(path), STATE_DIR=tmp), patch.object(srv, 'state', return_value=state):
                _, _, inputs = next(srv.decisions.candidates([], srv.backlog(), [], lambda _: []))
                version = srv.decisions.card_writer.source_hash(inputs)
                task.update(decision=srv.decisions.fallback(inputs), decision_src_hash=version)
                path.write_text(json.dumps({'tasks': [task]}))
                action = {'id': task_id, 'version': version}
                srv.act_decision('owner', dict(action, action='snooze', option=1))
                self.assertIn(task_id, srv.decision_deferrals())
                with self.assertRaises(srv.Bad):
                    srv.act_decision('owner', dict(action, action='hand_to_system', option=0))
                with patch.object(srv.time, 'time', return_value=srv.decision_deferrals()[task_id]['until']):
                    srv.act_decision('owner', dict(action, action='hand_to_system', option=0))
            queued = json.loads(path.read_text())['tasks'][0]
            self.assertEqual((queued['status'], queued['owner'], queued['kind']), ('todo', 'system', 'research'))
            self.assertTrue(queued['decision_queued'])
            self.assertNotIn('blocked_on', queued)
            self.assertNotIn('needs_arthur', queued)

    @_util.skipUnless('orchestration/improve.py')
    def test_maintenance_reassigns_and_audits_once(self):
        tasks = [
            {'id': '180ffe', 'title': 'Unblock work', 'status': 'paused', 'blocked_owner': 'arthur'},
            {'id': '180fff', 'title': 'Review research', 'status': 'review', 'kind': 'research'},
            {'id': '180ff0', 'title': 'Access', 'status': 'todo', 'needs_arthur': self.need},
        ]
        proposals = [
            {'id': 'normal', 'title': 'Tune cache', 'status': 'new'},
            {'id': 'blocked', 'title': 'Change policy.json', 'status': 'new'},
            {'id': 'gate', 'title': 'Change service behavior', 'status': 'new',
             'gate': {'label': 'forbidden', 'protected_area': 'production permissions'}},
            {'id': 'unsure', 'title': 'No verdict', 'status': 'new', 'gate': {'auto': False}},
        ]
        issues = [{'id': 'routine', 'text': 'Routine failure', 'owner': 'arthur'}]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'backlog', 'tasks.json')
            path.parent.mkdir()
            path.write_text(json.dumps({'tasks': tasks}))
            proposal_file = Path(tmp, 'proposals.json')
            proposal_file.write_text(json.dumps({'items': proposals}))
            mod = srv._improve_mod()
            with (patch.multiple(srv, CORE=tmp, BACKLOG=str(path), STATE_DIR=tmp, PROPOSALS_FILE=str(proposal_file)),
                  patch('avalon.selfimprove.PROPOSALS_FILE', str(proposal_file)),
                  patch('avalon.selfimprove.PROPOSALS_HISTORY', str(Path(tmp, 'history.jsonl'))),
                  patch.object(mod, 'FILE_LOCK', str(Path(tmp, 'proposals.lock'))),
                  patch.object(srv, 'build_state', return_value=issues),
                  patch.object(srv, 'audit') as audit,
                  patch.object(srv.decisions.card_writer, 'dispatch', return_value='bad JSON') as dispatch):
                plan = srv.decision_maintenance(dry_run=True)
                self.assertEqual(len(plan), 5)
                self.assertEqual(json.loads(path.read_text())['tasks'], tasks)
                self.assertEqual(json.loads(proposal_file.read_text())['items'], proposals)
                dispatch.assert_not_called()
                self.assertEqual(srv.decision_maintenance(), plan)
                self.assertEqual(srv.decision_maintenance(), [])
                self.assertEqual(audit.call_count, 5)
                self.assertEqual(dispatch.call_count, 6)
            saved = json.loads(path.read_text())['tasks']
            self.assertEqual([t['status'] for t in saved], ['todo'] * 5)
            self.assertEqual(saved[0]['owner'], 'system')
            self.assertNotIn('blocked_owner', saved[0])
            self.assertTrue(saved[1]['decision_review'])
            self.assertEqual(saved[2]['needs_arthur'], self.need)
            self.assertEqual({t['proposal'] for t in saved if 'proposal' in t}, {'normal', 'unsure'})
            waiting = json.loads(proposal_file.read_text())['items']
            self.assertEqual([p['status'] for p in waiting], ['accepted', 'new', 'new', 'accepted'])
            self.assertIn('policy.json', waiting[1]['decision']['why_you'])
            self.assertIn('production permissions', waiting[2]['decision']['why_you'])

    def test_writer_rejects_bad_response_and_uses_matching_cache(self):
        writer = srv.decisions.card_writer
        task = {'id': '180ffe', 'title': 'Check failing: Backup access failed. Further detail.',
                'status': 'todo', 'needs_arthur': self.need}
        _, _, inputs = next(srv.decisions.candidates([], [task], [], lambda _: []))
        fallback = srv.decisions.fallback(inputs)
        sample = dict(fallback, title='備份存取失敗', what_happened='備份無法讀取。', why_you=self.need['because'])
        allowed = [option['act'] for option in inputs['options']]
        invalid = ['not JSON', json.dumps(dict(sample, title='字' * 31)),
                   json.dumps(dict(sample, options=[dict(sample['options'][0], label='字' * 13), *sample['options'][1:]])),
                   json.dumps(dict(sample, options=[dict(sample['options'][0], act='unknown'), *sample['options'][1:]])),
                   json.dumps(dict(sample, recommended={'index': True, 'reason': '理由'})),
                   json.dumps(dict(sample, recommended={'index': 7, 'reason': '理由'}))]
        for response in invalid:
            self.assertIsNone(writer.validate(response, allowed))
        with patch.object(writer, 'dispatch', side_effect=['bad', json.dumps(sample)]) as dispatch:
            result = writer.write(inputs, {}, fallback)
            self.assertEqual(result['decision'], sample)
            self.assertIsNone(writer.write(inputs, result, fallback))
            self.assertEqual(dispatch.call_count, 2)
        with patch.object(writer, 'dispatch', return_value='bad') as dispatch:
            result = writer.write(dict(inputs, details='changed'), result, fallback)
            self.assertEqual(dispatch.call_count, 2)
            self.assertEqual(result['decision']['title'], 'Backup access failed.')
