"""avalon open (hub-web/avalon/local_session.py): the code, the cookie, who may use them, and that it is off everywhere else.
The whole way through a real site of the exported tree: tests/test_public_boot.py."""
import _util  # noqa: F401  replaces HOME first
import contextlib, io, os, stat, tempfile, unittest
from pathlib import Path
from unittest.mock import Mock, mock_open, patch

import avalon_cli
import paths
import server
from avalon import edition, local_session as ls

NOW = 1_000_000
HOST = f'127.0.0.1:{server.PORT}'


class BrowserSession(unittest.TestCase):
    def setUp(self):
        self.state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {'AVALON_STATE': self.state, 'AVALON_ORIGIN': f'http://{HOST}'}))
        for target, name, value in ((edition, 'INSTALLED', True), (server, 'ORIGIN', f'http://{HOST}'), (server, 'SITE_HOST', HOST),
                                    (ls.time, 'time', lambda: NOW), (server, 'audit', Mock()), (server, '_running', {}), (server, '_queue', [])):
            self.enterContext(patch.object(target, name, value))
        for name in ('ACCESS_TEAM', 'ACCESS_AUD'):
            self.enterContext(patch.dict(paths.DEFAULTS, {name: ''}))
        self.token = paths.local_token(create=True)

    def ask(self, path, method='GET', peer='127.0.0.1', **headers):
        h, out = object.__new__(server.Handler), io.BytesIO()
        h.request_version, h.close_connection, h.log_request, h.command, h.path = 'HTTP/1.1', False, Mock(), method, path
        h.client_address, h.wfile, h.rfile = (peer, 50000), Mock(write=out.write), io.BytesIO(b'{}')
        h.headers = {'Host': HOST, **{k.replace('_', '-'): v for k, v in headers.items()}}
        getattr(h, 'do_' + method)()
        self.assertNotIn(self.token, out.getvalue().decode())
        head, _, body = out.getvalue().decode().partition('\r\n\r\n')
        return int(head.split()[1]), head, body

    def sign_in(self):
        return f'{ls.COOKIE}{server.PORT}={ls.redeem(ls.new_code())}'

    def test_code_works_once_and_for_two_minutes(self):
        code, old = ls.new_code(NOW), ls.new_code(NOW)
        self.assertTrue(ls.redeem(code, NOW + 119))
        self.assertIsNone(ls.redeem(code, NOW + 119))
        self.assertIsNone(ls.redeem(old, NOW + 120))
        self.assertEqual(stat.S_IMODE(os.stat(ls._file()).st_mode), 0o600)
        self.assertNotIn(code, Path(ls._file()).read_text())

    def test_code_stored_while_another_call_waits_for_the_lock_stays_valid(self):
        clock, stored, lock = [NOW], [], ls.fcntl.flock

        def wait(*args):                       # the second `avalon open` starts later and gets the lock first
            with patch.object(ls.fcntl, 'flock', lock):
                clock[0] += 1
                stored.append(ls.new_code())
            return lock(*args)
        with patch.object(ls.time, 'time', lambda: clock[0]):
            with patch.object(ls.fcntl, 'flock', wait):
                first = ls.new_code()
            self.assertTrue(ls.redeem(stored[0]))
            self.assertTrue(ls.redeem(first))

    def test_no_link_for_a_site_that_runs_older_code(self):
        for body, known in ((b'unauthorized', False), ((ls.PAGE % ('', '', ' --port 8791')).encode(), True)):
            answer = Mock(**{'return_value.getresponse.return_value.read.return_value': body})
            with patch('http.client.HTTPConnection', answer), patch.object(paths, 'local_token', wraps=paths.local_token) as token, \
                    patch.object(avalon_cli.shutil, 'which', return_value=None), \
                    contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                token.side_effect = lambda *a, port=None, **k: self.token         # nobody listens in this test
                self.assertEqual(avalon_cli.main(['open', '--port', '8791']), 0 if known else 1)
            self.assertEqual(('/open?code=' in out.getvalue(), 'older version' in err.getvalue()), (known, not known))

    def test_page_names_another_port(self):
        for port, want in ((8790, 'avalon open</code>'), (8791, 'avalon open --port 8791</code>')):
            h = Mock()
            with patch.object(ls, 'PORT', port):
                ls.page(h)
            self.assertIn(want, h.wfile.write.call_args[0][0].decode())

    def test_link_becomes_a_cookie_and_leaves_the_address_bar(self):
        code = ls.new_code()
        for bad in ({'Host': 'evil.example'}, {'peer': '10.0.0.5'}, {'X_Forwarded_For': '10.0.0.5'}):
            self.assertEqual(self.ask(f'/open?code={code}', **bad)[0], 403, bad)       # and the code is not used up
        status, head, _ = self.ask(f'/open?code={code}')
        self.assertEqual(status, 303)
        self.assertIn('Location: /quests\r\n', head)
        self.assertRegex(head, rf'Set-Cookie: {ls.COOKIE}{server.PORT}=[\w-]{{43}}; Path=/; HttpOnly; SameSite=Strict')
        self.assertNotIn(code, head)
        status, head, body = self.ask(f'/open?code={code}')
        self.assertEqual((status, 'Set-Cookie' in head, 'avalon open' in body), (401, False, True))

    def test_session_reads_and_writes_only_from_this_site(self):
        cookie = self.sign_in()
        self.assertIn('"can_write": true', self.ask('/api/me', Cookie=cookie)[2])
        for bad in ({'Host': 'evil.example'}, {'peer': '10.0.0.5'}, {'X_Forwarded_For': '10.0.0.5'}, {'Cookie': cookie + 'x'}):
            self.assertIn(self.ask('/api/me', **{'Cookie': cookie, **bad})[0], (401, 403), bad)
        for origin, want in ((f'http://{HOST}', 400), ('http://evil.example', 403), ('http://127.0.0.1:1', 403), ('', 403)):
            self.assertEqual(self.ask('/api/action', 'POST', Cookie=cookie, Origin=origin, X_Avalon='1', Content_Length='2')[0], want, origin)
        Path(self.state, 'local-token').write_text('0' * 64)         # another install has another token
        self.assertEqual(self.ask('/api/me', Cookie=cookie)[0], 401)

    def test_page_for_a_browser_text_for_a_program(self):
        status, head, body = self.ask('/quests', Accept='text/html,*/*')
        self.assertEqual((status, '<code>avalon open' in body, "default-src 'none'" in head), (401, True, True))
        self.assertEqual(self.ask('/quests', Accept='*/*')[2], 'unauthorized')

    def test_program_of_another_account_is_refused(self):
        cookie, me = self.sign_in(), os.getuid()
        for state, uid, want in (('01', me, 200), ('01', 0, 200), ('01', me + 1, 401), ('06', 0, 401)):
            row = f'head\n 0: 0100007F:{50000:04X} 0100007F:{server.PORT:04X} {state} 0:0 0:0 0 {uid} 0 1\n'
            with patch.object(ls, 'open', mock_open(read_data=row), create=True):
                self.assertEqual(ls._same_account(Mock(client_address=('127.0.0.1', 50000))), want == 200, (state, uid))
            with patch.object(ls, '_same_account', return_value=want == 200):
                self.assertEqual(self.ask('/api/me', Cookie=cookie)[0], want)

    def test_off_behind_a_sign_in_service_and_on_the_private_edition(self):
        cookie, code = self.sign_in(), ls.new_code()
        for off in (patch.object(edition, 'INSTALLED', False), patch.object(edition, 'DEMO', True), patch.dict(os.environ, AVALON_ACCESS_TEAM='t'),
                    patch.dict(os.environ, AVALON_ORIGIN='https://board.example')):
            with off:
                self.assertFalse(ls.enabled())
                self.assertEqual(server._origins(), {server.ORIGIN})
                if not edition.DEMO:
                    for path in ('/api/me', '/quests', f'/open?code={code}'):
                        self.assertEqual(self.ask(path, Cookie=cookie, Accept='text/html')[::2], (401, 'unauthorized'))
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(avalon_cli.main(['open']), 1)
                self.assertIn('only for a local install', err.getvalue())
        self.assertTrue(ls.redeem(code))


if __name__ == '__main__':
    unittest.main()
