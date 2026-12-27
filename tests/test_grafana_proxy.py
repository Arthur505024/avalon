import _util  # noqa: F401  replaces HOME first
import email
import io
import os
import socketserver
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from unittest.mock import Mock, patch

import server

SEEN = []


def _read(*parts):
    with open(os.path.join(_util.CORE, *parts)) as f:
        return f.read()


class FakeGrafana(BaseHTTPRequestHandler):
    def _answer(self):
        n = int(self.headers.get('Content-Length') or 0)
        SEEN.append((self.command, self.path, self.headers, self.rfile.read(n) if n else b''))
        body = b'grafana ok'
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.send_header('X-Grafana-Seen', 'yes')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _answer

    def log_message(self, *a):
        pass


class GrafanaProxyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.sock = os.path.join(cls.dir, 'grafana.sock')
        cls.srv = socketserver.ThreadingUnixStreamServer(cls.sock, FakeGrafana)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        os.unlink(cls.sock)
        os.rmdir(cls.dir)

    def setUp(self):
        SEEN.clear()
        p = patch.dict(os.environ, {'AVALON_GRAFANA_SOCKET': self.sock})
        p.start()
        self.addCleanup(p.stop)

    def call(self, path, user='owner@example.com', method='GET', headers=(), body=b''):
        h = object.__new__(server.Handler)
        raw = ''.join(f'{k}: {v}\r\n' for k, v in headers)
        if body:
            raw += f'Content-Length: {len(body)}\r\n'
        h.request_version, h.close_connection, h.path, h.command = 'HTTP/1.1', False, path, method
        h.headers = email.message_from_string(raw + '\r\n')
        h.rfile = io.BytesIO(body)
        h.log_request = Mock()
        h.wfile = io.BytesIO()
        h.who = lambda: (user, user is not None)
        getattr(h, 'do_' + method)()
        head, out = h.wfile.getvalue().split(b'\r\n\r\n', 1)
        return int(head.split(b' ')[1]), head, out

    def test_refused_when_not_signed_in_or_local(self):
        self.assertEqual(self.call('/grafana/', user=None)[0], 403)
        self.assertEqual(self.call('/grafana/api/health', user='local')[0], 403)
        self.assertEqual(self.call('/grafana/', user='local', method='POST', body=b'{}')[0], 403)
        self.assertEqual(SEEN, [])

    def test_owner_gets_grafana_on_sub_path(self):
        code, head, out = self.call('/grafana/d/x?orgId=1')
        self.assertEqual((code, out), (200, b'grafana ok'))
        self.assertIn(b'X-Grafana-Seen: yes', head)
        method, path, hdr, _ = SEEN[-1]
        self.assertEqual((method, path), ('GET', '/grafana/d/x?orgId=1'))
        self.assertEqual(hdr.get_all(server.GRAFANA_USER_HEADER), ['owner@example.com'])
        self.assertEqual(self.call('/grafana')[0], 302)

    def test_forged_header_from_outside_has_no_effect(self):
        forged = [(server.GRAFANA_USER_HEADER, 'admin'), (server.GRAFANA_USER_HEADER.lower(), 'evil@x'),
                  ('Cf-Access-Jwt-Assertion', 'jwt'), ('Cookie', 'CF_Authorization=abc; grafana_session=s')]
        self.assertEqual(self.call('/grafana/', user=None, headers=forged)[0], 403)
        self.assertEqual(SEEN, [])
        self.call('/grafana/', headers=forged)
        hdr = SEEN[-1][2]
        self.assertEqual(hdr.get_all(server.GRAFANA_USER_HEADER), ['owner@example.com'])
        self.assertIsNone(hdr.get('Cf-Access-Jwt-Assertion'))
        self.assertEqual(hdr.get('Cookie'), 'grafana_session=s')

    def test_writes_need_site_origin(self):
        self.assertEqual(self.call('/grafana/api/ds/query', method='POST', body=b'{}',
                                   headers=[('Origin', 'https://evil.example')])[0], 403)
        code, _, _ = self.call('/grafana/api/ds/query', method='POST', body=b'{"q":1}',
                               headers=[('Origin', server.ORIGIN)])
        self.assertEqual(code, 200)
        self.assertEqual(SEEN[-1][3], b'{"q":1}')
        self.assertEqual(self.call('/api/other', method='DELETE')[0], 404)

    def test_grafana_down_is_502(self):
        with patch.dict(os.environ, {'AVALON_GRAFANA_SOCKET': os.path.join(self.dir, 'missing.sock')}):
            self.assertEqual(self.call('/grafana/')[0], 502)


class GrafanaConfigTest(unittest.TestCase):
    @_util.skipUnless('host/observability/install.sh')
    def test_ini_and_datasource(self):
        sh = _read('host', 'observability', 'install.sh')
        for want in ('serve_from_sub_path = true', f'root_url = {server.ORIGIN}/grafana/', '[auth.proxy]',
                     f'header_name = {server.GRAFANA_USER_HEADER}', '[auth.anonymous]\\nenabled = false',
                     'protocol = socket', 'socket_mode = 0600', '"$DATA/grafana.sock"',
                     'grafana-datasource.yml'):
            self.assertIn(want, sh)
        ds = _read('host', 'observability', 'grafana-datasource.yml')
        self.assertIn('type: prometheus', ds)
        self.assertIn('url: http://127.0.0.1:9090', ds)
        self.assertNotIn('whitelist =', sh)     # a socket connection has no IP, so a whitelist would block everything

    def test_socket_path_defaults_under_hub_state(self):
        with patch.dict(os.environ, {'AVALON_GRAFANA_SOCKET': ''}):
            self.assertEqual(server.grafana_socket(), f'{server.host_paths.STATE}/observability/grafana.sock')


if __name__ == '__main__':
    unittest.main()
