"""Tests a builder starts inside its build step run the inner loop (no CPU slot); a builder asking for more queues,
the rest wait and then run only the selected tests; the hourly check skips instead of running in parallel."""
import _util  # replaces HOME first
import os, subprocess, sys, tempfile, time, unittest
from unittest import mock

import checks
import test_select as cpu_slot
import test_loops
import quest_runner as qr

SEL = ['tests/test_a.py']
REAL_SELECTED = cpu_slot.selected
REAL_CAN_NARROW = cpu_slot.can_narrow
sys.path.insert(0, os.path.join(cpu_slot.REPO, 'skills', 'dispatch'))


class Builders(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, HOME=home))  # real child processes use this isolated queue too
        self.addCleanup(test_loops.drop)
        for p in (mock.patch.object(cpu_slot, 'limit', return_value=1),
                  mock.patch.object(cpu_slot, 'can_narrow', return_value=True),       # a builder's work copy
                  mock.patch.object(cpu_slot, 'selected', return_value=(SEL, None)),
                  mock.patch.object(test_loops, 'step_waiters', return_value=[])):     # other files' cards are not queued here
            p.start()
            self.addCleanup(p.stop)
        self.said = []

    def ask(self, args=(), wait_s=0, sleep=lambda s: None):
        mode, a, fd = cpu_slot.acquire(list(args), '/x/wt-b', wait_s=wait_s, sleep=sleep, say=self.said.append)
        fd is None or self.addCleanup(os.close, fd)
        return mode, a

    def test_two_builders_and_scheduler_one_full_suite(self):
        held = qr.cpu_take(1)                                   # the scheduler's test step got the slot first
        self.assertIsNotNone(held)
        self.assertEqual([self.ask(), self.ask()], [('selected', SEL)] * 2)     # builders run the inner loop
        os.close(held)
        runs = [self.ask(), self.ask()]                         # slot free: builders still never take it
        self.assertEqual(runs, [('selected', SEL)] * 2)
        self.assertEqual(sum(1 for m, a in runs if not a), 0)   # the only full suite is the scheduler's
        self.assertEqual(qr.cpu_used(1), 0)
        held = qr.cpu_take(1)                                   # the scheduler's next test step gets it at once
        self.assertIsNotNone(held)
        os.close(held)

    def test_waits_with_message_then_selected(self):
        held = cpu_slot.take(1)
        self.addCleanup(os.close, held)
        t = [0]
        with mock.patch.dict(os.environ, {'AVALON_TEST_LOOP': 'outer'}):     # a builder asking for more queues
            mode, a, _ = cpu_slot.acquire([], '/x', wait_s=12, now=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s),
                                          say=self.said.append)
        self.assertEqual((mode, a), ('selected', SEL))
        self.assertIn('test slot busy (1/1 in use', self.said[0])
        self.assertIn('queue position 1', self.said[0])
        self.assertIn('waiting up to 12 s', self.said[0])
        self.assertEqual(test_loops.other_waiters(), [])        # the ticket is gone once it stops waiting
        self.assertEqual(len(self.said), 2)                     # one wait message, one "running only ..."
        self.assertEqual(self.ask(['-k', 'vault']), ('selected', ['-k', 'vault'] + SEL))
        self.assertEqual(self.ask(['-v']), ('selected', ['-v'] + SEL))          # -v alone is not narrowing
        self.assertEqual(self.ask(['tests/test_b.py']), ('selected', ['tests/test_b.py']))

    def test_browser_tests_never_run_without_slot(self):
        held = cpu_slot.take(1)
        self.addCleanup(os.close, held)
        mode, a, _ = cpu_slot.acquire(['tests/test_parked_red.py'], cpu_slot.REPO, wait_s=0, say=self.said.append)
        self.assertEqual((mode, a), ('selected', [cpu_slot.QUICK]))
        self.assertIn('browser tests need the test slot', ' '.join(self.said))

    def test_browser_test_through_a_script(self):
        self.assertTrue(cpu_slot.is_browser('tests/test_record_demo.py'))    # -> skills/browser/record-demo -> .js
        self.assertFalse(cpu_slot.is_browser('tests/test_heal.py'))          # only names a script that names playwright
        self.assertFalse(cpu_slot.is_browser(cpu_slot.QUICK))

    def test_main_checkout_waits_for_full_suite(self):
        held = [cpu_slot.take(1)]
        t = [0]

        def sleep(s):                                           # the other suite ends after 20 min
            t[0] += s
            if t[0] >= 1200 and held[0] is not None:
                os.close(held[0])
                held[0] = None
        self.addCleanup(lambda: held[0] is None or os.close(held[0]))
        with mock.patch.object(cpu_slot, 'can_narrow', return_value=False):
            mode, a, fd = cpu_slot.acquire([], '/srv/main', wait_s=300, now=lambda: t[0], sleep=sleep, say=self.said.append)
        self.addCleanup(os.close, fd)
        self.assertEqual((mode, a), ('slot', []))               # deploy.sh gets the full suite, never the selection
        self.assertIn('main checkout', self.said[0])

    def test_can_narrow_only_in_linked_worktree(self):
        root = tempfile.mkdtemp()
        git = lambda *a: subprocess.run(['git', '-C', root, *a], check=True, capture_output=True)
        git('init', '-q', '-b', 'main')
        git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'x')
        git('worktree', 'add', '-q', '-b', 'b', os.path.join(root, 'wt-x'))
        self.assertTrue(REAL_CAN_NARROW(os.path.join(root, 'wt-x')))
        self.assertFalse(REAL_CAN_NARROW(root))
        self.assertFalse(REAL_CAN_NARROW('/nonexistent'))

    def test_record_visible_while_being_written(self):
        real = os.rename

        def rename(a, b, **kw):                                     # the load guard scans between create and rename
            self.assertEqual(cpu_slot.runs(), [])
            real(a, b, **kw)
        with mock.patch.object(cpu_slot.os, 'rename', rename):
            fd = cpu_slot.record('slot', '/x/wt-race', [])
        self.addCleanup(os.close, fd)
        self.assertEqual(cpu_slot.status(1)['runs'].get('wt-race'), 1)
        self.assertEqual(cpu_slot.status(1)['runs'].get('wt-race'), 1)

    def test_rebuild_of_old_branch_brings_in_slot(self):
        dispatch = _util.load('dispatch_mod', os.path.join(cpu_slot.REPO, 'skills', 'dispatch', 'dispatch'))
        root = tempfile.mkdtemp()
        git = lambda *a: subprocess.run(['git', '-C', root, *a], check=True, capture_output=True)
        commit = lambda m: git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qam', m)
        git('init', '-q', '-b', 'main')
        os.makedirs(os.path.join(root, 'tests'))
        with open(os.path.join(root, 'tests', 'run.sh'), 'w') as f:     # the old hook: takes the slot, runs the full suite
            f.write(f'[ "${{{dispatch.SLOT_HOOK}:-}}" ] || exec slot\n')
        git('add', '.')
        commit('old')
        git('worktree', 'add', '-q', '-b', 'avalon/wt-old', os.path.join(root, 'wt-old'))
        os.makedirs(os.path.join(root, 'orchestration'))
        open(os.path.join(root, dispatch.INNER_LOOP), 'w').close()      # main has the inner loop
        git('add', '.')
        commit('inner loop')
        note = dispatch.wt_slot_sync(root, os.path.join(root, 'wt-old'), 'wt-old')
        self.assertIn('main', note)
        self.assertTrue(os.path.isfile(os.path.join(root, 'wt-old', dispatch.INNER_LOOP)))
        self.assertIsNone(dispatch.wt_slot_sync(root, os.path.join(root, 'wt-old'), 'wt-old'))

    def test_unreachable_slot_never_full_suite(self):
        with mock.patch.object(cpu_slot, '_open', return_value=None):       # read-only, lock files not made yet
            self.assertEqual(self.ask(), ('selected', SEL))
            with mock.patch.dict(os.environ, {cpu_slot.ENV: 'selected'}):   # nested call stays narrow too
                self.assertEqual(self.ask(), ('selected', SEL))

    def test_selection_all_runs_changed_tests_and_quick(self):
        root = tempfile.mkdtemp()
        git = lambda *a: subprocess.run(['git', '-C', root, *a], check=True, capture_output=True)
        git('init', '-q', '-b', 'main')
        os.makedirs(os.path.join(root, 'tests'))
        for f in ('tests/_util.py', 'tests/test_a.py', cpu_slot.QUICK, 'lib.py', 'docs.md'):   # a work copy has QUICK
            open(os.path.join(root, f), 'w').close()
        git('add', '.')
        git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'x')
        git('checkout', '-qb', 'wt')
        git('rm', '-q', 'lib.py')                               # a deleted file -> ALL
        with open(os.path.join(root, 'tests/test_a.py'), 'w') as f:
            f.write('import unittest\n')
        files, note = REAL_SELECTED(root)
        self.assertEqual(files, sorted(['tests/test_a.py', cpu_slot.QUICK]))
        self.assertIn('full suite', note)
        with open(os.path.join(root, 'docs.md'), 'w') as f:     # docs only (after reverting code): the quick test
            f.write('x\n')
        git('checkout', '-q', 'main', '--', 'tests', 'lib.py')
        self.assertEqual(REAL_SELECTED(root), ([cpu_slot.QUICK], None))
        self.assertTrue(os.path.isfile(os.path.join(cpu_slot.REPO, cpu_slot.QUICK)))

    def test_sandbox_can_lock_and_record(self):
        import claude_sandbox
        home = tempfile.mkdtemp()
        slots = os.path.join(os.path.realpath(home), '.cache/avalon-cpu-slots')
        with mock.patch.dict(os.environ, {'HOME': home}):
            cpu_slot.prepare(1)                                 # the scheduler does this before launching a build
        self.assertTrue(os.path.isfile(os.path.join(slots, 'slot-0.lock')))
        os.makedirs(os.path.join(home, 'wt'))
        args = claude_sandbox.bwrap_args(os.path.join(home, 'wt'), home, 'bwrap')
        self.assertIn(['--bind', slots, slots], [args[i:i + 3] for i in range(len(args))])
        fd = cpu_slot.record('slot', '/x/wt-r', [])
        self.assertIsNotNone(fd)
        self.addCleanup(os.close, fd)
        self.assertEqual(cpu_slot.status(1)['runs'].get('wt-r'), 1)

    def test_held_env_passes_through(self):
        with mock.patch.dict(os.environ, {cpu_slot.ENV: 'held'}):
            self.assertEqual(self.ask(), ('held', []))

    def test_real_run_holds_slot_and_is_counted(self):
        wt = os.path.join(tempfile.mkdtemp(), 'wt-abc')
        os.makedirs(os.path.join(wt, 'tests'))
        with open(os.path.join(wt, 'tests', 'run.sh'), 'w') as f:
            f.write('exec sleep 30\n')                    # no child left holding the slot after the kill
        p = subprocess.Popen([sys.executable, cpu_slot.__file__, 'run', os.path.join(wt, 'tests', 'run.sh')],
                             start_new_session=True)
        self.addCleanup(lambda: p.poll() is None and (p.kill(), p.wait()))
        for _ in range(100):
            if cpu_slot.status(1)['runs']:
                break
            time.sleep(0.05)
        self.assertEqual(cpu_slot.status(1), {'limit': 1, 'used': 1, 'runs': {'wt-abc': 1}})
        p.kill()
        p.wait()
        self.assertEqual(cpu_slot.status(1), {'limit': 1, 'used': 0, 'runs': {}})

    def test_hourly_check_skips_when_busy(self):
        held = cpu_slot.take(1)
        self.addCleanup(os.close, held)
        with mock.patch.dict(os.environ), mock.patch.object(checks, 'run') as run:
            os.environ.pop('AVALON_TESTS_RUNNING', None)
            ok, detail = checks.c_tests()
        run.assert_not_called()
        self.assertIsNone(ok)
        self.assertIn('test slot busy', detail)


class FailureSummary(unittest.TestCase):
    def test_timeout_names_hung_test(self):
        log = ('....Timeout (0:07:40)!\nThread 0x1 (most recent call first):\n'
               '  File "/usr/lib/python3/subprocess.py", line 1, in communicate\n'
               '  File "/c/tests/test_test_select.py", line 88 in test_select_from_stdin\n'
               '  File "/usr/lib/python3/unittest/case.py", line 9 in run\nOK\n')
        self.assertEqual(qr.check_failure(124, log), 'timed out in test_test_select.test_select_from_stdin')

    def test_fail_lines_not_last_line(self):
        log = 'F.\nFAIL: test_x (test_a.T.test_x)\n----\nRan 2 tests\n\nFAILED (failures=1)\nOK\n'
        self.assertEqual(qr.check_failure(1, log), 'failed (1): test_a.T.test_x')
        self.assertEqual(qr.check_failure(1, 'all good\nOK\n'), 'failed (1): no FAIL/ERROR lines in the output')


if __name__ == '__main__':
    unittest.main()
