"""Tests fail after main was merged into the branch: rerun them on main. Main broken too → P0 card, wait in `merge`; only the branch → park."""
import _util  # noqa: F401
import json, os, subprocess, unittest
from unittest import mock

import test_premerge_refresh as base
from test_premerge_refresh import NOW, git, qr
import quest_requests, rescue, scheduler
import test_scope_widen as sw
import test_preexisting_check as pc
import test_quest_runner as T

REAL_RETRY, REAL_LAUNCH_BUILD, REAL_CLIMB = qr._retry, qr._launch_build, qr.climb     # keep the originals before setUp replaces them

FAIL = 'FAIL: test_x (test_mod.T.test_x)\n----\nRan 1 test in 0.1s\n\nFAILED (failures=1)\n'


class MergeRefresh(unittest.TestCase):
    commit, step, pass_tests = base.Refresh.commit, base.Refresh.step, base.Refresh.pass_tests   # reuse that class's repository, not its tests

    def setUp(self):
        self.enterContext(mock.patch.object(qr.time, 'time', return_value=NOW))
        git_date = f'@{NOW} +0000'
        self.enterContext(mock.patch.dict(os.environ, {'GIT_AUTHOR_DATE': git_date, 'GIT_COMMITTER_DATE': git_date}))
        base.Refresh.setUp(self)
        for name in ('_retry', 'climb'):
            self.enterContext(mock.patch.object(qr, name, side_effect=AssertionError(f'{name} must not run on a refresh failure')))

    def finish(self, text, rc):
        st = qr.load('t1')
        with open(st['log'], 'w') as f:
            f.write(text)
        with open(st['log'] + '.rc', 'w') as f:
            f.write(f'{rc}\n')

    def sync(self):
        self.commit(self.repo, 'c.txt', 'main\n')
        head = git(self.repo, 'rev-parse', 'HEAD')
        self.assertEqual(self.step()['action'], 'refresh')
        self.assertEqual(qr.load('t1')['refresh_head'], head)
        return head

    def synced_then_fail(self, text=FAIL):
        head = self.sync()
        self.finish(text, 1)
        a = self.step()                                  # the failing ids run again on the synced main
        self.assertEqual((a['action'], a['step']), ('advance', 'test'))
        self.assertIn(head[:12], a['reason'])
        self.assertEqual(self.launches[-1]['cwd'], os.path.join(qr.paths.WORKTREES, 'refresh-t1'))
        self.assertIn('test_mod.T.test_x', self.launches[-1]['sh'])
        self.assertEqual(git(self.launches[-1]['cwd'], 'rev-parse', 'HEAD'), head)
        return head

    def tasks(self):
        with open(self.backlog) as f:
            return json.load(f)['tasks']

    def cards(self):
        return [t for t in self.tasks() if t.get('test_fix')]

    def test_main_also_fails_waits_without_escalation(self):
        st = qr.load('t1')
        review = {'step': 'review', 'outcome': 'ok', 'summary': 'ACCEPT', 'round': 1}
        st.update(grade='dev', climbed=['simple'], reviewed_by='codex', stages=[review])
        qr.save(st)
        self.synced_then_fail()
        self.finish(FAIL, 1)
        a = self.step()
        self.assertEqual((a['action'], a['step']), ('wait', 'merge'))
        self.assertTrue(a['reason'].startswith('main needs a fix: test_mod.T.test_x'))
        self.assertFalse(os.path.exists(os.path.join(qr.paths.WORKTREES, 'refresh-t1')))
        st = qr.load('t1')
        self.assertEqual((st['round'], st['grade'], st['climbed'], st['refreshed']), (1, 'dev', ['simple'], 1))
        self.assertEqual(st['reviewed_by'], 'codex')
        self.assertEqual([s for s in st['stages'] if s['step'] == 'review'], [review])
        self.assertEqual([(c['priority'], c['test_fix']) for c in self.cards()], [('P0', 'test_mod.T.test_x')])
        a = self.step()                                  # main has not moved: keep waiting, no merge
        self.assertEqual((a['action'], a['reason'][:18], self.merges), ('wait', 'main needs a fix: ', 0))

    def test_scheduler_starts_the_p0_fix_when_all_slots_were_waiting(self):
        path = 'orchestration/quest_runner.py'
        os.makedirs(os.path.join(self.wt, 'orchestration'))
        self.commit(self.wt, path, '# card change\n')
        tasks = self.tasks()
        tasks[0].update(status='running', contract={'allowed_paths': [path, 'b.txt']})
        tasks.append({'id': 'other', 'status': 'todo', 'priority': 'P1', 'added': NOW - 60,
                      'contract': {'allowed_paths': [path]}})
        head = self.synced_then_fail()
        self.finish(FAIL, 1)
        tasks.append({'id': 'other-fix', 'status': 'paused', 'priority': 'P0', 'test_fix': 'test_mod.T.test_y'})
        for qid in ('waiting-2', 'waiting-3'):
            tasks.append({'id': qid, 'status': 'running', 'contract': {'allowed_paths': [path]}})
            qr.save({'id': qid, 'step': 'merge', 'round': 1, 'repo': self.repo, 'refresh_head': head,
                     'refresh_wait': 'main needs a fix: test_mod.T.test_y', 'refresh_fix_card': 'other-fix'})
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': tasks}, f)
        running = [{'id': task['id']} for task in tasks if task['status'] == 'running']
        snap = {'quests': scheduler._quests(tasks), 'running': running, 'files': [path, 'b.txt'],
                'quota_ok': {'claude': True}, 'psi_cpu': 0, 'psi_mem': 0, 'now': NOW, 'data_at': NOW,
                'taipei_hm': '14:00'}
        cfg = {'wip': 2, 'wip_live': 2, 'live_priorities': ['P0', 'P1'], 'live_grades': ['simple']}
        self.assertEqual(len(running), scheduler.slot_cap(cfg, 'P0', 'wip_live'))
        with mock.patch.object(scheduler, 'BACKLOG', self.backlog), \
             mock.patch.object(scheduler, 'load_config', return_value=cfg), \
             mock.patch.object(scheduler, 'build_snapshot', return_value=snap), \
             mock.patch.object(scheduler, 'quota_gate', return_value=None), \
             mock.patch.object(scheduler, 'reserve_watch', return_value=[]), \
             mock.patch.object(scheduler, 'stale_watch', return_value=[]), \
             mock.patch.object(qr, 'start', return_value={'action': 'start', 'step': 'build'}) as start:
            scheduler.tick(NOW)
        card, = [c for c in self.cards() if c['test_fix'] == 'test_mod.T.test_x']
        self.assertEqual((card['priority'], qr.load('t1')['refresh_fix_card']), ('P0', card['id']))
        start.assert_called_once_with(card, cfg, NOW)
        self.assertEqual(scheduler.live_slots(snap['running'], snap['steps'], {t['id']: t for t in self.tasks()}), 0)
        remaining = dict(snap, quests=[quest for quest in snap['quests'] if quest['id'] != card['id']])
        self.assertIn('overlaps running t1', scheduler.decide(remaining, cfg)['skipped']['other'])

    def test_main_moves_resyncs_and_merges_without_review(self):
        self.synced_then_fail()
        self.finish(FAIL, 1)
        self.step()
        n = len(self.launches)
        self.commit(self.repo, 'd.txt', 'fix on main\n')
        tasks = {t['id']: t for t in self.tasks()}
        cfg = {'wip_live': 1}
        other = {'id': 'other', 'step': 'build'}
        qr.save(other)
        with scheduler.resume.rooms(qr, {'running': []}, cfg, tasks):
            a = self.step()
            self.assertEqual((a['action'], a['step'], len(self.launches)), ('wait', 'merge', n))
            self.assertIn('waiting for a free slot', a['reason'])
            qr.save(dict(other, blocked_by={'code': 'quota'}))
            a = self.step()
        self.assertEqual((a['action'], a['step']), ('refresh', 'test'))
        self.assertTrue(os.path.exists(os.path.join(self.wt, 'd.txt')))
        self.pass_tests()
        a = self.step()
        self.assertEqual((a['action'], a['step']), ('advance', 'merge'))
        self.assertEqual(len(self.launches), n + 1)       # only the retest; no new review
        a = self.step()
        self.assertEqual((a['action'], a['step'], self.merges), ('merge', 'verify', 1))
        self.assertEqual(qr.load('t1')['round'], 1)

    def test_replay_12_11_size_ceiling_waits_then_merges_on_the_same_review(self):
        st = qr.load('t1')
        review = {'step': 'review', 'outcome': 'ok', 'summary': 'ACCEPT', 'round': 1}
        st.update(grade='dev', climbed=['simple'], reviewed_by='codex', stages=[review])
        qr.save(st)
        self.synced_then_fail()
        self.finish(FAIL, 1)
        self.assertTrue(self.step()['reason'].startswith('main needs a fix: test_mod.T.test_x'))
        self.commit(self.repo, 'd.txt', 'ceiling raised\n')
        self.assertEqual(self.step()['action'], 'refresh')
        self.pass_tests()
        self.assertEqual(self.step()['action'], 'advance')
        self.assertEqual(self.step()['action'], 'merge')
        st = qr.load('t1')
        self.assertEqual((self.merges, st['round'], st['grade'], st['climbed'], st['stages'][0]), (1, 1, 'dev', ['simple'], review))
        self.assertEqual(len([s for s in st['stages'] if s['step'] == 'review']), 1)

    def test_main_moves_but_failure_remains_reuses_p0(self):
        self.synced_then_fail()
        self.finish(FAIL, 1)
        self.step()
        card, = self.cards()
        self.commit(self.repo, 'd.txt', 'unrelated change on main\n')
        head = git(self.repo, 'rev-parse', 'HEAD')
        self.assertEqual(self.step()['action'], 'refresh')
        self.finish(FAIL, 1)
        self.assertEqual(self.step()['action'], 'advance')
        self.assertEqual(git(self.launches[-1]['cwd'], 'rev-parse', 'HEAD'), head)
        self.finish(FAIL, 1)
        self.assertEqual(self.step()['action'], 'wait')
        self.assertEqual(self.cards(), [card])

    def test_main_moves_before_comparison_uses_the_synced_commit(self):
        synced = self.sync()
        self.commit(self.repo, 'd.txt', 'main advanced during the branch test\n')
        self.finish(FAIL, 1)
        self.assertEqual(self.step()['action'], 'advance')
        self.assertEqual(git(self.launches[-1]['cwd'], 'rev-parse', 'HEAD'), synced)
        self.finish(FAIL, 1)
        self.assertEqual(self.step()['action'], 'wait')
        self.assertEqual(self.step()['action'], 'refresh')
        self.assertEqual(qr.load('t1')['refresh_head'], git(self.repo, 'rev-parse', 'HEAD'))

    def fix_round(self, text=FAIL):
        """Only the branch is broken after the sync: record the calls of _launch_build without dispatching anything."""
        st = qr.load('t1')
        review = {'step': 'review', 'outcome': 'ok', 'summary': 'ACCEPT', 'round': 1}
        st.update(grade='dev', climbed=['simple'], built_by=['claude', 'sonnet'], max_rounds=1, stages=[review])
        qr.save(st)
        head = self.synced_then_fail(text)
        self.finish('Ran 1 test in 0.1s\n\nOK\n', 0)
        calls = []

        def build(st, task, cfg, now=None, crew=None):
            calls.append(crew or tuple(st['refresh_fix_crew']))   # the builder is fixed in refresh_fix_crew; the gates still run in _launch_build
            st['step'] = 'build'
            st.pop('refreshed', None)                            # the real _launch_build clears it too: rewritten code needs a new review
            qr.save(st)
        with mock.patch.object(qr, '_launch_build', side_effect=build):
            a = self.step()
        return a, calls, head, review

    def test_passes_on_main_one_fix_round_on_same_builder(self):
        a, calls, head, review = self.fix_round()
        self.assertEqual((a['action'], calls, self.cards(), self.merges), ('retry', [('claude', 'sonnet')], [], 0))
        st = qr.load('t1')
        self.assertEqual((st['round'], st['max_rounds'], st['grade'], st['climbed'], st['refresh_fix']), (1, 1, 'dev', ['simple'], 1))
        self.assertEqual(st['blockers'], [f'BLOCKER: after syncing main {head[:12]} these tests fail on the branch but pass on main: test_mod.T.test_x'])
        self.assertEqual([s for s in st['stages'] if s['step'] == 'review'], [review])   # the earlier ACCEPT stays
        self.assertFalse(os.path.exists(os.path.join(qr.paths.WORKTREES, 'refresh-t1')))
        self.assertNotIn('refresh_tests', st)
        prompt = qr.review_prompt({'id': 't1', 'title': 'x', 'contract': {'done_when': 'DONE-WHEN-TEXT'}}, st, 'diff')
        self.assertIn(st['blockers'][0], prompt)                 # the second round looks only at this item
        self.assertEqual(prompt.count('DONE-WHEN-TEXT'), 1)      # with the contract next to it
        self.assertEqual(prompt.count('BLOCKER: after syncing main'), 1)
        st.update(step='test'); qr.save(st); self.pass_tests()   # the fix passes its tests: go to a second review, not straight to the merge
        self.assertEqual((self.step()['step'], self.merges, qr.load('t1')['stages'][0]), ('review', 0, review))

    def test_fix_round_keeps_first_review_followups_and_same_vendor_mark(self):
        st = qr.load('t1')
        fu = [{'text': 'FOLLOWUP: tidy the log line', 'files': []}]
        st.update(followups=fu, review_fallback='same-vendor')
        qr.save(st)
        self.fix_round()
        self.assertEqual(qr.load('t1')['refresh_fix_kept'], {'followups': fu, 'review_fallback': 'same-vendor'})

    def test_adopted_card_without_built_by_goes_back_to_the_conductor(self):
        st = qr.load('t1')
        st.update(source='adopted', model='sonnet')
        qr.save(st)
        self.synced_then_fail()
        self.finish('Ran 1 test in 0.1s\n\nOK\n', 0)
        calls = []
        with mock.patch.object(qr, '_launch_build', side_effect=lambda st, *a, **k: calls.append(tuple(st['refresh_fix_crew']))):
            a = self.step()
        self.assertEqual((a['action'], calls), ('retry', [('claude', 'sonnet')]))

    def pinned(self):
        st = qr.load('t1')
        st.update(step='test', refresh_fix=1, refresh_fix_crew=['claude', 'sonnet'], crew=['codex', 'gpt'], built_by=['claude', 'sonnet'])
        return st

    def test_fix_round_still_obeys_quiet_hours(self):
        st = self.pinned()
        with mock.patch.object(qr, '_outside', return_value=('quiet_window', {'until': '00:30'}, 'quiet hours')), \
                mock.patch.object(qr, 'launch', side_effect=AssertionError('must not launch')):
            a = REAL_LAUNCH_BUILD(st, {'id': 't1', 'title': 'x'}, {}, NOW)
        self.assertEqual((a['action'], st['step'], st['resume_step'], st['blocked_by']['code']), ('wait', 'build', 'build', 'quiet_window'))

    def test_fix_round_waits_for_fixed_reserve_instead_of_switching_vendor(self):
        st = self.pinned()
        with mock.patch.object(qr, '_outside', return_value=None), mock.patch.object(qr, 'model_quota', side_effect=lambda t, c, crew, *a, **k: (crew, None)), \
                mock.patch.object(qr, '_fixed_reserve_short', return_value='weekly reserve floor reached'), \
                mock.patch.object(qr, '_repick_build', side_effect=AssertionError('must not switch vendor')), \
                mock.patch.object(qr, 'launch', side_effect=AssertionError('must not launch')):
            a = REAL_LAUNCH_BUILD(st, {'id': 't1', 'title': 'x'}, {}, NOW)
        self.assertEqual((a['action'], st['waiting_quota']['vendor'], st['blocked_by']['code']), ('wait', 'claude', 'quota'))

    def test_fix_round_resumes_on_the_pinned_builder(self):
        st, cmds = self.pinned(), []
        with mock.patch.object(qr, '_outside', return_value=None), mock.patch.object(qr, 'model_quota', side_effect=lambda t, c, crew, *a, **k: (crew, None)), \
                mock.patch.object(qr, '_fixed_reserve_short', return_value=None), mock.patch.object(qr, 'build_prompt', return_value='p'), \
                mock.patch.object(qr, 'launch', side_effect=lambda st, cmd, *a, **k: cmds.append(cmd)):
            REAL_LAUNCH_BUILD(st, {'id': 't1', 'title': 'x'}, {}, NOW)      # resumed after a block: the same builder, even when no crew is given
        self.assertEqual((cmds[0][2], cmds[0][cmds[0].index('--model') + 1], st['built_by']), ('claude', 'sonnet', ['claude', 'sonnet']))

    def test_failure_inside_fix_round_parks_without_new_round_or_climb(self):
        st = qr.load('t1')
        st.update(step='build', refresh_fix=1, round=2, max_rounds=2, grade='dev', climbed=['simple'])
        a = REAL_RETRY(st, {'id': 't1', 'title': 'x'}, {}, 'build made no new commit and wrote no NEEDS_SCOPE', NOW)
        self.assertEqual(a['action'], 'park')
        self.assertTrue(a['reason'].startswith('refresh fix did not pass: build made no new commit'))
        self.assertEqual((st['round'], st['max_rounds'], st['grade'], st['climbed']), (2, 2, 'dev', ['simple']))

    def test_scope_overflow_in_fix_round_parks_without_climb(self):
        st = qr.load('t1')
        st.update(step='scope', refresh_fix=1, round=2, max_rounds=2, grade='simple', climbed=[], blockers=['BLOCKER: refresh'])
        a = REAL_CLIMB(st, {'id': 't1', 'title': 'x'}, {}, 'scope check failed: diff is 201 lines > 200', NOW, None, 'scope', files=['x.py'])
        self.assertEqual(a['action'], 'park')
        self.assertTrue(a['reason'].startswith('refresh fix did not pass: scope check failed: diff is 201'))
        self.assertEqual((st['round'], st['grade'], st['climbed'], st['blockers']), (2, 'simple', [], ['BLOCKER: refresh']))

    def test_fix_round_test_run_that_died_with_only_an_isolated_failure_does_not_pass(self):
        st = qr.load('t1')
        st.update(step='test', refresh_fix=1, pid=None, step_started=NOW, log=os.path.join(self.wt, 'fix.test.log'))
        st.pop('refreshed', None)
        qr.save(st)
        with open(st['log'], 'w') as f:
            f.write('FAIL: test_x (test_mod.T.test_x)\n')          # print only one isolated failure and no exit code
        with mock.patch.object(qr, 'quarantined', return_value={'test_mod.T.test_x'}), mock.patch.object(qr, '_own_tests', return_value=set()), \
                mock.patch.object(qr, '_alive', return_value=False), mock.patch.object(qr, '_launch_review', side_effect=AssertionError('must not review')):
            a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertTrue(a['reason'].startswith('refresh fix did not pass: tests failed (died)'))

    def test_park_drops_the_pin_so_a_board_reassign_dispatches_the_new_crew(self):
        st = self.pinned()
        qr.park(st, 'refresh fix did not pass: test_mod.T.test_x', NOW)
        self.assertNotIn('refresh_fix_crew', st)
        st.update(step='build', crew=['codex', 'gpt'])                  # reassigned to Codex on the board
        cmds = []
        with mock.patch.object(qr, '_outside', return_value=None), mock.patch.object(qr, 'model_quota', side_effect=lambda t, c, crew, *a, **k: (crew, None)), \
                mock.patch.object(qr, '_fixed_reserve_short', return_value=None), mock.patch.object(qr, 'build_prompt', return_value='p'), \
                mock.patch.object(qr, 'launch', side_effect=lambda st, cmd, *a, **k: cmds.append(cmd)):
            REAL_LAUNCH_BUILD(st, {'id': 't1', 'title': 'x'}, {}, NOW)
        self.assertEqual((cmds[0][2], st['built_by'][0]), ('codex', 'codex'))

    def test_passes_on_main_parks_as_card_caused(self):
        st = qr.load('t1')
        st.pop('built_by', None)      # no record of the builder: it cannot go back to the same one, so it parks as before
        st.pop('agent', None)
        qr.save(st)
        self.synced_then_fail()
        self.finish('Ran 1 test in 0.1s\n\nOK\n', 0)
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertTrue(a['reason'].startswith('refresh failed, caused by this card: test_mod.T.test_x'))
        self.assertEqual((self.cards(), self.merges), ([], 0))     # no card for fixing main; the stand-ins for _retry and climb would catch a climb

    def test_second_refresh_failure_parks_without_climbing(self):
        st = qr.load('t1')
        st.update(refresh_fix=1, grade='dev', climbed=['simple'])
        qr.save(st)
        self.synced_then_fail()
        self.finish('Ran 1 test in 0.1s\n\nOK\n', 0)
        a = self.step()
        self.assertEqual((a['action'], self.cards(), self.merges), ('park', [], 0))
        self.assertTrue(a['reason'].startswith('refresh fix did not pass: test_mod.T.test_x'))

    def test_tests_failing_after_fix_round_park_without_climbing(self):
        st = qr.load('t1')
        st.update(step='test', refresh_fix=1, log=os.path.join(os.path.dirname(self.backlog), 'fix.log'), pid=_util.NO_PID + 4242)
        qr.save(st)
        self.finish(FAIL, 1)
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertTrue(a['reason'].startswith('refresh fix did not pass: test_mod.T.test_x'))
        with open(qr._path('t1', ('parked',))) as f:
            parked = json.load(f)
        self.assertEqual((parked['round'], parked.get('climbed')), (1, None))

    def test_unreadable_ids_park_without_escalation(self):
        self.sync()
        n = len(self.launches)
        self.finish('Traceback: collection crashed\n', 1)
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertTrue(a['reason'].startswith('refresh failed, caused by this card: '))
        self.assertEqual((len(self.launches), self.cards(), self.merges), (n, [], 0))   # no rerun on main, no card, no merge

    def test_refused_build_commit_after_the_sync_parks_with_the_reason(self):
        """The build's commit is refused (128) before any test ran: the card names the reason, also in the one fix round after a sync."""
        self.sync()
        wt = os.path.realpath(qr._wt_path(qr.load('t1')))
        why = f"{wt} contains another git repository or an unreadable folder ('sub'): remove it or ignore it"
        for fix in ({}, {'refresh_fix': 1}):
            with self.subTest(fix=fix):
                qr.save(dict(st := qr.load('t1'), **fix))
                self.finish(f'built, no line end refused: {why}', 128)
                with mock.patch.object(qr, 'park', side_effect=lambda st, why, *a, **kw: {'action': 'park', 'reason': why, **kw}):
                    a = self.step()
                self.assertEqual((a['action'], a['reason'], a['cause']), ('park', f'work copy refused: {why}', 'guard'))
                qr.save(st)
        self.finish('fatal: another error\n', 128)
        self.assertIn('ids unreadable', self.step()['reason'])                          # not a refusal: as before

    def env_parked(self, a):
        self.assertEqual(a['action'], 'park')
        self.assertTrue(a['reason'].startswith('environment (host busy or test process lost), not this card: '))
        with open(qr._path('t1', ('parked',))) as f:
            parked = json.load(f)
        self.assertEqual((parked['round'], rescue.classify(parked)[0]), (1, 'transient'))   # rescue sees a flaky check, not this card's fault
        return parked

    def test_branch_timeout_reruns_once_then_parks_as_environment(self):
        self.sync()
        self.finish('Timed out before any failure was printed\n', 124)
        a = self.step()
        self.assertEqual((a['action'], len(self.launches), self.cards()), ('wait', 1, []))
        self.assertIn('environment', a['reason'])
        a = self.step()                                  # got a slot: run once more unchanged in the same round
        self.assertEqual(len(self.launches), 2)
        self.finish('Timed out before any failure was printed\n', 124)
        parked = self.env_parked(self.step())
        self.assertEqual(len(self.launches), 2)
        self.assertIn('post-sync branch tests (timed out) twice', parked['history'][-1]['detail'])
        self.assertNotIn('tt_wait', parked)

    def test_branch_timeout_without_ids_parks_without_rerun(self):
        self.sync()                                      # this round's environment rerun is used up: a timeout now parks at once
        st = qr.load('t1')
        st['refresh_env_retry'] = f'{st["round"]}:{git(self.repo, "rev-parse", "HEAD")}'
        qr.save(st)
        self.finish('Timed out before any failure was printed\n', 124)
        parked = self.env_parked(self.step())
        self.assertEqual((len(self.launches), self.cards()), (1, []))
        self.assertNotIn('tt_wait', parked)

    def test_branch_timeout_on_a_newer_main_gets_its_own_rerun(self):
        # Version A used its environment rerun. When the same round syncs to version B and times out again, B gets a rerun of its own.
        old = git(self.repo, 'rev-parse', 'HEAD')
        st = qr.load('t1')
        st['refresh_env_retry'] = f'{st["round"]}:{old}'
        qr.save(st)
        self.sync()
        self.finish('Timed out before any failure was printed\n', 124)
        a = self.step()
        self.assertEqual((a['action'], len(self.launches)), ('wait', 1))
        self.assertIn('re-running the tests once', a['reason'])
        self.step()
        self.assertEqual(len(self.launches), 2)
        self.finish('Timed out before any failure was printed\n', 124)
        self.env_parked(self.step())                     # only B's own second timeout parks it

    def test_branch_timeout_rerun_passing_merges(self):
        self.sync()
        self.finish('Timed out\n', 124)
        self.assertEqual(self.step()['action'], 'wait')
        self.step()
        self.finish('OK\n', 0)
        a = self.step()
        self.assertEqual(a['action'], 'advance')
        self.assertIn('merging without a new review', a['reason'])

    def test_branch_dies_after_printing_only_quarantined_failure(self):
        self.sync()
        st = qr.load('t1')
        qr.quarantine(['test_mod.T.test_x'], st, 'fix', 'flaky', NOW)
        with open(st['log'], 'w') as f:
            f.write(FAIL)
        with mock.patch.object(qr, '_alive', return_value=False):
            a = self.step()                              # the process is gone (a reboot): run once more, not counted against the card
            self.assertEqual((a['action'], len(self.launches), self.cards(), self.merges), ('wait', 1, [], 0))
            self.step()
            self.assertEqual(len(self.launches), 2)
            with open(qr.load('t1')['log'], 'w') as f:
                f.write(FAIL)
            a = self.step()
        self.env_parked(a)
        self.assertIn('without an exit code', a['reason'])
        self.assertEqual(self.merges, 0)

    def checkout_times_out(self):
        run = qr.run

        def fake(cmd, **kwargs):
            result = run(cmd, **kwargs)
            if 'worktree' in cmd and cmd[cmd.index('worktree') + 1] == 'add':
                raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])
            return result
        return mock.patch.object(qr, 'run', side_effect=fake)

    def test_main_checkout_timeout_parks_card(self):
        self.sync()
        self.finish(FAIL, 1)
        with self.checkout_times_out():
            a = self.step()                              # cannot check out main (git timed out): environment trouble, try again on the next tick
            self.assertEqual((a['action'], len(self.launches)), ('wait', 1))
            self.assertIn('environment', a['reason'])
            self.assertFalse(os.path.exists(os.path.join(qr.paths.WORKTREES, 'refresh-t1')))
            a = self.step()
        self.env_parked(a)
        self.assertIn('git worktree command timed out', a['reason'])
        self.assertEqual((len(self.launches), self.cards(), self.merges), (1, [], 0))
        self.assertFalse(os.path.exists(os.path.join(qr.paths.WORKTREES, 'refresh-t1')))

    def test_main_timeout_then_retry_checkout_timeout_is_environment(self):
        # the rerun on main times out, and then git worktree does too: not this card's fault
        self.synced_then_fail()
        self.finish(FAIL, 124)
        with self.checkout_times_out():
            a = self.step()
        self.env_parked(a)
        self.assertIn('could not check out main', a['reason'])
        self.assertEqual((len(self.launches), self.cards(), self.merges), (2, [], 0))

    def test_main_rerun_launch_failure_parks_and_cleans_up(self):
        self.sync()
        self.finish(FAIL, 1)
        with mock.patch.object(qr, 'Popen', side_effect=OSError('process limit')):
            self.assertEqual(self.step()['action'], 'wait')
            a = self.step()
        self.env_parked(a)
        self.assertIn('could not start tests on main', a['reason'])
        self.assertEqual((self.cards(), self.merges), ([], 0))
        self.assertFalse(os.path.exists(os.path.join(qr.paths.WORKTREES, 'refresh-t1')))

    def test_main_timeout_reruns_once_then_parks_as_environment(self):
        self.synced_then_fail()
        self.finish(FAIL, 124)
        a = self.step()                                  # the rerun on main timed out (busy machine): run it once more
        self.assertEqual((a['action'], len(self.launches)), ('advance', 3))
        self.assertIn('environment', a['reason'])
        self.assertIn('test_mod.T.test_x', self.launches[-1]['sh'])
        self.finish(FAIL, 124)
        a = self.step()
        self.env_parked(a)
        self.assertIn('main rerun timed out', a['reason'])
        self.assertEqual((self.cards(), self.merges), ([], 0))
        self.assertFalse(os.path.exists(self.launches[-1]['cwd']))

    def test_main_timeout_after_printing_same_failure_parks_card(self):
        head = self.synced_then_fail()                   # the environment rerun on main is used up: the next timeout parks, no card, no merge
        st = qr.load('t1')
        st['refresh_main_retry'] = head
        qr.save(st)
        self.finish(FAIL, 124)
        a = self.step()
        self.env_parked(a)
        self.assertIn('test_mod.T.test_x (main rerun timed out', a['reason'])
        self.assertEqual((len(self.launches), self.cards(), self.merges), (2, [], 0))
        self.assertFalse(os.path.exists(self.launches[-1]['cwd']))

    def test_main_rerun_process_lost_then_reproduces_opens_p0(self):
        self.synced_then_fail()
        with mock.patch.object(qr, '_alive', return_value=False):
            a = self.step()                              # no exit code: the process is gone, run once more
        self.assertEqual((a['action'], len(self.launches)), ('advance', 3))
        self.assertIn('environment', a['reason'])
        self.finish(FAIL, 1)
        a = self.step()
        self.assertEqual(a['action'], 'wait')
        self.assertIn('main needs a fix: test_mod.T.test_x', qr.load('t1')['refresh_wait'])
        self.assertEqual(len(self.cards()), 1)

    def test_main_must_reproduce_every_blocking_failure(self):
        st = qr.load('t1')
        st['refresh_fix'] = 1
        qr.save(st)
        self.synced_then_fail(FAIL + 'ERROR: test_y (test_mod.T.test_y)\n')
        self.finish(FAIL, 1)
        a = self.step()
        self.assertEqual((a['action'], self.cards()), ('park', []))
        self.assertTrue(a['reason'].startswith('refresh fix did not pass: test_mod.T.test_y'))

    def test_board_pause_and_resume_discard_main_rerun(self):
        st = qr.load('t1')
        st['max_diff'] = 80
        st['history'].append({'step': 'scope', 'event': 'scope-ok'})
        qr.save(st)
        self.synced_then_fail()
        cfg = {'wip_live': 1}
        tasks = {t['id']: t for t in self.tasks()}
        tasks['t1'].update(status='running', contract={'allowed_paths': ['b.txt']})
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': list(tasks.values())}, f)
        snap = {'quests': scheduler._quests(tasks.values()), 'steps': {'t1': 'test'}, 'running': [{'id': 't1'}]}
        move = quest_requests._Move(snap, cfg, tasks, {'t1'}, NOW, self.backlog, qr.paths.STATE)
        with mock.patch.object(qr, 'stop', return_value=True) as stop:
            ok, msg, _ = move.pause({'quest': 't1'})
        self.assertTrue(ok, msg)
        stop.assert_called_once()
        self.assertFalse(os.path.exists(self.launches[-1]['cwd']))
        ok, msg, _ = move.resume({'quest': 't1'})
        self.assertTrue(ok, msg)
        self.assertEqual(qr.load('t1')['step'], 'scope')
        task, = self.tasks()
        self.assertEqual(qr.advance(qr.load('t1'), task, cfg, {}, NOW + 1)['step'], 'test')
        self.assertEqual(self.launches[-1]['cwd'], self.wt)
        self.finish(FAIL, 1)
        with mock.patch.object(qr, '_retry', return_value={'action': 'retry'}) as retry:
            self.assertEqual(qr.advance(qr.load('t1'), task, cfg, {}, NOW + 2)['action'], 'retry')
        retry.assert_called_once()
        self.assertEqual(self.cards(), [])

    def test_resume_cleans_up_state_left_by_an_older_pause(self):
        self.synced_then_fail()
        st = qr.load('t1')
        st.update(step='parked', pid=None)
        with open(qr._path('t1', ('parked',)), 'w') as f:
            json.dump(st, f)
        os.remove(qr._path('t1'))
        rescue.resume('t1', 'scope', 'owner_request', now=NOW, cfg={'wip_live': 1}, backlog=self.backlog, locked=True)
        self.assertFalse(os.path.exists(self.launches[-1]['cwd']))
        st = qr.load('t1')
        self.assertEqual(st['step'], 'scope')
        for key in ('refreshed', 'refresh_head', 'refresh_tests', 'refresh_running'):
            self.assertNotIn(key, st)




