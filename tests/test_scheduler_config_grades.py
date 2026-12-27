"""Every grade needs a value in timeouts_min: a missing `heavy` falls back to 15 minutes, and heavy builds then hit that limit again and again."""
import _util  # noqa: F401
import contextlib, io, json, os, tempfile, time, unittest
from unittest import mock

import paths, quest_runner as qr, scheduler, scheduler_config

OLD = _util.fixture_config('scheduler.json', load=True)        # frozen settings without `heavy`
FIXED = dict(OLD, timeouts_min=dict(OLD['timeouts_min'], heavy=45))     # the corrected settings


class Grades(unittest.TestCase):
    def test_fixed_config_passes_and_cli_flags_the_old_one(self):
        self.assertEqual(scheduler_config.problems(FIXED), [])     # the scheduler checks the live settings itself every round (advance_all)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(scheduler_config.main([_util.fixture_config('scheduler.json')]), 1)
        self.assertIn("'heavy'", out.getvalue())

    def test_inverted_order_is_rejected_and_no_args_writes_nothing(self):
        cfg = dict(FIXED, timeouts_min=dict(FIXED['timeouts_min'], dev=30, heavy=45, long=40))
        self.assertIn("timeouts_min['long'] = 40 is below heavy (45)", scheduler_config.problems(cfg))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(paths, 'STATE', d):
            here = os.path.join(d, 'orch')
            os.makedirs(here)
            with open(os.path.join(here, 'scheduler.json'), 'w') as f:
                json.dump(cfg, f)
            with mock.patch.object(scheduler, 'HERE', here), contextlib.redirect_stdout(io.StringIO()):
                rc = scheduler_config.main([])
            self.assertEqual(rc, 1)
            self.assertFalse(any(n.startswith('config-warning') for n in os.listdir(d)))

    def test_missing_heavy_is_reported_and_falls_back_above_dev(self):
        probs = qr.timeout_problems(OLD)
        self.assertEqual(probs, ["timeouts_min has no entry for grade 'heavy'"])
        self.assertGreater(qr._build_limit({'grade': 'heavy'}, OLD), qr._build_limit({'grade': 'dev'}, OLD))
        bare = {'timeouts_min': {'dev': 30}}
        for g in ('heavy', 'long'):                                # no higher grade to borrow from: not below dev
            self.assertGreaterEqual(qr._build_limit({'grade': g}, bare), 1800)

    def test_missing_heavy_with_long_below_dev_still_gets_dev(self):
        cfg = {'timeouts_min': {'simple': 15, 'dev': 30, 'long': 20}}
        self.assertEqual(qr._build_limit({'grade': 'heavy'}, cfg), 1800)
        self.assertEqual(qr._build_limit({'grade': 'long'}, cfg), 1800)
        self.assertIn("no entry for grade 'heavy'", '\n'.join(qr.timeout_problems(cfg)))

    def test_bad_values_and_plan_grades(self):
        cfg = {'timeouts_min': {'simple': 15, 'dev': 30, 'heavy': 20, 'long': 'x', 'heavy_plan': 30, 'dev_plan': 0}}
        probs = '\n'.join(qr.timeout_problems(cfg))
        for part in ("'heavy'] = 20 is below dev", "'long'] must be a positive", "'dev_plan'] must be a positive"):
            self.assertIn(part, probs)
        self.assertIn("no entry for grade 'heavy_plan'", '\n'.join(qr.timeout_problems({'timeouts_min': {}})))

    def test_scheduler_warns_once_per_change(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(paths, 'STATE', d):
            log = os.path.join(d, 'scheduler-actions.jsonl')
            def rows():
                with open(log) as f:
                    return [json.loads(x) for x in f]
            qr.advance_all({}, OLD, now=1_800_000_000)
            qr.advance_all({}, OLD, now=1_800_000_060)
            self.assertEqual([(r['action'], 'heavy' in r['reason']) for r in rows()], [('config-warning', True)])
            qr.config_warnings(FIXED)                              # fixed: the mark is cleared and nothing more is recorded
            self.assertFalse(os.path.exists(os.path.join(d, 'config-warning.txt')))
            self.assertEqual(len(rows()), 1)


class LoadTime(unittest.TestCase):
    """Check the settings when they are loaded, not only when a card moves."""

    def _load(self, d, cfg, load=scheduler.load_config):
        p = os.path.join(d, 'scheduler.json')
        with open(p, 'w') as f:
            json.dump(cfg, f)
        return load(p, check=True)

    def _rows(self, d):
        log = os.path.join(d, 'scheduler-actions.jsonl')
        if not os.path.exists(log):
            return []
        with open(log) as f:
            return [json.loads(x) for x in f]

    def test_missing_heavy_logged_once_at_load(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(paths, 'STATE', d):
            self.assertEqual(self._load(d, OLD), OLD)
            self._load(d, OLD)
            rows = self._rows(d)
            self.assertEqual([r['action'] for r in rows], ['config-warning'])
            self.assertIn("'heavy'", rows[0]['reason'])
            self.assertEqual(scheduler.LAST_CONFIG_PROBLEMS, ["timeouts_min has no entry for grade 'heavy'"])

    def test_long_shorter_than_dev_reported_at_load(self):
        cfg = dict(FIXED, timeouts_min=dict(FIXED['timeouts_min'], dev=30, long=20))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(paths, 'STATE', d):
            self._load(d, cfg)
            self.assertIn("'long'] = 20 is below dev (30)", '\n'.join(scheduler.LAST_CONFIG_PROBLEMS))
            self.assertEqual(len(self._rows(d)), 1)

    def test_long_shorter_than_heavy_reported_at_load_once_with_advance_all(self):
        cfg = dict(FIXED, timeouts_min=dict(FIXED['timeouts_min'], dev=30, heavy=45, long=40))
        self.assertEqual(qr._build_limit({'grade': 'long'}, cfg), 45 * 60)     # raised to heavy at run time: loading must say so
        with tempfile.TemporaryDirectory() as d, mock.patch.object(paths, 'STATE', d):
            self._load(d, cfg)
            self.assertEqual(scheduler.LAST_CONFIG_PROBLEMS, ["timeouts_min['long'] = 40 is below heavy (45)"])
            qr.advance_all({}, cfg, now=1_800_000_000)                 # cards that move in the same round add no second record and overwrite nothing
            self._load(d, cfg)
            rows = self._rows(d)
            self.assertEqual([r['action'] for r in rows], ['config-warning'])
            self.assertIn("'long'] = 40 is below heavy", rows[0]['reason'])
            self._load(d, FIXED)                                       # fixed: both marks are cleared
            self.assertFalse(any(n.startswith('config-warning') and n.endswith('.txt') for n in os.listdir(d)))

    def test_concurrent_first_loads_log_once(self):
        import threading
        orig, gate = os.path.exists, threading.Barrier(2)
        def slow_exists(p):                                           # widen the gap between reading and writing the mark
            r = orig(p)
            if p.endswith('config-warning.txt'):
                time.sleep(0.2)
            return r
        with tempfile.TemporaryDirectory() as d, mock.patch.object(paths, 'STATE', d), \
                mock.patch.object(os.path, 'exists', side_effect=slow_exists):
            p = os.path.join(d, 'scheduler.json')
            with open(p, 'w') as f:
                json.dump(OLD, f)
            def run():
                gate.wait()
                scheduler.load_config(p, check=True)
            ts = [threading.Thread(target=run) for _ in range(2)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            self.assertEqual([r['action'] for r in self._rows(d)], ['config-warning'])

    def test_good_config_and_fixture_reads_stay_quiet(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(paths, 'STATE', d):
            self._load(d, FIXED)
            self.assertEqual(scheduler.LAST_CONFIG_PROBLEMS, [])
            scheduler.load_config(_util.fixture_config('scheduler.json'))     # an explicit path is not checked (tests and tools read frozen files)
            self.assertEqual(self._rows(d), [])

    def test_shadow_status_lists_problems(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(paths, 'STATE', d), \
                mock.patch.object(scheduler, 'build_snapshot', return_value={'now': 1_800_000_000, 'psi_cpu': 0, 'unmerged_count': 0}), \
                mock.patch.object(scheduler, 'drain_text', return_value=''), \
                mock.patch.object(scheduler, 'decide', return_value={'action': 'idle', 'quest_id': None, 'reason': '', 'skipped': []}), \
                mock.patch.object(scheduler, 'load_config', side_effect=lambda: self._load(d, OLD)), \
                contextlib.redirect_stdout(io.StringIO()):
            row = scheduler.tick_shadow(os.path.join(d, 'shadow.jsonl'))
        self.assertEqual(row['config_warnings'], ["timeouts_min has no entry for grade 'heavy'"])


if __name__ == '__main__':
    unittest.main()
