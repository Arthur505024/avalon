"""A Mac that sleeps does not cost a quest its round (orchestration/sleep_gap.py): real scheduler ticks on a stand-in Mac, only os.uname says
Darwin. A step runs beside caffeinate; the first round after a gap gives the running steps that time back. Linux: as before."""
import _util  # noqa: F401  replaces HOME first
import contextlib, fcntl, json, os, shutil, signal, stat, subprocess, tempfile, unittest
from unittest import mock

import paths
import quest_runner as qr
import recheck
import review_cooldown
import scheduler
import sleep_gap
from test_quest_runner import NOW, Base, task

MIN, HOUR = 60, 3600
LIMIT = 15 * MIN + qr.GRACE_S
Q = {'claude': True, 'codex': True, 'grok': True}


def system(name):
    return mock.patch.object(os, 'uname', return_value=mock.Mock(sysname=name))


class Case(Base):
    def setUp(self):
        super().setUp()
        self.cfg = dict(self.cfg, wip=2, wip_live=2, review_vendors=['grok', 'codex', 'claude'])
        for target, name, value in ((scheduler, 'BACKLOG', self.backlog), (scheduler, 'load_config', lambda *a, **k: self.cfg),
                                    (scheduler, 'quota', lambda *a: (dict(Q), False, NOW)), (scheduler, 'quota_gate', lambda *a, **k: 'held'),
                                    (scheduler, 'psi', lambda kind: 0), (scheduler, 'adoptable', lambda *a, **k: []),
                                    (scheduler, 'dispatch_running', lambda *a, **k: []), (scheduler, 'unmerged_count', lambda *a, **k: 0),
                                    (scheduler, 'reserve_watch', lambda *a: [])):
            self.enterContext(mock.patch.object(target, name, value))
        self.mac = self.enterContext(system('Darwin'))

    def linux(self):
        self.mac.return_value = mock.Mock(sysname='Linux')

    def tick(self, *minutes):
        """One round at each of these minutes after NOW. Returns the actions of the last."""
        for m in minutes:
            acts = scheduler.tick(NOW + m * MIN)
        return acts

    def build(self):
        qr.start(task(), self.cfg, NOW)
        self.assertEqual(qr._build_limit(qr.load('t1'), self.cfg) + qr.GRACE_S, LIMIT)
        self.tick(1)

    def review(self):
        self.built()
        self.finish('t1', 0, 'OK')
        self.step(quota=Q)
        st = qr.load('t1')
        self.assertEqual((st['step'], st['reviewed_by']), ('review', 'grok'))

    def running(self, step):
        st = qr.load('t1') or {}
        return (st.get('step'), st.get('round'), self.kill.called) == (step, 1, False)

    def log(self):
        try:
            with open(os.path.join(paths.STATE, 'scheduler-actions.jsonl')) as f:
                return [r['reason'] for r in map(json.loads, f) if r['action'] == 'sleep-gap']
        except FileNotFoundError:
            return []

    def off(self, on=True):
        os.makedirs(paths.STATE, exist_ok=True)
        p = os.path.join(paths.STATE, 'scheduler.off')
        open(p, 'w').close() if on else os.remove(p)


