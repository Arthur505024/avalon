"""Codex (OpenAI) and Grok (xAI): the commands built by dispatch (read / work / continue), parsing of output and tokens, sorting of errors,
quota readings (fake codex app-server, session files and Grok ACP), the careful handling of invisible quota in decide.pick(),
"not visible" in estimate, the site's device code sign-in, and the checklist for a new vendor.

Temporary HOME and fake codex / grok (small Python scripts) on a temporary PATH: no network, no real AI tool, no quota."""
import _util  # noqa: F401  replaces HOME first
import paths    # defaults for host paths are written only in paths.py
import ast, json, os, pwd, shutil, stat, subprocess, sys, tempfile, textwrap, time, unittest
from pathlib import Path
from unittest import mock

CORE = _util.CORE
DISPATCH = f'{CORE}/skills/dispatch/dispatch'
sys.path.insert(0, f'{CORE}/skills/dispatch')
import claude_sandbox, conductor_ledgers  # noqa: E402
import estimate as E  # noqa: E402

# Other tests load the live site and change sys.path, so load the work copy's module directly.
vendors = _util.load('vendors_under_test', f'{CORE}/skills/dispatch/vendors.py')
decide = _util.load('decide_under_test', f'{CORE}/orchestration/decide.py')

PROVS = json.load(open(f'{CORE}/skills/dispatch/providers.json'))
DAY, HOUR = 86400, 3600

# fake codex: app-server answers JSON-RPC; exec records its arguments and stdin and prints JSONL events. Environment variables control what it does.
STUB_CODEX = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, sys
    if sys.argv[1:2] == ['app-server']:
        for line in sys.stdin:
            m = json.loads(line)
            if 'id' not in m:
                continue
            if m['method'] == 'initialize':
                r = {'id': m['id'], 'result': {'userAgent': 'stub'}}
            elif m['method'] == 'account/rateLimits/read':
                r = {'id': m['id'], 'result': {'rateLimits': {'primary': {'usedPercent': 42, 'windowDurationMins': 300, 'resetsAt': 2000000000},
                                                              'secondary': {'usedPercent': 7, 'windowDurationMins': 10080, 'resetsAt': 2000500000},
                                                              'planType': 'plus'}}}
            elif m['method'] == 'account/read':
                r = {'id': m['id'], 'result': {'account': {'type': 'chatgpt', 'email': 'arthur' + '@' + 'example.com', 'planType': 'plus'}}}
            elif m['method'] == 'model/list':
                r = {'id': m['id'], 'result': {'data': [{'id': 'gpt-x', 'model': 'gpt-x', 'displayName': 'GPT X', 'isDefault': True, 'hidden': False},
                                                        {'id': 'old', 'model': 'old', 'displayName': 'Old', 'isDefault': False, 'hidden': True}]}}
            else:
                r = {'id': m['id'], 'error': {'code': -1, 'message': 'unknown'}}
            print(json.dumps(r), flush=True)
        sys.exit(0)
    if sys.argv[1:2] == ['sandbox']:
        sys.exit(1 if os.environ.get('STUB_FAIL') == 'inner' else 0)
    nnp = next((l.split()[1] for l in open('/proc/self/status') if l.startswith('NoNewPrivs')), '?')
    with open(os.environ['STUB_LOG'], 'a') as f:
        f.write(json.dumps({'argv': sys.argv[1:], 'stdin': sys.stdin.read(), 'cwd': os.getcwd(), 'nnp': nnp}) + '\\n')
    if os.environ.get('STUB_FAIL') == 'quota':
        print(json.dumps({'type': 'thread.started', 'thread_id': 'th-1'}))
        print(json.dumps({'type': 'turn.failed', 'error': {'message': "You've hit your usage limit. Upgrade to Pro or try again later."}}))
        sys.exit(1)
    print(json.dumps({'type': 'thread.started', 'thread_id': 'th-1'}))
    print(json.dumps({'type': 'item.completed', 'item': {'id': 'i0', 'type': 'reasoning', 'text': 'thinking'}}))
    print(json.dumps({'type': 'item.completed', 'item': {'id': 'i1', 'type': 'agent_message', 'text': 'codex says hi'}}))
    print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1500, 'cached_input_tokens': 500, 'output_tokens': 200}}))
    ''')

STUB_GROK = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, stat, sys, time
    if sys.argv[1:] == ['agent', '--no-leader', 'stdio']:
        initialize = json.loads(sys.stdin.readline())
        assert initialize == {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': 1,
            'clientCapabilities': {'fs': {'readTextFile': False, 'writeTextFile': False}, 'terminal': False},
        }}
        print(json.dumps({'jsonrpc': '2.0', 'method': 'notification'}), flush=True)
        print(json.dumps({'jsonrpc': '2.0', 'id': 1, 'result': {}}), flush=True)
        request = json.loads(sys.stdin.readline())
        assert request == {'jsonrpc': '2.0', 'id': 2, 'method': '_x.ai/billing', 'params': {}}
        if os.environ.get('STUB_ACP_OK') == '1':
            print(json.dumps({'jsonrpc': '2.0', 'id': 2, 'result': json.loads(os.environ['STUB_BILLING'])}), flush=True)
        else:
            print(json.dumps({'jsonrpc': '2.0', 'id': 2, 'error': {'code': -32601}}), flush=True)
        sys.exit(0)
    if sys.argv[1:2] == ['usage']:
        print("Error: `grok usage` can't show your plan's usage here yet.", file=sys.stderr); sys.exit(1)
    if sys.argv[1:2] == ['models']:
        print('Default model: grok-9'); print(''); print('Available models:'); print('  * grok-9 (default)'); print('  - grok-8'); sys.exit(0)
    prompt_path = sys.argv[sys.argv.index('--prompt-file') + 1]
    with open(prompt_path, encoding='utf-8') as f:
        prompt = f.read()
    with open(os.environ['STUB_LOG'], 'a') as f:
        f.write(json.dumps({'argv': sys.argv[1:], 'stdin': sys.stdin.read(), 'cwd': os.getcwd(),
                            'prompt': prompt, 'prompt_mode': stat.S_IMODE(os.stat(prompt_path).st_mode)}) + '\\n')
    if os.environ.get('STUB_FAIL') == 'timeout':
        time.sleep(30)
    if os.environ.get('STUB_FAIL') == 'sandbox':
        print('warning: sandbox could not be applied: landlock unavailable', file=sys.stderr)
    if os.environ.get('STUB_FAIL') == 'quota':
        print(json.dumps({'type': 'error', 'message': 'Weekly limit reached for your plan'})); sys.exit(1)
    print(json.dumps({'text': 'grok says hi', 'stopReason': 'end_turn', 'sessionId': 'sess-9', 'usage': {'input_tokens': 300, 'output_tokens': 40}}))
    ''')


def write_exec(path, body):
    with open(path, 'w') as f:
        f.write(body)
    os.chmod(path, 0o700)


def fake_auth(home, provider):
    """Fake sign-in files (structure only, no real token)."""
    d = f'{home}/.{provider}'
    os.makedirs(d, mode=0o700, exist_ok=True)
    body = {'tokens': {'refresh_token': 'fake-' + 'r' * 8, 'access_token': 'fake-' + 'a' * 8}, 'last_refresh': '2026-12-01T00:00:00Z'} if provider == 'codex' \
        else {'access_token': 'fake-' + 'a' * 8, 'refresh_token': 'fake-' + 'r' * 8}
    fd = os.open(f'{d}/auth.json', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(body, f)


class StateCase(unittest.TestCase):
    """Point the state files of vendors to a temporary folder."""
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix='vendors-test-')
        self.addCleanup(shutil.rmtree, self.d, True)
        for attr, val in (('STATE', self.d), ('USAGE_DIR', f'{self.d}/usage'), ('EXHAUSTED', f'{self.d}/exhausted.json')):
            p = mock.patch.object(vendors, attr, val)
            p.start()
            self.addCleanup(p.stop)


