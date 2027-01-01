"""Rules, not a local model, produce the title when the engine commits for the builder; the review prompt carries the safety list."""
import _util  # noqa: F401
import importlib.machinery, importlib.util, os, re, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

for sub in ('orchestration', 'skills/dispatch'):
    sys.path.insert(0, f'{_util.CORE}/{sub}')
_l = importlib.machinery.SourceFileLoader('dispatch_mod', f'{_util.CORE}/skills/dispatch/dispatch')
D = importlib.util.module_from_spec(importlib.util.spec_from_loader('dispatch_mod', _l))
_l.exec_module(D)
R = type('R', (), {'__init__': lambda s, o, rc=0: (setattr(s, 'stdout', o), setattr(s, 'returncode', rc)) and None})
BASE = 'avalon/wt-1: uncommitted changes by claude'


def msg(numstat, status='', rc=0, draft=True):
    def fake(d, *a):
        return R(numstat if '--numstat' in a else status, rc)
    with mock.patch.object(D, 'git', fake):
        return D.wt_commit_message('/d', 'wt-1', '/p', 'claude', draft)


class T(unittest.TestCase):
    def test_edit_and_add_remove(self):
        self.assertEqual(msg('50\t3\torchestration/a.py\n4\t0\ttests/b.py\n', 'M\ta\nM\tb'), f'Edit a.py, b.py (+54 -3)\n\n{BASE}')
        self.assertTrue(msg('9\t0\tx/new.py', 'A\tx/new.py').startswith('Add new.py (+9 -0)'))
        self.assertTrue(msg('0\t7\told.py', 'D\told.py').startswith('Remove old.py (+0 -7)'))
        self.assertTrue(msg('0\t7\told.py').startswith('Remove old.py'))

    def test_many_files(self):
        ns = ''.join(f'1\t0\tf{i}.py\n' for i in range(5))
        self.assertTrue(msg(ns).startswith('Edit f0.py, f1.py and 3 more (+5 -0)'))

    def test_same_basename_keeps_parent(self):
        self.assertTrue(msg('1\t1\ta/x.py\n1\t1\tb/x.py').startswith('Edit a/x.py, b/x.py'))

    def test_long_name_within_72(self):
        first = msg('1\t1\t' + 'a' * 120 + '.py').split('\n')[0]
        self.assertLessEqual(len(first), 72)
        self.assertTrue(first.endswith('(+1 -1)'))

    def test_long_names_keep_and_more(self):
        # 7 files, the first two with long names: cutting the title must not drop "and 5 more"
        ns = '400\t5\tsystemd/avalon-scheduler.service\n400\t5\tsystemd/avalon-scheduler.timer\n' + \
             ''.join(f'4\t1\torchestration/module_{i}.py\n' for i in range(5))
        first = msg(ns).split('\n')[0]
        self.assertLessEqual(len(first), 72)
        self.assertTrue(first.endswith(' and 5 more (+820 -15)'), first)
        self.assertTrue(first.startswith('Edit avalon-scheduler.service'), first)

    def test_fallbacks(self):
        self.assertEqual(msg('', rc=1), BASE)
        self.assertEqual(msg('1\t1\ta.py', rc=1), BASE)
        self.assertEqual(msg(''), BASE)
        self.assertEqual(msg('1\t1\ta.py', draft=False), BASE)

    def test_no_local_model(self):
        with open(f'{_util.CORE}/skills/dispatch/dispatch') as f:
            src = f.read()
        a = src.index('def wt_commit_message')
        body = src[a:src.index('def wt_finalize')]
        self.assertNotIn('local_triage', body)

    def test_review_prompt_checklist(self):
        import quest_runner as q
        for k in ('vault', 'token', '.env', '提權', 'shell', 'SQL', '身分', '原子', '測試'):
            self.assertIn(k, q.REVIEW_RULES)


CODE = 'wt-aaaaaaaa'
LEFT = ('__pycache__/a.cpython-312.pyc', 'x/y/__pycache__/b.pyc', 'x/old.pyc', '.pytest_cache/v/n', 'x/.mypy_cache/m', '.ruff_cache/r', 'x/node_modules/m/i.js',
        '.venv/bin/python', '.DS_Store', 'x/y/.DS_Store')


