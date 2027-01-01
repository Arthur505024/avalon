"""GET/POST /api/v1/goals and GET /api/v1/goals/{id}: switches, scopes, create, list, read with progress, 404, docs in step."""
import _util  # noqa: F401
import _api
import errno, json, os, shutil, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

from avalon import api_tokens as tk, api_v1
import goals

DOCS = os.path.join(_util.CORE, 'docs', 'api')
NAMES = [e['name'] for e in api_v1.ENDPOINTS]


class Base(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('time.time', return_value=1_000_000_000))
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        p = patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'private')})
        p.start()
        self.addCleanup(p.stop)
        self.ctx = {'tokens': os.path.join(self.tmp, 'tokens.json'), 'backlog': os.path.join(self.tmp, 'tasks.json'), 'state_dir': self.tmp}
        self.secret = tk.create('t', ['goals:read', 'goals:write'], {'core': ['hub-web/']}, path=self.ctx['tokens'])[1]

    def switch(self, api=True, off=()):
        _api.switch_all(api, off)

    def call(self, method, path, b=None, secret=None, session=False):
        if self.secret is False:
            secret, session = False, True
        h = {'Authorization': f'Bearer {secret or self.secret}'} if secret is not False else {}
        return api_v1.handle(method, path, h, json.dumps(b).encode() if b is not None else b'', True, lambda: session, self.ctx)


class Switches(Base):
    def test_master_off_answers_before_anything(self):
        for method, path in (('GET', '/api/v1/goals'), ('POST', '/api/v1/goals'), ('GET', '/api/v1/goals/x')):
            self.assertEqual(self.call(method, path, {'sentence': 'x'})[1]['error'], 'api_disabled')
        self.assertFalse(os.path.isdir(os.path.join(self.tmp, 'private', 'goals')))

    def test_each_endpoint_switch(self):
        tk.set_switch('api', True, 'test', [])
        self.assertEqual(self.call('GET', '/api/v1/goals')[1]['endpoint'], 'goals.list')     # new endpoints start off
        for name, method, path in (('goals.list', 'GET', '/api/v1/goals'), ('goals.create', 'POST', '/api/v1/goals'),
                                   ('goals.read', 'GET', '/api/v1/goals/x')):
            self.switch(off=(name,))
            self.assertEqual(self.call(method, path, {'sentence': 'x'}), (503, {'error': 'endpoint_disabled', 'endpoint': name,
                                                                               'message': f'{name} is switched off on this install.'}))


