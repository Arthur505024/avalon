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
            test_loops.write_tree(self.repo, env[test_loops.LOG_TREE_ENV])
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
        test_loops.write_tree(self.repo, env[test_loops.LOG_TREE_ENV])
        self.assertEqual(test_loops.main_pass(st, self.repo), [test_loops.tree(self.repo), st['merge_sha']])

    def launched(self, files, build=None):
        """A run through the real launch(), waited for -> (state, exit code, log text, recorded tree or None)."""
        self.runs = getattr(self, 'runs', 0) + 1
        st, procs, real = {'id': f'dd{self.runs}', 'step': 'test', 'round': 1, 'repo': self.repo, 'files': ['orchestration/scheduler.py']}, [], subprocess.Popen
        if files is None:
            self.assertIsNone(test_loops.outer(st, ['tests/test_a.py'], {}, qr.state_dir('logs'), 1)[0])     # shared machinery: the whole suite
        with open(os.devnull) as slot, mock.patch.object(qr, 'Popen', side_effect=lambda *a, **k: procs.append(real(*a, **k)) or procs[0]), \
                mock.patch.object(qr.test_sandbox, 'launch_line', _util.plain_launch_line), \
                mock.patch.dict(os.environ, {f'GIT_{w}_{k}': 't' for w in ('AUTHOR', 'COMMITTER') for k in ('NAME', 'EMAIL')}):
            qr.launch(st, ['bash', '-c', shlex.join(['tests/run.sh', *(files or [])])], cwd=self.repo, now=1, slot=slot.fileno(), build=build)
            procs[0].wait(60)
        return st, test_loops._read(st['log'] + '.rc'), test_loops._read(st['log']), test_loops._read(st['log'] + '.tree')

    def run_sh(self, body):
        os.makedirs(os.path.join(self.repo, 'tests'), exist_ok=True)
        path = os.path.join(self.repo, 'tests', 'run.sh')
        with open(path, 'w') as f:
            f.write(f'#!/bin/bash\n{body}\n')
        os.chmod(path, 0o755)
        git(self.repo, 'add', 'tests/run.sh')
        git(self.repo, 'commit', '-qm', 'test entry point')

    def test_full_suite_wrapper_records_tree_after_successful_build(self):
        self.run_sh('ls "$PWD"/hub-web; git log -1 --format=%s')
        build = {'cmd': 'echo built > hub-web/page && echo "build=${AVALON_TEST_TREE_LOG:-hidden}"', 'folder': 'hub-web', 'message': 'build hub-web'}
        st, rc, text, tree = self.launched(None, build)
        self.assertEqual((rc, text.splitlines()), ('0', ['build=hidden', 'page', 'build hub-web']))
        self.assertEqual((tree, test_loops.passed_tree(st)), (git(self.repo, 'rev-parse', 'HEAD^{tree}'),) * 2)
        self.assertEqual(self.launched(['tests/test_a.py'])[1::2], ('0', None))      # selected tests: no record
        _, rc, text, tree = self.launched(None, dict(build, cmd='exit 3'))
        self.assertEqual((rc, text, tree), ('3', '', None))                          # a failed build: nothing after it runs

    def test_a_branch_cannot_write_its_own_record(self):
        self.run_sh('echo "name=${AVALON_TEST_TREE_LOG:-hidden}"; echo forged > "${AVALON_TEST_TREE_LOG:-/dev/null}"')
        with mock.patch.dict(os.environ, {test_loops.LOG_TREE_ENV: os.path.join(self.repo, 'inherited')}):
            for files in (None, ['tests/test_a.py']):
                _, rc, text, tree = self.launched(files)
                self.assertEqual((rc, text, tree), ('0', 'name=hidden', None if files else test_loops.tree(self.repo)))
        self.assertFalse(os.path.exists(os.path.join(self.repo, 'inherited')))

    def test_uncommitted_changes_leave_no_record(self):
        self.run_sh('echo ran')
        with open(os.path.join(self.repo, 'one'), 'a') as f:
            f.write('dirty')
        forge = {'cmd': f'echo forged > {qr.state_dir("logs")}/dd1.test.r1.1.log.tree', 'folder': 'hub-web', 'message': 'm'}
        self.assertEqual(self.launched(None, forge)[1:], ('0', 'ran', None))         # what the build left there is removed too

    def test_no_record_for_another_project_or_without_a_slot(self):
        for st, held in (({'project': 'other'}, 'held'), ({}, 'selected')):
            env = {test_select.ENV: held}
            test_loops.tree_env(st, env, os.path.join(self.repo, 'x.log'), True)
            self.assertEqual(test_loops.run_line(['tests/run.sh'], env, self.repo, self.repo), 'tests/run.sh')
            self.assertNotIn(test_loops.LOG_TREE_ENV, env)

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
        for name, same in (('backlog/tasks.json', 0), ('host/x.md', 1), ('state/x.md', 1), ('one', 1)):      # the backup commits the first three during a deploy
            marker = test_loops.tree(self.repo)
            for step in ('written', 'committed'):
                os.makedirs(os.path.dirname(os.path.join(self.repo, name)), exist_ok=True)
                with open(os.path.join(self.repo, name), 'a') as f:
                    f.write(step)
                git(self.repo, 'add', name)
                step == 'committed' and git(self.repo, 'commit', '-qm', 'snapshot')
                self.assertEqual(skip(AVALON_PASSED_TREE=marker).returncode, same, (name, step))      # tests read host/ and the names in state/
        with open(os.path.join(os.path.dirname(test_loops.__file__), '..', 'hub-web', 'deploy.sh')) as f:
            text = f.read()
        self.assertLess(text.index('test_loops.py deploy-skip'), text.index('test_sandbox.py suite ..'))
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
