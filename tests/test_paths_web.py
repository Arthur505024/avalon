"""The site's backend (server, access, screenshots, deploy gate, config, perf, config tests) takes host paths from orchestration/paths.py:
every default equals the old value, AVALON_STATE / AVALON_CORE move them, and the seven files hold no hardcoded path."""
import _util  # noqa: F401  replaces HOME first
import base64, contextlib, importlib, importlib.util, io, json, os, re, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from http.server import ThreadingHTTPServer
import cryptography.hazmat.primitives.asymmetric.rsa, cryptography.hazmat.primitives.hashes  # noqa: F401,E401  first: it loads only once per process
from unittest import mock

C = _util.CORE
W = f'{C}/hub-web'
FILES = ['hub-web/server.py', 'hub-web/access.py', 'hub-web/quality/shots.py', 'hub-web/deploy_gate.py',
         'hub-web/avalon/test_config.py', 'hub-web/avalon/perf.py', 'hub-web/avalon/config.py']
H = os.path.expanduser
import paths
R, K, S = paths.DEFAULTS['ROOT'], paths.DEFAULTS['CORE'], paths.DEFAULTS['STATE']   # old values = defaults in paths.py (not written out here)


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith('AVALON_') or k == 'AVALON_TESTS_RUNNING'}
    env.update(extra)
    return env


def load_all(tag, **env):
    """Load config and the modules that take paths from it again under the given environment."""
    with mock.patch.dict(os.environ, clean_env(**env), clear=True), mock.patch.dict(sys.modules):
        for k in [k for k in sys.modules if k == 'avalon' or k.startswith('avalon.')]:
            sys.modules.pop(k)
        cfg = importlib.import_module('avalon.config')
        perf = importlib.import_module('avalon.perf')
        return {'config': cfg, 'perf': perf,
                'access': _util.load(f'paths_web_{tag}_access', f'{W}/access.py'),
                'shots': _util.load(f'paths_web_{tag}_shots', f'{W}/quality/shots.py')}


def gate_dir(**env):
    """The deploy gate decides the place of dispatch-active only at the call: intercept running_dispatches and see which folder it gets."""
    dg = _util.load('paths_web_gate', f'{W}/deploy_gate.py')
    seen = []

    def fake(lines, activity, directory=None):
        seen.append(directory)
        raise ValueError('stop')
    with mock.patch.dict(os.environ, clean_env(**env), clear=True), mock.patch.object(dg, 'running_dispatches', fake), \
            mock.patch('sys.stdin', io.StringIO('{"jobs_running": 0}')), self_exit():
        dg.main()
    return seen[0]


class self_exit:
    def __enter__(self):
        return self

    def __exit__(self, t, v, tb):
        return t is SystemExit


class Defaults(unittest.TestCase):
    """The old values, copied one by one."""
    @classmethod
    def setUpClass(cls):
        cls.m = load_all('default')

    @_util.skipUnless('orchestration/paths_host.py')
    def test_config(self):
        c = self.m['config']
        self.assertEqual((c.ROOT, c.CORE, c.STATE_DIR), (R, K, H(S)))
        for name, rel in (('SETTINGS_FILE', 'settings.json'), ('CRED_REGISTRY', 'credentials.json'),
                          ('INTEGRITY', 'integrity.json'), ('HELPERS_FILE', 'session-helpers.json'),
                          ('PROPOSALS_FILE', 'proposals.json'), ('PROPOSALS_HISTORY', 'proposals-history.jsonl'),
                          ('HUB_LOGINS', 'hub-logins.json'), ('NIGHTLY_DIR', 'nightly')):
            self.assertEqual(getattr(c, name), H(f'{S}/{rel}'), name)
        self.assertEqual(c.VAULT, f'{K}/skills/vault/vault')
        self.assertEqual(c.TOOLS_BIN, f'{R}/tools/bin')

    @_util.skipUnless('orchestration/paths_host.py')
    def test_access_perf_shots(self):
        self.assertEqual(self.m['access'].OWNER_FILE, H(f'{S}/owner.json'))
        self.assertEqual(self.m['perf'].PERF_FILE, H(f'{S}/perf.json'))
        self.assertEqual(self.m['shots'].DEFAULT_BEFORE, f'{K}/hub-web')

    def test_deploy_gate(self):
        self.assertEqual(gate_dir(), H(f'{S}/dispatch-active'))