class Goals(Base):
    def setUp(self):
        super().setUp()
        self.switch()

    def test_scope_and_credentials(self):
        ro = tk.create('ro', ['goals:read'], {'core': ['hub-web/']}, path=self.ctx['tokens'])[1]
        self.assertEqual(self.call('POST', '/api/v1/goals', {'sentence': 'x'}, secret=ro)[1]['error'], 'insufficient_scope')
        q = tk.create('q', ['quests:read'], {'core': ['hub-web/']}, path=self.ctx['tokens'])[1]
        self.assertEqual(self.call('GET', '/api/v1/goals', secret=q)[1]['error'], 'insufficient_scope')
        self.assertEqual(self.call('GET', '/api/v1/goals', secret=False)[1]['error'], 'unauthorized')
        self.assertEqual(self.call('GET', '/api/v1/goals', secret=False, session=True)[0], 200)

    def test_create_errors_and_list(self):
        for b, path in (({}, 'sentence'), ({'sentence': '  '}, 'sentence'), ({'sentence': 3}, 'sentence'), ({'sentence': 'a', 'x': 1}, 'x')):
            code, out = self.call('POST', '/api/v1/goals', b)
            self.assertEqual((code, out['error']), (422, 'invalid_request'), b)
            self.assertIn(path, [e['path'] for e in out['errors']])
            self.assertTrue(all(e['message'] and e['hint'] for e in out['errors']))
        self.assertEqual(self.call('POST', '/api/v1/goals', [1])[1]['error'], 'malformed_json')
        code, out = self.call('POST', '/api/v1/goals', {'sentence': 'Faster morning brief'})
        self.assertEqual((code, out['id'], out['progress'], out['links']['self']),
                         (201, 'faster-morning-brief', {'done': 0, 'total': 0}, '/api/v1/goals/faster-morning-brief'))
        self.assertEqual(goals.read('faster-morning-brief')['goal']['created_by'], f'api:{self.secret.split("_")[1]}')
        code, out = self.call('GET', '/api/v1/goals')
        self.assertEqual((code, [g['id'] for g in out['goals']]), (200, ['faster-morning-brief']))

    def test_read_with_progress_waiting_and_cards_and_404(self):
        gid = self.call('POST', '/api/v1/goals', {'sentence': 'Ship it'})[1]['id']
        goals.add_milestone(gid, {'name': 'One', 'short': 'one', 'state': 'done', 'needs': []}, 'test', 'm1')
        goals.add_milestone(gid, {'name': 'Two', 'short': 'two', 'state': 'now', 'needs': [0]}, 'test', 'm2')
        json.dump({'tasks': [{'id': 'c1', 'title': 'first', 'status': 'done', 'goal': gid, 'milestone': 0},
                             {'id': 'c2', 'title': 'second', 'status': 'paused', 'goal': gid, 'milestone': 1},
                             {'id': 'c3', 'title': 'loose', 'status': 'todo', 'goal': gid}]}, open(self.ctx['backlog'], 'w'))
        code, out = self.call('GET', f'/api/v1/goals/{gid}')
        self.assertEqual((code, out['progress'], out['waiting']), (200, {'done': 1, 'total': 2}, 1))
        self.assertEqual([[c['id'] for c in m['cards']] for m in out['milestones']], [['c1'], ['c2']])
        self.assertEqual(out['milestones'][1]['cards'][0]['state'], 'paused')
        self.assertEqual([c['id'] for c in out['unassigned']], ['c3'])
        self.assertEqual(self.call('GET', '/api/v1/goals')[1]['goals'][0]['progress'], {'done': 1, 'total': 2})
        for bad in ('nope', 'BAD_ID'):
            code, out = self.call('GET', f'/api/v1/goals/{bad}')
            self.assertEqual((code, out['error']), (404, 'not_found'), bad)

    def test_other_methods_routed_with_json_bodies(self):
        for m in ('PATCH', 'PUT', 'DELETE'):
            self.assertEqual(self.call(m, '/api/v1/goals/x/y', {'a': 1})[0], 404)
        with patch.object(api_v1, 'ENDPOINTS', api_v1.ENDPOINTS + [{'method': 'PATCH', 'path': '/api/v1/goals/{id}/y', 'name': 'goals.read',
                                                                     'scope': 'goals:read', 'fn': lambda ctx, m, b, t: (200, b)}]):
            self.assertEqual(self.call('PATCH', '/api/v1/goals/x/y', {'a': 1}), (200, {'a': 1}))


WRITES = [(e['name'], e['method'], e['path'].replace('{n}', '0').replace('{entry}', 'decided-0'))
          for e in api_v1.GOAL_WRITES]


