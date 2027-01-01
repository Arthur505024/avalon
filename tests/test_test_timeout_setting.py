"""Time limit of a test run: verify_timeout_s (contract) > test_timeout_s (project, number or auto) > run.sh; passed as a variable."""
import _util  # replaces HOME first
import json, os, shutil, subprocess, sys, tempfile, time, unittest
from unittest import mock

import quest_runner as qr
import requests
import test_duration as td

NOW = 1_800_000_000
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestResolve(unittest.TestCase):
    def setUp(self):
        q = tempfile.mkdtemp(prefix='tt-test-')
        self.addCleanup(shutil.rmtree, q, True)
        self.d = os.path.join(q, 'logs')                          # as in quest-runs/logs: the cards' state files are one level up
        os.makedirs(os.path.join(q, 'done')), os.makedirs(self.d)
        self.n = 0

    def add(self, dur, age=3600, step='test', project=None):
        self.n += 1
        start = NOW - age
        p = os.path.join(self.d, f'q{self.n}.{step}.r1.{start}.log.rc')
        open(p, 'w').close()
        os.utime(p, (start + dur, start + dur))
        if project:
            with open(os.path.join(os.path.dirname(self.d), 'done', f'q{self.n}.json'), 'w') as f:
                json.dump({'id': f'q{self.n}', 'project': project}, f)

    def res(self, contract=None, project=None):
        return td.resolve(contract, project, logs=self.d, now=NOW)

    def test_precedence(self):
        for _ in range(5):
            self.add(400)
        self.assertEqual(self.res({'verify_timeout_s': 1500}, {'test_timeout_s': 700}), (1500, 'contract'))
        self.assertEqual(self.res({}, {'test_timeout_s': 700}), (700, 'project'))
        self.assertEqual(self.res({}, {'test_timeout_s': 'auto'}), (1200, 'project auto'))
        self.assertEqual(self.res({}, {}), (900, 'fallback'))       # nothing set: the fallback in run.sh
        self.assertEqual(self.res(None, {'test_timeout_s': 'nonsense'}), (900, 'fallback'))

    def test_contract_bounds(self):
        for bad in (59, 3601, True, '900', None):
            self.assertEqual(self.res({'verify_timeout_s': bad}, {'test_timeout_s': 700}), (700, 'project'), bad)
        self.assertEqual(self.res({'verify_timeout_s': 60}, {})[0], 60)
        self.assertEqual(self.res({'verify_timeout_s': 3600}, {})[0], 3600)

    def test_auto_from_fake_history(self):
        self.assertIsNone(td.auto_limit('core', self.d, NOW))              # no data: use the fallback
        self.assertEqual(self.res({}, {'test_timeout_s': 'auto'}), (900, 'fallback'))
        for _ in range(5):
            self.add(150)
        self.assertEqual(td.auto_limit('core', self.d, NOW), 600)          # 3 × 150 = 450 < 600
        self.add(250, age=8 * 86400)                               # older than 7 days: does not count
        for _ in range(5):
            self.add(250)
        self.assertEqual(td.auto_limit('core', self.d, NOW), 780)          # p90 of 250 → 750 → rounded up to 13 minutes

    def test_auto_counts_only_this_projects_test_step(self):
        for _ in range(5):
            self.add(200, project='core')
            self.add(350, step='verify')                           # verify does not count
            self.add(500, project='other')                         # other projects do not count
        self.assertEqual(self.res({}, {'test_timeout_s': 'auto'}), (600, 'project auto'))
        self.assertEqual(td.resolve({}, {'test_timeout_s': 'auto'}, logs=self.d, now=NOW, name='other'), (1500, 'project auto'))