# ── parsing of the output ──
class TestParsing(unittest.TestCase):
    def test_codex_jsonl_success(self):
        out = '\n'.join(json.dumps(e) for e in [
            {'type': 'thread.started', 'thread_id': 'abc'}, {'type': 'turn.started'},
            {'type': 'item.completed', 'item': {'type': 'command_execution', 'command': 'ls'}},
            {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'part one'}},
            {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'part two'}},
            {'type': 'turn.completed', 'usage': {'input_tokens': 1000, 'cached_input_tokens': 400, 'output_tokens': 50}}]) + '\nnot json\n'
        r = vendors.parse_codex_jsonl(out)
        self.assertTrue(r['ok'])
        self.assertEqual(r['conversation'], 'abc')
        self.assertEqual(r['reply'], 'part one\n\npart two')
        self.assertEqual({k: v for k, v in r['usage'].items() if k != 'kinds'}, {'input_tokens': 600, 'output_tokens': 50})      # no cache reads
        self.assertEqual(r['usage']['kinds'], {'input': 600, 'output': 50, 'cache_read': 400})
        d = _util.load('dispatch_for_kinds', DISPATCH)
        self.assertEqual(d.usage_tokens(r['usage']), 650)                              # the extra `kinds` does not change the tokens
        self.assertEqual(d.usage_kinds(r['usage']), {'input': 600, 'output': 50, 'cache_read': 400})

    def test_codex_jsonl_reasoning_kinds(self):
        out = json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1000, 'cached_input_tokens': 400, 'output_tokens': 50, 'reasoning_output_tokens': 20}})
        u = vendors.parse_codex_jsonl(out)['usage']
        self.assertEqual((u['input_tokens'], u['output_tokens']), (600, 50))
        self.assertEqual(u['kinds'], {'input': 600, 'output': 30, 'thinking': 20, 'cache_read': 400})
        d = _util.load('dispatch_for_kinds2', DISPATCH)
        self.assertEqual(d.usage_tokens(u), 650)

    def test_codex_jsonl_failures(self):
        r = vendors.parse_codex_jsonl(json.dumps({'type': 'turn.failed', 'error': {'message': 'boom'}}))
        self.assertFalse(r['ok'])
        self.assertEqual(r['error'], 'boom')
        r = vendors.parse_codex_jsonl(json.dumps({'type': 'error', 'message': 'stream error'}))
        self.assertEqual(r['error'], 'stream error')
        self.assertFalse(vendors.parse_codex_jsonl('')['ok'])
        # finished without any reply: not a success
        self.assertFalse(vendors.parse_codex_jsonl(json.dumps({'type': 'turn.completed', 'usage': {}}))['ok'])

    def test_grok_json(self):
        ok = vendors.parse_grok_json(json.dumps({'text': ' hi ', 'stopReason': 'end_turn', 'sessionId': 's1',
                                                  'usage': {'input_tokens': 7, 'cache_read_input_tokens': 99, 'output_tokens': 3}}))
        self.assertEqual((ok['ok'], ok['reply'], ok['conversation'], ok['usage']), (True, 'hi', 's1', {'input_tokens': 7, 'output_tokens': 3, 'kinds': {'input': 7, 'output': 3, 'cache_read': 99}}))
        d = _util.load('dispatch_for_grok', DISPATCH)
        self.assertEqual(d.usage_tokens(ok['usage']), 10)
        self.assertEqual(d.usage_kinds(ok['usage']), {'input': 7, 'output': 3, 'cache_read': 99})
        err = vendors.parse_grok_json(json.dumps({'type': 'error', 'message': "Couldn't start session: x"}))
        self.assertFalse(err['ok'])
        self.assertIn("Couldn't start", err['error'])
        cut = vendors.parse_grok_json(json.dumps({'text': 'half', 'stopReason': 'max_tokens', 'sessionId': 's'}))
        self.assertFalse(cut['ok'])                    # an unknown or abnormal stop reason is not a success
        hook = vendors.parse_grok_json(json.dumps({'text': 'x', 'stopReason': 'hook_blocked', 'error': 'blocked'}))
        self.assertFalse(hook['ok'])
        self.assertFalse(vendors.parse_grok_json('plain text')['parsed'])

    def test_usage_tokens_compatible_with_dispatch(self):
        d = _util.load('dispatch_for_tokens', DISPATCH)
        self.assertEqual(d.usage_tokens(vendors.parse_codex_jsonl(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}}))['usage']), 15)


class TestErrorClasses(unittest.TestCase):
    def test_codex(self):
        e = PROVS['codex']['errors']
        self.assertEqual(vendors.classify("You've hit your usage limit. Upgrade to Pro", e), 'quota_exhausted')
        self.assertEqual(vendors.classify('stream error: 401 Unauthorized', e), 'unauthorized')
        self.assertEqual(vendors.classify('Your refresh token was already used. Please log in again.', e), 'unauthorized')
        self.assertEqual(vendors.classify('The model `gpt-zz` does not exist or you do not have access to it.', e), 'not_found')
        self.assertEqual(vendors.classify('429 Too Many Requests', e), 'rate_limited')
        self.assertIsNone(vendors.classify('compile error in foo.py', e))

    def test_grok(self):
        e = PROVS['grok']['errors']
        self.assertEqual(vendors.classify('Run `grok login` first, or set XAI_API_KEY.', e), 'unauthorized')
        self.assertEqual(vendors.classify('You are not authenticated.', e), 'unauthorized')
        self.assertEqual(vendors.classify('Weekly limit reached for your plan', e), 'quota_exhausted')
        self.assertEqual(vendors.classify('model grok-0 not found', e), 'not_found')
        self.assertIsNone(vendors.classify('', e))

    def test_bad_pattern_is_ignored(self):
        self.assertIsNone(vendors.classify('x', {'unauthorized': '(['}))