class Writes(Base):
    def setUp(self):
        super().setUp()
        self.switch()
        self.gid = self.call('POST', '/api/v1/goals', {'sentence': 'Ship it'})[1]['id']
        self.who = f'api:{self.secret.split("_")[1]}'

    def last_commit(self):
        import subprocess
        return subprocess.run(['git', '-C', os.path.join(self.tmp, 'private'), 'log', '-1', '--format=%s'], capture_output=True, text=True).stdout.strip()

    def test_each_write_has_switch_and_needs_write_scope(self):
        self.assertEqual(len(WRITES), 9)
        ro = tk.create('ro', ['goals:read'], {'core': ['hub-web/']}, path=self.ctx['tokens'])[1]
        for name, method, path in WRITES:
            path = path.replace('{id}', self.gid)
            self.assertEqual(api_v1.ENDPOINTS[NAMES.index(name)]['scope'], 'goals:write')
            self.assertEqual(self.call(method, path, {}, secret=ro)[1]['error'], 'insufficient_scope', name)
            self.switch(off=(name,))
            self.assertEqual(self.call(method, path, {})[1], {'error': 'endpoint_disabled', 'endpoint': name,
                                                              'message': f'{name} is switched off on this install.'})
            self.switch()
            self.assertEqual(self.call(method, path.replace(self.gid, 'nope', 1), {}, False, True)[0], 404, name)

    def test_token_settings_and_decisions(self):
        url = f'/api/v1/goals/{self.gid}'
        before = goals.read(self.gid)
        for key in set(goals.SETTINGS) - {'name', 'purpose'} | {'_api_tokens'}:
            code, out = self.call('PATCH', url, {'name': 'Changed', key: True})
            self.assertEqual((code, out['error']), (403, 'not_allowed'), key)
            self.assertIn('owner', out['message'])
        for name, method, path in WRITES:
            if name.startswith('goals.memory.'):
                self.assertEqual(self.call(method, path.replace('{id}', self.gid), {})[0], 403)
        self.assertEqual(goals.read(self.gid), before)
        self.assertEqual(self.call('PATCH', url, {'name': 'New', 'purpose': 'Testing', 'on': False})[0], 200)
        self.assertEqual(self.call('PUT', url + '/instructions', {'text': 'Keep it brief.'})[0], 200)

    def test_token_updates_instructions_on_legacy_goal(self):
        goal = goals.create('Existing goal', 'arthur')
        gid = goal['id']
        path = Path(self.tmp, 'private', 'goals', gid, 'goal.json')
        path.write_text(json.dumps(dict(goal, weekly_budget=None)))

        code, out = self.call('PUT', f'/api/v1/goals/{gid}/instructions', {'text': 'Be brief.'})

        self.assertEqual((code, out['instructions']), (200, 'Be brief.'))
        saved = goals.read(gid)
        self.assertEqual(saved['instructions'], 'Be brief.')
        self.assertEqual(saved['goal'], dict(goal, _api_tokens=[self.who[4:]]))
        self.assertEqual(self.last_commit(), f'{self.who}: set goal instructions')

    def test_failed_token_instruction_write_does_not_record_origin(self):
        gid = goals.create('Existing goal', 'arthur')['id']
        url = f'/api/v1/goals/{gid}/instructions'
        before, commit = goals.read(gid), self.last_commit()
        folder = Path(self.tmp, 'private', 'goals', gid)
        real_open, real_replace = os.open, os.replace

        def fail_open(path, flags, *args, **kwargs):
            if Path(path).name.startswith('instructions.md') and flags & os.O_WRONLY:
                raise OSError(errno.ENOSPC, 'disk full')
            return real_open(path, flags, *args, **kwargs)

        def fail_replace(src, dst):
            if Path(dst).name == 'instructions.md':
                raise OSError(errno.ENOSPC, 'disk full')
            return real_replace(src, dst)

        for name, fail in (('open', fail_open), ('replace', fail_replace)):
            with self.subTest(operation=name):
                with patch.object(os, name, side_effect=fail), self.assertRaises(OSError) as err:
                    self.call('PUT', url, {'text': 'Be brief.'})
                self.assertEqual(err.exception.errno, errno.ENOSPC)
                self.assertEqual(goals.read(gid), before)
                self.assertEqual(self.last_commit(), commit)
                self.assertEqual({p.name for p in folder.iterdir()}, set(goals.FILES))

        self.assertEqual(self.call('PUT', url, {'text': 'Be brief.'})[0], 200)
        saved = goals.read(gid)
        self.assertEqual((saved['instructions'], goals.api_sources(saved['goal'])), ('Be brief.', {self.who[4:]}))

    def test_settings_and_limit_refusal(self):
        self.secret, self.who = False, 'api:owner'
        code, out = self.call('PATCH', f'/api/v1/goals/{self.gid}', {'on': False, 'limits': {'instructions': 300}})
        self.assertEqual((code, out['on'], out['limits']['instructions'], out['limits']['background']), (200, False, 300, 3000))
        self.assertEqual(self.last_commit(), f'{self.who}: change goal settings')
        code, out = self.call('PATCH', f'/api/v1/goals/{self.gid}', {'limits': {'background': 999}, 'id': 'x'})
        self.assertEqual(code, 422)
        self.assertEqual([e['path'] for e in out['errors']], ['id'])
        out = self.call('PATCH', f'/api/v1/goals/{self.gid}', {'weekly_budget': 0})[1]
        self.assertEqual(out['errors'][0]['path'], 'weekly_budget')
        code, out = self.call('PUT', f'/api/v1/goals/{self.gid}/instructions', {'text': 'word ' * 2000})
        self.assertEqual((code, out['errors'][0]['path']), (422, 'instructions'))
        self.assertIn('limits.instructions', out['errors'][0]['message'])
        code, out = self.call('PUT', f'/api/v1/goals/{self.gid}/instructions', {'text': 'Be brief.'}, secret=False, session=True)
        self.assertEqual((code, out['instructions']), (200, 'Be brief.'))
        self.assertEqual((goals.read(self.gid)['instructions'], self.last_commit()), ('Be brief.', 'api:owner: set goal instructions'))
        self.assertEqual(self.call('PUT', f'/api/v1/goals/{self.gid}/instructions', {'text': 3})[1]['errors'][0]['path'], 'text')

    def test_a_move_needs_the_switch_of_the_order_endpoint_too(self):
        gid = goals.create('Swim', 'a')['id']
        for n in 'ab':
            goals.add_milestone(gid, {'name': n, 'short': n, 'state': 'later', 'needs': []}, 'a', 'b')
        path = f'/api/v1/goals/{gid}/milestones/1'
        self.switch(off=('goals.milestones.order',))
        code, out = self.call('PATCH', path, {'position': 0})
        self.assertEqual((code, out['error'], [m['name'] for m in goals.milestones_of(gid)]), (503, 'endpoint_disabled', ['a', 'b']))
        self.assertEqual(self.call('PATCH', path, {'state': 'now'})[0], 200)
        self.switch()
        self.assertEqual((self.call('PATCH', path, {'position': 0})[0], [m['name'] for m in goals.milestones_of(gid)]), (200, ['b', 'a']))

    def test_milestones_add_edit_order_and_cycle(self):
        url = f'/api/v1/goals/{self.gid}/milestones'
        self.assertEqual(self.call('POST', url, {'name': 'One', 'short': 'one', 'state': 'now', 'needs': []})[:1], (201,))
        code, out = self.call('POST', url, {'name': 'Two', 'short': 'two', 'state': 'next', 'needs': [0]})
        self.assertEqual((code, out['index'], self.last_commit()), (201, 1, f'{self.who}: add milestone'))
        code, out = self.call('PATCH', f'{url}/0', {'needs': [1]})
        self.assertEqual(code, 422)
        self.assertIn('cycle', out['errors'][0]['message'])
        self.assertEqual(self.call('PATCH', f'{url}/5', {'state': 'done'})[1]['errors'][0]['path'], 'index')
        code, out = self.call('PATCH', f'{url}/0', {'state': 'done'})
        self.assertEqual((code, out['milestones'][0]['state']), (200, 'done'))
        code, out = self.call('PUT', f'{url}/order', {'order': [1, 0]})
        self.assertEqual((code, [m['short'] for m in out['milestones']], out['milestones'][0]['needs']), (200, ['two', 'one'], [1]))
        for bad in ({'order': [0]}, {'order': 'x'}, {}):
            self.assertEqual(self.call('PUT', f'{url}/order', bad)[1]['errors'][0]['path'], 'order')

    def test_memory_add_edit_remove_undo(self):
        self.secret, self.who = False, 'api:owner'
        url = f'/api/v1/goals/{self.gid}/memory'
        code, out = self.call('POST', url, {'kind': 'decided', 'title': 'Short', 'words': 'Keep it short.', 'source': 'chat'})
        self.assertEqual((code, out['entry'], out['decided'][0]['entry']), (201, 'decided-0', 'decided-0'))
        self.assertEqual(self.call('POST', url, {'kind': 'maybe', 'title': 'x', 'words': 'x', 'source': 'x'})[1]['errors'][0]['path'], 'kind')
        code, out = self.call('PATCH', f'{url}/decided-0', {'title': 'Shorter'})
        self.assertEqual((code, out['decided'][0]['title'], self.last_commit()), (200, 'Shorter', f'{self.who}: edit memory decided-0'))
        self.assertEqual(self.call('PATCH', f'{url}/decided-0', {'colour': 'red'})[1]['errors'][0]['path'], 'colour')
        code, out = self.call('DELETE', f'{url}/decided-0')
        self.assertEqual((code, out['decided']), (200, []))
        self.assertEqual(self.call('DELETE', f'{url}/decided-3')[1]['errors'][0]['path'], 'index')
        code, back = self.call('POST', f'{url}/undo', {'token': out['undo']})
        self.assertEqual((code, back['decided'][0]['title']), (200, 'Shorter'))
        self.assertEqual(self.call('POST', f'{url}/undo', {'token': out['undo']})[1]['errors'][0]['path'], 'token')


