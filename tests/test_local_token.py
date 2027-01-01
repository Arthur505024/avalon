import _util  # noqa: F401  replaces HOME first
import http.server
import io
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import paths
import server


class TestLocalToken(unittest.TestCase):
    """A local connection to the site needs a token that only the engine's account can read; other accounts reach the port but no data."""

    def setUp(self):
        self.token = paths.local_token(create=True)
        self.enterContext(patch.object(server, 'state', return_value={}))
        self.enterContext(patch.object(server, '_cache', {}))
        self.enterContext(patch.object(server, 'metrics_text', return_value='hub_up 1\n'))

    def get(self, path, **headers):
        handler = object.__new__(server.Handler)
        handler.request_version = 'HTTP/1.1'
        handler.close_connection = False
        handler.log_request = Mock()
        out = io.BytesIO()
        handler.wfile = Mock(write=out.write)
        handler.path = path
        handler.headers = {'Host': f'127.0.0.1:{server.PORT}', **headers}
        handler.do_GET()
        head, body = out.getvalue().split(b'\r\n\r\n', 1)
        return int(head.split()[1]), body

    def test_token_file_is_hex_and_private(self):
        p = os.path.join(paths.STATE, 'local-token')
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        self.assertRegex(self.token, r'^[0-9a-f]{64}$')
        self.assertEqual(paths.local_token(create=True), self.token)      # an existing one is kept

    def test_loose_permissions_are_tightened_on_start(self):
        p = os.path.join(paths.STATE, 'local-token')
        os.chmod(p, 0o644)
        paths.local_token(create=True)
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)

    def test_reads_need_the_token(self):
        good = {paths.LOCAL_TOKEN_HEADER: self.token}
        bad = {paths.LOCAL_TOKEN_HEADER: '0' * 64}
        for path in ('/api/state', '/metrics'):
            with self.subTest(path=path):
                code, body = self.get(path)
                self.assertEqual(code, 401)
                self.assertEqual(body, b'unauthorized')
                self.assertEqual(self.get(path, **bad)[0], 401)
                self.assertNotIn(self.get(path, **good)[0], (401, 403))
        self.assertEqual(self.get('/api/state', **good)[0], 200)
        self.assertEqual(self.get('/metrics', **good)[0], 200)
        doc = '/api/doc?id=HANDOFF.md'
        self.assertEqual(self.get(doc)[0], 401)
        self.assertEqual(self.get(doc, **bad)[0], 401)
        code, body = self.get(doc, **good)
        self.assertEqual(code, 403)
        self.assertTrue(body.startswith(b'Sign in through '), body)
        self.assertTrue(body.endswith(b' to read shared documents.'), body)

    def test_cloudflare_without_jwt_still_blocked(self):
        code, _ = self.get('/api/state', **{'Cf-Ray': 'x', paths.LOCAL_TOKEN_HEADER: self.token})
        self.assertEqual(code, 403)

    def test_missing_token_file_rejects_and_helpers_raise(self):
        os.remove(os.path.join(paths.STATE, 'local-token'))
        try:
            self.assertEqual(self.get('/api/state', **{paths.LOCAL_TOKEN_HEADER: self.token})[0], 401)
            with self.assertRaises(OSError):
                paths.local_headers()
        finally:
            paths.local_token(create=True)