# ── quota ──
class TestQuota(StateCase):
    def test_codex_windows_both_spellings(self):
        app = {'primary': {'usedPercent': 30, 'windowDurationMins': 300, 'resetsAt': 2_000_000_000},
               'secondary': {'usedPercent': 5, 'windowDurationMins': 10080, 'resetsAt': 2_000_400_000}}
        self.assertEqual(vendors.codex_windows(app), [{'name': '5h', 'used_pct': 30.0, 'resets_at': 2_000_000_000},
                                                      {'name': 'week', 'used_pct': 5.0, 'resets_at': 2_000_400_000}])
        sess = {'primary': {'used_percent': 12.5, 'window_minutes': 300, 'resets_at': 2_000_000_000}}
        self.assertEqual(vendors.codex_windows(sess)[0]['used_pct'], 12.5)
        # a window of unknown length is not guessed to be 5 hours or a week
        self.assertEqual(vendors.codex_windows({'primary': {'usedPercent': 9, 'windowDurationMins': 60}}), [])
        self.assertEqual(vendors.codex_windows(None), [])
        self.assertEqual(vendors.codex_windows({'primary': {'usedPercent': 'x'}}), [])

    def test_codex_quota_from_app_server(self):
        rpc = lambda reqs: {0: {'id': 1, 'result': {'rateLimits': {'primary': {'usedPercent': 40, 'windowDurationMins': 300, 'resetsAt': 2_000_000_000},
                                                                    'planType': 'plus'}}}}
        q = vendors.codex_quota(refresh=True, rpc=rpc, now=1_900_000_000)
        self.assertTrue(q['visible'])
        self.assertEqual(q['source'], 'app-server')
        self.assertEqual(q['windows'][0]['name'], '5h')
        self.assertEqual(q['plan'], 'plus')
        # cache: no second question within 25 minutes
        self.assertEqual(vendors.codex_quota(rpc=lambda r: self.fail('asked again'), now=1_900_000_100)['checked_at'], 1_900_000_000)

    def test_codex_quota_falls_back_to_session_file(self):
        home = f'{self.d}/codexhome'
        os.makedirs(f'{home}/sessions/2026/12/01')
        rows = [{'timestamp': '2026-12-01T01:00:00Z', 'type': 'event_msg', 'payload': {'type': 'token_count', 'info': None,
                 'rate_limits': {'primary': {'used_percent': 55.0, 'window_minutes': 300, 'resets_at': 2_000_000_000},
                                 'secondary': {'used_percent': 20.0, 'window_minutes': 10080, 'resets_at': 2_000_500_000}}}},
                {'timestamp': '2026-12-01T01:01:00Z', 'type': 'event_msg', 'payload': {'type': 'agent_message', 'message': 'x'}}]
        with open(f'{home}/sessions/2026/12/01/rollout-1.jsonl', 'w') as f:
            f.write('\n'.join(json.dumps(r) for r in rows) + '\n')
        with mock.patch.dict(os.environ, {'CODEX_HOME': home}):
            q = vendors.codex_quota(refresh=True, rpc=lambda r: {0: {'error': {'message': 'codex account authentication required'}}})
        self.assertTrue(q['visible'])
        self.assertEqual(q['source'], 'session-file')
        self.assertEqual({w['name']: w['used_pct'] for w in q['windows']}, {'5h': 55.0, 'week': 20.0})

    def test_codex_quota_not_visible(self):
        with mock.patch.dict(os.environ, {'CODEX_HOME': f'{self.d}/none'}):
            q = vendors.codex_quota(refresh=True, rpc=lambda r: {0: {'error': {'message': 'codex account authentication required'}}})
        self.assertFalse(q['visible'])
        self.assertEqual(q['windows'], [])
        self.assertIn('authentication required', q['note'])

    def billing_result(self, percent=1.0, period_type='USAGE_PERIOD_TYPE_WEEKLY'):
        return {'config': {
            'creditUsagePercent': percent,
            'currentPeriod': {'type': period_type, 'end': '2033-05-18T03:33:20Z'},
            'prepaidBalance': {'val': 0},
            'subscription_tier': 'SuperGrok',
        }}

    def test_grok_billing_windows(self):
        result = self.billing_result()
        expected = ([{'name': 'week', 'used_pct': 1.0, 'resets_at': 2_000_000_000}], 'SuperGrok', 0)
        self.assertEqual(vendors.grok_billing_windows(result), expected)
        config = result['config']
        config['billingPeriodEnd'] = config['currentPeriod'].pop('end')
        self.assertEqual(vendors.grok_billing_windows(result), expected)

    def test_grok_billing_rejects_invalid_percent_and_period(self):
        for percent in (True, '1.0', -0.1, 100.1, float('nan')):
            with self.subTest(percent=percent):
                self.assertEqual(vendors.grok_billing_windows(self.billing_result(percent))[0], [])
        for period in ('USAGE_PERIOD_TYPE_DAILY', 'USAGE_PERIOD_TYPE_MONTHLY'):
            with self.subTest(period=period):
                self.assertEqual(vendors.grok_billing_windows(self.billing_result(period_type=period))[0], [])

    def test_grok_acp_rpc(self):
        binary = f'{self.d}/grok'
        write_exec(binary, STUB_GROK)
        result = self.billing_result()
        requests = [{'method': '_x.ai/billing', 'params': {}}]
        env = dict(os.environ, STUB_ACP_OK='1', STUB_BILLING=json.dumps(result))
        self.assertEqual(vendors.grok_acp_rpc(requests, binary=binary, env=env),
                         {0: {'jsonrpc': '2.0', 'id': 2, 'result': result}})
        self.assertEqual(vendors.grok_acp_rpc(requests, binary=binary, env=dict(env, STUB_ACP_OK='0')), {})

    def test_grok_quota_uses_acp_and_caches_weekly_reading(self):
        rpc = mock.Mock(return_value={0: {'result': self.billing_result()}})
        runner = mock.Mock()
        q = vendors.grok_quota(refresh=True, rpc=rpc, runner=runner, now=1_900_000_000)
        rpc.assert_called_once_with([{'method': '_x.ai/billing', 'params': {}}])
        runner.assert_not_called()
        self.assertTrue(q['visible'])
        self.assertEqual(q['source'], 'acp billing')
        self.assertEqual(q['plan'], 'SuperGrok')
        self.assertEqual(q['prepaid'], 0)
        self.assertFalse(q['limit_reached'])
        self.assertEqual(vendors._rjson(f'{self.d}/usage/grok.json'), q)
        self.assertEqual(vendors.grok_quota(rpc=lambda _: self.fail('asked again'), now=1_900_001_499), q)
        for percent, reached in ((99.99, False), (100, True)):
            with self.subTest(percent=percent):
                result = self.billing_result(percent)
                self.assertIs(vendors.grok_quota(refresh=True, rpc=lambda _: {0: {'result': result}})['limit_reached'], reached)

    def test_grok_quota_not_visible_and_never_invented(self):
        fail = mock.Mock(return_value=subprocess.CompletedProcess([], 1, '', 'usage unavailable'))
        q = vendors.grok_quota(refresh=True, runner=fail, rpc=lambda _: {})
        fail.assert_called_once_with()
        self.assertFalse(q['visible'])
        self.assertEqual(q['windows'], [])
        # JSON without a clear percentage does not count as visible either
        vague = lambda: subprocess.CompletedProcess([], 0, json.dumps({'plan': 'premium', 'remaining': 'some', 'limit': 4}), '')
        self.assertFalse(vendors.grok_quota(refresh=True, runner=vague, rpc=lambda _: {})['visible'])

    def test_one_failed_read_keeps_the_last_reading(self):
        """A timeout right after a good reading must not turn 'used 97%' into 'not visible'."""
        now = 1_900_000_000
        good = lambda _: {0: {'result': {'rateLimits': {'primary': {'usedPercent': 97, 'windowDurationMins': 300, 'resetsAt': now + 9000}}}}}
        fail = mock.Mock(return_value=subprocess.CompletedProcess([], 1, '', ''))
        weekly = {'config': {'creditUsagePercent': 97, 'currentPeriod': {'type': 'USAGE_PERIOD_TYPE_WEEKLY', 'end': '2033-05-18T03:33:20Z'}}}
        reads = {'codex': (vendors.codex_quota, good, {}), 'grok': (vendors.grok_quota, lambda _: {0: {'result': weekly}}, {'runner': fail})}
        with mock.patch.dict(os.environ, {'CODEX_HOME': f'{self.d}/none'}):
            for name, (read, ok, kw) in reads.items():
                with self.subTest(name):
                    read(refresh=True, rpc=ok, now=now, **kw)
                    q = read(refresh=True, rpc=lambda _: {}, now=now + 300, **kw)
                    self.assertEqual((q['visible'], [w['used_pct'] for w in q['windows']], q['checked_at']), (True, [97.0], now))
                    self.assertEqual(read(rpc=lambda _: self.fail('asked again'), now=now + 400, **kw)['checked_at'], now)
                    late = read(refresh=True, rpc=lambda _: {}, now=now + 1900, **kw)       # older than the start gate accepts: say so
                    self.assertEqual((late['visible'], late['windows']), (False, []))
                    self.assertEqual(read(refresh=True, rpc=ok, now=now + 2000, **kw)['checked_at'], now + 2000)

    def test_a_slow_read_never_replaces_a_newer_reading_of_another_process(self):
        now = 1_900_000_000
        codex = lambda pct: {0: {'result': {'rateLimits': {'primary': {'usedPercent': pct, 'windowDurationMins': 300, 'resetsAt': now + 9000}}}}}
        grok = lambda pct: {0: {'result': {'config': {'creditUsagePercent': pct, 'currentPeriod': {'type': 'USAGE_PERIOD_TYPE_WEEKLY', 'end': '2033-05-18T03:33:20Z'}}}}}
        fail = mock.Mock(return_value=subprocess.CompletedProcess([], 1, '', ''))
        with mock.patch.dict(os.environ, {'CODEX_HOME': f'{self.d}/none'}):
            for read, good, kw in ((vendors.codex_quota, codex, {}), (vendors.grok_quota, grok, {'runner': fail})):
                for first in (True, False):                          # with and without a reading before both
                    for answer in ({}, good(12)):                    # the slow one gets nothing, or an answer from before
                        with self.subTest(read.__name__, first=first, answer=bool(answer)):
                            shutil.rmtree(vendors.USAGE_DIR, True)
                            if first:
                                read(refresh=True, rpc=lambda _: good(12), now=now - 60, **kw)

                            def slow(_):
                                read(refresh=True, rpc=lambda _: good(97), now=now + 20, **kw)
                                return answer
                            for q in (read(refresh=True, rpc=slow, now=now, **kw), read(now=now + 30, **kw)):
                                self.assertEqual(([w['used_pct'] for w in q['windows']], q['checked_at']), ([97.0], now + 20))

    def test_grok_quota_explicit_percent(self):
        j = {'limits': [{'name': 'weekly', 'used_percent': 12, 'resets_at': '2033-05-18T03:33:20Z'}]}
        ok = lambda: subprocess.CompletedProcess([], 0, json.dumps(j), '')
        q = vendors.grok_quota(refresh=True, runner=ok, rpc=lambda _: {})
        self.assertTrue(q['visible'])
        self.assertEqual(q['windows'], [{'name': 'week', 'used_pct': 12.0, 'resets_at': 2_000_000_000}])

    def test_exhausted_marker(self):
        now = 1_900_000_000                     # 2030-03-17 17:46 UTC = 03-18 01:46 in Taipei
        until = vendors.mark_exhausted('grok', None, now=now)
        self.assertEqual(until, vendors.next_midnight_taipei(now))
        self.assertEqual((until + 8 * HOUR) % DAY, 0)
        self.assertGreater(until, now)
        self.assertEqual(vendors.exhausted_until('grok', now), until)
        self.assertIsNone(vendors.exhausted_until('grok', until + 1))
        self.assertIsNone(vendors.exhausted_until('codex', now))
        self.assertEqual(vendors.mark_exhausted('codex', now + 3 * HOUR, now=now), now + 3 * HOUR)
        q = {'windows': [{'name': '5h', 'used_pct': 100, 'resets_at': now + HOUR}, {'name': 'week', 'used_pct': 40, 'resets_at': now + DAY}]}
        self.assertEqual(vendors.reset_after_exhausted(q, now), now + HOUR)
        self.assertIsNone(vendors.reset_after_exhausted({'windows': []}, now))


