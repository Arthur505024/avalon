"""The scheduler's runner: state changes in orchestration/quest_runner.py and the start gates in scheduler.tick.
Popen and the git output are fake: no real state is touched and nothing is dispatched."""
import _util  # noqa: F401  replaces HOME first
import paths    # defaults for host paths are written only in paths.py
import fcntl, json, os, re, shutil, subprocess, tempfile, time, unittest
from unittest import mock

import nightly
import quest_runner as qr
import scheduler

CFG = _util.fixture_config('scheduler.json', load=True)
NOW = 1_800_000_000
WT = 'wt-1234abcd'
CONTRACT = {'done_when': 'button shows', 'allowed_paths': ['orchestration/foo.py', 'hub-web/index.src.html'],
            'max_diff_lines': 50, 'verify': 'tests pass', 'not_doing': 'no redesign',
            'confirm_before_deploy': False}   # new contracts always say it; for an old one the merged files decide (test_confirm_from_diff)


def task(id='t1', grade='simple', priority='P1', contract=CONTRACT, **kw):
    return {'id': id, 'title': 'Fix the thing', 'status': 'todo', 'grade': grade, 'priority': priority,
            **({'contract': dict(contract)} if contract else {}), **kw}


class FakeProc:
    def __init__(self, pid):
        self.pid = pid


OUTCOME_KEYS = {'card', 'kind', 'step', 'round', 'result', 'cause', 'detail', 'crew', 'elapsed_s', 'evidence'}


class Base(unittest.TestCase):
    def outcomes(self):
        try:
            with open(os.path.join(qr.state_dir(), qr.STEP_OUTCOMES)) as f:
                return [json.loads(l) for l in f]
        except FileNotFoundError:
            return []

    def setUp(self):
        shutil.rmtree(os.path.expanduser(paths.DEFAULTS['STATE']), ignore_errors=True)
        self.launches, self.git = [], {}
        self.merge_rc = 0
        # Ladder off for the older tests (no higher grade, model or vendor): they park at the round limit. The Ladder tests use their own settings.
        self.cfg = dict(CFG, live_grades=['simple'], ladder={'models': {}, 'vendors': [], 'max_diff': {'simple': 200}})

        def popen(args, **kw):
            self.launches.append({'sh': args[2], 'cwd': kw.get('cwd')})
            return FakeProc(_util.NO_PID + len(self.launches))

        self.cmds = []
        def run(cmd, **kw):
            for pre in (list(qr.wt_git.SAFE), list(qr.GIT_ID)):                   # the -c of the engine and of work copies do not count
                cmd = [cmd[0], *cmd[1 + len(pre):]] if cmd[0] == 'git' and cmd[1:1 + len(pre)] == pre else cmd
            self.cmds.append(cmd)
            if cmd[0] == 'git':
                sub = [x for x in cmd[3:] if x not in ('-z', '-c', 'core.quotePath=off', '--text', '-U3', *qr.SHOW)]     # how a diff is printed does not count
                key = ' '.join(sub[:2]) if sub[0] == 'diff' and sub[1].startswith('--') else sub[0]
                out = '' if key == 'log' and self.merge_rc else self.git.get(' '.join(sub), self.git.get(key, ''))  # full command, or short key
                return subprocess.CompletedProcess(cmd, 0 if out is not None else 1, (out or '').replace('\n', '\0' if '-z' in cmd else '\n'), '')
            if cmd[1:3] == ['wt', 'merge']:
                return subprocess.CompletedProcess(cmd, self.merge_rc, '', 'conflict' if self.merge_rc else '')
            raise AssertionError(f'unexpected command {cmd}')

        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.backlog = os.path.join(d, 'tasks.json')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [task()]}, f)
        for p in (mock.patch.object(qr, 'Popen', side_effect=popen), mock.patch.object(qr, 'run', side_effect=run),
                  mock.patch.object(qr, '_alive', return_value=True), mock.patch.object(qr, 'BACKLOG', self.backlog),
                  mock.patch.object(qr, '_sweep'), mock.patch.object(qr.test_sandbox, 'launch_line', _util.plain_launch_line),   # nothing is started
                  mock.patch.object(qr.test_loops, 'needs_full', return_value=False),   # full verify before deploy: test_test_loops
                  mock.patch.object(qr.test_loops, 'checkout_tree', side_effect=lambda d, real=qr.test_loops.checkout_tree: 't' * 40 if d == _util.CORE else real(d))):   # this checkout: clean
            p.start()
            self.addCleanup(p.stop)
        import deploy_guard
        self.lg = os.path.join(d, 'lg')
        lp = mock.patch.object(deploy_guard, 'LAST_GOOD', self.lg)
        lp.start()
        self.addCleanup(lp.stop)
        kp = mock.patch.object(qr, '_kill')
        self.kill = kp.start()
        self.addCleanup(kp.stop)

    def finish(self, qid, rc, output=''):
        """Let a detached job "finish": write its log and exit code."""
        st = qr.load(qid)
        with open(st['log'], 'w') as f:
            f.write(output)
        with open(st['log'] + '.rc', 'w') as f:
            f.write(f'{rc}\n')

    def stdin_of(self, qid):
        return open(qr.load(qid)['log'][:-4] + '.in').read()

    def step(self, t=None, quota=None, now=NOW):
        st = qr.load('t1')
        return qr.advance(st, t or task(), self.cfg, quota or {}, now)

    def set_state(self, **kw):
        st = qr.load('t1')
        st.update(kw)
        qr.save(st)

    def built(self):
        """Start the card, let build succeed and scope pass, and stop when test has started."""
        qr.start(task(), CFG, NOW)
        self.finish('t1', 0, f'done\n\nworktree:{WT}(路徑 /tmp/wtpath,分支 avalon/{WT})\n')
        self.git = {'diff --name-only': 'orchestration/foo.py\n', 'diff --numstat': '3\t1\torchestration/foo.py\n',
                    'diff': '+x\n', 'rev-parse': 'abc1234\n',
                    'log': '2226035\n9999999\n'}   # log = merge commits after the base (the first one belongs to this work copy), not HEAD
        self.step()
        self.step()

    def backlog_task(self):
        return json.load(open(self.backlog))['tasks'][0]


