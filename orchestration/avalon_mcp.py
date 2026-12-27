#!/usr/bin/env python3
"""Local stdio MCP server for Avalon (/api/v1 on 127.0.0.1 only, Python standard library only)."""
import argparse, hashlib, http.client, json, os, re, sys, urllib.parse

DEFAULT_URL = 'http://127.0.0.1:8790'
DEFAULT_TOKEN_FILE = '~/.config/avalon/api-token'
PROTOCOLS = ('2024-11-05', '2025-03-26', '2025-06-18')
LANES = ('queued', 'running', 'review', 'deploy', 'live', 'parked', 'dropped')
ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}\Z')
DEFAULT_PER_PAGE, MAX_PER_PAGE = 20, 100
# Every request this server may make; ApiClient.request refuses anything else before connecting.
ALLOWED_REQUESTS = (('GET', re.compile(r'/api/v1/(?:quests(?:/[A-Za-z0-9_-]{1,64})?|owner-decisions)\Z')),
                    ('POST', re.compile(r'/api/v1/quests\Z')))
VERIFY = 'tests/run.sh'     # first guess; the dry run names the install's own command when it differs
# The brief fields the caller does not write. A dry run that wants another interface language names it.
BRIEF_TEXT = {
    'English': {'why': 'Requested through a connected AI assistant.', 'scope': 'Nothing outside the files the card lists.',
                'steps': ['Make the change the card describes.', 'Run the tests.', 'Report what changed.'], 'see': ['The result on this card on the quest board']},
    'Chinese': {'why': '透過連接的 AI 助手提出的需求。', 'scope': '不改卡片沒列出的檔案',
                'steps': ['照卡片說明修改', '執行測試', '完成後回報結果'], 'see': ['任務板上這張卡片的結果']},
    'Japanese': {'why': '接続された AI アシスタントからの依頼です。', 'scope': 'カードにないファイルは変えません。',
                 'steps': ['カードの説明どおりに変更します。', 'テストを実行します。', '終わったら結果を報告します。'], 'see': ['ボードのこのカードで結果を見ます。']},
}


class ToolError(Exception):
    def __init__(self, payload):
        super().__init__(payload.get('message') or payload.get('error') or 'tool error')
        self.payload = payload


def _bad_args(message):
    return ToolError({'error': 'invalid_arguments', 'message': message})