# ── sign-in ──
class TestLogin(StateCase):
    def test_codex_and_grok_files(self):
        home = f'{self.d}/h'
        self.assertFalse(vendors.local_login('codex', home=home)['logged_in'])
        fake_auth(home, 'codex')
        fake_auth(home, 'grok')
        c = vendors.local_login('codex', home=home)
        self.assertTrue(c['logged_in'])
        self.assertTrue(c['mode_ok'])
        self.assertIsInstance(c['last_refresh'], int)
        self.assertTrue(vendors.local_login('grok', home=home)['logged_in'])
        self.assertNotIn('fake-', json.dumps(c))             # returns no token
        os.chmod(f'{home}/.codex/auth.json', 0o644)
        self.assertFalse(vendors.local_login('codex', home=home)['mode_ok'])

    def test_api_key_is_not_a_subscription_sign_in(self):
        home = f'{self.d}/h2'
        os.makedirs(f'{home}/.codex')
        json.dump({'OPENAI_API_KEY': 'fake'}, open(f'{home}/.codex/auth.json', 'w'))
        r = vendors.local_login('codex', home=home)
        self.assertFalse(r['logged_in'])
        self.assertIn('API key', r['error'])

    def test_symlink_not_followed(self):
        home = f'{self.d}/h3'
        fake_auth(f'{self.d}/elsewhere', 'grok')
        os.makedirs(f'{home}/.grok')
        os.symlink(f'{self.d}/elsewhere/.grok/auth.json', f'{home}/.grok/auth.json')
        self.assertIsNone(vendors.local_login('grok', home=home)['logged_in'])

    def test_device_auth_parsing(self):
        codex_pane = ('Welcome to Codex [v\x1b[90m0.172.0\x1b[0m]\n\nFollow these steps to sign in with ChatGPT using device code authorization:\n\n'
                      '1. Open this link in your browser and sign in to your account\n   \x1b[94mhttps://auth.openai.com/codex/device\x1b[0m\n\n'
                      '2. Enter this one-time code \x1b[90m(expires in 15 minutes)\x1b[0m\n   \x1b[94mABCD-EFGH2\x1b[0m\n')
        self.assertEqual(vendors.parse_device_auth(codex_pane), ('https://auth.openai.com/codex/device', 'ABCD-EFGH2'))
        grok_pane = ('\nTo sign in, open this URL in your browser:\n\n  https://accounts.x.ai/oauth2/device?user_code=WXYZ-1234\n\n'
                     '  (Could not open browser automatically — open the URL above manually.)\n\nConfirm this code in your browser:\n\n  WXYZ-1234\n\nWaiting for authorization...\n')
        self.assertEqual(vendors.parse_device_auth(grok_pane), ('https://accounts.x.ai/oauth2/device?user_code=WXYZ-1234', 'WXYZ-1234'))
        self.assertEqual(vendors.parse_device_auth('loading…'), (None, None))
        self.assertEqual(vendors.parse_device_auth('see https://evil.example/phish\nABCD-EFGH\n')[0], None)     # only the vendors' own addresses

    def test_grok_models_parsing(self):
        txt = 'You are not authenticated.\n\nDefault model: grok-4.6\n\nAvailable models:\n  * grok-4.6 (default)\n  - grok-4.5\n'
        self.assertEqual([m['id'] for m in vendors.parse_grok_models(txt)], ['grok-4.6', 'grok-4.5'])


