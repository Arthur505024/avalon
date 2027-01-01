"""avalon doctor: each security check with faked probes (no root, no outside network); one real run in a temporary HOME."""
import _util  # noqa: F401  replaces HOME first
import json, os, subprocess, sys, tempfile, unittest
from unittest.mock import patch

import decide
import doctor

NOW = 1_800_000_000       # pinned clock


def fakes(**over):
    """A safe machine; override one probe per test."""
    base = {'euid': lambda: 1000, 'admin': lambda: False, 'port': lambda: 8790, 'listen': lambda port: ['127.0.0.1'],
            'front_login': lambda: False, 'sandbox': lambda: (True, 'bwrap works'), 'test_sandbox': lambda: (True, 'ok', []),
            'metadata': lambda: False,
            'permission_mode': lambda: None, 'site_answer': lambda port: 401, 'ai_tools': lambda: (['claude'], '', 'x'),
            'scheduler': lambda port: ('ok', 'ran', 'x')}
    base.update(over)
    return base


def level(name, **over):
    r = {x['check']: x for x in doctor.run_checks(fakes(**over))}[name]
    assert r['next'], r                                 # every check, ok included, carries a next step
    return r['level']


class Checks(unittest.TestCase):
    def test_safe_machine_all_ok(self):
        res = doctor.run_checks(fakes())
        self.assertEqual([r['check'] for r in res], ['root', 'passwordless-root', 'site-bind', 'sandbox', 'test-sandbox', 'metadata',
                                                     'permission-mode', 'site-answers', 'ai-tools', 'scheduler'])
        self.assertEqual({r['level'] for r in res}, {'ok'})
        self.assertTrue(all(r['next'] for r in res))

    def test_scheduler_gets_the_port_of_the_site(self):
        got = []
        doctor.main(['--port', '8791'], fakes(scheduler=lambda port: got.append(port) or ('ok', 'ran', 'x')), out=lambda text: None)
        self.assertEqual(got, [8791])

    def test_root_fails(self):
        self.assertEqual(level('root', euid=lambda: 0), 'fail')

    def test_passwordless_root_warns(self):
        self.assertEqual(level('passwordless-root', admin=lambda: True), 'warn')

    def test_bind(self):
        self.assertEqual(level('site-bind', listen=lambda port: ['127.0.0.1', '::1']), 'ok')
        self.assertEqual(level('site-bind', listen=lambda port: []), 'ok')
        self.assertEqual(level('site-bind', listen=lambda port: ['0.0.0.0']), 'fail')
        self.assertEqual(level('site-bind', listen=lambda port: ['::'], front_login=lambda: True), 'ok')
        self.assertEqual(level('site-bind', listen=lambda port: None), 'warn')

    def test_sandbox_fails_and_says_no_command_mode(self):
        r = {x['check']: x for x in doctor.run_checks(fakes(sandbox=lambda: (False, 'no user namespaces')))}['sandbox']
        self.assertEqual(r['level'], 'fail')
        self.assertIn('no-command mode', r['detail'])

    def test_metadata(self):
        self.assertEqual(level('metadata', metadata=lambda: True), 'warn')
        self.assertEqual(level('metadata', metadata=lambda: None), 'warn')

    def test_saved_unenforced_permission_mode_warns(self):
        self.assertEqual(level('permission-mode', permission_mode=lambda: 'auto'), 'ok')
        for mode in ('code-only', 'bundles', 'strict'):
            r = {x['check']: x for x in doctor.run_checks(fakes(permission_mode=lambda: mode))}['permission-mode']
            self.assertEqual(r['level'], 'warn')
            self.assertIn('saved but not enforced', r['detail'])

    def test_broken_probe_is_reported_not_raised(self):
        def boom():
            raise OSError('x')
        self.assertEqual(level('passwordless-root', admin=boom), 'warn')

    def test_site_must_answer(self):
        for status, want in ((200, 'ok'), (401, 'ok'), (500, 'fail'), (None, 'fail'), ('other', 'fail')):
            self.assertEqual(level('site-answers', site_answer=lambda port: status), want)

    def test_some_ai_tool_must_be_able_to_work(self):
        self.assertEqual(level('ai-tools', ai_tools=lambda: ([], 'none is installed', 'Run avalon setup.')), 'fail')


