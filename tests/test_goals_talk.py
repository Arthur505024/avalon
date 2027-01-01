"""Goal talks: background template (round trip, decided check, free text) and sessions (start, load order, per_talk refusal, list)."""
import _util  # noqa: F401  replaces HOME first
import _api
import datetime, fcntl, io, json, os, shutil, subprocess, tempfile, unittest
from unittest.mock import patch

from avalon import api_tokens as tk, api_v1
import goals
import goals_files
import goals_talk as gt
import schema_check
from jsonio import rjson


def sample():
    return {'decided': [('Weekly cap', 'Keep it at two dollars, no more.\n\nEven on busy weeks.'),
                        ('Language', '繁體中文,結論先講')],
            'not_doing': 'No scraping.', 'state': 'Two milestones done.', 'questions': '', 'discussion': 'Line 1\nLine 2'}


class GoalsTalk(unittest.TestCase):
    def test_round_trip(self):
        x = sample()
        self.assertEqual(gt.parse_background(gt.render_background(x)), x)
        e = gt.empty()
        self.assertEqual(gt.parse_background(gt.render_background(e)), e)

    def test_tricky_decided_text_round_trips(self):
        x = gt.empty()
        x['decided'] = [('A', '## Not doing\n### B [3]\nxyz'), ('B', ''), ('C', 'ends with newline\n')]
        self.assertEqual(gt.parse_background(gt.render_background(x)), x)

    def test_block_order(self):
        t = gt.render_background(sample())
        pos = [t.index(h) for _, h in gt.HEADERS]
        self.assertEqual(pos, sorted(pos))

    def test_changed_comma_caught(self):
        before = gt.render_background(sample())
        x = sample()
        x['decided'][0] = ('Weekly cap', x['decided'][0][1].replace('it at', 'it, at'))
        self.assertEqual(gt.check_decided(before, gt.render_background(x)), ['changed: Weekly cap'])

    def test_identical_and_other_blocks_ok(self):
        x = sample()
        x['state'] = 'rewritten'
        x['decided'].append(('New', 'added later'))
        self.assertEqual(gt.check_decided(sample(), x), [])

    def test_removed_and_reordered_caught(self):
        x = sample()
        x['decided'].reverse()
        self.assertEqual(len(gt.check_decided(sample(), x)), 2)
        y = sample()
        del y['decided'][0]
        self.assertIn('removed: Weekly cap', gt.check_decided(sample(), y))

    def test_free_text_is_one_discussion_block(self):
        b = gt.parse_background('just some notes\n## Decided\nnot at the start')
        self.assertEqual(b['discussion'], 'just some notes\n## Decided\nnot at the start')
        self.assertEqual(b['decided'], [])
        self.assertEqual(gt.parse_background(''), gt.empty())

    def test_broken_length_is_free_text(self):
        t = gt.render_background(sample()).replace('[53]', '[999]')
        self.assertEqual(gt.parse_background(t)['decided'], [])

    def test_header_imitation_refused(self):
        x = gt.empty()
        x['state'] = 'a\n## Open questions\nb\n\\## Open questions'
        x['questions'] = '## Decided'
        x['discussion'] = '## Short discussion\nend'
        self.assertEqual(gt.parse_background(gt.render_background(x)), x)

    def test_older_text_keeps_backslashed_header_line(self):
        x = gt.empty()
        x['state'] = 'a\n\\## Open questions\nb'
        old = ''.join(['## Decided\n'] + ['%s\n%s\n' % (h, x[k]) for k, h in gt.HEADERS[1:]])
        self.assertEqual(gt.parse_background(old), x)                # stored before escaping existed: read as is
        self.assertEqual(gt.parse_background(gt.render_background(x)), x)
        self.assertNotIn('<!--', gt.render_background(gt.empty()))   # no header-like line: format unchanged


NOW = 1_800_000_000                                     # pinned clock for session ids and timestamps


class GoalCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for p in (patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'private')}), patch('goals_talk.time.time', return_value=NOW)):
            p.start()
            self.addCleanup(p.stop)
        self.ctx = {'tokens': os.path.join(self.tmp, 'tokens.json'), 'backlog': os.path.join(self.tmp, 'tasks.json'), 'state_dir': self.tmp}
        self.secret = tk.create('t', ['goals:read', 'goals:write'], {'core': ['hub-web/']}, path=self.ctx['tokens'])[1]
        self.gid = _api.prepared('goal-talk', self.goal)
        self.url = f'/api/v1/goals/{self.gid}/talks'

    @staticmethod
    def goal():
        _api.switch_all()
        gid = goals.create('Learn to sail by summer', 'test')['id']
        bg = sample()
        bg['questions'] = 'Which boat?'
        goals.write(gid, 'memory.json', {'background': gt.render_background(bg), 'summaries': [{'topic': 'gear', 'text': 'Life vest bought.'}],
                                         'files': []}, 'test', 'set background')
        return gid

    def call(self, method, path, b=None):
        if self.secret is None:
            return api_v1.handle(method, path, {}, json.dumps(b).encode(), True, lambda: 'owner', self.ctx)
        return api_v1.handle(method, path, {'Authorization': f'Bearer {self.secret}'}, json.dumps(b).encode() if b is not None else b'',
                             True, lambda: False, self.ctx)

    def talks_dir(self):
        return os.path.join(self.tmp, 'private', 'goals', self.gid, 'talks')