class RefreshFixReview(unittest.TestCase):
    """The second review of a fix after a sync: a rejection waits for the owner or parks; an accept keeps the first review's follow-ups and marks."""
    setUp, git, commit, reviewed, review, card = (sw.ScopeWiden.setUp, sw.ScopeWiden.git, sw.ScopeWiden.commit,
                                                  sw.ScopeWiden.reviewed, sw.ScopeWiden.review, sw.ScopeWiden.card)
    FU = [{'text': 'FOLLOWUP: tidy the log line', 'files': []}]

    def test_second_pass_reject_on_widened_file_goes_to_park_not_an_extra_round(self):
        w = ['orchestration/avalon_cli.py']
        self.task['contract']['allowed_paths'] += w
        st = self.reviewed('BLOCKER: orchestration/avalon_cli.py still fails\nVERDICT: REJECT\n', blockers=['BLOCKER: refresh'], rnd=2,
                           refresh_fix=2, scope_widened=list(w), allowed_extra=list(w))
        with mock.patch.object(qr, '_owner_why', return_value=None):
            a = self.review(st)
        self.assertEqual(a['action'], 'park')
        self.assertIn('second review still REJECT', a['reason'])
        self.assertEqual((st['round'], st['max_rounds'], self.launches), (2, 2, []))

    def test_second_pass_accept_keeps_first_review_followups(self):
        st = self.reviewed('VERDICT: ACCEPT\n', blockers=['BLOCKER: refresh'], refresh_fix=1, followups=list(self.FU),
                           refresh_fix_kept={'followups': list(self.FU)})
        a = self.review(st)
        self.assertEqual((a['action'], st['followups']), ('advance', self.FU))

    def test_owner_merge_after_second_pass_reject_keeps_first_review_followups(self):
        blocker = {'text': 'BLOCKER: refresh test still flaky', 'files': ['tests/t.py']}
        st = self.reviewed('', blockers=['BLOCKER: refresh'], refresh_fix=1, refresh_fix_kept={'followups': list(self.FU)},
                           owner_step='owner', owner_since=NOW - 60, owner_items=[blocker], owner_question={'why': 'x'})
        qr.answer_owner('sw1', 'merge', 'arthur', 'ok')
        a = qr._step_owner(st, self.task, {}, {}, NOW)
        self.assertEqual(a['action'], 'advance')
        self.assertEqual(st['followups'], self.FU + [{'text': 'FOLLOWUP: refresh test still flaky', 'files': ['tests/t.py'], 'kind': 'blocker'}])
        self.assertEqual([qr.review_findings.deferred_blocker(f) for f in st['followups']], [False, True])   # only the owner-merged blocker opens a card

    def test_second_pass_cross_vendor_reviewer_keeps_same_vendor_mark(self):
        st = {'id': 'sw1', 'step': 'review', 'round': 1, 'history': [], 'built_by': ['claude', 'sonnet'], 'refresh_fix': 1,
              'review_fallback': 'same-vendor', 'refresh_fix_kept': {'review_fallback': 'same-vendor'}}
        with mock.patch.object(qr, 'review_chain', return_value=(['codex'], [])), mock.patch.object(qr, 'review_basis', return_value=(1, 'test')):
            who = qr._reviewer(st, {'codex': True}, self.task, {}, NOW)
        self.assertEqual((who, st['review_fallback']), (['codex'], 'same-vendor'))


