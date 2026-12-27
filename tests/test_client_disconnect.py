import _util  # noqa: F401  replaces HOME first
import io
import json
import unittest
from unittest.mock import Mock, patch

import server


class TestClientDisconnect(unittest.TestCase):
    def setUp(self):
        self.state = self.enterContext(patch.object(server, 'state', return_value={}))
        self.action = Mock(return_value=('done', {}))
        self.enterContext(patch.dict(server.ACTIONS, {'test.action': self.action}))
        self.enterContext(patch.object(server, '_cache', {}))
        self.audit = self.enterContext(patch.object(server, 'audit'))
        self.print_exc = self.enterContext(patch.object(server.traceback, 'print_exc'))

    def request(self, method, write):
        self.audit.reset_mock()
        self.print_exc.reset_mock()
        handler = object.__new__(server.Handler)
        handler.request_version = 'HTTP/1.1'
        handler.close_connection = False
        handler.log_request = Mock()
        handler.wfile = Mock(write=write)
        if method == 'GET':
            handler.path = '/api/state'
            handler.headers = {'Host': f'127.0.0.1:{server.PORT}', 'X-Avalon-Local': server.host_paths.local_token(create=True)}
            handler.do_GET()
        else:
            body = b'{"action":"test.action"}'
            handler.path = '/api/action'
            handler.headers = {'Origin': server.ORIGIN, 'X-Avalon': '1', 'Content-Length': str(len(body))}
            handler.rfile = io.BytesIO(body)
            handler.who = Mock(return_value=('test-owner', True))
            handler.do_POST()
        return handler

    def test_successful_responses(self):
        for method, key in (('GET', 'private_hidden'), ('POST', 'ok')):
            with self.subTest(method=method):
                response = io.BytesIO()
                handler = self.request(method, response.write)
                headers, body = response.getvalue().split(b'\r\n\r\n', 1)
                self.assertIn(b' 200 ', headers)
                self.assertTrue(json.loads(body)[key])
                self.assertFalse(handler.close_connection)

    def test_disconnect_during_headers_or_body(self):
        for method in ('GET', 'POST'):
            for writes, error in ((0, ConnectionResetError), (1, BrokenPipeError),
                                  (1, ConnectionAbortedError)):
                with self.subTest(method=method, error=error.__name__):
                    write = Mock(side_effect=[None] * writes + [error()])
                    handler = self.request(method, write)
                    self.assertTrue(handler.close_connection)
                    self.assertEqual(write.call_count, writes + 1)
                    self.assertIn(b' 200 ', write.call_args_list[0].args[0])
                    self.print_exc.assert_not_called()
                    if method == 'POST':
                        self.audit.assert_called_once_with('test-owner', 'test.action', {}, True, 'done')

    def test_application_error_logs_and_attempts_500(self):
        self.state.side_effect = self.action.side_effect = ConnectionResetError('upstream failed')
        for method in ('GET', 'POST'):
            for disconnected in (False, True):
                with self.subTest(method=method, disconnected=disconnected):
                    write = Mock(side_effect=BrokenPipeError if disconnected else None)
                    handler = self.request(method, write)
                    self.assertEqual(handler.close_connection, disconnected)
                    self.assertIn(b' 500 ', write.call_args_list[0].args[0])
                    self.assertEqual(write.call_count, 1 if disconnected else 2)
                    self.print_exc.assert_called_once_with()
                    if method == 'POST':
                        self.audit.assert_called_once_with('test-owner', 'test.action', {}, False,
                                                           'ConnectionResetError')