class Cli(unittest.TestCase):
    def run_main(self, argv, **over):
        out = []
        return doctor.main(argv, probes=fakes(**over), out=out.append), out[0]

    def test_text_and_exit_codes(self):
        rc, text = self.run_main([])
        self.assertEqual(rc, 0)
        self.assertIn('doctor: 10 ok, 0 warn, 0 fail', text)
        rc, text = self.run_main([], admin=lambda: True)
        self.assertEqual(rc, 0)                         # warnings do not fail
        self.assertIn('next:', text)
        self.assertEqual(self.run_main([], euid=lambda: 0)[0], 1)
        self.assertEqual(self.run_main([], site_answer=lambda port: None)[0], 1)
        self.assertEqual(self.run_main([], ai_tools=lambda: ([], 'x', 'y'))[0], 1)

    def test_port_flag(self):
        listening = {8790: ['0.0.0.0'], 8791: ['127.0.0.1']}     # another service on 8790, Avalon on 8791
        self.assertEqual(level('site-bind', port=lambda: 8791, listen=listening.get), 'ok')
        self.assertEqual(self.run_main(['--port', '8791'], listen=listening.get)[0], 0)
        self.assertEqual(self.run_main([], listen=listening.get)[0], 1)

    def test_json(self):
        rc, text = self.run_main(['--json'], metadata=lambda: True)
        self.assertEqual({r['check']: r['level'] for r in json.loads(text)}['metadata'], 'warn')