class Overrides(unittest.TestCase):
    def test_follow_env(self):
        with tempfile.TemporaryDirectory() as d:
            m = load_all('override', AVALON_STATE=d, AVALON_CORE='/tmp/other-core', AVALON_ROOT='/tmp/other-root')
            self.assertEqual(m['config'].STATE_DIR, d)
            self.assertEqual(m['config'].SETTINGS_FILE, f'{d}/settings.json')
            self.assertEqual(m['config'].BACKLOG, '/tmp/other-core/backlog/tasks.json')
            self.assertEqual(m['config'].TOOLS_BIN, '/tmp/other-root/tools/bin')
            self.assertEqual(m['access'].OWNER_FILE, f'{d}/owner.json')
            self.assertEqual(m['perf'].PERF_FILE, f'{d}/perf.json')
            self.assertEqual(m['shots'].DEFAULT_BEFORE, '/tmp/other-core/hub-web')
            self.assertEqual(gate_dir(AVALON_STATE=d), f'{d}/dispatch-active')

    def test_server_reads_state_at_call_time(self):
        srv = _util.load('paths_web_server', f'{W}/server.py')
        seen = []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(srv, 'read_json', lambda p, *a, **k: seen.append(p)), \
                mock.patch.dict(os.environ, {'AVALON_STATE': d}):
            srv.fresh_claude_usage()
            self.assertIn(f'{d}/usage/claude.json', seen)
        seen.clear()
        with mock.patch.object(srv, 'read_json', lambda p, *a, **k: seen.append(p)):
            srv.fresh_claude_usage()
        self.assertIn(H(f'{S}/usage/claude.json'), seen)

    def server_with(self, **env):
        """Load config and server again under the given environment (CORE and ROOT are decided at load time)."""
        self.enterContext(mock.patch.dict(os.environ, clean_env(**env), clear=True))
        self.enterContext(mock.patch.dict(sys.modules))
        for k in [k for k in sys.modules if k == 'avalon' or k.startswith('avalon.')]:
            sys.modules.pop(k)
        return _util.load('paths_web_server_env', f'{W}/server.py')

    def test_root_only_keeps_core_roster(self):
        """With only AVALON_ROOT set, the roster still comes from CORE, and hub must not become an unknown agent."""
        with tempfile.TemporaryDirectory() as d:
            core = os.path.join(d, 'core-elsewhere')
            os.makedirs(f'{core}/reference')
            with open(f'{core}/reference/agents.json', 'w') as f:
                json.dump({'agents': [{'agent': 'hub'}]}, f)
            with mock.patch.dict(paths.DEFAULTS, {'CORE': core}):
                srv = self.server_with(AVALON_ROOT=os.path.join(d, 'root'))
                self.assertEqual(srv.CORE, core)
                with mock.patch.object(srv.edition, 'roster', lambda agents: agents):
                    self.assertEqual(srv._agent('hub'), 'hub')
                    with self.assertRaises(srv.Bad):
                        srv._agent('nobody')

    def test_root_only_keeps_status_usage(self):
        """With only AVALON_ROOT set, quota is still read from STATUS, and the home page must show the 5-hour quota."""
        now = 2_000_000_000                       # fixed time
        with tempfile.TemporaryDirectory() as d:
            status = os.path.join(d, 'status-elsewhere')
            os.makedirs(status)
            with open(f'{status}/claude-usage.json', 'w') as f:
                json.dump({'checked_at': now, 'five_hour': {'used_pct': 42, 'resets_at': now + 3600}}, f)
            with mock.patch.dict(paths.DEFAULTS, {'STATUS': status}):
                srv = self.server_with(AVALON_ROOT=os.path.join(d, 'root'), AVALON_STATE=os.path.join(d, 'state'))
                with mock.patch('time.time', lambda: now):
                    self.assertEqual(srv.claude_usage_merged()['five_hour']['used_pct'], 42)
                    self.assertEqual(srv.fresh_claude_usage()['five_hour']['used_pct'], 42)