class Gap(Case):
    def test_a_build_goes_on_after_an_hour_of_sleep(self):
        self.build()
        self.tick(62)                           # the last round was 61 minutes ago
        self.assertTrue(self.running('build'))
        self.assertEqual(qr.load('t1')['step_started'], NOW + 60 * MIN)       # the gap without one interval
        self.assertEqual(self.log(), ['no round for 60 min (the computer slept, or the scheduler did not run); that time does not count for 1 running step(s)'])
        self.tick(63, 67, 71, 75)
        self.assertTrue(self.running('build'))
        self.assertEqual((qr.load('t1')['step_started'], len(self.log())), (NOW + 60 * MIN, 1))       # added once
        self.tick(77)                           # its 15 minutes awake are over
        self.assertFalse(self.running('build'))

    def test_a_build_without_a_gap_is_stopped_at_its_limit(self):
        self.build()
        self.tick(6, 11)                        # 5 minutes between two rounds are no gap yet
        self.assertTrue(self.running('build'))
        self.assertEqual(qr.load('t1')['step_started'], NOW)
        self.tick(16, 17)
        self.assertFalse(self.running('build'))
        self.assertEqual(self.log(), [])

    def test_linux_changes_nothing(self):
        self.linux()
        self.build()
        self.assertNotIn('caffeinate', self.launches[0]['sh'])
        self.tick(62)
        self.assertFalse(self.running('build'))
        self.off()
        self.assertEqual(self.tick(63), [])
        self.assertEqual((self.log(), os.path.exists(sleep_gap._file())), ([], False))

    def test_silent_minutes_in_the_gap_do_not_count(self):
        self.review()
        self.tick(1, 9)                         # 8 minutes without a round and without output: the computer slept
        self.assertTrue(self.running('review'))
        self.assertEqual(qr.load('t1')['reviewed_by'], 'grok')
        self.assertNotIn('review_failed_by', qr.load('t1'))
        self.assertFalse(os.path.exists(review_cooldown._path()))              # nothing counts towards a cooldown

    def test_the_last_output_of_a_review_moves_too(self):
        self.review()
        with open(qr.load('t1')['log'], 'w') as f:
            f.write('partial\n')
        self.tick(1)
        self.assertEqual(qr.load('t1')['review_seen'], [8, NOW + MIN])
        self.tick(62)
        self.assertEqual(qr.load('t1')['review_seen'], [8, NOW + 61 * MIN])
        self.assertTrue(self.running('review'))
        self.tick(66, 69)                       # 8 minutes awake without output
        self.assertEqual(qr.load('t1')['review_failed_by'], ['grok'])

    def test_a_dead_process_is_still_died(self):
        self.build()
        with mock.patch.object(qr, '_alive', return_value=False):
            sleep_gap.tick(NOW + 62 * MIN)
            self.assertEqual(qr.poll(qr.load('t1'), LIMIT, NOW + 62 * MIN), 'died')

    def test_a_step_that_ended_around_the_gap_keeps_its_exit_code(self):
        for ended, moved in ((90, 0), (61.5 * MIN, 60 * MIN)):       # before the computer slept; after it woke, before the first round
            with self.subTest(ended=ended):
                qr.start(task(), self.cfg, NOW)
                self.set_state(step='test')
                self.finish('t1', 1, 'FAIL: test_x')
                os.utime(qr.load('t1')['log'] + '.rc', (NOW + ended,) * 2)
                with open(os.path.join(paths.STATE, 'quest-board.json'), 'w') as f:
                    json.dump({'updated_at': NOW + MIN}, f)
                if os.path.exists(sleep_gap._file()):
                    os.remove(sleep_gap._file())
                sleep_gap.tick(NOW + 62 * MIN)
                st = qr.load('t1')
                self.assertEqual((st['step_started'], qr.poll(st, LIMIT, NOW + 62 * MIN)), (NOW + moved, 1))

    def ended(self, *minutes, rc=None, at=None):
        """A test (limit 16 minutes) that ran for 15:50 before the computer slept; rounds stopped by scheduler.off at these minutes after that,
        then a real one. rc None: gone without an exit code. → (seconds the start moved, result)"""
        qr.start(task(), self.cfg, NOW)
        self.set_state(step='test')
        last = NOW + 15 * MIN + 50
        with open(os.path.join(paths.STATE, 'quest-board.json'), 'w') as f:
            json.dump({'updated_at': last}, f)
        with contextlib.suppress(FileNotFoundError):
            os.remove(sleep_gap._file())
        for m in minutes[:-1]:
            sleep_gap.paused(last + m * MIN)
        if rc is not None:
            self.finish('t1', rc, 'FAIL: test_x')
            os.utime(qr.load('t1')['log'] + '.rc', (last + at,) * 2)
        now = last + minutes[-1] * MIN
        with mock.patch.object(qr, '_alive', return_value=False):
            sleep_gap.tick(now)
            st = qr.load('t1')
            return st['step_started'] - NOW, qr.poll(st, 16 * MIN, now)

    def test_a_step_that_ended_just_before_its_limit_is_no_timeout(self):
        self.assertEqual(self.ended(60, rc=1, at=60 * MIN - 5), (59 * MIN, 1))
        self.assertEqual(self.ended(60), (59 * MIN, 'died'))
        self.assertEqual(self.ended(1, 61, 90, 150), (146 * MIN, 'died'))      # nobody knows when it ended
        self.assertEqual(self.ended(60, rc=1, at=5), (0, 1))                    # before the sleep

    def test_a_sleep_after_the_end_of_a_step_is_not_its_own(self):
        self.assertEqual(self.ended(60, 61, 121, rc=1, at=60 * MIN + 5), (59 * MIN, 1))
        self.assertEqual(self.ended(60, 120, rc=1, at=60 * MIN + 5), (59 * MIN, 1))       # asleep again at once

    def test_the_slack_is_only_for_the_step_that_ended(self):
        self.ended(60, rc=1, at=60 * MIN - 5)
        st = qr.load('t1')
        self.assertEqual((sleep_gap.slack(st), sleep_gap.slack(dict(st, step_started=st['step_started'] + 1)), sleep_gap.slack({})), (MIN, 0, 0))
        os.remove(st['log'] + '.rc')
        sleep_gap._move(st, [[NOW + 90 * MIN, NOW + 120 * MIN]], NOW + 120 * MIN, lambda run: True)
        self.assertEqual(sleep_gap.slack(st), 0)                   # one that runs gets none, also not an old one

    def test_a_short_round_between_two_gaps_loses_none(self):
        self.build()
        self.tick(41, 81)
        self.assertTrue(self.running('build'))
        self.assertEqual((qr.load('t1')['step_started'], len(self.log())), (NOW + 78 * MIN, 2))

    def test_never_past_now(self):
        self.build()
        self.set_state(step_started=NOW + 61 * MIN)             # started by hand after the last round
        self.tick(62)
        self.assertEqual(qr.load('t1')['step_started'], NOW + 62 * MIN)

    def test_a_round_that_fails_does_not_give_the_gap_twice(self):
        self.build()
        with mock.patch.object(qr, 'advance_all', side_effect=RuntimeError('x')), self.assertRaises(RuntimeError):
            self.tick(62)
        self.assertEqual(len(self.log()), 1)
        self.tick(63)
        self.assertEqual((qr.load('t1')['step_started'], len(self.log())), (NOW + 60 * MIN, 1))

    def test_a_pause_is_no_gap(self):
        self.build()
        self.off()
        self.assertEqual(self.tick(*range(2, 14)), [])
        self.off(False)
        self.tick(14)
        self.assertEqual((qr.load('t1')['step_started'], self.log()), (NOW, []))
        self.tick(17)
        self.assertFalse(self.running('build'))

    def test_a_sleep_during_a_pause_counts(self):
        self.build()
        self.off()
        self.tick(2, 62, 63)
        self.assertEqual(qr.load('t1')['step_started'], NOW)       # scheduler.off changes no quest
        self.off(False)
        self.tick(64)
        self.assertTrue(self.running('build'))
        self.assertEqual((qr.load('t1')['step_started'], len(self.log())), (NOW + 59 * MIN, 1))

    def test_a_sleep_during_a_pause_is_given_once_also_on_a_full_disk(self):
        self.build()
        self.off()
        self.tick(2, 62)
        with mock.patch.object(sleep_gap, 'wjson', side_effect=OSError(28, 'No space left on device')):
            self.assertEqual([len(sleep_gap.tick(NOW + 63 * MIN)), os.path.exists(sleep_gap._file())], [1, False])

    def test_a_pause_note_waits_for_nobody(self):
        self.off()
        with open(os.path.join(paths.STATE, 'scheduler.lock'), 'a') as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.assertEqual(self.tick(1), [])
        self.assertFalse(os.path.exists(sleep_gap._file()))
        with mock.patch.object(sleep_gap, 'wjson', side_effect=OSError(28, 'No space left on device')):
            self.assertEqual(self.tick(2), [])

    def test_unreadable_times_and_a_clock_set_back(self):
        self.build()
        board = os.path.join(paths.STATE, 'quest-board.json')
        for text in ('', '[]', '{}', '{"updated_at": null}', '{"updated_at": "x"}', json.dumps({'updated_at': NOW + 9 * HOUR}),
                     '{"gaps": 3}', '{"gaps": [3, [1], ["x", null]]}'):
            for p in (board, sleep_gap._file()):
                with open(p, 'w') as f:
                    f.write(text)
            self.assertEqual(sleep_gap.tick(NOW + HOUR), [], text)
        os.remove(board)
        os.remove(sleep_gap._file())
        self.assertEqual(sleep_gap.tick(NOW + HOUR), [])           # the first round of all

    def test_one_broken_card_does_not_stop_the_others(self):
        self.build()
        qr.save(dict(qr.load('t1'), id='a0', review_seen=7))
        with mock.patch('sys.stderr') as err:
            sleep_gap.tick(NOW + 62 * MIN)
        self.assertIn('a0 keeps its old start time', str(err.mock_calls))
        self.assertEqual(qr.load('t1')['step_started'], NOW + 60 * MIN)

    def test_the_late_second_review_gets_the_gap_too(self):
        self.build()
        log = os.path.join(qr.state_dir('logs'), 'late.log')
        recheck._save({**recheck._load(), 'running': {'id': 'x', 'vendor': 'codex', 'pid': _util.NO_PID, 'log': log, 'step_started': NOW}})
        sleep_gap.tick(NOW + 62 * MIN)
        self.assertEqual(recheck._load()['running']['step_started'], NOW + 60 * MIN)
        self.assertEqual(recheck._finish(recheck._load(), NOW + 62 * MIN), [])


    def test_a_restart_of_the_site_gets_the_gap_too(self):
        import site_restart
        self.build()
        log, path = os.path.join(qr.state_dir('logs'), 'site.log'), site_restart._path(site_restart.KEY)
        self.addCleanup(os.remove, path)
        with open(path, 'w') as f:
            json.dump({'id': site_restart.KEY, 'step': 'deploy', 'round': 0, 'pid': _util.NO_PID, 'log': log, 'step_started': NOW}, f)
        sleep_gap.tick(NOW + 62 * MIN)
        with open(path) as f:
            self.assertEqual(json.load(f)['step_started'], NOW + 60 * MIN)


