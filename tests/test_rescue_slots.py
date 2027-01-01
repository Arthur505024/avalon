"""Stopping a job (quest_runner.stop) also ends test processes that left its process group. Real processes, only sleep."""
import _util  # noqa: F401  replaces HOME first
import os, signal, subprocess, tempfile, time, unittest
from unittest import mock

import quest_runner


class StopKillsTests(unittest.TestCase):
    def test_stop_also_ends_the_detached_test_group(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_STATE': tmp}))
        pidf = os.path.join(tmp, 'inner.pid')
        # as in the test step: the outer bash opens a new session, and GNU timeout then opens its own process group, where the suite runs
        sh = f'timeout 60 bash -c \'echo $$ > {pidf}; exec sleep 60\'; echo done'
        p = subprocess.Popen(['bash', '-c', sh], start_new_session=True)
        for _ in range(100):
            if os.path.exists(pidf) and open(pidf).read().strip():
                break
            time.sleep(0.05)
        inner = int(open(pidf).read())
        self.assertNotEqual(os.getpgid(inner), p.pid)                   # precondition: the suite is not in the job's process group
        self.assertTrue(quest_runner.stop(p.pid, wait_s=10))
        p.wait(5)
        for _ in range(100):
            if not quest_runner._alive(inner) or open(f'/proc/{inner}/stat').read().rsplit(')', 1)[1].split()[0] == 'Z':
                break
            time.sleep(0.05)
        alive = quest_runner._alive(inner) and open(f'/proc/{inner}/stat').read().rsplit(')', 1)[1].split()[0] != 'Z'
        self.assertFalse(alive, 'test process kept running after stop')


    def test_stop_catches_a_group_made_right_after_the_scan(self):
        # a race: timeout opens its own group only after the processes were listed; stop must not return True while the suite still runs
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_STATE': tmp}))
        go, pidf = os.path.join(tmp, 'go'), os.path.join(tmp, 'late.pid')
        child = ("import os, time\n"
                 f"while not os.path.exists({go!r}): time.sleep(0.01)\n"
                 f"os.setpgid(0, 0); open({pidf!r}, 'w').write(str(os.getpid())); time.sleep(60)\n")
        p = subprocess.Popen(['bash', '-c', f'python3 -c "$0"; echo done', child], start_new_session=True)
        time.sleep(0.3)
        real = quest_runner._detached_groups

        def scan_then_race(*a, **kw):
            out = real(*a, **kw)
            if not os.path.exists(go):
                open(go, 'w').close()
                time.sleep(0.5)                                         # let the child open its own group after the scan
            return out
        with mock.patch.object(quest_runner, '_detached_groups', side_effect=scan_then_race):
            self.assertTrue(quest_runner.stop(p.pid, wait_s=10))
        p.wait(5)
        time.sleep(0.3)
        if os.path.exists(pidf):
            late = int(open(pidf).read())
            alive = quest_runner._alive(late) and open(f'/proc/{late}/stat').read().rsplit(')', 1)[1].split()[0] != 'Z'
            if alive:
                os.kill(late, 9)
            self.assertFalse(alive, 'group made after the scan kept running after stop')

    def _state(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_STATE': tmp}))

    def _late_group(self, scans_before):
        """Start a job group and one more real group that the first `scans_before` scans cannot see, as if setpgid ran between those scans."""
        self._state()
        run = subprocess.Popen(['sleep', '60'], start_new_session=True)
        late = subprocess.Popen(['sleep', '60'], start_new_session=True)
        self.addCleanup(lambda: [q.kill() or q.wait() for q in (run, late) if q.poll() is None])
        real, calls = quest_runner._detached_groups, []

        def scan(pid, known=()):
            calls.append(pid)
            out = real(pid, known)
            return out if len(calls) <= scans_before else sorted(set(out) | {late.pid})
        self.enterContext(mock.patch.object(quest_runner, '_detached_groups', side_effect=scan))
        return run, late

    def test_one_empty_scan_is_not_enough_before_killing(self):
        # the first scan finds nothing, the second finds the group: one empty scan is not enough to stop looking
        run, late = self._late_group(scans_before=1)
        self.assertTrue(quest_runner.stop(run.pid, wait_s=10))
        self.assertIsNotNone(late.wait(5))                              # it was ended, not left running

    def test_group_appearing_after_freeze_is_still_ended(self):
        # two empty scans while freezing, and the group appears only during the wait: it must still be ended, and True means nothing is left
        run, late = self._late_group(scans_before=2)
        self.assertTrue(quest_runner.stop(run.pid, wait_s=10))
        self.assertIsNotNone(late.wait(5))

    def test_false_while_a_late_group_remains(self):
        self._state()
        run = subprocess.Popen(['sleep', '60'], start_new_session=True)
        late = subprocess.Popen(['sleep', '60'], start_new_session=True,
                                preexec_fn=lambda: signal.signal(signal.SIGTERM, signal.SIG_IGN))
        self.addCleanup(lambda: [q.kill() or q.wait() for q in (run, late) if q.poll() is None])
        real, calls = quest_runner._detached_groups, []

        def scan(pid, known=()):
            calls.append(pid)
            return sorted(set(real(pid, known)) | ({late.pid} if len(calls) > 2 else set()))
        self.enterContext(mock.patch.object(quest_runner, '_detached_groups', side_effect=scan))
        self.assertFalse(quest_runner.stop(run.pid, wait_s=0.5))         # a group that ignores SIGTERM is still there: do not report success
        self.assertIsNone(late.poll())


    def _until(self, cond, limit=10):
        end = time.monotonic() + limit
        while not cond():
            self.assertLess(time.monotonic(), end, 'state not reached')
            time.sleep(0.02)                                        # poll the state; do not rely on sleep times

    def _running(self, pid):
        try:
            return open(f'/proc/{pid}/stat').read().rsplit(')', 1)[1].split()[0] != 'Z'
        except OSError:
            return False

    def _timeout_run(self, inner_py):
        """Outer bash in a new session, inner_py under the real GNU timeout (own group); returns (outer process, inner pid)."""
        self._state()
        pidf = os.path.join(os.environ['AVALON_STATE'], 'inner.pid')
        py = f"import os, signal, time\n{inner_py}\nopen({pidf!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n"
        run = subprocess.Popen(['bash', '-c', 'timeout 60 python3 -c "$0"; echo done', py], start_new_session=True)
        read = lambda: open(pidf).read().strip() if os.path.exists(pidf) else ''  # noqa: E731
        self._until(read)
        inner = int(read())
        self.addCleanup(lambda: self._running(inner) and os.killpg(os.getpgid(inner), signal.SIGKILL))
        self.addCleanup(lambda: run.poll() is None and (run.kill() or run.wait()))
        self.assertNotEqual(os.getpgid(inner), run.pid)                 # precondition: the suite is in the group opened by timeout
        return run, inner

    def test_group_orphaned_after_outer_exits_is_still_ended(self):
        # Both scans miss the group and the outer process exits: init adopts timeout, but it is in the same session and must still be ended.
        run, inner = self._timeout_run('')
        real, kill, sent = quest_runner._detached_groups, os.killpg, []
        self.enterContext(mock.patch.object(os, 'killpg', side_effect=lambda g, s: (sent.append(s), kill(g, s))))

        def scan(pid, known=()):
            if signal.SIGCONT not in sent:      # still freezing: the number of scans depends on how fast the kernel stops the group
                return []
            run.wait(10)                                                # the outer process is gone, so the scan starts with the parent links broken
            return real(pid, known)
        self.enterContext(mock.patch.object(quest_runner, '_detached_groups', side_effect=scan))
        self.assertTrue(quest_runner.stop(run.pid, wait_s=10))
        self.assertFalse(self._running(inner), 'orphaned test process kept running after stop')

    def test_retry_after_outer_exit_still_sees_the_test_group(self):
        # The test ignores SIGTERM: stop returns False, and a second stop must not return True just because the outer process is gone.
        run, inner = self._timeout_run('signal.signal(signal.SIGTERM, signal.SIG_IGN)')
        self.assertFalse(quest_runner.stop(run.pid, wait_s=0.3))
        run.wait(10)
        self.assertFalse(quest_runner.stop(run.pid, wait_s=0.3))
        self.assertTrue(self._running(inner))

if __name__ == '__main__':
    unittest.main()