class ReadsForThePage(Base):
    """What the Talk and Memory tabs need to read, and that a token with goals:read sees the same and no more."""
    def setUp(self):
        super().setUp()
        self.switch()
        self.gid = goals.create('Ship it', 'arthur')['id']
        self.url = f'/api/v1/goals/{self.gid}'
        self.reader = tk.create('ro', ['goals:read'], {'core': ['hub-web/']}, path=self.ctx['tokens'])[1]

    def both(self, path):
        seen = self.call('GET', path, secret=self.reader)
        self.assertEqual(seen, self.call('GET', path, secret=False, session=True))
        self.assertEqual(seen[0], 200)
        return seen[1]

    def test_a_goal_carries_its_memory_and_instructions(self):
        out = self.both(self.url)
        self.assertEqual((out['decided'], out['not_doing'], out['instructions']), ([], [], ''))
        goals.add_memory(self.gid, 'decided', 'Short', 'Keep it short.', 'chat', 'arthur', 'x', '2001-09-09')
        goals.add_memory(self.gid, 'not_doing', 'Ads', 'No ads.', 'chat', 'arthur', 'x', '2001-09-09')
        goals.edit_memory(self.gid, 'decided', 0, {'title': 'Shorter'}, 'arthur', 'x')
        goals.put_instructions(self.gid, 'Be brief.\n', 'arthur', 'x')
        out = self.both(self.url)
        self.assertEqual(out['decided'], [{'entry': 'decided-0', 'title': 'Shorter', 'words': 'Keep it short.', 'date': '2001-09-09', 'source': 'chat'}])
        self.assertEqual(([e['entry'] for e in out['not_doing']], out['instructions'], out['waiting']), (['not_doing-0'], 'Be brief.\n', 0))
        self.assertNotIn('undo', json.dumps(out))                  # the tokens that take a change back stay inside
        self.assertNotIn('decided', self.both('/api/v1/goals')['goals'][0])

    def test_a_change_with_rev_is_refused_once_that_part_has_changed(self):
        owner = lambda method, path, b: self.call(method, self.url + path, b, secret=False, session=True)  # noqa: E731
        for title in ('A', 'B', 'C'):
            goals.add_memory(self.gid, 'decided', title, title, 'chat', 'arthur', 'x', '2001-09-09')
        goals.put_instructions(self.gid, 'Old.', 'arthur', 'x')
        rev = self.both(self.url)['rev']
        self.assertEqual(owner('DELETE', '/memory/decided-0', {'rev': rev['decided']})[0], 200)
        for method, path, body in (('DELETE', '/memory/decided-1', {}), ('PATCH', '/memory/decided-1', {'title': 'X'})):
            code, out = owner(method, path, {**body, 'rev': rev['decided']})
            self.assertEqual((code, out['errors'][0]['path']), (422, 'rev'))
        now = self.both(self.url)
        self.assertEqual(([e['title'] for e in now['decided']], now['rev']['instructions']), (['B', 'C'], rev['instructions']))
        self.assertEqual(owner('PUT', '/instructions', {'text': 'New.', 'rev': rev['instructions']})[0], 200)
        self.assertEqual(owner('PUT', '/instructions', {'text': 'Late.', 'rev': rev['instructions']})[1]['errors'][0]['path'], 'rev')
        self.assertEqual(goals.read(self.gid)['instructions'], 'New.')
        self.assertEqual(owner('PATCH', '/memory/decided-1', {'title': 'X', 'rev': now['rev']['decided']})[1]['decided'][1]['title'], 'X')

    def test_a_talk_says_what_is_pending_and_why_the_last_run_failed(self):
        owner = lambda path, b: self.call('POST', path, b, secret=False, session=True)  # noqa: E731
        talk = f'{self.url}/talks/' + owner(self.url + '/talks', {})[1]['id']
        state, seen = lambda: [self.both(talk)[k] for k in ('pending', 'failed')], []  # noqa: E731

        def model(reply):
            def run(prompt, gid, who):
                seen.append(state())
                if isinstance(reply, Exception):
                    raise reply
                return {'reply': reply}
            self.ctx['talk_model'] = run
        self.assertEqual(state(), [None, None])
        model(RuntimeError('the run failed'))
        self.assertEqual(owner(talk + '/messages', {'text': 'Hello'})[0], 502)
        self.assertEqual({k: v for k, v in seen[-1][0].items() if k != 'at'}, {'kind': 'message', 'by': 'api:owner', 'text': 'Hello'})
        pending, failed = state()
        self.assertEqual((pending, failed['kind'], failed['reason'], self.both(talk)['messages']), (None, 'message', 'the run failed', []))
        model('not the JSON it asked for')
        self.assertEqual(owner(talk + '/finish', {})[1]['error'], 'tidy_rejected')
        self.assertEqual((seen[-1][0]['kind'], seen[-1][1]), ('finish', None))                 # a new run forgets the old failure
        self.assertEqual(state()[1]['kind'], 'finish')
        model(RuntimeError('key AKIA' + 'IOSFODNN7EXAMPLA'))
        owner(talk + '/messages', {'text': 'Again'})
        self.assertIn('withheld', state()[1]['reason'])
        model('Hi.')
        self.assertEqual(owner(talk + '/messages', {'text': 'Once more'})[0], 200)
        self.assertEqual(state(), [None, None])


class Docs(unittest.TestCase):
    def test_goals_doc_and_openapi(self):
        spec, doc = json.load(open(os.path.join(DOCS, 'openapi.json'))), open(os.path.join(DOCS, 'goals.md')).read()
        for e in api_v1.ENDPOINTS:
            if e['name'].startswith('goals.'):
                self.assertIn(f'`{e["method"]} {e["path"]}` · scope `{e["scope"]}`', doc)
                self.assertIn(f'`api.endpoints.{e["name"]}.enabled`', doc)
        self.assertEqual(set(spec['components']['schemas']['GoalRequest']['properties']), api_v1.GOAL_FIELDS)
        self.assertTrue({'goals:read', 'goals:write'} <= set(tk.SCOPES))


if __name__ == '__main__':
    unittest.main()