def parse_base_url(raw):
    """Accept only http(s)://127.0.0.1[:port], with or without the /api/v1 every request path already carries."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('base URL is required and must target 127.0.0.1')
    u = urllib.parse.urlsplit(raw.strip())
    try:
        port = u.port
    except ValueError as exc:
        raise ValueError(f'invalid port in base URL {raw!r}') from exc
    if u.scheme not in ('http', 'https') or u.hostname != '127.0.0.1' or u.username or u.password or u.query or u.fragment:
        raise ValueError(f'refusing non-loopback base URL {raw!r}: Avalon MCP only connects to 127.0.0.1')
    if u.path.rstrip('/') not in ('', '/api/v1'):      # a prefix would move every request off ALLOWED_REQUESTS
        raise ValueError(f'refusing base URL {raw!r}: give only the address, for example {DEFAULT_URL}')
    return u.scheme, '127.0.0.1', port or (443 if u.scheme == 'https' else 80)


def read_token(token_file=None, env=None):
    """Read Bearer token from explicit --token-file, AVALON_API_TOKEN, AVALON_API_TOKEN_FILE, or ~/.config/avalon/api-token."""
    env = os.environ if env is None else env
    if token_file is None and (from_env := (env.get('AVALON_API_TOKEN') or '').strip()):
        tok = from_env
    else:
        path = os.path.expanduser(token_file or env.get('AVALON_API_TOKEN_FILE') or DEFAULT_TOKEN_FILE)
        try:
            with open(path, encoding='utf-8') as f:
                tok = f.read().strip()
        except OSError:
            raise ToolError({'error': 'missing_token',
                             'message': f'No API token in AVALON_API_TOKEN or {DEFAULT_TOKEN_FILE}.'}) from None
    if not tok or any(ch.isspace() for ch in tok):
        raise ToolError({'error': 'invalid_token', 'message': 'API token is empty or contains whitespace.'})
    return tok


class ApiClient:
    def __init__(self, base_url=DEFAULT_URL, token_file=None, env=None, timeout=15):
        self.scheme, self.host, self.port = parse_base_url(base_url)
        self.token_file, self.env, self.timeout = token_file, env, timeout

    def request(self, method, path, query=None, body=None):
        if self.host != '127.0.0.1':
            raise ToolError({'error': 'non_loopback_refused', 'message': 'Avalon MCP only connects to 127.0.0.1.'})
        if not any(method == m and rx.match(path) for m, rx in ALLOWED_REQUESTS):
            raise ToolError({'error': 'request_refused', 'message': f'Avalon MCP never sends {method} {path}.'})
        token = read_token(self.token_file, self.env)
        target = path + (f'?{urllib.parse.urlencode(query)}' if query else '')
        raw_body = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
        headers = {'Authorization': f'Bearer {token}', 'Accept': 'application/json'}
        if raw_body is not None:
            headers['Content-Type'] = 'application/json'
        conn_cls = http.client.HTTPSConnection if self.scheme == 'https' else http.client.HTTPConnection
        conn = conn_cls(self.host, self.port, timeout=self.timeout)
        try:
            conn.request(method, target, body=raw_body, headers=headers)
            resp = conn.getresponse()
            status, data = resp.status, resp.read(1024 * 1024)
        except (OSError, http.client.HTTPException) as exc:
            raise ToolError({'error': 'connection_failed',
                             'message': f'Cannot reach local Avalon API at {self.host}:{self.port}: {exc}'}) from None
        finally:
            conn.close()
        try:
            parsed = json.loads(data.decode('utf-8')) if data else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = {'error': 'bad_response', 'message': data.decode('utf-8', errors='replace')[:300]}
        if 200 <= status < 300:
            return parsed
        if isinstance(parsed, dict):
            raise ToolError({'status': status, 'error': parsed.get('error') or 'api_error', **parsed})
        raise ToolError({'status': status, 'error': 'api_error', 'message': str(parsed)[:300]})


def _extra_keys(args, allowed):
    if extra := sorted(set(args) - set(allowed)):
        raise _bad_args(f'unknown argument(s): {", ".join(extra)}')


def tool_board(client, args):
    _extra_keys(args, ('state', 'page', 'per_page'))
    state = args.get('state')
    if state is not None and (not isinstance(state, str) or state not in LANES):
        raise _bad_args(f'state must be one of {", ".join(LANES)}')
    page = 1 if args.get('page') is None else args['page']
    per = DEFAULT_PER_PAGE if args.get('per_page') is None else args['per_page']
    if type(page) is not int or page < 1 or type(per) is not int or per < 1:
        raise _bad_args('page and per_page must be whole numbers >= 1')
    query = {'page': page, 'per_page': min(per, MAX_PER_PAGE), **({'state': state} if state else {})}
    return client.request('GET', '/api/v1/quests', query=query)


def tool_quest_status(client, args):
    _extra_keys(args, ('id',))
    qid = args.get('id')
    if not isinstance(qid, str) or not ID_RE.match(qid):
        raise _bad_args('id is required: 1-64 letters, digits, _ or -')
    res = client.request('GET', f'/api/v1/quests/{qid}')
    return {'step': None, 'waiting': None, 'events': [], **res} if isinstance(res, dict) else res


def build_quest(title, what, scope, done_when, lang='English', verify=VERIFY):
    """The POST /api/v1/quests body. request_id comes from the caller's content alone, so a retry finds the same quest instead of opening a second one."""
    digest = hashlib.sha256(json.dumps([title, what, scope, done_when]).encode()).hexdigest()
    return {'request_id': f'mcp-{digest[:24]}', 'title': title, 'note': what, 'brief': {'what': what, **BRIEF_TEXT[lang]},
            'contract': {'done_when': done_when, 'allowed_paths': scope, 'verify': verify}}