class Runner(Base):
    def test_start_launches_build_with_contract(self):
        a = qr.start(task(), CFG, NOW)
        self.assertEqual((a['action'], a['step']), ('start', 'build'))
        sh = self.launches[0]['sh']
        for part in ('ask claude', '--from scheduler', '--mode work', '--worktree', '--request t1', '--kind write',
                     '--model sonnet', '--timeout 900', '--title-stdin', '-- -'):
            self.assertIn(part, sh)
        inp = self.stdin_of('t1')
        self.assertTrue(inp.startswith('QUEST t1 Fix the thing\n'))
        for part in ('button shows', 'orchestration/foo.py', 'max_diff_lines:50', 'tests pass', 'no redesign'):
            self.assertIn(part, inp)
        st = qr.load('t1')
        self.assertEqual({k for k in ('id', 'step', 'round', 'wt', 'pid', 'log', 'started', 'step_started', 'history')} - set(st), set())
        self.assertEqual(json.load(open(self.backlog))['tasks'][0]['status'], 'todo')     # run state is not written to the work list

    def test_build_running_is_noop(self):
        qr.start(task(), CFG, NOW)
        self.assertIsNone(self.step(now=NOW + 60))

    def test_build_success_goes_to_scope(self):
        qr.start(task(), CFG, NOW)
        self.finish('t1', 0, f'reply\n\nworktree:{WT}(路徑 /tmp/wtpath,分支 avalon/{WT})\ndiffstat...\n')
        a = self.step()
        st = qr.load('t1')
        self.assertEqual((a['step'], st['step'], st['wt'], st['wt_path']), ('scope', 'scope', WT, '/tmp/wtpath'))

    def test_scope_out_of_bounds_parks(self):
        self.git = {'diff --name-only': 'orchestration/foo.py\nskills/dispatch/dispatch\n', 'diff --numstat': '1\t1\tx\n'}
        qr.start(task(), CFG, NOW)
        self.set_state(step='scope', wt=WT)
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertIn('skills/dispatch/dispatch', a['reason'])
        self.assertIsNone(qr.load('t1'))
        self.assertTrue(os.path.exists(os.path.join(qr.state_dir('parked'), 't1.json')))
        t = self.backlog_task()
        self.assertEqual(t['status'], 'paused')
        self.assertIn('outside allowed_paths', t['paused_reason'])

    def test_scope_too_many_lines_parks_but_build_output_not_counted(self):
        qr.start(task(), CFG, NOW)
        self.set_state(step='scope', wt=WT)
        self.git = {'diff --name-only': 'hub-web/index.src.html\nhub-web/index.html\n',
                    'diff --numstat': '10\t2\thub-web/index.src.html\n900\t800\thub-web/index.html\n'}
        a = self.step()
        self.assertEqual((a['step'], qr.load('t1')['step']), ('test', 'test'))
        self.assertIn('python3 hub-web/build.py', self.launches[-1]['sh'])
        self.assertIn('tests/run.sh', self.launches[-1]['sh'])
        self.assertEqual(self.launches[-1]['cwd'], os.path.join(os.path.expanduser(paths.DEFAULTS['WORKTREES']), WT))
        qr.start(task(), CFG, NOW)
        self.set_state(step='scope', wt=WT)
        self.git['diff --numstat'] = '40\t20\thub-web/index.src.html\n'
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertIn('程式 60 行、測試 0 行', a['reason'])

    def test_recovery_retires_heal_run_before_merge(self):
        import heal
        t = task(source='heal', incident='i')
        nightly.wjson(self.backlog, {'tasks': [t]})
        qr.start(t, self.cfg, NOW)
        self.set_state(step='merge', wt=WT, pid=None)
        self.assertEqual(heal.backlog_close_resolved({'items': {'i': {'status': 'resolved'}}}, self.backlog), ['t1'])
        closed = self.backlog_task()
        qr.advance_all({'t1': closed}, self.cfg, now=NOW)
        self.assertFalse(any(cmd[1:3] == ['wt', 'merge'] for cmd in self.cmds))
        self.assertEqual(self.backlog_task(), closed)
        self.assertFalse(qr.active())

    @_util.skipUnless('orchestration/improve.py')
    def test_read_only_performance_proposal_runs_and_saves_measurement(self):
        from test_backlog_blocked import srv
        nightly.wjson(self.backlog, {'tasks': []})
        p = {'id': 'p1', 'title': 'Measure board polling latency', 'category': 'performance', 'size': 'small',
             'status': 'new', 'task_kind': 'research', 'notes': 'Measure three polls', 'gate': {'auto': True}}
        proposals = self.backlog + '.proposals'
        nightly.wjson(proposals, {'items': [p]})
        with (mock.patch.multiple(srv, BACKLOG=self.backlog, PROPOSALS_FILE=proposals),
              mock.patch.object(srv.selfimprove, 'PROPOSALS_FILE', proposals),
              mock.patch.object(srv._improve_mod(), 'FILE_LOCK', proposals + '.lock'),
              mock.patch.object(srv, '_proposal_log')):
            srv.auto_accept_proposals()
        self.assertEqual(nightly.rjson(proposals)['items'][0]['status'], 'accepted')
        t = nightly.rjson(self.backlog)['tasks'][-1]
        self.assertEqual(t.get('proposal'), 'p1')
        cfg = dict(self.cfg, live_grades=['simple', 'dev'], live_priorities=['P2'])
        self.assertIsNone(scheduler.live_gate(t, cfg, 0, set()))
        qr.start(t, cfg, NOW)
        self.assertIn('--mode read', self.launches[-1]['sh'])
        self.finish(t['id'], 0, json.dumps({'ok': True, 'reply': 'Median of three polls: 80ms'}))
        qr.advance_all({t['id']: t}, cfg, now=NOW)
        self.assertEqual(qr.active(), [])
        saved = nightly.rjson(self.backlog)['tasks'][-1]
        self.assertIn('80ms', saved['last_run']['summary'])
        self.assertEqual(saved['status'], 'done')

    def test_heal_card_enforces_the_test_line_limit(self):
        t = task(contract=dict(CONTRACT, allowed_paths=['hub-web/server.py', 'tests/test_x.py']), source='heal')   # in scope, so only the size fails
        qr.start(t, self.cfg, NOW)
        self.set_state(step='scope', wt=WT)
        self.git = {'diff --name-only': 'hub-web/server.py\ntests/test_x.py\n', 'diff --numstat': '1\t1\thub-web/server.py\n82\t0\ttests/test_x.py\n'}
        a = self.step(t)
        self.assertEqual(a['action'], 'park')
        self.assertIn('limit 80', a['reason'])

    def test_test_fail_retries_until_max_then_parks(self):
        self.built()
        self.assertEqual(qr.load('t1')['step'], 'test')
        self.assertNotIn('build.py', self.launches[-1]['sh'])
        self.finish('t1', 1, '\n'.join(f'line {i}' for i in range(100)) + '\nFAILED (failures=1)\n')
        a = self.step()
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['round']), ('retry', 'build', 2))
        self.assertIn(f'--use-worktree {WT}', self.launches[-1]['sh'])
        inp = self.stdin_of('t1')
        self.assertIn('FAILED (failures=1)', inp)
        self.assertIn('line 99', inp)
        self.assertNotIn('line 50\n', inp)                     # only the last 40 lines are attached
        self.finish('t1', 0, f'worktree:{WT}(路徑 /tmp/wtpath,分支 avalon/{WT})')
        self.step(); self.step()
        self.finish('t1', 1, 'FAILED again')
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertIn('FAILED again', a['reason'])
        self.assertEqual(self.backlog_task()['status'], 'paused')

    def test_step_outcome_write_error_never_breaks_the_tick(self):
        with mock.patch.object(qr, 'STEP_OUTCOMES', 'no-such-dir/x.jsonl'):
            self.built()
        self.assertEqual(qr.load('t1')['step'], 'test')
        self.assertEqual(self.outcomes(), [])

    def test_review_reject_fix_second_pass_only_list_then_accept_merge_done(self):
        self.built()
        self.finish('t1', 0, 'OK')
        a = self.step(quota={'codex': False})
        self.assertEqual(a['step'], 'review')
        sh = self.launches[-1]['sh']
        self.assertIn('ask claude --model sonnet', sh)
        self.assertIn('--mode read --kind review', sh)
        self.assertNotIn('--work-language', sh)
        first = self.stdin_of('t1')
        self.assertIn('Pass by default', first)
        self.assertIn('The input must really occur', first)
        self.assertIn('break the site or are logic errors', first)
        self.finish('t1', 0, 'BLOCKER: input "" -> foo.py:3 -> KeyError\nnote: style\nVERDICT: REJECT\n')
        a = self.step()
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['round']), ('retry', 'build', 2))
        self.assertEqual(st['blockers'], ['BLOCKER: input "" -> foo.py:3 -> KeyError'])
        self.assertIn('KeyError', self.stdin_of('t1'))
        rej = [x for x in st['stages'] if x['step'] == 'review']
        self.assertEqual([(x['outcome'], x['round']) for x in rej], [('reject', 1)])   # stored with the round it was asked in
        rev = [r for r in self.outcomes() if r['step'] == 'review']
        self.assertEqual([(r['result'], r['cause'], r['round']) for r in rev], [('fail', 'review_reject', 1)])   # StepOutcome: rejected
        self.assertEqual(set(rev[0]), OUTCOME_KEYS | {'ts'})
        self.finish('t1', 0, f'worktree:{WT}(路徑 /tmp/wtpath,分支 avalon/{WT})')
        self.step(); self.step()
        self.finish('t1', 0, 'OK')
        self.step(quota={'codex': True})
        self.assertIn('ask codex --from scheduler', self.launches[-1]['sh'])
        second = self.stdin_of('t1')
        self.assertIn('second review round', second)
        self.assertIn('do not raise new problems', second)
        self.assertIn('foo.py:3 -> KeyError', second)
        self.assertNotIn('Pass by default', second)                   # the full review rules are not sent again
        self.finish('t1', 0, '已修:KeyError\nVERDICT: ACCEPT')
        self.assertEqual(self.step()['step'], 'merge')
        a = self.step()
        self.assertEqual((a['action'], a['step']), ('merge', 'verify'))
        self.assertEqual((self.launches[-1]['cwd'], qr.load('t1')['merge_sha']), (os.path.join(paths.WORKTREES, 'main-t1'), '2226035'))
        self.assertIn('tests/run.sh', self.launches[-1]['sh'])
        self.assertIsNone(self.step())                                      # the tests on main are still running
        self.finish('t1', 0, 'OK')
        self.assertEqual(self.step()['step'], 'done')                       # hub-web was not changed: no deploy
        with mock.patch.object(nightly, 'update_task', return_value=True) as up:
            a = self.step()
        self.assertEqual(a['action'], 'close')
        up.assert_called_once()
        kw = up.call_args.kwargs
        self.assertEqual((up.call_args.args[0], kw['status'], kw['ok']), ('t1', 'done', True))
        self.assertIn('2226035', kw['summary'])                     # the merge commit (found through log), not HEAD
        self.assertIn('orchestration/foo.py', kw['summary'])
        rows = self.outcomes()
        self.assertTrue(all(OUTCOME_KEYS <= set(r) and r['card'] == 't1' for r in rows))
        self.assertTrue({'build', 'test', 'merge', 'confirm'} <= {r['step'] for r in rows if r['result'] == 'ok' and r['cause'] is None})
        self.assertTrue(os.path.exists(os.path.join(qr.state_dir('done'), 't1.json')))
        self.assertEqual(qr.active(), [])

    def test_done_names_merge_sha_not_head_and_flags_fallback(self):
        self.built()
        self.set_state(step='done', merge_sha='d34db33f' * 5)   # main got more commits later: HEAD is abc1234
        with mock.patch.object(nightly, 'update_task', return_value=True) as up:
            self.step()
        s = up.call_args.kwargs['summary']
        self.assertIn('at d34db33', s)
        self.assertNotIn('abc1234', s)
        self.built()
        self.set_state(step='done', merge_sha=None)             # an old state file
        with mock.patch.object(nightly, 'update_task', return_value=True) as up:
            self.step()
        self.assertIn('abc1234 (HEAD at close)', up.call_args.kwargs['summary'])

    def _done_with_diff(self, names, export):
        import engine_release as er
        self.built()
        self.set_state(step='done', merge_sha='d34db33f' * 5, pre_merge='b4' * 20)
        self.git['diff --name-only ' + 'b4' * 20 + ' ' + 'd34db33f' * 5] = names
        with mock.patch.object(nightly, 'update_task', return_value=True), mock.patch.object(er, 'export', export):
            self.step()

    @_util.skipUnless('orchestration/engine_release.py')
    def test_done_exports_engine_only_when_whitelisted_file_changed(self):
        calls = []
        self._done_with_diff('orchestration/decide.py\n', lambda *a, **k: calls.append(a))
        self.assertEqual(len(calls), 1)
        calls.clear()
        self._done_with_diff('orchestration/engine-files.json\n', lambda *a, **k: calls.append(a))
        self.assertEqual(len(calls), 1)
        calls.clear()
        self._done_with_diff('README.md\nhub-web/x.html\n', lambda *a, **k: calls.append(a))
        self.assertEqual(calls, [])

    @_util.skipUnless('orchestration/engine_release.py')
    def test_engine_export_failure_is_logged_and_close_proceeds(self):
        def boom(*a, **k):
            raise RuntimeError('import check failed')
        self._done_with_diff('orchestration/decide.py\n', boom)
        rows = [json.loads(x) for x in open(os.path.join(qr.paths.STATE, 'scheduler-actions.jsonl'))]
        self.assertEqual([r['action'] for r in rows if r['action'] == 'engine-export-failed'], ['engine-export-failed'])

    def test_build_result_block_is_written_to_the_card_on_done(self):
        qr.start(task(), CFG, NOW)
        self.assertIn('RESULT_BEGIN', self.stdin_of('t1'))
        self.finish('t1', 0, f'RESULT_BEGIN\ndone: 按鈕出現了\ndone: 測試都過\ncheck: 打開首頁看按鈕\nRESULT_END\n'
                    f'worktree:{WT}(路徑 /tmp/wtpath,分支 avalon/{WT})\n')
        self.step()
        self.assertEqual(qr.load('t1')['result']['check'], '打開首頁看按鈕')
        self.set_state(step='done', merge_sha='d34db33f' * 5, files=['orchestration/foo.py'])
        self.step()
        t = self.backlog_task()
        self.assertEqual((t['status'], t['result']), ('done', {'done': ['按鈕出現了', '測試都過'], 'check': '打開首頁看按鈕'}))

    def test_build_without_result_closes_normally(self):
        self.built()
        self.assertIsNone(qr.load('t1')['result'])
        self.set_state(step='done', merge_sha='d34db33f' * 5)
        self.assertEqual(self.step()['action'], 'close')
        t = self.backlog_task()
        self.assertEqual(t['status'], 'done')
        self.assertNotIn('result', t)

    def test_review_reject_keeps_plain_reason(self):
        self.built()
        self.finish('t1', 0, 'OK')
        self.step(quota={'codex': False})
        self.assertIn('白話原因', self.stdin_of('t1'))
        self.finish('t1', 0, 'BLOCKER: a -> foo.py:3 -> KeyError\n白話原因：空白輸入會讓頁面壞掉\nVERDICT: REJECT\n')
        self.step()
        self.assertEqual(qr.load('t1')['review_plain'], '空白輸入會讓頁面壞掉')
        self.assertIn('白話原因', qr.review_prompt(task(), dict(qr.load('t1'), wt=WT), '+x'))   # also required in the second round
        self.built()
        self.finish('t1', 0, 'OK')
        self.step(quota={'codex': False})
        self.finish('t1', 0, 'BLOCKER: a -> foo.py:3 -> KeyError\nVERDICT: REJECT\n')
        self.assertEqual(self.step()['action'], 'retry')
        st = qr.load('t1')
        self.assertEqual((st['blockers'], st['review_plain']), (['BLOCKER: a -> foo.py:3 -> KeyError'], None))

    def test_second_review_reject_parks(self):
        self.built()
        self.set_state(step='review', blockers=['BLOCKER: x'])
        self.finish('t1', 0, 'BLOCKER: x still there\nVERDICT: REJECT')
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertIn('second review', a['reason'])

    def test_missing_verdict_is_reject(self):
        self.built()
        self.set_state(step='review')
        self.finish('t1', 0, 'looks fine to me')
        a = self.step()
        st = qr.load('t1')
        self.assertNotEqual(a['action'], 'merge')
        self.assertNotEqual(st['step'], 'merge')                       # no ACCEPT -> never merges
        self.assertEqual((a.get('cause'), st['round'], st.get('blockers')), ('reviewer_failure', 1, None))
        self.assertFalse(any(c[1:3] == ['wt', 'merge'] for c in self.cmds))

    def test_stop_terminates_the_whole_group_and_reports_a_survivor(self):
        import subprocess
        import time
        p = subprocess.Popen(['bash', '-c', 'sleep 60 & wait'], start_new_session=True)
        self.addCleanup(lambda: (p.poll() is None) and os.killpg(p.pid, 9))
        time.sleep(0.2)
        self.assertTrue(qr.stop(p.pid, 5))
        self.assertFalse(qr._group_alive(p.pid))
        stubborn = subprocess.Popen(['bash', '-c', "trap '' TERM; while :; do sleep 1; done"], start_new_session=True)
        self.addCleanup(lambda: os.killpg(stubborn.pid, 9))
        time.sleep(0.3)
        self.assertFalse(qr.stop(stubborn.pid, 0.5))                   # not stopped -> False, and never SIGKILLed
        self.assertIsNone(stubborn.poll())
        self.assertTrue(qr.stop(None))

    def test_merge_failure_parks(self):
        self.built()
        self.set_state(step='merge', wt=WT)
        self.merge_rc = 1
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertIn('merge failed', a['reason'])

    def other_card(self, qid, raw=None, **kw):
        if raw is not None:
            with open(qr._path(qid), 'w') as f:
                f.write(raw)
        else:
            qr.save({'id': qid, 'round': 1, 'history': [], **kw})

    def test_merge_waits_while_another_card_verifies(self):
        self.built()
        self.set_state(step='merge', wt=WT)
        self.other_card('t9', step='verify', pid=_util.NO_PID + 4321)
        a = self.step()
        self.assertEqual(a['action'], 'wait')
        self.assertIn('t9', a['reason'])
        self.assertFalse(any(cmd[1:3] == ['wt', 'merge'] for cmd in self.cmds))
        st = qr.load('t1')
        self.assertEqual((st['step'], st['round']), ('merge', 1))
        self.other_card('t9', step='deploy', pid=_util.NO_PID + 4321)                     # the deploy is still running, so it waits
        self.assertEqual(self.step()['action'], 'wait')

    def test_merge_proceeds_when_others_not_verifying(self):
        self.built()
        cases = [(None, {}), ('ta', {'step': 'build'}), ('tb', {'step': 'review'}), ('tc', {'step': 'deploy', 'pid': None}),
                 ('td', {'raw': '{broken'}), ('te', {'raw': '[1]'})]
        for qid, kw in cases:
            with self.subTest(qid=qid, kw=kw):
                self.set_state(step='merge', wt=WT)
                if qid:
                    self.other_card(qid, **kw)
                a = self.step()
                self.assertEqual((a['action'], a['step']), ('merge', 'verify'))
                if qid:
                    os.remove(qr._path(qid))
        with open(qr._path('tz', ('done',)), 'w') as f:                  # a verify in done/ does not count
            json.dump({'id': 'tz', 'step': 'verify'}, f)
        self.set_state(step='merge', wt=WT)
        self.assertEqual(self.step()['action'], 'merge')

    def test_main_tests_fail_after_merge_reverts_and_parks(self):
        self.built()
        self.set_state(step='merge', wt=WT, files=['hub-web/index.src.html'])
        self.step()
        self.finish('t1', 1, 'FAILED (errors=2)')
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertIn(['git', '-C', qr.MAIN, 'revert', '--no-edit', '-m', '1', '2226035'], self.cmds)
        self.assertIn('reverted 2226035', a['reason'])
        self.assertFalse(any('deploy.sh' in l['sh'] for l in self.launches))    # no deploy
        self.assertEqual(self.backlog_task()['status'], 'paused')

    def test_main_tests_pass_then_deploy_only_for_hub_web(self):
        self.built()
        self.set_state(step='merge', wt=WT, files=['hub-web/index.src.html'])
        self.step()
        self.finish('t1', 0, 'OK')
        self.assertEqual(self.step()['step'], 'deploy')
        self.assertEqual(self.step()['action'], 'deploy')

    def test_scope_tests_not_counted_in_diff_limit(self):
        qr.start(task(), CFG, NOW)
        names = 'orchestration/quest_runner.py\ntests/test_quest_runner.py\n'
        al = ['orchestration/', 'tests/']
        self.git = {'diff --name-only': names,
                    'diff --numstat': '50\t20\torchestration/quest_runner.py\n40\t20\ttests/test_quest_runner.py\n'}
        self.assertIsNone(qr.scope_check({'wt': WT, 'max_diff': 80}, al)[0])
        self.git['diff --numstat'] = '60\t30\torchestration/quest_runner.py\n40\t20\ttests/test_quest_runner.py\n'
        why = qr.scope_check({'wt': WT, 'max_diff': 80}, al)[0]
        self.assertIn('程式 90 行、測試 60 行', why)

    def test_scope_non_build_html_counts(self):
        """hub-web/vault.html is not built by build.py: outside allowed_paths it is a scope violation."""
        qr.start(task(contract=dict(CONTRACT, allowed_paths=['tests/test_vendors.py'])), CFG, NOW)
        self.set_state(step='scope', wt=WT)
        self.git = {'diff --name-only': 'tests/test_vendors.py\nhub-web/vault.html\n',
                    'diff --numstat': '1\t1\ttests/test_vendors.py\n1\t1\thub-web/vault.html\n'}
        a = self.step(t=task(contract=dict(CONTRACT, allowed_paths=['tests/test_vendors.py'])))
        self.assertEqual(a['action'], 'park')
        self.assertIn('hub-web/vault.html', a['reason'])
        self.assertEqual(qr.BUILD_OUTPUTS, {'hub-web/index.html', 'hub-web/talk.html', 'hub-web/tasks.html'})

    def test_titles_pass_dispatch_public_title(self):
        import activity
        for title in ('[QUEST] 排程器:合約欄位補齊: allowed_paths / verify', 'Fix: login 頁 — 按鈕「送出」失效!', ':::'):
            t = task(id='8aea8a38eca24292', title=title)
            st = {'id': t['id'], 'round': 1, 'max_diff': 50, 'wt': WT}
            for text in (qr.build_prompt(t, st), qr.review_prompt(t, st, '+x')):
                head, _, body = text.partition('\n')
                self.assertTrue(activity.public_title(head, body), head)
        self.assertEqual(qr.safe_title('12345678abcdef00', 'QUEST 12345678abcdef00', 'body'), 'Work for card 1234')

    def test_sent_back_card_starts_again_at_round_one_with_his_words(self):
        import quest_requests
        state = os.path.expanduser(paths.DEFAULTS['STATE'])
        os.makedirs(f'{state}/quest-runs/done', exist_ok=True)
        with open(f'{state}/quest-runs/done/t1.json', 'w') as f:
            json.dump({'id': 't1', 'round': 2, 'step': 'done', 'history': [{'round': 2}]}, f)
        t = task(status='done')
        backlog = os.path.join(state, 'tasks.json')
        with open(backlog, 'w') as f:
            json.dump({'tasks': [t]}, f)
        now = _util.fs_clock()   # answers older than a day (by file time) are pruned: the filesystem's clock
        ok, rid = quest_requests.submit(state, 'send_back', 't1', now=now, words='標題要改短')
        self.assertTrue(ok, rid)
        snap = {'now': now, 'running': [], 'quests': scheduler._quests([t])}
        quest_requests.process(state, snap, CFG, {'t1': t}, set(), now, backlog)
        self.assertTrue(quest_requests.status(state, rid)['ok'])
        self.assertFalse(qr.seen('t1'))
        qr.start(t, CFG, NOW)
        st = qr.load('t1')
        self.assertEqual(st['round'], 1)
        self.assertEqual(st['history'][-1]['round'], 1)
        self.assertRegex(qr.build_prompt(t, st), r"The owner's words .*\n.*標題要改短")
        self.assertNotIn("The owner's words", qr.build_prompt(task(), st))
        self.assertNotIn('ghp_', qr.build_prompt(dict(t, origin_words=['ghp_' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8']), st))

    def test_rc_written_between_checks_is_not_died(self):
        qr.start(task(), CFG, NOW)
        st = qr.load('t1')

        def exits(pid):                          # .rc is written just before the pid is checked
            with open(st['log'] + '.rc', 'w') as f:
                f.write('0\n')
            return False
        with mock.patch.object(qr, '_alive', side_effect=exits):
            self.assertEqual(qr.poll(st, 900, NOW + 1), 0)
        open(st['log'] + '.rc', 'w').close()
        self.assertIsNone(qr.poll(st, 900, NOW + 1))                       # an empty .rc is not a failure; the pid exists, so it is still running
        os.remove(st['log'] + '.rc')
        self.assertIn('.rc.tmp; mv -f', self.launches[0]['sh'])
        with mock.patch.object(qr, '_alive', return_value=False):
            self.assertEqual(qr.poll(st, 900, NOW + 1), 'died')

    def test_deploy_exit2_stays_then_relaunches(self):
        self.built()
        self.set_state(step='deploy', pid=None, files=['hub-web/index.src.html'])
        a = self.step()
        self.assertEqual((a['action'], a['step']), ('deploy', 'deploy'))
        self.assertIn('hub-web/deploy.sh', self.launches[-1]['sh'])
        self.finish('t1', 2, 'NOT RESTARTED: 1 job(s) are running.')
        a = self.step()
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['pid']), ('wait', 'deploy', None))
        n = len(self.launches)
        self.step()
        self.assertEqual(len(self.launches), n + 1)
        self.finish('t1', 0, 'live: 200')
        with mock.patch.object(nightly, 'update_task', return_value=True) as up:
            a = self.step()
        self.assertEqual(a['action'], 'close')
        self.assertIn('deployed', up.call_args.kwargs['summary'])

    def test_deploy_other_failure_parks(self):
        self.built()
        self.set_state(step='deploy', pid=None, files=['hub-web/x.py'])
        self.step()
        self.finish('t1', 4, 'rolled back')
        self.assertEqual(self.step()['action'], 'park')

    def test_failed_deploy_parks_every_card_whose_merge_was_reverted(self):
        import deploy_guard as dg
        self.built()
        qr.start(task(id='t2'), CFG, NOW)
        self.set_state(step='deploy', pid=None, merge_sha='aaa1111', files=['hub-web/x.py'])
        qr.save(dict(qr.load('t2'), step='done', pid=None, merge_sha='bbb2222', started=NOW + 4, files=['hub-web/y.py']))   # verified, not closed
        qr.save(dict(qr.load('t2'), step='deploy', pid=None, merge_sha='ccc3333', id='t3', started=NOW + 5))   # a card that was not rolled back
        self.step()
        self.finish('t1', 4, 'rolled back')
        dg.write_reverted(['bbb2222' + 'f' * 33, 'aaa1111' + 'f' * 33], NOW + 1)
        a = self.step()
        self.assertIn('also parked', a['reason'])
        self.assertIn('t2', a['reason'])
        self.assertNotIn('t3', a['reason'])
        self.assertIsNone(qr.load('t2'))                           # parked: the state file is moved away
        self.assertIsNone(qr.load('t1'))
        self.assertIn('merge point aaa1111', a['reason'])
        self.assertIn('合併已撤銷', a['reason'])
        self.assertEqual(qr.load('t3')['step'], 'deploy')

    def test_launcher_not_in_revert_record_is_not_marked_undone(self):
        import deploy_guard as dg
        self.built()
        self.set_state(step='deploy', pid=None, merge_sha='aaa1111', files=['hub-web/x.py'])
        self.step()
        self.finish('t1', 4, 'rolled back')
        dg.write_reverted(['bbb2222' + 'f' * 33], NOW + 1)         # only the newer other card is rolled back
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertNotIn('合併已撤銷', a['reason'])

    def test_launcher_already_live_is_not_parked_when_only_another_is_reverted(self):
        import deploy_guard as dg
        self.built()
        qr.start(task(id='t2'), CFG, NOW)
        self.set_state(step='deploy', pid=None, merge_sha='aaa1111', files=['hub-web/x.py'])
        qr.save(dict(qr.load('t2'), step='deploy', pid=None, merge_sha='bbb2222', started=NOW + 4, files=['hub-web/y.py']))
        dg.write_last('lastgood', [], NOW - 10)                     # A is already in the last good deploy (the fake merge-base returns 0)
        self.step()
        self.finish('t1', 4, 'rolled back')
        dg.write_reverted(['bbb2222' + 'f' * 33], NOW + 1)         # only the newer B is rolled back this time
        a = self.step()
        self.assertNotEqual(a['action'], 'park')
        self.assertFalse(a.get('rolled_back'))
        self.assertEqual(a['also_parked'], ['t2'])
        self.assertIsNone(qr.load('t2'))

    def test_merge_point_in_revert_record_never_launches_deploy(self):
        import deploy_guard as dg
        self.built()
        self.set_state(step='deploy', pid=None, merge_sha='aaa1111', files=['hub-web/x.py'])
        dg.write_reverted(['aaa1111' + 'f' * 33], NOW)             # the fallback makes one revert commit without a "This reverts" message
        n = len(self.launches)
        self.assertEqual(self.step()['action'], 'park')
        self.assertEqual(len(self.launches), n)

    def test_reverted_merge_point_never_launches_deploy(self):
        self.built()
        self.set_state(step='deploy', pid=None, merge_sha='aaa1111', files=['hub-web/x.py'])
        self.git['rev-list'] = 'deadbeef\n'                        # a revert commit points to the merge commit
        n = len(self.launches)
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertIn('merge undone', a['reason'])
        self.assertEqual(len(self.launches), n)

    def test_timeout_kills_and_counts_as_failure(self):
        qr.start(task(), CFG, NOW)
        pid = qr.load('t1')['pid']
        self.assertIsNone(self.step(now=NOW + 15 * 60))
        a = self.step(now=NOW + 15 * 60 + qr.GRACE_S + 1)
        self.kill.assert_called_once_with(pid)
        self.assertEqual((a['action'], qr.load('t1')['round']), ('retry', 2))
        self.built_test_timeout()

    def built_test_timeout(self):
        self.kill.reset_mock()
        self.set_state(step='test', wt=WT, step_started=NOW, pid=_util.NO_PID + 777, log=qr.load('t1')['log'] + '.x')
        a = self.step(now=NOW + qr.TEST_S + 1)
        self.kill.assert_called_once_with(_util.NO_PID + 777)
        self.assertEqual(a['action'], 'park')                  # round 3 > max_rounds 2

    def test_adopt_without_contract_skips_line_limit_and_restores_protected(self):
        t = task(contract=None)
        qr.adopt(t, WT, CFG, NOW, agent='codex', model='gpt-x')
        self.git = {'diff --name-only': 'orchestration/foo.py\nbacklog/tasks.json\n', 'diff --numstat': '900\t1\torchestration/foo.py\n'}
        a = qr.advance(qr.load('t1'), t, CFG, {}, NOW)
        self.assertEqual((a['action'], qr.load('t1')['step']), ('advance', 'test'))      # 900 lines do not stop it
        sub = [c[3:] for c in self.cmds if c[0] == 'git' and c[3] in ('checkout', 'commit')]
        self.assertEqual([c[0] for c in sub], ['checkout', 'commit'])                  # the restore and one commit
        self.assertEqual(sub[0][1:], ['main', '--', 'backlog/tasks.json'])
        self.assertIn(os.path.join(os.path.expanduser(paths.DEFAULTS['WORKTREES']), WT), [c[2] for c in self.cmds if c[3] == 'commit'])

    def test_adopt_with_contract_keeps_line_limit_and_failed_tests_resend_to_same_vendor(self):
        qr.adopt(task(), WT, self.cfg, NOW, agent='codex', model='gpt-x')
        self.git = {'diff --name-only': 'orchestration/foo.py\n', 'diff --numstat': '900\t1\torchestration/foo.py\n'}
        self.assertEqual(qr.advance(qr.load('t1'), task(), self.cfg, {}, NOW)['action'], 'park')
        qr.adopt(task(id='t2'), WT, self.cfg, NOW, agent='codex', model='gpt-x')
        t2 = task(id='t2')
        self.git = {'diff --name-only': 'orchestration/foo.py\n', 'diff --numstat': '3\t1\torchestration/foo.py\n'}
        qr.advance(qr.load('t2'), t2, self.cfg, {}, NOW)
        self.finish('t2', 1, 'FAIL')
        a = qr.advance(qr.load('t2'), t2, self.cfg, {}, NOW + 5)
        self.assertEqual(a['action'], 'retry')
        sh = self.launches[-1]['sh']
        for part in ('ask codex', f'--use-worktree {WT}', '--model gpt-x'):
            self.assertIn(part, sh)

    def adopted_scope(self, files3, files2, **kw):
        extra = kw.pop('git', {})
        t = task(contract=kw.pop('contract', None), **kw)
        qr.adopt(t, WT, CFG, NOW, agent='codex', model='gpt-x')
        self.git = {f'diff --name-only --no-renames main...avalon/{WT}': files3, f'diff --name-only --no-renames main avalon/{WT}': files2,
                    'diff --numstat': '3\t1\torchestration/foo.py\n', **extra}
        return qr.advance(qr.load('t1'), t, CFG, {}, NOW)

    @staticmethod
    def one_line_diff(path, line):
        return f'diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1,2 @@\n x\n+{line}\n'

    def test_adopt_relaxed_zone_adding_root_command_parks(self):
        # Only the paths are relaxed: heal.judge_diff still stops new privilege commands (these files are locked on main, so the card parks).
        for f in ('orchestration/heal.py', 'skills/dispatch/dispatch', 'hub-web/deploy.sh'):
            for cmd in ('sudo', 'setpriv', 'pkexec'):
                shutil.rmtree(os.path.expanduser(paths.DEFAULTS['STATE']), ignore_errors=True)
                a = self.adopted_scope(f'{f}\n', f'{f}\n',
                                       git={f'diff main...avalon/{WT}': self.one_line_diff(f, f"run(['{cmd}', 'x'])")})
                self.assertEqual(a['action'], 'park', (f, cmd))
                self.assertIn('adds a root command', a['reason'])
        for line in (*(f'# talk to {b}' for b in (paths.get('TRADING_BOT'),) if b), 'cloudflared tunnel run', "open('/etc/sudoers')"):
            shutil.rmtree(os.path.expanduser(paths.DEFAULTS['STATE']), ignore_errors=True)
            a = self.adopted_scope('orchestration/heal.py\n', 'orchestration/heal.py\n',
                                   git={f'diff main...avalon/{WT}': self.one_line_diff('orchestration/heal.py', line)})
            self.assertEqual(a['action'], 'park', line)
        # the same relaxed files with harmless new lines go on to test as usual
        shutil.rmtree(os.path.expanduser(paths.DEFAULTS['STATE']), ignore_errors=True)
        a = self.adopted_scope('orchestration/heal.py\n', 'orchestration/heal.py\n',
                               git={f'diff main...avalon/{WT}': self.one_line_diff('orchestration/heal.py', 'x = 1')})
        self.assertEqual(a['action'], 'advance')
        self.assertEqual(qr.load('t1')['step'], 'test')

    def test_contract_card_relaxed_zone_adding_root_command_parks(self):
        # an ordinary card (with a contract, not adopted): the contract allows heal.py, but a new setpriv still parks it and the tests do not start
        t = task(contract={**CONTRACT, 'allowed_paths': ['orchestration/heal.py']})
        for cmd in ('sudo', 'setpriv', 'pkexec'):
            shutil.rmtree(os.path.expanduser(paths.DEFAULTS['STATE']), ignore_errors=True)
            self.launches.clear()
            qr.start(t, CFG, NOW)
            self.finish('t1', 0, f'done\n\nworktree:{WT}(路徑 /tmp/wtpath,分支 avalon/{WT})\n')
            self.git = {'diff --name-only': 'orchestration/heal.py\n', 'diff --numstat': '1\t0\torchestration/heal.py\n',
                        f'diff main...avalon/{WT}': self.one_line_diff('orchestration/heal.py', f"run(['{cmd}'])")}
            self.step(t)
            a = self.step(t)
            self.assertEqual(a['action'], 'park', cmd)
            self.assertEqual(len(self.launches), 1, cmd)                 # only the build; the tests did not start

    def test_relaxed_added_only_runs_when_relaxed_zone_touched(self):
        # no relaxed file changed: no extra check (as on main) and no git diff call
        self.assertEqual(qr._relaxed_added({'wt': WT}, ['hub-web/server.py']), [])
        self.assertFalse(any(c[3] == 'diff' for c in self.cmds))
        self.git = {f'diff main...avalon/{WT}': self.one_line_diff('skills/dispatch/dispatch', 'pkexec true')}
        self.assertTrue(qr._relaxed_added({'wt': WT}, ['skills/dispatch/dispatch']))

    def test_adopt_dispatch_non_program_files_still_locked(self):
        for f in ('skills/dispatch/README.md', 'skills/dispatch/vendors.md', 'skills/dispatch/token.json',
                  'skills/dispatch/credentials.json', 'skills/dispatch/AGENTS-LOCAL.md', 'skills/dispatch/.claude/commands/review.md',
                  'skills/dispatch/skills/hardening/setup.sh', 'skills/hardening/setup.sh'):
            shutil.rmtree(os.path.expanduser(paths.DEFAULTS['STATE']), ignore_errors=True)
            a = self.adopted_scope(f'skills/dispatch/dispatch\n{f}\n', f'skills/dispatch/dispatch\n{f}\n')
            self.assertEqual(a['action'], 'park', f)
            self.assertIn(f, a['reason'])

    def test_relaxed_zone_note_survives_backlog_truncation(self):
        self.built()
        files = [f'hub-web/some/really/long/path/number_{i}/module.py' for i in range(10)] + ['orchestration/heal.py']
        self.set_state(step='done', merge_sha='d34db33f' * 5, pre_merge='0ldc0de1' * 5, files=files)
        with mock.patch.object(nightly, 'update_task', wraps=nightly.update_task) as up:
            self.step()
        full = up.call_args.kwargs['summary']
        self.assertGreater(len(full), 400)
        stored = self.backlog_task()['last_run']['summary']
        self.assertEqual(len(stored), 400)
        for part in ('relaxed-zone: self-healer, deploy and backup safety nets', 'pre-merge version 0ldc0de', 'git revert -m 1 d34db33'):
            self.assertIn(part, stored)
        st = json.load(open(qr._path('t1', ('done',))))
        self.assertEqual(st['relaxed_zone'], {'categories': ['self-healer, deploy and backup safety nets'],
                                              'pre_merge': '0ldc0de1' * 5, 'merge_sha': 'd34db33f' * 5})

    def test_adopt_without_contract_parks_on_locked_files(self):
        for f in ('orchestration/policy.json', 'policies/x.md', 'skills/vault/k', 'AGENTS.md', 'CLAUDE.md', '.claude/settings.json'):
            shutil.rmtree(os.path.expanduser(paths.DEFAULTS['STATE']), ignore_errors=True)
            a = self.adopted_scope(f'orchestration/foo.py\n{f}\n', f'orchestration/foo.py\n{f}\n')
            self.assertEqual(a['action'], 'park', f)
            self.assertIn(f, a['reason'])
        self.assertFalse(self.launches)                                  # the tests did not start

    def test_adopt_relaxed_zone_files_are_not_locked(self):
        for f in ('orchestration/heal.py', 'orchestration/deploy_guard.py', 'hub-web/deploy.sh', 'orchestration/backup.sh',
                  'hub-web/access.py', 'skills/dispatch/providers.json', 'skills/dispatch/dispatch'):
            shutil.rmtree(os.path.expanduser(paths.DEFAULTS['STATE']), ignore_errors=True)
            a = self.adopted_scope(f'orchestration/foo.py\n{f}\n', f'orchestration/foo.py\n{f}\n')
            self.assertNotEqual(a['action'], 'park', f)
        self.assertEqual(qr._locked(['orchestration/heal.py', 'hub-web/access.py', 'skills/dispatch/dispatch']), [])
        self.assertEqual([f for f, _ in qr._locked(['orchestration/secretscan.py', 'orchestration/policy.json', 'AGENTS-BASE.md'])],
                         ['orchestration/secretscan.py', 'orchestration/policy.json', 'AGENTS-BASE.md'])

    def test_done_summary_flags_relaxed_zone_with_pre_merge_version(self):
        self.built()
        self.set_state(step='done', merge_sha='d34db33f' * 5, pre_merge='0ldc0de1' * 5, files=['orchestration/heal.py', 'hub-web/server.py'])
        with mock.patch.object(nightly, 'update_task', return_value=True) as up:
            self.step()
        s = up.call_args.kwargs['summary']
        self.assertIn('relaxed-zone', s)
        self.assertIn('pre-merge version 0ldc0de', s)
        self.built()
        self.set_state(step='done', merge_sha='d34db33f' * 5, files=['hub-web/server.py'])
        with mock.patch.object(nightly, 'update_task', return_value=True) as up:
            self.step()
        self.assertNotIn('relaxed-zone', up.call_args.kwargs['summary'])

    def test_adopt_scope_ignores_files_restored_to_main(self):
        a = self.adopted_scope('orchestration/foo.py\nHANDOFF.md\n', 'orchestration/foo.py\n',
                               contract={**CONTRACT, 'allowed_paths': ['orchestration/']})
        self.assertEqual((a['action'], qr.load('t1')['files']), ('advance', ['orchestration/foo.py']))

    def test_scope_ignores_files_identical_to_main_even_when_not_allowed(self):
        qr.start(task(), CFG, NOW)
        self.set_state(step='scope', wt=WT)
        self.git = {f'diff --name-only --no-renames main...avalon/{WT}': 'orchestration/foo.py\nHANDOFF.md\n',
                    f'diff --name-only --no-renames main avalon/{WT}': 'orchestration/foo.py\n', 'diff --numstat': '1\t1\tx\n'}
        self.assertEqual(self.step()['action'], 'advance')

    def test_adopted_review_is_cross_vendor_and_waits_without_quota(self):
        qr.adopt(task(), WT, CFG, NOW, agent='codex', model='gpt-x')
        self.set_state(step='test', pid=1, log=os.path.join(qr.state_dir('logs'), 'x.log'))
        self.finish('t1', 0, 'ok')
        self.git = {'diff': '+x\n'}
        a = self.step(quota={'codex': False, 'claude': False})           # no vendor has quota: wait
        self.assertEqual((a['action'], qr.load('t1')['step']), ('wait', 'test'))
        a = self.step(quota={'codex': True, 'claude': True})
        self.assertEqual((a['step'], qr.load('t1')['step']), ('review', 'review'))
        self.assertIn('ask claude', self.launches[-1]['sh'])
        self.assertNotIn('ask codex', self.launches[-1]['sh'])

    def test_adopted_claude_conductor_reviewed_by_codex(self):
        self.assertEqual(qr._reviewer({'source': 'adopted', 'agent': 'claude'}, {'codex': True, 'claude': True}), ['codex'])
        self.assertIsNone(qr._reviewer({'source': 'adopted', 'agent': 'claude'}, {'codex': False, 'claude': False}))
        self.assertEqual(qr._reviewer({'source': 'adopted', 'agent': 'codex'}, {'codex': True, 'claude': True})[0], 'claude')

    def test_adopted_same_vendor_fallback_when_other_vendors_lack_quota(self):
        """No other vendor has quota: the same vendor reviews, with another model if possible, not a weaker one, and no wait."""
        q = {'codex': False, 'claude': True}
        st = {'source': 'adopted', 'agent': 'claude', 'model': 'sonnet'}
        self.assertEqual(qr._reviewer(st, q), ['claude', '--model', 'opus'])       # a different and stronger model
        self.assertEqual(st['review_fallback'], 'same-vendor')
        st = {'source': 'adopted', 'agent': 'claude', 'model': 'claude-opus-5-5'}
        self.assertEqual(qr._reviewer(st, q), ['claude', '--model', 'opus'])       # already the strongest: the same model with a fresh context
        self.assertEqual(qr._reviewer({'source': 'adopted', 'agent': 'claude'}, q), ['claude', '--model', 'opus'])
        self.assertEqual(qr._reviewer({'source': 'adopted', 'agent': 'codex', 'model': 'gpt-x'}, {'codex': True}),
                         ['codex', '--model', 'gpt-x'])
        st = {'source': 'adopted', 'agent': 'claude', 'model': 'sonnet', 'review_fallback': 'same-vendor'}
        self.assertEqual(qr._reviewer(st, {'codex': True, 'claude': True}), ['codex'])  # another vendor is available: use it and clear the mark
        self.assertNotIn('review_fallback', st)
        st = {'agent': 'claude', 'model': 'sonnet'}                                     # ordinary cards follow the same rule: same vendor, marked
        self.assertEqual(qr._reviewer(st, {'codex': False, 'claude': True}), ['claude', '--model', 'opus'])
        self.assertEqual(st['review_fallback'], 'same-vendor')

    def test_same_vendor_review_flagged_in_done_summary(self):
        qr.adopt(task(), WT, CFG, NOW, agent='claude', model='sonnet')
        st = qr.load('t1')
        qr._reviewer(st, {'codex': False, 'claude': True})
        st['merge_sha'] = 'abcdef1234'
        a = qr.done(st, NOW)
        self.assertTrue(a['reason'].startswith('same-vendor review'), a)

    def test_advance_all_isolates_errors(self):
        qr.start(task(), CFG, NOW)
        nightly.wjson(qr.BACKLOG, {'tasks': []})         # a good list without the card: it is gone
        acts = qr.advance_all({}, CFG, {}, NOW)
        self.assertEqual((acts[0]['action'], qr.active()), ('park', []))


class Ladder(Base):
    """The ladder: out of scope → one grade higher; round limit reached → stronger model → another vendor → park."""
    def setUp(self):
        super().setUp()
        self.cfg = dict(CFG, live_grades=['simple', 'dev'])

    def at_scope(self, names, numstat, **state):
        qr.start(task(), CFG, NOW)
        self.set_state(step='scope', wt=WT, pid=None, **state)
        self.git = {'diff --name-only': names, 'diff --numstat': numstat}

    def test_scope_out_of_bounds_escalates_grade_with_widened_contract_then_continues(self):
        self.at_scope('orchestration/foo.py\nskills/x/y.py\n', '3\t1\torchestration/foo.py\n4\t0\tskills/x/y.py\n')
        a = self.step()
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['grade'], st['round']), ('escalate', 'scope', 'dev', 1))
        self.assertEqual((st['crew'], st['climbed'], st['max_diff']), (['claude', 'opus'], ['grade'], 400))
        self.assertEqual(st['allowed_extra'], ['skills/x/y.py'])   # records only the files added by the ladder, not a copy of the contract
        self.assertNotIn('allowed', st)
        self.assertEqual(st['history'][-1]['event'], 'escalate')
        a = self.step()                                          # the scope check passes under the new contract: on to test
        self.assertEqual((a['action'], qr.load('t1')['step']), ('advance', 'test'))

    def test_scope_too_many_lines_escalates_to_dev_cap(self):
        self.at_scope('orchestration/foo.py\n', '250\t20\torchestration/foo.py\n')
        self.assertEqual(self.step()['action'], 'escalate')
        self.assertEqual(self.step()['action'], 'advance')       # 270 <= the 400 of dev
        self.at_scope('orchestration/foo.py\n', '500\t20\torchestration/foo.py\n', grade='dev', climbed=['grade'], max_diff=400)
        a = self.step()
        self.assertEqual(a['action'], 'park')                    # already one grade higher and nothing above dev is live: no next rung
        self.assertIn('ladder exhausted', a['reason'])

    def test_heal_41_lines_do_not_pass_on_the_next_rung(self):
        t = task(source='heal', contract=dict(CONTRACT, max_diff_lines=40, allowed_paths=['hub-web/server.py']))
        qr.start(t, self.cfg, NOW)
        self.set_state(step='scope', wt=WT)
        self.git = {'diff --name-only': 'hub-web/server.py', 'diff --numstat': '21\t20\thub-web/server.py'}
        self.assertEqual(self.step(t)['action'], 'park')
        self.assertFalse(qr.active())

    def test_scope_with_no_changes_parks_without_climbing(self):
        self.at_scope('', '')
        self.assertEqual(self.step()['action'], 'park')

    def test_heavy_not_live_skips_grade_rung(self):
        st = {'grade': 'dev', 'climbed': []}
        self.assertIsNone(qr.next_rung(st, task(grade='dev'), self.cfg, 'scope'))
        self.assertEqual(qr.next_rung(st, task(grade='dev'), dict(self.cfg, live_grades=['simple', 'dev', 'heavy']), 'scope')['grade'], 'heavy')

    def test_dev_exhausted_test_rounds_without_worktree_starts_read_only_heavy_plan(self):
        self.built()
        t = task(grade='dev')
        self.cfg = dict(CFG, live_grades=['simple', 'dev', 'heavy'])
        self.set_state(grade='dev', round=2, wt=None)
        self.finish('t1', 1, 'FAILED')
        a = self.step(t)
        self.assertEqual((a['action'], a['step']), ('escalate', 'plan'))
        self.assertIn('--mode read --kind plan', self.launches[-1]['sh'])
        self.assertNotIn('--worktree', self.launches[-1]['sh'])
        self.assertNotIn('--use-worktree', self.launches[-1]['sh'])
        self.assertIn('FAILED', self.stdin_of('t1'))

    def fail_tests(self, quota=None):
        self.set_state(step='test', round=2, wt=WT)
        self.finish('t1', 1, 'FAILED (failures=1)')
        return self.step(quota=quota or {'codex': True})

    def test_tests_exhausted_climbs_model_then_vendor_then_parks(self):
        self.cfg = dict(CFG, live_grades=['simple'])
        self.built()
        a = self.fail_tests()
        st = qr.load('t1')
        self.assertEqual((a['action'], st['crew'], st['round'], st['step']), ('escalate', ['claude', 'opus'], 1, 'build'))
        self.assertIn('--model opus', self.launches[-1]['sh'])
        self.assertIn(f'--use-worktree {WT}', self.launches[-1]['sh'])
        self.assertIn('FAILED (failures=1)', self.stdin_of('t1'))
        a = self.fail_tests()
        st = qr.load('t1')
        self.assertEqual((a['action'], st['crew'], st['climbed']), ('escalate', ['codex', None], ['model', 'vendor']))
        self.assertIn('ask codex', self.launches[-1]['sh'])
        self.assertNotIn('--model', self.launches[-1]['sh'])
        a = self.fail_tests()
        self.assertEqual(a['action'], 'park')
        self.assertIn('ladder exhausted (model, vendor)', a['reason'])
        self.assertEqual(self.backlog_task()['status'], 'paused')

    def test_climb_after_main_refresh_drops_review_waiver(self):
        """Synced with main, then the tests keep failing and it climbs to a rewrite (round 1 again): it needs a new review, no waiver."""
        self.cfg = dict(CFG, live_grades=['simple'])
        self.built()
        self.set_state(refreshed=1)
        a = self.fail_tests()
        st = qr.load('t1')
        self.assertEqual((a['action'], st['round'], st['step']), ('escalate', 1, 'build'))
        self.assertIsNone(st.get('refreshed'))
        self.finish('t1', 0, f'worktree:{WT}(路徑 /tmp/wtpath,分支 avalon/{WT})')
        self.step(); self.step()                                  # build → scope → test
        self.finish('t1', 0, 'OK')
        a = self.step(quota={'codex': False})
        self.assertEqual(a['step'], 'review')

    def test_vendor_rung_needs_that_vendors_quota(self):
        self.cfg = dict(CFG, live_grades=['simple'])
        self.built()
        self.fail_tests()
        n = len(self.launches)
        a = self.fail_tests(quota={'codex': False})
        self.assertEqual(a['action'], 'park')
        self.assertIn('quota', a['reason'])
        self.assertEqual(len(self.launches), n)                  # no quota: skip this rung, build is not called

    def test_adopted_heavy_is_recorded_dev_and_never_replanned(self):
        self.cfg = dict(CFG, live_grades=['simple', 'dev', 'heavy'])
        t = task(grade='heavy')
        qr.adopt(t, WT, self.cfg, NOW, agent='claude', model='sonnet')
        self.assertEqual(qr.load('t1')['grade'], 'dev')

    def test_heavy_with_worktree_climb_goes_to_build_not_plan(self):
        self.cfg = dict(CFG, live_grades=['simple', 'dev', 'heavy'])
        self.built()
        self.set_state(grade='dev', round=2, wt=WT)
        self.finish('t1', 1, 'FAILED')
        a = self.step(task(grade='dev'))
        self.assertEqual((a['action'], qr.load('t1')['step']), ('escalate', 'build'))
        self.assertIn(f'--use-worktree {WT}', self.launches[-1]['sh'])

    def test_second_review_reject_still_parks_directly(self):
        self.built()
        self.set_state(step='review', blockers=['BLOCKER: x'])
        self.finish('t1', 0, 'BLOCKER: x still there\nVERDICT: REJECT')
        self.assertEqual(self.step()['action'], 'park')

    def test_dev_start_uses_dev_crew_timeout_and_cap(self):
        qr.start(task(grade='dev', contract=dict(CONTRACT, max_diff_lines=0)), self.cfg, NOW)
        sh = self.launches[0]['sh']
        for part in ('ask claude', '--model opus', '--timeout 1800'):
            self.assertIn(part, sh)
        self.assertEqual(qr.load('t1')['max_diff'], 400)

    def test_done_summary_names_escalation(self):
        self.built()
        self.set_state(step='done', climbed=['grade'], merge_sha='d34db33f' * 5)
        with mock.patch.object(nightly, 'update_task', return_value=True) as up:
            self.step()
        self.assertIn('escalated: grade', up.call_args.kwargs['summary'])

    def test_parked_card_parks_its_chain_followers_only(self):
        tasks = {i: task(id=i, chain='X', after=a) for i, a in (('a', None), ('b', ['a']), ('c', ['b']))}
        tasks['d'] = task(id='d', chain='Y', after=['a'])        # another chain: not affected
        tasks['e'] = task(id='e')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': list(tasks.values())}, f)
        self.assertEqual(qr.park_followers('e', tasks), [])
        self.assertEqual(qr.park_followers('a', tasks), ['b', 'c'])
        got = {t['id']: t['status'] for t in json.load(open(self.backlog))['tasks']}
        self.assertEqual(got, {'a': 'todo', 'b': 'paused', 'c': 'paused', 'd': 'todo', 'e': 'todo'})
        self.assertIn('chain predecessor a parked', [t for t in json.load(open(self.backlog))['tasks'] if t['id'] == 'b'][0]['paused_reason'])


