"""orchestration/test_select.py: module -> test files map built from imports (ast only)."""
import contextlib
import fcntl
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'orchestration'))
import _util  # noqa: E402,F401  (HOME -> temp first; also holds the shared repo map)
import test_select  # noqa: E402

FILES = {
    'orchestration/base.py': 'X = 1\n',
    'orchestration/mid.py': 'import base\n',
    'orchestration/lonely.py': 'import json\n',
    'orchestration/broken.py': 'def f(:\n',
    'orchestration/pkg/__init__.py': '',
    'orchestration/pkg/inner.py': 'from . import sib\n',
    'orchestration/pkg/sib.py': '',
    'skills/tool/helper.py': 'from mid import *\n',
    'tests/test_direct.py': "import sys\nsys.path.insert(0, '../orchestration')\nimport base\n",
    'tests/test_trans.py': "import sys, os\nsys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'skills', 'tool'))\n"
                           "import helper\n",
    'tests/test_pkg.py': 'from pkg import inner\nimport broken\n',
    'orchestration/tests/test_abs.py': "import sys\nsys.path.insert(0, f'{ROOT}/skills/tool')\nimport helper\n",
    # extra/ is not a folder every import looks in: only the test's own sys.path line leads there
    'extra/far.py': '',
    'tests/test_far.py': "import sys, os\nsys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'extra'))\nimport far\n",
    # dotted names: importing web.<sub> also runs web/__init__.py (and what it imports)
    'orchestration/web/__init__.py': 'import marker\n',
    'orchestration/marker.py': '',
    'orchestration/web/dev.py': '',
    'orchestration/web/cfg.py': '',
    'orchestration/web/kinds.py': 'K = 1\n',
    'tests/test_dot_a.py': 'import web.dev\n',
    'tests/test_dot_b.py': "import importlib\nimportlib.import_module('web.cfg')\n",
    'tests/test_dot_c.py': 'from web.kinds import K\n',
}


class TestSelectMap(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='test-select-')
        for rel, text in FILES.items():
            os.makedirs(os.path.join(cls.tmp, os.path.dirname(rel)), exist_ok=True)
            with open(os.path.join(cls.tmp, rel), 'w') as fh:
                fh.write(text)
        cls.graph, cls.broken = test_select.build(cls.tmp, list(FILES))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def reached(self, rel):
        return test_select.lookup(self.graph, rel, self.tmp)

    def test_direct_import(self):
        self.assertIn('tests/test_direct.py', self.reached('orchestration/base.py'))

    def test_transitive_import(self):
        self.assertEqual(self.reached('orchestration/base.py'),
                         ['orchestration/tests/test_abs.py', 'tests/test_direct.py', 'tests/test_trans.py'])
        self.assertEqual(self.reached('orchestration/mid.py'), ['orchestration/tests/test_abs.py', 'tests/test_trans.py'])

    def test_sys_path_pattern(self):
        # skills/tool is only reachable through the sys.path inserts in the two tests
        self.assertEqual(self.reached('skills/tool/helper.py'), ['orchestration/tests/test_abs.py', 'tests/test_trans.py'])

    def test_sys_path_folder_nothing_else_looks_in(self):
        self.assertEqual(self.reached('extra/far.py'), ['tests/test_far.py'])

    def test_package_and_relative_import(self):
        self.assertEqual(self.reached('orchestration/pkg/sib.py'), ['tests/test_pkg.py'])

    def test_test_reaches_itself_and_lonely_module_has_none(self):
        self.assertEqual(self.reached('tests/test_pkg.py'), ['tests/test_pkg.py'])
        self.assertEqual(self.reached('orchestration/lonely.py'), [])

    def test_dotted_import_reaches_submodule_and_parent_package(self):
        dot = ['tests/test_dot_a.py', 'tests/test_dot_b.py', 'tests/test_dot_c.py']
        self.assertEqual(self.reached('orchestration/web/__init__.py'), dot)
        self.assertEqual(self.reached('orchestration/marker.py'), dot)
        self.assertEqual(self.reached('orchestration/web/dev.py'), ['tests/test_dot_a.py'])
        self.assertEqual(self.reached('orchestration/web/cfg.py'), ['tests/test_dot_b.py'])
        self.assertEqual(self.reached('orchestration/web/kinds.py'), ['tests/test_dot_c.py'])

    def test_unknown_file(self):
        self.assertIsNone(self.reached('orchestration/not_there.py'))

    def test_syntax_error_counts_as_unknown(self):
        self.assertEqual(self.broken, {'orchestration/broken.py'})
        self.assertIsNone(self.reached('orchestration/broken.py'))
        self.assertEqual(self.reached('orchestration/pkg/inner.py'), ['tests/test_pkg.py'])


class TestSelectRules(unittest.TestCase):
    # 10 test files; mod_a reaches 2 of them (20%), mod_b reaches 4 (40%)
    GRAPH = {**{f'tests/test_{i}.py': [f'tests/test_{i}.py'] for i in range(10)},
             'orchestration/mod_a.py': ['tests/test_0.py', 'tests/test_1.py'],
             'orchestration/mod_b.py': [f'tests/test_{i}.py' for i in range(4)],
             'skills/tool/helper.py': []}

    def sel(self, *paths, status='M', **kw):
        return test_select.select([(status, p) for p in paths], self.GRAPH, **kw)

    def assertAll(self, result, word):
        self.assertEqual(result['selected'], 'ALL')
        self.assertIn(word, result['reason'])
        self.assertEqual(result['total'], 10)

    def test_map_selects_reached_tests(self):
        self.assertEqual(self.sel('orchestration/mod_a.py'),
                         {'selected': ['tests/test_0.py', 'tests/test_1.py'], 'total': 10, 'share': 0.2, 'reason': 'map'})

    def test_changed_test_always_added(self):
        self.assertEqual(self.sel('orchestration/mod_a.py', 'tests/test_7.py')['selected'],
                         ['tests/test_0.py', 'tests/test_1.py', 'tests/test_7.py'])
        graph = dict(self.GRAPH, **{'tests/test_9.py': []})   # even if the map does not list it
        self.assertEqual(test_select.select([('A', 'tests/test_9.py')], graph)['selected'], ['tests/test_9.py'])

    def test_share_threshold(self):
        """No fixed share cap any more: a large selection stays a list and the share is reported."""
        result = self.sel('orchestration/mod_b.py', 'tests/test_8.py', 'tests/test_9.py')   # 60%: still a list
        self.assertEqual((len(result['selected']), result['share']), (6, 0.6))
        self.assertFalse(hasattr(test_select, 'SHARE_LIMIT'))

    def test_shared_files_run_all(self):
        """Only the runner and shared files nothing mapped mentions still run all."""
        self.assertAll(self.sel('tests/run.sh'), 'shared file')
        root = tempfile.mkdtemp(prefix='test-select-ref-')
        self.addCleanup(shutil.rmtree, root)
        for path in ('orchestration/nobody.json', 'hub-web/app.js'):
            with self.subTest(path=path):
                self.assertAll(test_select.select([('M', path)], self.GRAPH, root), 'nothing mapped mentions it')

    def test_shared_python_follows_importers(self):
        graph = dict(self.GRAPH, **{'tests/_util.py': ['tests/test_3.py'], 'orchestration/paths.py': ['tests/test_2.py']})
        self.assertEqual(test_select.select([('M', 'tests/_util.py'), ('M', 'orchestration/paths.py')], graph)['selected'],
                         ['tests/test_2.py', 'tests/test_3.py'])

    def test_shared_test_helper_runs_all(self):
        for path in ('tests/helpers.py', 'orchestration/tests/conftest.py', 'tests/fixtures/a.json',
                     'tests/sub/test_x.py'):
            with self.subTest(path=path):
                self.assertAll(self.sel(path), 'test helper')

    def test_tests_that_read_the_whole_tree_come_along_with_program_files(self):
        whole = test_select.WHOLE_TREE[0]
        graph = dict(self.GRAPH, **{whole: [whole]})
        sel = lambda *paths: test_select.select([('M', p) for p in paths], graph)['selected']
        self.assertEqual(sel('orchestration/mod_a.py'), ['tests/test_0.py', 'tests/test_1.py', whole])
        self.assertEqual(sel('skills/tool/helper.py'), [whole])
        self.assertEqual(sel('docs/a.md'), [])
        inner = 'orchestration/tests/test_x.py'                  # a public test file is scanned too
        self.assertEqual(test_select.select([('M', inner)], dict(graph, **{inner: [inner]}))['selected'], [inner, whole])
        self.assertNotIn(whole, self.sel('orchestration/mod_a.py')['selected'])        # not in this repository: not invented

    def test_unknown_runs_all(self):
        for path in ('orchestration/new_mod.py', 'skills/tool/run.sh', 'hub-web/site.css', 'Makefile'):
            with self.subTest(path=path):
                self.assertAll(self.sel(path), 'unknown')

    def test_deleted_or_renamed_runs_all(self):
        self.assertAll(self.sel('orchestration/mod_a.py', status='D'), 'deleted')
        changes = test_select.parse_changes(['R087\torchestration/mod_a.py\torchestration/mod_c.py\n'])
        self.assertEqual(changes, [('R', 'orchestration/mod_a.py'), ('R', 'orchestration/mod_c.py')])
        self.assertAll(test_select.select(changes, self.GRAPH), 'renamed')
        self.assertAll(self.sel('orchestration/gone.py'), 'unknown')   # plain path of a deleted file

    def test_docs_only_is_empty_not_unknown(self):
        result = self.sel('docs/test-selection.md', 'design/mock.png', 'README.md', 'tests/README.md')
        self.assertEqual(result['selected'], [])
        self.assertIn('non-code', result['reason'])
        self.assertEqual(self.sel('docs/a.md', 'orchestration/mod_a.py')['reason'], 'map')

    def test_no_code_reached_is_empty(self):
        self.assertEqual(self.sel('skills/tool/helper.py')['selected'], [])


