"""hub-web/perf.py: grouping of paths, one write per minute, 24-hour window, percentiles, no long connections, a limit on the number of paths."""
import _util  # noqa: F401  replaces HOME first (tests never touch real state)
import json
import os
import shutil
import stat
import tempfile
import unittest
from unittest import mock

from avalon import perf


class Perf(unittest.TestCase):
    NOW = 1_800_000_000

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix='avalon_perfmod_')
        self.addCleanup(shutil.rmtree, self.d, True)
        self.f = os.path.join(self.d, 'perf.json')
        for k, v in (('_samples', {}), ('_last_flush', {'t': 0.0}), ('PERF_FILE', self.f)):
            p = mock.patch.object(perf, k, v)
            p.start()
            self.addCleanup(p.stop)

    def test_route_key(self):
        self.assertEqual(perf.route_key('/api/doc?id=secret'), '/api/doc')
        self.assertEqual(perf.route_key('/api/upload/3fa9c0de11.png'), '/api/upload/*')
        self.assertEqual(perf.route_key('/a/b/c/d/e'), '/a/b/c')
        self.assertEqual(perf.route_key(''), '/')

    def test_flush_at_most_once_a_minute(self):
        perf.record('/api/state', 100, now=self.NOW)
        self.assertTrue(os.path.exists(self.f))
        self.assertEqual(stat.S_IMODE(os.stat(self.f).st_mode), 0o600)
        perf.record('/api/state', 300, now=self.NOW + 30)
        self.assertEqual(json.load(open(self.f))['routes']['/api/state']['count'], 1)
        perf.record('/api/state', 200, now=self.NOW + 61)
        r = json.load(open(self.f))['routes']['/api/state']
        self.assertEqual((r['count'], r['p50'], r['max']), (3, 200.0, 300.0))

    def test_window_and_percentiles(self):
        for i in range(100):
            perf.record('/x', i + 1, now=self.NOW + i)
        perf.record('/old', 5, now=self.NOW - 2 * 86400)
        s = perf.summary(now=self.NOW + 100)
        self.assertEqual(s['/x']['p95'], 95.0)
        self.assertEqual(s['/x']['p50'], 51.0)
        self.assertNotIn('/old', s)

    def test_skips_long_connections_and_caps_keys(self):
        perf.record('/screen/ws', 99999, now=self.NOW)
        with mock.patch.object(perf, 'MAX_KEYS', 3):
            for i in range(10):
                perf.record(f'/r{i}', 1, now=self.NOW)
        s = perf.summary(now=self.NOW)
        self.assertNotIn('/screen/ws', s)
        self.assertEqual(len(s), 3)

    def test_timed(self):
        with perf.timed('@build_state'):
            pass
        self.assertIn('@build_state', perf.summary())


if __name__ == '__main__':
    unittest.main()