def _install_wants(payload, lang, verify):
    """The interface language and test command a failed dry run asks for; unchanged when it names neither."""
    for e in payload.get('errors') or []:
        if m := re.search(r'must be written in .*(English|Chinese|Japanese)', e.get('message') or ''):
            lang = m[1]
        if e.get('path') == 'contract.verify' and (m := re.match(r'Use one of: (.+?)(?:, |$)', e.get('hint') or '')):
            verify = m[1]
    return lang, verify


def _already_open(rid):
    """What to add to a request_id_conflict: request_id is a hash of the content, so the quest exists; requests.py derives its id from request_id."""
    qid = hashlib.sha256(f'request:{rid}'.encode()).hexdigest()[:16]
    return {'created': False, 'already_open': True, 'id': qid, 'request_id': rid, 'links': {'self': f'/api/v1/quests/{qid}'},
            'hint': 'This content was already opened, most likely with another token. Look at that quest instead, or change the content to open a new one.'}


def tool_open_quest(client, args):
    _extra_keys(args, ('title', 'what', 'scope', 'done_when'))
    scope = args.get('scope')
    if not all(isinstance(args.get(k), str) and args[k].strip() for k in ('title', 'what', 'done_when')) \
            or not isinstance(scope, list) or not scope or not all(isinstance(p, str) and p.strip() for p in scope):
        raise _bad_args('title, what and done_when must be non-empty text; scope must be a list of file or folder paths')
    content = args['title'].strip(), args['what'].strip(), [p.strip() for p in scope], args['done_when'].strip()
    send = lambda wants, **kw: client.request('POST', '/api/v1/quests', body=build_quest(*content, *wants), **kw)  # noqa: E731
    wants, stage = ('English', VERIFY), {'stage': 'dry_run', 'created': False}
    try:
        try:
            checked = send(wants, query={'dry_run': 1})
        except ToolError as err:
            if (fixed := _install_wants(err.payload, *wants)) == wants:
                raise
            wants = fixed
            checked = send(wants, query={'dry_run': 1})
        if not isinstance(checked, dict) or checked.get('dry_run') is not True:     # a server without dry runs may have created it already
            raise ToolError({'error': 'dry_run_unsupported', 'created': None, 'message': 'The API did not confirm a dry run; check the board before trying again.'})
        stage = {'stage': 'create'}
        return send(wants)
    except ToolError as err:
        found = _already_open(build_quest(*content)['request_id']) if err.payload.get('error') == 'request_id_conflict' else {}
        raise ToolError({**stage, **err.payload, **found}) from None


def tool_wait_for_owner(client, args):
    _extra_keys(args, ())
    res = client.request('GET', '/api/v1/owner-decisions')
    if not isinstance(res, dict) or not isinstance(res.get('decisions'), list):
        raise ToolError({'error': 'bad_response', 'message': 'The API did not return a list of owner decisions.'})
    return {**res, 'decisions': [{**d, 'recommended_option': next((o for o in d.get('options') or [] if o.get('id') == d.get('recommended')), None)}
                                 for d in res['decisions']]}


TOOLS = [
    ({'name': 'board',
      'description': 'List quests on the Avalon board, grouped by state and paged (default 20, max 100 per page).',
      'inputSchema': {
          'type': 'object',
          'properties': {
              'state': {'type': 'string', 'enum': list(LANES), 'description': 'Optional board lane filter.'},
              'page': {'type': 'integer', 'minimum': 1, 'description': 'Page number from 1 (default 1).'},
              'per_page': {'type': 'integer', 'minimum': 1, 'maximum': MAX_PER_PAGE,
                           'description': 'Cards per page (default 20, capped at 100).'},
          },
          'additionalProperties': False,
      }}, tool_board),
    ({'name': 'quest_status',
      'description': 'Read one quest by id: current step, plain-language waiting reason, and recent events.',
      'inputSchema': {
          'type': 'object',
          'properties': {'id': {'type': 'string', 'description': 'Quest id.'}},
          'required': ['id'],
          'additionalProperties': False,
      }}, tool_quest_status),
    ({'name': 'open_quest',
      'description': 'Open one quest: checks it with a dry run first and creates it only if that passes; otherwise returns the errors to fix. '
                     'Sending the same content again returns the id of the quest already open (as an error if another token opened it).',
      'inputSchema': {
          'type': 'object', 'properties': {
              'title': {'type': 'string', 'description': 'One line: what will be true when it is done.'},
              'what': {'type': 'string', 'description': "Plain words in the install's interface language, at most 200 characters, no code or file names."},
              'scope': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1, 'description': 'Files or folders it may change: relative paths, exact files preferred.'},
              'done_when': {'type': 'string', 'description': 'Checkable sentence(s) a reviewer can judge the work against.'},
          }, 'required': ['title', 'what', 'scope', 'done_when'], 'additionalProperties': False,
      }}, tool_open_quest),
    ({'name': 'wait_for_owner',
      'description': 'List the decisions waiting for the owner now, each with its options and the recommended one. The owner answers on the Avalon site.',
      'inputSchema': {'type': 'object', 'properties': {}, 'additionalProperties': False}}, tool_wait_for_owner),
]
TOOL_SPECS = [spec for spec, _ in TOOLS]
HANDLERS = {spec['name']: fn for spec, fn in TOOLS}


