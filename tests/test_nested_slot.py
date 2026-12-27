"""A job that holds the CPU test slot and runs tests/run.sh below it must not wait for its own slot (12-11 03:33: the
clock-shift held it, each run.sh waited 300 s without AVALON_TEST_SLOT=held); holders are named in waiting messages."""
import _util  # replaces HOME first
import json, os, subprocess, sys, tempfile, textwrap, time, unittest
from unittest import mock

import test_select
import quest_runner as qr

ORCH = os.path.dirname(test_select.__file__)


class NestedSlot(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, HOME=self.home))
        self.enterContext(mock.patch.object(test_select, 'limit', return_value=1))
        self.wt = os.path.join(self.home, 'job')              # not a linked worktree: without the fix it would wait
        os.makedirs(os.path.join(self.wt, 'tests'))
        self.out = os.path.join(self.home, 'mode')
        with open(os.path.join(self.wt, 'tests', 'run.sh'), 'w') as f:
            f.write(f'echo "$AVALON_TEST_SLOT" > {self.out}\n')

    def holder(self, run_child):
        """A parent process (the clock-shift) takes the slot, then (optionally) runs the wrapper with the env flag off."""
        code = textwrap.dedent(f'''
            import os, subprocess, sys, time
            sys.path.insert(0, {ORCH!r})
            import test_select
            fd = test_select.take_free(1, 'clock-shift')
            assert fd is not None
            env = {{k: v for k, v in os.environ.items() if not k.startswith('AVALON_TEST_SLOT')}}
            env['AVALON_TEST_SLOT_WAIT'] = '300'
            if {run_child!r}:
                t = time.time()
                r = subprocess.run([sys.executable, test_select.__file__, 'run', {os.path.join(self.wt, 'tests', 'run.sh')!r}],
                                   env=env, timeout=60, capture_output=True, text=True)
                print(r.returncode, round(time.time() - t), r.stderr.strip().replace(chr(10), ' | '))
            else:
                print('ready', flush=True)
                sys.stdin.read()
        ''')
        env = {k: v for k, v in os.environ.items() if not k.startswith('AVALON_TEST_SLOT')}
        return subprocess.Popen([sys.executable, '-c', code], env=env, text=True, stdout=subprocess.PIPE,
                                stdin=subprocess.PIPE)

    def test_child_of_holder_runs_without_waiting(self):
        p = self.holder(True)
        out, _ = p.communicate(timeout=90)
        rc, took, err = out.strip().split(' ', 2)
        self.assertEqual(rc, '0', err)
        self.assertLess(int(took), 30, err)                    # 12-11: 300 s each
        self.assertIn('already held by a parent (clock-shift)', err)
        with open(self.out) as f:
            self.assertEqual(f.read().strip(), 'held')

    def test_unrelated_holder_is_not_held_and_is_named(self):
        p = self.holder(False)
        self.addCleanup(lambda: p.poll() is None and (p.kill(), p.wait()))
        self.assertEqual(p.stdout.readline().strip(), 'ready')
        self.assertIsNone(test_select.held_by_ancestor(1))     # this process is not below the holder
        self.assertRegex(test_select.slot_holders(1), r'^clock-shift \(since \d\d:\d\d\)$')
        said, t = [], [0]
        with mock.patch.object(test_select, 'can_narrow', return_value=True), \
                mock.patch.dict(os.environ, AVALON_TEST_LOOP='outer'), \
                mock.patch.object(test_select, 'narrow', return_value=['tests/x.py']):
            mode, _, fd = test_select.acquire([], '/x/wt-b', wait_s=10, now=lambda: t[0],
                                              sleep=lambda s: t.__setitem__(0, t[0] + s), say=said.append)
        self.assertEqual(mode, 'selected')
        self.assertIn('in use: clock-shift (since', said[0])
        p.stdin.close()
        p.wait()
        self.assertEqual(test_select.slot_holders(1), '')     # released with the holder

    def test_own_slot_still_queues_and_marker_names_purpose(self):
        fd = test_select.take_free(1, 'card q1 test')
        self.addCleanup(os.close, fd)
        self.assertIsNone(test_select.held_by_ancestor(1))     # the holder itself is not its own ancestor
        m = self.marker()
        self.assertEqual((m['pid'], m['purpose']), (os.getpid(), 'card q1 test'))
        self.assertEqual(test_select.used(1), 1)
        self.assertEqual(self.marker()['purpose'], 'card q1 test')   # counting does not rewrite it

    def marker(self):
        with open(test_select._marker(0)) as f:
            return json.load(f)

    def wait_msg(self, purpose):
        fd = test_select.take_free(1, purpose)
        self.addCleanup(os.close, fd)
        st = {'id': 'q2', 'step': 'test', 'round': 1}
        with mock.patch.object(qr.pipelines, 'steps_using', return_value=['test']), mock.patch.object(qr, 'save'), \
                mock.patch.object(qr.test_loops, 'step_take', return_value=(None, '')), \
                mock.patch.object(qr, '_act', side_effect=lambda st, a, msg, **k: msg):
            return qr._with_cpu(st, {'cpu_slots': 1}, time.time(), lambda slot: None)

    def test_scheduler_wait_message_names_holder(self):
        self.assertRegex(self.wait_msg('clock-shift'), r'^waiting for a CPU slot \(1/1 in use\); slot taken by clock-shift \(since \d\d:\d\d\)$')

    def test_card_holder_left_to_its_run_record(self):     # a card's own run.sh is already named 'held by wt-…'
        self.assertEqual(self.wait_msg('card q1 test'), 'waiting for a CPU slot (1/1 in use)')


if __name__ == '__main__':
    unittest.main()
