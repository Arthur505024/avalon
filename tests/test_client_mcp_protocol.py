"""avalon_mcp.py over real stdio: one bad message never ends the session, a broken answer is never a success, versions and batches as the MCP pages say."""
import _util  # noqa: F401
import io, json, select, unittest
from unittest.mock import patch

import avalon_mcp
import test_client_mcp as C


class Protocol(C.ClientMcpTest):
    def lines(self, proc, raw, n=1):
        proc.stdin.buffer.write(raw)
        proc.stdin.buffer.flush()
        out = []
        for _ in range(n):
            self.assertTrue(select.select([proc.stdout], [], [], 10)[0], f'no answer; exit code {proc.poll()}')
            line = proc.stdout.readline()
            self.assertTrue(line, f'the server ended: {proc.stderr.read()[-400:] if not line else ""}')
            out.append(json.loads(line))
        return out

    def alive(self, proc):
        self.assertEqual(self.rpc(proc, 'ping')['result'], {})

    def test_bad_input_is_an_error_and_the_server_lives_on(self):
        proc = self.spawn()
        for what, raw in (('not UTF-8', b'{"jsonrpc": "2.0", "id": 1, "method": "\xff"}\n'), ('nested', b'[' * 100000 + b'\n'), ('huge number', b'9' * 5000 + b'\n')):
            with self.subTest(what):
                self.assertEqual(self.lines(proc, raw)[0]['error']['code'], -32700)
                self.alive(proc)

    def test_half_an_emoji_in_a_quest_is_an_argument_error(self):
        proc = self.spawn()
        failed, err = self.call(proc, 'open_quest', {**C.QUEST, 'title': 'Launch \ud83d'})
        self.assertEqual((failed, err['error'], err['created']), (True, 'invalid_arguments', False))
        self.alive(proc)
        self.assertEqual(self.api.seen, [])

    def test_an_answer_that_is_not_json_is_an_error(self):
        client = avalon_mcp.ApiClient(self.api.url, env={'AVALON_API_TOKEN': C.TOKEN})
        for raw in (b'<html>sign in</html>', b'', b'["another program"]'):
            with self.subTest(raw=raw), patch('http.client.HTTPResponse.read', return_value=raw):
                res = avalon_mcp.handle_message(client, {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'board'}})['result']
                self.assertTrue(res['isError'])
                self.assertEqual(json.loads(res['content'][0]['text'])['error'], 'bad_response')

    def test_a_broken_dry_run_answer_does_not_claim_that_nothing_was_created(self):
        client = avalon_mcp.ApiClient(self.api.url, env={'AVALON_API_TOKEN': C.TOKEN})
        with patch('http.client.HTTPResponse.read', return_value=b'<html>'), self.assertRaises(avalon_mcp.ToolError) as caught:
            avalon_mcp.tool_open_quest(client, C.QUEST)
        self.assertEqual((caught.exception.payload['error'], caught.exception.payload['created']), ('bad_response', None))
        self.assertEqual(len(self.api.seen), 1)

    def test_an_answer_over_the_limit_is_an_error_not_half_an_answer(self):
        big = json.dumps({'quests': ['x' * 1000] * 5000}).encode()
        client = avalon_mcp.ApiClient(self.api.url, env={'AVALON_API_TOKEN': C.TOKEN})
        with patch('http.client.HTTPResponse.read', lambda self, n=None: big[:n]):
            res = avalon_mcp.handle_message(client, {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'board'}})['result']
        self.assertTrue(res['isError'])
        self.assertEqual(json.loads(res['content'][0]['text'])['error'], 'answer_too_large')

    def test_a_crash_in_a_tool_is_an_internal_error(self):
        proc = self.spawn(args=('--token-file', self.home + '/t'))
        with open(self.home + '/t', 'wb') as f:
            f.write(b'\xff\xfe')
        self.assertEqual(self.call(proc, 'board', {})[1]['error'], 'invalid_token')
        with patch.dict(avalon_mcp.HANDLERS, board=lambda *a: 1 / 0), patch('sys.stderr', io.StringIO()):
            self.assertEqual(avalon_mcp.handle_message(None, {'jsonrpc': '2.0', 'id': 7, 'method': 'tools/call', 'params': {'name': 'board'}})['error']['code'], -32603)

    def test_an_unknown_version_gets_the_latest_one_supported(self):
        proc = self.spawn()
        for asked, got in (('2025-03-26', '2025-03-26'), ('1999-01-01', max(avalon_mcp.PROTOCOLS)), ('2026-07-28', max(avalon_mcp.PROTOCOLS))):
            self.assertEqual(self.rpc(proc, 'initialize', {'protocolVersion': asked, 'capabilities': {}})['result']['protocolVersion'], got)

    def test_a_batch_is_answered_as_a_batch(self):
        proc = self.spawn()
        batch = [{'jsonrpc': '2.0', 'id': 'a', 'method': 'ping'}, {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                 {'jsonrpc': '2.0', 'id': 'b', 'method': 'tools/list'}]
        got = self.lines(proc, json.dumps(batch).encode() + b'\n')[0]
        self.assertEqual([r['id'] for r in got], ['a', 'b'])
        self.assertEqual(self.lines(proc, b'[]\n')[0]['error']['code'], -32600)
        self.lines(proc, json.dumps([{'jsonrpc': '2.0', 'method': 'notifications/initialized'}]).encode() + b'\n', 0)      # nothing to answer
        self.alive(proc)


for _name in [n for n in dir(C.ClientMcpTest) if n.startswith('test_')]:
    setattr(Protocol, _name, None)                      # only its helpers; its own tests run in test_client_mcp


if __name__ == '__main__':
    unittest.main()