class Awake(Case):
    def test_launch_uses_it(self):
        qr.start(task(), self.cfg, NOW)
        self.assertTrue(self.launches[0]['sh'].startswith('caffeinate -i -w $$ '))
        self.linux()
        self.assertEqual(sleep_gap.awake('x', 7), 'x')

    def run_line(self, line, path, fds=()):
        """The line in a shell as launch starts it, with only `path` to find programs in. → (pid of the shell, exit code)"""
        p = subprocess.Popen(['/bin/bash', '-c', line], env={'PATH': path}, stdin=subprocess.DEVNULL, start_new_session=True, pass_fds=fds)
        try:
            return p.pid, p.wait(30)
        finally:
            with contextlib.suppress(ProcessLookupError):       # nothing stays when it did not end by itself
                os.killpg(p.pid, signal.SIGKILL)

    def test_caffeinate_watches_the_shell_of_the_step(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        fake, slot = os.path.join(d, 'caffeinate'), os.open(os.path.join(d, 'slot'), os.O_WRONLY | os.O_CREAT)
        self.addCleanup(os.close, slot)
        with open(fake, 'w') as f:
            f.write(f'#!/bin/bash\n[ -e /dev/fd/{slot} ] && held=held\necho "$@" $held > {d}/args.tmp; /bin/mv {d}/args.tmp {d}/args\n')
        os.chmod(fake, os.stat(fake).st_mode | stat.S_IXUSR)
        step = f'while [ ! -e {d}/args ]; do /bin/sleep 0.02; done; [ -e /dev/fd/{slot} ] && echo step > {d}/out; exit 3'      # waits: they run side by side
        pid, rc = self.run_line(sleep_gap.awake(step, slot), d, (slot,))
        with open(f'{d}/args') as f, open(f'{d}/out') as out:
            self.assertEqual((f.read().strip(), out.read().strip(), rc), (f'-i -w {pid}', 'step', 3))

    def test_without_caffeinate_the_step_runs(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.assertEqual(self.run_line(sleep_gap.awake(f'echo ok > {d}/out; exit 4'), d)[1], 4)
        with open(f'{d}/out') as f:
            self.assertEqual(f.read(), 'ok\n')


if __name__ == '__main__':
    unittest.main()
