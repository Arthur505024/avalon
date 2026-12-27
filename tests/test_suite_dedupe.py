"""Outer loop: full suite after syncing main for shared machinery; no second full run on the same tree."""
import _util  # noqa: F401  replaces HOME first
from contextlib import chdir
import os, shlex, shutil, subprocess, sys, tempfile, unittest
from unittest import mock

import quest_runner as qr
import test_loops
import test_select


def put(repo, name):
    open(os.path.join(repo, name), 'w').write(name)
    git(repo, 'add', name)
    git(repo, 'commit', '-qm', name)


def git(cwd, *args):
    return subprocess.run(['git', '-C', cwd, '-c', 'user.name=t', '-c', 'user.email=t@t', *args], check=True,
                          capture_output=True, text=True).stdout.strip()


class Dedupe(unittest.TestCase):
    def setUp(self):
        self.repo, self.notes = tempfile.mkdtemp(), []
        self.addCleanup(shutil.rmtree, self.repo, True)
        state = tempfile.mkdtemp()                                # the last full pass is kept here: one per test
        self.addCleanup(shutil.rmtree, state, True)
        p = mock.patch.dict(os.environ, {'AVALON_STATE': state})
        p.start()
        self.addCleanup(p.stop)
        git(self.repo, 'init', '-q', '-b', 'main')
        put(self.repo, 'one')
        os.mkdir(os.path.join(self.repo, 'backlog'))
        put(self.repo, 'backlog/tasks.json')
        os.mkdir(os.path.join(self.repo, 'hub-web'))
        git(self.repo, 'checkout', '-qb', 'avalon/wt-x')
        put(self.repo, 'branch')

    def edit_backlog(self):
        with open(os.path.join(self.repo, 'backlog/tasks.json'), 'w') as f:
            f.write('{"tasks": []}\n')

    def merged(self, main_moves, files=('orchestration/quest_runner.py',), rc=0, build=False, synced=False):
        st = {'id': 'dd1', 'step': 'test', 'round': 1, 'files': list(files), 'history': [], **({'refreshed': 1} if synced else {})}
        sel, r = test_loops.outer(st, ['tests/test_a.py'], {}, self.repo, 1)
        build and put(self.repo, 'quest.html')                   # the scheduler's build commit, before the suite runs
        if sel is None:                                          # what launch does: run the command, write <log>.rc
            env = {}
            test_loops.tree_env(st, env, st['full_tree'][1], False)
            with mock.patch.dict(os.environ, env):
                test_loops.record_tree(self.repo, 'held', [])
            open(st['full_tree'][1] + '.rc', 'w').write(f'{rc}\n')
        git(self.repo, 'checkout', '-q', 'main')
        self.edit_backlog()
        main_moves and put(self.repo, 'other-card')
        git(self.repo, 'merge', '-q', '--no-ff', '-m', 'merge', 'avalon/wt-x')
        st['merge_sha'] = git(self.repo, 'rev-parse', 'HEAD')
        return sel, st, test_loops.same_tree(st, self.repo, self.repo, lambda s, e, d, n: self.notes.append(d), 1)

    def test_shared_machinery_full_then_verify_skipped_on_same_tree(self):
        sel, st, skipped = self.merged(False, build=True)        # tree recorded after the build commit
        self.assertIsNone(sel)
        self.assertTrue(skipped)
        self.assertIn(test_loops.SAME_TREE, self.notes[0])
        st['step'] = 'verify'
        with mock.patch.object(qr, '_repo', return_value=self.repo), mock.patch.object(qr, 'save'):
            self.assertEqual(qr._step_verify(st, {'id': 'dd1'}, {}, {}, 1)['action'], 'advance')
        self.assertEqual(st['main_tree'], [test_loops.tree(self.repo), st['merge_sha']])
        with open(os.path.join(self.repo, 'one'), 'a') as f:
            f.write('dirty')
        self.assertFalse(test_loops.same_tree(st, self.repo, self.repo, mock.Mock(), 2))

    def test_verify_runs_when_main_moved_or_selection_was_used(self):
        sel, st, skipped = self.merged(True, synced=True)        # full run, but main moved before the merge
        self.assertEqual((sel, skipped, 'log' in st, self.notes), (None, False, False, []))
        git(self.repo, 'checkout', '-q', 'avalon/wt-x')
        sel, st, skipped = self.merged(False, files=['orchestration/brief.py'])
        self.assertEqual((sel, skipped, 'full_tree' in st), (['tests/test_a.py'], False, False))

    def test_verify_runs_when_main_moves_after_merge(self):
        _, st, _ = self.merged(False)
        git(self.repo, 'commit', '-qm', 'checkpoint backlog', '--', 'backlog/tasks.json')
        self.assertFalse(test_loops.same_tree(st, self.repo, self.repo, mock.Mock(), 2))

    def test_full_suite_on_main_records_tree_with_live_backlog(self):
        _, st, skipped = self.merged(True)
        self.assertFalse(skipped)
        st['log'] = os.path.join(self.repo, 'verify')
        env = {}
        test_loops.tree_env(st, env, st['log'], True)
        with mock.patch.dict(os.environ, env):
            test_loops.record_tree(self.repo, 'held', [])
        self.assertEqual(test_loops.main_pass(st, self.repo), [test_loops.tree(self.repo), st['merge_sha']])

    def test_full_suite_wrapper_records_tree_after_successful_build(self):
        st = {'id': 'dd2', 'step': 'test', 'round': 1, 'files': ['orchestration/scheduler.py', 'hub-web/index.src.html']}
        os.mkdir(os.path.join(self.repo, 'tests'))
        runner = os.path.join(self.repo, 'tests', 'run.sh')
        with open(runner, 'w') as f:
            f.write('#!/bin/bash\nexit 0\n')
        git(self.repo, 'add', 'tests/run.sh')
        git(self.repo, 'commit', '-qm', 'add test entry point')
        self.assertIsNone(test_loops.outer(st, ['tests/test_a.py'], {}, self.repo, 1)[0])
        env = dict(os.environ, **{test_select.ENV: 'held'})
        log = st['full_tree'][1]
        test_loops.tree_env(st, env, log, False)
        run = shlex.join([sys.executable, test_select.__file__, 'run', runner])
        for build in ('false', 'true'):
            r = subprocess.run(['bash', '-c', f'{build} && {run}'], cwd=self.repo, env=env)
            self.assertEqual(r.returncode == 0, build == 'true')
            self.assertEqual(os.path.exists(log + '.tree'), build == 'true')
        with open(log + '.tree') as f:
            self.assertEqual(f.read().strip(), test_loops.tree(self.repo))

    def test_verify_runs_when_full_suite_only_passed_with_quarantined_failures(self):
        sel, st, skipped = self.merged(False, rc=1)              # merged anyway (only quarantined tests failed)
        self.assertEqual((sel, skipped, self.notes), (None, False, []))

    def test_deploy_skip_only_for_the_same_tree(self):
        git(self.repo, 'checkout', '-q', 'main')
        self.edit_backlog()
        web = os.path.join(self.repo, 'hub-web')
        def skip(**env):
            e = {k: v for k, v in os.environ.items() if k != test_loops.TREE_ENV}
            return subprocess.run([sys.executable, test_loops.__file__, 'deploy-skip'], cwd=web,
                                  env=dict(e, **env), capture_output=True, text=True)
        r = skip(AVALON_PASSED_TREE=test_loops.tree(self.repo), AVALON_PASSED_AT='abcdef1234567890')
        self.assertEqual((r.returncode, r.stdout.strip()), (0, 'tests ok: same tree passed on main at abcdef123456'))
        self.assertEqual((skip().returncode, skip(AVALON_PASSED_TREE='0' * 40).returncode), (1, 1))   # manual: suite runs
        with open(os.path.join(self.repo, 'one'), 'a') as f:
            f.write('dirty')
        self.assertEqual(skip(AVALON_PASSED_TREE=test_loops.tree(self.repo)).returncode, 1)
        git(self.repo, 'restore', 'one')
        with open(os.path.join(os.path.dirname(test_loops.__file__), '..', 'hub-web', 'deploy.sh')) as f:
            text = f.read()
        self.assertLess(text.index('test_loops.py deploy-skip'), text.index('../tests/run.sh 2>&1'))
        self.assertIn('test_loops.py checks', text)              # the post-restart checks reuse the marker too
        self.assertNotIn('orchestration/checks.py', text)
        import checks
        rows = lambda: {k: f() for k, n, f in checks.CHECKS if k == 'tests'}
        for env, want in (({}, None), ({test_loops.TREE_ENV: test_loops.tree(self.repo), test_loops.AT_ENV: 'abc'}, True)):
            with chdir(web), mock.patch.dict(os.environ, env), \
                    mock.patch.object(checks, 'main', side_effect=rows), mock.patch.object(checks, 'CHECKS', [('tests', 'U', lambda: None)]):
                os.environ.pop(test_loops.TREE_ENV, None) if not env else None
                self.assertEqual(test_loops.main(['checks']), {'tests': (True, 'tests ok: same tree passed on main at abc') if want else None})
        head, d = test_loops.tree(self.repo), os.path.join(self.repo, 'd.sh')
        a, b = {'main_tree': ['t-older', 's-a']}, {'main_tree': [head, 's-b']}   # A launches the deploy; B is main's HEAD
        self.assertEqual(test_loops.deploy_cmd(a, d, [], [b]), ['env', f'{test_loops.TREE_ENV}={head}', f'{test_loops.AT_ENV}=s-b', d])
        self.assertEqual(test_loops.deploy_cmd(a, d, []), [d])   # no card's verified tree is HEAD: deploy.sh runs the suite


if __name__ == '__main__':
    unittest.main()
