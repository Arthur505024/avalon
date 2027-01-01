"""Subprocess stdio JSON-RPC tests for orchestration/avalon_mcp.py against a fake local HTTP API."""
import _util  # noqa: F401
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib, json, os, selectors, shutil, subprocess, sys, tempfile, threading, unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import avalon_mcp
import brief as briefs
import test_api_v1_quests as real_api

PINNED_NOW = 1_800_000_000
MCP_SCRIPT = os.path.join(_util.CORE, 'orchestration', 'avalon_mcp.py')
TOKEN = 'mcp-local-test-tok'

BOARD_CARDS = [
    {'id': 'q_queued_1', 'title': 'Add cache header', 'state': 'queued', 'step': None, 'waiting': 'Waiting for AI quota'},
    {'id': 'q_run_1', 'title': 'Split parser module', 'state': 'running', 'step': 'build', 'waiting': None},
    {'id': 'q_run_2', 'title': 'Tighten schema check', 'state': 'running', 'step': 'test', 'waiting': 'Waiting for the test slot'},
    {'id': 'q_parked_1', 'title': 'Fix retry counter', 'state': 'parked', 'step': 'test', 'waiting': 'tests failed'},
    {'id': 'q_live_1', 'title': 'Clean up imports', 'state': 'live', 'step': 'done', 'waiting': None},
]

QUESTS = {
    'q_parked_1': {
        'id': 'q_parked_1',
        'title': 'Fix retry counter',
        'status': 'parked',
        'step': 'test',
        'round': 2,
        'last_cause': 'test_fail',
        'parked_reason': 'tests failed twice',
        'merged_at': None,
        'waiting': 'tests failed twice',
        'events': [
            {'at': PINNED_NOW - 180, 'step': 'build', 'cause': 'built'},
            {'at': PINNED_NOW - 60, 'step': 'test', 'cause': 'Tests failed'},
        ],
        'links': {'self': '/api/v1/quests/q_parked_1', 'board': '/quests'},
    },
}

DECISIONS = [
    {'id': 'q_wait_1', 'title': 'New header', 'question': 'Should it go live?', 'recommended': 'confirm:deploy',
     'options': [{'id': 'reject:deploy', 'consequence': 'reverts_merge'}, {'id': 'confirm:deploy', 'consequence': 'deploys'}]},
    {'id': 'q_wait_2', 'title': 'Paused work', 'question': 'Should it continue?', 'recommended': None, 'options': [{'id': 'resume'}]},
]
QUEST = {'title': 'Health check returns the version', 'what': 'The health check also shows the version.',
         'scope': ['service/health.py', 'tests/test_health.py'], 'done_when': 'The answer has a version; a test covers it'}