class TestSelectReferences(unittest.TestCase):
    """A data file (scheduler.json) selects the tests reaching the files that name it, not ALL."""
    FILES = {
        'orchestration/scheduler.json': '{}\n',
        'orchestration/sched.py': "import os\nCFG = os.path.join(os.path.dirname(__file__), 'scheduler.json')\n",
        'orchestration/schema_check.py': "SCHEMA_DIR = 'schemas'\ndef load(kind):\n    return f'{SCHEMA_DIR}/{kind}.json'\n",
        'orchestration/schemas/plans.json': '{}\n',
        'orchestration/other.py': 'X = 1\n',
        'orchestration/owners.json': '{"orchestration/scheduler.json": "core"}\n',
        'hub-web/page.html': '<script src="lib.js"></script>\n',
        'hub-web/lib.js': '',
        'hub-web/shots.py': "PAGE = 'page.html'\n",
        'hub-web/deploy.sh': 'cp page.html /x\n',
        'hub-web/solo.html': '',
        'hub-web/tool.js': '',
        'tests/fixtures/scheduler.json': '{}\n',
        'tests/_util.py': "def fixture_config(name='scheduler.json'):\n    return 'fixtures/' + name\n",
        'tests/test_sched.py': 'import sched\nimport _util\n',
        'tests/test_reads.py': "import json\njson.load(open('orchestration/scheduler.json'))\nimport _util\n",
        'tests/test_other.py': 'import other\nimport _util\n',
        'tests/test_schema.py': 'import schema_check\n',
        'tests/test_shots.py': 'import shots\n',
        'hub-web/quality/grab.py': 'X = 1\n',
        'tests/test_grab.py': "import importlib.util, os\n"
                              "spec = importlib.util.spec_from_file_location('grab', os.path.join('hub-web', 'quality', 'grab.py'))\n",
    }

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix='test-select-ref-')
        for rel, text in cls.FILES.items():
            os.makedirs(os.path.join(cls.root, os.path.dirname(rel)), exist_ok=True)
            with open(os.path.join(cls.root, rel), 'w') as fh:
                fh.write(text)
        cls.graph, _ = test_select.build(cls.root, [f for f in cls.FILES if f.endswith('.py')])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root)
        test_select._TEXTS.pop(cls.root, None)

    def sel(self, path):
        return test_select.select([('M', path)], self.graph, self.root)

    def test_scheduler_json_selects_tests_that_read_it(self):
        result = self.sel('orchestration/scheduler.json')
        # the helper's 'scheduler.json' is the frozen copy in tests/fixtures/, so test_other is not pulled in
        self.assertEqual(result['selected'], ['tests/test_reads.py', 'tests/test_sched.py'])
        self.assertEqual((result['reason'], result['total']), ('map + references', 6))

    def test_schema_folder_named_by_loader(self):
        self.assertEqual(self.sel('orchestration/schemas/plans.json')['selected'], ['tests/test_schema.py'])

    def test_script_follows_the_page_that_loads_it(self):
        self.assertEqual(self.sel('hub-web/solo.html')['selected'], 'ALL')   # nothing names it
        self.assertEqual(self.sel('hub-web/lib.js')['selected'], 'ALL')      # page.html is also named by a shell script
        os.remove(os.path.join(self.root, 'hub-web/deploy.sh'))
        test_select._TEXTS.pop(self.root, None)
        self.addCleanup(test_select._TEXTS.pop, self.root, None)
        self.assertEqual(self.sel('hub-web/lib.js')['selected'], ['tests/test_shots.py'])

    def test_module_loaded_by_path_selects_its_loader(self):
        # no import edge reaches grab.py; the test loads it with spec_from_file_location
        self.assertEqual(self.graph['hub-web/quality/grab.py'], [])
        self.assertEqual(self.sel('hub-web/quality/grab.py')['selected'], ['tests/test_grab.py'])

    def test_report_keeps_verified_section_without_records(self):
        r = {'source': 'git history only (x)', 'days': 30, 'cards': 1, 'checked': 1, 'median': 0.1, 'p90': 0.2,
             'all': 0, 'misses': [], 'unchecked': [], 'not_blamed': 0, 'why_all': {}}
        old = test_select.report(r) + '\n' + test_select.VERIFIED + '\n\n- checked 251, misses 0\n'
        self.assertIn('- checked 251, misses 0', test_select.report(r, old))
        self.assertNotIn(test_select.VERIFIED, test_select.report(dict(r, source='quest-runs records'), old))