class TestContractValidation(unittest.TestCase):
    def paths(self, errs):
        return [e['path'] for e in errs]

    def test_ok_and_absent(self):
        self.assertEqual(requests.problems(verify_timeout_s=1200, verify_timeout_why='browser tests need 15 min'), [])
        self.assertEqual(requests.problems(), [])

    def test_bad(self):
        self.assertEqual(self.paths(requests.problems(verify_timeout_s=30, verify_timeout_why='x')), ['contract.verify_timeout_s'])
        self.assertEqual(self.paths(requests.problems(verify_timeout_s=4000, verify_timeout_why='x')), ['contract.verify_timeout_s'])
        self.assertEqual(self.paths(requests.problems(verify_timeout_s='900', verify_timeout_why='x')), ['contract.verify_timeout_s'])
        self.assertEqual(self.paths(requests.problems(verify_timeout_s=900)), ['contract.verify_timeout_why'])
        self.assertEqual(self.paths(requests.problems(verify_timeout_s=900, verify_timeout_why='a\nb')), ['contract.verify_timeout_why'])
        self.assertEqual(self.paths(requests.problems(verify_timeout_why='x')), ['contract.verify_timeout_why'])


class TestRunnerPassesLimit(unittest.TestCase):
    def launch(self, step, contract=None, project=None):
        st = {'id': 'q1', 'step': step, 'round': 1}
        task = {'contract': contract or {}}
        seen = {}
        with mock.patch.object(qr, 'Popen', side_effect=lambda *a, **k: seen.update(k) or mock.Mock(pid=1)), \
             mock.patch.object(qr, '_proj', return_value=dict({'test': 'tests/run.sh'}, **(project or {}))), \
             mock.patch.object(qr, 'STEPS', {step: lambda st, *a: qr.launch(st, ['true'], now=NOW)}), \
             mock.patch.object(qr, 'save'):
            qr.advance(st, task, {}, now=NOW)
        return st, (seen.get('env') or {}).get('AVALON_TEST_TIMEOUT_S')

    def test_contract_wins_and_env_passed(self):
        st, env = self.launch('test', {'verify_timeout_s': 1800, 'verify_timeout_why': 'slow'}, {'test_timeout_s': 700})
        self.assertEqual((env, st['test_limit']), ('1800', {'s': 1800, 'from': 'contract'}))
        self.assertEqual(qr._test_poll_s(st), 1800)                # the scheduler stops at the limit
        self.assertEqual(qr.limit_text(st), 'limit 1800 s (contract)')

    def test_project_and_fallback(self):
        st, env = self.launch('verify', None, {'test_timeout_s': 700})
        self.assertEqual((env, st['test_limit']['from']), ('700', 'project'))
        self.assertEqual(qr._test_poll_s(st), 700)
        self.assertEqual(qr._test_poll_s({}), qr.TEST_S)
        self.assertEqual(qr.limit_text(st, '; '), '; limit 700 s (project)')
        st, env = self.launch('test')
        self.assertEqual((env, st['test_limit']['from']), ('900', 'fallback'))
        self.assertEqual(qr.limit_text(st), 'limit 900 s (fallback)')     # the fallback names its source too

    def test_stage_record_carries_limit(self):
        st = {'id': 'q2', 'step': 'test', 'round': 1, 'test_limit': {'s': 900, 'from': 'fallback'}, 'started': NOW}
        qr._CTX['q2'] = {'step': 'test', 'log': None, 'step_started': NOW, 'round': 1}
        with mock.patch.object(qr, '_emit_outcome'), mock.patch.object(qr.observability, 'step'):
            qr._record(st, 'ok', now=NOW + 5)
        self.assertEqual((st['stages'][-1]['limit_s'], st['stages'][-1]['limit_from']), (900, 'fallback'))

    def test_other_steps_untouched(self):
        st, env = self.launch('build')
        self.assertIsNone(env)
        self.assertNotIn('test_limit', st)