# ── dispatch: run the real one against fake CLIs on a temporary PATH ──
class TestDispatchCommands(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix='vendors-dispatch-')
        self.addCleanup(shutil.rmtree, self.home, True)
        before = {n for n in os.listdir(CORE) if n.startswith(('vendors-dispatch-', 'vendors-work-'))}   # leftovers of an interrupted old version
        # leaves no temporary folder in the repository
        self.addCleanup(lambda: self.assertEqual({n for n in os.listdir(CORE) if n.startswith(('vendors-dispatch-', 'vendors-work-'))} - before, set()))
        self.stub = f'{self.home}/stub'
        os.makedirs(self.stub)
        write_exec(f'{self.stub}/codex', STUB_CODEX)
        write_exec(f'{self.stub}/grok', STUB_GROK)
        fake_auth(self.home, 'codex')
        fake_auth(self.home, 'grok')
        self.log = f'{self.home}/calls.jsonl'
        self.work = self._work_dir()
        rd = f'{self.home}/{paths.DEFAULTS["STATE"][2:]}/readiness.json'          # verified after sign-in (the gate is tested in test_readiness.py)
        os.makedirs(os.path.dirname(rd), exist_ok=True)
        json.dump({'agents': {'codex': {'state': 'ready'}, 'grok': {'state': 'ready'}}}, open(rd, 'w'))

    def _work_dir(self):
        # grok's sandbox refuses /tmp: use .cache in the real home folder, else system temp, never the repository
        for base in (os.path.join(pwd.getpwuid(os.getuid()).pw_dir, '.cache'), None):
            try:
                d = tempfile.mkdtemp(prefix='vendors-work-', dir=base)
            except OSError:
                continue
            self.addCleanup(shutil.rmtree, d, True)
            return d
        self.fail('no usable work dir')

    def ask(self, to, *args, task='do the thing SECRETLESS-TASK', **env):
        if to == 'grok' and os.path.realpath(self.work).startswith(('/tmp/', '/var/tmp/', '/dev/shm/')):
            self.skipTest('沒有 grok 沙盒允許的工作目錄(此環境 HOME/.cache 唯讀),不放進 repo')
        e = _util.safe_env(self.home, PATH=f'{self.stub}:/usr/bin:/bin', USER='avalon-vendor-test', STUB_LOG=self.log, AVALON_DISPATCH_DEPTH='0')
        e.update(env)
        r = subprocess.run([sys.executable, DISPATCH, 'ask', to, '--from', 'test', '--json', '--dir', self.work, *args, '--', '-'],
                           input=task, capture_output=True, text=True, timeout=120, env=e)
        try:
            out = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            self.fail(f'not JSON: {r.stdout!r} {r.stderr[-500:]!r}')
        calls = [json.loads(l) for l in open(self.log)] if os.path.exists(self.log) else []
        return out, calls

    def test_codex_read(self):
        out, calls = self.ask('codex')
        self.assertTrue(out['ok'], out)
        self.assertEqual((out['reply'], out['conversation'], out['tokens']), ('codex says hi', 'th-1', 1200))
        argv = calls[-1]['argv']
        self.assertEqual(argv[:3], ['exec', '--sandbox', 'read-only'])
        self.assertIn('--json', argv)
        self.assertEqual(argv[-1], '-')
        self.assertNotIn('--model', argv)                              # none given: the vendor's current default (the newest)
        self.assertFalse(any('dangerously' in a or a == 'danger-full-access' for a in argv))
        self.assertIn('SECRETLESS-TASK', calls[-1]['stdin'])
        self.assertFalse(any('SECRETLESS-TASK' in a for a in argv))   # the task is not on the command line, where ps would show it
        self.assertEqual(calls[-1]['nnp'], '1')                        # setpriv --no-new-privs is still there
        self.assertEqual(os.path.realpath(calls[-1]['cwd']), os.path.realpath(self.work))

    def boxed_ask(self, to, *args, **env):
        """A work job in a real sandbox. The call log goes to the vendor's settings folder: only that and the work folder reach the host."""
        if not claude_sandbox.find_bwrap() or subprocess.run([claude_sandbox.find_bwrap(), '--ro-bind', '/', '/', '--proc', '/proc', '--unshare-pid', 'true'],
                                                              capture_output=True).returncode:
            self.skipTest('this account cannot create a sandbox here')
        self.log = f'{self.home}/.{to}/calls.jsonl'
        return self.ask(to, '--mode', 'work', *args, STUB_LOG=self.log, **env)

    def test_codex_inner_sandbox_that_does_not_start_pauses_write_jobs_only(self):
        out, calls = self.boxed_ask('codex', STUB_FAIL='inner')
        self.assertFalse(out['ok'])
        self.assertIn('its own sandbox does not start inside', out['reply'])
        self.assertEqual(calls, [])
        self.assertIn('暫停', self.boxed_ask('codex')[0]['reply'])
        self.assertTrue(self.ask('codex')[0]['ok'])                    # read still starts
        rg = f'{self.home}/{paths.DEFAULTS["STATE"][2:]}/dispatch-runtime/read-guard.json'   # whole seconds: a pause from this same second stays
        json.dump({k: {'failed_at': v['failed_at'] - 1} for k, v in json.load(open(rg)).items()}, open(rg, 'w'))
        self.assertTrue(self.boxed_ask('codex', '--verifying')[0]['ok'])
        self.assertTrue(self.boxed_ask('codex')[0]['ok'])              # it opens in the check: the pause is lifted

    def test_codex_work_and_resume(self):
        out, calls = self.boxed_ask('codex', '--model', 'gpt-x')
        self.assertTrue(out['ok'], out)
        argv = calls[-1]['argv']
        self.assertEqual(argv[1:3], ['--sandbox', 'workspace-write'])
        self.assertEqual(argv[argv.index('--model') + 1], 'gpt-x')
        out, calls = self.ask('codex', '--resume', 'th-1')
        argv = calls[-1]['argv']
        self.assertEqual(argv[-3:], ['resume', 'th-1', '-'])          # continuing is a subcommand in front of the prompt
        self.assertLess(argv.index('--sandbox'), argv.index('resume'))  # the arguments of exec come before resume
        out, _ = self.ask('codex', '--resume', '--evil')
        self.assertFalse(out['ok'])

    def test_codex_quota_exhausted_stops_it(self):
        out, _ = self.ask('codex', STUB_FAIL='quota')
        self.assertFalse(out['ok'])
        self.assertEqual(out['error'], 'quota_exhausted')
        ex = json.load(open(f'{self.home}/{paths.DEFAULTS["STATE"][2:]}/dispatch-runtime/exhausted.json'))
        self.assertGreater(ex['codex']['until'], time.time())
        led = [json.loads(l) for l in open(f'{self.home}/{paths.DEFAULTS["STATE"][2:]}/{conductor_ledgers.LEDGER}')]
        self.assertEqual(led[-1].get('error'), 'quota_exhausted')
        out, _ = self.ask('codex')                                      # not used until the reset
        self.assertFalse(out['ok'])
        self.assertIn('quota exhausted', out['reply'])

    def test_grok_read_is_sandboxed_with_auto_approve(self):
        out, calls = self.ask('grok', '--kind', 'research')
        self.assertTrue(out['ok'], out)
        self.assertEqual((out['reply'], out['conversation'], out['tokens']), ('grok says hi', 'sess-9', 340))
        argv = calls[-1]['argv']
        self.assertEqual(argv[argv.index('--sandbox') + 1], 'read-only')
        self.assertEqual(argv[argv.index('--output-format') + 1], 'json')
        self.assertIn('--disallowed-tools', argv)
        self.assertIn('--always-approve', argv)
        for bad in ('--yolo', 'bypassPermissions', 'acceptEdits'):
            self.assertNotIn(bad, argv)
        self.assertNotIn('-p', argv)
        self.assertNotIn('{prompt}', argv)
        self.assertFalse(any('SECRETLESS-TASK' in arg for arg in argv))
        self.assertEqual(calls[-1]['stdin'], '')
        self.assertIn('SECRETLESS-TASK', calls[-1]['prompt'])
        self.assertEqual(calls[-1]['prompt_mode'], 0o600)
        self.assertFalse(os.path.lexists(argv[argv.index('--prompt-file') + 1]))

    def test_grok_work_is_sandboxed_with_auto_approve(self):
        out, calls = self.boxed_ask('grok', '--model', 'grok-9', TMPDIR=self.work)
        self.assertTrue(out['ok'], out)
        argv = calls[-1]['argv']
        self.assertEqual(argv[argv.index('--sandbox') + 1], 'workspace')
        self.assertEqual(argv[argv.index('--model') + 1], 'grok-9')
        self.assertIn('--always-approve', argv)
        prompt = Path(argv[argv.index('--prompt-file') + 1])
        self.assertFalse(prompt.is_relative_to(self.work))
        self.assertFalse(prompt.exists())

    def test_grok_prompt_file_is_removed_on_timeout(self):
        out, calls = self.ask('grok', '--timeout', '2', STUB_FAIL='timeout')
        self.assertFalse(out['ok'])
        argv = calls[-1]['argv']
        self.assertFalse(os.path.lexists(argv[argv.index('--prompt-file') + 1]))

    def test_grok_refuses_unsafe_dirs_before_creating_or_locking_a_worktree(self):
        link = Path(self.work) / 'tmp-link'
        link.symlink_to('/tmp', target_is_directory=True)
        for directory in ('/tmp', '/var/tmp/test', '/dev/shm/test', str(link)):
            for args in ((), ('--mode', 'work'), ('--mode', 'work', '--worktree'),
                         ('--mode', 'work', '--use-worktree', 'wt-0000abcd')):
                with self.subTest(directory=directory, args=args):
                    out, calls = self.ask('grok', '--dir', directory, *args)
                    self.assertFalse(out['ok'])
                    self.assertIn('沙盒允許寫入', out['reply'])
                    self.assertEqual(calls, [])
        self.assertFalse(os.path.exists(f'{self.home}/{paths.DEFAULTS["STATE"][2:]}/wt-active'))

    def test_grok_refuses_unsafe_worktree_base(self):
        (Path(self.home) / '.cache').symlink_to('/tmp', target_is_directory=True)
        out, calls = self.ask('grok', '--mode', 'work', '--worktree')
        self.assertFalse(out['ok'])
        self.assertIn('沙盒允許寫入', out['reply'])
        self.assertEqual(calls, [])

    def test_grok_read_resume(self):
        out, calls = self.ask('grok', '--resume', 'sess-9')
        argv = calls[-1]['argv']
        self.assertEqual(argv[argv.index('-r') + 1], 'sess-9')

    def test_grok_sandbox_not_applied_fails_and_pauses_both_modes(self):
        for failed_mode in ('read', 'work'):
            with self.subTest(failed_mode=failed_mode):
                ask = self.boxed_ask if failed_mode == 'work' else lambda to, *a, **k: self.ask(to, '--mode', 'read', *a, **k)
                out, calls = ask('grok', '--verifying', STUB_FAIL='sandbox')
                self.assertFalse(out['ok'])
                self.assertIn('沙盒沒有套上', out['reply'])
                for mode in ('read', 'work'):
                    paused, after = self.ask('grok', '--mode', mode)
                    self.assertFalse(paused['ok'])
                    self.assertIn('暫停', paused['reply'])
                    self.assertEqual(after, calls)

    def test_grok_quota_error(self):
        out, _ = self.ask('grok', STUB_FAIL='quota')
        self.assertFalse(out['ok'])
        self.assertEqual(out['error'], 'quota_exhausted')

    def test_not_signed_in(self):
        os.remove(f'{self.home}/.grok/auth.json')
        out, calls = self.ask('grok')
        self.assertFalse(out['ok'])
        self.assertIn('not signed in', out['reply'])
        self.assertEqual(calls, [])

    def test_who_reports_quota_and_visibility(self):
        e = _util.safe_env(self.home, PATH=f'{self.stub}:/usr/bin:/bin', USER='avalon-vendor-test', STUB_LOG=self.log)
        w = json.loads(subprocess.run([sys.executable, DISPATCH, 'who', '--json'], capture_output=True, text=True, timeout=120, env=e).stdout)
        a = {x['agent']: x for x in w['agents']}
        self.assertTrue(a['codex']['ready'])
        self.assertEqual({x['name']: x['used_pct'] for x in a['codex']['quota']['windows']}, {'5h': 42.0, 'week': 7.0})
        self.assertEqual([m['id'] for m in a['codex']['models']], ['gpt-x'])
        self.assertTrue(a['grok']['ready'])
        self.assertEqual(a['grok']['modes'], ['read', 'work'])
        self.assertEqual(set(a['codex']['modes']), {'read', 'work'})
        self.assertIs(a['grok']['quota']['visible'], False)
        self.assertEqual([m['id'] for m in a['grok']['models']], ['grok-9', 'grok-8'])
        os.remove(f'{self.home}/.codex/auth.json')
        w = json.loads(subprocess.run([sys.executable, DISPATCH, 'who', '--json'], capture_output=True, text=True, timeout=120, env=e).stdout)
        c = next(x for x in w['agents'] if x['agent'] == 'codex')
        self.assertEqual((c['ready'], c['why_not']), (False, 'not signed in'))