class TestSelectCli(unittest.TestCase):
    """The commands go through test_select.main in this process (the code `python3 test_select.py ...` runs), with the
    real repo's import map built once (shared with test_size_budget, tests/_util.py repo_graph) instead of once per command in
    a fresh interpreter; test_unknown_prints_unknown still starts the script as a program."""
    SCRIPT = os.path.join(HERE, '..', 'orchestration', 'test_select.py')

    @classmethod
    def setUpClass(cls):
        cls.repo_map = _util.repo_graph(test_select)

    def run_cli(self, *args, stdin=''):
        real, repo = test_select.build, os.path.realpath(test_select.REPO)

        def build(root=test_select.REPO, files=None):
            return self.repo_map if files is None and os.path.realpath(root) == repo else real(root, files)
        out, err = io.StringIO(), io.StringIO()
        with unittest.mock.patch.object(test_select, 'build', build), unittest.mock.patch.object(sys, 'stdin', io.StringIO(stdin)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = test_select.main(list(args))
        return subprocess.CompletedProcess(args, rc, out.getvalue(), err.getvalue())

    def test_real_repo_jsonio_reaches_several_tests(self):
        out = self.run_cli('map', 'orchestration/jsonio.py')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertGreater(len(out.stdout.split()), 3)

    def test_select_from_stdin(self):
        out = self.run_cli('select', '--stdin', stdin='docs/x.md\nM\tdesign/y.png\n')
        result = json.loads(out.stdout)
        self.assertEqual(result['selected'], [])
        self.assertGreater(result['total'], 50)

    def test_select_bad_base_runs_all(self):
        out = self.run_cli('select', '--base', 'no-such-ref-xyz')
        self.assertEqual(json.loads(out.stdout)['selected'], 'ALL')

    def test_unknown_prints_unknown(self):
        self.assertEqual(self.run_cli('map', 'no/such/file.py').stdout.strip(), 'unknown')
        prog = subprocess.run([sys.executable, self.SCRIPT], capture_output=True, text=True, timeout=120)   # as a program:
        self.assertEqual((prog.returncode, prog.stdout), (2, ''))       # no command -> usage on stderr, exit 2 (no map built)
        self.assertIn('test_select.py', prog.stderr)


class TestRunShFileList(unittest.TestCase):
    """tests/run.sh with a list of files, on a small fake test folder."""
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='runsh-')
        for rel, body in {'tests/test_a.py': 'ok', 'tests/test_b.py': 'bad',
                          'orchestration/tests/test_c.py': 'ok'}.items():
            os.makedirs(os.path.join(cls.tmp, os.path.dirname(rel)), exist_ok=True)
            name = os.path.basename(rel)[5:-3]
            code = 'self.assertEqual(1, 2)' if body == 'bad' else 'pass'
            with open(os.path.join(cls.tmp, rel), 'w') as fh:
                fh.write(f'import unittest\nclass T{name}(unittest.TestCase):\n    def test_x(self):\n        {code}\n')
        shutil.copy(os.path.join(HERE, 'run.sh'), os.path.join(cls.tmp, 'tests', 'run.sh'))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_sh(self, *args):
        return subprocess.run(['bash', os.path.join(self.tmp, 'tests', 'run.sh'), *args],
                              capture_output=True, text=True, timeout=120)

    def test_list_runs_only_listed(self):
        out = self.run_sh('tests/test_a.py', 'orchestration/tests/test_c.py')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stderr.count('Ran 1 test'), 2)

    def test_side_without_files_skipped(self):
        out = self.run_sh('orchestration/tests/test_c.py')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stderr.count('Ran 1 test'), 1)

    def test_failing_listed_file_fails(self):
        self.assertNotEqual(self.run_sh('tests/test_b.py').returncode, 0)

    def test_missing_file_fails(self):
        out = self.run_sh('tests/test_nope.py')
        self.assertNotEqual(out.returncode, 0)
        self.assertIn('test_nope.py', out.stderr)

    def test_no_args_runs_all(self):
        out = self.run_sh()
        self.assertNotEqual(out.returncode, 0)          # test_b fails
        self.assertIn('Ran 2 tests', out.stderr)        # two files on the tests/ side
        self.assertIn('Ran 1 test', out.stderr)

    def test_file_list_preserves_order_across_directories(self):
        out = self.run_sh('-v', 'orchestration/tests/test_c.py', 'tests/test_a.py')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertLess(out.stderr.index('test_c.Tc.test_x'), out.stderr.index('test_a.Ta.test_x'))

    def test_class_target_runs_only_named_classes(self):
        p = os.path.join(self.tmp, 'tests', 'test_cls.py')
        with open(p, 'w') as fh:
            fh.write('import unittest\nclass Ok(unittest.TestCase):\n    def test_ok(self): pass\n'
                     'class Bad(unittest.TestCase):\n    def test_bad(self): self.fail("should not run")\n')
        self.addCleanup(os.remove, p)
        out = self.run_sh('tests/test_cls.py::Ok')
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn('Ran 1 test', out.stderr)
        self.assertNotEqual(self.run_sh('tests/test_cls.py::').returncode, 0)


class TestBranchStep(unittest.TestCase):
    """quest_runner: the branch test step runs only the selected tests (core); everything else is unchanged."""

    def setUp(self):
        import quest_runner
        self.qr, self.tmp, self.calls = quest_runner, tempfile.mkdtemp(), []
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.st = {'id': 'q1', 'step': 'test', 'round': 2, 'wt_path': self.tmp}
        for name, fake in (('launch', lambda st, cmd, **kw: self.calls.append(cmd)),
                           ('state_dir', lambda *sub: self.tmp), ('_base', lambda st: 'main'),
                           ('_with_cpu', lambda st, cfg, now, fn: fn(None))):
            p = unittest.mock.patch.object(quest_runner, name, fake)
            p.start()
            self.addCleanup(p.stop)

    def branch_run(self, result=None, error=None, project=None):
        st = dict(self.st, **({'project': project} if project else {}))
        with unittest.mock.patch.object(test_select, 'branch', side_effect=error, return_value=result) as sel:
            self.qr._launch_tests(st, [], 1000)
        rec = os.path.join(self.tmp, 'q1.test.r2.1000.select.json')
        return self.calls[-1][-1], sel, json.load(open(rec)) if os.path.exists(rec) else None

    def test_core_gets_file_list(self):
        sh, sel, rec = self.branch_run({'selected': ['tests/test_a.py'], 'total': 9, 'reason': 'map'})
        self.assertEqual(sh, 'tests/run.sh tests/test_a.py')
        sel.assert_called_once_with('main', self.tmp)
        self.assertEqual((rec['selected'], rec['total'], rec['mode'], rec['reason'], rec['started']),
                         (['tests/test_a.py'], 9, 'list', 'map', 1000))
        sh, _, rec = self.branch_run({'selected': [], 'total': 9, 'reason': 'docs'})   # docs only: one quick test
        self.assertEqual(sh, 'tests/run.sh ' + self.qr.QUICK_TEST)
        self.assertEqual(rec['mode'], 'list')

    def test_fallback_keeps_full_command(self):
        sh, _, rec = self.branch_run({'selected': 'ALL', 'total': 9, 'reason': 'shared file: x'})
        self.assertEqual((sh, rec['mode'], rec['reason']), ('tests/run.sh', 'all', 'shared file: x'))
        sh, _, rec = self.branch_run(error=RuntimeError('boom'))
        self.assertEqual((sh, rec['mode']), ('tests/run.sh', 'all'))
        self.assertIn('boom', rec['reason'])

    def test_other_project_unchanged(self):
        pj = {'test': 'python3 -m pytest -q  tests'}
        with unittest.mock.patch.object(self.qr, '_proj', lambda st: pj):
            sh, sel, rec = self.branch_run({'selected': ['tests/test_a.py']}, project='sample-project')
        self.assertEqual(sh, pj['test'])
        sel.assert_not_called()
        self.assertIsNone(rec)

    def test_verify_step_unchanged(self):
        st = dict(self.st, step='verify', history=[])
        with unittest.mock.patch.object(test_select, 'branch') as sel, \
                unittest.mock.patch.object(self.qr, 'main_copy', return_value=(self.tmp, None)):
            self.qr._verify_run(st, {}, 1000, 'rerun', ['test_x'])
        self.assertEqual(self.calls[-1], ['tests/run.sh', '-k', 'test_x'])
        sel.assert_not_called()