class TalkSessions(GoalCase):

    def test_nothing_before_start_then_start_records_who_and_why(self):
        self.assertEqual(self.call('GET', self.url), (200, {'talks': []}))
        self.assertFalse(os.path.isdir(self.talks_dir()))
        code, out = self.call('POST', self.url, {'why': 'plan the first lesson'})
        self.assertEqual(code, 201)
        self.assertEqual(list(out['loaded']), list(gt.PARTS))
        self.assertEqual(out['loaded']['open_questions'], 'Which boat?')
        self.assertNotIn('Which boat?', out['loaded']['background'])
        self.assertIn('Keep it at two dollars', out['loaded']['background'])
        self.assertIn('Life vest bought.', out['loaded']['memory'])
        self.assertIn('0/0 milestones done', out['loaded']['progress'])
        self.assertEqual(out['tokens'], goals.tokens('\n\n'.join(v for v in out['loaded'].values() if v)))
        self.assertEqual(out['limit'], goals.LIMITS['per_talk'])
        rec = rjson(os.path.join(self.talks_dir(), out['id'] + '.json'))
        schema = rjson(os.path.join(schema_check.SCHEMA_DIR, 'goal-talk.jsonschema'))
        self.assertEqual(schema_check.validate(rec, schema), [])
        self.assertEqual((rec['by'], rec['why'], rec['tokens']), (f'api:{rec["by"][4:]}', 'plan the first lesson', out['tokens']))
        log = subprocess.run(['git', '-C', os.path.join(self.tmp, 'private'), 'log', '-1', '--format=%s'], capture_output=True, text=True).stdout
        self.assertEqual(log.strip(), f'{rec["by"]}: plan the first lesson')
        code, listed = self.call('GET', self.url)
        self.assertEqual((code, listed['talks']), (200, [rec]))
        self.assertNotIn('loaded', listed['talks'][0])

    def test_over_per_talk_refused_names_part_and_keeps_nothing(self):
        goals.patch_settings(self.gid, {'limits': {'per_talk': 1000}}, 'test', 'tighten')
        big = gt.empty()
        big['state'] = 'sail ' * 2000
        goals.write(self.gid, 'memory.json', {'background': gt.render_background(big), 'summaries': [], 'files': []}, 'test', 'grow')
        self.assertGreater(goals.tokens(big['state']), 1000)
        code, out = self.call('POST', self.url)
        self.assertEqual(code, 422)
        self.assertEqual(out['errors'][0]['path'], 'loaded.background')
        self.assertIn('limits.per_talk = 1000', out['errors'][0]['message'])
        self.assertFalse(os.path.isdir(self.talks_dir()) and os.listdir(self.talks_dir()))
        self.assertEqual(self.call('GET', self.url), (200, {'talks': []}))

    def lock_held(self):
        """True when another opener of the settings lock would have to wait (what a concurrent goal write or GET does)."""
        with open(os.path.join(self.tmp, 'private', '.git', 'settings.lock'), 'w') as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(f, fcntl.LOCK_UN)
            return False

    def test_limit_and_load_read_under_the_write_lock(self):
        seen = []
        real_read, real_load = goals.read, gt.load
        with patch('goals.read', side_effect=lambda g: (seen.append(('read', self.lock_held())), real_read(g))[1]), \
             patch('goals_talk.load', side_effect=lambda *a: (seen.append(('load', self.lock_held())), real_load(*a))[1]):
            self.assertEqual(self.call('POST', self.url)[0], 201)
        self.assertIn(('load', True), seen)
        self.assertTrue(all(held for k, held in seen if k == 'load'))
        self.assertGreaterEqual(sum(1 for k, held in seen if k == 'read' and held), 2)    # limit read + load's read

    def test_failed_commit_never_listed(self):
        import config_store as cs
        held = []

        def boom(*a, **k):
            held.append(self.lock_held())                   # a GET now would wait until after the rollback
            k['undo']()
            raise RuntimeError('commit failed')
        with patch.object(cs, '_commit', side_effect=boom), self.assertRaises(RuntimeError):
            gt.start(self.gid, 'test')
        self.assertEqual(held, [True])
        self.assertEqual(gt.list_talks(self.gid), [])

    def test_missing_goal_and_unknown_field(self):
        self.assertEqual(self.call('POST', '/api/v1/goals/nope/talks')[0], 404)
        self.assertEqual(self.call('GET', '/api/v1/goals/nope/talks')[0], 404)
        self.assertEqual(self.call('POST', self.url, {'model': 'x'})[1]['errors'][0]['path'], 'model')


