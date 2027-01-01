"""estimate.py: what the quota estimate costs, and which jobs it may score."""
import _util  # noqa: F401  replaces HOME first
import os, tempfile, unittest
from unittest import mock

import estimate


class EstimateCost(unittest.TestCase):
    def test_a_job_seen_only_in_part_is_not_scored(self):
        prof = {'per_hour': {k: [0.0] * 24 for k in ('weekday', 'weekend')}}
        seen = lambda *parts: [{'jobs': {'a': p}, 'y': 3.0, 't0': 0, 't1': 3600} for p in parts]
        self.assertIsNone(estimate.implied_cost('a', seen(50.0), prof, 100.0))
        self.assertIsNone(estimate.implied_cost('a', seen(50.0, 29.0), prof, 100.0))      # many intervals do not help, only units
        self.assertEqual(estimate.implied_cost('a', seen(50.0, 30.0), prof, 100.0), 6.0)

    def test_a_log_is_rewritten_only_when_rows_are_dropped(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(estimate, 'STATE', d):
            p = f'{d}/x.jsonl'
            estimate.append(p, [{'ts': 1000 + i, 'pad': 'x' * 50} for i in range(20)])
            before = os.stat(p).st_ino
            estimate.rotate(p, 100, 30, now=2000)
            self.assertEqual((os.stat(p).st_ino, os.path.exists(f'{d}/archive')), (before, False))
            estimate.rotate(p, 100, 30, now=1010 + 30 * 86400)
            self.assertEqual([r['ts'] for r in estimate.read_jsonl(p)], list(range(1010, 1020)))
            self.assertEqual(len(estimate.read_jsonl(f'{d}/archive/x.jsonl.gz', lambda f: estimate.gzip.open(f, 'rt'))), 10)

    def test_predictions_are_kept_15_days(self):
        now = 10 ** 9
        with tempfile.TemporaryDirectory() as d, mock.patch.multiple(
                estimate, STATE=d, PREDS=f'{d}/preds.jsonl', HISTORY=f'{d}/history.jsonl', OUT=f'{d}/out.json'):
            estimate.append(estimate.PREDS, [{'ts': now - days * 86400} for days in (16, 14)])
            estimate.estimate(now=now, pol={'estimate': {'preds_max_bytes': 1}})
            self.assertEqual([r['ts'] for r in estimate.read_jsonl(estimate.PREDS)], [now - 14 * 86400])

    def test_only_overlapping_jobs_are_looked_at(self):
        """Every job is read once to find its reading pairs, and only jobs that overlap a pair are compared with it."""
        looked = []

        class Job(dict):
            def __getitem__(self, k):
                if k == 'end':
                    looked.append(self.get('id'))
                return dict.__getitem__(self, k)

        def job(i, start, end):
            return Job(id=i, start=start, end=end, units=1e5, units_legacy=1e5, tokens=1e5, split=True)
        jobs = [job('long', 0, 5000), job('point', 7200, 7200), *(job(f'j{n}', n * 3600, n * 3600 + 600) for n in range(40))]
        rd = [{'ts': 3600 * n, 'window': 'week', 'used': n, 'resets_at': 10 ** 6} for n in range(5)]
        got = estimate.intervals(rd, jobs, estimate.cfg({}))
        self.assertEqual([sorted(o['jobs']) for o in got], [['j0', 'long'], ['j1', 'long', 'point'], ['j2'], ['j3']])
        self.assertAlmostEqual(got[0]['jobs']['long'], 1e5 * 3600 / 5000)
        self.assertEqual({i: looked.count(i) for i in looked}, {j.get('id'): 1 for j in jobs})

    def test_a_job_that_ended_just_before_a_pair_is_not_compared(self):
        """Also not when a much longer job is in the list."""
        def job(i, start, end):
            return dict(id=i, start=start, end=end, units=1e5, units_legacy=1e5, tokens=1e5, split=True)
        t0, t1 = 10000, 10600
        jobs = [job('long', 0, 10100), job('before', 9000, t0 - 244), job('touches', 9000, t0), job('point-t0', t0, t0),
                job('in', 10100, 10200), job('point-t1', t1, t1), job('after', t1, t1 + 60)]
        rd = [{'ts': t, 'window': '5h', 'used': u, 'resets_at': 10 ** 6} for t, u in ((t0, 1), (t1, 2))]
        with mock.patch.object(estimate, 'overlap', wraps=estimate.overlap) as ov:
            got = estimate.intervals(rd, jobs, estimate.cfg({}))
        self.assertEqual([list(o['jobs']) for o in got], [['long', 'in', 'point-t1']])
        self.assertEqual([c.args for c in ov.call_args_list], [(t0, t1, 0, 10100), (t0, t1, 10100, 10200)])


if __name__ == '__main__':
    unittest.main()