CARD = {'title': 'Step one', 'grade': 'simple', 'done_when': 'page shows it', 'allowed_paths': ['orchestration/foo.py'],
        'verify': 'tests pass', 'max_diff_lines': 100}


def plan_text(cards, pre='thinking...\n'):
    return pre + 'PLAN_BEGIN\n' + json.dumps({'cards': cards}) + '\nPLAN_END\n'


class Heavy(Base):
    """A heavy card plans first (read only), creates only chained child cards, closes when all of them are closed; stuck means parked."""
    def setUp(self):
        super().setUp()
        self.cfg = CFG
        self.h = task(grade='heavy', priority='P1')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [self.h]}, f)

    def kids(self):
        return [t for t in json.load(open(self.backlog))['tasks'] if t.get('parent') == 't1']

    def planned(self, n=3):
        qr.start(self.h, CFG, NOW)
        self.finish('t1', 0, plan_text([dict(CARD, title=f'Step {i}', grade='dev' if i == 0 else 'simple') for i in range(n)]))
        return self.step(self.h)

    def test_start_launches_read_only_plan_with_strongest_crew(self):
        a = qr.start(self.h, CFG, NOW)
        self.assertEqual((a['action'], a['step']), ('start', 'plan'))
        sh = self.launches[0]['sh']
        for part in ('ask claude', '--mode read', '--kind plan', '--request t1', '--model opus', '--timeout 1800', '--dir', '-- -'):
            self.assertIn(part, sh)
        self.assertNotIn('--worktree', sh)
        self.assertNotIn('--mode work', sh)
        for part in ('PLAN_BEGIN', 'button shows', 'simple 或 dev'):
            self.assertIn(part, self.stdin_of('t1'))

    def test_plan_writes_a_chain_of_complete_child_cards_and_does_not_start_work(self):
        a = self.planned(3)
        self.assertEqual((a['action'], a['step']), ('advance', 'children'))
        kids = self.kids()
        self.assertEqual(len(kids), 3)
        self.assertEqual(len({k['id'] for k in kids}), 3)
        self.assertEqual({k['chain'] for k in kids}, {'plan-t1'})
        self.assertEqual([k['after'] for k in kids], [[]] + [[k['id']] for k in kids[:2]])      # in order: each card comes after the one before
        self.assertEqual([k['grade'] for k in kids], ['dev', 'simple', 'simple'])
        for k in kids:
            self.assertTrue(qr.contract_ok(k))
            self.assertEqual((k['status'], k['priority'], k['contract']['max_diff_lines']), ('todo', 'P1', 100))
        parent = self.backlog_task()
        self.assertEqual(parent['children'], [k['id'] for k in kids])
        self.assertEqual(parent['status'], 'todo')
        self.assertEqual(len(self.launches), 1)                       # planning only creates cards: no build, no worktree
        self.assertEqual(qr.load('t1')['step'], 'children')

    def test_children_inherit_source_so_arthur_cards_do_not_expire(self):
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [dict(self.h, source='request')]}, f)
        self.planned(2)
        self.assertEqual({k['source'] for k in self.kids()}, {'request'})

    def test_writing_children_twice_does_not_duplicate(self):
        self.planned(2)
        again = qr.write_children(self.h, [CARD, CARD], NOW)
        self.assertEqual(again, [k['id'] for k in self.kids()])
        self.assertEqual(len(self.kids()), 2)

    def test_parent_waits_then_closes_when_all_children_closed(self):
        self.planned(2)
        self.assertIsNone(self.step(self.h))                            # all child cards are still waiting
        d = json.load(open(self.backlog))
        for t in d['tasks']:
            if t.get('parent') == 't1':
                t['status'] = 'done'
                break
        json.dump(d, open(self.backlog, 'w'))
        self.assertIsNone(self.step(self.h))                            # one closed: the mothership cannot close yet
        d = json.load(open(self.backlog))
        for t in d['tasks']:
            if t.get('parent') == 't1':
                t['status'] = 'done'
        json.dump(d, open(self.backlog, 'w'))
        a = self.step(self.h)                                           # all child cards closed: check of the whole next, not closed yet
        self.assertEqual((a['action'], qr.load('t1')['step']), ('advance', 'final'))
        self.assertEqual(self.backlog_task()['status'], 'todo')
        self.assertIn('final-start', [e['event'] for e in qr.load('t1')['history']])

    def close_kids(self):
        d = json.load(open(self.backlog))
        for t in d['tasks']:
            if t.get('parent') == 't1':
                t['status'] = 'done'
        json.dump(d, open(self.backlog, 'w'))

    def final_run(self, rc, out='', now=NOW):
        """Move from `children` to `final`; the fake check command exits with rc."""
        self.close_kids()
        self.step(self.h, now=now)
        with mock.patch.object(qr, '_final_cmd', return_value='bash tests/run.sh'):
            self.assertEqual(self.step(self.h, now=now)['action'], 'advance')
        self.assertEqual(self.launches[-1]['sh'].split(' <')[0], "bash -c 'bash tests/run.sh'")
        self.finish('t1', rc, out)
        return self.step(self.h, now=now)

    def test_final_check_passes_then_mother_closes(self):
        self.planned(2)
        a = self.final_run(0)
        self.assertEqual(a['action'], 'close')
        self.assertIn('overall check passed', a['reason'])
        self.assertEqual(self.backlog_task()['status'], 'done')
        st = json.load(open(qr._path('t1', ('done',))))
        self.assertIn('final-ok', [e['event'] for e in st['history']])

    def test_final_fail_adds_fix_child_and_third_fail_parks(self):
        self.planned(2)
        first = [k['id'] for k in self.kids()]
        a = self.final_run(1, 'AssertionError: total is wrong')
        self.assertIn('fix child', a['reason'])
        st, fix = qr.load('t1'), self.kids()[-1]
        self.assertEqual(st['step'], 'children')
        self.assertIn('final-fail', [e['event'] for e in st['history']])
        self.assertEqual((fix['fix_of'], fix['parent'], fix['grade'], fix['priority']), ('t1', 't1', 'dev', 'P1'))
        self.assertIn('total is wrong', fix['contract']['done_when'])
        self.assertIn('button shows', fix['contract']['done_when'])
        self.assertTrue(qr.contract_ok(fix))
        self.assertEqual(self.backlog_task()['children'], first + [fix['id']])
        self.assertEqual(st['children'], first + [fix['id']])
        self.final_run(1, 'still wrong', now=NOW + 1)
        self.assertEqual(len([k for k in self.kids() if k.get('fix_of')]), 2)
        a = self.final_run(1, 'nope', now=NOW + 2)
        self.assertEqual(a['action'], 'park')
        self.assertIn('failed 3 times', a['reason'])
        self.assertIn('total is wrong', a['reason'])
        self.assertEqual(len([k for k in self.kids() if k.get('fix_of')]), 2)
        self.assertEqual(self.backlog_task()['status'], 'paused')

    def test_final_without_runnable_verify_uses_read_only_review(self):
        self.planned(2)
        self.close_kids()
        self.step(self.h)
        with mock.patch.object(qr, '_final_cmd', return_value=None):
            self.step(self.h, quota={'codex': True})
        sh = self.launches[-1]['sh']
        for part in ('ask codex', '--mode read', '--kind review'):
            self.assertIn(part, sh)
        self.assertIn('button shows', self.stdin_of('t1'))
        self.finish('t1', 0, 'BLOCKER: the button is missing\nVERDICT: REJECT\n')
        a = self.step(self.h)
        self.assertIn('the button is missing', a['reason'])
        self.assertEqual(qr.load('t1')['step'], 'children')

    def test_review_final_waits_for_a_model_slot_and_counts_in_it(self):
        import scheduler
        self.planned(2)
        self.close_kids()
        self.step(self.h)
        st = qr.load('t1')
        self.assertEqual((st['final_mode'], scheduler.slot_step(st)), ('review', 'final'))   # it holds a model slot while it waits: no new card
        qr.save({'id': 'o1', 'step': 'build', 'round': 1, 'history': []})                   # another card holds the only slot
        n = len(self.launches)
        with mock.patch.object(qr, '_final_cmd', return_value=None):
            a = self.step(self.h, quota={'codex': True})
            self.assertEqual(a['action'], 'wait')
            self.assertIn('waiting for a model slot (1/1 in use)', a['reason'])
            self.assertEqual(len(self.launches), n)
            os.remove(qr._path('o1'))                                                        # the slot is free: the check of the whole starts first
            self.assertEqual(self.step(self.h, quota={'codex': True})['action'], 'advance')
        self.assertIn('--kind review', self.launches[-1]['sh'])

    def test_cmd_final_waits_for_a_cpu_slot_and_frees_the_model_slot(self):
        import scheduler
        self.planned(2)
        self.close_kids()
        with mock.patch.object(qr, '_final_cmd', return_value='bash tests/run.sh'):
            self.step(self.h)
            self.assertEqual(scheduler.slot_step(qr.load('t1')), scheduler.CPU_FINAL)
            n = len(self.launches)
            with mock.patch.object(qr, 'cpu_take', return_value=None):
                a = self.step(self.h)
            self.assertEqual((a['action'], len(self.launches)), ('wait', n))
            self.assertIn('waiting for a CPU slot', a['reason'])
            self.assertEqual(qr.load('t1')['cpu_wait'], NOW)
            self.assertEqual(self.step(self.h)['action'], 'advance')
        self.assertNotIn('cpu_wait', qr.load('t1'))

    def test_failed_final_frees_its_slot(self):
        import scheduler
        self.planned(2)
        self.final_run(1, 'AssertionError: total is wrong')
        st = qr.load('t1')
        self.assertEqual((st['step'], st['pid']), ('children', None))
        self.assertEqual(scheduler.live_slots([], {'t1': scheduler.slot_step(st)}, {}), 0)

    def test_final_waits_while_another_card_verifies_on_main(self):
        self.planned(2)
        self.close_kids()
        self.step(self.h)
        with mock.patch.object(qr, '_verifying_other', return_value='t9'):
            a = self.step(self.h)
        self.assertEqual(a['action'], 'wait')
        self.assertIn('t9', a['reason'])

    def test_parent_parks_when_a_child_is_parked_or_missing(self):
        self.planned(2)
        d = json.load(open(self.backlog))
        kid = next(t for t in d['tasks'] if t.get('parent') == 't1')
        kid.update(status='paused', paused_reason='ladder exhausted')
        json.dump(d, open(self.backlog, 'w'))
        a = self.step(self.h)
        self.assertEqual(a['action'], 'park')
        self.assertIn(f'child {kid["id"]} was parked: ladder exhausted', a['reason'])
        self.assertEqual(self.backlog_task()['status'], 'paused')

    def test_parent_parks_when_child_vanishes(self):
        self.planned(2)
        d = json.load(open(self.backlog))
        d['tasks'] = [t for t in d['tasks'] if t.get('parent') != 't1']
        json.dump(d, open(self.backlog, 'w'))
        self.assertIn('missing from the Backlog', self.step(self.h)['reason'])

    def test_bad_plan_is_retried_with_the_reason(self):
        qr.start(self.h, CFG, NOW)
        self.finish('t1', 0, 'I could not decide.')
        a = self.step(self.h)
        self.assertEqual(a['action'], 'retry')
        self.assertEqual(len(self.launches), 2)
        self.assertEqual(self.kids(), [])
        self.assertIn('no PLAN_BEGIN', self.stdin_of('t1'))
        self.assertEqual(qr.load('t1')['round'], 2)

    def test_planner_failure_or_timeout_is_retried(self):
        qr.start(self.h, CFG, NOW)
        self.finish('t1', 1, 'boom')
        self.assertIn('exited 1', self.step(self.h)['reason'])
        self.assertEqual(qr.load('t1')['step'], 'plan')

    def test_plan_that_cannot_stop_failing_is_parked_on_the_fourth_failure(self):
        qr.start(self.h, CFG, NOW)
        acts = []
        for i in range(4):
            self.finish('t1', 0, 'garbage')
            acts.append(self.step(self.h, now=NOW + i)['action'])
        self.assertEqual(acts, ['retry', 'retry', 'retry', 'park'])
        self.assertEqual(len(self.launches), 4)
        self.assertEqual(self.backlog_task()['status'], 'paused')
        self.assertIn('same action repeated 4 times', self.backlog_task()['paused_reason'])

    def test_children_keep_their_brief_or_inherit_the_parents_with_step(self):
        import test_brief
        own = dict(test_brief.GOOD, what='子卡自己的說明。')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [dict(self.h, brief=test_brief.GOOD)]}, f)
        text = plan_text([dict(CARD, brief=own), CARD])
        self.assertEqual(qr.parse_plan(plan_text([CARD]), self.h, CFG)[1], None)            # a missing brief is not a reason to reject
        self.assertIn('"brief"', qr.plan_prompt(self.h, {'round': 1}, CFG))
        qr.write_children(self.h, qr.parse_plan(text, self.h, CFG)[0], NOW)
        kids = self.kids()
        self.assertEqual(kids[0]['brief'], own)
        self.assertEqual(kids[1]['brief'], dict(test_brief.GOOD, what=test_brief.GOOD['what'] + '（第 2/2 步）'))

    def test_plan_prompt_example_block_is_pure_json(self):
        # Only JSON stands between PLAN_BEGIN and PLAN_END in the example, so a planner that copies it causes no "Extra data" error.
        block = qr.PLAN_RE.findall(qr.plan_prompt(self.h, {'round': 1}, CFG))[-1]
        self.assertIn('brief', json.loads(block)['cards'][0])

    def test_inherited_brief_from_a_long_parent_what_stays_within_200(self):
        import test_brief
        parent = dict(test_brief.GOOD, what='說' * 199)
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [dict(self.h, brief=parent)]}, f)
        qr.write_children(self.h, [CARD, CARD], NOW)
        what = self.kids()[0]['brief']['what']
        self.assertLessEqual(len(what), 200)
        self.assertTrue(what.endswith('（第 1/2 步）'))
        self.assertEqual(qr._brief().check(self.kids()[1]['brief']), [])

    def test_parse_plan_rejects_unrunnable_cards(self):
        bad = {'grade heavy': dict(CARD, grade='heavy'), 'no verify': {k: v for k, v in CARD.items() if k != 'verify'},
               'locked path': dict(CARD, allowed_paths=['policies/x.md']), 'parent dir': dict(CARD, allowed_paths=['../x']),
               'absolute': dict(CARD, allowed_paths=['/etc/passwd']), 'no paths': dict(CARD, allowed_paths=[]),
               'too big': dict(CARD, max_diff_lines=5000), 'zero': dict(CARD, max_diff_lines=0),
               'not int': dict(CARD, max_diff_lines='100'), 'bool': dict(CARD, max_diff_lines=True)}
        for name, c in bad.items():
            cards, why = qr.parse_plan(plan_text([c]), self.h, CFG)
            self.assertIsNone(cards, name)
            self.assertTrue(why, name)
        for text in ('', 'no block', 'PLAN_BEGIN\nnot json\nPLAN_END', plan_text([]), plan_text([CARD] * 9), plan_text(['x'])):
            self.assertIsNone(qr.parse_plan(text, self.h, CFG)[0], text)

    def test_parse_plan_accepts_fenced_json_and_uses_the_last_block(self):
        text = 'PLAN_BEGIN\n{}\nPLAN_END\nfinal:\nPLAN_BEGIN\n```json\n' + json.dumps({'cards': [CARD]}) + '\n```\nPLAN_END\n'
        cards, why = qr.parse_plan(text, self.h, CFG)
        self.assertEqual((cards, why), ([CARD], None))

    def test_stuck_same_action_four_times_or_agents_ping_pong(self):
        def hist(events, agents=()):
            return {'history': [dict({'step': 's', 'event': e}, **({'agent': agents[i]} if agents else {})) for i, e in enumerate(events)]}
        self.assertIsNone(qr.stuck(hist(['a', 'a', 'a', 'b'])))
        self.assertIn('repeated 4 times', qr.stuck(hist(['a', 'b', 'a', 'a', 'a'])))
        names = ['x', 'y'] * 4                                           # 8 entries = 7 changes of builder > 6
        self.assertIn('back and forth 7 times', qr.stuck(hist([f'e{i}' for i in range(8)], names)))
        self.assertIsNone(qr.stuck(hist([f'e{i}' for i in range(7)], names[:7])))      # 6 changes: not over the limit yet
        self.assertIsNone(qr.stuck({'history': []}))