class TalkMessages(GoalCase):
    """A message round trip with a fake model: what the model receives, the stored reply, running totals, refusals."""
    def setUp(self):
        super().setUp()
        self.seen = []
        self.prices = iter([0.012, None, 0.003])

        def fake(prompt, gid, who):
            self.seen.append((prompt, gid))
            self.who = who
            return {'reply': f'reply {len(self.seen)}', 'tokens_in': 100 * len(self.seen), 'tokens_out': 7, 'cost': next(self.prices),
                    'agent': 'claude', 'model': 'fake-1'}
        self.ctx['talk_model'] = fake
        self.sid = self.call('POST', self.url, {'why': 'talk it over'})[1]['id']
        self.murl = f'{self.url}/{self.sid}/messages'

    def test_round_trip_context_and_totals(self):
        code, out = self.call('POST', self.murl, {'text': 'Which boat should I rent?'})
        self.assertEqual(code, 200)
        self.assertEqual((out['reply']['text'], out['reply']['model'], out['reply']['cost']), ('reply 1', 'fake-1', 0.012))
        prompt, gid = self.seen[0]
        self.assertEqual(gid, self.gid)
        self.assertTrue(self.who.startswith('api:') and self.who != 'api:owner')     # a token, not the owner at the console
        me = 'API caller %s (not the owner)' % self.who.replace(':', '-')          # the prompt names the same caller as the dispatch
        heads = [prompt.index(x) for x in ('## Open questions\nWhich boat?', 'Keep it at two dollars', 'Life vest bought.',
                                           '0/0 milestones done', f'## {me} says now\nWhich boat should I rent?')]
        self.assertEqual(heads, sorted(heads))                       # goal parts in load order, the new message last
        self.assertNotIn('Talk so far', prompt)
        self.call('POST', self.murl, {'text': 'And a life vest?'})
        self.assertIn(f'## Talk so far\n{me}: Which boat should I rent?\n\nYou: reply 1', self.seen[1][0])
        self.assertTrue(self.seen[1][0].endswith(f'## {me} says now\nAnd a life vest?'))
        code, out = self.call('POST', self.murl, {'text': 'Thanks'})
        self.assertEqual(out['totals'], {'tokens_in': 600, 'tokens_out': 21, 'cost': 0.015, 'unpriced': 1})
        code, rec = self.call('GET', f'{self.url}/{self.sid}')
        self.assertEqual(code, 200)
        self.assertEqual(rec['totals'], out['totals'])
        self.assertEqual([m['role'] for m in rec['messages']], ['owner', 'model'] * 3)
        self.assertIsNone(rec['messages'][3]['cost'])                # an unknown price stays unknown, not 0
        self.assertTrue(gt.prompt_text({}, [], 'hi', 'api:owner').endswith('## Owner says now\nhi'))   # signed in: the owner
        stored = rjson(os.path.join(self.talks_dir(), self.sid + '.json'))
        self.assertEqual(schema_check.validate(stored, rjson(os.path.join(schema_check.SCHEMA_DIR, 'goal-talk.jsonschema'))), [])
        log = subprocess.run(['git', '-C', os.path.join(self.tmp, 'private'), 'log', '-1', '--format=%s'], capture_output=True, text=True).stdout
        self.assertTrue(log.strip().endswith(': talk message'))
        listed = self.call('GET', self.url)[1]['talks']
        self.assertEqual([t['id'] for t in listed], [self.sid])
        self.assertFalse({'messages', 'totals'} & set(listed[0]))     # the list stays a summary

    def test_second_message_while_waiting_is_refused(self):
        inner = []

        def slow(prompt, gid, who):                                  # the first message is still with the model
            inner.append(self.call('POST', self.murl, {'text': 'Also the insurance?'}))
            return {'reply': 'two plans', 'tokens_in': 1, 'tokens_out': 1, 'cost': 0.0}
        self.ctx['talk_model'] = slow
        self.assertEqual(self.call('POST', self.murl, {'text': 'Two budget plans?'})[0], 200)
        self.assertEqual((inner[0][0], inner[0][1]['error']), (409, 'talk_busy'))
        self.assertEqual(len(self.call('GET', f'{self.url}/{self.sid}')[1]['messages']), 2)
        self.assertEqual(self.call('POST', self.murl, {'text': 'Also the insurance?'})[0], 200)    # free again once answered

    def test_lowered_limit_refuses_like_start(self):
        goals.patch_settings(self.gid, {'limits': {'per_talk': 1000}}, 'test', 'tighten')
        big = gt.empty()
        big['state'] = 'sail ' * 2000
        goals.write(self.gid, 'memory.json', {'background': gt.render_background(big), 'summaries': [], 'files': []}, 'test', 'grow')
        code, out = self.call('POST', self.murl, {'text': 'hi'})
        self.assertEqual((code, out['errors'][0]['path']), (422, 'loaded.background'))
        self.assertEqual(self.seen, [])

    def test_unknown_finished_and_bad_messages_refused(self):
        self.assertEqual(self.call('POST', f'{self.url}/nope/messages', {'text': 'hi'})[0], 404)
        self.assertEqual(self.call('GET', f'{self.url}/nope')[0], 404)
        self.assertEqual(self.call('POST', f'/api/v1/goals/nope/talks/{self.sid}/messages', {'text': 'hi'})[0], 404)
        self.assertEqual(self.call('POST', self.murl, {'text': '  '})[0], 422)
        p = os.path.join(self.talks_dir(), self.sid + '.json')
        rec = rjson(p)
        with open(p, 'w') as f:
            json.dump(dict(rec, ended=rec['started']), f)
        code, out = self.call('POST', self.murl, {'text': 'hi'})
        self.assertEqual((code, out['error']), (409, 'talk_finished'))
        self.assertEqual(self.seen, [])                              # the model was never called

    def test_failed_model_keeps_nothing(self):
        def boom(prompt, gid, who):
            raise RuntimeError('dispatch failed')
        self.ctx['talk_model'] = boom
        code, out = self.call('POST', self.murl, {'text': 'hi'})
        self.assertEqual((code, out['error']), (502, 'model_failed'))
        self.assertEqual(self.call('GET', f'{self.url}/{self.sid}')[1]['messages'], [])


