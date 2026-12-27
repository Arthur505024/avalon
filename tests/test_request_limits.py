"""One deadline per request, one cap on open connections, and a numeric Content-Length."""
import _util  # noqa: F401  replaces HOME first
import socket
import threading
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
    return f'{method} {path} HTTP/1.1\r\nHost: h\r\nConnection: close\r\n'.encode() + extra + extra_headers + b'\r\n' + body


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


class Hold(server.Handler):
    hold = None
    release = None

    def do_GET(self):
        if self.path.split('?', 1)[0] == '/hold':
            type(self).hold.set()
            type(self).release.wait(5)
        self._send(200, b'ok', 'text/plain')


class TestRequestLimits(unittest.TestCase):
    def setUp(self):
        with request_limits._LOCK:
            request_limits._OPEN = 0
        Probe.seen = []

    def serve(self, handler):
        srv = request_limits.Server(('127.0.0.1', 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def test_constants_live_in_one_module_and_the_handler_stays_under_its_cap(self):
        src = Path(server.__file__).read_text()
        self.assertLessEqual(len(src.splitlines()), 4007)
        for name in ('MAX_OPEN', 'DEADLINE_S', 'LONG_DEADLINE_S'):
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

        def track_leave():
            orig_leave()
            if request_limits.open_count() == 0:
                left.set()

        with patch.object(request_limits, 'MAX_OPEN', 1), patch.object(request_limits, 'leave', track_leave):
            port = self.serve(Hold)
            box = {}

            def first():
                try:
                    box['got'] = http(port, request('GET', '/hold'))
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


if __name__ == '__main__':
    unittest.main()