class Rollback(Base):
    """The predecessor in a chain is rolled back after a failed verify: a follower that has started and not merged pauses too."""
    def setUp(self):
        super().setUp()
        self.tasks = {i: task(id=i, chain='X', after=a) for i, a in (('a', None), ('b', ['a']), ('c', ['b']))}
        self.tasks['d'] = task(id='d', chain='Y', after=['a'])
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': list(self.tasks.values())}, f)

    def test_follower_that_already_merged_is_left_alone(self):
        qr.start(self.tasks['b'], CFG, NOW)
        for step in ('verify', 'deploy'):
            st = qr.load('b')
            st['step'] = step
            qr.save(st)
            self.assertEqual(qr.block_running_followers('a', self.tasks, 'x', NOW), [])
        self.assertEqual(qr.block_running_followers('zz', self.tasks, 'x', NOW), [])

    def test_deploy_rollback_reports_cards_it_undid(self):
        self.built()
        self.set_state(step='deploy', pid=None, wt=WT, files=['hub-web/index.src.html'])
        self.step()
        self.finish('t1', 4, 'ROLLED BACK')
        with mock.patch.object(qr, 'park_reverted_cards', return_value=['y']):
            a = self.step()
        self.assertEqual((a['rolled_back'], a['also_rolled_back']), (True, ['y']))
        self.assertEqual(qr.rolled_back(a), ['t1', 'y'])
        self.assertEqual(qr.rolled_back({'id': 'z', 'action': 'close', 'also_rolled_back': ['y']}), ['y'])

    def test_verify_failure_on_main_is_marked_rolled_back(self):
        self.built()
        self.set_state(step='merge', wt=WT, files=['hub-web/index.src.html'])
        self.step()
        self.finish('t1', 1, 'FAILED')
        self.assertTrue(self.step()['rolled_back'])                       # verify fails on main: revert

    def test_merge_failure_is_not_rolled_back(self):
        self.built()
        self.set_state(step='merge', wt=WT)
        self.merge_rc = 1
        self.assertNotIn('rolled_back', self.step())                       # the merge itself failed: nothing was deployed, so nothing else stops

    def test_deploy_failure_is_marked_rolled_back(self):
        self.built()
        self.set_state(step='deploy', pid=None, wt=WT, files=['hub-web/index.src.html'])
        self.assertEqual(self.step()['action'], 'deploy')
        self.finish('t1', 4, 'ROLLED BACK')
        self.assertTrue(self.step()['rolled_back'])

    def test_deploy_result_processed_before_dependent_merge(self):
        head = task(id='z', chain='X')  # sorts after the follower
        follower = task(chain='X', after=['z'])
        tasks = {'z': head, 't1': follower}
        for rc in (3, 4):
            with self.subTest(rc=rc):
                self.built()
                self.set_state(step='merge')
                qr.start(head, self.cfg, NOW)
                qr.save(dict(qr.load('z'), step='deploy'))
                self.finish('z', rc, 'deploy result')
                acts = qr.advance_all(tasks, self.cfg, now=NOW)
                self.assertEqual(acts[0].get('rolled_back', False), rc == 4)
                self.assertEqual(qr.load('t1')['step'], 'merge' if rc == 4 else 'verify')
                self.assertEqual([a['action'] for a in acts], ['park'] if rc == 4 else ['park', 'merge'])