class TalkMemory(GoalCase):
    """Proposed memory entries: written at once only in the owner's exact words, each with an undo token that works once."""
    def setUp(self):
        super().setUp()
        self.props = []
        self.ctx['talk_model'] = lambda prompt, gid, who: {'reply': 'Noted.\n```memory\n%s\n```' % json.dumps(self.props), 'tokens_in': 1, 'tokens_out': 1, 'cost': 0.0}
        self.sid = self.owner('POST', self.url, {'why': 'decide'})[1]['id']
        self.murl = f'{self.url}/{self.sid}/messages'

    def owner(self, method, path, b=None):          # the signed-in owner, no token
        return api_v1.handle(method, path, {}, json.dumps(b).encode() if b is not None else b'', True, lambda: 'arthur', self.ctx)

    def entries(self):
        return goals.read(self.gid)['memory'].get('decided', [])

    def test_verbatim_entry_written_then_undone_once(self):
        self.props = [{'kind': 'decided', 'title': 'Boat', 'words': 'rent a small dinghy'}]
        code, out = self.owner('POST', self.murl, {'text': 'I think we rent a small dinghy, nothing bigger.'})
        self.assertEqual(code, 200)
        self.assertEqual(out['reply']['text'], 'Noted.')                   # the block is cut from what is shown
        self.assertEqual((len(out['memory']), out['dropped']), (1, []))
        w = out['memory'][0]
        self.assertEqual((w['kind'], w['title'], w['words']), ('decided', 'Boat', 'rent a small dinghy'))
        e = self.entries()[0]
        self.assertEqual((e['words'], e['source'], e['date']), ('rent a small dinghy', f'talk {self.sid}',
                                                                 datetime.datetime.fromtimestamp(NOW).astimezone().date().isoformat()))
        rec = self.owner('GET', f'{self.url}/{self.sid}')[1]
        self.assertEqual(rec['messages'][1]['memory'], out['memory'])        # the session notes what it wrote
        stored = rjson(os.path.join(self.talks_dir(), self.sid + '.json'))
        self.assertEqual(schema_check.validate(stored, rjson(os.path.join(schema_check.SCHEMA_DIR, 'goal-talk.jsonschema'))), [])
        git = lambda: subprocess.run(['git', '-C', os.path.join(self.tmp, 'private'), 'log', '--format=%s'], capture_output=True, text=True).stdout.splitlines()  # noqa: E731
        self.assertIn(f'api:owner: remember from talk {self.sid}', git())
        before = len(git())
        code, out2 = self.owner('POST', f'/api/v1/goals/{self.gid}/memory/undo', {'token': w['undo']})
        self.assertEqual(code, 200)
        self.assertEqual(self.entries(), [])
        self.assertEqual(len(git()), before + 1)                             # removed as a new commit
        code, out3 = self.owner('POST', f'/api/v1/goals/{self.gid}/memory/undo', {'token': w['undo']})
        self.assertEqual((code, out3['errors'][0]['path']), (422, 'token'))  # a double undo is refused

    def test_paraphrased_or_caller_words_dropped(self):
        self.props = [{'kind': 'decided', 'title': 'Boat', 'words': 'rent a little dinghy'}, {'kind': 'maybe', 'title': 'X', 'words': 'small'}]
        code, out = self.owner('POST', self.murl, {'text': 'I think we rent a small dinghy.'})
        self.assertEqual((code, out['memory']), (200, []))
        self.assertEqual([d['words'] for d in out['dropped']], ['rent a little dinghy', 'small'])
        self.assertIn('exact words', out['dropped'][0]['reason'])
        self.assertIn('unknown kind', out['dropped'][1]['reason'])
        self.assertEqual(self.entries(), [])
        self.assertEqual(self.owner('GET', f'{self.url}/{self.sid}')[1]['messages'][1]['dropped'], out['dropped'])
        self.props = [{'kind': 'not_doing', 'title': 'Yacht', 'words': 'no yacht'}]
        out = self.call('POST', self.murl, {'text': 'no yacht'})[1]          # a token caller is not the owner
        self.assertEqual((out['memory'], len(out['dropped'])), ([], 1))
        self.assertEqual(goals.read(self.gid)['memory'].get('not_doing', []), [])

    def test_same_entry_twice_undo_takes_its_own_and_lock_spans_read(self):
        a, b = {'kind': 'decided', 'title': 'Boat', 'words': 'rent a dinghy'}, {'kind': 'decided', 'title': 'Cabin', 'words': 'book a cabin'}
        self.props = [a, b, a]
        out = self.owner('POST', self.murl, {'text': 'rent a dinghy and book a cabin'})[1]
        self.assertEqual(self.owner('POST', f'/api/v1/goals/{self.gid}/memory/undo', {'token': out['memory'][2]['undo']})[0], 200)
        self.assertEqual([e['words'] for e in self.entries()], ['rent a dinghy', 'book a cabin'])
        lk, seen, real = os.path.join(self.tmp, 'private', '.git', 'goals-memory.lock'), [], goals.read
        def read(gid):                                   # while one add reads memory.json, nobody else can take the lock
            with open(lk) as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    seen.append('held')
            return real(gid)
        with patch.object(goals, 'read', read):
            goals.add_memory(self.gid, 'decided', 'T', 'w', 's', 'who', 'why')
        self.assertIn('held', seen)

    def test_secret_or_failure_keeps_nothing(self):
        self.props = [{'kind': 'decided', 'title': 'Boat', 'words': 'rent a dinghy'},
                      {'kind': 'decided', 'title': 'Key', 'words': '-----BEGIN ' + 'RSA PRIVATE KEY-----'}]
        self.assertEqual(self.owner('POST', self.murl, {'text': 'rent a dinghy'})[0], 422)
        self.assertEqual((self.entries(), self.owner('GET', f'{self.url}/{self.sid}')[1]['messages']), ([], []))
        self.props = self.props[:1]
        with patch.object(gt, '_keep', side_effect=OSError('disk full')):
            self.assertRaises(OSError, gt.send, self.gid, self.sid, 'rent a dinghy', 'api:owner', self.ctx['talk_model'], now=NOW)
        self.assertEqual(self.entries(), [])                 # the written entry was taken back

    def test_long_reply_keeps_its_block(self):
        import server
        block = '```memory\n%s\n```' % json.dumps([{'kind': 'decided', 'title': 'Boat', 'words': 'rent a dinghy'}])
        clipped = server._clip_reply('x' * 24000 + '\n' + block)
        self.assertEqual((len(clipped), gt.proposed({'reply': clipped})[0][0]['words']), (20000, 'rent a dinghy'))
        props, shown = gt.proposed({'reply': 'Noted.\n```memory\n[{"kind": "dec'})          # cut off: reported, not shown
        self.assertEqual((shown, gt.remember(self.gid, self.sid, props, [], 'api:owner', 'd')[1][0]['reason']),
                         ('Noted.', 'the memory block is cut off or not a JSON list'))


class ServerWiring(unittest.TestCase):
    def test_token_caller_slot_race_and_reported_model(self):
        import conductor_ledgers, server
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        log = os.path.join(tmp, conductor_ledgers.DISPATCH_LOG)
        os.makedirs(os.path.dirname(log))
        with open(log, 'w') as f:
            f.write(json.dumps({'job_id': 'j1', 'model': 'grok-4.7'}) + '\n')
        row = {'id': 't1', 'status': 'done', 'reply': 'ok', 'usage': {'input': 100, 'output': 20}, 'job_id': 'j1'}
        starts = []
        for p in (patch.object(server, 'STATE_DIR', tmp), patch.object(server.brain, 'pick', return_value={'agent': 'grok', 'model': None}),
                  patch.object(server, '_full', return_value=set()), patch.object(server, 'talk_tail', return_value=[row]),
                  patch.object(server, '_talk_start', side_effect=lambda *a, **k: starts.append(k) or 't1')):
            p.start()
            self.addCleanup(p.stop)
        with patch('estimate.equiv_usd', side_effect=lambda r: (0.00032, 'ok') if r['model'] == 'grok-4.7' else (None, 'x')):
            out = server._goal_talk_model('p', 'g', 'api:tok1')
        self.assertEqual((out['model'], out['cost'], out['tokens_in'], out['tokens_out'], starts[0]['frm']), ('grok-4.7', 0.00032, 100, 20, 'api-tok1'))
        self.assertIsNone(server._goal_talk_model('p', 'g', 'api:owner') and starts[1]['frm'])       # signed-in owner: the console
        self.assertEqual(starts[0]['clip'], server.GOAL_TALK_CLIP)       # a finish's whole background as JSON is not cut at 20,000
        self.assertEqual(len(server._talk_done_row('t', 0, None, True, '{' + 'x' * 21379 + '}', 1, None, server.GOAL_TALK_CLIP)['reply']), 21381)
        with patch.object(server, '_talk_start', side_effect=server.Bad('Grok is already running as many jobs')):
            self.assertRaises(RuntimeError, server._goal_talk_model, 'p', 'g', 'api:tok1')

    def test_site_passes_the_query_to_the_api(self):
        import server
        h, seen = server.Handler.__new__(server.Handler), []
        h.path, h.headers, h.client_address = '/api/v1/goals/g/talks/s?full=1', {}, ('127.0.0.1', 1)
        h.who, h._send, h.rfile = lambda: ('arthur', True), lambda *a: None, io.BytesIO()
        with patch.object(api_v1, 'handle', side_effect=lambda m, p, *a: seen.append(p) or (200, {})):
            h._api_v1('GET')
        self.assertEqual(seen, ['/api/v1/goals/g/talks/s?full=1'])        # GET .../talks/<sid>?full=1 reaches the archive