class FakeApi:
    def __init__(self, expected_token=TOKEN):
        self.expected_token = expected_token
        self.disabled = False
        self.seen, self.bodies = [], []
        self.dry_runs = True        # False: a server that ignores ?dry_run=1
        self.conflict = False       # True: another token already opened this content
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send(self, code, payload):
                raw = json.dumps(payload).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                auth = self.headers.get('Authorization', '')
                outer.seen.append((self.command, self.path, auth))
                if outer.disabled:
                    return self._send(503, {'error': 'api_disabled', 'message': 'The API is switched off on this install.'})
                if auth != f'Bearer {outer.expected_token}':
                    return self._send(401, {'error': 'invalid_token', 'message': 'Unknown API token.'})
                u = urlsplit(self.path)
                if u.path == '/api/v1/quests':
                    q = {k: v[-1] for k, v in parse_qs(u.query).items()}
                    state = q.get('state') or None
                    page, per = int(q.get('page', '1')), int(q.get('per_page', '20'))
                    if state not in (None, *avalon_mcp.LANES) or page < 1 or per < 1:
                        return self._send(422, {'error': 'invalid_request', 'message': 'Bad query.'})
                    cards = [c for c in BOARD_CARDS if state in (None, c['state'])]
                    counts = {lane: sum(c['state'] == lane for c in cards) for lane in avalon_mcp.LANES}
                    return self._send(200, {'quests': cards[(page - 1) * per:page * per], 'counts': counts,
                                            'page': page, 'per_page': per, 'total': len(cards)})
                if u.path.startswith('/api/v1/quests/'):
                    qid = u.path.rsplit('/', 1)[-1]
                    if qid in QUESTS:
                        return self._send(200, QUESTS[qid])
                    return self._send(404, {'error': 'not_found', 'message': f'No quest {qid} for these credentials.'})
                if u.path == '/api/v1/owner-decisions':
                    return self._send(200, {'decisions': DECISIONS, 'total': len(DECISIONS)})
                return self._send(404, {'error': 'not_found', 'message': f'No endpoint GET {u.path}.'})

            def do_POST(self):
                outer.seen.append((self.command, self.path, self.headers.get('Authorization', '')))
                outer.bodies.append(body := json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)) or b'null'))
                if outer.conflict:
                    return self._send(409, {'error': 'request_id_conflict', 'message': 'Used with different content.'})
                if errs := briefs.check(body['brief'], 'en'):
                    return self._send(422, {'error': 'invalid_request', 'errors': [{'path': 'brief', 'message': m} for m in errs]})
                if outer.dry_runs and self.path.endswith('?dry_run=1'):
                    return self._send(200, {'dry_run': True, 'would_create': {'title': body['title'], 'status': 'queued'}})
                return self._send(201, {'id': 'q_new_1', 'request_id': body['request_id'], 'status': 'queued'})

            do_PUT = do_PATCH = do_DELETE = do_POST

        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.httpd.server_address[1]}'
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class ClientMcpTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix='avalon-mcp-test-')
        self.addCleanup(shutil.rmtree, self.home, True)
        self.api = FakeApi()
        self.addCleanup(self.api.close)
        self._req_id = 0

    def tearDown(self):
        for method, path, _ in self.api.seen:
            self.assertRegex(f'{method} {path}', r'^(GET /api/v1/(quests(\?.*|/[\w-]+)?|owner-decisions)|POST /api/v1/quests(\?dry_run=1)?)$')

    def call(self, proc, name, arguments):
        res = self.rpc(proc, 'tools/call', {'name': name, 'arguments': arguments})['result']
        return res['isError'], json.loads(res['content'][0]['text'])

    def spawn(self, args=(), **env):
        base_env = {'AVALON_API_URL': self.api.url, 'AVALON_API_TOKEN': TOKEN}
        base_env.update(env)
        for k, v in list(base_env.items()):
            if v is None:
                del base_env[k]
        proc = subprocess.Popen(
            [sys.executable, MCP_SCRIPT, *args],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1, env=_util.safe_env(self.home, **base_env),
        )
        self.addCleanup(self._stop, proc)
        return proc

    @staticmethod
    def _stop(proc):
        for stream in (proc.stdin,):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except OSError:
                pass

    def rpc(self, proc, method, params=None):
        self._req_id += 1
        msg = {'jsonrpc': '2.0', 'id': self._req_id, 'method': method}
        if params is not None:
            msg['params'] = params
        proc.stdin.write(json.dumps(msg) + '\n')
        proc.stdin.flush()
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            if not sel.select(timeout=10):
                self.fail(f'timed out waiting for MCP response to {method}')
        line = proc.stdout.readline()
        if not line:
            self.fail(f'MCP server closed stdout unexpectedly; stderr={proc.stderr.read()!r}')
        resp = json.loads(line)
        self.assertEqual(resp.get('id'), self._req_id)
        return resp

    def test_initialize_and_tools_list(self):
        proc = self.spawn()
        init = self.rpc(proc, 'initialize', {'protocolVersion': avalon_mcp.PROTOCOLS[0], 'capabilities': {}})
        self.assertEqual(init['result']['protocolVersion'], avalon_mcp.PROTOCOLS[0])
        self.assertIn('tools', init['result']['capabilities'])
        self.assertEqual(init['result']['serverInfo']['name'], 'avalon')
        # Notifications must not emit a response frame.
        proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}) + '\n')
        proc.stdin.flush()
        listed = self.rpc(proc, 'tools/list')
        tools = listed['result']['tools']
        self.assertEqual(sorted(t['name'] for t in tools), ['board', 'open_quest', 'quest_status', 'wait_for_owner'])
        for tool in tools:
            self.assertTrue(tool['description'])
            self.assertEqual(tool['inputSchema']['type'], 'object')

    def test_board_returns_pages_filters_and_caps_per_page(self):
        proc = self.spawn()
        self.rpc(proc, 'initialize', {})
        p1 = self.rpc(proc, 'tools/call', {'name': 'board', 'arguments': {'page': 1, 'per_page': 2}})['result']
        self.assertFalse(p1['isError'])
        d1 = json.loads(p1['content'][0]['text'])
        self.assertEqual(([q['id'] for q in d1['quests']], d1['page'], d1['per_page'], d1['total']),
                         (['q_queued_1', 'q_run_1'], 1, 2, 5))
        p2 = json.loads(self.rpc(proc, 'tools/call', {'name': 'board', 'arguments': {'page': 2, 'per_page': 2}})['result']['content'][0]['text'])
        self.assertEqual([q['id'] for q in p2['quests']], ['q_run_2', 'q_parked_1'])
        parked = json.loads(self.rpc(proc, 'tools/call', {'name': 'board', 'arguments': {'state': 'parked'}})['result']['content'][0]['text'])
        self.assertEqual([q['id'] for q in parked['quests']], ['q_parked_1'])
        capped = json.loads(self.rpc(proc, 'tools/call', {'name': 'board', 'arguments': {'per_page': 250}})['result']['content'][0]['text'])
        self.assertEqual(capped['per_page'], 100)
        self.assertIn('per_page=100', self.api.seen[-1][1])

    def test_quest_status_returns_step_waiting_and_events(self):
        proc = self.spawn()
        self.rpc(proc, 'initialize', {})
        res = self.rpc(proc, 'tools/call', {'name': 'quest_status', 'arguments': {'id': 'q_parked_1'}})['result']
        self.assertFalse(res['isError'])
        data = json.loads(res['content'][0]['text'])
        self.assertEqual(data['step'], 'test')
        self.assertEqual(data['waiting'], 'tests failed twice')
        self.assertEqual(data['events'], [
            {'at': PINNED_NOW - 180, 'step': 'build', 'cause': 'built'},
            {'at': PINNED_NOW - 60, 'step': 'test', 'cause': 'Tests failed'},
        ])

    def test_open_quest_dry_runs_then_creates_the_same_body(self):
        proc = self.spawn()
        self.assertEqual(self.call(proc, 'open_quest', QUEST), (False, {'id': 'q_new_1', 'request_id': self.api.bodies[0]['request_id'], 'status': 'queued'}))
        self.assertEqual([s[:2] for s in self.api.seen], [('POST', '/api/v1/quests?dry_run=1'), ('POST', '/api/v1/quests')])
        first, second = self.api.bodies
        self.assertEqual((first, first['title'], first['brief']['what']), (second, QUEST['title'], QUEST['what']))
        self.assertEqual(first['contract'], {'done_when': QUEST['done_when'], 'allowed_paths': QUEST['scope'], 'verify': 'tests/run.sh'})
        self.call(proc, 'open_quest', {**QUEST, 'done_when': 'Something else'})
        self.assertNotEqual(self.api.bodies[2]['request_id'], first['request_id'])

    def test_open_quest_failed_or_unconfirmed_dry_run_makes_no_create(self):
        proc = self.spawn()
        failed, err = self.call(proc, 'open_quest', {**QUEST, 'what': 'Change health.py to show the version.'})
        self.assertEqual((failed, err['status'], err['stage'], err['created']), (True, 422, 'dry_run', False))
        self.assertIn('health.py', err['errors'][0]['message'])
        self.api.dry_runs = False
        self.assertEqual(self.call(proc, 'open_quest', QUEST)[1]['error'], 'dry_run_unsupported')
        for bad in ({'scope': []}, {'scope': 'a.py'}, {'title': ' '}, {'what': None}, {'crew': ['x']}):
            self.assertEqual(self.call(proc, 'open_quest', {**QUEST, **bad})[1]['error'], 'invalid_arguments', bad)
        self.assertEqual([s[1] for s in self.api.seen], ['/api/v1/quests?dry_run=1'] * 2)

    def test_open_quest_conflict_is_a_tool_error_and_makes_no_create(self):
        self.api.conflict = True
        failed, err = self.call(self.spawn(), 'open_quest', QUEST)
        self.assertEqual((failed, err['status'], err['error'], err['created']), (True, 409, 'request_id_conflict', False))
        self.assertEqual([s[1] for s in self.api.seen], ['/api/v1/quests?dry_run=1'])

    def test_base_url_may_end_in_the_api_path_but_no_other_prefix(self):
        for tail in ('/', '/api/v1', '/api/v1/'):
            self.assertFalse(self.call(self.spawn(('--url', self.api.url + tail)), 'wait_for_owner', {})[0], tail)
        self.assertEqual([s[:2] for s in self.api.seen], [('GET', '/api/v1/owner-decisions')] * 3)
        for tail in ('/settings', '/api', '/api/v1/api/v1', '/api/v1/quests', '/x/..'):
            with self.assertRaises(ValueError, msg=tail):
                avalon_mcp.ApiClient(self.api.url + tail)

    def test_wait_for_owner_shows_the_recommended_option(self):
        failed, data = self.call(self.spawn(), 'wait_for_owner', {})
        self.assertEqual((failed, data['total']), (False, 2))
        self.assertEqual(data['decisions'][0]['recommended_option'], DECISIONS[0]['options'][1])
        self.assertIsNone(data['decisions'][1]['recommended_option'])

    def test_client_refuses_every_other_request(self):
        client = avalon_mcp.ApiClient(self.api.url, env={'AVALON_API_TOKEN': TOKEN})
        for method, path in (*(('POST', f'/api/v1/{p}') for p in ('quests/q_wait_1/confirm', 'quests/q_wait_1/approve', 'owner-decisions')),
                             *(('GET', f'/api/v1/{p}') for p in ('settings', 'quests/../settings')), *((m, '/api/v1/quests') for m in ('PUT', 'PATCH', 'DELETE'))):
            with self.assertRaises(avalon_mcp.ToolError, msg=path) as caught:
                client.request(method, path)
            self.assertEqual(caught.exception.payload['error'], 'request_refused')
        self.assertEqual(self.api.seen, [])

    def test_token_loaded_from_local_file(self):
        cfg_dir = os.path.join(self.home, '.config', 'avalon')
        os.makedirs(cfg_dir, exist_ok=True)
        default_file = os.path.join(cfg_dir, 'api-token')
        with open(default_file, 'w', encoding='utf-8') as f:
            f.write(TOKEN + '\n')
        proc = self.spawn(AVALON_API_TOKEN=None)
        res = self.rpc(proc, 'tools/call', {'name': 'quest_status', 'arguments': {'id': 'q_parked_1'}})['result']
        self.assertFalse(res['isError'])
        self.assertEqual(self.api.seen[-1][2], f'Bearer {TOKEN}')

        alt_tok = 'alt-file-tok'
        self.api.expected_token = alt_tok
        alt_path = os.path.join(self.home, 'custom-token')
        with open(alt_path, 'w', encoding='utf-8') as f:
            f.write(alt_tok)
        proc2 = self.spawn(args=('--token-file', alt_path), AVALON_API_TOKEN=None)
        res2 = self.rpc(proc2, 'tools/call', {'name': 'quest_status', 'arguments': {'id': 'q_parked_1'}})['result']
        self.assertFalse(res2['isError'])

    def test_non_loopback_base_url_is_refused(self):
        for bad in ('http://example.com:8790', 'https://avalon.example.org', 'http://192.168.1.20:8790',
                    'http://0.0.0.0:8790', 'http://localhost:8790', 'http://127.0.0.2:8790', 'file:///tmp/x'):
            with self.assertRaises(ValueError, msg=bad):
                avalon_mcp.parse_base_url(bad)
        for bad in ('http://192.168.1.20:8790', 'https://example.com'):
            proc = self.spawn(AVALON_API_URL=bad)
            rc = proc.wait(timeout=5)
            err = proc.stderr.read()
            self.assertNotEqual(rc, 0, bad)
            self.assertIn('127.0.0.1', err)
        self.assertEqual(self.api.seen, [])

    def test_api_error_comes_back_as_mcp_tool_error(self):
        proc = self.spawn()
        missing = self.rpc(proc, 'tools/call', {'name': 'quest_status', 'arguments': {'id': 'no_such_quest'}})['result']
        self.assertTrue(missing['isError'])
        err_404 = json.loads(missing['content'][0]['text'])
        self.assertEqual((err_404['status'], err_404['error']), (404, 'not_found'))

        self.api.disabled = True
        off = self.rpc(proc, 'tools/call', {'name': 'board', 'arguments': {}})['result']
        self.assertTrue(off['isError'])
        err_503 = json.loads(off['content'][0]['text'])
        self.assertEqual((err_503['status'], err_503['error']), (503, 'api_disabled'))
        self.api.disabled = False

        bad_arg = self.rpc(proc, 'tools/call', {'name': 'board', 'arguments': {'state': 'bogus'}})['result']
        self.assertTrue(bad_arg['isError'])
        self.assertEqual(json.loads(bad_arg['content'][0]['text'])['error'], 'invalid_arguments')

        no_tok = self.spawn(AVALON_API_TOKEN=None)
        missing_tok = self.rpc(no_tok, 'tools/call', {'name': 'board', 'arguments': {}})['result']
        self.assertTrue(missing_tok['isError'])
        self.assertEqual(json.loads(missing_tok['content'][0]['text'])['error'], 'missing_token')

        unknown = self.rpc(proc, 'tools/call', {'name': 'delete_quest', 'arguments': {}})
        self.assertEqual(unknown['error']['code'], -32602)


