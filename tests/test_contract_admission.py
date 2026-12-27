"""Card admission content checks (docs/contract-admission.md): wide scope, related tests, overlap preview, typo paths;
plus the scope step letting a card edit (not delete or skip) its related tests. Uses this checkout and temporary git repos."""
import _util
import json, os, shutil, subprocess, tempfile, unittest
from unittest import mock

import quest_runner as qr

requests = _util.load('ca_requests', f'{_util.CORE}/orchestration/requests.py')
WIRING = 'tests/test_model_matrix_wiring.py'


class Admission(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.backlog = os.path.join(self.tmp, 'tasks.json')

    def tasks(self, *tasks):
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': list(tasks)}, f)

    def test_whole_docs_without_reason_refused_with_candidates(self):
        errs = requests.problems(allowed_paths=['docs/'], title='test selection', done_when='docs say how tests are selected')
        self.assertEqual(len(errs), 1)
        self.assertIn('whole directory', errs[0]['message'])
        self.assertIn('docs/test-selection.md', errs[0]['hint'])
        self.assertEqual(errs[0]['hint'].split('likely: ')[1].split(')')[0].count(','), 4)       # five candidates
        self.assertEqual(requests.problems(allowed_paths=['docs/'], wide_scope_why='renaming a term across every page'), [])
        self.assertTrue(requests.problems(allowed_paths=['docs/'], wide_scope_why='two\nlines'))

    def test_small_directory_accepted_eleven_files_refused(self):
        self.assertEqual(requests.problems(allowed_paths=['orchestration/rules/']), [])     # a Python package: one import unit, up to 20
        errs = requests.problems(allowed_paths=['orchestration/schemas/'])                  # 16 tracked files, not a package
        self.assertRegex(errs[0]['message'], r'with (1[1-9]|[2-9][0-9]+) tracked files')   # the folder grows; >10 is the point

    def test_typo_path_refused_new_file_in_existing_dir_fine(self):
        errs = requests.problems(allowed_paths=['orchestraton/scheduler.py'])
        self.assertIn('probable typo', errs[0]['hint'])
        self.assertIn('probable typo', requests.problems(allowed_paths=['orchestration/docsx/example.py'])[0]['hint'])  # parent missing
        self.assertEqual(requests.problems(allowed_paths=['orchestration/brand_new.py', 'tests/test_brand_new.py']), [])

    def test_quest_runner_scope_lists_wiring_test(self):
        res = requests.admission(['orchestration/quest_runner.py'], backlog_path=self.backlog)
        self.assertIn(WIRING, res['related_tests'])
        self.assertNotIn('tests/test_contract_admission.py', requests.admission(['tests/'], extras=True, wide_scope_why='x',
                                                                                  backlog_path=self.backlog)['related_tests'])

    def test_overlap_preview_names_running_card_never_refuses(self):
        self.tasks({'id': 'run1', 'title': 'runner fix', 'status': 'running', 'contract': {'allowed_paths': ['orchestration/quest_runner.py']}},
                   {'id': 'done1', 'status': 'done', 'contract': {'allowed_paths': ['orchestration/quest_runner.py']}},
                   {'id': 'doc1', 'status': 'todo', 'contract': {'allowed_paths': ['docs/cli.md']}})
        res = requests.admission(['orchestration/quest_runner.py', 'docs/cli.md'], backlog_path=self.backlog)
        self.assertEqual([(w['id'], w['status'], w['on']) for w in res['would_wait_for']],
                         [('run1', 'running', ['orchestration/quest_runner.py'])])     # docs/*.md is a soft overlap, as in the scheduler
        self.assertEqual(res['problems'], [])

    def test_submit_returns_and_stores_admission(self):
        self.tasks({'id': 'run1', 'title': 'runner fix', 'status': 'running', 'contract': {'allowed_paths': ['orchestration/quest_runner.py']}})
        r = requests.submit('ca01', 'title', 'note', 'Claude Code', state_dir=os.path.join(self.tmp, 'req'), backlog_path=self.backlog,
                            allowed_paths=['orchestration/quest_runner.py'])
        self.assertIn(WIRING, r['related_tests'])
        self.assertEqual(r['would_wait_for'][0]['id'], 'run1')
        task = json.load(open(self.backlog))['tasks'][-1]
        self.assertIn(WIRING, task['contract']['related_tests'])
        argv = ['requests.py', 'submit', 'ca03', '--title', 't', '--note', 'n', '--origin', 'o', '--allowed-path', 'docs/',
                '--wide-scope-why', 'rename a term in every doc']
        with mock.patch('sys.argv', argv), mock.patch.dict(os.environ, {'AVALON_REQUESTS_DIR': os.path.join(self.tmp, 'req')}), \
             mock.patch.object(requests.nightly, 'BACKLOG', self.backlog), mock.patch('builtins.print') as out:
            self.assertEqual(requests.main(), 0)
        printed = json.loads(out.call_args[0][0])
        self.assertEqual((printed['related_tests'], printed['would_wait_for'], printed['warnings']), ([], [], []))
        self.assertEqual(printed['contract']['wide_scope_why'], 'rename a term in every doc')
        with self.assertRaisesRegex(ValueError, 'whole directory'):
            requests.submit('ca02', 'title', 'note', 'Claude Code', state_dir=os.path.join(self.tmp, 'req'), backlog_path=self.backlog,
                            allowed_paths=['docs/'])

    def test_guessed_scope_is_the_named_file_and_checked(self):
        self.tasks({'id': 'run1', 'title': 'sched', 'status': 'running', 'contract': {'allowed_paths': ['orchestration/scheduler.py']}})
        r = requests.submit('ca04', 't', '修正 orchestration/scheduler.py 的排序', 'Claude Code', state_dir=os.path.join(self.tmp, 'req'),
                            backlog_path=self.backlog)
        self.assertEqual(r['contract']['allowed_paths'], ['orchestration/scheduler.py'])
        self.assertIn('tests/test_scheduler.py', r['related_tests'])
        self.assertEqual(r['would_wait_for'][0]['id'], 'run1')
        with self.assertRaisesRegex(ValueError, 'whole directory'):
            requests.submit('ca05', 't', 'rewrite docs/ pages', 'Claude Code', state_dir=os.path.join(self.tmp, 'req'), backlog_path=self.backlog)

    def test_a_test_that_names_a_non_python_file_is_related(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        subprocess.run(['git', '-C', d, 'init', '-q', '-b', 'main'], check=True, capture_output=True)
        subprocess.run(['git', '-C', d, 'config', 'user.email', 'a@b'], check=True, capture_output=True)
        subprocess.run(['git', '-C', d, 'config', 'user.name', 'a'], check=True, capture_output=True)
        os.makedirs(f'{d}/data'), os.makedirs(f'{d}/tests')
        with open(f'{d}/data/a.json', 'w') as f:
            f.write('{}\n')
        with open(f'{d}/tests/test_names.py', 'w') as f:
            f.write('TARGET = "data/a.json"\n')
        with open(f'{d}/tests/test_base.py', 'w') as f:
            f.write('open("a.json")\n')
        with open(f'{d}/tests/test_other.py', 'w') as f:
            f.write('open("data.json")\nopen("xa.json")\nopen("a.json.bak")\n')
        subprocess.run(['git', '-C', d, 'add', '-A'], check=True, capture_output=True)
        subprocess.run(['git', '-C', d, 'commit', '-qm', 'base'], check=True, capture_output=True)
        self.assertEqual(requests.admission(['data/a.json'], root=d, backlog_path=self.backlog)['related_tests'],
                         ['tests/test_base.py', 'tests/test_names.py'])
        self.assertEqual(requests.admission(['data/'], root=d, backlog_path=self.backlog)['related_tests'], [])

    def test_api_cards_get_no_related_tests(self):
        requests.submit('ca06', 't', 'n', 'api:x', state_dir=os.path.join(self.tmp, 'req'), backlog_path=self.backlog,
                        allowed_paths=['orchestration/scheduler.py'], api={'source': 'api', 'digest': 'd'})
        self.assertNotIn('related_tests', json.load(open(self.backlog))['tasks'][-1]['contract'])


class RelatedTestsScope(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.enterContext(mock.patch.object(qr, 'MAIN', self.d))
        self.enterContext(mock.patch.object(qr, 'BACKLOG', os.path.join(self.d, 'tasks.json')))      # none: never the one of this checkout
        self.g('init', '-q', '-b', 'main')
        self.g('config', 'user.email', 'a@b'), self.g('config', 'user.name', 'a')
        os.makedirs(f'{self.d}/orchestration'), os.makedirs(f'{self.d}/tests')
        self.w('orchestration/quest_runner.py', 'X = 1\n')
        self.w(WIRING, 'import quest_runner\ndef test_x():\n    assert quest_runner.X == 1\n')
        self.g('add', '-A'), self.g('commit', '-qm', 'base')
        self.g('checkout', '-q', '-b', 'avalon/wt-x')
        self.w('orchestration/quest_runner.py', 'X = 2\n')

    def g(self, *a):
        return subprocess.run(['git', '-C', self.d, *a], capture_output=True, text=True, check=True).stdout

    def w(self, name, text):
        with open(f'{self.d}/{name}', 'w') as f:
            f.write(text)

    def scope(self, **task):
        self.g('add', '-A'), self.g('commit', '-qm', 'x')
        mine = ['orchestration/quest_runner.py']
        task = dict({'id': 't', 'contract': {'allowed_paths': mine, 'related_tests': [WIRING], 'related_for': list(mine)}}, **task)
        st = {'wt': 'wt-x', 'step': 'scope', 'round': 0, 'history': [], 'grade': 'simple', 'max_diff': 100, 'id': 't'}
        with mock.patch.object(qr, 'removed_tests', return_value=[]), \
             mock.patch.object(qr, 'hardcode_check', return_value=None), mock.patch.object(qr, 'engine_privacy_check', return_value=None), \
             mock.patch.object(qr, '_retry', return_value={'a': 'retry'}) as rt, \
             mock.patch.object(qr, 'park', return_value={'a': 'park'}) as pk, \
             mock.patch.object(qr, 'climb', return_value={'a': 'climb'}) as cl, \
             mock.patch.object(qr, 'launch'), mock.patch.object(qr, 'save'):
            qr._step_scope(st, task, {}, None, 0)
        return rt, pk, cl, st

    def test_edit_of_related_test_accepted_and_logged(self):
        self.w(WIRING, 'import quest_runner\ndef test_x():\n    assert quest_runner.X == 2\n')
        rt, pk, cl, st = self.scope()
        rt.assert_not_called(), pk.assert_not_called(), cl.assert_not_called()
        self.assertEqual(st['step'], 'test')
        self.assertIn(('related-tests-used', WIRING), [(h['event'], h.get('detail')) for h in st['history']])

    def test_deleting_related_test_refused(self):
        self.g('rm', '-q', WIRING)
        rt, pk, cl, st = self.scope()
        self.assertIn('not deleted', rt.call_args[0][3])

    def test_skip_marker_refused(self):
        self.w(WIRING, 'import quest_runner, unittest\n@unittest.skip("later")\ndef test_x():\n    assert quest_runner.X == 1\n')
        rt, pk, cl, st = self.scope()
        self.assertIn('skip markers', rt.call_args[0][3])

    def test_related_tests_void_after_scope_change_or_on_api_cards(self):
        self.w(WIRING, 'import quest_runner\ndef test_x():\n    assert quest_runner.X == 2\n')
        moved = {'allowed_paths': ['orchestration/quest_runner.py', 'docs/cli.md'], 'related_tests': ['tests/test_not_the_one.py'],
                 'related_for': ['orchestration/quest_runner.py']}             # avalon apply changed the scope after admission
        rt, pk, cl, st = self.scope(contract=moved)                           # new scope: tests that import quest_runner may be edited
        rt.assert_not_called(), pk.assert_not_called(), cl.assert_not_called()
        self.assertEqual(st['step'], 'test')
        self.assertIn(WIRING, [h.get('detail') for h in st['history'] if h['event'] == 'related-tests-used'])
        self.g('reset', '-q', '--soft', 'HEAD~1')
        self.assertIn(WIRING, self.scope(source='api', api={'token': None, 'trust': 'owner'})[2].call_args[0][3])
        self.g('reset', '-q', '--soft', 'HEAD~1')
        rt, pk, cl, st = self.scope(source='api')                              # no known token: no paths to grow into, so it parks
        rt.assert_not_called(), cl.assert_not_called()
        self.assertIn(WIRING, pk.call_args[0][1])

    def test_unrelated_test_still_out_of_scope(self):
        self.w('tests/test_other.py', 'def test_y(): pass\n')
        rt, pk, cl, st = self.scope()
        self.assertIn('tests/test_other.py', cl.call_args[0][3])


if __name__ == '__main__':
    unittest.main()