class Duration(unittest.TestCase):
    """test_duration: estimate and statistics for runs of selected tests; the health check looks only at the full suite."""

    def setUp(self):
        import test_duration
        self.td, self.dir, self.now = test_duration, tempfile.mkdtemp(), 2_000_000
        self.addCleanup(shutil.rmtree, self.dir)

    def run_(self, i, dur, step='test', sel=None, total=100):
        base = os.path.join(self.dir, f'q{i}.{step}.r1.{self.now - 1000 - i}')
        with open(base + '.log.rc', 'w') as f:
            f.write('0\n')
        os.utime(base + '.log.rc', (self.now - 1000 - i + dur,) * 2)
        if sel is not None:
            with open(base + '.select.json', 'w') as f:
                json.dump({'selected': sel, 'total': total, 'mode': 'all' if sel == 'ALL' else 'list'}, f)

    def test_estimate_missing_data(self):
        self.assertIsNone(self.td.estimate(5, 100, logs=self.dir, now=self.now))
        self.run_(1, 100, step='verify')
        self.assertEqual(self.td.estimate(None, None, logs=self.dir, now=self.now), 100)

    def test_estimate_full_and_partial_share(self):
        for i, d in enumerate((90, 100, 110)):
            self.run_(i, d, sel='ALL' if i else None, step='test' if i else 'verify')
        self.assertEqual(self.td.estimate(100, 100, logs=self.dir, now=self.now), 100)
        self.assertEqual(self.td.estimate(10, 100, logs=self.dir, now=self.now), (100 - self.td.STARTUP_S) * 0.1 + self.td.STARTUP_S)

    def test_check_excludes_selected_runs(self):
        for i in range(5):
            self.run_(i, 400, step='verify')
        for i in range(5, 30):
            self.run_(i, 10, sel=['tests/test_a.py'])
        ok, msg = self.td.check(logs=self.dir, run_sh='/nonexistent', cfg='/nonexistent', now=self.now)
        self.assertFalse(ok, msg)
        self.assertIn('5 runs', msg)
        b = self.td.branch(logs=self.dir, now=self.now)
        self.assertEqual((b['n'], b['share'], b['median'], b['last_full']), (25, 0.01, 10, 400))


class Replay(unittest.TestCase):
    """replay on a small fake history: a real git repo with --no-ff merges plus quest-runs records."""

    def git(self, *a):
        return subprocess.run(['git', '-C', self.root, '-c', 'user.name=t', '-c', 'user.email=t@t', *a],
                              capture_output=True, text=True, check=True).stdout.strip()

    def card(self, wt, path, code):
        self.git('checkout', '-q', '-b', wt, 'main')
        with open(os.path.join(self.root, path), 'w') as fh:
            fh.write(code)
        self.git('add', '-A')
        self.git('commit', '-q', '-m', wt)
        self.git('checkout', '-q', 'main')
        self.git('merge', '-q', '--no-ff', '-m', f"Merge branch '{wt}'", wt)
        return self.git('rev-parse', 'HEAD')

    def record(self, sub, qid, sha, ts, park=''):
        hist = [{'ts': ts, 'event': 'merged', 'detail': sha}] + ([{'ts': ts, 'event': 'park', 'detail': park}] if park else [])
        d = os.path.join(self.state, 'quest-runs', sub)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, f'{qid}.json'), 'w') as fh:
            json.dump({'id': qid, 'merge_sha': sha, 'history': hist}, fh)

    def setUp(self):
        self.root, self.state = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.addCleanup(shutil.rmtree, self.state)
        files = {'orchestration/a.py': 'A = 1\n', 'orchestration/b.py': 'B = 1\n'}
        files.update({f'tests/test_{n}.py': f"import sys\nsys.path.insert(0, 'orchestration')\nimport {m}\n"
                      for n, m in (('a', 'a'), ('b', 'b'), ('c', 'json'), ('d', 'json'), ('e', 'json'))})
        for rel, code in files.items():
            os.makedirs(os.path.join(self.root, os.path.dirname(rel)), exist_ok=True)
            with open(os.path.join(self.root, rel), 'w') as fh:
                fh.write(code)
        self.git('init', '-q', '-b', 'main')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'init')

    def test_replay_finds_miss_hit_and_unchecked(self):
        now = 1_800_000_000
        ok = self.card('wt-1', 'orchestration/a.py', 'A = 2\n')
        miss = self.card('wt-2', 'orchestration/a.py', 'A = 3\n')
        lost = self.card('wt-3', 'orchestration/b.py', 'B = 2\n')
        old = self.card('wt-4', 'orchestration/b.py', 'B = 3\n')
        self.record('parked', 'ok', ok, now - 60, f'tests on main after merge failed (1); reverted {ok}; '
                                                 'last lines: FAIL: test_x (test_a.T.test_x)')
        self.record('parked', 'miss', miss, now - 60, 'tests on main after merge failed twice and pass without this '
                                                     f'merge: test_b.T.test_y; reverted {miss}; ')
        self.record('parked', 'lost', lost, now - 60, f'tests on main after merge timed out; reverted {lost}; ')
        self.record('done', 'old', old, now - 40 * 86400)
        r = test_select.replay(30, self.state, self.root, now)
        self.assertEqual((r['cards'], r['checked'], r['all']), (3, 3, 0))
        self.assertEqual([(c, t) for c, t, _ in r['misses']], [('miss', 'test_b.T.test_y')])
        self.assertEqual([c for c, _ in r['unchecked']], ['lost'])
        self.assertAlmostEqual(r['median'], 0.2)
        text = test_select.report(r)
        self.assertIn('misses: 1', text)
        self.assertIn('could not be checked (not counted as passing): 1', text)

    def test_git_only_counts_reverted_as_unchecked(self):
        sha = self.card('avalon/wt-abc123', 'orchestration/a.py', 'A = 2\n')
        self.card('avalon/wt-def456', 'orchestration/b.py', 'B = 2\n')
        self.git('revert', '--no-edit', '-m', '1', sha)
        r = test_select.replay(30, self.state, self.root, _util.fs_clock())   # commit times are real: the window uses the same clock
        self.assertEqual((r['cards'], r['misses']), (2, []))
        self.assertEqual(sorted(c for c, _ in r['unchecked']), ['abc123', 'def456'])   # no records: nothing counts as passing
        self.assertIn('git history only', r['source'])

    def test_reverted_card_reads_failures_from_verify_log(self):
        # regression (758d3510, 28bf2424e6fd5d38, 75fc0aa7b49bdb28): park note keeps only the log tail, the failing
        # test line ('name (mod.Class.name)' form) is only in quest-runs/logs/<id>.verify.r1.<ts>.log
        now = 1_800_000_000
        hit, miss, gone = (self.card(f'wt-{i}', 'orchestration/a.py', f'A = {i}\n') for i in (5, 6, 7))
        logs = os.path.join(self.state, 'quest-runs', 'logs')
        os.makedirs(logs)
        for qid, sha, tid in (('hit', hit, 'test_a.T.test_x'), ('miss', miss, 'test_b.T.test_y'), ('gone', gone, '')):
            self.record('parked', qid, sha, now - 60, f'tests on main after merge failed (1); reverted {sha}; last lines: OK')
            if tid:
                with open(os.path.join(logs, f'{qid}.verify.r1.{now}.log'), 'w') as fh:
                    fh.write(f'..E\nERROR: {tid.rsplit(".", 1)[1]} ({tid})\n----\nFAILED (errors=1)\n')
        r = test_select.replay(30, self.state, self.root, now)
        self.assertEqual([(c, t) for c, t, _ in r['misses']], [('miss', 'test_b.T.test_y')])
        self.assertEqual([c for c, why in r['unchecked'] if 'verify logs missing' in why], ['gone'])