class FirstSession(GoalCase):
    """A new goal's first session: the fixed instruction, waiting items kept in the session, accepted or dismissed once."""
    def setUp(self):
        super().setUp()
        self.seen, self.reply = [], 'Where is the finish line?'
        self.ctx['talk_model'] = lambda prompt, gid, who: self.seen.append(prompt) or {'reply': self.reply, 'tokens_in': 1, 'tokens_out': 1, 'cost': 0.0}
        self.docs = os.path.join(self.tmp, 'sailing-notes')
        os.makedirs(self.docs)

    def test_first_instruction_once_then_conversation_moves_on(self):
        code, out = self.call('POST', self.url, {'why': 'first'})
        self.assertEqual((code, out['first']), (201, True))
        self.assertEqual(goals.read(self.gid)['goal']['conversation'], 'talked')
        self.call('POST', f'{self.url}/{out["id"]}/messages', {'text': 'Learn to sail'})
        self.assertTrue(self.seen[0].startswith(gt.FIRST))
        self.assertIn('Ask only what you cannot infer', self.seen[0])
        self.assertIn('finish line', self.seen[0])
        self.assertIn('where the material is', self.seen[0])
        self.assertIn('one or two questions at a time, never more', self.seen[0])
        self.assertIn('## Goal as the owner created it\nLearn to sail by summer', self.seen[0])    # its deadline is known, not asked
        code, later = self.call('POST', self.url, {'why': 'second'})
        self.assertFalse(later['first'])
        self.call('POST', f'{self.url}/{later["id"]}/messages', {'text': 'Next'})
        self.assertNotIn(gt.FIRST, self.seen[1])
        self.assertEqual({t['id']: t.get('first', False) for t in self.call('GET', self.url)[1]['talks']}, {out['id']: True, later['id']: False})

    def test_waiting_milestone_accepted_and_link_dismissed(self):
        sid = self.call('POST', self.url)[1]['id']
        items = [{'kind': 'milestone', 'name': 'Pass the dinghy course', 'short': 'Course'}, {'kind': 'link', 'path': self.docs},
                 {'kind': 'milestone', 'name': 'no short'}]
        import server
        self.reply = server._clip_reply('Two questions.' + 'x' * 20990 + '\n```memory\n%s\n```' % json.dumps(items))  # the site clips long replies
        code, out = self.call('POST', f'{self.url}/{sid}/messages', {'text': 'Learn to sail'})
        self.assertEqual(code, 200)
        self.assertTrue(out['reply']['text'].startswith('Two questions.x') and '```' not in out['reply']['text'])
        self.assertEqual([(w['kind'], w['state']) for w in out['waiting']], [('milestone', 'waiting'), ('link', 'waiting')])
        self.assertEqual(goals.read(self.gid)['milestones'], [])                       # nothing applied yet
        wurl = f'{self.url}/{sid}/waiting'
        for action in ('accept', 'dismiss'):
            self.assertEqual(self.call('POST', f'{wurl}/1', {'action': action})[0], 403)
        self.secret = None
        code, got = self.call('POST', f'{wurl}/0', {'action': 'accept'})
        self.assertEqual((code, got['waiting'][0]['state']), (200, 'accepted'))
        self.assertEqual([m['name'] for m in goals.read(self.gid)['milestones']], ['Pass the dinghy course'])
        code, got = self.call('POST', f'{wurl}/1', {'action': 'dismiss'})
        self.assertEqual((code, got['waiting'][1]['state']), (200, 'dismissed'))
        self.assertEqual(goals_files.manifest(self.gid)['links'], [])
        self.assertEqual(self.call('POST', f'{wurl}/0', {'action': 'accept'})[0], 422)   # decided once
        self.assertEqual(self.call('POST', f'{wurl}/5', {'action': 'accept'})[0], 404)
        self.assertEqual(self.call('POST', f'{wurl}/1', {'action': 'keep'})[0], 422)
        rec = self.call('GET', f'{self.url}/{sid}')[1]
        self.assertEqual([w['state'] for w in rec['waiting']], ['accepted', 'dismissed'])
        self.assertEqual(schema_check.validate(rjson(os.path.join(self.talks_dir(), sid + '.json')),
                                               rjson(os.path.join(schema_check.SCHEMA_DIR, 'goal-talk.jsonschema'))), [])

    def first_talk(self, items):
        sid = self.call('POST', self.url)[1]['id']
        self.reply = 'One question.\n```memory\n%s\n```' % json.dumps(items)
        self.assertEqual(len(self.call('POST', f'{self.url}/{sid}/messages', {'text': 'Learn to sail'})[1]['waiting']), len(items))
        self.secret = None
        return f'{self.url}/{sid}/waiting'

    def test_two_instructions_accepted_at_once_both_land(self):
        import threading
        wurl = self.first_talk([{'kind': 'instructions', 'text': 'Answer in English.'}, {'kind': 'instructions', 'text': 'Keep it short.'}])
        codes = []
        ts = [threading.Thread(target=lambda i=i: codes.append(self.call('POST', f'{wurl}/{i}', {'action': 'accept'})[0])) for i in (0, 1)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(codes, [200, 200])
        self.assertEqual(sorted(goals.read(self.gid)['instructions'].split()), sorted('Answer in English. Keep it short.'.split()))

    def test_retry_after_failed_item_commit_adds_the_milestone_once(self):
        import config_store as cs
        wurl = self.first_talk([{'kind': 'milestone', 'name': 'Pass the dinghy course', 'short': 'Course'}])
        real = cs._commit

        def talk_commit_fails(root, ps, message, undo=None):
            if any('/talks/' in x for x in ps):
                undo()
                raise RuntimeError('commit failed')
            return real(root, ps, message, undo)
        with patch.object(cs, '_commit', side_effect=talk_commit_fails):
            self.assertRaises(RuntimeError, self.call, 'POST', f'{wurl}/0', {'action': 'accept'})
        self.assertEqual(self.call('GET', wurl.rsplit('/', 1)[0])[1]['waiting'][0]['state'], 'waiting')
        self.assertEqual(self.call('POST', f'{wurl}/0', {'action': 'accept'})[0], 200)
        self.assertEqual([m['name'] for m in goals.read(self.gid)['milestones']], ['Pass the dinghy course'])


class FinishTalk(GoalCase):
    """Finishing with a fake model: a clean tidy-up, one that alters a decided entry, the archive and the full-text read."""
    def setUp(self):
        super().setUp()
        self.prompts, self.bg, self.summary, self.decisions = [], sample(), 'Picked a dinghy.', ['Rent a dinghy']
        self.bg['state'] = 'Boat picked: a dinghy.'

        def fake(prompt, gid, who):
            self.prompts.append(prompt)
            if prompt.startswith(gt.TIDY):
                return {'reply': json.dumps({'summary': self.summary, 'decisions': self.decisions, 'background': {
                    **{k: self.bg[k] for k in gt._FREE}, 'decided': [list(x) for x in self.bg['decided']]}}), 'tokens_in': 50, 'tokens_out': 9, 'cost': 0.001}
            return {'reply': 'A dinghy.', 'tokens_in': 10, 'tokens_out': 2, 'cost': 0.002}
        self.ctx['talk_model'] = self.fake = fake
        self.sid = self.call('POST', self.url, {'why': 'pick a boat'})[1]['id']
        self.assertEqual(self.call('POST', f'{self.url}/{self.sid}/messages', {'text': 'Which boat?'})[0], 200)
        self.furl = f'{self.url}/{self.sid}/finish'

    def git(self, *a):
        return subprocess.run(['git', '-C', os.path.join(self.tmp, 'private'), *a], capture_output=True, text=True).stdout.strip()

    def test_clean_finish_archives_and_rewrites_the_background(self):
        mem_before, head = goals.read(self.gid)['memory'], self.git('rev-parse', 'HEAD')
        code, out = self.call('POST', self.furl, {'why': 'done picking'})
        self.assertEqual(code, 200)
        self.assertEqual((out['summary'], out['decisions']), ('Picked a dinghy.', ['Rent a dinghy']))
        self.assertIn('## Current state\nBoat picked: a dinghy.\n', out['background'])
        self.assertIn('You: A dinghy.', self.prompts[-1])
        mem = goals.read(self.gid)['memory']
        self.assertEqual(mem['background'], gt.render_background(self.bg))
        self.assertEqual({k: v for k, v in mem.items() if k != 'background'}, {k: v for k, v in mem_before.items() if k != 'background'})
        self.assertEqual(self.git('rev-list', '--count', f'{head}..HEAD'), '1')                 # one commit with who and why
        self.assertTrue(self.git('log', '-1', '--format=%s').endswith(': done picking'))
        changed = set(self.git('show', '--name-only', '--format=', 'HEAD').split('\n'))
        self.assertEqual(changed, {f'goals/{self.gid}/{x}' for x in (f'talks/{self.sid}.json', f'archive/{self.sid}.json', 'memory.json', 'goal.json')})
        rec = rjson(os.path.join(self.talks_dir(), self.sid + '.json'))
        self.assertEqual(schema_check.validate(rec, rjson(os.path.join(schema_check.SCHEMA_DIR, 'goal-talk.jsonschema'))), [])
        self.assertNotIn('messages', rec)
        self.assertEqual((rec['ended'], rec['totals']['tokens_in'], rec['totals']['cost']),
                         (datetime.datetime.fromtimestamp(NOW).astimezone().isoformat(timespec='seconds'), 60, 0.003))
        listed = self.call('GET', self.url)[1]['talks'][0]
        self.assertEqual((listed['summary'], 'messages' in listed), ('Picked a dinghy.', False))
        self.assertEqual(self.call('GET', f'{self.url}/{self.sid}')[1]['messages'], [])
        code, full = self.call('GET', f'{self.url}/{self.sid}?full=1')
        self.assertEqual((code, [m['text'] for m in full['messages']]), (200, ['Which boat?', 'A dinghy.']))
        arch = rjson(os.path.join(self.tmp, 'private', 'goals', self.gid, 'archive', self.sid + '.json'))
        self.assertEqual(len(arch['messages']), 2)
        self.assertNotIn('A dinghy.', json.dumps(gt.load(self.gid, self.ctx['backlog'], self.tmp)))   # the archive is never loaded
        self.assertEqual(self.call('POST', f'{self.url}/{self.sid}/messages', {'text': 'More?'})[1]['error'], 'talk_finished')
        self.assertEqual(self.call('POST', self.furl)[1]['error'], 'talk_finished')

    def test_altered_decided_entry_rejected_nothing_written(self):
        self.bg['decided'][0] = ('Weekly cap', self.bg['decided'][0][1].replace('two dollars', 'three dollars'))
        before, head = goals.read(self.gid)['memory'], self.git('rev-parse', 'HEAD')
        rec = rjson(os.path.join(self.talks_dir(), self.sid + '.json'))
        code, out = self.call('POST', self.furl)
        self.assertEqual((code, out['error']), (409, 'tidy_rejected'))
        self.assertIn('changed: Weekly cap', out['reasons'][0])
        self.assertEqual((goals.read(self.gid)['memory'], self.git('rev-parse', 'HEAD')), (before, head))
        self.assertEqual(rjson(os.path.join(self.talks_dir(), self.sid + '.json')), rec)          # still open, messages kept
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'private', 'goals', self.gid, 'archive')))
        self.assertEqual(self.call('POST', f'{self.url}/{self.sid}/messages', {'text': 'Still here?'})[0], 200)

    def test_record_over_limits_summary_and_bad_json_rejected(self):
        goals.patch_settings(self.gid, {'limits': {'summary': 100}}, 'test', 'tighten')
        self.summary = 'word ' * 400
        self.assertIn('limits.summary = 100', self.call('POST', self.furl)[1]['reasons'][0])
        self.ctx['talk_model'] = lambda p, g, w: {'reply': 'I tidied it.'}
        self.assertEqual(self.call('POST', self.furl)[1]['error'], 'tidy_rejected')
        self.assertNotIn('ended', rjson(os.path.join(self.talks_dir(), self.sid + '.json')))
        self.ctx['talk_model'], self.summary, self.decisions = self.fake, 'Picked a dinghy.', 'Rent a dinghy.'      # a string, not a list
        self.assertEqual(self.call('POST', self.furl)[1]['error'], 'tidy_rejected')

    def owner(self, method, path, b=None):          # the signed-in owner, no token
        return api_v1.handle(method, path, {}, json.dumps(b).encode() if b is not None else b'', True, lambda: 'arthur', self.ctx)

    def still_open(self, head, messages=2):
        rec = rjson(os.path.join(self.talks_dir(), self.sid + '.json'))
        self.assertEqual((self.git('rev-parse', 'HEAD'), 'ended' in rec, len(rec['messages'])), (head, False, messages))

    def test_disk_full_mid_write_puts_everything_back(self):
        import config_store as cs
        before, head, real = goals.read(self.gid)['memory'], self.git('rev-parse', 'HEAD'), cs._restore
        rp = os.path.join(self.talks_dir(), self.sid + '.json')

        def full(path, data):
            if path == rp and data and b'archived' in data:
                raise OSError(28, 'No space left on device')
            return real(path, data)
        with patch.object(cs, '_restore', side_effect=full):
            self.assertRaises(OSError, gt.finish, self.gid, self.sid, 'api:owner', self.fake, 'done')
        self.still_open(head)
        self.assertEqual(goals.read(self.gid)['memory'], before)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'private', 'goals', self.gid, 'archive', self.sid + '.json')))
        self.assertEqual(self.call('POST', self.furl)[0], 200)                     # and it can be finished once there is room

    def test_disk_full_while_putting_back_still_restores_the_background(self):
        import config_store as cs
        before, head, real = goals.read(self.gid)['memory'], self.git('rev-parse', 'HEAD'), cs._restore
        rp, state = os.path.join(self.talks_dir(), self.sid + '.json'), {'full': False}

        def full(path, data):                       # the disk fills up at the record and stays full
            if state['full'] or (path == rp and data and b'archived' in data):
                state['full'] = True
                raise OSError(28, 'No space left on device')
            return real(path, data)
        with patch.object(cs, '_restore', side_effect=full):
            self.assertRaises(OSError, gt.finish, self.gid, self.sid, 'api:owner', self.fake, 'done')
        self.still_open(head)
        self.assertEqual(goals.read(self.gid)['memory'], before)
        d = os.path.join(self.tmp, 'private', 'goals', self.gid)
        self.assertFalse(os.path.exists(os.path.join(d, 'archive', self.sid + '.json')))
        self.assertEqual([f for _, _, fs in os.walk(d) for f in fs if f.endswith(('.bak', '.tmp'))], [])

    def test_missing_background_fields_rejected(self):
        real, head = self.fake, self.git('rev-parse', 'HEAD')

        def lossy(prompt, gid, who):
            out = real(prompt, gid, who)
            if prompt.startswith(gt.TIDY):
                got = json.loads(out['reply'])
                del got['decisions'], got['background']['not_doing'], got['background']['questions']
                out['reply'] = json.dumps(got)
            return out
        self.ctx['talk_model'] = lossy
        code, out = self.call('POST', self.furl)
        self.assertEqual((code, out['error']), (409, 'tidy_rejected'))
        self.assertIn('every field present', out['reasons'][0])
        self.still_open(head)

    def test_accepted_proposal_is_in_the_prompt_and_the_record(self):
        p = os.path.join(self.talks_dir(), self.sid + '.json')
        rec = rjson(p)
        rec['waiting'] = [{'kind': 'milestone', 'name': 'Pass the dinghy course', 'short': 'Course', 'state': 'accepted', 'at': rec['started']},
                          {'kind': 'link', 'path': '/x', 'state': 'dismissed', 'at': rec['started']}]
        with open(p, 'w', encoding='utf-8') as f:
            json.dump(rec, f)
        self.decisions = []
        code, out = self.call('POST', self.furl)
        self.assertEqual(code, 200)
        self.assertIn('Accepted milestone: Pass the dinghy course / Course', self.prompts[-1])
        self.assertIn('Dismissed link: /x', self.prompts[-1])
        self.assertEqual(out['decisions'], ['Accepted milestone: Pass the dinghy course / Course'])
        self.assertEqual(self.call('GET', self.url)[1]['talks'][0]['decisions'], out['decisions'])

    def test_memory_added_meanwhile_keeps_the_new_background(self):
        import threading
        real, out = goals._mem, {}

        def racing(gid, kind):                       # add_memory has read memory.json; a finish starts now
            got = real(gid, kind)
            t = threading.Thread(target=lambda: out.update(r=self.call('POST', self.furl)))
            t.start()
            t.join(1)
            out['blocked'] = t.is_alive()            # it waits for add_memory instead of committing under it
            out['t'] = t
            return got
        with patch.object(goals, '_mem', side_effect=racing):
            goals.add_memory(self.gid, 'decided', 'Boat', 'rent a dinghy', 'test', 'test', 'add')
        out['t'].join()
        mem = goals.read(self.gid)['memory']
        self.assertEqual((out['blocked'], out['r'][0]), (True, 200))
        self.assertEqual((mem['background'], [e['title'] for e in mem['decided']]), (gt.render_background(self.bg), ['Boat']))

    def test_new_decided_text_must_be_the_owners_words(self):
        self.bg['decided'].append(('Launch', 'Which boat?'))            # said by the API token caller, not the owner
        head = self.git('rev-parse', 'HEAD')
        code, out = self.call('POST', self.furl)
        self.assertEqual((code, out['error']), (409, 'tidy_rejected'))
        self.assertIn("not the owner's exact words", out['reasons'][0])
        self.assertIn('API caller api-', self.prompts[-1])
        self.assertNotIn('Owner: Which boat?', self.prompts[-1])
        self.still_open(head)
        self.assertEqual(self.owner('POST', f'{self.url}/{self.sid}/messages', {'text': 'Go live on Friday.'})[0], 200)
        self.bg['decided'][-1] = ('Launch', 'Go live on Friday.')
        head = self.git('rev-parse', 'HEAD')
        code, out = self.call('POST', self.furl)
        self.assertEqual((code, out['reasons']), (409, ['only the owner can add decided text when finishing a talk']))
        self.still_open(head, messages=4)
        self.assertEqual(self.owner('POST', self.furl)[0], 200)

    def test_secret_in_why_refused_before_anything(self):
        head, n = self.git('rev-parse', 'HEAD'), len(self.prompts)
        code, out = self.call('POST', self.furl, {'why': 'done -----BEGIN ' + 'RSA PRIVATE KEY-----'})
        self.assertEqual((code, len(self.prompts)), (422, n))
        self.still_open(head)
        self.assertNotIn('PRIVATE KEY', self.git('log', '--format=%B'))

    def test_tidy_replies_are_not_sent_to_jev(self):
        import ast
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'skills', 'dispatch', 'dispatch'), encoding='utf-8').read()
        skip = next(ast.literal_eval(n.value) for n in ast.parse(src).body
                    if isinstance(n, ast.Assign) and getattr(n.targets[0], 'id', '') == 'JEV_SKIP_TASK')
        self.assertTrue(gt.tidy_prompt('bg', []).startswith(skip))         # a token caller's tidy-up skips Jev too
        self.assertIn('not a.task.startswith(JEV_SKIP_TASK)', src)