class Leftovers(unittest.TestCase):
    """A commit on behalf of the agent leaves out new files that only a tool left behind, and nothing else (real git)."""
    def setUp(self):
        t = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, t, True)
        self.repo, self.wt = f'{t}/repo', f'{t}/wts/{CODE}'
        subprocess.run(['git', 'init', '-q', '-b', 'main', self.repo], check=True)
        self.put(self.repo, 'a.py', 'lib/__pycache__/kept.pyc', 'lib/node_modules/own/i.js', 'lib/.venv')
        self.git(self.repo, 'add', '-A'), self.git(self.repo, 'commit', '-qm', 'one')
        for p in (mock.patch.object(D, 'WT_BASE', f'{t}/wts'), mock.patch.dict(os.environ, {'AVALON_WORKTREES': f'{t}/wts', 'AVALON_CORE': self.repo}),
                  mock.patch.object(D, 'WT_LEFTOVERS_OK', [])):
            p.start()
            self.addCleanup(p.stop)
        self.git(self.repo, 'worktree', 'add', '-q', '-b', f'avalon/{CODE}', self.wt)

    def put(self, root, *names, text='x\n'):
        for n in names:
            os.makedirs(os.path.dirname(f'{root}/{n}'), exist_ok=True)
            Path(root, n).write_text(text)

    def git(self, cwd, *a):
        return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@localhost', '-C', cwd, *a], capture_output=True, text=True, check=True).stdout

    def finalize(self):
        text, ok = D.wt_finalize(self.repo, CODE, self.wt, 'claude')
        self.assertTrue(ok, text)
        return set(self.git(self.repo, 'diff', '--name-status', '--no-renames', f'main...avalon/{CODE}').splitlines()) if os.path.isdir(self.wt) else None

    def test_new_leftovers_stay_out_and_every_other_new_file_goes_in(self):
        self.put(self.wt, *LEFT, 'a.py', text='new\n')
        self.put(self.wt, 'build/out.bin', 'x/y/z.log', 'x/pycache.py', 'my_node_modules/i.js', 'venv/v')
        self.assertEqual(self.finalize(), {'M\ta.py', 'A\tbuild/out.bin', 'A\tx/y/z.log', 'A\tx/pycache.py', 'A\tmy_node_modules/i.js', 'A\tvenv/v'})
        for n in LEFT:                                                  # kept, for the next round
            self.assertTrue(os.path.exists(f'{self.wt}/{n}'), n)

    def test_tracked_files_with_such_a_name_are_committed(self):
        self.put(self.wt, 'lib/__pycache__/kept.pyc', text='new\n')
        self.put(self.wt, 'lib/__pycache__/new.pyc', 'lib/node_modules/own/new.js')
        os.remove(f'{self.wt}/lib/node_modules/own/i.js')
        self.assertEqual(self.finalize(), {'M\tlib/__pycache__/kept.pyc', 'D\tlib/node_modules/own/i.js'})

    def test_new_files_that_the_contract_names_are_committed_unless_the_project_ignores_them(self):
        import test_sandbox
        self.put(self.repo, '.git/info/exclude', text='secret.pyc\n')
        self.put(self.wt, *LEFT, 'fix/node_modules/p/i.js', 'fix/a.pyc', 'fix/b.pyc', 'fix/secret.pyc')
        args = test_sandbox.leftover_args(['a.py', 'x', 'fix/node_modules/p', 'fix/[a-r]*.pyc', 'gone/.venv', 'fix/secret.pyc'])
        self.assertEqual(args, [f'--allowed-leftover={p}' for p in ('fix/node_modules/p', 'fix/[a-r]*.pyc', 'gone/.venv', 'fix/secret.pyc')])
        D.WT_LEFTOVERS_OK[:] = [a.split('=', 1)[1] for a in args]
        self.assertEqual(self.finalize(), {'A\tfix/node_modules/p/i.js', 'A\tfix/a.pyc', 'A\tfix/b.pyc'})

    def test_only_leftovers_is_no_change(self):
        self.put(self.wt, *LEFT)
        D.wt_attach(self.repo, CODE, self.fail)                         # nothing to commit is no error for the next round
        self.assertEqual(self.git(self.repo, 'rev-parse', f'avalon/{CODE}'), self.git(self.repo, 'rev-parse', 'main'))
        self.assertIsNone(self.finalize())                              # as for an unchanged work copy: it is removed

    def test_next_round_commits_the_work_of_the_one_before_without_them(self):
        self.put(self.wt, *LEFT, 'new.py')
        D.wt_attach(self.repo, CODE, self.fail)
        self.assertEqual(self.finalize(), {'A\tnew.py'})

    def test_failed_add_is_reported_and_nothing_is_committed(self):
        self.put(self.wt, 'a.py', 'new.py', text='new\n')
        real, stop = D.git, mock.Mock(side_effect=SystemExit)
        with mock.patch.object(D, 'git', lambda d, *a, **kw: R('', 1) if a[:2] == ('add', '-A') else real(d, *a, **kw)), mock.patch.object(R, 'stderr', 'disk full', create=True):
            text, ok = D.wt_finalize(self.repo, CODE, self.wt, 'claude')
            self.assertEqual((ok, 'disk full' in text), (False, True))
            self.assertRaises(SystemExit, D.wt_attach, self.repo, CODE, stop)
        self.assertIn('disk full', stop.call_args[0][0])
        self.assertEqual(self.finalize(), {'M\ta.py', 'A\tnew.py'})

    def test_hidden_agent_settings_are_still_found(self):
        self.put(self.wt, '.claude/node_modules/x', '.DS_Store')
        self.assertEqual(D.agent_files_off_branch(self.wt), ['.claude/node_modules/x'])
        self.assertEqual(self.finalize(), {'A\t.claude/node_modules/x'})

    def test_the_guide_recommends_every_name(self):
        guide = Path(_util.CORE, 'docs/your-project.md').read_text()
        step = guide[guide.index('\n## 1. '):guide.index('\n## 2. ')]
        listed = re.search(r"<<'EOF'\n(.*?)EOF", step, re.S)[1]
        self.assertEqual([x.rstrip('/') for x in listed.split()], list(D.test_sandbox.LEFTOVERS))


if __name__ == '__main__':
    unittest.main()
