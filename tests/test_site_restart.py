"""The scheduler restarts the site once after merges that changed files it has loaded (orchestration/site_restart.py)."""
import _util  # noqa: F401  moves HOME first
import json, os, shutil, subprocess, sys, tempfile, unittest
from types import SimpleNamespace
from unittest import mock

import cpu_queue, deploy_guard, paths, quest_runner as qr, scheduler, site_restart, test_loops, test_sandbox

NOW = 1_000_000


class SiteRestart(unittest.TestCase):
    def setUp(self):
        self.repo, state = tempfile.mkdtemp(), tempfile.mkdtemp()
        for d in (self.repo, state):
            self.addCleanup(shutil.rmtree, d, True)
        self.git('init', '-q', '-b', 'main')
        self.commit('hub-web/deploy.sh', '#!/bin/bash\n')
        self.first = self.commit('orchestration/a.py', 'a = 1\n')
        self.launched, self.t = [], NOW
        self.proj = {'deploy': 'hub-web/deploy.sh', 'test': 'tests/run.sh'}

        def launch(st, cmd, cwd=None, now=None, slot=None, full=False):
            self.assertIsNotNone(slot)
            st.update(log=os.path.join(state, f'{len(self.launched)}.log'), pid=_util.NO_PID + 4242, step_started=now)
            self.launched.append(cmd)
            self.cwd = cwd
        for p in (mock.patch.dict(os.environ, {'AVALON_STATE': state}), mock.patch.object(qr, 'MAIN', self.repo),
                  mock.patch.object(qr, '_proj', lambda st: self.proj), mock.patch.object(qr, 'launch', launch),
                  mock.patch.object(qr, '_alive', return_value=True), mock.patch.object(qr, '_sweep'),
                  mock.patch.object(deploy_guard, 'LAST_GOOD', state + '/last-good')):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(cpu_queue.drop, site_restart.KEY)
        self.site_starts()
        self.passed()

    def git(self, *args):
        return subprocess.run(['git', '-C', self.repo, '-c', 'user.name=t', '-c', 'user.email=t@t', *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, path, text):
        full = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w') as f:
            f.write(text)
        self.git('add', '.')
        self.git('commit', '-qm', 'merge')
        return self.git('rev-parse', '--short', 'HEAD')

    def site_starts(self):
        site_restart.record(self.repo, {'orchestration/a.py': site_restart.blob(self.repo + '/orchestration/a.py')})

    def passed(self):                           # a full pass of main's tree is on record
        test_loops._save_pass(test_loops.tree(self.repo), 'sha', at=NOW)

    def merge(self, text='a = 2\n'):
        sha = self.commit('orchestration/a.py', text)
        self.passed()
        return sha

    def tick(self):
        self.t += 30
        return site_restart.tick(qr, {'cpu_slots': 1}, self.t)

    def end(self, rc, text='done\n'):
        log = json.load(open(site_restart._path(site_restart.KEY)))['log']
        for ext, body in (('', text), ('.rc', f'{rc}\n')):
            with open(log + ext, 'w') as f:
                f.write(body)
        return self.tick()

    def quest(self, qid, step, *sub, **kw):
        with open(qr._path(qid, sub), 'w') as f:
            json.dump(dict({'id': qid, 'step': step, 'round': 1, 'history': [], 'started': 1}, **kw), f)

    def test_two_merges_share_one_restart_with_the_arguments_of_a_deploy(self):
        shas = [self.merge(), self.merge('a = 3\n')]
        self.assertEqual(self.tick(), [])
        tree = test_loops.tree(self.repo)
        self.assertEqual(self.launched, [['env', f'{test_loops.TREE_ENV}={tree}', f'{test_loops.AT_ENV}=sha', self.repo + '/hub-web/deploy.sh']])
        self.assertEqual(self.tick(), [])       # still running
        self.site_starts()
        row, = self.end(0)
        self.assertEqual(row['action'], 'site-restart')
        for sha in shas:
            self.assertIn(sha, row['reason'])
        self.assertEqual((self.tick(), len(self.launched)), ([], 1))

    def test_a_refused_suite_restarts_nothing_and_says_why(self):
        self.commit('orchestration/a.py', 'a = 2\n')                          # no full pass for this tree: the suite runs first
        with mock.patch.object(qr, 'main_copy', return_value=(self.repo, None)):
            self.tick()
        self.assertEqual(self.launched, [['tests/run.sh']])
        path = site_restart._path(site_restart.KEY)
        with open(path) as f:
            st = json.load(f)
        with open(path, 'w') as f:
            json.dump(dict(st, sandbox='refused: made-up reason'), f)
        row, = self.end(test_sandbox.REFUSED, '[sandbox] NOT RUN: made-up reason\n')
        self.assertIn('failed (not run, refused by the sandbox: made-up reason)', row['reason'])
        self.assertEqual((row['also_rolled_back'], len(self.launched)), ([], 1))

    def test_the_suite_that_the_deploy_script_ran_is_noted(self):
        self.merge()
        self.tick()
        self.end(0, 'phase: tests running\n[sandbox] partial: made-up reason\n[sandbox] isolated: by a test\n')
        with open(site_restart._path(site_restart.KEY)) as f:
            self.assertEqual(json.load(f)['sandbox'], 'partial: made-up reason')

    def test_once_even_when_the_site_did_not_write_its_record(self):
        self.merge()
        self.tick()
        self.assertEqual(len(self.end(0)), 1)
        self.assertEqual((self.tick(), len(self.launched)), ([], 1))

    def test_nothing_to_do(self):
        self.commit('orchestration/other.py', 'x = 1\n')                     # not loaded
        self.tick()
        with open(self.repo + '/orchestration/a.py', 'w') as f:              # nobody committed it
            f.write('a = 9\n')
        self.tick()
        self.merge()
        self.site_starts()                                                   # a deploy came first
        self.tick()
        self.merge('a = 4\n')
        self.proj = {'test': 'tests/run.sh'}                                 # no deploy script
        self.tick()
        self.assertEqual(self.launched, [])

    def test_waits_for_quests_confirmations_and_stop(self):
        self.merge()
        for step in ('verify', 'post', 'confirm', 'deploy'):
            self.quest('q1', step)
            self.tick()
            self.assertEqual(self.launched, [], step)
        os.remove(qr._path('q1'))
        self.quest('q2', 'parked', 'parked', needs_owner=True, owner_step='confirm')
        self.tick()
        os.remove(qr._path('q2', ('parked',)))
        off = os.path.join(paths.STATE, 'scheduler.off')
        open(off, 'w').close()
        self.tick()
        os.remove(off)
        stop = SimpleNamespace(current=lambda: {'scope': 'work'}, __spec__=mock.Mock())
        with mock.patch.dict(sys.modules, stopping=stop):
            self.tick()
        self.assertEqual(self.launched, [])
        self.quest('q3', 'build')
        self.tick()
        self.assertEqual(len(self.launched), 1)

    def test_no_quest_deploys_or_merges_while_it_runs(self):
        self.merge()
        self.tick()
        me = {'id': 'q1', 'step': 'deploy', 'started': 1}
        self.assertEqual(qr._deploy_holder(me), site_restart.KEY)
        self.addCleanup(cpu_queue.drop, 'q1')
        cpu_queue.claim(None, 'q1', 0, 'P0', None, 5)
        cpu_queue.claim(None, 'q1', 0, 'P0', None, self.t)
        self.assertFalse(cpu_queue.may_take('q1', now=self.t))
        self.end(0)
        self.assertIsNone(qr._deploy_holder(me))
        self.assertTrue(cpu_queue.may_take('q1', now=self.t))

    def test_running_job_is_tried_again_without_a_row(self):
        self.merge()
        self.tick()
        self.assertEqual(self.end(2), [])
        self.tick()
        self.assertEqual(len(self.launched), 2)

    def test_suite_first_without_a_full_pass_and_only_in_the_slot(self):
        self.commit('orchestration/a.py', 'a = 2\n')
        slot = qr.cpu_take(1, False)            # a quest's tests run
        self.tick()
        self.assertEqual(self.launched, [])
        os.close(slot)
        self.tick()
        self.assertEqual((self.launched, self.cwd), ([['tests/run.sh']], os.path.join(paths.WORKTREES, 'main-site-restart')))
        self.assertTrue(os.path.exists(self.cwd + '/orchestration/a.py'))
        with open(json.load(open(site_restart._path(site_restart.KEY)))['log'] + '.tree', 'w') as f:
            f.write(test_loops.tree(self.repo))
        self.assertEqual(self.end(0), [])
        self.assertFalse(os.path.exists(os.path.join(paths.WORKTREES, 'main-site-restart')))
        self.assertEqual(self.cwd, self.repo + '/hub-web')                     # the deploy script itself stays in the main folder
        self.assertEqual((len(self.launched), self.launched[1][1][:len(test_loops.TREE_ENV)]), (2, test_loops.TREE_ENV))

    def edit(self, text='#!/bin/bash\n# edited\n'):       # a tracked file that the site has not loaded
        with open(self.repo + '/hub-web/deploy.sh', 'w') as f:
            f.write(text)

    def waiting(self):
        with open(site_restart._path(site_restart.KEY)) as f:
            return json.load(f).get('waiting')

    def test_uncommitted_change_waits_and_holds_no_merges(self):
        self.merge()
        self.edit()
        self.assertEqual((self.tick(), self.tick(), self.launched), ([], [], []))
        self.assertIn('the main checkout has uncommitted changes: hub-web/deploy.sh;', self.waiting())
        self.assertFalse(site_restart.running())
        self.addCleanup(cpu_queue.drop, 'q1')
        cpu_queue.claim(None, 'q1', 0, 'P0', None, self.t)
        self.assertTrue(cpu_queue.may_take('q1', now=self.t))
        cpu_queue.drop('q1')
        self.edit('#!/bin/bash\n')
        self.tick()
        self.assertEqual((len(self.launched), self.waiting()), (1, None))

    def test_change_made_while_the_suite_runs_waits_and_the_suite_is_not_repeated(self):
        self.commit('orchestration/a.py', 'a = 2\n')
        self.tick()
        self.assertEqual(self.launched, [['tests/run.sh']])
        with open(json.load(open(site_restart._path(site_restart.KEY)))['log'] + '.tree', 'w') as f:
            f.write(test_loops.tree(self.repo))
        self.edit()
        self.assertEqual((self.end(0), self.tick(), len(self.launched)), ([], [], 1))
        self.assertIn('hub-web/deploy.sh', self.waiting())
        self.edit('#!/bin/bash\n')
        self.tick()
        self.assertEqual((len(self.launched), self.launched[1][-1]), (2, self.repo + '/hub-web/deploy.sh'))
        self.assertIn(test_loops.TREE_ENV, self.launched[1][1])                # deploy.sh gets the pass, so it runs no suite itself

    def test_failed_suite_restarts_nothing_until_the_code_changes(self):
        self.commit('orchestration/a.py', 'a = 2\n')
        self.tick()
        row, = self.end(1)
        self.assertEqual((row['action'], row['also_rolled_back']), ('site-restart-failed', []))
        self.commit('backlog/tasks.json', '{}')
        self.tick()
        self.assertEqual(len(self.launched), 1)
        self.commit('tests/test_a.py', 'fixed = 1\n')
        self.tick()
        self.assertEqual(self.launched, [['tests/run.sh']] * 2)

    def test_a_suite_cut_off_by_the_limit_is_tried_once_more(self):
        cut = '....Timeout (0:14:40)!\nThread 0x1 (most recent call first):\n'
        for n, (rc, text) in enumerate(((1, cut), (124, ''), ('timeout', ''))):
            self.commit('orchestration/a.py', f'a = {n + 2}\n')              # new code: one more try again
            before = len(self.launched)
            self.tick()
            with mock.patch.object(qr, 'poll', return_value=rc):
                first, = self.end(1, text)
                self.tick()
                second, = self.end(1, text)
            self.assertEqual((first['action'], second['action']), ('wait', 'site-restart-failed'))
            for row in (first, second):
                self.assertIn(f'the full suite on main did not finish in {qr.TEST_S} s', row['reason'])
                self.assertNotIn('failed', row['reason'])
            self.assertEqual((self.tick(), len(self.launched) - before), ([], 2))

    def test_a_cut_off_run_with_a_failed_test_is_not_tried_again(self):
        self.commit('orchestration/a.py', 'a = 2\n')
        self.tick()
        row, = self.end(1, 'FAIL: test_a (x.Y)\nTimeout (0:14:40)!\n')
        self.assertEqual((row['action'], self.tick(), len(self.launched)), ('site-restart-failed', [], 1))
        self.assertIn('the full suite on main failed (1)', row['reason'])

    def test_a_failure_mark_before_the_cut_is_a_failed_test(self):
        tail = 'Timeout (0:14:40)!\nThread 0x1 (most recent call first):\n'
        marks = ('F', 'E', '..F', '..E..s', 'F..', '..F.a line from a test\n....', '..F\nnote\n', 'some outputE')
        for n, mark in enumerate(marks):
            self.commit('orchestration/a.py', f'a = {n + 2}\n')
            before = len(self.launched)
            self.tick()
            row, = self.end(1, mark + tail)
            self.assertEqual((row['action'], self.tick(), len(self.launched) - before), ('site-restart-failed', [], 1), mark)
            self.assertIn('the full suite on main failed (1)', row['reason'])

    def test_no_copy_for_the_suite_is_tried_once_more_and_is_no_failed_suite(self):
        self.commit('orchestration/a.py', 'a = 2\n')
        with mock.patch.object(qr, '_detached_wt', return_value=('/x', 'disk full')):
            self.assertEqual(self.tick(), [])
            row, = self.tick()
            self.assertEqual(self.tick(), [])
        self.assertEqual((row['action'], self.launched), ('site-restart-failed', []))
        self.assertIn('environment problem, no temporary work copy', row['reason'])
        self.assertNotIn('suite', row['reason'])

    def test_site_that_does_not_come_back_takes_the_merges_back(self):
        deploy_guard.write_last(self.git('rev-parse', self.first), [], now=NOW)
        sha = self.merge()
        full = self.git('rev-parse', 'HEAD')
        self.quest('q1', 'done', 'done', merge_sha=full)
        self.quest('q2', 'build', merge_sha=full)
        self.tick()
        self.git('revert', '--no-edit', full)   # what deploy.sh does before exit 4
        deploy_guard.write_reverted([full], now=NOW)
        with mock.patch.object(qr, '_finish_task') as finish, mock.patch.object(qr, '_keep_reverted_branch'):
            row, = self.end(4)
        self.assertEqual(sorted(row['also_rolled_back']), ['q1', 'q2'])
        self.assertIn(f'merges taken back: {sha}', row['reason'])
        self.assertIn('reverted by a failed deploy', finish.call_args_list[-1].args[1])
        self.assertTrue(os.path.exists(qr._path('q1', ('parked',))))
        self.assertEqual((self.tick(), len(self.launched)), ([], 1))

    def test_a_scheduler_tick_restarts_and_writes_one_row(self):
        self.merge()
        cfg = dict(_util.fixture_config(load=True), cpu_slots=1)
        with mock.patch.object(scheduler, 'load_config', return_value=cfg), mock.patch.object(scheduler, 'load_tasks', return_value={}), \
                mock.patch.object(scheduler, 'load_quests', return_value=[]):
            scheduler.tick(NOW)
            self.assertEqual(len(self.launched), 1)
            self.t = NOW
            log = json.load(open(site_restart._path(site_restart.KEY)))['log']
            with open(log + '.rc', 'w') as f:
                f.write('0\n')
            scheduler.tick(NOW + 60)
        with open(os.path.join(paths.STATE, 'scheduler-actions.jsonl')) as f:
            rows = [r for r in map(json.loads, f) if r['id'] == site_restart.KEY]
        self.assertEqual([r['action'] for r in rows], ['site-restart'])


if __name__ == '__main__':
    unittest.main()