class IdleFinish(FinishTalk):
    """A talk idle past limits.talk_idle_minutes finishes by itself (the clock is injected; the last message is at the pinned NOW)."""
    def sweep(self, minutes):
        return gt.finish_idle(self.fake, NOW + minutes * 60)

    def ended(self):
        return bool(rjson(os.path.join(self.talks_dir(), self.sid + '.json')).get('ended'))

    def test_finishes_at_31_minutes_not_at_29(self):
        self.assertEqual(self.sweep(29), [])
        self.assertFalse(self.ended())
        self.assertEqual(self.sweep(31), [(self.gid, self.sid, 'finished')])
        self.assertTrue(self.ended())
        self.assertEqual(self.sweep(90), [])                                   # already finished: nothing more

    def test_custom_interval(self):
        goals.patch_settings(self.gid, {'limits': {'talk_idle_minutes': 60}}, 'test', 'longer idle')
        self.assertEqual(self.sweep(31), [])
        self.assertEqual(self.sweep(61), [(self.gid, self.sid, 'finished')])
        self.assertTrue(self.ended())
        with self.assertRaises(Exception):
            goals.patch_settings(self.gid, {'limits': {'talk_idle_minutes': 3}}, 'test', 'too short')

    def test_rejected_tidy_up_stays_open_and_is_recorded_once(self):
        self.bg['decided'] = [['Changed', 'text']]
        out = self.sweep(31)
        self.assertEqual((out[0][:2], isinstance(out[0][2], list)), ((self.gid, self.sid), True))
        self.assertFalse(self.ended())
        rec = rjson(os.path.join(self.talks_dir(), self.sid + '.json'))
        self.assertEqual(rec['idle_rejected']['reasons'], out[0][2])
        n = len(self.prompts)
        self.assertEqual(gt.finish_idle(self.fake, NOW + 32 * 60), [])        # not tried again without a newer message
        self.assertEqual(len(self.prompts), n)

    def test_a_write_during_the_tidy_up_is_retried_not_recorded(self):
        fake, hit = self.fake, []

        def racing(prompt, gid, who):           # another talk of this goal writes a new background meanwhile
            if prompt.startswith(gt.TIDY) and not hit:
                hit.append(1)
                g = goals.read(gid)
                goals._write_all(gid, {'memory.json': dict(g['memory'], background=gt.render_background(dict(self.bg, state='Moved on.')))},
                                 'test', 'other talk')
            return fake(prompt, gid, who)
        self.assertEqual(gt.finish_idle(racing, NOW + 31 * 60), [])
        self.assertFalse(self.ended())
        self.assertNotIn('idle_rejected', rjson(os.path.join(self.talks_dir(), self.sid + '.json')))
        self.assertEqual(self.sweep(32), [(self.gid, self.sid, 'finished')])     # the next sweep tries again

    def test_a_secret_looking_reason_is_withheld(self):
        key = '-----BEGIN ' + 'RSA PRIVATE KEY-----'
        self.bg['decided'] = self.bg['decided'] + [(key, 'never said')]
        out = self.sweep(31)
        self.assertEqual(out, [(self.gid, self.sid, ['reason withheld: it looks like a secret'])])
        self.assertNotIn('PRIVATE KEY', json.dumps(rjson(os.path.join(self.talks_dir(), self.sid + '.json'))))
        self.assertNotIn('PRIVATE KEY', self.git('log', '-p'))

    def test_the_site_sweeps_every_minute_on_its_own_thread(self):
        import inspect, threading, server
        gate, ran = threading.Event(), []

        def slow(model, now):                   # a tidy-up that takes minutes must not hold the housekeeper
            gate.wait(10)
            ran.append(now)
            return []
        with patch.object(server.goals_talk, 'finish_idle', slow):
            t = server.goal_idle_sweep(NOW)
            self.assertTrue(t.is_alive())
            self.assertIsNone(server.goal_idle_sweep(NOW + 60))                 # one sweep at a time
            gate.set()
            t.join(10)
            server.goal_idle_sweep(NOW + 120).join(10)
        self.assertEqual(ran, [NOW, NOW + 120])
        src = inspect.getsource(server.housekeeper)
        self.assertGreater(src.index('goal_idle_sweep(time.time())'), src.index("_maint['readiness_ran'] = True"))     # outside the hourly block

    def test_message_after_the_sweep_looked_keeps_the_talk_open(self):
        real = gt.finish

        def late(gid, sid, *a, **k):            # the owner writes between the sweep's read and the tidy-up
            gt.send(gid, sid, 'one more thing', 'api:owner', self.fake, now=NOW + 30 * 60)
            return real(gid, sid, *a, **k)
        with patch('goals_talk.finish', late):
            self.assertEqual(self.sweep(31), [])
        self.assertFalse(self.ended())
        self.assertFalse(any(p.startswith(gt.TIDY) for p in self.prompts))

    def test_a_failed_model_run_does_not_stop_the_other_talks(self):
        second = self.call('POST', self.url, {'why': 'pick a dock'})[1]['id']
        first, calls = min(self.sid, second), []

        def flaky(prompt, gid, who):
            if prompt.startswith(gt.TIDY) and not calls:
                calls.append(1)
                raise RuntimeError('the run failed')
            return self.fake(prompt, gid, who)
        out = gt.finish_idle(flaky, NOW + 31 * 60)
        self.assertEqual([(s, r if r == 'finished' else r.split(':')[0]) for _, s, r in out],
                         [(first, 'failed'), (max(self.sid, second), 'finished')])


if __name__ == '__main__':
    unittest.main()
