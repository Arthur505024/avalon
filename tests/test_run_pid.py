"""After a restart another program can have the number of a step's process: it is never taken for the step, and never signalled (steps/procs.run_pid)."""
import _util  # noqa: F401  before anything reads HOME
import contextlib, json, os, shutil, subprocess, tempfile, unittest
from unittest import mock

import node
import paths
import quest_ledger
import quest_requests
import quest_runner as qr
import recheck
import rescue
import scheduler
from steps import chain, deploy, merge_verify, procs, review
from steps import test as test_step
from test_quest_runner import CFG, task

LIMIT, NOW = 600, 1_800_000_000


class Stranger(unittest.TestCase):
    """`self.other` is a program of its own session that has nothing to do with Avalon and holds the number a step had."""
    def setUp(self):
        shutil.rmtree(paths.STATE, ignore_errors=True)
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.other = self.spawn(['sleep', '600'], self.program())
        self.backlog = os.path.join(self.dir, 'tasks.json')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [task()]}, f)
        for p in (mock.patch.object(qr, 'BACKLOG', self.backlog), mock.patch.object(scheduler, 'BACKLOG', self.backlog)):
            p.start()
            self.addCleanup(p.stop)
        self.boot, self.start = procs.born(self.other.pid)

    def program(self):
        return shutil.which('sleep')

    def spawn(self, cmd, program=None):
        p = subprocess.Popen(cmd, executable=program, start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p

    def was(self):
        """What a run record holds when the number has changed hands: another start time, or another boot."""
        return {'start': [self.boot, 'x' + self.start], 'boot': ['before the restart', self.start]}

    def record(self, born, **kw):
        log = os.path.join(qr.state_dir('logs'), 'step.log')
        open(log, 'w').close()
        if os.path.exists(log + '.rc'):
            os.remove(log + '.rc')
        st = {'id': 't1', 'kind': 'change', 'step': 'build', 'round': 1, 'max_rounds': 2, 'max_diff': 10, 'wt': None, 'pid': self.other.pid, 'pid_born': born, 'log': log,
              'step_started': NOW, 'started': NOW, 'history': [], 'grade': 'simple', **kw}
        qr.save(st)
        return st

    def untouched(self):
        self.assertIsNone(self.other.poll())
        with open(f'/proc/{self.other.pid}/stat', errors='replace') as f:
            self.assertNotIn(f.read().rsplit(')', 1)[1].split()[0], ('T', 't'))      # not even stopped

    def each(self):
        for born in self.was().values():
            yield born
            self.untouched()

    def test_poll_says_died_at_once_also_after_the_limit(self):
        for born in self.each():
            for step in ('build', 'test'):
                for started in (NOW, NOW - 10 * LIMIT):
                    self.assertEqual(qr.poll(self.record(born, step=step, step_started=started), LIMIT, NOW), 'died')

    def test_pause_and_stop_on_the_board(self):
        for born in self.each():
            st = self.record(born)
            self.assertTrue(qr.stop(qr.run_pid(st)))
            move = quest_requests._Move({'quests': [{'id': 't1', 'state': 'running'}], 'steps': {}, 'running': []}, CFG, {'t1': task()}, set(), NOW, self.backlog, paths.STATE)
            ok, msg, _ = quest_requests._handle(move, {'id': 'r', 'action': 'pause', 'quest': 't1', 'at': NOW})
            self.assertTrue(ok, msg)
            self.assertTrue(chain._stop_step(self.record(born)))

    def test_parking_a_card_whose_merge_was_rolled_back(self):
        for born in self.each():
            self.record(born, step='verify', merge_sha='a' * 40)
            with mock.patch.object(qr, '_undone', return_value=True), mock.patch.object(qr, 'park', side_effect=lambda st, *a, **k: {'id': st['id'], 'action': 'park'}) as park:
                deploy.park_reverted_cards({'id': 'other', 'step': 'deploy'}, NOW)
            self.assertEqual(park.call_count, 1)

    def test_review_without_output_and_other_cards_wait(self):
        for born in self.each():
            with mock.patch.object(qr, 'poll', return_value=None), mock.patch.object(qr, '_review_silent', return_value=True):
                self.assertEqual(review._poll_review(self.record(born, step='review'), CFG, NOW), 'silent')
            self.record(born, step='deploy')
            self.assertIsNone(merge_verify._verifying_other({'id': 'mine'}))

    def test_tests_on_main_that_were_lost(self):
        for born in self.each():
            with mock.patch.object(merge_verify, 'drop_main_copy'):
                merge_verify.clear_refresh_check(self.record(born, step='verify', main_copy='copy'))
            with mock.patch.object(qr, 'drop_main_copy'), mock.patch.object(merge_verify, '_verify_suite', return_value='again') as again:
                st = self.record(born, step='verify', step_started=NOW - 10 * LIMIT)
                self.assertEqual(merge_verify._step_verify(st, task(), CFG, None, NOW), 'again')
            self.assertEqual((again.call_count, st['verify_env_retry']), (1, 'suite'))

    def test_part_here_that_is_given_up(self):
        for born in self.each():
            for rc, said in ((None, ''), (1, 'FAIL: x')):                    # it was still running, or had already failed
                st = self.record(born, step='test', ci_here='tree')
                with open(st['log'], 'w') as f:
                    f.write('FAIL: x')
                if rc:
                    with open(st['log'] + '.rc', 'w') as f:
                        f.write(str(rc))
                self.assertEqual(test_step._stop_here(st).strip(), said)
                self.assertEqual((st['pid'], 'ci_here' in st), (None, False))

    def test_manual_resume_is_not_refused(self):
        for born in self.each():
            self.record(born)
            with mock.patch.object(scheduler, 'dispatch_running', return_value=[]), mock.patch.object(scheduler, 'live_slots', return_value=0):
                rescue.resume('t1', 'scope', cause='other', why='restart', cfg=CFG, now=NOW, backlog=self.backlog)
            self.assertIsNone(qr.load('t1')['pid'])

    def test_recheck_queue_gives_the_run_back(self):
        for born in self.each():
            st = self.record(born)
            with mock.patch.object(qr, 'launch', side_effect=lambda s, *a, **k: s.update({f: st[f] for f in ('pid', 'pid_born', 'log', 'step_started')})), \
                    mock.patch.object(qr, '_rgit', return_value=''):
                q = {'items': [item := {'id': 't1', 'merge_sha': 'a' * 40}], 'running': None, 'sent': {}}
                recheck._start(q, item, 'codex', NOW)
            self.assertEqual(q['running']['pid_born'], born)
            self.assertIn('exited died', recheck._finish(q, NOW)[0]['reason'])
            self.assertNotIn('pid_born', q['items'][0])

    def test_node_that_was_interrupted(self):
        for born in self.each():
            self.record(born)
            with mock.patch.object(node, 'write_report'), mock.patch.object(node, '_unmark'):
                node.interrupt(self.dir, os.path.join(self.dir, 'in'), paths.STATE, {'id': 't1', 'seq': 1})

    def test_own_run_is_found_stopped_and_timed_out_as_before(self):
        for how in ('found', 'stopped', 'timed out'):
            with self.subTest(how):
                st = self.record(None)
                qr.launch(st, ['sleep', '600'], now=NOW)
                self.assertEqual(qr.run_pid(st), st['pid'])
                self.assertIsNone(qr.poll(st, LIMIT, NOW))
                self.assertFalse(procs.born(st['pid'])[1] is None)
                if how == 'timed out':
                    self.assertEqual(qr.poll(dict(st, step_started=NOW - 2 * LIMIT), LIMIT, NOW), 'timeout')
                else:
                    self.assertTrue(qr.stop(qr.run_pid(st)))
                with contextlib.suppress(ChildProcessError):                 # already reaped
                    os.waitpid(st['pid'], 0)
                self.assertEqual(qr.run_pid(st), st['pid'])                  # gone, same boot: what it left behind is still swept
                self.assertIsNone(qr.run_pid(dict(st, pid_born=['before the restart', st['pid_born'][1]])))

    def test_older_record_is_trusted_as_before(self):
        st = self.record(None)
        for old in (st, {k: v for k, v in st.items() if k != 'pid_born'}):
            self.assertEqual(qr.run_pid(old), self.other.pid)
            self.assertIsNone(qr.poll(old, LIMIT, NOW))
        self.assertIsNone(qr.run_pid({}))
        with mock.patch.object(procs, '_boot', side_effect=OSError):         # nothing can be read here
            self.assertIsNone(procs.born(self.other.pid))
            self.assertEqual(qr.run_pid(self.record(['b', 's'])), self.other.pid)
        self.assertEqual(qr.poll(old, 1, NOW + 60), 'timeout')       # the old behaviour, wrong as it is: no way to tell
        self.other.wait(10)


class StrangerWithoutProc(Stranger):
    """macOS: no /proc, ps says when a process started."""
    def setUp(self):
        p = mock.patch.object(procs, 'PROC', '/no-proc-here')
        p.start()
        self.addCleanup(p.stop)
        super().setUp()


class StrangerWithCutName(Stranger):
    """Linux keeps 15 bytes of a program's name, here with half a character at the end: not valid UTF-8."""
    def program(self):
        link = os.path.join(self.dir, 'a' + '\u6e2c' * 6)
        os.symlink(shutil.which('sleep'), link)
        return link

    def test_name_is_cut_and_the_process_is_still_seen(self):
        with open(f'/proc/{self.other.pid}/comm', 'rb') as f:
            self.assertRaises(UnicodeDecodeError, f.read().decode)
        self.assertIn(self.other.pid, [pid for pid, _ in procs._procs()])


class Ledger(unittest.TestCase):
    def test_uses_the_same_helper(self):
        me = os.getpid()
        self.assertTrue(quest_ledger._alive(me, procs.start_ticks(me)))
        self.assertFalse(quest_ledger._alive(me, '1'))
        self.assertFalse(quest_ledger._alive(2 ** 22 + 1, None))


if __name__ == '__main__':
    unittest.main()
