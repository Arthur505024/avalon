"""Refresh before merge: when the branch is behind main, merge main into the work copy and test again (temporary git repository, fake Popen)."""
import _util  # noqa: F401  replaces HOME first
import paths    # defaults for host paths are written only in paths.py
import json, os, shutil, subprocess, tempfile, unittest
from unittest import mock

import quest_runner as qr

NOW = 1_800_000_000
WT = 'wt-refresh01'


class FakeProc:
    def __init__(self, pid):
        self.pid = pid


def git(cwd, *args):
    return subprocess.run(['git', '-C', cwd, *args], check=True, capture_output=True, text=True).stdout.strip()


class Refresh(unittest.TestCase):
    def setUp(self):
        _util.hub_folder(self)
        shutil.rmtree(os.path.expanduser(paths.DEFAULTS['STATE']), ignore_errors=True)
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.repo, self.wt = os.path.join(d, 'main'), os.path.join(d, WT)
        os.makedirs(self.repo)
        git(self.repo, 'init', '-q', '-b', 'main')
        for k, v in (('user.name', 't'), ('user.email', 't@example.invalid'), ('commit.gpgsign', 'false')):
            git(self.repo, 'config', k, v)
        self.commit(self.repo, 'a.txt', 'one\n')
        git(self.repo, 'worktree', 'add', '-q', '-b', f'avalon/{WT}', self.wt)
        self.commit(self.wt, 'b.txt', 'branch\n')
        self.backlog = os.path.join(d, 'tasks.json')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [{'id': 't1', 'title': 'x', 'status': 'todo'}]}, f)
        self.launches, self.merges = [], 0
        real_run = qr.run

        def run(cmd, **kw):
            if cmd[0] == qr.DISPATCH:                # stand-in for `dispatch wt merge`: merges the branch into main
                self.merges += 1
                branch = f'avalon/{WT}'
                return real_run(['git', '-C', self.repo, 'merge', '-q', '--no-ff', '-m', f"Merge branch '{branch}'", branch], **kw)
            return real_run(cmd, **kw)

        def popen(args, **kw):
            self.launches.append({'sh': args[2], 'cwd': kw.get('cwd')})
            return FakeProc(_util.NO_PID + len(self.launches))

        for p in (mock.patch.object(qr, 'run', side_effect=run), mock.patch.object(qr, 'Popen', side_effect=popen),
                  mock.patch.object(qr, '_alive', return_value=True), mock.patch.object(qr, '_kill'),
                  mock.patch.object(qr, 'BACKLOG', self.backlog)):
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

    def pass_tests(self):
        st = qr.load('t1')
        with open(st['log'], 'w') as f:
            f.write('Ran 1 test in 0.1s\n\nOK\n')
        with open(st['log'] + '.rc', 'w') as f:
            f.write('0\n')

    def refreshes(self, st):
        return [s for s in st.get('stages') or [] if s['step'] == 'refresh']

    def test_behind_main_syncs_then_tests_then_merges_without_review(self):
        self.commit(self.repo, 'c.txt', 'main\n')
        fork, head = git(self.repo, 'merge-base', 'main', f'avalon/{WT}'), git(self.repo, 'rev-parse', 'HEAD')
        a = self.step()
        self.assertEqual((a['action'], a['step']), ('refresh', 'test'))
        self.assertEqual(self.merges, 0)
        self.assertTrue(os.path.exists(os.path.join(self.wt, 'c.txt')))
        self.assertEqual(git(self.repo, 'merge-base', 'main', f'avalon/{WT}'), head)
        self.assertEqual(self.launches[-1]['cwd'], self.wt)
        r = self.refreshes(qr.load('t1'))
        self.assertEqual(len(r), 1)
        self.assertEqual((r[0]['fork_before'], r[0]['fork_after'], r[0]['commits'], r[0]['outcome']), (fork[:12], head[:12], '1', 'ok'))
        self.pass_tests()
        a = self.step()
        self.assertEqual((a['action'], a['step']), ('advance', 'merge'))
        self.assertEqual(len(self.launches), 1)               # no new review
        st = qr.load('t1')
        self.assertEqual([s['step'] for s in st['stages']], ['refresh', 'test'])
        a = self.step()
        self.assertEqual((a['action'], a['step']), ('merge', 'verify'))
        self.assertEqual(self.merges, 1)
        self.assertEqual(qr.load('t1')['merge_sha'], git(self.repo, 'rev-parse', 'HEAD'))
        self.assertTrue(os.path.exists(os.path.join(self.repo, 'b.txt')))

    def test_second_lag_in_same_round_merges_directly(self):
        self.commit(self.repo, 'c.txt', 'main\n')
        self.step()
        self.pass_tests()
        self.step()
        self.commit(self.repo, 'd.txt', 'main again\n')          # main moves again after the tests pass
        a = self.step()
        self.assertEqual((a['action'], a['step']), ('merge', 'verify'))
        self.assertEqual(len(self.refreshes(qr.load('t1'))), 1)
        self.assertTrue(os.path.exists(os.path.join(self.repo, 'b.txt')))

    def test_conflict_restores_worktree_and_parks_with_files(self):
        self.commit(self.wt, 'a.txt', 'branch side\n')
        self.commit(self.repo, 'a.txt', 'main side\n')
        before = git(self.wt, 'rev-parse', 'HEAD')
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertIn('a.txt', a['reason'])
        self.assertIn('merge failed', a['reason'])
        self.assertEqual(self.merges, 0)
        self.assertEqual(git(self.wt, 'rev-parse', 'HEAD'), before)
        self.assertEqual(git(self.wt, 'status', '--porcelain'), '')
        with open(self.backlog) as f:
            t = json.load(f)['tasks'][0]
        self.assertEqual(t['status'], 'paused')
        self.assertIn('a.txt', t['paused_reason'])
        r = [s for s in t['stages'] if s['step'] == 'refresh']
        self.assertEqual((len(r), r[0]['outcome']), (1, 'fail'))

    def test_not_behind_merges_as_before(self):
        a = self.step()
        self.assertEqual((a['action'], a['step']), ('merge', 'verify'))
        self.assertEqual(self.merges, 1)
        self.assertEqual(self.refreshes(qr.load('t1')), [])


if __name__ == '__main__':
    unittest.main()