class BuilderYields(unittest.TestCase):
    """run.sh in a builder copy waits behind ranked claims (real lock and claim files under the temp HOME)."""
    NOW = 1_800_000_000

    def setUp(self):
        import cpu_queue, test_loops
        self.cq, self.tl = cpu_queue, test_loops
        for d in ('claims', 'queue'):
            shutil.rmtree(os.path.join(test_select.slot_dir(), d), True)
            self.addCleanup(shutil.rmtree, os.path.join(test_select.slot_dir(), d), True)   # no claim leaks into later tests
        env =unittest.mock.patch.dict(os.environ, {'AVALON_TEST_LOOP': 'outer'})
        env.start(), self.addCleanup(env.stop)
        for k in ('AVALON_SANDBOX', test_select.ENV):
            os.environ.pop(k, None)
        for p in (unittest.mock.patch.object(test_select, 'limit', return_value=1),
                  unittest.mock.patch.object(test_select, 'can_narrow', return_value=True),
                  unittest.mock.patch.object(test_select, 'narrow', return_value=['narrowed'])):
            p.start(), self.addCleanup(p.stop)
        self.t = [self.NOW]

    def run_builder(self, on_sleep):
        def sleep(s):
            on_sleep()
            self.t[0] += s
        return test_select.acquire([], test_select.REPO, now=lambda: self.t[0], sleep=sleep, say=lambda m: self.said.append(m))

    def test_merge_goes_first_and_builder_ends_selected_at_budget(self):
        held, got, seen, self.said = test_select.take_free(1), [], [], []
        self.cq.claim(None, 'card-m', 'merge', 'P2', None, self.NOW)
        def tick():
            seen.append([c['key'] for c in self.cq.live_claims(None, self.t[0])])
            if len(seen) == 1:
                os.close(held)                               # the slot frees; the builder must not jump the merge
            elif len(seen) == 2 and self.cq.may_take('card-m', None, self.t[0]):
                got.append(test_select.take_free(1))         # the merge step takes it on its tick
                self.cq.drop('card-m')
        mode, args, fd = self.run_builder(tick)
        self.addCleanup(lambda: [os.close(x) for x in got if x is not None])
        self.assertEqual((mode, args, fd), ('selected', ['narrowed'], None))
        self.assertEqual(len(got), 1)
        self.assertIsNotNone(got[0])
        self.assertEqual(seen[0][0], 'card-m')
        self.assertTrue(seen[0][1].startswith('run.sh-'))
        self.assertEqual(self.t[0] - self.NOW, test_select.WAIT_S)
        self.assertIn('queue position 2', self.said[0])
        self.assertEqual(self.cq.live_claims(None, self.t[0]), [])      # its claim is gone

    def test_starved_main_checkout_takes_free_slot_past_step_marker(self):
        """A main-checkout run.sh past cpu_starve_min is first in line: it must take the free slot even though the
        step it outranks left a test_loops marker (else the step yields to it, it waits on the marker: deadlock)."""
        self.said = []
        self.tl._enqueue({'id': 'card-m'}, self.NOW)
        self.addCleanup(self.tl.unqueue, {'id': 'card-m'})
        held = test_select.take_free(1)
        with unittest.mock.patch.object(test_select, 'can_narrow', return_value=False), \
                unittest.mock.patch.object(self.cq, 'starve_min', return_value=1):
            def tick():
                self.assertLess(self.t[0] - self.NOW, 600, 'run.sh never took the free slot')
                self.cq.claim(None, 'card-m', 'test', 'P2', None, max(self.t[0], self.NOW + 1))   # step: each tick
                if self.t[0] - self.NOW >= 60 and held is not None:
                    self.assertFalse(self.cq.may_take('card-m', None, self.t[0]))  # it yields to the starved run.sh
                    os.close(held)
                    tick.freed = True
            tick.freed = False
            mode, _, fd = self.run_builder(lambda: self.assertLess(self.t[0] - self.NOW, 600) if tick.freed else tick())
        self.addCleanup(os.close, fd)
        self.assertEqual(mode, 'slot')
        self.assertLess(self.t[0] - self.NOW, test_select.WAIT_S)

    def test_held_job_is_unaffected_and_leaves_no_claim(self):
        self.cq.claim(None, 'card-m', 'merge', 'P2', None, self.NOW)
        with unittest.mock.patch.dict(os.environ, {test_select.ENV: 'held'}):
            self.assertEqual(test_select.acquire(['-v'], test_select.REPO, now=lambda: self.NOW)[0], 'held')
        self.assertEqual([c['key'] for c in self.cq.live_claims(None, self.NOW)], ['card-m'])

    def test_dead_pid_claim_does_not_block(self):
        p = subprocess.Popen(['true'])
        p.wait()
        self.cq.claim(None, 'gone', 'verify', 'P0', p.pid, self.NOW)
        self.said = []
        mode, _, fd = self.run_builder(lambda: self.fail('should not wait'))
        self.addCleanup(os.close, fd)
        self.assertEqual(mode, 'slot')

    def test_broken_claim_code_falls_back_to_plain_take(self):
        self.said = []
        with unittest.mock.patch.object(self.cq, 'claim', side_effect=OSError('read-only')):
            mode, _, fd = self.run_builder(lambda: self.fail('should not wait'))
        self.addCleanup(os.close, fd)
        self.assertEqual(mode, 'slot')


class SlotProbe(unittest.TestCase):
    """Who holds a slot is read without locking it; a builder's run.sh is never 'held' by a card's slot."""

    def setUp(self):
        p = unittest.mock.patch.object(test_select, 'limit', return_value=2)
        p.start(), self.addCleanup(p.stop)

    def test_held_slots_reads_without_taking_a_lock(self):
        fd = test_select.take_free(2, 'card q1 test')
        self.addCleanup(os.close, fd)
        with unittest.mock.patch.object(test_select.fcntl, 'flock', side_effect=AssertionError('probed by locking')):
            held = test_select._held_slots(2)
        self.assertEqual([m.get('purpose') for m in held.values()], ['card q1 test'])   # the free slot is not listed

    def test_counting_used_slots_never_refuses_a_concurrent_taker(self):
        held = test_select.take_free(2, 'clock_shift.py')        # slot 0 busy, slot 1 free
        self.addCleanup(os.close, held)
        real, refused = test_select.fcntl.flock, []

        def flock(fd, op):           # every lock attempt by the counter is a moment a real taker would get EAGAIN
            refused.append(op)
            return real(fd, op)
        with unittest.mock.patch.object(test_select.fcntl, 'flock', side_effect=flock):
            self.assertEqual(test_select.used(2), 1)                      # the board's cpu count (quest_runner.cpu_used)
        self.assertEqual(refused, [])
        self.assertEqual(test_select.status(2)['used'], 1)
        fd = test_select.take_free(2, 'card q2 test')                   # the free slot is still free to a real taker
        self.assertIsNotNone(fd)
        self.addCleanup(os.close, fd)
        self.assertEqual(test_select.used(2), 2)

    def test_locked_inodes_parses_proc_locks(self):
        with tempfile.NamedTemporaryFile('w', suffix='.locks', delete=False) as f:
            f.write('1: FLOCK  ADVISORY  WRITE 87 00:40:18 0 EOF\n1: -> FLOCK  ADVISORY  WRITE 88 00:40:18 0 EOF\n'
                    '2: POSIX  ADVISORY  WRITE 90 fd:01:77 0 EOF\n')
        self.addCleanup(os.remove, f.name)
        self.assertEqual(test_select._locked_inodes(f.name), {18})
        self.assertIsNone(test_select._locked_inodes(f.name + '.missing'))

    def test_unreadable_proc_locks_never_reports_zero_while_take_is_refused(self):
        import quest_runner
        now = 1_000_000.0
        with contextlib.suppress(OSError):
            os.remove(test_select._last_take_path())
        clock = unittest.mock.patch.object(test_select.time, 'time', return_value=now)
        unreadable = unittest.mock.patch.object(test_select, '_locked_inodes', return_value=None)
        with clock, unreadable:
            self.assertEqual(test_select.used(2), 'unknown')            # no take attempt yet: unknown, not 0
            held = [test_select.take_free(2, 'clock_shift.py'), test_select.take_free(2, 'card q1 test')]
            for fd in held:
                self.addCleanup(os.close, fd)
            self.assertIsNone(test_select.take_free(2, 'card q2 test'))   # every slot refused (EAGAIN)
            with unittest.mock.patch.object(test_select.fcntl, 'flock', side_effect=AssertionError('probed by locking')):
                board = [quest_runner.cpu_used(2), test_select.status(2)['used'], test_select.used(2, now=now + 60)]
            self.assertEqual(board, ['busy', 'busy', 'busy'])
            self.assertEqual(test_select.used(2, now=now + test_select.LAST_TAKE_S + 1), 'unknown')   # old refusal
            self.assertEqual(sorted(m['purpose'] for m in test_select._held_slots(2).values()),
                             ['card q1 test', 'clock_shift.py'])          # live markers still name the holders

    def test_builder_inner_loop_wins_over_ancestor_marker(self):
        card = {'pid': 1, 'start': '1', 'purpose': 'card q1 test'}
        with unittest.mock.patch.dict(os.environ, {}, clear=False), \
                unittest.mock.patch.object(test_select, 'can_narrow', return_value=True), \
                unittest.mock.patch.object(test_select, 'narrow', return_value=['narrowed']), \
                unittest.mock.patch.object(test_select, 'held_by_ancestor', return_value=card) as anc:
            for k in (test_select.ENV, 'AVALON_TEST_LOOP'):
                os.environ.pop(k, None)
            mode, args, fd = test_select.acquire([], test_select.REPO, now=lambda: 0, say=lambda m: None)
        self.assertEqual((mode, args, fd), ('selected', ['narrowed'], None))
        anc.assert_not_called()