class TestRunShReadsEnv(unittest.TestCase):
    def repo(self, files=()):
        d = tempfile.mkdtemp(prefix='tt-runsh-')
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, 'tests'))
        for name, body in files:
            with open(os.path.join(d, 'tests', name), 'w') as f:
                f.write(body)
        return d

    def run_sh(self, env_value, files=(('test_none.py', ''),)):
        """Run test files in a temporary repository with the same run.sh and print the limit it used."""
        d = self.repo(files)
        p = os.path.join(d, 'tests', 'run.sh')
        open(p, 'w').write(open(os.path.join(ROOT, 'tests', 'run.sh')).read().replace('exit $rc', 'echo "LIM=$LIM"; exit $rc'))
        env = _util.safe_env(d, **({'AVALON_TEST_TIMEOUT_S': env_value} if env_value is not None else {}))
        return subprocess.run(['bash', p, *('tests/' + n for n, _ in files)], env=env, capture_output=True, text=True, timeout=60)

    def test_env_and_fallback(self):
        self.assertIn('LIM=900', self.run_sh(None).stdout)        # not set: the default number
        self.assertIn('LIM=1500', self.run_sh('1500').stdout)
        self.assertIn('LIM=900', self.run_sh('abc').stdout)

    def test_one_deadline_for_all_selected_files(self):
        slow = 'import time, unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        time.sleep(2)\n'
        t0 = time.time()
        r = self.run_sh('3', (('test_a.py', slow), ('test_b.py', slow)))
        self.assertEqual(r.returncode, 124, r.stderr)               # 2 + 2 seconds > the 3-second limit: the whole run counts as a timeout
        self.assertLess(time.time() - t0, 6)

    def test_util_reads_limit_before_clearing_env(self):
        code = 'import sys; sys.path.insert(0, sys.argv[1]); import _util, os; print(_util._dump_after(_util._limit_s()), os.environ.get("AVALON_TEST_TIMEOUT_S"))'
        env = _util.safe_env(self.repo(), AVALON_TEST_TIMEOUT_S='1200')
        r = subprocess.run([sys.executable, '-c', code, os.path.join(ROOT, 'tests')], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stdout.split(), ['1180', 'None'], r.stderr)
        self.assertEqual((_util._limit_s('abc'), _util._dump_after(60), _util._dump_after(30)), (900, 40, 15))