class OpenQuestOnTheRealApi(real_api.Base):
    def open(self, secret=None, **kw):
        def request(method, path, query=None, body=None):
            code, out = self.call(method, path + ('?dry_run=1' if query else ''), b=body, secret=secret)
            if code >= 300:
                raise avalon_mcp.ToolError(out)
            return out
        self.switch()
        return avalon_mcp.tool_open_quest(SimpleNamespace(request=request), {**QUEST, 'scope': ['hub-web/health.py'], **kw})

    def test_follows_the_interface_language_and_test_command(self):
        project = {**(projects := real_api.api_v1.projects).get('core'), 'test': 'bash tests/run.sh', 'test_aliases': ['make check']}
        for lang, what in (('en', 'Show a preview for 「設定」 before saving.'), ('zh-TW', '在 Dashboard Settings 顯示「カード」'), ('ja', '版を表示します')):
            with patch.object(briefs, '_interface_lang', lambda _: lang), patch.object(projects, 'get', lambda *_: project):
                made = self.open(what=what)
            saved = real_api.requests._read(real_api.requests._path(made['request_id'], self.ctx['requests_dir']))
            self.assertEqual((saved['contract']['verify'], briefs.check(saved['brief'], lang)), ('bash tests/run.sh', []), what)

    def test_sending_the_same_content_again_opens_no_second_quest(self):
        first = self.open(what='顯示版本')
        saved = sorted(os.listdir(self.ctx['requests_dir']))
        self.assertEqual(self.open(what='顯示版本')['id'], first['id'])
        self.assertEqual(sorted(os.listdir(self.ctx['requests_dir'])), saved)
        self.assertNotEqual(self.open(what='顯示版本', done_when='Something else')['id'], first['id'])

    def test_project_is_the_tokens_only_one_or_has_to_be_named(self):
        projects = real_api.api_v1.projects
        core = projects.get('core')
        known = {'core': core, 'shop': dict(core, test='make check'), 'blog': core}
        token = lambda *names: real_api.tk.create('t', ['quests:create'], {n: ['hub-web/'] for n in names}, path=self.ctx['tokens'])[1]     # noqa: E731
        saved = lambda made: real_api.requests._read(real_api.requests._path(made['request_id'], self.ctx['requests_dir']))                 # noqa: E731
        with patch.object(projects, 'load', lambda *a: known):
            made = saved(self.open(token('shop'), what='顯示版本'))
            self.assertEqual((made['project'], made['contract']['verify']), ('shop', 'make check'))
            self.assertEqual(saved(self.open(token('shop', 'blog'), project='blog', title='A blog page', what='顯示版本'))['project'], 'blog')
            for names in (('shop', 'blog'), ('core', 'shop')):                                 # with core too: it is never picked silently
                before = sorted(os.listdir(self.ctx['requests_dir']))
                with self.assertRaises(avalon_mcp.ToolError) as caught:
                    self.open(token(*names), title='Which one', what='顯示版本')
                err = caught.exception.payload
                self.assertEqual((err['error'], err['projects'], err['created']), ('project_required', sorted(names), False))
                self.assertIn(', '.join(sorted(names)), err['message'])
                self.assertEqual(sorted(os.listdir(self.ctx['requests_dir'])), before)
            full = real_api.tk.create('t', ['quests:create'], {n: ['hub-web/'] for n in ('core', 'shop')}, per_day=1, path=self.ctx['tokens'])[1]
            self.open(full, project='shop', title='The one of today', what='顯示版本')
            with patch.object(briefs, '_interface_lang', lambda _: 'en'), self.assertRaises(avalon_mcp.ToolError) as caught:
                self.open(full, title='One more', what='Show the version')                        # nothing else to correct: the cap is the first answer
            self.assertEqual((caught.exception.payload['error'], caught.exception.payload['projects']), ('project_required', ['core', 'shop']))
            with self.assertRaises(avalon_mcp.ToolError) as caught:
                self.open(token('shop'), project='blog', what='顯示版本')
            self.assertEqual((caught.exception.payload['error'], caught.exception.payload['projects']), ('not_allowed', ['shop']))
        for bad in ('', '  ', 5):
            with self.assertRaises(avalon_mcp.ToolError) as caught:
                self.open(project=bad)
            self.assertEqual(caught.exception.payload['error'], 'invalid_arguments')

    def test_test_command_with_commas_is_sent_whole(self):
        projects = real_api.api_v1.projects
        command = "cd app && python3 -c 'print(1, 2)' && python3 -m unittest"
        known = {'core': projects.get('core'), 'shop': dict(projects.get('core'), test=command, test_aliases=['make check'])}
        with patch.object(projects, 'load', lambda *a: known):
            token = real_api.tk.create('t', ['quests:create'], {'shop': ['hub-web/']}, path=self.ctx['tokens'])[1]
            made = self.open(token, what='顯示版本')
        self.assertEqual(real_api.requests._read(real_api.requests._path(made['request_id'], self.ctx['requests_dir']))['contract']['verify'], command)
        old_server = {'errors': [{'path': 'contract.verify', 'message': 'x', 'hint': 'Use one of: make check, make test'}]}
        self.assertEqual(avalon_mcp._install_wants(old_server, 'English', 'x'), ('English', 'make check'))

    def test_project_has_to_be_named_also_when_another_token_opened_the_same_for_core(self):
        self.open(what='顯示版本')
        both = real_api.tk.create('b', ['quests:create'], {'core': ['hub-web/'], 'shop': ['hub-web/']}, path=self.ctx['tokens'])[1]
        with self.assertRaises(avalon_mcp.ToolError) as caught:
            self.open(both, what='顯示版本')
        self.assertEqual((caught.exception.payload['error'], caught.exception.payload['projects']), ('project_required', ['core', 'shop']))

    def test_quests_of_the_default_project_keep_their_request_id(self):
        content = QUEST['title'], QUEST['what'], QUEST['scope'], QUEST['done_when']
        old = avalon_mcp.build_quest(*content)
        self.assertEqual(old['request_id'], 'mcp-' + hashlib.sha256(json.dumps(list(content)).encode()).hexdigest()[:24])
        self.assertNotIn('project', old)
        self.assertEqual(avalon_mcp.build_quest(*content, project='core'), old)
        self.assertNotEqual(avalon_mcp.build_quest(*content, project='shop')['request_id'], old['request_id'])

    def test_another_token_gets_the_conflict_as_an_error_with_the_quest_id(self):
        first = self.open(what='顯示版本')
        saved = sorted(os.listdir(self.ctx['requests_dir']))
        other = real_api.tk.create('b', ['quests:create', 'board:read'], {'core': ['hub-web/']}, path=self.ctx['tokens'])[1]
        with self.assertRaises(avalon_mcp.ToolError) as caught:
            self.open(other, what='顯示版本')
        err = caught.exception.payload
        self.assertEqual((err['error'], err['stage'], err['created'], err['already_open'], err['id']),
                         ('request_id_conflict', 'dry_run', False, True, first['id']))
        self.assertEqual(sorted(os.listdir(self.ctx['requests_dir'])), saved)


if __name__ == '__main__':
    unittest.main()