# ── decide.pick(): careful when quota is not visible ──
def ag(name, week_used=20, five_used=10, ready=True, now=None, visible=True):
    now = now or time.time()
    if not visible:
        return {'agent': name, 'ready': ready, 'quota': {'checked_at': now, 'windows': [], 'visible': False}}
    return {'agent': name, 'ready': ready, 'quota': {'checked_at': now, 'windows': [
        {'name': 'week', 'used_pct': week_used, 'resets_at': now + 3 * DAY}, {'name': '5h', 'used_pct': five_used, 'resets_at': now + 2 * HOUR}]}}


class TestPickInvisible(StateCase):
    def setUp(self):
        super().setUp()
        for attr, val in (('STATE', self.d), ('LEDGER', f'{self.d}/ledger.jsonl')):
            p = mock.patch.object(decide, attr, val)
            p.start()
            self.addCleanup(p.stop)
        import readiness                    # the check after sign-in has passed (test_readiness.py covers blocked tools)
        p = mock.patch.object(readiness, 'OUT', f'{self.d}/readiness.json')
        p.start()
        self.addCleanup(p.stop)
        readiness.save({'agents': {'codex': {'state': 'ready'}, 'grok': {'state': 'ready'}}})

    def roster(self, *agents):
        json.dump({'agents': list(agents)}, open(f'{self.d}/roster.json', 'w'))

    def test_not_used_while_others_have_room(self):
        self.roster(ag('claude'), ag('gemini'), ag('grok', visible=False))
        r = decide.pick('research')
        self.assertIn(r['agent'], ('claude', 'gemini'))
        self.assertNotIn('grok', [s['agent'] for s in r['scores']])
        self.assertIn('no visible quota', r['reason'])

    def test_used_when_others_are_tight(self):
        self.roster(ag('claude'), ag('gemini'), ag('grok', visible=False))
        with mock.patch.object(decide, 'outlook', lambda now=None: [{'agent': 'claude', 'level': 'tight'}, {'agent': 'gemini', 'level': 'tight'}]):
            r = decide.pick('research')
        self.assertIn('grok', [s['agent'] for s in r['scores']])
        self.assertEqual(r['scores'][-1]['agent'], 'grok')                 # comes last
        with mock.patch.object(decide, 'outlook', lambda now=None: []):
            self.roster(ag('claude', ready=False), ag('grok', visible=False))
            r = decide.pick('research')
        self.assertEqual(r['agent'], 'grok')
        self.assertIn('only used when the others are tight', r['reason'])

    def test_work_requires_provider_support_even_if_capability_card_allows_it(self):
        self.roster(ag('grok'))
        local = _util.load('decide_modes_under_test', f'{CORE}/orchestration/decide.py')
        original_rjson = local.rjson

        def read_only_provider(path, default=None):
            data = original_rjson(path, default)
            if path.endswith('/providers.json'):
                data['grok']['run'].pop('work')
            return data

        with (mock.patch.multiple(local, STATE=self.d, LEDGER=f'{self.d}/ledger.jsonl'),
              mock.patch.object(local, 'rjson', side_effect=read_only_provider)):
            self.assertIsNone(local.pick('write')['agent'])
            self.assertEqual(local.pick('research')['agent'], 'grok')

    def test_grok_week_only_is_eligible_for_review_and_write(self):
        grok = ag('grok', week_used=1)
        grok['quota'].update(visible=True, windows=grok['quota']['windows'][:1])
        self.roster(grok)
        review = decide.pick('review')
        self.assertEqual(review['agent'], 'grok')
        self.assertEqual(review['scores'][0]['week_left'], 99)
        self.assertIsNone(review['scores'][0]['five_hour_left'])
        self.assertNotIn('no visible quota', review['reason'])
        outlook = decide.outlook()[0]
        self.assertEqual(outlook['agent'], 'grok')
        self.assertIsNone(outlook['five_hour'])
        self.assertEqual(outlook['feasible'], {})
        self.assertEqual({r['agent']: r['level'] for r in decide.outlook()}['grok'], outlook['level'])
        self.assertEqual(decide.pick('write')['agent'], 'grok')

    def test_stops_after_quota_exhausted(self):
        now = time.time()
        with open(decide.LEDGER, 'w') as f:
            f.write(json.dumps({'ts': int(now), 'to': 'grok', 'kind': 'research', 'ok': False, 'error': 'quota_exhausted'}) + '\n')
        with mock.patch.object(decide, 'outlook', lambda now=None: []):
            self.roster(ag('claude', ready=False), ag('grok', visible=False))
            r = decide.pick('research')
        self.assertIsNone(r['agent'])
        self.assertIn('quota-exhausted', r['reason'])

    def test_exhausted_marker_respected(self):
        vendors.mark_exhausted('grok', time.time() + 3600)
        with mock.patch.dict(sys.modules, {'vendors': vendors}):
            self.assertIn('stopped after a quota-exhausted error', decide.blind_reason('grok', 'research'))

    def test_codex_without_reading_is_blind_with_reading_is_normal(self):
        with mock.patch.object(decide, 'outlook', lambda now=None: []):
            self.roster(ag('claude'), {'agent': 'codex', 'ready': True, 'quota': {'checked_at': time.time(), 'windows': []}})
            r = decide.pick('review')
        self.assertNotIn('codex', [s['agent'] for s in r['scores']])
        self.roster(ag('claude', week_used=80), ag('codex', week_used=5))
        r = decide.pick('review')
        self.assertIn('codex', [s['agent'] for s in r['scores']])


