"""Sign-in plugins: the guided one only reads each CLI's status, runs its own sign-in command and never touches credentials."""
import _util  # noqa: F401  replaces HOME first
import ast, builtins, fnmatch, json, os, subprocess, sys, threading, time, unittest
from unittest import mock

from avalon import guided_signin
import plugins

CORE = _util.CORE
REAL = os.path.join(CORE, 'plugins')
GUIDED_FILES = {os.path.join(CORE, 'orchestration', 'plugins.py'): ('guided_signins', '_days_left', 'cli_path', 'signin_status', 'signin_action'),
                os.path.join(CORE, 'hub-web', 'avalon', 'guided_signin.py'): None}
# names and folders of credential files (written in parts, so this test itself is not taken for code that reads credentials)
CRED_WORDS = ('cred' + 'entials', 'auth' + '.json', 'oauth', 'tok' + 'en', '.cod' + 'ex/', '.gr' + 'ok/', '.cla' + 'ude/', '.gem' + 'ini/', 'keychain', 'secret')
READS = {'open', 'read', 'read_text', 'read_bytes', 'copy', 'copyfile', 'copy2', 'urlopen', 'send', 'sendall', 'post'}


def jload(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def guided():
    return next(p for p in plugins.load(REAL) if p['dir'] == 'signin-guided')


class GuidedPlugin(unittest.TestCase):
    def test_declares_each_vendor(self):
        p = guided()
        self.assertIsNone(p['error'])
        self.assertEqual(p['mode'], 'guided')
        self.assertEqual({s['id'] for s in p['signins']}, {'claude', 'codex', 'grok'})
        for s in p['signins']:
            self.assertTrue(s['url'].startswith('https://'), s)
            self.assertIn(s.get('status_format', 'exit'), plugins.STATUS_FORMATS)
            for k in ('command', 'status_command'):
                self.assertFalse([w for w in CRED_WORDS if w in s[k].lower()], s[k])
        self.assertEqual([s['id'] for s in plugins.guided_signins(REAL)], [s['id'] for s in p['signins']])

    def test_status_keeps_only_two_values_and_reminds(self):
        s = next(s for s in guided()['signins'] if s['id'] == 'claude')
        now = time.time()
        soon = time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(now + 3 * 86400))
        late = time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(now + 30 * 86400))
        seen = []
        def fake(out, rc=0):
            return lambda argv, **k: seen.append((argv, k)) or subprocess.CompletedProcess(argv, rc, out, '')
        body = {'loggedIn': True, 'loginExpiresAt': soon, 'email': 'someone@example.com', 'orgName': 'Org'}
        st = plugins.signin_status(s, run=fake(json.dumps(body)), now=now)
        self.assertEqual((st['signed_in'], st['expires_at'], st['remind']), (True, soon, True))
        self.assertNotIn('example.com', json.dumps(st))
        self.assertEqual(seen[0][0], ['claude', 'auth', 'status'])
        self.assertNotIn('shell', seen[0][1])
        st = plugins.signin_status(s, run=fake(json.dumps(dict(body, loginExpiresAt=late))), now=now)
        self.assertFalse(st['remind'])
        st = plugins.signin_status(s, run=fake(json.dumps({'loggedIn': False})), now=now)
        self.assertEqual((st['signed_in'], st['remind']), (False, True))
        self.assertEqual(plugins.signin_status(s, run=fake('not json'), now=now)['error'], 'status output unreadable')
        codex = next(s for s in guided()['signins'] if s['id'] == 'codex')
        self.assertTrue(plugins.signin_status(codex, run=fake('Logged in', 0))['signed_in'])
        self.assertFalse(plugins.signin_status(codex, run=fake('Not logged in', 1))['signed_in'])
        grok = next(s for s in guided()['signins'] if s['id'] == 'grok')
        self.assertFalse(plugins.signin_status(grok, run=fake('You are not authenticated.\nAvailable models:', 0))['signed_in'])
        self.assertTrue(plugins.signin_status(grok, run=fake('Available models:', 0))['signed_in'])
        with mock.patch.dict(os.environ, PATH='/usr/sbin:/usr/bin:/bin'):   # the PATH of the site's service has no ~/.local/bin
            plugins.signin_status(codex, run=fake('', 0))
        self.assertIn(os.path.expanduser('~/.local/bin'), seen[-1][1]['env']['PATH'].split(os.pathsep))
        def missing(argv, **k):
            raise FileNotFoundError(argv[0])
        self.assertIn('FileNotFoundError', plugins.signin_status(codex, run=missing)['error'])

    def test_action_is_the_vendors_own_command(self):
        for s in guided()['signins']:
            a = plugins.signin_action(s)
            self.assertEqual((a['command'], a['url']), (s['command'], s['url']))
            self.assertEqual(a['run_on_host'], s['open_in'] == 'host-screen')

    def test_code_paths_never_read_credentials(self):
        """Scan the code of the guided plugin: no call that reads, copies or sends files, and no name of a credential file."""
        for path, names in GUIDED_FILES.items():
            tree = ast.parse(jload(path))
            nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names] if names else [tree]
            if names:
                self.assertEqual({n.name for n in nodes}, set(names), path)
            for top in nodes:
                for n in ast.walk(top):
                    if isinstance(n, ast.Call):
                        f = n.func
                        name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ''
                        self.assertNotIn(name, READS, f'{path}:{n.lineno} calls {name}')
                    if isinstance(n, ast.Constant) and isinstance(n.value, str):
                        low = n.value.lower()
                        self.assertFalse([w for w in CRED_WORDS if w in low and 'no' + 't ' not in low], f'{path}:{n.lineno} {n.value!r}')

    def test_runtime_opens_only_plugin_json(self):
        opened, real_open, real_os_open = [], builtins.open, os.open
        def spy(path, *a, **k):
            opened.append(str(path))
            return real_open(path, *a, **k)
        def os_spy(path, *a, **k):
            opened.append(str(path))
            return real_os_open(path, *a, **k)
        fake = lambda argv, **k: subprocess.CompletedProcess(argv, 0, '{"loggedIn": true}', '')
        with mock.patch('builtins.open', spy), mock.patch('os.open', os_spy):
            for s in plugins.guided_signins(REAL):
                plugins.signin_status(s, run=fake)
                plugins.signin_action(s)
        self.assertTrue(opened)
        self.assertEqual([p for p in opened if not p.endswith('plugin.json')], [])