class TestOldBranchHarness(unittest.TestCase):
    OLD = 'cd "$(dirname "$0")"\nHOME="$T" timeout 900 python3 -m unittest discover\n'

    def wt(self, body):
        d = tempfile.mkdtemp(prefix='tt-wt-')
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, 'tests'))
        open(os.path.join(d, 'tests', 'run.sh'), 'w').write(body)
        return d

    def test_old_run_sh_gets_runner_limit(self):
        wt, st = self.wt(self.OLD), {'id': 'qold'}
        with mock.patch.object(qr, '_wt_path', return_value=wt):
            cmd = qr._harness_cmd(st, 'tests/run.sh tests/test_a.py')
        self.assertTrue(cmd.startswith('PYTHONPATH=') and cmd.endswith('run.sh tests/test_a.py'), cmd)
        d = cmd.split()[0].split('=', 1)[1]
        body = open(os.path.join(d, 'run.sh')).read()
        self.assertIn(f'cd {os.path.join(wt, "tests")}', body)
        self.assertIn('timeout "$AVALON_TEST_TIMEOUT_S" python3', body)
        old_util = 'import faulthandler, time\nfaulthandler.dump_traceback_later(880, exit=True)\ntime.sleep(5)\n'
        r = subprocess.run([sys.executable, '-c', old_util], env=dict(os.environ, PYTHONPATH=d, AVALON_TEST_TIMEOUT_S='3'),
                           capture_output=True, text=True, timeout=30)
        self.assertIn('Timeout', r.stderr)                          # an old branch's 880 seconds become 20 seconds before the limit (here 1)

    def test_new_run_sh_and_other_commands_untouched(self):
        with mock.patch.object(qr, '_wt_path', return_value=self.wt('LIM="${AVALON_TEST_TIMEOUT_S:-900}"\n')):
            self.assertEqual(qr._harness_cmd({'id': 'q'}, 'tests/run.sh'), 'tests/run.sh')
        with mock.patch.object(qr, '_wt_path', return_value=self.wt(self.OLD)):
            self.assertEqual(qr._harness_cmd({'id': 'q'}, 'make test'), 'make test')

    def test_a_run_sh_that_links_out_of_the_work_copy_is_not_read(self):
        """The runner reads it outside the sandbox and would copy a hidden file into a folder that the tests can read."""
        secret = os.path.join(self.wt(''), 'hidden')
        with open(secret, 'w') as f:
            f.write(self.OLD)
        for kind in ('file', 'folder', 'work copy', 'gone'):
            wt = self.wt(self.OLD)
            sh = os.path.join(wt, 'tests', 'run.sh')
            if kind in ('file', 'gone'):
                os.remove(sh)
                os.symlink(secret + ('-gone' if kind == 'gone' else ''), sh)
            elif kind == 'folder':
                shutil.rmtree(os.path.dirname(sh))
                os.symlink(os.path.dirname(self.wt(self.OLD) + '/tests/run.sh'), os.path.dirname(sh))
            else:
                os.symlink(self.wt(self.OLD), wt := wt + '-link')
                self.addCleanup(os.remove, wt)
            with self.subTest(kind), mock.patch.object(qr, '_wt_path', return_value=wt), mock.patch.object(qr, 'state_dir') as made:
                self.assertEqual(qr._harness_cmd({'id': 'q'}, 'tests/run.sh'), 'tests/run.sh')
                made.assert_not_called()

    def test_baseline_on_old_main_gets_runner_limit(self):
        base, launched = tempfile.mkdtemp(prefix='tt-base-'), []
        self.addCleanup(shutil.rmtree, base, True)
        os.makedirs(os.path.join(base, 'baseline-qb', 'tests'))
        open(os.path.join(base, 'baseline-qb', 'tests', 'run.sh'), 'w').write(self.OLD)     # run.sh from before this feature
        st, ok = {'id': 'qb', 'merge_sha': 'abc', 'step': 'verify'}, mock.Mock(returncode=0, stdout='', stderr='')
        with mock.patch.object(qr, 'run', return_value=ok), mock.patch.object(qr, '_note'), mock.patch.object(qr, 'save'), \
                mock.patch.object(qr.paths, 'WORKTREES', base), mock.patch.object(qr, 'state_dir', side_effect=lambda *a: tempfile.mkdtemp(dir=base)), \
                mock.patch.object(qr, '_with_cpu', side_effect=lambda st, cfg, now, go: go(None)), mock.patch.object(qr, '_act'), \
                mock.patch.object(qr, 'launch', side_effect=lambda st, cmd, **k: launched.append(cmd)):
            qr._verify_run(st, {}, NOW, 'baseline', ['test_x'])
        self.assertEqual(launched[0][:2], ['bash', '-c'], launched)
        body = open(launched[0][2].split()[0].split('=', 1)[1] + '/run.sh').read()
        self.assertIn('timeout "$AVALON_TEST_TIMEOUT_S" python3', body)
        self.assertIn(f'cd {os.path.join(base, "baseline-qb", "tests")}', body)


class TestCli(unittest.TestCase):
    def test_submit_flags(self):
        got = {}
        argv = ['requests.py', 'submit', 'r1', '--title', 't', '--note', 'n', '--origin', 'conversation',
                '--verify-timeout-s', '1200', '--verify-timeout-why', 'browser tests are slow']
        with mock.patch.object(sys, 'argv', argv), mock.patch.object(requests, 'submit', side_effect=lambda **k: got.update(k) or {}), \
                mock.patch('builtins.print'):
            self.assertEqual(requests.main(), 0)
        self.assertEqual((got['verify_timeout_s'], got['verify_timeout_why']), (1200, 'browser tests are slow'))


if __name__ == '__main__':
    unittest.main()