class CrewModel(unittest.TestCase):
    CFG = {'crew_default': {'simple': ['claude', 'sonnet'], 'dev': ['claude', 'opus']}}

    def test_contract_crew_model_wins(self):
        self.assertEqual(qr._crew({'grade': 'dev', 'contract': {'crew': ['claude', 'fable'], 'crew_by': {'by': 'test', 'words': 'pinned on purpose'}}}, self.CFG), ('claude', 'fable'))

    def test_vendor_only_uses_grade_model(self):
        self.assertEqual(qr._crew({'grade': 'dev', 'contract': {'crew': ['claude'], 'crew_by': {'by': 'test', 'words': 'pinned on purpose'}}}, self.CFG), ('claude', 'opus'))


class Tick(unittest.TestCase):
    def setUp(self):
        self.st = os.path.expanduser(paths.DEFAULTS['STATE'])
        shutil.rmtree(self.st, ignore_errors=True)
        os.makedirs(self.st)

    by = {}
    TICK_CFG = dict(CFG, wip_live=1, live_grades=['simple'])      # these tests are fixed to one card and `simple` only, whatever the live values are

    def snap(self, ids):
        qs = [{'id': i, 'priority': 'P1', 'grade': 'simple', 'state': 'queued', 'order': None, 'order_pinned': False,
               'after': self.by.get(i, {}).get('after') or [], 'excl': [], 'chain': self.by.get(i, {}).get('chain'),
               'source': 'arthur', 'added': NOW - 60, 'crew': []} for i in ids]
        return {'quests': qs, 'running': [], 'unmerged_count': 0, 'quota_ok': {'claude': True}, 'quota_waste': False,
                'psi_cpu': 1.0, 'psi_mem': 0.0, 'deploy_busy': False, 'now': NOW, 'data_at': NOW - 60, 'taipei_hm': '14:00',
                'ready_to_merge': [], 'ready_to_deploy': []}

    def tick(self, t, active=(), more=(), running=(), advanced=(), cfg=None):
        ts = [t, *more]
        self.by = {x['id']: x for x in ts}
        snap = self.snap([x['id'] for x in ts])
        snap['running'] = [{'id': r, 'chain': None} for r in running]
        with mock.patch.object(scheduler, 'load_config', return_value=cfg or self.TICK_CFG), mock.patch.object(scheduler, 'BACKLOG', self.st + '/tasks.json'), \
             mock.patch.object(scheduler, 'build_snapshot', return_value=snap) as bs, \
             mock.patch.object(scheduler, 'load_tasks', return_value={x['id']: x for x in ts}), \
             mock.patch.object(scheduler, 'load_quests', return_value=self.snap([x['id'] for x in ts])['quests']), \
             mock.patch.object(qr, 'advance_all', return_value=list(advanced)) as adv, \
             mock.patch.object(qr, 'active', return_value=list(active)), \
             mock.patch.object(scheduler, 'quota_gate', return_value=None), \
             mock.patch.object(qr, 'start', side_effect=lambda x, *a: {'id': x['id'], 'action': 'start', 'step': 'build',
                                                                         'reason': 'r'}) as start:
            acts = scheduler.tick()
        return acts, start, adv, bs

    def test_skips_unlive_card_and_starts_next_eligible(self):
        """A heavy P1 in front cannot really start: write one shadow line and go on to the next simple P1 that may."""
        acts, start, _, _ = self.tick(task(id='a', grade='heavy'), more=[task(id='b')])
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0]['id'], 'b')
        rows = self.shadow_rows()
        self.assertEqual([(r['quest_id'], 'grade heavy' in r['reason']) for r in rows], [('a', True)])

    def test_parked_or_closed_this_tick_not_restarted(self):
        """A card parked or closed while moving on is not started again in the same round, even if the work list still says todo."""
        for act in ('park', 'close'):
            acts, start, _, _ = self.tick(task(), advanced=[{'id': 't1', 'action': act, 'step': 'parked', 'reason': 'x'}])
            start.assert_not_called()
            self.assertEqual([a['action'] for a in acts], [act])

    def test_dispatch_running_counts_toward_wip_and_blocks_same_card(self):
        _, start, _, _ = self.tick(task(), running=['t1'])                 # dispatch is already running for the same card
        start.assert_not_called()
        _, start, _, _ = self.tick(task(), running=['dispatch:other'])     # other dispatch work is running: the limit of one is reached
        start.assert_not_called()
        self.assertIn('live WIP full: 1/1', self.shadow_rows()[-1]['reason'])
        self.assertEqual(scheduler.live_gate(task(), CFG, 0, {'t1'}), 'a dispatch job for t1 is already running')

    def shadow_rows(self):
        p = os.path.join(self.st, 'shadow_decisions.jsonl')
        return [json.loads(l) for l in open(p)] if os.path.exists(p) else []

    def test_off_file_does_nothing(self):
        open(os.path.join(self.st, 'scheduler.off'), 'w').close()
        acts, start, adv, bs = self.tick(task())
        self.assertEqual(acts, [])
        bs.assert_not_called(); adv.assert_not_called(); start.assert_not_called()

    def test_starts_simple_p1_with_contract_and_logs_action(self):
        acts, start, adv, _ = self.tick(task())
        adv.assert_called_once()
        start.assert_called_once()
        self.assertEqual(acts[0]['action'], 'start')
        rows = [json.loads(l) for l in open(os.path.join(self.st, 'scheduler-actions.jsonl'))]
        self.assertEqual({k for k in rows[0]}, {'ts', 'id', 'action', 'step', 'reason', 'policy_hash'})
        self.assertEqual(self.shadow_rows(), [])

    def test_only_simple_p0_p1_with_contract(self):
        cases = [(task(grade='dev'), 'grade dev'), (task(priority='P2'), 'P2 is not live'),
                 (task(contract={'done_when': 'x', 'verify': 'y'}), 'contract incomplete'), (task(contract=None), 'contract incomplete')]
        for t, why in cases:
            acts, start, _, _ = self.tick(t)
            start.assert_not_called()
            self.assertEqual(acts, [])
            self.assertIn(why, self.shadow_rows()[-1]['reason'])
        _, start, _, _ = self.tick(task(priority='P0'))
        start.assert_called_once()

    def test_wip_live_limits_running(self):
        _, start, _, _ = self.tick(task(id='t2'), active=['t1'])
        start.assert_not_called()
        self.assertIn('live WIP full: 1/1', self.shadow_rows()[-1]['reason'])

    def drow(self, **kw):
        return {'from': 'avalon-request', 'to': 'codex', 'mode': 'work', 'model': 'gpt-x', 'exit': 0, 'worktree': WT, 'request': 't1', **kw}

    def adopt_tick(self, rows, t=None, ahead='2\n', **kw):
        with open(os.path.join(self.st, 'dispatch.jsonl'), 'w') as f:
            f.write('\n'.join(json.dumps(r) for r in rows) + '\n')
        with mock.patch.object(qr, '_git', return_value=ahead):
            acts, *_ = self.tick(t or task(), **kw)
        return [a for a in acts if a['action'] == 'adopt']      # cards that are not adopted start as usual (start is a mock); look only at adopt

    def test_adopts_conductor_branch_once(self):
        acts = self.adopt_tick([self.drow(), self.drow()])
        self.assertEqual(len(acts), 1)      # two rows of the same card are adopted once
        st = qr.load('t1')
        self.assertEqual((st['source'], st['step'], st['wt'], st['agent']), ('adopted', 'scope', WT, 'codex'))
        rows = [json.loads(l) for l in open(os.path.join(self.st, 'scheduler-actions.jsonl'))]
        self.assertEqual(rows[0]['action'], 'adopt')
        self.assertEqual(self.adopt_tick([self.drow()]), [])          # a state file exists: the second tick does not repeat it
        os.replace(qr._path('t1'), qr._path('t1', ('done',)))
        self.assertEqual(self.adopt_tick([self.drow()]), [])          # a state file in done/ counts too

    def test_adopt_skips_ineligible(self):
        cases = [self.drow(exit=1), self.drow(mode='read'), self.drow(worktree=None), self.drow(**{'from': 'scheduler'}),
                 self.drow(request='zz')]
        for r in cases:
            self.assertEqual(self.adopt_tick([r]), [], r)
        self.assertEqual(self.adopt_tick([self.drow()], t=task(status='done')), [])      # the card is done
        self.assertEqual(self.adopt_tick([self.drow()], ahead='0\n'), [])                # the branch is not ahead of main
        self.assertEqual(self.adopt_tick([self.drow()], ahead=None), [])                 # the branch does not exist

    def test_adopt_waits_when_slot_full(self):
        self.assertEqual(self.adopt_tick([self.drow()], active=['other']), [])
        self.assertIsNone(qr.load('t1'))
        self.assertEqual(len(self.adopt_tick([self.drow()])), 1)    # a slot is free at the next tick

    def chain(self):
        a = task(id='a', chain='X')
        return a, task(id='b', chain='X', after=['a'])

    def test_chain_next_card_starts_once_previous_is_merged_even_while_it_deploys(self):
        """The next card of a chain starts once the one before is merged; a card with only the deploy left holds no slot."""
        a, b = self.chain()
        with mock.patch.object(qr, 'load', return_value={'step': 'deploy'}):
            _, start, _, _ = self.tick(a, active=['a'], more=[b])
        start.assert_called_once()
        self.assertEqual(start.call_args.args[0]['id'], 'b')

    def test_chain_next_card_waits_while_previous_is_still_before_merge(self):
        a, b = self.chain()
        for step in ('build', 'review', 'merge', 'verify'):      # verify: tests on main still run and may lead to a revert, so not merged yet
            with mock.patch.object(qr, 'load', return_value={'step': step}):
                _, start, _, _ = self.tick(a, active=['a'], more=[b])
            start.assert_not_called()

    def test_chain_of_three_runs_in_order_one_slot(self):
        a, b = self.chain()
        c = task(id='c', chain='X', after=['b'])
        _, start, _, _ = self.tick(a, more=[b, c], cfg=dict(self.TICK_CFG, wip_live=2))
        self.assertEqual([x.args[0]['id'] for x in start.call_args_list], ['a'])      # only the head of the chain starts
        _, start, _, _ = self.tick(a, active=['a'], more=[b, c], cfg=dict(self.TICK_CFG, wip_live=2))
        start.assert_not_called()                                                     # the head is still running: b does not start, and c even less

    def test_parked_card_parks_chain_followers_and_frees_the_slot(self):
        """Waiting followers of a parked card do not park (the test name is older): they stay todo, marked chain_parked."""
        a, b = self.chain()
        park = {'id': 'a', 'action': 'park', 'step': 'parked', 'reason': 'x'}
        with mock.patch.object(qr, 'park_followers', side_effect=AssertionError('tick must not park followers')), \
             mock.patch.object(qr, 'block_running_followers') as br:
            acts, start, _, _ = self.tick(a, more=[b], advanced=[park])
        br.assert_not_called()                                                          # a park without a deploy does not stop started followers
        self.assertEqual([(x['id'], x['action']) for x in acts], [('a', 'park')])
        start.assert_not_called()

    def test_rolled_back_card_also_parks_started_followers(self):
        """Followers that have started are stopped by block_running_followers and marked chain_parked (the test name is older than this rule)."""
        a, b = self.chain()
        back = {'id': 'a', 'action': 'park', 'step': 'parked', 'reason': 'tests on main failed', 'rolled_back': True,
                'also_rolled_back': ['y']}
        follower = {'id': 'b', 'action': 'block', 'step': 'build', 'reason': 'rolled back'}
        with mock.patch.object(qr, 'block_running_followers', side_effect=lambda r, *x: [follower] if r == 'a' else []) as br:
            acts, start, _, _ = self.tick(a, more=[b], advanced=[back])
        self.assertEqual([c.args[0] for c in br.call_args_list], ['a', 'y'])           # a card undone in the same batch stops its followers too
        self.assertIn('tests on main failed', br.call_args.args[2])
        self.assertEqual([(x['id'], x['action']) for x in acts], [('a', 'park'), ('b', 'block')])
        start.assert_not_called()

    def test_park_followers_error_never_fails_tick(self):
        a, b = self.chain()
        park = {'id': 'a', 'action': 'park', 'step': 'parked', 'reason': 'x'}
        with mock.patch.object(qr, 'park_followers', side_effect=RuntimeError('disk full')):
            acts, _, _, _ = self.tick(a, more=[b], advanced=[park])
        self.assertEqual([x['action'] for x in acts], ['park'])

    def test_park_running_followers_error_never_fails_tick(self):
        """The tick calls block_running_followers (the test name is older than this rule); an error there never fails the tick."""
        a, b = self.chain()
        back = {'id': 'a', 'action': 'park', 'step': 'parked', 'reason': 'x', 'rolled_back': True}
        with mock.patch.object(qr, 'block_running_followers', side_effect=RuntimeError('disk full')):
            acts, _, _, _ = self.tick(a, more=[b], advanced=[back])
        self.assertEqual([x['action'] for x in acts], ['park'])

    def test_heavy_parent_waiting_for_children_does_not_hold_a_slot_or_restart(self):
        h = task(id='h', grade='heavy', children=['k1'])
        with mock.patch.object(qr, 'load', return_value={'step': 'children'}):
            _, start, _, _ = self.tick(h, active=['h'], more=[task(id='t2')])
        self.assertEqual([x.args[0]['id'] for x in start.call_args_list], ['t2'])       # the mothership holds no slot and is not started again
        with mock.patch.object(qr, 'load', return_value={'step': 'plan'}):
            _, start, _, _ = self.tick(h, active=['h'], more=[task(id='t2')])
        start.assert_not_called()                                                       # planning is still running: it holds one slot
        self.assertIn('already planned', scheduler.live_gate(h, dict(CFG, live_grades=['simple', 'dev', 'heavy']), 0, set()))

    def test_heavy_live_follows_live_grades(self):
        self.assertIsNotNone(scheduler.live_gate(task(grade='heavy'), dict(CFG, live_grades=['simple', 'dev']), 0, set()))
        self.assertIsNone(scheduler.live_gate(task(grade='heavy'), dict(CFG, live_grades=['simple', 'dev', 'heavy']), 0, set()))

    def test_two_live_slots_and_dev_grade_from_config(self):
        cfg = dict(CFG, wip_live=2)              # 2 cards at a time
        dev = task(id='d1', grade='dev')
        _, start, _, _ = self.tick(dev, cfg=cfg)
        start.assert_called_once()
        _, start, _, _ = self.tick(task(id='t2'), active=['t1'], cfg=cfg)   # one is running: a second may still start
        start.assert_called_once()
        _, start, _, _ = self.tick(task(id='t3'), active=['t1', 't2'], cfg=cfg)
        start.assert_not_called()
        self.assertEqual(scheduler.live_gate(task(), cfg, 2, set()), 'live WIP full: 2/2 running')

    def test_live_priorities_configurable(self):
        t = task(priority='P2')
        self.assertIn('P2 is not live', scheduler.live_gate(t, CFG, 0, set()))
        self.assertIsNone(scheduler.live_gate(t, dict(CFG, live_priorities=['P0', 'P1', 'P2']), 0, set()))

    def test_lock_held_skips(self):
        with open(os.path.join(self.st, 'scheduler.lock'), 'a') as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            acts, start, adv, bs = self.tick(task())
        self.assertEqual(acts, [])
        bs.assert_not_called(); start.assert_not_called()