NOW = 5_000_000          # a fixed moment; expiry is judged by its distance to STALE, without the clock or a calendar date
ITEM = {'id': 'demo-vendor', 'label': 'Demo', 'command': 'demo-login', 'url': 'https://example.test/login'}


class BusyProbe(set):
    """Count member checks, adds and removes done without the lock: two threads could both read "not there yet"."""

    def __init__(self):
        super().__init__()
        self.outside = 0
        self.mu = threading.Lock()

    def _held(self):
        if guided_signin._lock.acquire(blocking=False):
            guided_signin._lock.release()
            with self.mu:
                self.outside += 1

    def __contains__(self, item):
        self._held()
        return super().__contains__(item)

    def add(self, item):
        self._held()
        return super().add(item)

    def discard(self, item):
        self._held()
        return super().discard(item)


class BusyLock(unittest.TestCase):
    def setUp(self):
        self.saved_busy, self.saved_cache = guided_signin._busy, dict(guided_signin._cache)
        self.saved_thread = guided_signin.threading.Thread
        self.probe = BusyProbe()
        self.started = []
        guided_signin._busy = self.probe
        guided_signin._cache.clear()
        started = self.started

        class FakeThread:
            def __init__(self, target=None, args=(), daemon=None):
                self.target = target

            def start(self):
                started.append(self.target.__name__)

        guided_signin.threading.Thread = FakeThread
        self.addCleanup(self._restore)

    def _restore(self):
        guided_signin.threading.Thread = self.saved_thread
        guided_signin._busy = self.saved_busy
        guided_signin._cache.clear()
        guided_signin._cache.update(self.saved_cache)

    def _both(self, fn):
        gate = threading.Barrier(2)
        errors = []

        def run():
            try:
                gate.wait(timeout=2)
                fn()
            except Exception as exc:
                errors.append(exc)

        threads = [self.saved_thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)
        self.assertFalse([thread for thread in threads if thread.is_alive()])
        self.assertEqual(errors, [])

    def test_concurrent_start_runs_one_refresh_and_one_recheck(self):
        action = {'run_on_host': False, 'command': ITEM['command'], 'url': ITEM['url']}
        with mock.patch.object(guided_signin.time, 'time', return_value=NOW), \
                mock.patch.object(guided_signin.plugins, 'guided_signins', return_value=[ITEM]), \
                mock.patch.object(guided_signin.plugins, 'signin_action', return_value=action):
            self._both(guided_signin.public)
            self.assertEqual(self.started, ['_refresh'])
            self.assertEqual(self.probe.outside, 0)
            self.started.clear()
            self.probe.outside = 0
            self._both(lambda: guided_signin.act_start('owner', {'id': ITEM['id']}))
        self.assertEqual(self.started, ['_recheck_until_signed_in'])
        self.assertEqual(self.probe.outside, 0)
        self.assertEqual(self.probe, {'refresh', ITEM['id']})

    def test_discard_also_holds_the_lock(self):
        self.probe.update(('refresh', ITEM['id']))
        with mock.patch.object(guided_signin.time, 'time', return_value=NOW), \
                mock.patch.object(guided_signin.plugins, 'guided_signins', return_value=[]), \
                mock.patch.object(guided_signin, 'RECHECK_FOR', 0):
            guided_signin._refresh()
            guided_signin._recheck_until_signed_in(ITEM)
        self.assertEqual(self.probe, set())
        self.assertEqual(self.probe.outside, 0)


class AutoPlugin(unittest.TestCase):
    @_util.skipUnless('plugins/signin-auto/plugin.json')
    def test_private_and_unchanged(self):
        p = next(p for p in plugins.load(REAL) if p['dir'] == 'signin-auto')
        self.assertIsNone(p['error'])
        self.assertEqual(p['mode'], 'auto')
        self.assertNotIn('signin-auto', {s['plugin'] for s in plugins.guided_signins(REAL)})
        d = json.loads(jload(os.path.join(REAL, 'signin-auto', 'plugin.json')))
        for f in d['files']:
            self.assertTrue(os.path.isfile(os.path.join(CORE, f)), f)
        sys.path.insert(0, os.path.join(CORE, 'hub-web'))
        from avalon.signin_kinds import SIGNIN_KINDS
        self.assertEqual({s['id'] for s in d['signins']}, set(SIGNIN_KINDS))

    def test_owner_classes(self):
        groups = json.loads(jload(os.path.join(CORE, 'orchestration', 'file-owners.json')))['groups']
        def cls(path):
            return next(g['class'] for g in groups if not g.get('default') and any(fnmatch.fnmatch(path, p.replace('**', '*')) for p in g['patterns']))
        self.assertEqual(cls('plugins/signin-auto/plugin.json'), 'private')
        self.assertEqual(cls('plugins/signin-guided/plugin.json'), 'plugin:signin-guided')
        self.assertEqual(cls('skills/agent-logins/distribute.sh'), 'private')


if __name__ == '__main__':
    unittest.main()
