"""Inner loop (a builder's run: capped selection, no CPU slot) and the slot queue (scheduler test/verify steps first)."""
import _util  # noqa: F401  replaces HOME first
import json, os, shutil, subprocess, tempfile, unittest
from unittest import mock

import cpu_queue, paths, quest_runner as qr, test_duration, test_loops, test_select


class Loops(unittest.TestCase):
    def setUp(self):                                             # markers/tickets age by mtime: pin the clock to the filesystem's
        p = mock.patch('time.time', _util.fs_clock)
        p.start()
        self.addCleanup(p.stop)

    def card(self, qid, since):                                  # a scheduler step waiting for the slot (marker this tick)
        st = {'id': qid, 'cpu_wait': since}
        p = os.path.join(paths.STATE, 'quest-runs', qid + '.json')
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, 'w') as f:
            f.write('{"id": "%s", "cpu_wait": %d}' % (qid, since))
        self.addCleanup(os.remove, p)
        test_loops._enqueue(st, since)
        self.addCleanup(test_loops.unqueue, st)
        return st

    def test_builder_all_selection_stays_capped_and_slot_free(self):
        said, many = [], [f'tests/test_x{i:02d}.py' for i in range(55)]
        with mock.patch.object(test_select, 'can_narrow', return_value=True), \
                mock.patch.object(test_select, 'selected', return_value=(many, 'selection needs the full suite (x)')), \
                mock.patch.object(test_loops, '_changed', return_value=[]), self.first([]):
            mode, args, fd = test_select.acquire(['-v'], test_select.REPO, say=said.append)
        self.assertEqual((mode, fd, args[:2], len(args)), ('selected', None, ['-v', test_select.QUICK], 41))
        self.assertIn("16 file(s) left out; the full suite will run in the scheduler's test step", ' '.join(said))
        self.assertEqual(test_select.used(1), 0)
        self.assertEqual(test_loops.cap(many, test_select.REPO, {'test_loops': {'inner_max_files': 0}})[0], many[:1])
        with mock.patch.object(test_duration, 'estimate', side_effect=lambda s, t: test_duration.STARTUP_S + 10 * t):
            self.assertEqual(test_loops.cap(many, test_select.REPO, {'test_loops': {'inner_max_s': 90}})[1], 47)

    def first(self, files):                                      # scheduler.json test_loops.first_files
        return mock.patch.object(test_loops, 'config', return_value=dict(test_loops.DEFAULTS, first_files=files))

    def test_rule_changed_and_often_failing_tests_survive_the_cap(self):
        many = [f'tests/test_a{i:03d}.py' for i in range(200)]
        rules, changed, often = ['tests/test_size_budget.py', 'tests/test_paths.py'], 'tests/test_goals.py', 'tests/test_scheduler.py'
        path = os.path.join(test_select.slot_dir(), test_loops.OFTEN)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        front = [*rules, changed, often, 'tests/test_heal.py', test_select.QUICK]
        for sel, note in ((many, None), ([changed, test_select.QUICK], 'selection needs the full suite (x)')):
            write(path, json.dumps({'tests/test_heal.py': 2, often: 7, 'tests/test_gone.py': 9, '../x.py': 9}))
            with mock.patch.object(test_select, 'selected', return_value=(sel, note)), self.first([*rules, 'tests/test_missing.py']), \
                    mock.patch.object(test_loops, '_changed', return_value=['docs/x.md', changed, 'tests/test_deleted.py']):
                files, _ = test_loops.inner(test_select.REPO)
                self.assertEqual(files[:6], front)
                self.assertEqual(test_loops.cap(files, test_select.REPO)[0], (front + many)[:40] if sel is many else front)
                for bad in ('{', '[1]', 'null', '{"tests/test_heal.py": "x", "tests/test_goals.py": 1}'):
                    write(path, bad)
                    self.assertEqual(test_loops.inner(test_select.REPO)[0][:4], [*rules, changed, test_select.QUICK], bad)
        for f in json.load(open(os.path.join(test_select.REPO, 'orchestration', 'scheduler.json')))['test_loops']['first_files']:
            there = os.path.isfile(os.path.join(test_select.REPO, f))      # an exported copy lacks two of them; a missing one is passed over (above)
            self.assertTrue(there or not os.path.exists(os.path.join(test_select.REPO, 'orchestration', 'engine-files.json')), f)

    def test_ended_test_step_writes_the_often_failed_list(self):
        now, logs = int(_util.fs_clock()), qr.state_dir('logs')
        cutoff = now - test_loops.OFTEN_DAYS * 86400
        path = os.path.join(test_select.slot_dir(), test_loops.OFTEN)
        fail = lambda *m: ''.join(f'FAIL: test_x ({x}.T.test_x)\n' for x in m)
        rows = [('zo1', 1, now - 60, now - 50, fail('test_heal', 'test_goals'), 1),
                ('zo1', 1, now - 30, now - 25, fail('test_heal'), 1),                    # rerun, same round
                ('zo1', 2, now - 20, now, fail('test_heal', 'test_nowhere'), 1),
                ('zo2', 1, cutoff - 120, cutoff - 60, fail('test_goals'), 1),            # ended before cutoff
                ('zo4', 1, cutoff - 60, cutoff + 60, fail('test_projects'), 1),          # started before, ended inside 14d
                ('zo3', 1, now - 50, now - 10, fail('test_goals'), 0)]
        for q, r, start, end, text, rc in rows:
            log = os.path.join(logs, f'{q}.test.r{r}.{start}.log')
            for p, t in ((log, text), (log + '.rc', f'{rc}\n')):
                write(p, t)
                os.utime(p, (end, end))
                self.addCleanup(os.remove, p)
        os.path.exists(path) and os.remove(path)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        st = {'id': 'zo1', 'step': 'test', 'round': 2, 'history': [], 'files': [], 'pid': None, 'test_runner': 'local',
              'log': os.path.join(logs, f'zo1.test.r2.{now - 20}.log'), 'step_started': now - 20}
        with mock.patch.object(qr, '_retry', return_value={'action': 'retry'}) as retry, \
                mock.patch.object(qr.outside, 'main_red', return_value=None):
            qr._step_test(st, {'id': 'zo1'}, {}, {}, now)
        retry.assert_called_once()
        self.assertEqual(json.load(open(path)), {'tests/test_heal.py': 2, 'tests/test_projects.py': 1, 'tests/test_goals.py': 1})

    def test_narrow_keeps_page_modules_rules_and_changed_before_often(self):
        said, path = [], os.path.join(test_select.slot_dir(), test_loops.OFTEN)
        write(path, json.dumps({'tests/test_heal.py': 5}))
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        changed = 'orchestration/tests/test_failure_cause.py'
        with mock.patch.object(test_select, 'selected', return_value=([changed, test_select.QUICK], 'selection needs the full suite (x)')), \
                mock.patch.object(test_loops, '_changed', return_value=[changed]):
            args = test_select.narrow([], test_select.REPO, said.append)
        self.assertIn('tests/test_page_modules.py::ModuleList,DesignTokensOnly', args[:9])
        self.assertIn('tests/test_page_modules.py::ModuleInBrowser', ' '.join(said))
        self.assertLess(args.index(changed), args.index('tests/test_heal.py'))
        said.clear()
        self.assertEqual(test_select.narrow(['tests/test_page_modules.py::ModuleInBrowser'], test_select.REPO, said.append),
                         [test_select.QUICK])
        self.assertIn('tests/test_page_modules.py::ModuleInBrowser', ' '.join(said))
        self.assertEqual(test_select.narrow(['tests/test_page_modules.py::ModuleList'], test_select.REPO, said.append),
                         [test_select.QUICK, 'tests/test_page_modules.py::ModuleList'])

    def test_step_waiting_behind_builder_request_is_served_first(self):
        held = test_select.take_free(1)
        builder = test_loops.join('wt-builder')                  # a builder asked for more first
        self.addCleanup(test_loops.leave, builder)
        st = self.card('zz-c1', 1000)                            # the scheduler's test step asks later
        self.assertEqual(test_loops.ahead(builder), ['card zz-c1'])
        os.close(held)
        self.assertIsNone(test_select.take(1, builder))          # the builder lets the card go first
        fd, _ = test_loops.step_take(st, 1, 1000)
        self.assertIsNotNone(fd)
        os.close(fd)

    def test_fifo_and_message_names_holder_and_position(self):
        held, rec = test_select.take_free(1), test_select.record('held', '/x/wt-holder', [])
        self.addCleanup(lambda: [os.close(x) for x in (held, rec)])
        first, second = self.card('zz-a', 1000), self.card('zz-b', 2000)
        self.assertEqual(test_loops.step_take(second, 1, 2000), (None, '; held by wt-holder; queue position 2'))
        self.assertEqual(test_loops.step_take(first, 1, 1000), (None, '; held by wt-holder; queue position 1'))

    def test_markers_live_in_the_slot_folder_and_leave_when_not_waiting(self):
        st = self.card('zz-m', 1000)                             # a builder's sandbox sees only the slot folder
        self.assertTrue(os.listdir(os.path.join(test_select.slot_dir(), 'queue')))
        self.assertIsNone(test_select.take(1))                   # hourly check / clock-shift: the card goes first
        test_loops.unqueue(st)                                   # the card waits on another card's verify instead
        fd = test_select.take(1)
        self.assertIsNotNone(fd)
        os.close(fd)

    def test_clock_shift_polling_without_ticket_keeps_its_place(self):
        held = test_select.take_free(1)
        self.addCleanup(test_loops.drop)
        self.assertIsNone(test_select.take(1))                   # clock-shift asks first (polls every 30 s, no ticket)
        later = test_loops.join('wt-later')                      # a builder asking for more comes after it
        self.addCleanup(test_loops.leave, later)
        os.close(held)
        self.assertIsNone(test_select.take(1, later))            # the builder waits behind the clock-shift
        fd = test_select.take(1)                                 # the clock-shift's next poll gets it
        self.assertIsNotNone(fd)
        os.close(fd)
        self.assertEqual([w for _, w in test_loops.other_waiters()], ['wt-later'])

    def test_explicit_files_bring_the_quick_test_and_cut_names_what_runs_next(self):
        said = []
        with mock.patch.object(test_select, 'can_narrow', return_value=True):
            args = test_select.acquire(['tests/test_cpu_slot.py'], test_select.REPO, say=said.append)[1]
        self.assertEqual(args, [test_select.QUICK, 'tests/test_cpu_slot.py'])
        many = [f'tests/test_x{i:02d}.py' for i in range(45)]
        with mock.patch.object(test_select, 'selected', return_value=(many, None)), \
                mock.patch.object(test_loops, '_changed', return_value=['orchestration/brief.py']), self.first([]):
            test_select.narrow([], test_select.REPO, said.append)
        self.assertIn("capped, 6 file(s) left out; the full suite will run in the scheduler's test step", said[-2])
        st = {'id': 'cap', 'step': 'test', 'round': 1}
        self.assertIsNone(test_loops.outer(st, many, {}, '/tmp', 1)[0])
        with mock.patch.object(test_select, 'selected', return_value=(many, None)), \
                mock.patch.object(test_loops, '_changed', return_value=['orchestration/quest_runner.py']), self.first([]):
            test_select.narrow([], test_select.REPO, said.append)  # shared machinery: the test step runs the full suite
        self.assertIn("shared machinery changed (orchestration/quest_runner.py); capped, 6 file(s) left out; the full suite", said[-2])

    def test_ticket_is_locked_before_a_scan_can_see_it(self):
        real, seen = os.rename, []
        def rename(a, b, **kw):                                  # another waiter scans between create and rename
            seen.append(test_loops.other_waiters())
            real(a, b, **kw)
        with mock.patch.object(test_loops.os, 'rename', rename):
            t = test_loops.join('wt-first')
        self.addCleanup(test_loops.leave, t)
        self.assertEqual((seen, test_loops.other_waiters()), ([[]], [(t[1], 'wt-first')]))