# ── estimate: what is not visible is called not visible ──
class TestEstimateNotVisible(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix='estimate-vendor-')
        self.addCleanup(shutil.rmtree, self.d, True)
        for k, v in {'STATE': self.d, 'HISTORY': f'{self.d}/h.jsonl', 'LAST': f'{self.d}/l.json', 'PREDS': f'{self.d}/p.jsonl', 'OUT': f'{self.d}/e.json',
                     'LEDGER': f'{self.d}/ledger.jsonl', 'ROSTER': f'{self.d}/roster.json', 'LOGINS': f'{self.d}/logins.json',
                     'PROVIDERS': f'{self.d}/providers.json', 'POLICY': f'{self.d}/policy.json'}.items():
            p = mock.patch.object(E, k, v)
            p.start()
            self.addCleanup(p.stop)
        json.dump({'grok': {'quota': 'grok', 'login': 'grok'}}, open(E.PROVIDERS, 'w'))
        json.dump({'agents': [{'account': 'hub', 'providers': []}]}, open(E.LOGINS, 'w'))
        json.dump({}, open(E.POLICY, 'w'))
        json.dump({'environment': 'hub', 'agents': [{'agent': 'grok', 'quota': {'checked_at': 1, 'windows': [], 'visible': False}}]}, open(E.ROSTER, 'w'))
        now = time.time()
        with open(E.LEDGER, 'w') as f:
            for r in ({'ts': now - 3600, 'to': 'grok', 'kind': 'research', 'ok': True, 'tokens': 4000},
                      {'ts': now - 1800, 'to': 'grok', 'kind': 'research', 'ok': False, 'tokens': 1000, 'error': 'quota_exhausted'},
                      {'ts': now - 60, 'to': 'grok', 'kind': 'research', 'ok': True, 'tokens': 2000, 'frm': 'test'}):
                f.write(json.dumps(r) + '\n')

    def test_learning_row(self):
        est = E.estimate(write=True)
        pool = next(p for p in est['pools'].values() if 'grok' in p['agents'])
        self.assertIs(pool['visible'], False)
        self.assertEqual(pool['windows'], {})
        L = pool['learning']
        self.assertEqual((L['jobs'], L['tokens'], L['quota_errors']), (2, 5000, 1))     # the test site's jobs do not count
        row = next(r for r in E.panel(est=est)['rows'] if r['agent'] == 'grok')
        self.assertIs(row['visible'], False)
        self.assertNotIn('rate', json.dumps(row))                                         # invents no rate and no percentage
        self.assertIsNone(E.fit_check('grok', 'research', None, None, None, est=est)[0])  # not enough evidence: does not block


# ── the site: device code sign-in as a state machine (fake sign-in screen) ──
class TestSigninStateMachine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.pop('AVALON_TEST_OWNER', None)
        os.environ.pop('HUB_WEB_PORT', None)
        cls.srv = _util.load('avalon_server_vendors', f'{CORE}/hub-web/server.py')

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix='signin-test-')
        self.addCleanup(shutil.rmtree, self.d, True)
        self.calls = []
        for attr, val in (('_tmux', lambda *a: self.calls.append(a) or subprocess.CompletedProcess(a, 0, '', '')),
                          ('audit', lambda *a, **k: None), ('_healed_add', lambda *a, **k: None),
                          ('HUB_LOGINS_CMD', '/bin/true'), ('DISPATCH', '/bin/true'), ('READINESS_CMD', '/bin/true')):
            p = mock.patch.object(self.srv, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def session(self, kind):
        work = f'{self.d}/work-{kind}'
        os.makedirs(f'{work}/home/.{kind}')
        return {'id': 'abc', 'kind': kind, 'label': self.srv.SIGNIN_KINDS[kind], 'env': None, 'state': 'starting', 'url': None,
                'message': '', 'work': work, 'tmux': 'avalon-signin-test', 'who': 'arthur', 'started': int(time.time())}

    @_util.skipUnless('plugins/signin-auto/signin_auto.py')
    def test_codex_happy_path(self):
        s = self.session('codex')
        self.assertIsNone(self.srv._device_step(s, 'Welcome to Codex'))
        self.assertEqual(s['state'], 'starting')
        pane = 'Open this link\n   \x1b[94mhttps://auth.openai.com/codex/device\x1b[0m\n2. Enter this one-time code\n   \x1b[94mQRST-UVWX1\x1b[0m\n'
        self.assertIsNone(self.srv._device_step(s, pane))
        self.assertEqual((s['state'], s['url'], s['user_code']), ('need_auth', 'https://auth.openai.com/codex/device', 'QRST-UVWX1'))
        fake_auth(f'{s["work"]}/home', 'codex')
        self.assertIsNone(self.srv._device_step(s, pane))                    # the sign-in file is there but the CLI is still running: wait
        self.assertEqual(self.srv._device_step(s, pane + 'Successfully logged in\n\nAVALON_EXIT_0\n'), 'finish')
        self.assertEqual(s['state'], 'installing')
        home = f'{self.d}/hubhome'
        msg = self.srv._install_device_login(s, home)
        st = os.stat(f'{home}/.codex/auth.json')
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(f'{home}/.codex').st_mode), 0o700)
        self.assertIn('Other environments do not get a copy', msg)
        self.assertNotIn('fake-', msg)
        # signed in again: the old file is kept as .prev (mode 600)
        self.srv._install_device_login(s, home)
        self.assertEqual(stat.S_IMODE(os.stat(f'{home}/.codex/auth.json.prev').st_mode), 0o600)

    def test_codex_failure_has_hint_and_hides_code(self):
        s = self.session('codex')
        self.srv._device_step(s, 'https://auth.openai.com/codex/device\n  QRST-UVWX1\n')
        self.srv._device_step(s, 'https://auth.openai.com/codex/device\n  QRST-UVWX1\nError: device code login is not enabled for QRST-UVWX1\nAVALON_EXIT_1\n')
        self.assertEqual(s['state'], 'failed')
        self.assertIn('Settings, Security', s['message'])
        self.assertNotIn('QRST-UVWX1', s['message'])
        self.assertFalse(os.path.exists(s['work']))

    def test_expired_code_is_neutral(self):
        s = self.session('grok')
        self.srv._device_step(s, '  https://accounts.x.ai/oauth2/device?user_code=WXYZ-1234\n\n  WXYZ-1234\n')
        self.assertEqual(s['state'], 'need_auth')
        self.srv._device_step(s, 'Error: device code expired\nAVALON_EXIT_1\n')
        self.assertEqual(s['state'], 'abandoned')

    @_util.skipUnless('plugins/signin-auto/signin_auto.py')
    def test_no_credential_means_no_install(self):
        s = self.session('grok')
        with self.assertRaises(self.srv.Bad):
            self.srv._install_device_login(s, f'{self.d}/hubhome')

    def test_code_submission_refused_for_device_kinds(self):
        self.srv._signin.clear()
        self.srv._signin['x'] = dict(self.session('grok'), id='x', state='need_auth')
        with self.assertRaises(self.srv.Bad):
            self.srv.act_signin_code('arthur', {'id': 'x', 'code': 'ABCDEFG'})
        self.assertIn('user_code', self.srv.signin_public()[0])
        self.srv._signin.clear()

    def test_pending_rows_until_first_sign_in(self):
        rows = {'checked_at': 1, 'providers': [{'provider': 'codex', 'logged_in': False, 'first_signed_in': None},
                                               {'provider': 'grok', 'logged_in': False, 'first_signed_in': 1700000000}]}
        path = f'{self.d}/hub-logins.json'
        json.dump(rows, open(path, 'w'))
        with mock.patch.object(self.srv, 'HUB_LOGINS', path), mock.patch.dict(os.environ, {'USER': 'hub'}):
            merged = self.srv.merge_hub_logins('hub', [{'provider': 'claude', 'logged_in': True}])
            self.assertEqual([p['provider'] for p in merged], ['claude', 'grok'])       # a codex that never signed in is not "signed out"
            self.assertIs(merged[1]['logged_in'], False)                               # a grok that was signed in and then signed out lights up
            self.assertEqual(self.srv.merge_hub_logins('ubuntu', []), [])               # other environments are not affected
            creds = self.srv.credentials([{'account': 'hub', 'label': 'avalon', 'providers': merged}], {}, time.time())
        pend = [c for c in creds if c.get('pending')]
        self.assertEqual([c['provider'] for c in pend], ['codex'])