class SlotFolderEntries(unittest.TestCase):
    """Builds can write in the slot folder: whatever lies there, the slots work as usual and nothing outside changes."""
    LONG_AGO, SUBS = 1_000_000_000, ('runs', 'queue', 'claims')

    def setUp(self):
        import cpu_queue, test_loops
        self.cq, self.tl = cpu_queue, test_loops
        self.top = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(unittest.mock.patch.dict(os.environ, HOME=os.path.join(self.top, 'home'), AVALON_STATE=os.path.join(self.top, 'state')))
        os.environ.pop('AVALON_SANDBOX', None)
        self.d, self.out, self.n = os.path.join(self.top, 'home/.cache/avalon-cpu-slots'), os.path.join(self.top, 'outside'), 0
        os.makedirs(self.out)
        for name in ('keep', 'wt-a-1-2.json', '.wt-a-1-3.json', 'k.json', 'step-000000001000-q1', f't{7:020d}-1'):     # what clean-up looks for
            with open(os.path.join(self.out, name), 'w') as f:
                f.write('{"since": 5}')
            os.utime(os.path.join(self.out, name), (self.LONG_AGO, self.LONG_AGO))
        self.before = self.outside()

    def outside(self):
        got = {}
        for name in sorted(os.listdir(self.out)):
            with open(os.path.join(self.out, name)) as f:
                got[name] = (f.read(), os.stat(os.path.join(self.out, name)).st_mtime_ns)
        return got

    def put(self, rel, text):
        os.makedirs(os.path.dirname(os.path.join(self.d, rel)), exist_ok=True)
        with open(os.path.join(self.d, rel), 'w') as f:
            f.write(text)

    def plant(self, rel, kind):
        """Put an entry of this kind at rel in the slot folder, in place of what is there."""
        p = os.path.normpath(os.path.join(self.d, rel))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        if os.path.lexists(p):
            os.rename(p, os.path.join(self.top, f'old-{self.n}'))
            self.n += 1
        if kind == 'folder':
            os.makedirs(os.path.join(p, 'full'))
        elif kind == 'pipe':
            os.mkfifo(p)
        elif kind == 'second name':
            os.link(os.path.join(self.out, 'keep'), p)
        elif kind == 'unreadable':
            os.close(os.open(p, os.O_CREAT | os.O_WRONLY, 0))
        else:
            os.symlink(self.out if kind == 'link to folder' else os.path.join(self.out, 'keep' if kind == 'link' else 'new'), p)

    def use(self):
        """Everything the three modules do in the folder, with the results of an ordinary day."""
        test_select.prepare(1)
        fd = test_select.take_free(1, 'card q1 test')
        self.assertIsNotNone(fd)
        self.assertIsNone(test_select.take_free(1))
        self.assertEqual(test_select._held_slots(1)[0]['purpose'], 'card q1 test')
        with open(test_select._last_take_path()) as f:
            self.assertIs(json.load(f)['ok'], False)
        run = test_select.record('slot', '/x/wt-z', [])
        self.assertEqual([r['wt'] for r in test_select.runs()], ['wt-z'])
        self.assertEqual(test_select.status(1), {'limit': 1, 'used': 1, 'runs': {'wt-z': 1}})
        self.tl.save_often(os.path.join(self.top, 'logs'), 'none', lambda text: [], time.time())
        self.assertEqual(self.tl.often(), [])
        ticket = self.tl.join('wt-t')
        self.assertEqual(self.tl.other_waiters(), [(ticket[1], 'wt-t')])
        self.tl._touch(ticket)
        self.tl._enqueue({'id': 'q1'}, 1000)
        self.assertEqual(self.tl.step_waiters(), [(1000, 'q1')])
        with unittest.mock.patch.object(self.cq, 'priority', return_value='P2'):
            self.assertIsNone(self.cq.step_take({'id': 'k', 'cpu_wait': 1000}, 'test', 1, 2000, test_select.take_free)[0])
        self.assertEqual([(c['key'], c['rank']) for c in self.cq.live_claims(now=2000)], [('k', 3)])
        self.cq.settle('k'), self.cq.settle('k')
        self.tl.unqueue({'id': 'q1'}), self.tl.leave(ticket)
        self.assertEqual((self.cq.live_claims(now=2000), self.tl._ls()), ([], []))
        os.close(run), os.close(fd)
        self.assertEqual((test_select.runs(), test_select.used(1)), ([], 0))

    def test_entries_of_another_kind_are_replaced_and_the_outside_stays(self):
        names = ['', 'runs', 'queue', 'claims', 'slot-0.lock', 'slot-0.holder', 'last-take.json', 'often-failed.json', 'claims/k.json',
                 'queue/step-000000001000-q1', 'queue/step-000000001000-k']
        for rel in names:
            for kind in ('link', 'link to folder', 'link to nothing', 'pipe', 'folder', 'second name', 'unreadable'):
                if kind == 'folder' and rel in ('', *self.SUBS) or kind == 'unreadable' and rel == 'queue/step-000000001000-k':
                    continue                            # that is what belongs there; a marker without rights is still the marker of k
                with self.subTest(rel=rel, kind=kind), contextlib.redirect_stderr(io.StringIO()) as err:
                    self.plant(rel, kind)
                    self.use()
                    self.assertEqual(self.outside(), self.before)
                    for name in ('', *self.SUBS):
                        self.assertTrue(stat.S_ISDIR(os.lstat(os.path.join(self.d, name)).st_mode))
                    quiet = kind == 'unreadable' and rel not in ('', *self.SUBS)      # its rights are given back without a word
                    self.assertEqual(err.getvalue().count('test slot folder: '), 0 if quiet else 1, err.getvalue())

    def test_temporary_names_are_never_opened_through_an_existing_entry(self):
        pid, ns = os.getpid(), time.time_ns()
        old = ['slot-0.holder.tmp', f'last-take.json.{pid}.tmp', f'often-failed.json.{pid}.tmp']
        new = [f'{sub}.tmp-{"00" * 8}' for sub in ('', 'claims/', 'queue/')] + [f'runs/.wt-z-{pid}-{ns}.json', f'queue/.t{ns:020d}-{pid}']
        for kind in ('link', 'link to nothing'):
            for rel in old + new:
                self.plant(rel, kind)
            with self.subTest(kind=kind), unittest.mock.patch.object(os, 'urandom', side_effect=lambda n: b'\0' * n), \
                    unittest.mock.patch.object(time, 'time_ns', return_value=ns), contextlib.redirect_stderr(io.StringIO()):
                self.use()
            self.assertEqual(self.outside(), self.before)

    def test_a_folder_swapped_after_the_check_changes_nothing_outside(self):
        real_list, real_new = os.listdir, self.tl._create
        def swap(sub):
            self.plant(sub, 'link to folder')
        def listdir(at):
            got = real_list(at)
            swap(sub)
            return got
        def create(at, name):
            swap(sub)
            return real_new(at, name)
        with contextlib.redirect_stderr(io.StringIO()):
            for sub, scan in (('runs', test_select.runs), ('queue', self.tl.other_waiters), ('queue', lambda: self.tl.unqueue({'id': 'q1'})),
                              ('claims', self.cq.live_claims)):
                scan()                                  # a real folder again
                for name in self.before:                # the same names inside: found by the scan, then looked up again
                    self.put(os.path.join(sub, name), '')
                with unittest.mock.patch.object(os, 'listdir', listdir):
                    scan()
                self.assertEqual(self.outside(), self.before, sub)
            for sub, write in (('queue', lambda: self.tl._enqueue({'id': 'q1'}, 1000)), ('claims', lambda: self.cq.claim(None, 'k', 0, 'P0', None)),
                               ('runs', lambda: os.close(test_select.record('slot', '/x/wt-a', []))), ('queue', lambda: self.tl.leave(self.tl.join('w')))):
                with unittest.mock.patch.object(self.tl, '_create', create):
                    write()
                self.assertEqual(self.outside(), self.before, sub)

    def test_a_scan_reads_on_in_the_folder_that_it_listed(self):
        fd, run, ticket = test_select.take_free(1), test_select.record('slot', '/x/wt-z', []), self.tl.join('wt-t')
        self.addCleanup(lambda: [os.close(x) for x in (fd, run, ticket[0])])
        self.cq.claim(None, 'k', 'test', 'P2', None, 2000)
        real = os.listdir
        for sub, scan, want in (('runs', lambda: [r['wt'] for r in test_select.runs()], ['wt-z']), ('queue', self.tl.other_waiters, [(ticket[1], 'wt-t')]),
                                ('claims', lambda: [c['key'] for c in self.cq.live_claims(now=2000)], ['k'])):
            def listdir(at):
                got = real(at)
                self.plant(sub, 'link to folder')  # noqa: B023
                return got
            with self.subTest(sub=sub), contextlib.redirect_stderr(io.StringIO()), unittest.mock.patch.object(os, 'listdir', listdir):
                self.assertEqual(scan(), want)
        self.assertEqual(self.outside(), self.before)

    def test_a_new_file_that_was_replaced_before_its_rename_is_not_published(self):
        self.cq.claim(None, 'k', 'test', 'P2', None, 2000)
        real = os.fdopen
        def swapped(fd, *a):
            tmp = next(n for n in os.listdir(os.path.join(self.d, 'claims')) if n.startswith('.tmp-'))
            self.plant(f'claims/{tmp}', 'link')
            return real(fd, *a)
        with contextlib.redirect_stderr(io.StringIO()), unittest.mock.patch.object(self.tl.os, 'fdopen', swapped), self.assertRaises(OSError):
            self.tl.write_file(os.path.join(self.d, 'claims', 'k.json'), '{}')
        self.assertEqual([c['key'] for c in self.cq.live_claims(now=2000)], ['k'])
        self.assertEqual(self.outside(), self.before)

    def test_clean_up_deletes_only_files_named_by_this_code(self):
        self.use()
        runs, queue = os.path.join(self.d, 'runs'), os.path.join(self.d, 'queue')
        mine = [os.path.join(runs, 'wt-a-1-2.json'), os.path.join(runs, '.wt-a-1-3.json'), os.path.join(queue, f't{7:020d}-1')]
        others = [os.path.join(runs, 'notes.txt'), os.path.join(runs, 'a.json'), os.path.join(queue, 'todo'), os.path.join(queue, 'step-x-q1'),
                  os.path.join(queue, '01796987837584572970-15550')]
        for p in mine + others:
            open(p, 'w').close()
            os.utime(p, (self.LONG_AGO, self.LONG_AGO))
        self.plant('runs/wt-l-1-2.json', 'link')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual((test_select.runs(), self.tl.other_waiters()), ([], []))
        self.tl.unqueue({'id': 'q1'})
        self.assertEqual([p for p in mine + others if os.path.exists(p)], others)
        self.assertTrue(os.path.islink(os.path.join(runs, 'wt-l-1-2.json')))
        self.assertEqual(self.outside(), self.before)

    def test_a_skipped_entry_is_noted_once_also_by_the_next_process(self):
        self.use()
        self.plant('runs/wt-l-1-2.json', 'link')
        with contextlib.redirect_stderr(io.StringIO()) as err:
            for _ in range(3):
                test_select.runs()
                self.tl._TOLD.clear()               # the next tick is a new process
        self.assertEqual(err.getvalue(), "test slot folder: 'wt-l-1-2.json' is a link: not used\n")

    def test_the_list_of_noted_entries_is_locked_and_says_when_it_is_full(self):
        self.use()
        self.enterContext(unittest.mock.patch.object(self.tl, 'ODD_MAX', 2))
        for i in range(4):
            self.plant(f'runs/wt-l-1-{i}.json', 'link')
        held = os.path.join(os.environ['AVALON_STATE'], self.tl.ODD)
        real, seen = json.load, []
        def load(f):
            if f.name == held:
                with open(held + '.lock') as lock, self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.append(1)
            return real(f)
        with contextlib.redirect_stderr(io.StringIO()) as err, unittest.mock.patch.object(json, 'load', load):
            test_select.runs()
        lines = err.getvalue().splitlines()
        self.assertEqual((len(lines), 'no more are' in lines[-1], bool(seen)), (2, True, True), lines)

    def test_odd_contents_stop_nobody(self):
        fd, run = test_select.take_free(1), test_select.record('slot', '/x/wt-z', [])
        self.addCleanup(lambda: [os.close(x) for x in (fd, run)])
        texts = ['', '[', '[1]', '"x"', 'null', '{}', '[' * 60000, '{"pid": [1], "start": [], "since": "x", "purpose": 1, "key": 1, "rank": 1e999}',
                 '{"key": [2], "rank": 0, "since": 1, "refreshed": 2000, "pid": 1e30, "wt": 5, "mode": []}', '{"pid": 1, "since": 1e30, "purpose": "x"}',
                 '{"key": {}, "rank": 0, "since": "nan", "refreshed": 2000, "pidns": "x"}']
        for i, text in enumerate(texts):
            for rel in ('slot-0.holder', 'last-take.json', 'often-failed.json', f'claims/c{i}.json', 'claims/k.json'):
                self.put(rel, text)
            held = os.open(os.path.join(self.d, 'runs', f'wt-b-{i}-1.json'), os.O_CREAT | os.O_RDWR, 0o600)
            self.addCleanup(os.close, held)
            os.write(held, text.encode())
            fcntl.flock(held, fcntl.LOCK_SH)
            with self.subTest(text=text[:60]):
                for busy in (test_select._locked_inodes(), None):
                    with unittest.mock.patch.object(test_select, '_locked_inodes', return_value=busy):
                        self.assertIsNone(test_select.held_by_ancestor(1))
                        test_select.slot_holders(1), test_select.used(1)
                self.assertEqual(test_select.status(1)['runs'], {'wt-z': 1})
                self.assertEqual((self.tl.holders(), self.tl.often()), ('wt-z', []))
                self.tl.quest_waiters(now=2000)
                self.cq.claim(None, 'k', 'test', 'P2', None, 2000)
                self.assertIsNotNone(self.cq.position('k', now=2000))

    def step(self, now=None):
        with unittest.mock.patch.object(self.cq, 'priority', return_value='P2'):
            fd = self.cq.step_take({'id': 'q1', 'cpu_wait': 1000}, 'test', 1, now, test_select.take_free)[0]
        fd is None or os.close(fd)
        return fd is not None

    def test_a_claim_with_a_time_in_the_future_blocks_nobody(self):
        for refreshed in (time.time() + 1e6, 1e300):
            self.put('claims/z.json', json.dumps({'key': 'z', 'rank': 0, 'priority': 'P0', 'since': 0, 'pid': None, 'refreshed': refreshed}))
            with self.subTest(refreshed=refreshed), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertTrue(self.step() and self.step())
                self.assertEqual(err.getvalue(), "test slot folder: 'z.json' has a time in the future: not used\n")
        self.put('claims/z.json', json.dumps({'key': 'z', 'rank': 0, 'priority': 'P0', 'since': 0, 'pid': None, 'refreshed': time.time()}))
        self.assertFalse(self.step(time.time() - 30))            # refreshed by another process after this tick began: a real claim

    def test_folders_without_the_owners_rights_work_again(self):
        self.use()
        for rel in ('', *self.SUBS):
            for mode in (0, 0o300, 0o400, 0o500):
                with self.subTest(rel=rel, mode=oct(mode)):
                    os.unlink(os.path.join(self.d, 'slot-0.lock'))
                    os.chmod(os.path.join(self.d, rel), mode)
                    self.use()
                    self.assertTrue(self.step())

    def test_taking_the_rights_away_does_not_give_the_same_slot_twice(self):
        fd, run = test_select.take_free(1), test_select.record('slot', '/x/wt-z', [])
        self.addCleanup(lambda: [os.close(x) for x in (fd, run)])
        inodes = lambda: [os.lstat(os.path.join(self.d, rel)).st_ino for rel in ('', 'runs', 'slot-0.lock')]  # noqa: E731
        before = inodes()
        for rel in ('', 'runs', 'slot-0.lock'):
            for mode in (0, 0o200, 0o300):
                with self.subTest(rel=rel, mode=oct(mode)), contextlib.redirect_stderr(io.StringIO()):
                    os.chmod(os.path.join(self.d, rel), mode)
                    self.assertIsNone(test_select.take_free(1))
                    self.assertEqual([r['wt'] for r in test_select.runs()], ['wt-z'])
                    self.assertEqual(inodes(), before)

    def test_a_file_without_some_of_the_owners_rights_gets_them_back_and_keeps_its_contents(self):
        lock, claim = os.path.join(self.d, 'slot-0.lock'), os.path.join(self.d, 'claims', 'k.json')
        test_select.prepare(1)
        self.cq.claim(None, 'k', 'test', 'P2', None, 1900)
        for mode in (0, 0o200, 0o400):
            with self.subTest(mode=oct(mode)):
                os.chmod(lock, mode), os.chmod(claim, mode)
                test_select.prepare(1)
                self.assertEqual([c['since'] for c in self.cq.live_claims(now=2000)], [1900])
                self.assertEqual([stat.S_IMODE(os.stat(p).st_mode) for p in (lock, claim)], [0o600, 0o600])
                os.chmod(claim, mode)
                self.assertEqual(self.cq.claim(None, 'k', 'test', 'P2', None, 2000)['since'], 1900)

    def test_a_file_with_a_second_name_outside_is_not_read(self):
        test_select.prepare(1)
        for rel in ('claims/k.json', 'often-failed.json', 'slot-0.holder'):
            self.plant(rel, 'second name')
            with self.subTest(rel=rel), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertIsNone(self.tl.read_json(os.path.join(self.d, rel)))
                self.assertIn('has a second name: not used', err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.cq.claim(None, 'k', 'test', 'P2', None, 2000)['since'], 2000)
        self.assertEqual(self.outside(), self.before)

    def test_leaving_the_queue_removes_the_marker_from_the_folder_that_was_listed(self):
        self.tl._enqueue({'id': 'q1'}, 1000)
        real, queue = os.listdir, os.path.join(self.d, 'queue')
        held = os.open(queue, os.O_RDONLY)
        self.addCleanup(os.close, held)
        def listdir(at):
            got = real(at)
            self.plant('queue', 'link to folder')
            return got
        with contextlib.redirect_stderr(io.StringIO()), unittest.mock.patch.object(os, 'listdir', listdir):
            self.tl.unqueue({'id': 'q1'})
        self.assertEqual(real(held), [])
        self.assertEqual(self.outside(), self.before)

    def test_rights_are_given_back_neither_through_a_link_nor_to_a_file_with_a_second_name(self):
        secret = os.path.join(self.out, 'keep')
        self.use()
        os.chmod(secret, 0o200)
        self.addCleanup(os.chmod, secret, 0o600)
        for kind in ('link', 'second name'):
            self.plant('slot-0.lock', kind)
            with self.subTest(kind=kind), contextlib.redirect_stderr(io.StringIO()):
                self.assertFalse(self.tl._give_back(None, os.path.join(self.d, 'slot-0.lock'), 0o600))
                self.use()
                self.assertEqual(stat.S_IMODE(os.stat(secret).st_mode), 0o200)

    def test_a_list_of_failed_tests_with_a_time_in_the_future_is_written_again(self):
        log = os.path.join(self.top, 'q1.test.r1.1.log')
        open(log, 'w').close()
        self.put('often-failed.json', '{"tests/test_x.py": 9}')
        os.utime(os.path.join(self.d, 'often-failed.json'), (4e9, 4e9))
        self.tl.save_often(self.top, log, lambda text: [], time.time())
        with open(os.path.join(self.d, 'often-failed.json')) as f:
            self.assertEqual(json.load(f), {})

    def test_files_of_the_version_before_still_count(self):
        now = int(time.time())
        for rel, text in (('claims/old.json', json.dumps({'key': 'old', 'step': 'merge', 'rank': 1, 'priority': 'P2', 'since': now - 50, 'pid': None,
                                                         'pidns': None, 'refreshed': now})),
                          (f'queue/step-{now - 50:012d}-old', ''), ('slot-0.lock', '')):
            self.put(rel, text)
        ino = os.stat(os.path.join(self.d, 'slot-0.lock')).st_ino
        held = os.open(os.path.join(self.d, 'slot-0.lock'), os.O_RDWR)         # a run that began before the update holds the slot
        fcntl.flock(held, fcntl.LOCK_EX)
        self.assertIsNone(test_select.take_free(1))
        os.close(held)
        self.assertEqual(self.cq.claim(None, 'old', 'merge', 'P2', None, now + 1)['since'], now - 50)
        self.assertEqual(self.tl.step_waiters(), [(now - 50, 'old')])
        fd = test_select.take_free(1)
        self.assertEqual(os.fstat(fd).st_ino, ino)
        os.close(fd)


if __name__ == '__main__':
    unittest.main()
