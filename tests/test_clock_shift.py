"""Nightly search for tests that break on a later date: five clocks move, a hardcoded tomorrow opens one card, a test red today does not."""
import _util  # noqa: F401  replaces HOME first
import json, os, shutil, subprocess, sys, tempfile, time, unittest
from unittest import mock

import clock_shift as cs
import quest_runner as qr
import test_select

HERE = os.path.dirname(os.path.abspath(__file__))
# A fake test suite, written at run time into a temporary repository, so the full suite never finds it. BOMB_AT = "before noon tomorrow".
FIXTURE = '''import datetime, os, unittest

BOMB_AT = float(os.environ.get('BOMB_AT') or 0)


class Fixture(unittest.TestCase):
    def test_fine(self):
        self.assertTrue(True)

    def test_tomorrow_bomb(self):           # 寫死的期限:真實時鐘還沒到,撥快一天就過了
        self.assertLess(datetime.datetime.now().timestamp(), BOMB_AT)

    def test_always_red(self):              # 真實時鐘就壞:那是 main 紅燈,夜巡不報
        self.fail('red at the real clock')
'''
PROBE = ('import datetime as d, time as t, json\n'
         'print(json.dumps([t.time(), t.time_ns() / 1e9, d.datetime.now().timestamp(), '
         'd.datetime.utcnow().replace(tzinfo=d.timezone.utc).timestamp(), d.datetime.today().timestamp(), '
         'd.datetime.combine(d.date.today(), d.time()).timestamp(), isinstance(d.datetime.now(), d.date), '
         'isinstance(d.datetime.fromisoformat("2026-01-01"), d.datetime)]))')