# ── hub-logins.py ──
@_util.skipUnless('skills/agent-logins/check-logins.py')
class TestHubLogins(StateCase):
    def setUp(self):
        super().setUp()
        self.hl = _util.load('hub_logins', f'{CORE}/skills/agent-logins/hub-logins.py')
        self.home = f'{self.d}/home'
        for attr, val in (('OUT', f'{self.d}/hub-logins.json'), ('start_verification', lambda rows, spawn=None: False)):
            p = mock.patch.object(self.hl, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def test_verify(self):
        with mock.patch.dict(os.environ, {'CODEX_HOME': f'{self.home}/.codex', 'GROK_HOME': f'{self.home}/.grok'}):
            r = self.hl.status(verify=True, checks={'codex': lambda: self.fail('not signed in: no check'), 'grok': lambda: self.fail('no check')})
            self.assertEqual([p['logged_in'] for p in r['providers']], [False, False])
            fake_auth(self.home, 'codex')
            rpc = lambda reqs: {0: {'result': {'account': {'type': 'chatgpt', 'email': 'arthur' + '@' + 'example.com', 'planType': 'plus'}}}, 1: {'result': {}}}
            r = self.hl.status(verify=True, now=1000, checks={'codex': lambda: self.hl.verify_codex(rpc), 'grok': lambda: {'ok': False}})
            c = r['providers'][0]
            self.assertEqual((c['logged_in'], c['last_check_ok'], c['plan'], c['account'], c['first_signed_in']), (True, True, 'plus', 'art…@example.com', 1000))
            self.assertNotIn('fake-', json.dumps(r))
            self.assertNotIn('arthur@', json.dumps(r))
            bad = lambda reqs: {0: {'error': {'message': 'refresh token revoked'}}}
            r = self.hl.status(verify=True, now=2000, checks={'codex': lambda: self.hl.verify_codex(bad), 'grok': lambda: {'ok': False}})
            self.assertIs(r['providers'][0]['last_check_ok'], False)
            self.assertIn('check failed', r['providers'][0]['warn'])
            self.assertEqual(r['providers'][0]['first_signed_in'], 1000)

    def test_grok_check_reads_not_authenticated(self):
        out = lambda text: (lambda: subprocess.CompletedProcess([], 0, text, ''))
        self.assertFalse(self.hl.verify_grok(out('You are not authenticated.\n\nAvailable models:\n  * grok-4.6\n'))['ok'])
        self.assertTrue(self.hl.verify_grok(out('Available models:\n  * grok-4.6 (default)\n'))['ok'])


# ── the checklist for a new vendor ──
class TestVendorChecklist(unittest.TestCase):
    def test_signin_keys_match_data_module(self):
        from avalon.signin_kinds import SIGNIN_KINDS

        cv = _util.load('check_vendors', f'{CORE}/skills/dispatch/check-vendors.py')
        self.assertEqual(cv.signin_kinds(CORE), set(SIGNIN_KINDS))

    def test_invalid_signin_data_returns_no_keys(self):
        cv = _util.load('check_vendors', f'{CORE}/skills/dispatch/check-vendors.py')
        with tempfile.TemporaryDirectory() as core:
            path = Path(core) / 'hub-web/avalon/signin_kinds.py'
            path.parent.mkdir(parents=True)
            self.assertEqual(cv.signin_kinds(core), set())
            for source in (
                'SIGNIN_KINDS = {',
                'SIGNIN_KINDS = []',
                'SIGNIN_KINDS = dict(codex="Codex")',
                'raise SystemExit(1)\nSIGNIN_KINDS = {"codex": "Codex"}',
            ):
                with self.subTest(source=source):
                    path.write_text(source, encoding='utf-8')
                    self.assertEqual(cv.signin_kinds(core), set())

    def test_signin_module_contains_only_literal_data(self):
        path = Path(CORE) / 'hub-web/avalon/signin_kinds.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        self.assertIsNotNone(ast.get_docstring(tree))
        self.assertEqual(len(tree.body), 2)
        assignment = tree.body[1]
        self.assertIsInstance(assignment, ast.Assign)
        self.assertEqual(len(assignment.targets), 1)
        self.assertIsInstance(assignment.targets[0], ast.Name)
        self.assertEqual(assignment.targets[0].id, 'SIGNIN_KINDS')
        self.assertIsInstance(ast.literal_eval(assignment.value), dict)

    @_util.skipUnless('skills/agent-logins/check-logins.py')
    def test_every_vendor_is_wired(self):
        cv = _util.load('check_vendors', f'{CORE}/skills/dispatch/check-vendors.py')
        # an empty state folder: do not read this machine's live readiness of Codex / Grok (not ready for a moment while busy with a review)
        state = tempfile.mkdtemp(prefix='cv-wired-state-')
        self.addCleanup(shutil.rmtree, state, True)
        res = cv.check(state_dir=state)
        self.assertIn('codex', res)
        self.assertIn('grok', res)
        missing = {n: [k for k, ok in v.items() if not ok] for n, v in res.items()}
        self.assertEqual({n: m for n, m in missing.items() if m}, {})

    def test_auto_approve_requires_verified_read_only_sandbox(self):
        cv = _util.load('check_vendors_read', f'{CORE}/skills/dispatch/check-vendors.py')
        args = ['grok', '--always-approve']
        check = cv.read_mode_is_read_only
        known = {'landlock'}
        self.assertTrue(check(args + ['--sandbox', 'read-only'], 'landlock', known))
        self.assertFalse(check(args + ['--sandbox', 'read-only'], None, known))
        self.assertFalse(check(args + ['--sandbox', 'read-only'], 'unknown', known))
        self.assertFalse(check(args + ['--sandbox', 'workspace'], 'landlock', known))
        self.assertFalse(check(args + ['--sandbox', 'read-only', '--sandbox=workspace'], 'landlock', known))
        self.assertFalse(check(args, 'landlock', known))
        for flag in cv.UNSAFE_READ:
            self.assertFalse(check(args + ['--sandbox', 'read-only', flag], 'landlock', known))

    @_util.skipUnless('skills/agent-logins/check-logins.py')
    def test_map_status_light_fails_when_vendor_missing_from_rules(self):
        cv = _util.load('check_vendors_lights', f'{CORE}/skills/dispatch/check-vendors.py')
        self.assertEqual(cv.light_rules(CORE), {'claude', 'antigravity', 'codex', 'grok'})
        core = tempfile.mkdtemp(prefix='cv-lights-')
        state = tempfile.mkdtemp(prefix='cv-lights-state-')
        self.addCleanup(shutil.rmtree, core, True)
        self.addCleanup(shutil.rmtree, state, True)
        for rel in ('skills/dispatch', 'orchestration', 'reference', 'skills/agent-logins', 'hub-web', 'hub-web/avalon', 'tests'):
            os.makedirs(f'{core}/{rel}', exist_ok=True)
        for rel in ('skills/dispatch/dispatch', 'skills/dispatch/providers.json', 'skills/dispatch/readiness.py',
                    'skills/dispatch/vendors.py', 'orchestration/capabilities.json', 'orchestration/policy.json',
                    'reference/agents.json', 'skills/agent-logins/check-logins.py', 'hub-web/server.py', 'hub-web/avalon/signin_kinds.py',
                    'hub-web/index.src.html', 'tests/test_vendors.py'):
            shutil.copy(f'{CORE}/{rel}', f'{core}/{rel}')
        src = Path(f'{core}/hub-web/server.py').read_text(encoding='utf-8')
        dropped = src.replace("    'grok': {'good': 'Verified on this host'},\n", '')
        self.assertNotEqual(dropped, src)
        Path(f'{core}/hub-web/server.py').write_text(dropped, encoding='utf-8')
        self.assertNotIn('grok', cv.light_rules(core))
        # load the real readiness first, so that check() leaves no temporary copy in sys.modules
        sys.path.insert(0, f'{CORE}/skills/dispatch')
        import readiness  # noqa: F401
        try:
            res = cv.check(core=core, state_dir=state)
        finally:
            while f'{core}/skills/dispatch' in sys.path:
                sys.path.remove(f'{core}/skills/dispatch')
        self.assertFalse(res['grok']['map status light'])
        for name in ('claude', 'gemini', 'agclaude', 'codex'):
            self.assertTrue(res[name]['map status light'], name)
        self.assertEqual([k for k, ok in res['grok'].items() if not ok], ['map status light'])


@_util.skipUnless('orchestration/local_triage.py')
class HostLocalModel(unittest.TestCase):
    def test_host_name_wins_else_the_file(self):
        import local_triage as lt
        for host, want in (('sample:1b', 'sample:1b'), ('', PROVS['local']['model'])):
            with mock.patch.dict(os.environ), mock.patch.dict(paths.DEFAULTS, LOCAL_MODEL=host), mock.patch.object(vendors, 'LOCAL_MODEL', host):
                os.environ.pop('AVALON_LOCAL_MODEL', None)
                self.assertEqual(vendors.load_providers()['local']['model'], want)
                self.assertEqual(lt._provider()['model'], want)


if __name__ == '__main__':
    unittest.main()
