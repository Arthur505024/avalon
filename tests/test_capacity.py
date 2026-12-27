import _util  # replaces HOME first
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

capacity = _util.load('capacity_under_test', f'{_util.CORE}/orchestration/capacity.py')


class TestCapacity(unittest.TestCase):
    now = 200 * capacity.DAY

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='capacity-test-')
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'state' / 'capacity.jsonl'

    def rows(self, growth=0, count=193):
        return [
            {
                'ts': self.now - age * 3600,
                'disk_used': 80 * capacity.GB - growth * age / 24,
                'disk_total': 100 * capacity.GB,
                'mem_avail': 2 * capacity.GIB,
                'state_bytes': 20 * capacity.GB - growth * age / 24,
                'worktrees_bytes': None,
            }
            for age in reversed(range(count))
        ]

    def seed(self, rows):
        self.path.parent.mkdir(mode=0o700)
        self.path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')

    def test_disk_growth(self):
        rows = self.rows(growth=2 * capacity.GB)
        self.seed(rows)
        projected = capacity.forecast(rows, self.now)
        self.assertEqual(projected['n'], 169)
        self.assertAlmostEqual(projected['days_to_full'], 10)
        self.assertIsNone(projected['worktrees_bytes_per_day'])
        ok, detail = capacity.check(self.now, self.path)
        self.assertFalse(ok)
        self.assertIn('disk full in', detail)
        self.assertIn('fastest growing: state', detail)
        self.assertNotIn('other', detail)
        self.assertIn(capacity.HUB_OWNED + 'state', detail)

    def growing(self, rates):
        rows = self.rows(count=48)
        for row in rows:
            age = (self.now - row['ts']) / capacity.DAY
            row['disk_used'] = 80 * capacity.GB - 2 * capacity.GB * age
            for key, _, _ in capacity.SOURCES:
                if rates.get(key, 0) is not None:
                    row[f'{key}_bytes'] = capacity.GB - rates.get(key, 0) * capacity.GB * age
        return rows

    def test_attribution_names_the_two_fastest_hub_sources(self):
        rows = self.growing({'state': 0, 'cache': 1.0, 'claude': 0.3, 'tmp': 0.1})
        self.seed(rows)
        self.assertAlmostEqual(capacity.forecast(rows, self.now)['cache_bytes_per_day'], capacity.GB)
        ok, detail = capacity.check(self.now, self.path)
        self.assertFalse(ok)
        self.assertIn('fastest growing: ~/.cache +1.00 GB/day, ~/.claude +0.30 GB/day;', detail)
        self.assertIn('outside hub (not visible without root) +0.60 GB/day', detail)
        self.assertIn(capacity.HUB_CLEANABLE + '~/.cache', detail)

    def test_outside_hub_remainder_needs_arthur(self):
        rows = self.growing({'state': 0.01, 'claude': 0.2, 'worktrees': 0.1})
        self.seed(rows)
        ok, detail = capacity.check(self.now, self.path)
        self.assertFalse(ok)
        self.assertIn('outside hub (not visible without root) +1.69 GB/day', detail)
        self.assertIn(capacity.NEEDS_ARTHUR + 'most growth is outside hub', detail)
        self.assertNotIn(capacity.HUB_CLEANABLE, detail)
        rows = self.growing({'journal': 1.5, 'cache': 0.2})
        self.path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        detail = capacity.check(self.now, self.path)[1]
        self.assertIn(capacity.NEEDS_ARTHUR + 'systemd journal needs root', detail)

    def test_unmeasured_hub_source_is_not_called_outside_hub(self):
        # review case: /tmp and the home directories ran out of time, so their growth is still unattributed
        rates = {'state': 0.05, 'observability': 0.03, 'journal': 0}
        rates.update(dict.fromkeys(('tmp', 'claude', 'local_share', 'cache', 'worktrees')))
        self.seed(self.growing(rates))
        ok, detail = capacity.check(self.now, self.path)
        self.assertFalse(ok)
        self.assertIn('not attributed yet (not measured: hub /tmp, ~/.claude, ~/.local/share, ~/.cache, worktrees) +1.92 GB/day', detail)
        self.assertNotIn(capacity.OUTSIDE, detail)
        self.assertNotIn(capacity.NEEDS_ARTHUR, detail)
        self.assertIn(capacity.HUB_OWNED, detail)
        rows = self.growing({'journal': None, 'claude': 0.1})                   # journal is root-only: unmeasured still goes to Arthur
        self.path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
        detail = capacity.check(self.now, self.path)[1]
        self.assertIn(capacity.OUTSIDE + ' +1.90 GB/day', detail)
        self.assertIn(capacity.NEEDS_ARTHUR, detail)

    def test_slow_probes_take_turns_going_first(self):
        firsts = {capacity._probe_order(hour * 3600)[capacity.ALWAYS_FIRST] for hour in range(5)}
        self.assertEqual(firsts, {'tmp', 'claude', 'local_share', 'cache', 'worktrees'})
        for hour in range(5):
            order = capacity._probe_order(hour * 3600)
            self.assertEqual(order[:3], ['state', 'observability', 'journal'])
            self.assertEqual(sorted(order), sorted(key for key, _, _ in capacity.SOURCES))

    def test_sample_skips_probes_after_the_deadline(self):
        clock = [0.0]

        def scan(path, deadline, skip=(), uid=None):
            clock[0] += 1.5
            return 1

        with patch.object(capacity.time, 'monotonic', lambda: clock[0]), \
                patch.object(capacity, '_directory_bytes', side_effect=scan), \
                patch.object(capacity.subprocess, 'run') as run:
            row = capacity.sample(self.now)
        run.assert_not_called()
        self.assertEqual((row['state_bytes'], row['observability_bytes']), (1, 2))
        for key in ('journal', 'tmp', 'claude', 'local_share', 'cache', 'worktrees'):
            self.assertIsNone(row[f'{key}_bytes'])
        self.assertIsNone(capacity._journal_bytes(-1))

    def test_journal_size_and_owned_tmp_files(self):
        out = SimpleNamespace(stdout='Archived and active journals take up 1.5G in the file system.\n')
        with patch.object(capacity.subprocess, 'run', return_value=out):
            self.assertEqual(capacity._journal_bytes(float('inf')), int(1.5 * 1024 ** 3))
        root = self.path.parent
        (root / 'skip').mkdir(parents=True)
        (root / 'skip' / 'big').write_bytes(b'x' * 10)
        (root / 'mine').write_bytes(b'123')
        self.assertEqual(capacity._directory_bytes(root, float('inf'), skip=[root / 'skip']), 3)
        self.assertEqual(capacity._directory_bytes(root, float('inf'), uid=os.getuid() + 1), 0)
        (root / 'mine_dir').mkdir()
        (root / 'mine_dir' / 'f').write_bytes(b'12')
        self.assertEqual(capacity._directory_bytes(root, float('inf'), uid=os.getuid(), skip=[root / 'skip']), 5)
        real = os.scandir
        seen = []
        with patch.object(capacity.os, 'scandir', lambda path: seen.append(str(path)) or real(path)):
            capacity._directory_bytes(root, float('inf'), uid=os.getuid() + 1)
        self.assertEqual(seen, [str(root)])                                  # other owners' directories are not entered

    def test_flat_disk(self):
        rows = self.rows()
        self.seed(rows)
        self.assertIsNone(capacity.forecast(rows, self.now)['days_to_full'])
        ok, detail = capacity.check(self.now, self.path)
        self.assertTrue(ok)
        self.assertIn('not growing', detail)

    def test_thin_history(self):
        rows = self.rows(count=5)
        self.seed(rows)
        self.assertTrue(capacity.forecast(rows, self.now)['thin'])
        self.assertEqual(capacity.check(self.now, self.path), (True, 'collecting: 5 samples over 4.0 h'))
        self.assertTrue(capacity.forecast(self.rows(count=24), self.now)['thin'])

    def test_low_memory(self):
        rows = self.rows()
        for row in rows[-30:]:
            row['mem_avail'] = capacity.GIB // 2
        self.seed(rows)
        ok, detail = capacity.check(self.now, self.path)
        self.assertFalse(ok)
        self.assertIn('memory: 10th percentile', detail)

    def test_record_spacing_and_permissions(self):
        row = self.rows(count=1)[0]
        capacity.record(self.now, self.path, sample_row=row)
        capacity.record(self.now + 2999, self.path, sample_row=row)
        self.assertEqual(len(self.path.read_text().splitlines()), 1)
        capacity.record(self.now + 3000, self.path, sample_row=row)
        self.assertEqual(len(self.path.read_text().splitlines()), 2)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.path.parent.stat().st_mode), 0o700)

    def test_record_compacts_history(self):
        row = self.rows(count=1)[0]
        old_rows = [dict(row, ts=self.now - 91 * capacity.DAY - i * 3600) for i in range(3999)]
        boundary = dict(row, ts=self.now - 90 * capacity.DAY)
        self.seed([*old_rows, boundary])
        capacity.record(self.now, self.path, sample_row=row)
        self.assertEqual([json.loads(line) for line in self.path.read_text().splitlines()], [boundary, row])
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_record_skips_bad_lines_and_recovers_unterminated_tail(self):
        previous, current = self.rows(count=2)
        self.seed([previous])
        with self.path.open('ab') as history:
            history.write(b'\n[]\n{}\n{"ts":"1"}\n{"ts":true}\n\xff\n{"ts":2000,"disk')
        self.assertEqual(capacity.record(self.now, self.path, sample_row=current), [previous, current])
        self.assertEqual(capacity._read_rows(self.path), [previous, current])

    def test_forecast_uses_available_numeric_samples(self):
        rows = self.rows(count=30)
        for row in rows:
            row.update(disk_used=None, disk_total=None, mem_avail=None)
        rows[0].update(disk_used=80 * capacity.GB, disk_total=100 * capacity.GB)
        rows[-2].update(disk_used='missing', mem_avail='missing', state_bytes='missing')
        rows[-1].update(disk_used=None, disk_total=0)
        self.seed(rows)
        projected = capacity.forecast(rows, self.now)
        self.assertEqual(projected['disk_pct'], 80)
        self.assertIsNone(projected['bytes_per_day'])
        self.assertIsNone(projected['days_to_full'])
        self.assertIsNone(projected['mem_p10_avail'])
        self.assertEqual(capacity.check(self.now, self.path), (True, 'disk 80% used'))
        rows[0]['disk_total'] = 0
        self.assertTrue(capacity.forecast(rows, self.now)['thin'])

    def test_capacity_check_resolves_sibling_from_external_import(self):
        directory = str(Path(capacity.__file__).parent)
        search_path = [entry for entry in sys.path if entry != directory]
        fake_capacity = SimpleNamespace(check=lambda: (False, 'foreign capacity'))
        checks = _util.load('checks_ext', f'{directory}/checks.py')
        with patch.object(sys, 'path', search_path), patch.dict(sys.modules, capacity=fake_capacity):
            ok, detail = checks.c_capacity()
            self.assertEqual(sys.path[0], directory)
        self.assertTrue(ok)
        self.assertTrue(detail.startswith('collecting:'))

    def test_directory_scan_continues_after_os_errors(self):
        root = self.path.parent
        root.mkdir()
        for name in ('blocked', 'replaced'):
            (root / name).mkdir()
        (root / 'readable').write_bytes(b'123')
        scan = os.scandir

        def scandir(path):
            if Path(path).name == 'blocked':
                raise PermissionError(path)
            if Path(path).name == 'replaced':
                raise NotADirectoryError(path)
            return scan(path)

        with patch.object(capacity.os, 'scandir', side_effect=scandir):
            self.assertEqual(capacity._directory_bytes(root, float('inf')), 3)

    def test_memory_threshold_reported_in_mib(self):
        rows = self.rows(count=30)
        for row in rows:
            row['mem_avail'] = 1_050_000_000
        self.seed(rows)
        ok, detail = capacity.check(self.now, self.path)
        self.assertFalse(ok)
        self.assertTrue(detail.endswith('1001 MiB'))

    def test_future_timestamp_and_compaction_only_when_due(self):
        row = self.rows(count=1)[0]
        older = dict(row, ts=self.now - 3600)
        future = dict(row, ts=self.now + 30 * capacity.DAY)
        self.seed([older] * 4000 + [future])
        self.assertEqual(capacity.record(self.now, self.path, sample_row=row)[-1], row)
        self.assertEqual(capacity._read_rows(self.path)[-2:], [future, row])
        with patch.object(capacity.os, 'replace', wraps=os.replace) as replace:
            capacity.record(self.now + 2999, self.path, sample_row=row)
            replace.assert_not_called()


    def test_sample_records_cpu_pressure(self):
        proc = self.path.parent.parent / 'proc'
        (proc / 'pressure').mkdir(parents=True)
        (proc / 'meminfo').write_text('MemTotal: 4 kB\nMemAvailable: 2 kB\n', encoding='ascii')
        # the real folder scan (up to its 2 s deadline per sample) is not what this test reads; the probes have their own tests
        sources = patch.object(capacity, '_source_bytes', return_value={})
        sources.start()
        self.addCleanup(sources.stop)
        row = capacity.sample(self.now, proc=proc)
        self.assertIsNone(row['cpu_some_avg60'])
        self.assertIsNone(row['cpu_some_avg300'])
        (proc / 'pressure' / 'cpu').write_text(
            'some avg10=1.00 avg60=12.50 avg300=7.25 total=1\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n',
            encoding='ascii')
        row = capacity.sample(self.now, proc=proc)
        self.assertEqual((row['cpu_some_avg60'], row['cpu_some_avg300'], row['mem_avail']), (12.5, 7.25, 2048))


if __name__ == '__main__':
    unittest.main()
