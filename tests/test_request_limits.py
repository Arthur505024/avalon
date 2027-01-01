"""One deadline per request, one cap on open connections, and a numeric Content-Length."""
import _util  # noqa: F401  replaces HOME first
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import server
from avalon import request_limits


def http(port, raw, timeout=5):
    with socket.create_connection(('127.0.0.1', port), timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(raw)
        data = b''
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    head, body = data.split(b'\r\n\r\n', 1)
    return int(head.split()[1]), head, body


def request(method, path, length=None, body=b'', extra_headers=b''):
    extra = b'' if length is None else f'Content-Length: {length}\r\n'.encode()
    return f'{method} {path} HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n'.encode() + extra + extra_headers + b'\r\n' + body


class Probe(server.Handler):
    seen = []

    def who(self):
        type(self).seen.append('who')
        return ('owner', True)

    def do_GET(self):
        self.who()
        type(self).seen.append(('GET', self.path))
        self._send(200, b'ok', 'text/plain')

    def do_POST(self):
        self.who()
        type(self).seen.append(('POST', self.path))
        n = int(self.headers.get('Content-Length') or '0')
        if n:
            self.rfile.read(n)
        self._send(200, b'ok', 'text/plain')


def local():
    """Headers of a program of this account: the real check of server.Handler.who accepts them."""
    return f'X-Avalon-Local: {server.host_paths.local_token(create=True)}\r\n'.encode()


def signed_in():
    return b'Cf-Access-Jwt-Assertion: good\r\n'


HOST = f'127.0.0.1:{server.PORT}'


class Hold(server.Handler):
    hold = None
    release = None

    def do_GET(self):
        self.who()
        if self.path.split('?', 1)[0] == '/hold':
            type(self).hold.set()
            type(self).release.wait(5)
        self._send(200, b'ok', 'text/plain')


class TestRequestLimits(unittest.TestCase):
    def setUp(self):
        with request_limits._LOCK:
            request_limits._OPEN.clear()
        Probe.seen = []

    def serve(self, handler):
        srv = request_limits.Server(('127.0.0.1', 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def strangers(self, port, n, raw=b''):
        """n connections that prove no identity and stay open."""
        out = []
        for _ in range(n):
            sock = socket.create_connection(('127.0.0.1', port), 5)
            self.addCleanup(sock.close)
            sock.settimeout(5)
            sock.sendall(raw)
            out.append(sock)
        return out

    def wait_open(self, n):
        end = time.monotonic() + 5
        while request_limits.open_count() != n and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(request_limits.open_count(), n)

    def sign_in(self):
        """The sign-in service accepts the assertion `good`; the rest of who() is the real one."""
        self.enterContext(patch.multiple(server.access, TEAM='t', AUD='a',
                                         verify=lambda token: ('o@example.com', None) if token == 'good' else (None, 'no')))

    def test_constants_live_in_one_module_and_the_handler_stays_under_its_cap(self):
        src = Path(server.__file__).read_text()
        self.assertLessEqual(len(src.splitlines()), 4007)
        for name in ('MAX_OPEN', 'HEADER_S', 'DEADLINE_S', 'UPLOAD_DEADLINE_S', 'LONG_DEADLINE_S'):
            self.assertNotIn(name, src)
            self.assertTrue(hasattr(request_limits, name))
        self.assertIn('request_limits.install(Handler)', src)
        self.assertIn('request_limits.Server', src)

    def test_bad_content_length_is_400_before_any_credential_check(self):
        port = self.serve(Probe)
        bad = (
            ('GET', '/api/state', 'abc'),
            ('GET', '/api/state', ''),
            ('GET', '/api/state', '+5'),
            ('GET', '/api/state', '-1'),
            ('GET', '/api/state', '1.5'),
            ('POST', '/api/v1/quests', 'nope'),
            ('POST', '/api/action', 'x'),
            ('GET', '/', '12ab'),
            ('GET', '/design', '.'),
            ('GET', '/metrics', '++'),
        )
        for method, path, length in bad:
            Probe.seen = []
            status, _head, body = http(port, request(method, path, length))
            self.assertEqual(status, 400, (method, path, length, body))
            self.assertEqual(body, b'bad content-length')
            self.assertEqual(Probe.seen, [], (method, path))
        # duplicate Content-Length headers and non-ASCII digits are rejected too
        Probe.seen = []
        status, _head, body = http(port, request('POST', '/api/action', '2', b'{}', b'Content-Length: 2\r\n'))
        self.assertEqual((status, body, Probe.seen), (400, b'bad content-length', []))
        self.assertFalse(request_limits.length_ok({'Content-Length': '\u00b2'}))
        self.assertFalse(request_limits.length_ok({'Content-Length': '\u0662'}))
        Probe.seen = []
        status, _head, body = http(port, request('GET', '/api/state'))
        self.assertEqual((status, body, Probe.seen), (200, b'ok', ['who', ('GET', '/api/state')]))
        Probe.seen = []
        status, _head, body = http(port, request('POST', '/api/action', '2', b'{}'))
        self.assertEqual(status, 200)
        self.assertEqual(Probe.seen[:2], ['who', ('POST', '/api/action')])
        Probe.seen = []
        status, _head, _body = http(port, request('POST', '/api/v1/quests', '0'))
        self.assertEqual(status, 200)
        self.assertEqual(Probe.seen[0], 'who')

    def test_one_deadline_per_request_and_a_longer_one_for_long_lived_routes(self):
        now = 1_000_000
        cases = (
            ('GET', '/', request_limits.DEADLINE_S),
            ('GET', '/api/state', request_limits.DEADLINE_S),
            ('POST', '/api/state', request_limits.DEADLINE_S),
            ('GET', '/api/action', request_limits.DEADLINE_S),
            ('POST', '/api/action', request_limits.LONG_DEADLINE_S),
            ('POST', '/api/action?x=1', request_limits.LONG_DEADLINE_S),
            ('POST', '/api/v1/goals/g1/talks', request_limits.LONG_DEADLINE_S),
            ('POST', '/api/v1/goals/g1/talks/s1/messages', request_limits.LONG_DEADLINE_S),
            ('GET', '/screen', request_limits.LONG_DEADLINE_S),
            ('GET', '/screen/ws', request_limits.LONG_DEADLINE_S),
            ('POST', '/screen/core/x.js', request_limits.LONG_DEADLINE_S),
            ('GET', '/screens', request_limits.DEADLINE_S),
            ('POST', '/api/upload', 600),
            ('GET', '/api/upload/0123456789abcdef.png', request_limits.DEADLINE_S),
        )
        for command, path, seconds in cases:
            handler = SimpleNamespace(command=command, path=path, connection=None)
            request_limits.arm(handler, now=now)
            self.assertEqual(handler._avalon_deadline, now + seconds, path)
            self.assertIsNone(handler._avalon_timer)
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        self.addCleanup(sock.close)
        handler = SimpleNamespace(command='GET', path='/', connection=sock)
        request_limits.arm(handler, now=now)
        first = handler._avalon_timer
        self.assertTrue(first.is_alive())
        request_limits.arm(handler, now=now)
        self.addCleanup(request_limits.finish, handler)
        self.assertIsNot(handler._avalon_timer, first)
        self.assertEqual(handler._avalon_deadline, now + request_limits.DEADLINE_S)
        request_limits.finish(handler)
        self.assertIsNone(handler._avalon_timer)
        first.join(2)
        self.assertFalse(first.is_alive())

    def test_stalled_request_is_cut_by_its_deadline(self):
        with patch.object(request_limits, 'DEADLINE_S', 0.05):
            port = self.serve(Probe)
            with socket.create_connection(('127.0.0.1', port), 5) as sock:
                sock.settimeout(2)
                sock.sendall(b'GET /api/state HTTP/1.1\r\nHost: h\r\n')   # never finishes headers
                self.assertEqual(sock.recv(1024), b'')

    def test_small_cap_refuses_the_extra_and_a_normal_request_still_answers(self):
        hold, release, left = threading.Event(), threading.Event(), threading.Event()
        Hold.hold, Hold.release = hold, release
        self.addCleanup(release.set)
        orig_leave = request_limits.leave

        def track_leave(conn):
            orig_leave(conn)
            if request_limits.open_count() == 0:
                left.set()

        with patch.object(request_limits, 'MAX_OPEN', 1), patch.object(request_limits, 'leave', track_leave):
            port = self.serve(Hold)
            box = {}

            def first():
                try:
                    box['got'] = http(port, request('GET', '/hold', extra_headers=local()))
                except Exception as exc:
                    box['err'] = exc

            thread = threading.Thread(target=first)
            thread.start()
            self.assertTrue(hold.wait(5))
            status, _head, body = http(port, request('GET', '/'))
            self.assertEqual((status, body), (503, b'too many'))
            self.assertEqual(request_limits.open_count(), 1)
            release.set()
            thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertNotIn('err', box)
            self.assertEqual(box['got'][0], 200)
            self.assertTrue(left.wait(5))
            self.assertEqual(request_limits.open_count(), 0)
            status, _head, body = http(port, request('GET', '/'))
            self.assertEqual((status, body), (200, b'ok'))

    def test_incomplete_headers_are_closed_after_the_header_time_and_not_processed(self):
        self.assertEqual(request_limits.HEADER_S, 10)
        with patch.object(request_limits, 'HEADER_S', 0.3):
            port = self.serve(Probe)
            for raw in (b'', b'GET /api', b'POST /api/action HTTP/1.1\r\nHost: h\r\n', b'GET /screen HTTP/1.1\r\nHost: h\r\n'):
                with self.subTest(raw=raw):
                    self.assertEqual(self.strangers(port, 1, raw)[0].recv(1024), b'')
            sock = self.strangers(port, 1, b'GET / HTTP/1.1\r\n')[0]     # a header now and then does not buy more time
            sock.settimeout(0.05)
            end, closed = time.monotonic() + 5, False
            while not closed and time.monotonic() < end:
                try:
                    sock.sendall(b'A: b\r\n')
                    closed = sock.recv(1024) == b''
                except TimeoutError:
                    pass
                except ConnectionError:
                    closed = True
            self.assertTrue(closed)
            self.wait_open(0)
            self.assertEqual(Probe.seen, [])

    def test_strangers_make_room_for_the_owner_and_the_local_token(self):
        self.sign_in()
        self.enterContext(patch.object(server, 'state', return_value={}))
        self.enterContext(patch.object(server, 'metrics_text', return_value='hub_up 1\n'))
        self.assertEqual(request_limits.MAX_OPEN, 48)
        withheld = request('POST', '/api/v1/goals/g1/talks', 10)       # complete headers of a long route, but no body
        with patch.object(request_limits, 'MAX_OPEN', 4):
            port = self.serve(server.Handler)
            for raw in (b'', b'GET / HTTP/1.1\r\n', withheld):
                for headers in (signed_in(), local()):
                    with self.subTest(raw=raw, headers=headers[:12]):
                        socks = self.strangers(port, 4, raw)
                        self.wait_open(4)
                        status, _head, body = http(port, request('GET', '/metrics', extra_headers=headers))
                        self.assertEqual((status, body), (200, b'hub_up 1\n'))
                        self.assertEqual(socks[0].recv(1024), b'')      # the oldest one made room, the others stay
                        socks[-1].settimeout(0.1)
                        with self.assertRaises(TimeoutError):
                            socks[-1].recv(1024)
                        for sock in socks:
                            sock.close()
                        self.wait_open(0)

    def test_an_accepted_connection_is_never_the_one_that_makes_room(self):
        Hold.hold, Hold.release = threading.Event(), threading.Event()
        self.addCleanup(Hold.release.set)
        with patch.object(request_limits, 'MAX_OPEN', 2):
            port = self.serve(Hold)
            mine = self.strangers(port, 1, request('GET', '/hold', extra_headers=local()))[0]      # the oldest, but accepted
            self.assertTrue(Hold.hold.wait(5))
            first = self.strangers(port, 1)[0]
            self.wait_open(2)
            self.strangers(port, 3)
            self.assertEqual(first.recv(1024), b'')
            Hold.release.set()
            self.assertIn(b' 200 ', mine.recv(1024))

    def test_the_long_time_starts_only_after_the_identity_was_accepted(self):
        self.sign_in()
        slow = lambda user, body: (time.sleep(2.5), ('done', {}))[1]      # noqa: E731
        self.enterContext(patch.dict(server.ACTIONS, {'test.slow': slow}))
        self.enterContext(patch.object(server, 'SLOW_ACTIONS', {'test.slow'}))
        self.enterContext(patch.object(server.edition, 'action_ok', return_value=True))
        self.enterContext(patch.object(server, 'audit'))
        self.enterContext(patch.object(server, 'save_upload', side_effect=lambda data: f'{len(data)}.png'))
        origin = f'Origin: {server.ORIGIN}\r\nX-Avalon: 1\r\n'.encode()
        with patch.object(request_limits, 'DEADLINE_S', 2):
            port = self.serve(server.Handler)
            stranger = self.strangers(port, 1, request('POST', '/api/v1/goals/g1/talks', 10))[0]
            self.assertEqual(stranger.recv(1024), b'')                    # its path alone gives no hours
            body = b'{"action":"test.slow"}'
            status, _head, _body = http(port, request('POST', '/api/action', len(body), body, signed_in() + origin))
            self.assertEqual(status, 200)
            sock = self.strangers(port, 1, request('POST', '/api/upload', 4, b'ab', signed_in() + origin))[0]
            time.sleep(2.5)
            sock.sendall(b'cd')
            self.assertIn(b' 200 ', sock.recv(4096))

    def test_an_api_token_counts_as_an_identity_once_it_was_accepted(self):
        api, tokens = server.api_v1, server.api_tokens
        store = self.enterContext(tempfile.TemporaryDirectory()) + '/tokens.json'
        secret = tokens.create('t', ['goals:write'], {'core': ['docs/']}, path=store)[1]
        self.enterContext(patch.object(tokens, 'is_on', return_value=True))
        self.enterContext(patch.object(tokens, 'STORE', store))
        marks = []

        def talk(ctx, gid, body, token):
            handler = request_limits._HERE.handler
            marks.append((request_limits._OPEN[handler.connection] == request_limits.ACCEPTED, handler._avalon_deadline - time.monotonic()))
            return 200, {}

        self.enterContext(patch.object(api, '_talk_start', talk))
        port = self.serve(server.Handler)
        path = '/api/v1/goals/g1/talks'
        for value, status in (('avk_x_y', 401), (secret, 200)):
            got = http(port, request('POST', path, 2, b'{}', f'Authorization: Bearer {value}\r\n'.encode()))
            self.assertEqual(got[0], status, got)
        self.assertEqual(len(marks), 1)
        self.assertTrue(marks[0][0])
        self.assertGreater(marks[0][1], request_limits.LONG_DEADLINE_S - 60)

    def talk_api(self):
        """The real /api/v1 with a stored token; returns (headers of that token, the talks that were started)."""
        api, tokens = server.api_v1, server.api_tokens
        store = self.enterContext(tempfile.TemporaryDirectory()) + '/tokens.json'
        secret = tokens.create('t', ['goals:write'], {'core': ['docs/']}, path=store)[1]
        self.enterContext(patch.object(tokens, 'is_on', return_value=True))
        self.enterContext(patch.object(tokens, 'STORE', store))
        talks = []
        self.enterContext(patch.object(api, '_talk_start', lambda ctx, gid, body, token: (talks.append(gid), (200, {}))[1]))
        return f'Authorization: Bearer {secret}\r\n'.encode(), talks

    def test_a_talk_that_lost_its_connection_before_the_body_was_complete_is_not_started(self):
        auth, talks = self.talk_api()
        path = '/api/v1/goals/g1/talks'
        with patch.object(request_limits, 'MAX_OPEN', 2):
            port = self.serve(server.Handler)
            for length, part in ((2, b''), (10, b'{}')):        # nothing yet, and a part that is valid JSON by itself
                with self.subTest(part=part):
                    mine = self.strangers(port, 1, request('POST', path, length, part, auth))[0]
                    self.wait_open(1)
                    others = self.strangers(port, 2)
                    self.assertEqual(mine.recv(1024), b'')
                    for sock in others:
                        sock.close()
                    self.wait_open(0)
                    self.assertEqual(talks, [])
            self.assertEqual(http(port, request('POST', path, 2, b'{}', auth))[0], 200)
            self.assertEqual(talks, ['g1'])

    def slow_keys(self):
        """Sign-in checks wait, as while the keys are fetched: (each started check releases `started`, `go` lets them finish)."""
        self.sign_in()
        started, go = threading.Semaphore(0), threading.Event()
        self.addCleanup(go.set)

        def verify(token):
            started.release()
            go.wait(5)
            return ('o@example.com', None) if token == 'good' else (None, 'no')

        self.enterContext(patch.object(server.access, 'verify', verify))
        self.enterContext(patch.object(server, 'metrics_text', return_value='hub_up 1\n'))
        return started, go

    def test_a_sign_in_that_waits_for_the_keys_is_not_the_one_that_makes_room(self):
        started, go = self.slow_keys()
        with patch.object(request_limits, 'MAX_OPEN', 4):
            port = self.serve(server.Handler)
            mine = self.strangers(port, 1, request('GET', '/metrics', extra_headers=signed_in()))[0]
            self.assertTrue(started.acquire(timeout=5))
            first = self.strangers(port, 12)[0]
            self.assertEqual(first.recv(1024), b'')
            go.set()
            self.assertIn(b' 200 ', mine.recv(4096))

    def test_made_up_sign_ins_cannot_hold_every_place(self):
        started, go = self.slow_keys()
        fake = request('GET', '/metrics', extra_headers=b'Cf-Access-Jwt-Assertion: bad\r\n')
        with patch.object(request_limits, 'MAX_OPEN', 4):
            port = self.serve(server.Handler)
            mine = self.strangers(port, 1, request('GET', '/metrics', extra_headers=signed_in()))[0]
            self.assertTrue(started.acquire(timeout=5))
            for _ in range(6):
                self.strangers(port, 1, fake)
                self.assertTrue(started.acquire(timeout=5))
            self.assertEqual(http(port, request('GET', '/metrics', extra_headers=local()))[0], 200)
            go.set()
            self.assertIn(b' 200 ', mine.recv(4096))

    def test_an_identity_accepted_after_the_connection_was_closed_does_nothing(self):
        auth, talks = self.talk_api()
        real = server.api_tokens._store
        port = self.serve(server.Handler)

        def cut_then_store(path):
            request_limits._cut(request_limits._HERE.handler.connection)
            return real(path)

        with patch.object(server.api_tokens, '_store', cut_then_store):
            sock = self.strangers(port, 1, request('POST', '/api/v1/goals/g1/talks', 2, b'{}', auth))[0]
            self.assertEqual(sock.recv(1024), b'')
            self.wait_open(0)
        self.assertEqual(talks, [])

    def test_an_upload_may_pause_but_a_part_of_it_is_never_stored(self):
        self.sign_in()
        audit = self.enterContext(patch.object(server, 'audit'))
        self.enterContext(patch.object(server, 'UPLOADS', self.enterContext(tempfile.TemporaryDirectory())))
        headers = signed_in() + f'Origin: {server.ORIGIN}\r\nX-Avalon: 1\r\n'.encode()
        image = b'\x89PNG\r\n\x1a\n' + b'x' * 100
        self.assertGreaterEqual(request_limits.UPLOAD_DEADLINE_S, 600)
        with patch.object(server.Handler, 'timeout', 0.3):
            port = self.serve(server.Handler)
            sock = self.strangers(port, 1, request('POST', '/api/upload', len(image), image[:50], headers))[0]
            time.sleep(1)                                           # longer than a connection may be idle elsewhere
            sock.sendall(image[50:])
            self.assertIn(b' 200 ', sock.recv(4096))
            self.assertEqual([p.read_bytes() for p in Path(server.UPLOADS).iterdir()], [image])
            audit.reset_mock()
            with patch.object(request_limits, 'UPLOAD_DEADLINE_S', 0.5):
                sock = self.strangers(port, 1, request('POST', '/api/upload', len(image), image[:50], headers))[0]
                self.assertEqual(sock.recv(4096), b'')
                self.wait_open(0)
        self.assertEqual(len(list(Path(server.UPLOADS).iterdir())), 1)
        audit.assert_not_called()


if __name__ == '__main__':
    unittest.main()
