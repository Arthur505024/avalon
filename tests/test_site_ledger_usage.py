"""Work that the site puts in the ledger: five kinds of tokens when the CLI reports usage, else only `tokens`; no exception."""
import _util
import json, os, tempfile, unittest
from unittest import mock

import server

KINDS = {'input', 'output', 'thinking', 'cache_write', 'cache_read'}


class SiteLedgerUsage(unittest.TestCase):
    def write(self, j):
        d = tempfile.mkdtemp()
        path = os.path.join(d, 'talk.jsonl')
        with mock.patch.object(server, 'STATE_DIR', d), mock.patch.object(server, 'TALK', path):
            tokens = j.get('tokens') if isinstance(j.get('tokens'), int) else None
            server._talk_write(server._talk_done_row('t1', tokens, server._ledger_usage(j), True, 'ok', 3, None))
        return json.loads(open(path).read().splitlines()[-1])

    def test_with_usage(self):
        row = self.write({'tokens': 150, 'usage': {'input': 100, 'output': 50, 'thinking': 0, 'cache_write': 7, 'cache_read': 900}})
        self.assertEqual(set(row['usage']), KINDS)
        self.assertEqual(row['usage']['cache_read'], 900)
        self.assertEqual(row['tokens'], 150)

    def test_without_usage(self):
        row = self.write({'tokens': 150})
        self.assertNotIn('usage', row)
        self.assertEqual(row['tokens'], 150)

    def test_bad_usage_does_not_raise(self):
        for bad in ('x', [1], {'input': float('inf'), 'output': -1, 'thinking': True}, None):
            row = self.write({'tokens': None, 'usage': bad})
            self.assertNotIn('usage', row)

    def test_server_passes_usage_to_quota_ledger(self):
        src = open(server.__file__, encoding='utf-8').read()
        self.assertIn("**({'usage': ledger_usage[0]} if ledger_usage[0] else {})", src.split('brain.record(')[1].split(')     #')[0])

    def test_estimate_uses_split_units_when_usage_recorded(self):
        import estimate
        u = server._ledger_usage({'usage': {'input': 10, 'output': 5, 'cache_write': 100, 'cache_read': 900}})
        got, split = estimate.units({'model': 'x', 'tokens': 115, 'usage': u})
        self.assertTrue(split)
        old, osplit = estimate.units({'model': 'x', 'tokens': 115})
        self.assertFalse(osplit)
        self.assertNotEqual(got, old)


if __name__ == '__main__':
    unittest.main()