class DispatchMarkers(unittest.TestCase):
    def test_sweep_counts_from_last_seen_alive(self):
        import activity
        d = tempfile.mkdtemp()
        live = os.getpid()
        pub = activity.publish(d, {'id': 'x1'})
        pub.__enter__()
        self.addCleanup(pub.__exit__, None, None, None)
        self.assertEqual(json.load(open(f'{d}/{live}.json'))['pgid'], os.getpgid(0))
        self.assertNotIn('pgid', activity.read(d, live))
        open(f'{d}/{_util.NO_PID}.json', 'w').write('{"id":"y","start":"1"}')    # published at T, exited at T+1
        os.utime(f'{d}/{_util.NO_PID}.json', (NOW, NOW))
        self.assertTrue(activity.stale(d, _util.NO_PID) and not activity.stale(d, live))
        self.assertEqual(activity.sweep(d, 120, now=NOW + 60), 0)          # gone 59 s
        self.assertEqual(activity.sweep(d, 120, now=NOW + 120), 0)         # gone 119 s
        self.assertEqual(activity.sweep(d, 120, now=NOW + 180), 1)         # gone 179 s: removed on this tick
        self.assertEqual(os.listdir(d), [f'{live}.json'])                  # live pid kept
        self.assertEqual(os.stat(f'{d}/{live}.json').st_mtime, NOW + 180)  # last seen alive
        self.assertEqual(activity.sweep(d, 120, now=NOW + 10**6), 0)       # still alive: never removed

    def test_zombie_is_not_running(self):
        import activity
        d = tempfile.mkdtemp()
        pr = subprocess.Popen(['sleep', '0.3'])
        open(f'{d}/{pr.pid}.json', 'w').write(json.dumps({'id': 'z', 'start': activity.process_start(pr.pid)}))
        self.assertEqual(activity.read(d, pr.pid), {'id': 'z'})          # running: counts
        for _ in range(200):                                               # exited, not reaped yet
            if open(f'/proc/{pr.pid}/stat').read().rsplit(')', 1)[1].split()[0] == 'Z':
                break
            time.sleep(0.02)
        self.assertIsNone(activity.read(d, pr.pid))
        self.assertTrue(activity.stale(d, pr.pid))
        pr.wait()

    def test_stop_drops_markers(self):
        import activity
        state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state)
        paths = mock.patch.object(qr.paths, 'STATE', state)
        paths.start()
        self.addCleanup(paths.stop)
        m, n = os.path.join(state, 'dispatch-active'), _util.NO_PID
        os.mkdir(m)
        stopped = lambda pgid, seen: (mock.patch.object(qr, '_group_pids', return_value=seen),
                                      mock.patch('os.killpg', side_effect=ProcessLookupError),
                                      mock.patch.object(qr, '_group_alive', return_value=False))
        open(f'{m}/{n}.json', 'w').close()                              # seen in the group
        a, b, c = stopped(n, [n])
        with a, b, c:
            self.assertTrue(qr.stop(n))
        self.assertFalse(os.path.exists(f'{m}/{n}.json'))
        # QUEST holds the wrapper pid n + 1; the dispatch child n + 4 exited before the scan.
        json.dump({'id': 'c', 'start': '1', 'pgid': n + 1}, open(f'{m}/{n + 4}.json', 'w'))
        json.dump({'id': 'o', 'start': '1', 'pgid': 1}, open(f'{m}/{n + 5}.json', 'w'))      # other group: untouched
        json.dump({'id': 'l', 'start': activity.process_start(os.getpid()), 'pgid': n + 1},
                  open(f'{m}/{os.getpid()}.json', 'w'))                                    # alive: untouched
        a, b, c = stopped(n + 1, [])
        with a, b, c:
            self.assertTrue(qr.stop(n + 1))
        self.assertEqual(sorted(os.listdir(m)), sorted([f'{os.getpid()}.json', f'{n + 5}.json']))