def git(cwd, *args):
    return subprocess.run(['git', '-C', cwd, '-c', 'user.name=t', '-c', 'user.email=t@t', *args], check=True,
                          capture_output=True, text=True).stdout.strip()


def write(path, text):
    with open(path, 'w') as f:
        f.write(text)


class SelectedVerifyThenDeploy(unittest.TestCase):
    """dc765005 (12-12): verify on main ran only selected tests (no .tree), so deploy.sh got no passed tree and ran the
    full suite inside the deploy timeout, waiting for the slot; it was parked 'deploy failed (timeout): ' with an empty log."""
    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, True)
        git(self.repo, 'init', '-q', '-b', 'main')
        os.makedirs(os.path.join(self.repo, 'hub-web'))
        write(os.path.join(self.repo, 'hub-web', 'deploy.sh'), '#!/bin/bash\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'merge wt-x')
        self.now, self.launched = 10_000, []
        state = tempfile.mkdtemp()                                # the last full pass is kept here: one per test
        self.addCleanup(shutil.rmtree, state, True)
        p = mock.patch.dict(os.environ, {'AVALON_STATE': state})
        p.start()
        self.addCleanup(p.stop)
        def launch(st, cmd, cwd=None, now=None, slot=None, full=False, **kw):
            st.update(log=os.path.join(self.repo, f'{st["step"]}.{len(self.launched)}.log'), pid=_util.NO_PID + 4242, step_started=now)
            self.launched.append((st['step'], cmd, full))
        for name, value in (('_repo', self.repo), ('_proj', {'deploy': 'hub-web/deploy.sh', 'test': 'tests/run.sh'}),
                            ('active', []), ('_unconfirmed', None), ('_deploy_holder', None), ('_is_reverted', False)):
            p = mock.patch.object(qr, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        self.modes = []
        def with_cpu(st, cfg, now, fn, mode=None):
            self.modes.append(f'{st["step"]}-{mode}' if mode else st['step'])
            return fn(None)
        for name, value in (('save', mock.Mock()), ('launch', launch), ('_with_cpu', with_cpu)):
            p = mock.patch.object(qr, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.script = os.path.join(self.repo, 'hub-web', 'deploy.sh')

    def finish(self, st, full, rc=0):
        if full:                                                  # a full run on main records its tree (selected runs do not)
            env = {}
            test_loops.tree_env(st, env, st['log'], True)
            test_loops.write_tree(self.repo, env[test_loops.LOG_TREE_ENV])
        for ext, text in (('', 'Ran 24 tests\nOK\n'), ('.rc', f'{rc}\n')):
            write(st['log'] + ext, text)

    def card(self, qid, **kw):
        return dict({'id': qid, 'step': 'verify', 'round': 3, 'history': [], 'merge_sha': git(self.repo, 'rev-parse', 'HEAD'),
                     'kind': 'change', 'files': ['hub-web/x.py'], 'pid': 1, 'log': os.path.join(self.repo, f'{qid}.sel.log')}, **kw)

    def deploy_until_launched(self, st, t):
        """Drive the deploy step: a full-suite run first if there is no pass on HEAD, then deploy.sh -> its command."""
        qr._step_deploy(st, {'id': st['id']}, {}, {}, t)
        if self.launched[-1][1] == ['tests/run.sh']:
            self.assertEqual((self.launched[-1][2], self.modes[-1], st['deploy_phase']), (True, 'deploy-tests', 'tests'))
            self.finish(st, True)
            qr._step_deploy(st, {'id': st['id']}, {}, {}, t + 450)
            qr._step_deploy(st, {'id': st['id']}, {}, {}, t + 460)
        self.assertEqual(self.launched[-1][0], 'deploy')
        return self.launched[-1][1]

    def assert_deploy_skips_suite(self, cmd):                     # deploy.sh gets HEAD's passed tree: no suite inside its timeout
        self.assertEqual(cmd[:2], ['env', f'{test_loops.TREE_ENV}={test_loops.tree(self.repo)}'])
        self.assertEqual(cmd[-1], self.script)

    def test_dc765005_selected_verify_then_deploy_runs_no_suite_inside_deploy(self):
        st = self.card('dc')
        self.finish(st, False)                                    # dc765005 r3: 24 selected tests OK, no .tree
        qr._step_verify(st, {'id': 'dc'}, {}, {}, self.now)
        self.assertEqual((st['step'], st['main_tree']), ('deploy', None))
        cmd = self.deploy_until_launched(st, self.now + 10)
        self.assertEqual([x[1] for x in self.launched], [['tests/run.sh'], cmd])   # full suite in the CPU slot, then deploy.sh
        self.assert_deploy_skips_suite(cmd)
        self.assertEqual(cmd[2], f'{test_loops.AT_ENV}={st["merge_sha"]}')

    def test_post_merge_card_also_gets_the_full_suite_before_deploy(self):
        st = self.card('pm')                                      # review blocker 1: contract with post_merge
        task = {'id': 'pm', 'contract': {'post_merge': [{'run_once': 'x'}], 'confirm_before_deploy': False}}
        self.finish(st, False)
        qr._step_verify(st, task, {}, {}, self.now)
        self.assertEqual(st['step'], 'post')
        st['post_applied'] = True
        qr._step_post(st, task, {}, {}, self.now + 5)
        self.assertEqual(st['step'], 'deploy')
        self.assert_deploy_skips_suite(self.deploy_until_launched(st, self.now + 10))
        self.assertEqual(self.launched[0][1], ['tests/run.sh'])

    def test_main_moved_after_full_pass_reruns_suite_in_slot_not_in_deploy(self):
        st = self.card('mv')                                      # review blocker 2: passed, then a non-deploying card merged
        st['main_tree'] = [test_loops.tree(self.repo), st['merge_sha']]
        write(os.path.join(self.repo, 'other.py'), 'x = 1\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'merge wt-other')
        st.update(step='deploy', pid=None)
        cmd = self.deploy_until_launched(st, self.now)
        self.assertEqual(self.launched[0][1], ['tests/run.sh'])
        self.assert_deploy_skips_suite(cmd)
        self.assertEqual(st['main_tree'][1], git(self.repo, 'rev-parse', 'HEAD'))

    def test_passed_tree_goes_straight_to_deploy(self):
        st = self.card('ok', step='deploy', pid=None, main_tree=[test_loops.tree(self.repo), 'm'])
        self.assert_deploy_skips_suite(self.deploy_until_launched(st, self.now))
        self.assertEqual(len(self.launched), 1)

    def finished_pass(self):                                      # card X: full pass on main in verify, then closed
        x = self.card('x')
        self.finish(x, True)
        qr._step_verify(x, {'id': 'x'}, {}, {}, self.now)
        return x['main_tree'], os.path.join(paths.STATE, test_loops.LAST_PASS)

    def test_finished_cards_pass_is_reused_until_main_moves(self):
        (tree, sha), path = self.finished_pass()
        got = test_loops.last_pass()
        self.assertEqual(got[:2], (tree, sha))
        self.assertIsInstance(got[2], int)
        y = self.card('y', step='deploy', pid=None, merge_sha='older')
        self.assertIsNone(test_loops.needs_full(y, self.script))
        self.assertEqual(test_loops.deploy_cmd(y, self.script, []),
                         ['env', f'{test_loops.TREE_ENV}={tree}', f'{test_loops.AT_ENV}={sha}', self.script])
        self.assertEqual(os.listdir(paths.STATE), [os.path.basename(path)])   # no temp file left
        write(self.script, '#!/bin/bash\n# local edit\n')
        self.assertEqual(test_loops.needs_full(y, self.script), tree)
        git(self.repo, 'commit', '-qam', 'main moves')
        self.assertEqual(test_loops.needs_full(y, self.script), test_loops.tree(self.repo))
        self.assertNotEqual(test_loops.tree(self.repo), tree)

    def test_snapshot_committed_between_merge_and_verify_keeps_the_pass(self):
        x = self.card('x')
        write(os.path.join(self.repo, 'snap'), 'snapshot\n')
        git(self.repo, 'add', '.')
        git(self.repo, 'commit', '-qm', 'snapshot')
        head, tree = git(self.repo, 'rev-parse', 'HEAD'), test_loops.tree(self.repo)
        self.assertNotEqual(test_loops.tree(self.repo, x['merge_sha']), tree)
        self.finish(x, True)
        qr._step_verify(x, {'id': 'x'}, {}, {}, self.now)
        y = self.card('y', step='deploy', pid=None, merge_sha='older')
        self.assertIsNone(test_loops.needs_full(y, self.script))
        self.assertEqual(test_loops.deploy_cmd(y, self.script, []),
                         ['env', f'{test_loops.TREE_ENV}={tree}', f'{test_loops.AT_ENV}={head}', self.script])

    def test_deploy_step_full_run_is_recorded_too(self):
        self.deploy_until_launched(self.card('x', step='deploy', pid=None), self.now)
        self.assertIsNone(test_loops.needs_full(self.card('y', step='deploy'), self.script))

    def test_bad_record_means_the_suite_runs(self):
        (tree, sha), path = self.finished_pass()
        y = self.card('y', step='deploy', pid=None)
        for text in ('', '{"tree": "', '[]', 'null', '"x"', '\udcff', json.dumps({'tree': tree}), json.dumps({'tree': tree, 'sha': None}),
                     json.dumps({'tree': [tree], 'sha': sha}), json.dumps({'tree': '0' * 40, 'sha': sha})):
            with open(path, 'w', errors='surrogateescape') as f:
                f.write(text)
            self.assertEqual(test_loops.needs_full(y, self.script), tree, text)
        os.remove(path)
        self.assertEqual(test_loops.needs_full(y, self.script), tree)
        os.mkdir(path)                                            # unreadable, and the next write fails quietly
        self.assertEqual(test_loops.needs_full(y, self.script), tree)
        self.assertEqual(self.finished_pass()[0], [tree, sha])

    def test_failed_or_quarantine_only_run_is_not_recorded(self):
        x = self.card('x')
        self.finish(x, True, rc=1)
        with mock.patch.object(qr, '_blocking', return_value=[]):   # only quarantined tests failed: the card goes on
            qr._step_verify(x, {'id': 'x'}, {}, {}, self.now)
        self.assertEqual((x['step'], x['main_tree']), ('deploy', None))
        x['log'] = os.path.join(self.repo, 'x.sel.log')
        test_loops.main_pass(x, self.repo, True)                  # even if asked: the run did not exit 0
        self.assertIsNone(test_loops.last_pass())

    def test_failed_suite_parks_not_deployed_and_resume_reruns_it(self):
        st = self.card('bad', step='deploy', pid=None)
        qr._step_deploy(st, {'id': 'bad'}, {}, {}, self.now)
        self.finish(st, True, rc=1)
        parked = []
        with mock.patch.object(qr, 'park', lambda st, why, now, **kw: parked.append(why)):
            qr._step_deploy(st, {'id': 'bad'}, {}, {}, self.now + 450)
        self.assertTrue(parked[0].startswith('NOT DEPLOYED: full suite on main failed before deploy (1)'))
        self.assertEqual(test_loops.needs_full(st, self.script), test_loops.tree(self.repo))   # resumed at deploy: rerun in the slot

    def test_once_per_tree(self):
        st = self.card('one', step='deploy', full_verified=test_loops.tree(self.repo))
        self.assertIsNone(test_loops.needs_full(st, self.script))
        self.assertIsNone(test_loops.needs_full(dict(st, full_verified=None), os.path.join(self.repo, 'other', 'deploy.sh')))

    def test_deploy_timeout_park_reason_names_the_phase(self):
        st = {'id': 'dc3', 'step': 'deploy', 'round': 3, 'history': [], 'pid': 1, 'merge_sha': 'm',
              'log': os.path.join(self.repo, 'deploy.slow.log')}
        write(st['log'], 'phase: tests running (full suite) (10:35:00 UTC)\n')   # as deploy.sh writes it before run.sh
        parked = []
        with mock.patch.object(qr, 'poll', return_value='timeout'), \
                mock.patch.object(qr, 'park', lambda st, why, now, **kw: parked.append(why)), \
                mock.patch.object(qr, '_open_followups', mock.Mock()):
            qr._step_deploy(st, {'id': 'dc3'}, {}, {}, self.now)
        self.assertEqual(len(parked), 1)
        self.assertIn('deploy failed (timeout): phase: tests running', parked[0])

    def test_deploy_logs_each_phase_and_its_suite_takes_the_deploy_rank(self):
        with open(os.path.join(os.path.dirname(test_loops.__file__), '..', 'hub-web', 'deploy.sh')) as f:
            text = f.read()
        marks = ['phase "tests skipped"', 'phase "tests running', 'phase "tests passed"', 'phase "rehearsal"', 'phase "restart"', 'phase "checks"']
        self.assertEqual([text.index(m) for m in marks], sorted(text.index(m) for m in marks))
        self.assertIn('AVALON_CPU_RANK=deploy python3 ../orchestration/test_sandbox.py suite ..', text)
        self.assertNotIn('../tests/run.sh 2>', text)              # never outside the sandbox
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with mock.patch.dict(os.environ, {cpu_queue.RANK_ENV: 'deploy'}):
            cpu_queue.claim(d, 'run.sh-core-1', 'build', None, None, self.now)
        with mock.patch.dict(os.environ, {cpu_queue.RANK_ENV: 'verify'}):   # only the deploy rank can be asked for
            cpu_queue.claim(d, 'run.sh-wt-2', 'build', None, None, self.now)
        ranks = {c['key']: c['rank'] for c in map(cpu_queue._read, (cpu_queue._path(cpu_queue._dir(d), k) for k in ('run.sh-core-1', 'run.sh-wt-2')))}
        self.assertEqual(ranks, {'run.sh-core-1': cpu_queue.RANKS['deploy'], 'run.sh-wt-2': cpu_queue.LOWEST})


class ListOfSkips(unittest.TestCase):
    """AVALON_TEST_LIST_SKIPS of tests/run.sh, read by test_test_loops.skipped_files."""
    FILES = {
        'tests/test_none.py': 'import unittest\nclass N(unittest.TestCase):\n    def test_it(self): pass\n',
        'tests/test_one.py': 'import unittest\nclass A(unittest.TestCase):\n    def test_a(self): self.SKIP("so")\n    def test_b(self): print("OK (skipped=7)")\n',
        'tests/test_sub.py': 'import unittest\nclass S(unittest.TestCase):\n    def test_a(self):\n        for i in "a) (b : c", "d":\n            with self.subTest(i): self.SKIP("so")\n',
        'tests/test_class.py': 'import unittest\nclass C(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls): raise unittest.SKIPTEST("so")\n    def test_a(self): pass\n    def test_b(self): pass\n',
        'tests/test_module.py': 'import unittest\ndef setUpModule(): raise unittest.SKIPTEST("so")\nclass M(unittest.TestCase):\n    def test_a(self): pass\n',
        'tests/test_uses.py': 'from test_one import A\n',                          # runs a class of another file
        'orchestration/tests/test_side.py': 'import os, unittest\nclass D(unittest.TestCase):\n    def test_it(self): self.assertNotIn("AVALON_TEST_LIST_SKIPS", os.environ)\n'}
    WANT = {'tests/test_none.py': 0, 'tests/test_one.py': 2, 'tests/test_sub.py': 2, 'tests/test_class.py': 1, 'tests/test_module.py': 1, 'tests/test_uses.py': 2,
            'orchestration/tests/test_side.py': 0}

    def test_what_run_sh_writes_is_what_the_test_step_reads(self):
        root = tempfile.mkdtemp(prefix='skips-')
        self.addCleanup(shutil.rmtree, root, True)
        for name, text in self.FILES.items():
            os.makedirs(os.path.dirname(os.path.join(root, name)), exist_ok=True)
            with open(os.path.join(root, name), 'w') as f:
                f.write(text.replace('SKIPTEST', 'Skip' + 'Test').replace('SKIP', 'skip' + 'Test'))
        sh = shutil.copy(os.path.join(_util.CORE, 'tests', 'run.sh'), os.path.join(root, 'tests'))

        def run(*args, rc=0, **env):
            got = subprocess.run(['bash', sh, *args], env=_util.safe_env(os.environ['HOME'], **env), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
            self.assertEqual(got.returncode, rc, got.stdout)
            return got.stdout
        whole = run(AVALON_TEST_LIST_SKIPS='1')
        self.assertEqual(test_loops.skipped_files(whole), self.WANT, whole)
        parts = '\n'.join(run(AVALON_TEST_LIST_SKIPS='1', AVALON_TEST_PART=f'{i}/3') for i in (1, 2, 3))
        self.assertEqual({p: bool(n) for p, n in test_loops.skipped_files(parts).items()}, {p: bool(n) for p, n in self.WANT.items()}, parts)
        plain = run('tests/test_one.py')                                            # not asked for: as before
        self.assertNotRegex(plain, '(?m)^(FILE|SKIP): ')
        self.assertIsNone(test_loops.skipped_files(plain))
        with open(os.path.join(root, 'tests', 'test_red.py'), 'w') as f:            # a failed run still fails, and proves nothing
            f.write('import unittest\nclass R(unittest.TestCase):\n    def test_it(self): self.fail()\n')
        red = run('tests/test_red.py', rc=1, AVALON_TEST_LIST_SKIPS='1')
        self.assertEqual((qr.failed_tests(red), test_loops.skipped_files(red)), (['test_red.R.test_it'], None))


if __name__ == '__main__':
    unittest.main()