class BaselineCheckout(T.Base):
    """The check after a merge needs the version before it. A git timeout there: retry once, then roll back with an environment reason."""
    def to_baseline(self, fail):
        self.built()
        self.set_state(step='merge', wt=T.WT, files=['orchestration/quest_runner.py'])
        self.step()
        self.finish('t1', 1, pc.AFTER)
        self.step()                                          # rerun on main
        self.finish('t1', 1, pc.AFTER)
        real = qr._detached_wt
        fake = lambda st, tag, rev=None: (real(st, tag, rev)[0], 'git worktree command timed out') if tag == 'baseline' and rev and fail() else real(st, tag, rev)
        self.enterContext(mock.patch.object(qr, '_detached_wt', side_effect=fake))
        return self.step()

    def test_checkout_timeout_is_environment_and_retried_once(self):
        left = [1]
        a = self.to_baseline(lambda: left and left.pop())
        self.assertEqual(a['action'], 'wait')
        self.assertIn('environment', a['reason'])
        self.assertNotIn('rolled_back', a)
        self.assertEqual(qr.load('t1')['verify_next'], 'baseline')
        n = len(self.launches)
        self.step()                                          # the second checkout works: the run on the version before the merge goes on as usual
        self.assertEqual(len(self.launches), n + 1)
        self.assertEqual(qr.load('t1')['verify_phase'], 'baseline')

    def test_checkout_timeout_twice_reverts_as_environment(self):
        self.to_baseline(lambda: True)
        a = self.step()
        self.assertTrue(a['rolled_back'])
        self.assertIn('environment', a['reason'])
        self.assertIn('not caused by this card', a['reason'])
        with open(os.path.join(qr.state_dir('parked'), 't1.json')) as f:
            parked = json.load(f)
        self.assertEqual(rescue.classify(parked)[0], 'transient')


