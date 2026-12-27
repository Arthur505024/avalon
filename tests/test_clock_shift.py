"""Nightly search for tests that break on a later date: five clocks move, a hardcoded tomorrow opens one card, a test red today does not."""
import _util  # noqa: F401  replaces HOME first
import json, os, subprocess, sys, tempfile, time, unittest
from unittest import mock

import clock_shift as cs
import quest_runner as qr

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
        real, found = cs.bombs(self.cmd, self.tmp)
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
        with mock.patch.object(cs, 'bombs') as b, mock.patch.object(cs.scheduler, 'load_config', return_value={}):
            res = cs.run(cmd=self.cmd, cwd=self.tmp, limit=1, wait=0, backlog=self.backlog, state_dir=self.state)
        b.assert_not_called()
        self.assertTrue(res['status'].startswith('skipped'))
        self.assertEqual(json.load(open(os.path.join(cs.paths.STATE, 'clock-shift.json')))['status'], res['status'])
        with open(os.path.join(cs.paths.STATE, 'scheduler-actions.jsonl')) as f:
            self.assertEqual(json.loads(f.readlines()[-1])['action'], 'clock-shift')

    def test_slot_freed_after_run(self):
        with mock.patch.object(cs, 'bombs', return_value=({}, {})):
            res = cs.run(cmd=self.cmd, cwd=self.tmp, limit=1, wait=0, backlog=self.backlog, state_dir=self.state)
        self.assertEqual(res['status'], 'ok')
        fd = qr.cpu_take(1)
        self.assertIsNotNone(fd)
        os.close(fd)


if __name__ == '__main__':
    unittest.main()