class SignIn(unittest.TestCase):
    """The owner's way in (hub-web/access.py): both values come from paths.py, the whole check still works, and without them nobody gets in."""
    TEAM, AUD = 'made-up-team.example', 'a' * 64

    def access(self, **values):
        """access.py as a starting site loads it, with these ACCESS_* defaults."""
        with mock.patch.dict(paths.DEFAULTS, values):
            return load_all('signin')['access']

    def test_this_host_keeps_its_own_values(self):
        d = paths.DEFAULTS
        if not d['ORIGIN']:
            self.assertFalse(os.path.exists(f'{W}/index.html'), 'the private site without orchestration/paths_host.py: its owner could not sign in')
            self.assertEqual((d['ACCESS_TEAM'], d['ACCESS_AUD']), ('', ''))     # the public files name no team and no application
            return
        self.assertRegex(d['ACCESS_TEAM'], r'^[a-z0-9-]+\.cloudflareaccess\.com$', 'the site has a public address, but its owner could not sign in')
        self.assertRegex(d['ACCESS_AUD'], r'^[0-9a-f]{64}$')
        a = load_all('signin')['access']
        self.assertEqual((a.TEAM, a.AUD), (d['ACCESS_TEAM'], d['ACCESS_AUD']))

    def test_no_value_in_the_public_files(self):
        self.assertEqual((paths.NEUTRAL['ACCESS_TEAM'], paths.NEUTRAL['ACCESS_AUD']), ('', ''))
        with open(f'{W}/access.py', encoding='utf-8') as f:
            text = f.read()
        self.assertNotRegex(text, r'[0-9a-f]{64}|[\w-]+\.cloudflareaccess')

    def token(self, key, **changes):
        now = time.time()
        body = {'aud': [self.AUD], 'iss': f'https://{self.TEAM}', 'exp': now + 60, 'nbf': now - 5, 'email': 'Owner@example.invalid', **changes}
        b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b'=').decode()  # noqa: E731
        text = '.'.join(b64(json.dumps(x).encode()) for x in ({'alg': 'RS256', 'kid': 'k1'}, body))
        rsa, padding = cryptography.hazmat.primitives.asymmetric.rsa, importlib.import_module('cryptography.hazmat.primitives.asymmetric.padding')
        self.assertIsInstance(key, rsa.RSAPrivateKey)
        return f'{text}.{b64(key.sign(text.encode(), padding.PKCS1v15(), cryptography.hazmat.primitives.hashes.SHA256()))}'

    def test_a_valid_sign_in_is_accepted_through_the_whole_check(self):
        new_key = lambda: cryptography.hazmat.primitives.asymmetric.rsa.generate_private_key(public_exponent=65537, key_size=2048)  # noqa: E731
        key, asked = new_key(), []
        num = lambda n: base64.urlsafe_b64encode(n.to_bytes((n.bit_length() + 7) // 8, 'big')).rstrip(b'=').decode()  # noqa: E731
        pub = key.public_key().public_numbers()
        jwks = json.dumps({'keys': [{'kty': 'RSA', 'kid': 'k1', 'n': num(pub.n), 'e': num(pub.e)}]}).encode()

        def fetch(url, timeout):
            asked.append(url)
            return contextlib.closing(io.BytesIO(jwks))
        for given in (self.TEAM, f'https://{self.TEAM}/'):      # as copied from the browser works too
            a = self.access(ACCESS_TEAM=given, ACCESS_AUD=self.AUD)
            with tempfile.TemporaryDirectory() as d, mock.patch.object(a, 'OWNER_FILE', f'{d}/owner.json'), mock.patch.object(a.urllib.request, 'urlopen', fetch):
                self.assertEqual(a.verify(self.token(key)), (None, 'owner list missing'))
                with open(a.OWNER_FILE, 'w') as f:
                    json.dump({'emails': ['owner@example.invalid']}, f)
                self.assertEqual(a.verify(self.token(key)), ('owner@example.invalid', None))
                for why, tok in (('aud', self.token(key, aud=['b' * 64])), ('iss', self.token(key, iss='https://other.example')), ('expired', self.token(key, exp=1)),
                                 ('not owner', self.token(key, email='x@example.invalid')), ('InvalidSignature', self.token(new_key()))):
                    self.assertEqual(a.verify(tok), (None, why))
            self.assertEqual(asked[-1], f'https://{self.TEAM}/cdn-cgi/access/certs')

    def test_without_the_values_a_token_is_refused_and_nothing_is_asked(self):
        for values in ({'ACCESS_TEAM': '', 'ACCESS_AUD': ''}, {'ACCESS_TEAM': self.TEAM, 'ACCESS_AUD': ''}, {'ACCESS_TEAM': '', 'ACCESS_AUD': self.AUD}):
            a = self.access(**values)
            forged = '.'.join(base64.urlsafe_b64encode(json.dumps(x).encode()).decode().rstrip('=') for x in ({'alg': 'RS256', 'kid': 'x'}, {'aud': ['']}, {}))
            with mock.patch.object(a.urllib.request, 'urlopen', side_effect=AssertionError('asked outside')) as out:
                self.assertEqual(a.verify(forged), (None, a.NOT_SET_UP))
            out.assert_not_called()

    def test_the_page_says_why_and_the_check_after_a_deploy_sees_it(self):
        srv, checks = _util.load('paths_web_server_signin', f'{W}/server.py'), importlib.import_module('checks')
        httpd = ThreadingHTTPServer(('127.0.0.1', 0), srv.Handler)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        port = httpd.server_port

        def get(path, data=None):
            req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', data=data, headers={'Host': 'site.example', 'Cf-Access-Jwt-Assertion': 'a.b.c'})
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req, timeout=10)
            with e.exception as r:
                self.assertEqual(r.headers['Server'], 'Avalon')
                return r.code, r.read().decode()
        self.enterContext(mock.patch.object(checks, 'PORT', str(port)))
        for origin, team, body, seen in (('https://site.example', '', srv.access.NOT_SET_UP, [srv.access.NOT_SET_UP]),
                                         ('https://site.example', self.TEAM, 'forbidden', []), ('', '', srv.access.NOT_SET_UP, [])):
            with mock.patch.multiple(srv.access, TEAM=team, AUD=self.AUD if team else ''), mock.patch.dict(os.environ, {'AVALON_ORIGIN': origin}), \
                    mock.patch.dict(paths.DEFAULTS, {'ORIGIN': ''}):
                for path in ('/', '/api/state', '/vault'):
                    self.assertEqual(get(path), (403, body), path)
                self.assertEqual(get('/api/action', b'{}'), (403, body))
                self.assertEqual(checks.sign_in_problem(), seen)
        page = lambda *a, **k: contextlib.closing(mock.Mock(status=200))  # noqa: E731
        with mock.patch.object(checks, 'local_get'), mock.patch.object(checks.urllib.request, 'urlopen', page), \
                mock.patch.object(checks, 'sign_in_problem', return_value=['no way in']):
            self.assertEqual(checks.c_pages(), (False, 'no way in'))        # deploy.sh rolls back on this check, not on sign_in_problem itself


class Hardcode(unittest.TestCase):
    def test_seven_files_count_zero(self):
        with open(f'{C}/tests/fixtures/scheduler.json') as f:
            pats = [re.compile(p) for p in json.load(f)['hardcode_guard']['patterns']]
        for rel in FILES:
            with open(f'{C}/{rel}') as f:
                n = sum(len(p.findall(line)) for line in f for p in pats)
            self.assertEqual(n, 0, rel)


if __name__ == '__main__':
    unittest.main()