class Probes(unittest.TestCase):
    def test_hex_addr(self):
        self.assertEqual(doctor._hex_addr('0100007F'), '127.0.0.1')
        self.assertEqual(doctor._hex_addr('00000000'), '0.0.0.0')
        self.assertEqual(doctor._hex_addr('0' * 32), '::')
        self.assertEqual(doctor._hex_addr('00000000000000000000000001000000'), '::1')

    def test_admin_probe_only_lists_rules(self):
        calls = []
        def fake_run(cmd, timeout=10):
            calls.append(cmd)
            return type('R', (), {'returncode': 0, 'stdout': '    (ALL) NOPASSWD: ALL\n'})()
        with patch.object(doctor, '_run', fake_run), patch.object(doctor.shutil, 'which', lambda n: '/x/' + n):
            self.assertTrue(doctor.probe_passwordless_admin())
        self.assertEqual(calls, [[doctor.ADMIN, '-n', '-l']])          # lists; never runs a command as root

    def test_site_port_from_installed_unit(self):
        d = tempfile.mkdtemp()
        unit, plist = os.path.join(d, 'site.service'), os.path.join(d, 'site.plist')
        open(unit, 'w').write('[Service]\nEnvironment=HUB_WEB_PORT=8791\n')
        open(plist, 'w').write('<key>HUB_WEB_PORT</key><string>8792</string>')
        env = {k: v for k, v in os.environ.items() if k != 'HUB_WEB_PORT'}
        with patch.dict(os.environ, env, clear=True):
            self.assertIn('site-port', doctor.SITE_UNITS[0])          # an install without services comes before an old unit file
            for units, want in (((unit,), 8791), ((os.path.join(d, 'none'), plist), 8792), ((), 8790)):
                with patch.object(doctor, 'SITE_UNITS', units):
                    self.assertEqual(doctor.probe_site_port(), want)
            with patch.dict(os.environ, {'HUB_WEB_PORT': '9000'}):
                self.assertEqual(doctor.probe_site_port(), 9000)

    def test_working_sandbox_names_what_is_writable(self):
        r = {x['check']: x for x in doctor.run_checks(fakes())}['sandbox']
        for words in ('~/.claude/projects', '~/' + doctor.claude_sandbox.SLOTS, '~/.claude/.credentials.json', 'network stays open'):
            self.assertIn(words, str(r))

    def test_sandbox_needs_bwrap_not_sandbox_exec(self):
        with patch.object(doctor.claude_sandbox, 'find_bwrap', lambda: None):
            self.assertEqual(doctor.probe_sandbox()[0], False)

    def test_sandbox_on_a_mac(self):
        with patch.object(doctor, 'MAC', True), patch.object(doctor.mac_sandbox, 'probe', lambda: (False, 'no Claude sign-in')):
            look = lambda: {x['check']: x for x in doctor.run_checks({**fakes(), 'sandbox': doctor.probe_sandbox})}['sandbox']     # noqa: E731
            r = look()
            self.assertEqual(r['level'], 'fail')
            self.assertIn('no Claude sign-in', r['detail'])
            self.assertIn('docs/macos.md', r['next'])
            with patch.object(doctor.mac_sandbox, 'probe', lambda: (True, 'x')):
                r = look()
            self.assertEqual(r['level'], 'ok')
            for words in ('network stays open', 'keychain are closed', 'avalon doctor --sandbox'):
                self.assertIn(words, r['next'])
            self.assertNotIn('~/.claude', r['next'])                 # that is what Linux opens
            with patch.object(doctor.mac_sandbox, 'look', side_effect=doctor.mac_sandbox.SandboxError('x')):
                self.assertIsNone(doctor._in_worker_sandbox(['true'], 5))

    def test_sandbox_flag_runs_the_self_check(self):
        import mac_selfcheck
        with patch.object(mac_selfcheck, 'main', return_value=7) as check, patch.object(doctor, 'run_checks', side_effect=AssertionError):
            self.assertEqual(doctor.main(['--sandbox', '--files', '--yes']), 7)
            self.assertEqual(check.call_args.args, (['--files', '--yes'],))
            doctor.main(['--sandbox'])
            self.assertEqual(check.call_args.args, ([],))
        with self.assertRaises(SystemExit), patch('sys.stderr'):
            doctor.main(['--yes'])

    def test_permission_mode_from_settings(self):
        d = tempfile.mkdtemp()
        with patch.dict(os.environ, {'AVALON_PRIVATE': d}):
            self.assertIsNone(doctor.probe_permission_mode())
            self.assertEqual(os.listdir(d), [])                       # only looks, creates nothing
            os.mkdir(os.path.join(d, 'settings'))
            with open(doctor.permissions_file(), 'w') as f:
                json.dump({'mode': 'strict'}, f)
            self.assertEqual(doctor.probe_permission_mode(), 'strict')

    def test_site_answer_probe(self):
        import http.server, threading

        say = {}

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                code, body = say['api'] if self.path == doctor.SITE_ID else say['page']
                self.send_response(code)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever)
        t.start()
        try:
            sys.path.insert(0, os.path.join(_util.CORE, 'hub-web'))
            from avalon import api_v1
            for on in (True, False):                              # the site's real answer, API switched on or off
                with patch.object(api_v1.api_tokens, 'is_on', lambda *a: on):
                    code, body = api_v1.handle('GET', doctor.SITE_ID, {}, b'', True, lambda: None)
                say.update(api=(code, json.dumps(body).encode()), page=(401, b'unauthorized'))
                self.assertEqual(doctor.probe_site_answer(port), 401)
            for other in ((200, b'hello'), (404, b'{"error": "not_found"}'), (200, b'[]')):    # another program on the port
                say.update(api=other, page=(200, b'hello'))
                self.assertEqual(doctor.probe_site_answer(port), 'other')
        finally:
            srv.shutdown(), srv.server_close(), t.join()
        self.assertIsNone(doctor.probe_site_answer(port))             # closed again: nothing answers

    def test_ai_tools_follow_the_start_rules(self):
        week = {'name': 'week', 'used_pct': 10, 'resets_at': NOW + 86400}

        def look(age=0, **over):
            row = {'agent': 'claude', 'modes': ['read', 'work'], 'installed': True, 'logged_in': True, 'ready': True,
                   'quota': {'windows': [week], 'checked_at': NOW}, **over}
            with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {'AVALON_STATE': d}), \
                    patch.object(doctor.time, 'time', lambda: NOW):
                if age is not None:
                    with open(os.path.join(d, 'roster.json'), 'w') as f:
                        json.dump({'checked_at': NOW - age, 'agents': [row]}, f)
                return doctor.probe_ai_tools()
        self.assertEqual(look()[0], ['claude'])
        was_full = {'windows': [dict(week, used_pct=100, resets_at=NOW - 60)], 'checked_at': NOW - 120}
        self.assertEqual(look(quota=was_full)[0], ['claude'])      # reset since the reading: may start, as in scheduler.quota()
        with patch.object(decide, 'verified_ok', lambda a: True):  # the roster still says not ready because of that window
            self.assertEqual(look(ready=False, why_not='week 額度已用 100%', quota=was_full)[0], ['claude'])
        for want, kw in (('no reading', {'age': None}), ('20 minutes old', {'age': 1200}), ('none is installed', {'installed': False}),
                         ('none is installed', {'modes': ['read']}), ('not signed in', {'ready': False, 'logged_in': False}),
                         ('used up', {'quota': {'windows': [dict(week, used_pct=100, resets_at=NOW + 60)], 'checked_at': NOW - 120}}),
                         ('not verified', {'ready': False}), ('claude', {'quota': None})):
            can, why, step = look(**kw)
            self.assertEqual(can, [], kw)
            self.assertIn(want, why)
            self.assertTrue(step)

    def test_sandbox_probe_creates_no_folder(self):             # TMPDIR may be inside HOME
        done = type('R', (), {'returncode': 0, 'stdout': 'closed', 'stderr': ''})()
        with patch.object(doctor.claude_sandbox, 'find_bwrap', lambda: '/x/bwrap'), patch.object(doctor, '_run', lambda *a: done), \
                patch.object(os, 'mkdir', side_effect=AssertionError('created a folder')):
            self.assertEqual(doctor.probe_sandbox(), (True, 'bwrap works'))
            self.assertIs(doctor.probe_metadata(), False)

    def test_doctor_writes_nothing_into_home(self):
        with tempfile.TemporaryDirectory() as home:
            os.mkdir(os.path.join(home, '.claude'))
            fake = os.path.join(home, '.local', 'bin', 'bwrap')     # runs what follows `--`, so every probe goes through
            os.makedirs(os.path.dirname(fake))
            with open(fake, 'w') as f:
                f.write('#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done; shift; exec "$@"\n')
            os.chmod(fake, 0o755)
            before = sorted(os.path.join(r, x) for r, ds, fs in os.walk(home) for x in ds + fs)
            env = {'HOME': home, 'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'AVALON_CORE': _util.CORE}
            r = subprocess.run([sys.executable, doctor.__file__, '--json', '--port', '9'], env=env, capture_output=True, text=True, timeout=60)
            after = sorted(os.path.join(r_, x) for r_, ds, fs in os.walk(home) for x in ds + fs)
        got = {x['check']: x for x in json.loads(r.stdout)}
        self.assertEqual(got['sandbox']['level'], 'ok', got)
        self.assertEqual((got['site-answers']['level'], got['ai-tools']['level'], r.returncode), ('fail', 'fail', 1))
        self.assertEqual(after, before)

    def test_front_login_config(self):
        d = tempfile.mkdtemp()
        cfg = os.path.join(d, 'doctor.json')
        with patch.object(doctor, 'CONFIG', cfg), patch.dict(os.environ, {'AVALON_FRONT_LOGIN': ''}):
            self.assertFalse(doctor.probe_front_login())
            json.dump({'front_login': True}, open(cfg, 'w'))
            self.assertTrue(doctor.probe_front_login())


if __name__ == '__main__':
    unittest.main()
