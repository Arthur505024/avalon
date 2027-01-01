"""The hourly unit-test check: time enough for the real suite, no second run of a tree that already passed."""
import _util
import os, re, shutil, subprocess, time, unittest
from unittest import mock

import checks, cpu_queue, test_duration, test_loops, test_select

NOW = 1_800_000_000


class Suite(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.enterContext(mock.patch('time.time', return_value=NOW))
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop('AVALON_TESTS_RUNNING', None)
        for sub in ('claims', 'queue'):
            shutil.rmtree(os.path.join(test_select.slot_dir(), sub), ignore_errors=True)
        self.addCleanup(lambda: [shutil.rmtree(os.path.join(test_select.slot_dir(), s), ignore_errors=True) for s in ('claims', 'queue')])
        self.take = self.enterContext(mock.patch.object(test_select, 'take', side_effect=lambda *a, **k: os.open(os.devnull, os.O_RDONLY)))
        self.enterContext(mock.patch.object(test_loops, 'checkout_tree', return_value='t' * 40))
        self.enterContext(mock.patch.object(test_loops, 'rev', return_value='c' * 40))
        self.last = self.enterContext(mock.patch.object(test_loops, 'last_pass', return_value=None))
        self.saved = self.enterContext(mock.patch.object(test_loops, '_save_pass'))

    def suite(self, seconds, rc=0):
        """A suite that needs `seconds`: the same rule as subprocess.run, without waiting."""
        def run(args, timeout=30, **kw):
            self.calls.append((args, timeout, kw.get('env') or {}))
            if seconds > timeout:
                raise subprocess.TimeoutExpired(args, timeout)
            err = f'Ran 3823 tests in {seconds}.0s' + chr(10) * 2 + ('OK' if rc == 0 else 'FAILED (failures=1)')
            return subprocess.CompletedProcess(args, rc, '', err)
        return mock.patch.object(checks, 'run', run)

    def test_a_suite_as_long_as_today_gets_a_result(self):
        with self.suite(560):
            self.assertEqual(checks.c_tests(), (True, '3823 / 3823 passed in 560 s'))
        self.assertEqual(self.calls[0][2].get(test_duration.ENV), str(test_duration.limit()))
        self.saved.assert_called_once()
        with self.suite(560, rc=1):
            ok, detail = checks.c_tests()
        self.assertFalse(ok)
        self.assertIn('3822 / 3823', detail)
        self.saved.assert_called_once()

    def test_a_tree_that_passed_is_not_run_again(self):
        at = NOW - 600
        self.last.return_value = ('t' * 40, 'abc123def456', at)
        with self.suite(560):
            ok, detail = checks.c_tests()
        self.assertEqual((ok, self.calls), (True, []))
        self.take.assert_not_called()
        self.assertIn('already passed', detail)
        self.assertIn(time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(at)), detail)

    def test_waits_for_quests_needing_the_slot_and_says_no_result_not_failed(self):
        cpu_queue.claim(None, 'q-wait', 'test', 'P1', None, now=NOW)
        with self.suite(10):
            ok, detail = checks.c_tests()
        self.assertEqual((ok, self.calls), (None, []))
        self.take.assert_not_called()
        self.assertIn('no result', detail)
        self.assertNotIn('fail', detail.lower())
        cpu_queue.drop('q-wait')
        with mock.patch.object(test_select, 'take', return_value=None), self.suite(10):
            ok, detail = checks.c_tests()
        self.assertEqual((ok, self.calls), (None, []))
        self.assertIn('test slot busy', detail)
        self.assertIn('no result', detail)
        self.assertNotIn('fail', detail.lower())

    def test_no_result_says_so(self):
        with self.suite(99999):
            ok, detail = checks.c_tests()
        self.assertIsNone(ok)
        self.assertIn('no result', detail)
        self.assertNotIn('fail', detail.lower())
        for out in (subprocess.CompletedProcess([], 124, '', 'Ran 10 tests in 900.0s\n\nOK\nTimeout: test limit 900 s used up'),
                    subprocess.CompletedProcess([], 2, '', 'failed to launch runner')):
            with mock.patch.object(checks, 'run', return_value=out):
                ok, detail = checks.c_tests()
            self.assertIsNone(ok)
            self.assertIn('no result', detail)
            self.assertNotIn('fail', detail.lower())

    @_util.skipUnless('host/systemd-user/avalon-checks.service')
    def test_the_timer_allows_the_whole_check(self):
        with open(os.path.join(_util.CORE, 'host', 'systemd-user', 'avalon-checks.service')) as f:
            allowed = int(re.search(r'TimeoutStartSec=(\d+)', f.read())[1])
        self.assertGreater(allowed, test_duration.limit() + 60 + 150 + 60)      # suite, quota read, browser patrol


if __name__ == '__main__':
    unittest.main()
