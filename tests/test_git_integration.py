"""Git integration: remote_branch pushes the branch and waits until it is in the target branch (local bare repository); local mode as usual."""
import _util  # noqa: F401  replaces HOME first
import json, os, shutil, subprocess, tempfile, unittest
from unittest import mock

import forge
import quest_runner as qr

NOW = 1_800_000_000
WT = 'wt-gitint01'
BR = f'avalon/{WT}'


class FakeProc:
    def __init__(self, pid):
        self.pid = pid


def git(cwd, *args):
    return subprocess.run(['git', '-C', cwd, *args], check=True, capture_output=True, text=True).stdout.strip()


def setup_ident(cwd):
    for k, v in (('user.name', 't'), ('user.email', 't@example.invalid'), ('commit.gpgsign', 'false')):
        git(cwd, 'config', k, v)


class GitIntegration(unittest.TestCase):
    PROJECT = {'test': 'tests/run.sh', 'default_branch': 'trunk', 'integration': 'remote_branch', 'remote': 'up'}

    def setUp(self):
        shutil.rmtree(os.path.expanduser(_util.PATH_DEFAULTS['STATE']), ignore_errors=True)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.bare, self.repo, self.wt, self.other = (os.path.join(d, n) for n in ('remote.git', 'repo', WT, 'other'))
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'trunk', self.bare], check=True)
        os.makedirs(self.repo)
        git(self.repo, 'init', '-q', '-b', 'trunk')
        setup_ident(self.repo)
        self.commit(self.repo, 'a.txt', 'one\n')
        git(self.repo, 'remote', 'add', 'up', self.bare)
        git(self.repo, 'push', '-q', 'up', 'trunk')
        git(self.repo, 'worktree', 'add', '-q', '-b', BR, self.wt)
        self.commit(self.wt, 'b.txt', 'branch\n')
        subprocess.run(['git', 'clone', '-q', self.bare, self.other], check=True, capture_output=True)
        setup_ident(self.other)
        self.backlog = os.path.join(d, 'tasks.json')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [{'id': 't1', 'title': 'x', 'status': 'todo'}]}, f)
        self.launches, self.merges = [], 0
        real_run = qr.run

        def run(cmd, **kw):
            if cmd[0] == qr.DISPATCH:                # stand-in for `dispatch wt merge`
                self.merges += 1
                return real_run(['git', '-C', self.repo, 'merge', '-q', '--no-ff', '-m', f'Merge {BR}', BR], **kw)
            return real_run(cmd, **kw)

        def popen(args, **kw):
            self.launches.append(kw.get('cwd'))
            return FakeProc(_util.NO_PID + len(self.launches))

        for p in (mock.patch.object(qr, 'run', side_effect=run), mock.patch.object(qr, 'Popen', side_effect=popen),
                  mock.patch.object(qr, '_alive', return_value=True), mock.patch.object(qr, '_kill'),
                  mock.patch.object(qr, 'BACKLOG', self.backlog),
                  mock.patch.object(qr, '_proj', return_value=dict(self.PROJECT))):
            p.start()
            self.addCleanup(p.stop)
        qr.save({'id': 't1', 'step': 'merge', 'round': 1, 'wt': WT, 'wt_path': self.wt, 'repo': self.repo, 'pid': None,
                 'files': ['b.txt'], 'history': [], 'started': NOW, 'step_started': NOW, 'agent': 'claude'})

    def commit(self, cwd, name, text):
        with open(os.path.join(cwd, name), 'w') as f:
            f.write(text)
        git(cwd, 'add', name)
        git(cwd, 'commit', '-qm', f'edit {name}')

    def step(self):
        return qr.advance(qr.load('t1'), {'id': 't1', 'title': 'x'}, {}, {}, NOW)

    def push_and_sync(self):
        a = self.step()
        git(self.other, 'fetch', '-q', 'origin')
        return a

    def test_push_waits_without_local_merge(self):
        before = git(self.repo, 'rev-parse', 'trunk')
        a = self.push_and_sync()
        sha = git(self.wt, 'rev-parse', 'HEAD')
        self.assertEqual(git(self.bare, 'rev-parse', BR), sha)
        self.assertIn(f'waiting to land: pushed {sha[:12]} to up/{BR}', a['reason'])
        self.assertEqual((self.merges, git(self.repo, 'rev-parse', 'trunk')), (0, before))
        a = self.step()
        self.assertEqual((a['action'], qr.load('t1')['step']), ('wait', 'landing'))
        self.assertIn('waiting to land', a['reason'])

    def test_landed_by_merge(self):
        self.push_and_sync()
        git(self.other, 'merge', '-q', '--no-ff', '-m', 'merge pr', f'origin/{BR}')
        git(self.other, 'push', '-q', 'origin', 'trunk')
        a = self.step()
        self.assertEqual(a['action'], 'close')
        self.assertIn('landed in up/trunk', a['reason'])
        self.assertEqual(self.launches, [])                       # no test after the merge on this machine, and no deploy

    def test_squash_heuristic(self):
        self.push_and_sync()
        with open(os.path.join(self.other, 'b.txt'), 'w') as f:   # squash: the same content in a different new commit
            f.write('branch\n')
        git(self.other, 'add', 'b.txt')
        git(self.other, 'commit', '-qm', 'squashed pr')
        git(self.other, 'push', '-q', 'origin', 'trunk', f':{BR}')
        a = self.step()
        self.assertEqual(a['action'], 'close')
        self.assertIn('squash heuristic', a['reason'])

    def test_deleted_without_landing_parks(self):
        self.push_and_sync()
        git(self.other, 'push', '-q', 'origin', f':{BR}')
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertIn('was deleted', a['reason'])

    def test_new_commits_rerun_scope_and_tests(self):
        self.push_and_sync()
        git(self.other, 'checkout', '-q', '-b', BR, f'origin/{BR}')
        self.commit(self.other, 'c.txt', 'review fix\n')
        git(self.other, 'push', '-q', 'origin', BR)
        a = self.step()
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step']), ('advance', 'scope'))
        self.assertEqual(git(self.wt, 'rev-parse', 'HEAD'), git(self.bare, 'rev-parse', BR))
        self.assertEqual(st['refreshed'], st['round'])            # pushed again once the tests pass, without a new review

    def test_target_merged_into_branch_retests_and_repushes(self):
        self.push_and_sync()                                      # the target branch on the remote moves by 900 lines, the local trunk does not
        git(self.other, 'checkout', '-q', 'trunk')
        self.commit(self.other, 'up.txt', 'x\n' * 900)
        git(self.other, 'push', '-q', 'origin', 'trunk')
        git(self.other, 'checkout', '-q', '-b', BR, f'origin/{BR}')
        git(self.other, 'merge', '-q', '--no-ff', '-m', 'sync trunk', 'origin/trunk')
        git(self.other, 'push', '-q', 'origin', BR)
        task = {'id': 't1', 'title': 'x', 'contract': {'allowed_paths': ['b.txt'], 'max_diff_lines': 400}}
        qr.save(dict(qr.load('t1'), max_diff=400))
        self.assertEqual(self.step()['action'], 'advance')        # fast forward → scope
        a = qr.advance(qr.load('t1'), task, {}, {}, NOW)
        st = qr.load('t1')
        self.assertNotIn(a['action'], ('park', 'escalate'), a['reason'])
        self.assertEqual((st['step'], st['files']), ('test', ['b.txt']))
        with open(st['log'] + '.rc', 'w') as f:                   # the tests pass
            f.write('0')
        self.assertEqual(qr.advance(st, task, {}, {}, NOW)['action'], 'advance')
        a = qr.advance(qr.load('t1'), task, {}, {}, NOW)          # no new review; push the new head again
        head = git(self.wt, 'rev-parse', 'HEAD')
        self.assertIn(f'waiting to land: pushed {head[:12]}', a['reason'])
        self.assertEqual((git(self.bare, 'rev-parse', BR), qr.load('t1')['step']), (head, 'landing'))

    def test_adapter_without_capability_falls_back_to_git(self):
        self.push_and_sync()
        git(self.other, 'merge', '-q', '--no-ff', '-m', 'merge pr', f'origin/{BR}')
        git(self.other, 'push', '-q', 'origin', 'trunk')
        with mock.patch.object(forge, 'get', return_value=forge.Adapter()):
            self.assertEqual(self.step()['action'], 'close')

    def test_base_branch_reads_default_branch(self):
        self.assertEqual(qr._base({}), 'trunk')
        self.assertEqual(qr._changed_names(qr.load('t1')), ['b.txt'])


class LocalUnchanged(GitIntegration):
    PROJECT = {'test': 'tests/run.sh'}

    def test_push_waits_without_local_merge(self):
        a = self.step()
        self.assertEqual((a['action'], self.merges, qr.load('t1')['step']), ('merge', 1, 'verify'))
        self.assertNotIn(BR, git(self.bare, 'branch', '--list'))
        self.assertEqual(qr._base({}), 'main')

    test_landed_by_merge = test_squash_heuristic = test_deleted_without_landing_parks = None
    test_new_commits_rerun_scope_and_tests = test_adapter_without_capability_falls_back_to_git = None
    test_target_merged_into_branch_retests_and_repushes = None
    test_base_branch_reads_default_branch = None


if __name__ == '__main__':
    unittest.main()