class LaunchPath(unittest.TestCase):
    def _path(self, with_node):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, True)
        if with_node:
            os.makedirs(os.path.join(home, '.local/node/bin'))
        seen = {}
        with mock.patch.object(qr.os.path, 'expanduser', side_effect=lambda p: re.sub('^~[^/]*', home, p)), \
             mock.patch.object(qr, 'Popen', side_effect=lambda a, **kw: seen.update(kw) or FakeProc(1)), \
             mock.patch.dict(os.environ, {'PATH': '/usr/bin:/bin'}):
            qr.launch({'id': 'x', 'step': 's', 'round': 1}, ['true'])
        return home, seen['env']['PATH'].split(':')

    def test_node_dir_first_when_present(self):
        home, parts = self._path(True)
        self.assertEqual(parts, [home + '/.local/node/bin', home + '/.local/bin', '/usr/bin', '/bin'])

    def test_node_dir_skipped_when_missing(self):
        home, parts = self._path(False)
        self.assertEqual(parts, [home + '/.local/bin', '/usr/bin', '/bin'])

    def test_deploy_sh_syntax(self):
        sh = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'hub-web', 'deploy.sh')
        self.assertEqual(subprocess.run(['bash', '-n', sh]).returncode, 0)


if __name__ == '__main__':
    unittest.main()