def _rpc_error(req_id, code, message):
    return {'jsonrpc': '2.0', 'id': req_id, 'error': {'code': code, 'message': message}}


def handle_message(client, msg):
    if not isinstance(msg, dict) or msg.get('jsonrpc') != '2.0' or not isinstance(msg.get('method'), str):
        return _rpc_error(msg.get('id') if isinstance(msg, dict) else None, -32600, 'Invalid Request')
    if 'id' not in msg:
        return None
    req_id, method, params = msg['id'], msg['method'], msg.get('params')
    params = {} if params is None else params
    if not isinstance(params, dict):
        return _rpc_error(req_id, -32602, 'Invalid params: expected an object')
    if method == 'initialize':
        ver = params.get('protocolVersion')
        return {'jsonrpc': '2.0', 'id': req_id, 'result': {
            'protocolVersion': ver if ver in PROTOCOLS else PROTOCOLS[0],
            'capabilities': {'tools': {}},
            'serverInfo': {'name': 'avalon', 'version': '0.1.0'},
        }}
    if method == 'ping':
        return {'jsonrpc': '2.0', 'id': req_id, 'result': {}}
    if method == 'tools/list':
        return {'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': TOOL_SPECS}}
    if method == 'tools/call':
        name, args = params.get('name'), params.get('arguments')
        args = {} if args is None else args
        if not isinstance(name, str) or name not in HANDLERS or not isinstance(args, dict):
            return _rpc_error(req_id, -32602, f'Unknown tool or invalid arguments: {name!r}')
        try:
            out = HANDLERS[name](client, args)
        except ToolError as err:
            return {'jsonrpc': '2.0', 'id': req_id,
                    'result': {'content': [{'type': 'text', 'text': json.dumps(err.payload, ensure_ascii=False)}], 'isError': True}}
        return {'jsonrpc': '2.0', 'id': req_id,
                'result': {'content': [{'type': 'text', 'text': json.dumps(out, ensure_ascii=False)}],
                           'structuredContent': out, 'isError': False}}
    return _rpc_error(req_id, -32601, f'Method not found: {method}')


def serve(client, stdin=None, stdout=None):
    inp, out = stdin or sys.stdin, stdout or sys.stdout
    while line := inp.readline():
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            resp = _rpc_error(None, -32700, 'Parse error')
        else:
            resp = handle_message(client, msg)
        if resp is not None:
            out.write(json.dumps(resp, ensure_ascii=False) + '\n')
            out.flush()


def main(argv=None):
    p = argparse.ArgumentParser(description='Avalon local MCP server (stdio, 127.0.0.1 only).')
    p.add_argument('--url', default=os.environ.get('AVALON_API_URL') or DEFAULT_URL)
    p.add_argument('--token-file', default=None)
    args = p.parse_args(argv)
    try:
        client = ApiClient(base_url=args.url, token_file=args.token_file)
    except ValueError as exc:
        print(f'avalon_mcp: {exc}', file=sys.stderr)
        return 2
    serve(client)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
