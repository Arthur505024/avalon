"""How long the full suite takes, and the warning about it (orchestration/test_duration.py): a fake temporary logs folder, no real state."""
import _util  # replaces HOME first
import json, os, shutil, tempfile, time, unittest
from unittest import mock

import checks
import quest_runner as qr
import test_duration as td
import test_loops as td_loops

NOW = 1_800_000_000


class TestTestDuration(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix='td-test-')
        self.addCleanup(shutil.rmtree, self.d, True)
        self.logs = os.path.join(self.d, 'logs')
        os.makedirs(self.logs)
        self.run_sh = os.path.join(self.d, 'run.sh')
        with open(self.run_sh, 'w') as f:
            f.write('HOME="$T" timeout 300 python3 -m unittest discover\n')
        self.n = 0

    def add(self, dur, step='test', age=3600, log=None):
        self.n += 1
        start = NOW - age
        p = os.path.join(self.logs, f'q{self.n}.{step}.r1.{start}.log.rc')
        open(p, 'w').close()
        os.utime(p, (start + dur, start + dur))
        if log is not None:
            with open(p[:-len('.rc')], 'w') as f:
                f.write(log)

    def check(self, **kw):
        return td.check(self.logs, kw.get('run_sh', self.run_sh), _util.fixture_config(), NOW)

    def test_median_and_p90(self):
        for i, x in enumerate([100, 110, 120, 130, 140, 150, 160, 170, 180, 190]):
            self.add(x, 'verify' if i % 2 else 'test')
        s = td.summary(self.logs, NOW)
        self.assertEqual(s['7d'], {'n': 10, 'median': 145.0, 'p90': 181.0, 'max': 190.0})
        self.assertEqual(s['1d']['n'], 10)

    def test_window_and_unreasonable_excluded(self):
        self.add(100)
        self.add(120, age=3 * 86400)          # within 7 days, older than 1 day
        self.add(90, age=10 * 86400)          # older than 7 days
        self.add(5000)                        # more than 3600 seconds
        self.add(-30)                         # negative
        open(os.path.join(self.logs, 'q9.deploy.r1.123.log.rc'), 'w').close()   # neither test nor verify
        s = td.summary(self.logs, NOW)
        self.assertEqual((s['1d']['n'], s['7d']['n'], s['7d']['max']), (1, 2, 120.0))

    def test_results_written_on_the_spot_are_not_runs(self):
        """A GitHub result or a same-tree skip writes its log and .rc at once: counted as 0 s runs, they would pull the limit
        of the check on main down to its 600 s floor, below what the suite takes."""
        for _ in range(3):
            self.add(650)
        for _ in range(40):
            self.add(1), self.add(2, 'verify')
        self.assertEqual(td.auto_limit('core', self.logs, NOW), 1980)
        self.assertEqual(td.summary(self.logs, NOW)['7d'], {'n': 3, 'median': 650.0, 'p90': 650.0, 'max': 650.0})

    def test_a_slow_poll_does_not_make_a_github_result_a_run(self):
        """The runner stamps a GitHub result with the start of its tick, so slow polls make it look 5 s or longer. With only such
        results (a public install) the limit is the fallback of run.sh, not the 600 s floor."""
        for text in ('OK\n', 'FAIL: test_a (test_x.A)\n', 'ERROR: ci (runner)\n', td_loops.SAME_TREE + ' abc; full suite not rerun\n'):
            self.add(40, log=text), self.add(1, log=text)
        self.assertIsNone(td.auto_limit('core', self.logs, NOW))
        limit, source = td.resolve(None, {'test_timeout_s': 'auto'}, self.logs, NOW)
        self.assertGreaterEqual(limit, 900)
        self.assertEqual(source, 'fallback')
        self.add(650, log='....F..\n=====\nFAIL: test_a (test_x.A)\n')
        self.assertEqual(td.auto_limit('core', self.logs, NOW), 1980)

    def test_p90_210_fails_with_numbers(self):
        for _ in range(6):
            self.add(210)
        ok, detail = self.check()
        self.assertFalse(ok)
        for x in ('p90 210 s', 'median 210 s', 'limit 300 s', '6 runs'):
            self.assertIn(x, detail)

    def test_p90_150_passes(self):
        for _ in range(6):
            self.add(150)
        ok, detail = self.check()
        self.assertTrue(ok)
        self.assertIn('p90 150 s', detail)

    def test_few_samples_pass_with_note(self):
        for _ in range(3):
            self.add(290)
        ok, detail = self.check()
        self.assertTrue(ok)
        self.assertIn('not enough data: 3', detail)

    def test_limit_fallback(self):
        self.assertEqual(td.limit(self.run_sh), 300)
        with open(self.run_sh, 'w') as f:
            f.write('python3 -m unittest\n')
        self.assertEqual(td.limit(self.run_sh), 300)
        self.assertEqual(td.limit(os.path.join(self.d, 'missing.sh')), 300)
        self.assertEqual(td.limit(td.RUN_SH), 900)   # the real run.sh can be read

    def test_ratio_from_config(self):
        self.assertEqual(td.warn_ratio(_util.fixture_config()), 0.67)
        cfg = os.path.join(self.d, 'cfg.json')
        with open(cfg, 'w') as f:
            json.dump({'test_duration': {'warn_ratio': 0.5}}, f)
        self.assertEqual(td.warn_ratio(cfg), 0.5)
        for _ in range(6):
            self.add(160)
        self.assertFalse(td.check(self.logs, self.run_sh, cfg, NOW)[0])
        self.assertEqual(td.warn_ratio(os.path.join(self.d, 'none.json')), 0.67)

    def test_registered_in_checks(self):
        self.assertIn(('test_duration', 'Tests finish well under the time limit', checks.c_test_duration), checks.CHECKS)
        ok, detail = checks.c_test_duration()   # no records under the temporary HOME
        self.assertTrue(ok)
        self.assertIn('not enough data: 0', detail)


class TestDeploySuiteGetsTheProjectLimit(unittest.TestCase):
    def test_deploy_step_and_site_restart_of_the_default_project(self):
        for qid in ('q1', 'site-restart'):                       # neither names a project or a target branch
            st, seen = {'id': qid, 'step': 'deploy', 'round': 0, 'deploy_phase': 'tests'}, {}
            with mock.patch.object(qr, 'Popen', side_effect=lambda *a, **k: seen.update(k) or mock.Mock(pid=1)), \
                    mock.patch.object(qr, '_proj', return_value={'test': 'tests/run.sh', 'test_timeout_s': 1800}):
                qr.launch(st, ['true'], now=NOW)
            self.assertEqual((seen['env']['AVALON_TEST_TIMEOUT_S'], qr._test_poll_s(st)), ('1800', 1800), qid)


if __name__ == '__main__':
    unittest.main()
