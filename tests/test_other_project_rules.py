"""A project that is not Avalon and whose main branch is not called main: a parked card is resumed by the same rules (rescue.py).
That the checks of Avalon's own code leave its files alone is in test_hardcode_guard.py: that file is not exported, so nothing here may import it."""
import _util  # noqa: F401  moves HOME first
import json, os, re, subprocess, tempfile, unittest
from unittest import mock

import projects, rescue, scheduler

CFG = _util.fixture_config('scheduler.json', load=True)
NOW = 1796536800                                    # 14:00 in Taipei, outside quiet hours


class RescueOnTrunk(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.state, self.wts, self.repo, self.backlog = (os.path.join(tmp, n) for n in ('state', 'wts', 'repo', 'tasks.json'))
        os.makedirs(os.path.join(self.state, 'quest-runs', 'parked'))
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_STATE': self.state, 'AVALON_WORKTREES': self.wts}))
        self.git(tmp, 'init', '-q', '-b', 'trunk', self.repo)
        self.commit(self.repo, 'app.py', 'x = 1\n', NOW - 3600)
        shop = {'repo': self.repo, 'test': 'true', 'default_branch': 'trunk'}
        self.enterContext(mock.patch.object(projects, 'load', return_value={'core': projects.get('core'), 'shop': shop}))
        self.wt = os.path.join(self.wts, 'wt-c1')
        self.git(self.repo, 'worktree', 'add', '-q', '-b', 'avalon/wt-c1', self.wt, 'trunk')
        self.commit(self.wt, 'feature.py', 'y = 2\n', NOW - 1800)

    def git(self, cwd, *args, ts=NOW):
        env = dict(os.environ, **{f'GIT_{w}_{k}': v for w in ('AUTHOR', 'COMMITTER') for k, v in (('NAME', 't'), ('EMAIL', 't@l'), ('DATE', f'@{ts}'))})
        return subprocess.run(['git', '-C', cwd, *args], check=True, capture_output=True, text=True, env=env).stdout.strip()

    def commit(self, cwd, rel, text, ts):
        with open(os.path.join(cwd, rel), 'w') as f:
            f.write(text)
        self.git(cwd, 'add', rel)
        self.git(cwd, 'commit', '-qm', rel, ts=ts)

    def park(self, detail, **extra):
        st = dict({'id': 'c1', 'step': 'parked', 'round': 2, 'wt': 'wt-c1', 'pid': None, 'repo': self.repo, 'project': 'shop', 'crew': ['claude', 'opus'],
                   'history': [{'ts': NOW - 600, 'event': 'park', 'detail': f'parked at round 2: {detail}'}]}, **extra)
        with open(os.path.join(self.state, 'quest-runs', 'parked', 'c1.json'), 'w') as f:
            json.dump(st, f)
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [{'id': 'c1', 'project': 'shop', 'status': 'paused', 'paused_reason': detail, 'grade': 'dev'}]}, f)

    def tick(self, now=NOW):
        return [a['action'] for a in rescue.tick(now, CFG, self.backlog)]

    def test_failed_tests_wait_for_a_new_commit_on_trunk(self):
        self.park('ladder exhausted: test still failing after 2 round(s)')
        self.assertEqual(self.tick(), [])
        self.commit(self.repo, 'fix.py', 'ok\n', NOW - 100)
        self.assertEqual(self.tick(), ['rescue'])
        self.assertTrue(os.path.exists(os.path.join(self.wt, 'fix.py')))                   # trunk is in the branch

    def test_a_passing_trouble_is_retried(self):                                           # every kind merges the main branch first
        self.park('build failed: LockTimeout: lock busy')
        self.assertEqual(self.tick(NOW + 300), ['rescue'])

    def test_a_merge_that_was_undone_comes_back_with_its_change(self):
        self.git(self.repo, 'merge', '--no-ff', '-qm', 'merge wt-c1', 'avalon/wt-c1')
        sha = self.git(self.repo, 'rev-parse', 'HEAD')
        self.git(self.repo, 'revert', '--no-edit', '-m', '1', sha, ts=NOW - 100)
        self.park('tests on main after merge failed (1); reverted', merge_sha=sha)
        self.assertEqual(self.tick(), ['rescue'])
        self.assertEqual(self.git(self.repo, 'diff', '--name-only', 'trunk...avalon/wt-c1'), 'feature.py')

    def test_resume_by_hand_sees_what_the_branch_changed(self):
        self.park('review: no verdict', files=['feature.py'])
        self.assertEqual(rescue._branch_changed(json.load(open(os.path.join(self.state, 'quest-runs', 'parked', 'c1.json')))), ['feature.py'])

    def test_with_a_remote_the_fetched_branch_counts(self):
        self.git(self.repo, 'update-ref', 'refs/remotes/origin/trunk', 'trunk')
        self.park('LockTimeout')
        projects.load.return_value['shop'].update(integration='remote_branch', remote='origin')
        with open(os.path.join(self.state, 'quest-runs', 'parked', 'c1.json')) as f:
            st = json.load(f)
        self.assertEqual(rescue._main(st), 'refs/remotes/origin/trunk')
        self.commit(self.repo, 'local.py', 'not pushed\n', NOW - 100)
        self.assertIsNone(rescue.merge_main(st))
        self.assertFalse(os.path.exists(os.path.join(self.wt, 'local.py')))                # the local trunk is not what counts

    def test_a_project_that_is_gone_merges_nothing(self):
        self.park('LockTimeout')
        del projects.load.return_value['shop']
        self.assertEqual(self.tick(NOW + 300), [])

    def three_cards(self, detail, **task):
        """c1 and c3 belong to shop, c2 to gone: a project that leaves the settings once c2 has passed its checks, right before its merge."""
        projects.load.return_value['gone'] = dict(projects.load.return_value['shop'])
        for n, (qid, project) in enumerate((('c1', 'shop'), ('c2', 'gone'), ('c3', 'shop'))):
            if qid != 'c1':
                self.git(self.repo, 'worktree', 'add', '-q', '-b', f'avalon/wt-{qid}', os.path.join(self.wts, f'wt-{qid}'), 'trunk')
            with open(os.path.join(self.state, 'quest-runs', 'parked', f'{qid}.json'), 'w') as f:
                json.dump({'id': qid, 'step': 'parked', 'round': 2, 'wt': f'wt-{qid}', 'pid': None, 'repo': self.repo, 'project': project,
                           'crew': ['claude', 'opus'], 'history': [{'ts': NOW - 600 + n, 'event': 'park', 'detail': f'parked at round 2: {detail}'}]}, f)
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [{'id': q, 'project': p, 'status': 'paused', 'paused_reason': detail, 'grade': 'dev', **task}
                                 for q, p in (('c1', 'shop'), ('c2', 'gone'), ('c3', 'shop'))] + [{'id': 'p', 'status': 'done'}]}, f)
        merge = rescue.merge_main

        def leaves(st):
            if st['id'] == 'c2':
                projects.load.return_value.pop('gone', None)
            return merge(st)
        self.enterContext(mock.patch.object(rescue, 'merge_main', leaves))
        self.enterContext(mock.patch.object(rescue, 'slots_full', return_value=None))

    def check_only_c2_waits(self, acts, action):
        self.assertCountEqual([(a['id'], a['action']) for a in acts], [('c1', action), ('c2', 'rescue-wait'), ('c3', action)])
        self.assertIn("unknown project 'gone'", next(a['reason'] for a in acts if a['id'] == 'c2'))
        with open(self.backlog) as f:
            self.assertEqual([t['status'] for t in json.load(f)['tasks'][:3]], ['todo', 'paused', 'todo'])
        self.assertEqual(os.listdir(os.path.join(self.state, 'quest-runs', 'parked')), ['c2.json'])

    def test_a_project_that_leaves_during_the_run_stops_only_its_own_card(self):
        self.three_cards('LockTimeout')
        self.check_only_c2_waits(rescue.tick(NOW + 600, CFG, self.backlog), 'rescue')
        with open(os.path.join(self.state, 'rescue.json')) as f:
            self.assertEqual(json.load(f)['count'], 2)                                      # the rescues before and after it are counted

    def test_the_release_of_a_chain_does_not_stop_there_either(self):
        self.three_cards('chain predecessor p parked', after='p')
        self.check_only_c2_waits(rescue.chain_unpause(NOW, self.backlog, cfg=CFG), 'chain-unpause')
        self.assertEqual(rescue.chain_unpause(NOW, self.backlog, cfg=CFG), [])              # the same reason is noted once

    def test_by_hand_a_project_that_is_gone_merges_nothing_either(self):
        self.git(self.repo, 'branch', 'main', 'trunk')                                      # an old branch with that name still exists
        self.git(self.repo, 'checkout', '-q', 'main')
        self.commit(self.repo, 'old.py', 'old\n', NOW - 100)
        self.park('LockTimeout')
        del projects.load.return_value['shop']
        head = self.git(self.wt, 'rev-parse', 'HEAD')
        for step, cause in (('scope', 'main_moved'), ('review', 'flaky_check')):
            with self.subTest(step), self.assertRaisesRegex(RuntimeError, "unknown project 'shop'"):
                rescue.resume('c1', step, cause, now=NOW, cfg=CFG, backlog=self.backlog)
        with self.assertRaises(ValueError):
            rescue.merge_main({'id': 'c1', 'wt': 'wt-c1', 'repo': self.repo, 'project': 'shop'})
        self.assertEqual(self.git(self.wt, 'rev-parse', 'HEAD'), head)
        self.assertTrue(os.path.exists(os.path.join(self.state, 'quest-runs', 'parked', 'c1.json')))

    def test_status_is_english(self):
        self.park('LockTimeout')
        with mock.patch.object(scheduler, 'BACKLOG', self.backlog):
            out = rescue.status(NOW + 300)
        self.assertIn('rescued today: 0/6', out)
        self.assertIsNone(re.search('[一-鿿]', out), out)

    def test_status_is_english_for_every_recorded_reason(self):
        for reason, want in (('remote: 節點沒回應', 'remote: the node did not answer'), ('remote: 磁碟 已滿,sda1', 'remote: [...],sda1 (not in English'),
                             ('上線失敗被退回,合併已撤銷 (deploy failed and was rolled back; merge point abc)', '| (deploy failed and was rolled back')):
            with self.subTest(reason), mock.patch.object(scheduler, 'BACKLOG', self.backlog):
                self.park(reason)
                out = rescue.status(NOW + 300)
                self.assertIn(want, out)
                self.assertIsNone(re.search('[　-〿一-鿿＀-￯]', out), out)


if __name__ == '__main__':
    unittest.main()