class MergeGitTimeout(T.Base):
    """A git TimeoutExpired in the merge step must run merge --abort, record env-timeout, keep the review and the branch, and retry once."""
    FU = [{'text': 'FOLLOWUP: keep review note', 'files': ['orchestration/quest_runner.py']}]

    def _at_merge(self):
        self.built()
        self.set_state(step='merge', wt=T.WT, files=['orchestration/quest_runner.py'],
                       followups=list(self.FU), review_fallback='same-vendor')

    def _patch_merge_timeout(self, times):
        real_run = qr.run
        self.merges, self.git['log'] = 0, ''
        left, aborts = [times], []

        def fake_run(cmd, *a, **kw):
            if cmd[:3] == [qr.DISPATCH, 'wt', 'merge']:
                self.merges += 1
                if left[0] > 0:
                    left[0] -= 1
                    raise subprocess.TimeoutExpired(cmd, 300)
                self.git['log'] = '2226035\n'                   # only a merge that ran puts a merge commit on main
            if 'merge' in cmd and '--abort' in cmd:
                aborts.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, '', '')
            return real_run(cmd, *a, **kw)

        self.enterContext(mock.patch.object(qr, 'run', side_effect=fake_run))
        return aborts

    def test_merge_git_timeout_aborts_keeps_review_and_retries_once(self):
        self._at_merge()
        aborts = self._patch_merge_timeout(1)
        a = self.step()
        self.assertEqual(a['action'], 'wait')
        self.assertIn('environment', a['reason'])
        self.assertEqual(len(aborts), 1)
        st = qr.load('t1')
        self.assertEqual((st['step'], st['wt'], st['followups'], st['review_fallback']),
                         ('merge', T.WT, self.FU, 'same-vendor'))
        self.assertIn('env-timeout', [h['event'] for h in st['history']])
        self.assertEqual(self.merges, 1)
        a2 = self.step()
        self.assertEqual((a2['action'], self.merges), ('merge', 2))      # nothing was merged: the merge command runs again
        st2 = qr.load('t1')
        self.assertEqual((st2['step'], st2['followups'], st2['merge_sha']), ('verify', self.FU, '2226035'))
        self.assertNotIn('merge_env_retry', st2)

    def test_merge_git_timeout_twice_parks_as_environment_and_keeps_review(self):
        self._at_merge()
        aborts = self._patch_merge_timeout(2)
        self.assertEqual(self.step()['action'], 'wait')
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertIn('environment', a['reason'])
        self.assertEqual(len(aborts), 2)
        with open(os.path.join(qr.state_dir('parked'), 't1.json')) as f:
            parked = json.load(f)
        self.assertEqual(rescue.classify(parked)[0], 'transient')
        self.assertEqual((parked['wt'], parked['followups'], parked['review_fallback']),
                         (T.WT, self.FU, 'same-vendor'))

    def test_refresh_merge_timeout_aborts_worktree_and_keeps_review(self):
        self._at_merge()
        aborts = []
        real_git = qr._git

        def fake_git(*a, cwd=None):
            if a == ('merge', '--abort'):
                aborts.append(cwd)
                return ''
            return real_git(*a, cwd=cwd)

        with mock.patch.object(qr.outside, 'merge_main', side_effect=subprocess.TimeoutExpired('git', 60)), \
                mock.patch.object(qr, '_git', side_effect=fake_git):
            a = self.step()
        self.assertEqual(a['action'], 'wait')
        self.assertIn('environment', a['reason'])
        self.assertEqual(aborts, [qr._wt_path(qr.load('t1'))])
        st = qr.load('t1')
        self.assertEqual((st['step'], st['followups'], st['review_fallback']), ('merge', self.FU, 'same-vendor'))
        self.assertIn('env-timeout', [h['event'] for h in st['history']])


if __name__ == '__main__':
    unittest.main()