class TestListenerGate(unittest.TestCase):
    """Callers get the token only when this account is listening. A stranger, or nobody, gets a reason and no token."""

    def setUp(self):
        self.token = paths.local_token(create=True)
        self.flag = patch.dict(os.environ, {'AVALON_CHECK_LISTENER': '1'})
        self.flag.start()
        self.addCleanup(self.flag.stop)

    def test_foreign_down_and_ours(self):
        other = {os.getuid() + 1}
        with patch.object(paths, '_listen_uids', return_value=other):
            with self.assertRaises(OSError) as foreign:
                paths.local_headers()
            self.assertEqual(str(foreign.exception), 'the process listening on the port belongs to another account')
            self.assertNotIn(self.token, str(foreign.exception))
            self.assertEqual(paths.local_token(check=False), self.token)
            self.assertEqual(paths.local_token(create=True), self.token)
        with patch.object(paths, '_listen_uids', return_value=set()):
            with self.assertRaises(OSError) as down:
                paths.local_token()
            self.assertEqual(str(down.exception), 'the site is down')
            self.assertNotIn(self.token, str(down.exception))
        with patch.object(paths, '_listen_uids', return_value={os.getuid()}):
            self.assertEqual(paths.local_headers(4321)[paths.LOCAL_TOKEN_HEADER], self.token)

    @_util.skipUnless('orchestration/reboot.py')
    def test_callers_that_print_only_the_error_name_still_give_the_reason(self):
        import contextlib, io
        import frontend_quality, reboot
        for uids, name in (({os.getuid() + 1}, 'ForeignListener'), (set(), 'SiteDown')):
            err = io.StringIO()
            # Replace the name in frontend_quality only: a patch of subprocess.Popen itself also catches background threads of other tests.
            proc = Mock(TimeoutExpired=subprocess.TimeoutExpired, SubprocessError=subprocess.SubprocessError)
            with patch.object(paths, '_listen_uids', return_value=uids), \
                 patch('urllib.request.urlopen') as urlopen, contextlib.redirect_stderr(err):
                self.assertIsNone(reboot.site_jobs())
                with patch.object(frontend_quality, 'node_bin', return_value='node'), \
                     patch.object(frontend_quality, 'subprocess', proc):
                    got = frontend_quality.collect(mode='live')
            urlopen.assert_not_called()
            proc.run.assert_not_called()
            proc.Popen.assert_not_called()
            self.assertIn(name, err.getvalue())
            self.assertFalse(got['ok'])
            self.assertIn(name, got['error'])
            self.assertNotIn(self.token, err.getvalue() + got['error'])

    def test_ordinary_test_runs_do_not_require_a_listener(self):
        with patch.dict(os.environ, {'AVALON_TESTS_RUNNING': '1'}):
            os.environ.pop('AVALON_CHECK_LISTENER', None)
            with patch.object(paths, '_listen_uids', return_value=set()):
                self.assertEqual(paths.local_token(), self.token)

    def test_command_and_deploy_script(self):
        env = dict(os.environ)
        script = Path(_util.CORE, 'orchestration/paths.py')
        deploy = Path(_util.CORE, 'hub-web/deploy.sh').read_text()
        start = deploy.index('local_token() {')
        fn = deploy[start:deploy.index('\n}', start) + 2]

        def run_cli(port):
            env['HUB_WEB_PORT'] = str(port)
            return subprocess.run([sys.executable, str(script), 'local-token'], cwd=_util.CORE, env=env, capture_output=True, text=True)

        def run_deploy(port):
            env['HUB_WEB_PORT'] = str(port)
            return subprocess.run(['bash', '-c', 'set -euo pipefail\n' + fn + '\nlocal_token\n'],
                                  cwd=str(Path(_util.CORE, 'hub-web')), env=env, capture_output=True, text=True)

        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        sock.listen(1)
        self.addCleanup(sock.close)
        ours = sock.getsockname()[1]
        cli = run_cli(ours)
        self.assertEqual((cli.returncode, cli.stdout, cli.stderr), (0, self.token + '\n', ''))
        shell = run_deploy(ours)
        self.assertEqual((shell.returncode, shell.stdout, shell.stderr), (0, self.token, ''))
        closed = socket.socket()
        closed.bind(('127.0.0.1', 0))
        down = closed.getsockname()[1]
        closed.close()
        self.assertEqual(paths.listener_state(down), 'down')
        cli = run_cli(down)
        self.assertEqual(cli.returncode, 1)
        self.assertEqual(cli.stdout, '')
        self.assertIn('the site is down', cli.stderr)
        self.assertNotIn(self.token, cli.stdout + cli.stderr)
        shell = run_deploy(down)
        self.assertEqual(shell.returncode, 1)
        self.assertEqual(shell.stdout, '')
        self.assertIn('the site is down', shell.stderr)
        self.assertIn('not sent', shell.stderr)
        self.assertNotIn(self.token, shell.stdout + shell.stderr)

    def test_deploy_sends_the_token_but_not_on_a_command_line(self):
        """Runs both requests of deploy.sh with a curl that notes its arguments and then calls the real one."""
        real = shutil.which('curl')
        if not real:
            self.fail('curl is needed: deploy.sh uses it')
        seen = []

        class Site(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get(paths.LOCAL_TOKEN_HEADER), self.headers.get('X-Avalon-Deploy')))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{}')

            def log_message(self, *a):
                pass

        site = http.server.HTTPServer(('127.0.0.1', 0), Site)
        self.addCleanup(site.server_close)
        threading.Thread(target=site.serve_forever, daemon=True).start()
        self.addCleanup(site.shutdown)
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        log = Path(tmp, 'argv')
        stubs = {'curl': f'printf "%s\\n" "$@" >> "{log}"\nexec "{real}" "$@"', 'sleep': 'exit 0', 'git': 'exit 0',
                 'python3': f'printf "%s\\n" "$@" >> "{log}"\ncase "$1" in deploy_gate.py) cat >/dev/null; echo 0;; *) exec "{sys.executable}" "$@";; esac'}
        for name, body in stubs.items():
            Path(tmp, name).write_text(f'#!/bin/sh\n{body}\n')
            Path(tmp, name).chmod(0o700)
        deploy = Path(_util.CORE, 'hub-web/deploy.sh').read_text()
        parts = [deploy[(i := deploy.index(f'\n{name}() {{')):deploy.index('\n}\n', i) + 3]
                 for name in ('local_token', 'get_state', 'deploy_gate', 'restart_and_wait')]
        port = site.server_address[1]
        script = f'set -euo pipefail\nPORT={port}\nRESTART=true\n' + ''.join(parts) + '\ndeploy_gate\nrestart_and_wait\n'
        r = subprocess.run(['bash', '-c', script], cwd=str(Path(_util.CORE, 'hub-web')), capture_output=True, text=True, timeout=60,
                           env=dict(os.environ, HUB_WEB_PORT=str(port), FORCE='0', PATH=tmp + os.pathsep + os.environ['PATH']))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(seen, [('/api/state', self.token, '1'), ('/api/state', self.token, None)])
        argv = log.read_text()
        self.assertIn('/api/state', argv)
        self.assertNotIn(self.token, argv)
        self.assertEqual([line for line in deploy.splitlines() if re.search(r'\bcurl "?[$-]', line)],
                         ["  curl \"$@\" -H @<(printf 'X-Avalon-Local: %s\\n' \"$tok\") \"http://127.0.0.1:$PORT/api/state\""])

    def test_deploy_makes_a_missing_token_before_the_gate_and_the_rehearsal(self):
        with tempfile.TemporaryDirectory() as state:
            run = lambda: subprocess.run([sys.executable, str(Path(_util.CORE, 'orchestration/paths.py')), 'local-token', 'create'],     # noqa: E731
                                         env=dict(os.environ, AVALON_STATE=f'{state}/new'), capture_output=True, text=True)
            made = Path(state, 'new', 'local-token')
            tokens = []
            for _ in range(2):          # the second run keeps the token
                r = run()
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, '', ''))
                self.assertEqual(stat.S_IMODE(made.stat().st_mode), 0o600)
                tokens.append(made.read_text())
            self.assertEqual(tokens[0], tokens[1])
        deploy = Path(_util.CORE, 'hub-web/deploy.sh').read_text()
        create = deploy.index('paths.py local-token create')
        self.assertLess(create, deploy.index('\ndeploy_gate\n'))
        self.assertLess(create, deploy.index('python3 rehearse.py'))

    @_util.skipUnless('hub-web/rehearse.py', 'hub-web/vault.html', 'hub-web/screen.html')
    def test_rehearsal_starts_the_real_site_without_a_token_file(self):
        sys.path.insert(0, f'{_util.CORE}/hub-web')
        import rehearse
        with tempfile.TemporaryDirectory() as state, patch.dict(os.environ, AVALON_STATE=state), \
                patch.object(rehearse, 'check_scripts', return_value=[]):        # page scripts: tests/test_rehearse.py
            self.assertEqual(rehearse.rehearse(f'{_util.CORE}/hub-web/server.py'), [])
            self.assertFalse(os.path.lexists(f'{state}/local-token'))
        self.assertTrue([line for line in rehearse.rehearse.blocked if line.endswith('/local-token')])     # it did try, and was blocked

    def test_post_merge_reports_the_reason_and_does_not_connect(self):
        import post_merge
        checks = [{'path': '/api/state', 'status': 200}]
        with patch.object(paths, '_listen_uids', return_value={os.getuid() + 1}):
            with patch.object(post_merge.http.client, 'HTTPConnection') as conn:
                bad = post_merge.live(checks)
            conn.return_value.request.assert_not_called()
        self.assertIn('another account', bad[0])
        self.assertNotIn(self.token, bad[0])
        with patch.object(paths, '_listen_uids', return_value=set()):
            bad = post_merge.live(checks)
        self.assertIn('the site is down', bad[0])
        self.assertNotIn(self.token, bad[0])


if __name__ == '__main__':
    unittest.main()