class ClockShift(unittest.TestCase):
    def setUp(self):
        # Opening a card looks up related tests by parsing the whole real repository (seconds each time); test_contract_admission covers that.
        stub = mock.patch.object(test_select, 'related', return_value=[])
        stub.start()
        self.addCleanup(stub.stop)
        self.tmp = tempfile.mkdtemp()
        self.backlog = os.path.join(self.tmp, 'tasks.json')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': []}, f)
        self.state = os.path.join(self.tmp, 'requests')
        self.root = os.path.join(self.tmp, 'repo')
        fix = os.path.join(self.root, 'tests')
        os.makedirs(fix)
        with open(os.path.join(fix, 'bomb_fixture.py'), 'w') as f:
            f.write(FIXTURE)
        self.cmd = [sys.executable, '-m', 'unittest', 'discover', '-s', fix, '-t', fix, '-p', 'bomb_*.py']
        os.environ['BOMB_AT'] = str(cs.real_time() + 12 * 3600)   # the real clock, also when the nightly search runs this file with a shifted one
        self.addCleanup(os.environ.pop, 'BOMB_AT', None)

    def test_shim_moves_all_five_clocks(self):
        for days in (0, 1, 31):
            real = cs.real_time()
            out = subprocess.run([sys.executable, '-c', PROBE], env=cs.shim_env(days * 86400), cwd=self.tmp,
                                 capture_output=True, text=True, check=True).stdout
            vals = json.loads(out)
            for v in vals[:5]:
                self.assertAlmostEqual(v - real, days * 86400, delta=60, msg=(days, vals))
            self.assertAlmostEqual(vals[5] - real, days * 86400, delta=86400 + 60)   # date.today has no time of day
            self.assertEqual(vals[6:], [True, True])                                 # isinstance still works

    def test_bomb_found_at_plus_one_and_card_opened_once(self):
        real, found, _ = cs.bombs(self.cmd, self.tmp)
        self.assertEqual(list(found), ['bomb_fixture.Fixture.test_tomorrow_bomb'])
        self.assertEqual(found['bomb_fixture.Fixture.test_tomorrow_bomb']['shift_days'], 1)
        self.assertIn('bomb_fixture.Fixture.test_always_red', real)              # fails on the real clock: not reported
        first = cs.open_cards(found, self.root, self.backlog, self.state)
        again = cs.open_cards(found, self.root, self.backlog, self.state, now=time.time() + 86400)
        self.assertEqual(first[0][0], 'bomb_fixture')
        self.assertTrue(first[0][2])
        self.assertEqual(again, [(first[0][0], first[0][1], False)])
        tasks = json.load(open(self.backlog))['tasks']
        self.assertEqual(len(tasks), 1)
        t = tasks[0]
        self.assertEqual((t['priority'], t['contract']['verify']), ('P1', 'tests/run.sh'))
        self.assertIn('bomb_fixture fails at +1d', t['title'])
        self.assertIn('bomb_fixture.Fixture.test_tomorrow_bomb', t['note'])
        self.assertIn('AssertionError', t['note'])
        self.assertEqual(t['contract']['allowed_paths'], ['tests/bomb_fixture.py'])

    def test_one_card_per_module_and_append(self):
        bad = lambda d: {'text': 'AssertionError', 'shift_days': d}  # noqa: E731
        for m in ('mod_a', 'mod_b'):
            open(os.path.join(self.root, 'tests', m + '.py'), 'w').close()
        found = {'mod_a.C.test_1': bad(1), 'mod_a.C.test_2': bad(7), 'mod_b.C.test_3': bad(1)}
        out = cs.open_cards(found, self.root, self.backlog, self.state)
        self.assertEqual([(m, new) for m, _, new in out], [('mod_a', True), ('mod_b', True)])
        tasks = json.load(open(self.backlog))['tasks']
        self.assertEqual(len(tasks), 2)
        a = next(t for t in tasks if 'mod_a ' in t['title'])
        self.assertIn('mod_a.C.test_1', a['note'])
        self.assertIn('mod_a.C.test_2', a['note'])
        found = {'mod_a.C.test_1': bad(1), 'mod_a.C.test_4': bad(31)}
        out = cs.open_cards(found, self.root, self.backlog, self.state)
        self.assertEqual(out, [('mod_a', a['id'], False)])
        tasks = json.load(open(self.backlog))['tasks']
        self.assertEqual(len(tasks), 2)
        note = next(t for t in tasks if t['id'] == a['id'])['note']
        self.assertIn('mod_a.C.test_4 (+31d)', note)
        self.assertEqual(note.count('- mod_a.C.test_1'), 1)

    def test_append_matches_whole_ids_and_updates_scope_and_title(self):
        open(os.path.join(self.root, 'tests', 'mod_c.py'), 'w').close()
        os.makedirs(os.path.join(self.root, 'orchestration'))
        src = os.path.join(self.root, 'orchestration', 'clockwork.py')
        open(src, 'w').close()
        first = {'mod_c.C.test_x_again': {'text': 'AssertionError', 'shift_days': 7}}
        bid = cs.open_cards(first, self.root, self.backlog, self.state)[0][1]
        tb = f'File "{self.root}/tests/mod_c.py", line 3\nFile "{src}", line 9\nAssertionError'
        out = cs.open_cards({'mod_c.C.test_x': {'text': tb, 'shift_days': 1}}, self.root, self.backlog, self.state)
        self.assertEqual(out, [('mod_c', bid, False)])
        t = json.load(open(self.backlog))['tasks'][0]
        self.assertIn('- mod_c.C.test_x (+1d)', t['note'])                  # not hidden by test_x_again
        self.assertEqual(t['contract']['allowed_paths'], ['tests/mod_c.py', 'orchestration/clockwork.py'])
        self.assertIn('mod_c fails at +1d (2 test(s))', t['title'])
        cs.open_cards({'mod_c.C.test_x': {'text': tb, 'shift_days': 1}}, self.root, self.backlog, self.state)
        t = json.load(open(self.backlog))['tasks'][0]
        self.assertEqual(t['note'].count('- mod_c.C.test_x '), 1)            # listed once: no second append
        self.assertIn('(2 test(s))', t['title'])

    def test_scope_adds_module_from_traceback(self):
        root = os.path.dirname(HERE)
        text = (f'File "{root}/tests/test_day_rounds.py", line 3\nFile "{root}/orchestration/decide.py", line 9\n'
                f'File "/usr/lib/python3/unittest/case.py", line 1')
        self.assertEqual(cs.scope('test_day_rounds.X.test_y', text, root), ['tests/test_day_rounds.py', 'orchestration/decide.py'])

    @unittest.skipIf(os.environ.get(cs.ENV), 'already inside a shifted run')
    def test_own_tests_pass_when_shifted(self):         # this file itself must not break when the nightly search shifts the clock
        cmd = [sys.executable, '-m', 'unittest', 'test_clock_shift.ClockShift.test_shim_moves_all_five_clocks',
               'test_clock_shift.ClockShift.test_bomb_found_at_plus_one_and_card_opened_once']
        for days in (1, 31):
            p = subprocess.run(cmd, cwd=HERE, env=cs.shim_env(days * 86400), capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, (days, p.stderr[-2000:]))

    def test_slot_busy_skips_night(self):
        held = qr.cpu_take(1)
        self.addCleanup(os.close, held)
        with mock.patch.object(cs, 'run_suite') as b, mock.patch.object(qr, 'main_copy', return_value=(self.root, None)):
            res = cs.run(cmd=self.cmd, cwd=self.tmp, limit=1, wait=0, backlog=self.backlog, state_dir=self.state)
        b.assert_not_called()
        self.assertTrue(res['status'].startswith('skipped'))
        self.assertEqual(json.load(open(os.path.join(cs.paths.STATE, 'clock-shift.json')))['status'], res['status'])
        with open(os.path.join(cs.paths.STATE, 'scheduler-actions.jsonl')) as f:
            self.assertEqual(json.loads(f.readlines()[-1])['action'], 'clock-shift')

    def test_slot_freed_after_run(self):
        with mock.patch.object(cs, 'run_suite', return_value=(0, {})), mock.patch.object(qr, 'main_copy', return_value=(self.root, None)):
            res = cs.run(cmd=self.cmd, cwd=self.tmp, limit=1, wait=0, backlog=self.backlog, state_dir=self.state)
        self.assertEqual(res['status'], 'ok')
        fd = qr.cpu_take(1)
        self.assertIsNotNone(fd)
        os.close(fd)

    def night(self, slots, bad=None, suite=lambda cwd: None):
        """run() in a real repository, with a fake slot (one entry per run: True = got it) and a fake suite (days ahead -> failing tests)."""
        self.log, slots, held = [], iter(slots), []
        def take(*_, **__):
            for fd in held:                                            # the slot of the run before is free again
                self.assertRaises(OSError, os.fstat, fd)
            held[:] = [os.open(os.devnull, os.O_RDONLY)] if next(slots) else []
            return held[0] if held else None
        def fake(cmd, cwd, seconds):
            os.fstat(held[0])                                          # a run has the slot
            self.log.append(seconds // 86400)
            suite(cwd)
            return 0, {t: 'AssertionError' for t in (bad or {}).get(seconds // 86400, ())}
        self.git('init', '-q')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'first')
        with mock.patch.object(cs, 'take_slot', take), mock.patch.object(cs, 'run_suite', fake):
            res = cs.run(cwd=self.root, limit=1, backlog=self.backlog, state_dir=self.state)
        with open(self.backlog) as f:
            self.assertEqual([t['id'] for t in json.load(f)['tasks']], res['opened'])
        return res

    def git(self, *a, cwd=None):
        return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@localhost', *a], cwd=cwd or self.root,
                              capture_output=True, text=True, check=True).stdout.strip()

    def test_each_run_takes_the_slot_again_and_tests_the_same_commit(self):
        seen = []
        def suite(cwd):
            seen.append((cwd, self.git('rev-parse', 'HEAD', cwd=cwd)))
            self.git('commit', '-q', '--allow-empty', '-m', 'main moves')
        res = self.night([True] * 4, suite=suite)
        self.assertEqual((res['status'], self.log, res['shifts'], res['skipped']), ('ok', [0, 1, 7, 31], [1, 7, 31], []))
        self.assertEqual(len(set(seen)), 1)
        self.assertFalse(os.path.exists(seen[0][0]))                   # the copy is gone

    def test_no_slot_later_skips_the_rest_and_keeps_what_was_found(self):
        res = self.night([True, True, False], {1: ['bomb_fixture.F.test_a'], 7: ['bomb_fixture.F.test_b']})
        self.assertEqual((self.log, res['shifts'], res['skipped']), ([0, 1], [1], [7, 31]))
        self.assertEqual((res['bombs'], len(res['opened'])), ({'bomb_fixture.F.test_a': 1}, 1))
        self.assertTrue(res['status'].startswith('skipped: +7d, +31d'))

    def real_night(self, script):
        """A whole night with the real run_suite; the suite is a shell script that sees the days in $D. -> (result, folders left over)"""
        self.git('init', '-q')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'first')
        left = os.path.join(self.tmp, 'left')
        os.mkdir(left)
        cmd = ['bash', '-c', f'D=$(({cs.ENV} / 86400)); {script}']
        with mock.patch.object(tempfile, 'tempdir', left), mock.patch.object(cs, 'take_slot', lambda *a, **k: os.open(os.devnull, os.O_RDONLY)):
            res = cs.run(cmd=cmd, cwd=self.root, limit=1, backlog=self.backlog, state_dir=self.state)
        return res, [n for n in os.listdir(left) if n.startswith('clockshift-')]

    def test_a_suite_that_does_not_start_is_an_error(self):
        res, left = self.real_night('echo first; echo broken main; exit 3')
        self.assertEqual(res['status'], 'error: today: ValueError: no test result (exit 3): broken main')
        self.assertEqual((res['shifts'], res['skipped'], res['opened'], left), ([], [0, 1, 7, 31], [], []))

    def test_no_tests_with_exit_zero_is_an_error_too(self):
        for out in ('', 'Ran 0 tests in 0.0s'):
            with self.assertRaisesRegex(ValueError, 'no test result'):
                cs.run_suite(['echo', out], self.tmp, 0)

    def test_bombs_found_before_a_broken_run_still_open_a_card(self):
        fail = lambda t: f"printf '%s\\n' {'=' * 70} 'FAIL: {t} (bomb_fixture.F.{t})' {'-' * 70} boom; "  # noqa: E731
        res, left = self.real_night(f'[ $D = 7 ] && {{ echo no space; exit 1; }}; {fail("test_red")}'
                                    f'[ $D = 0 ] || {{ {fail("test_bomb")} }}; echo "Ran 2 tests in 0.1s"; exit 1')
        self.assertEqual(res['status'], 'error: +7d: ValueError: no test result (exit 1): no space')
        self.assertEqual((res['real_failures'], res['real']), (1, ['bomb_fixture.F.test_red']))
        self.assertEqual((res['bombs'], len(res['opened']), res['shifts'], left), ({'bomb_fixture.F.test_bomb': 1}, 1, [1], []))

    def test_a_batch_that_breaks_off_after_failures_is_an_error(self):
        fail = f"printf '%s\\n' {'=' * 70} 'FAIL: test_a (bomb_fixture.F.test_a)' {'-' * 70} boom 'Ran 2 tests in 0.1s'; "
        for end, want in (('echo "Timeout: limit used up"; exit 124', '(exit 124): Timeout: limit used up'),
                          ('echo "Timeout (0:14:40)!"; echo "  File x"; exit 1', '(exit 1): File x [Timeout (0:14:40)!]')):
            with self.assertRaises(ValueError) as e:
                cs.run_suite(['bash', '-c', fail + end], self.tmp, 0)
            self.assertEqual(str(e.exception), 'no complete test result ' + want)
        self.assertEqual(list(cs.run_suite(['bash', '-c', fail + 'exit 1'], self.tmp, 0)[1]), ['bomb_fixture.F.test_a'])

    def test_a_shifted_run_cut_off_after_failures_is_not_a_night_that_passed(self):
        fail = f"printf '%s\\n' {'=' * 70} 'FAIL: test_red (bomb_fixture.F.test_red)' {'-' * 70} boom 'Ran 2 tests in 0.1s'; "
        res, left = self.real_night(f'{fail}[ $D = 7 ] || exit 1; echo "Timeout: limit used up"; exit 124')
        self.assertEqual(res['status'], 'error: +7d: ValueError: no complete test result (exit 124): Timeout: limit used up')
        self.assertEqual((res['shifts'], res['skipped'], res['real'], left), ([1], [7, 31], ['bomb_fixture.F.test_red'], []))

    def test_a_real_time_run_cut_off_still_names_the_tests_that_failed(self):
        fail = f"printf '%s\\n' {'=' * 70} 'FAIL: test_red (bomb_fixture.F.test_red)' {'-' * 70} boom 'Ran 2 tests in 0.1s'; "
        res, left = self.real_night(f'{fail}echo "Timeout (0:14:40)!"; echo "  File x"; exit 1')
        self.assertEqual(res['status'], 'error: today: ValueError: no complete test result (exit 1): File x [Timeout (0:14:40)!]')
        self.assertEqual((res['real_failures'], res['real']), (1, ['bomb_fixture.F.test_red']))
        self.assertEqual((res['shifts'], res['skipped'], res['opened'], left), ([], [0, 1, 7, 31], [], []))

    def test_a_run_stopped_by_its_own_time_limit_keeps_the_last_line_and_the_failures(self):
        out = f"{'=' * 70}\nFAIL: test_red (bomb_fixture.F.test_red)\n{'-' * 70}\nboom\nlast words\n".encode()
        with mock.patch.object(cs.subprocess, 'run', side_effect=subprocess.TimeoutExpired('suite', 5, output=out)):
            with self.assertRaises(ValueError) as e:
                cs.run_suite(['suite'], self.tmp, 0, timeout=5)
        self.assertEqual(str(e.exception), 'no complete test result (stopped after 5 s): last words')
        self.assertEqual(list(e.exception.bad), ['bomb_fixture.F.test_red'])

    def test_a_killed_first_folder_is_an_error_when_the_second_only_fails(self):
        shutil.copy(os.path.join(HERE, 'run.sh'), os.path.join(self.root, 'tests'))
        os.makedirs(os.path.join(self.root, 'orchestration', 'tests'))
        def suite(folder, body):  # noqa: E306
            with open(os.path.join(self.root, folder, f'test_{folder[:4]}.py'), 'w') as f:
                f.write(f'import os, unittest\nclass C(unittest.TestCase):\n    def test_a(self):\n        {body}\n')
        suite('orchestration/tests', 'self.fail()')
        suite('tests', 'os.kill(os.getpid(), 9)')
        with self.assertRaisesRegex(ValueError, r'no complete test result \(exit 1\)'):
            cs.run_suite([cs.SUITE], self.root, 0)
        suite('tests', 'pass')                                         # both folders finished: a result with one failure
        self.assertEqual(list(cs.run_suite([cs.SUITE], self.root, 0)[1]), ['test_orch.C.test_a'])

    def test_no_run_starts_too_late(self):                             # the service would be stopped before its end
        with mock.patch.object(cs, 'START_S', 0):
            self.assertEqual((self.night([])['skipped'], self.log), ([0, 1, 7, 31], []))

    def test_slot_waits_behind_a_waiting_card(self):
        for clock in (0, 60, 60.5):                                    # time when the card is gone; from 60 on it is too late
            cs.cpu_queue.claim(None, 'card1', 'test', 'P2', None)
            asked, now = [], [0]
            with mock.patch.object(cs.time, 'monotonic', lambda: now[-1]):
                fd = cs.take_slot(1, wait=60, sleep=lambda s: (asked.append(s), now.append(clock), cs.cpu_queue.drop('card1')))
            self.assertEqual((asked, fd is None), ([cs.POLL], clock >= 60))   # the slot was free, but the card goes first
            fd is None or os.close(fd)


if __name__ == '__main__':
    unittest.main()
