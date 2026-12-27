"""The scope step sends a branch back that deletes tests without permission; the closing summary counts tests. Temporary git repository."""
import _util  # noqa: F401
import os, shutil, subprocess, tempfile, unittest
from unittest import mock

import quest_runner as qr


class TestGuard(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.enterContext(mock.patch.object(qr, 'MAIN', self.d))
        self.g('init', '-q', '-b', 'main')
        self.g('config', 'user.email', 'a@b'), self.g('config', 'user.name', 'a')
        os.mkdir(f'{self.d}/tests')
        self.w('tests/test_a.py', 'def test_one(): pass\ndef test_two(): pass\n')
        self.w('tests/test_b.py', 'def test_three(): pass\n')
        self.commit('base')
        self.base = self.g('rev-parse', 'HEAD').strip()
        self.g('checkout', '-q', '-b', 'avalon/wt-x')
        self.st = {'wt': 'wt-x', 'step': 'scope', 'round': 0, 'history': []}

    def g(self, *a):
        return subprocess.run(['git', '-C', self.d, *a], capture_output=True, text=True, check=True).stdout

    def w(self, name, text):
        with open(f'{self.d}/{name}', 'w') as f:
            f.write(text)

    def commit(self, m):
        self.g('add', '-A'), self.g('commit', '-qm', m)

    def check(self, **c):
        return qr.removed_tests(self.st, {'contract': c})

    def test_deleted_test_listed(self):
        self.w('tests/test_a.py', 'def test_one(): pass\n'); self.commit('x')
        self.assertEqual(self.check(), ['test_two'])

    def test_deleted_file(self):
        self.g('rm', '-q', 'tests/test_b.py'); self.commit('x')
        self.assertIn('tests/test_b.py', self.check())

    def test_moved_test_ok(self):
        self.w('tests/test_a.py', 'def test_one(): pass\n')
        self.w('tests/test_b.py', 'def test_three(): pass\ndef test_two(): pass\n'); self.commit('x')
        self.assertEqual(self.check(), [])

    def test_contract_permits(self):
        self.w('tests/test_a.py', 'def test_one(): pass\n'); self.g('rm', '-q', 'tests/test_b.py'); self.commit('x')
        self.assertEqual(self.check(removes_tests=['test_two', 'tests/test_b.py']), [])
        self.assertTrue(self.check(removes_tests=['test_two']))

    def test_file_permission_not_applied_to_same_name_elsewhere(self):
        self.g('checkout', '-q', 'main')
        self.w('tests/test_a.py', 'def test_dup(): pass\n'); self.w('tests/test_b.py', 'def test_dup(): pass\n'); self.commit('dup')
        self.g('checkout', '-q', '-b', 'avalon/wt-y'); self.st['wt'] = 'wt-y'
        self.g('rm', '-q', 'tests/test_a.py'); self.w('tests/test_b.py', ''); self.commit('x')
        self.assertEqual(self.check(removes_tests=['tests/test_a.py']), ['test_dup'])

    def test_grep_timeout_does_not_block(self):
        real = qr.run

        def slow(cmd, *a, **k):
            if 'grep' in cmd:
                raise subprocess.TimeoutExpired('git', 60)
            return real(cmd, *a, **k)
        with mock.patch.object(qr, 'run', side_effect=slow):
            self.assertEqual(self.check(), [])
            self.assertEqual(qr._tests_delta({'pre_merge': 'a', 'merge_sha': 'b'}), '')
        self.assertEqual(self.st['history'][-1]['event'], 'test-guard-skipped')

    def test_added_only_ok(self):
        self.w('tests/test_c.py', 'def test_new(): pass\n'); self.commit('x')
        self.assertEqual(self.check(), [])

    def test_git_failure_does_not_block(self):
        self.st['wt'] = 'nope'
        self.assertEqual(self.check(), [])
        self.assertEqual(self.st['history'][-1]['event'], 'test-guard-skipped')

    def scope(self, source=None):
        task = {'id': 't', 'source': source, 'contract': {'allowed_paths': ['tests/']}}
        st = dict(self.st, grade='simple', max_diff=100, id='t')
        with mock.patch.object(qr, 'scope_check', return_value=(None, ['tests/test_a.py'])), \
             mock.patch.object(qr, '_retry', return_value={'a': 'retry'}) as rt, \
             mock.patch.object(qr, 'park', return_value={'a': 'park'}) as pk:
            qr._step_scope(st, task, {}, None, 0)
        return rt, pk, st

    def test_step_retry_with_name(self):
        self.w('tests/test_a.py', 'def test_one(): pass\n'); self.commit('x')
        rt, pk, _ = self.scope()
        self.assertIn('test_two', rt.call_args[0][3]); pk.assert_not_called()

    def test_step_heal_parks(self):
        self.w('tests/test_a.py', 'def test_one(): pass\n'); self.commit('x')
        with mock.patch.dict('sys.modules'):
            rt, pk, _ = self.scope('heal')
        pk.assert_called_once(); rt.assert_not_called()

    def test_close_summary_count(self):
        self.w('tests/test_a.py', ''); self.commit('x')
        sha = self.g('rev-parse', 'HEAD').strip()
        self.assertEqual(qr._tests_delta({'pre_merge': self.base, 'merge_sha': sha}), 'tests 3 → 1 | ')
        self.assertEqual(qr._tests_delta({'pre_merge': sha, 'merge_sha': self.base}), '')
        self.assertEqual(qr._tests_delta({'pre_merge': self.base, 'merge_sha': self.base}), '')


if __name__ == '__main__':
    unittest.main()
