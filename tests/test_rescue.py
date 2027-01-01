"""Rescue of parked cards (orchestration/rescue.py): a temporary state folder and a temporary git repository with a branch and main, all offline."""
import _util  # noqa: F401  replaces HOME first
import contextlib, io, json, os, subprocess, tempfile, unittest
from unittest import mock

import quest_runner, rescue, scheduler

CFG = _util.fixture_config('scheduler.json', load=True)
NOW = 1796536800                       # 14:00 in Taipei, outside quiet hours


class Rescue(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.state, self.wts, self.repo = (os.path.join(self.tmp, n) for n in ('state', 'wts', 'repo'))
        self.backlog = os.path.join(self.tmp, 'tasks.json')
        os.makedirs(os.path.join(self.state, 'quest-runs', 'parked'))
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_STATE': self.state, 'AVALON_WORKTREES': self.wts,
                                                       'AVALON_CORE': self.repo}))
        self.tasks = []
        self.git(self.tmp, 'init', '-q', '-b', 'main', self.repo)
        self.commit(self.repo, 'app.py', 'x = 1\n', NOW - 3600)

    def git(self, cwd, *args, ts=NOW):
        env = dict(os.environ, GIT_AUTHOR_DATE=f'@{ts}', GIT_COMMITTER_DATE=f'@{ts}', GIT_AUTHOR_NAME='t',
                   GIT_AUTHOR_EMAIL='t@l', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@l')
        return subprocess.run(['git', '-C', cwd, *args], check=True, capture_output=True, text=True, env=env).stdout

    def commit(self, cwd, rel, text, ts):
        with open(os.path.join(cwd, rel), 'w') as f:
            f.write(text)
        self.git(cwd, 'add', rel)
        self.git(cwd, 'commit', '-qm', rel, ts=ts)

    def park(self, qid, detail, ts=NOW - 600, wt=True, hist=(), rel='feature.py', **extra):
        if wt:
            wt = f'wt-{qid}'
            self.git(self.repo, 'worktree', 'add', '-q', '-b', f'avalon/{wt}', os.path.join(self.wts, wt), 'main')
            self.commit(os.path.join(self.wts, wt), rel, 'y = 2\n', NOW - 1800)
        st = dict({'id': qid, 'step': 'parked', 'round': 2, 'wt': wt or None, 'pid': 1, 'fail': 'x', 'repo': self.repo,
                   'crew': ['claude', 'opus'], 'climbed': ['grade'],
                   'history': [*hist, {'ts': ts, 'event': 'park', 'detail': f'parked at round 2: {detail}'}]}, **extra)
        self.write(os.path.join('quest-runs', 'parked', f'{qid}.json'), st)
        self.tasks.append({'id': qid, 'status': 'paused', 'paused_reason': detail, 'grade': 'dev'})
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': self.tasks}, f)

    def write(self, rel, data):
        with open(os.path.join(self.state, rel), 'w') as f:
            json.dump(data, f)

    def run_(self, now=NOW, cfg=CFG):
        return [(a['id'], a['action']) for a in rescue.tick(now, cfg, self.backlog) if a['action'] != 'rescue-skip']

    def active(self, qid):
        p = os.path.join(self.state, 'quest-runs', f'{qid}.json')
        return json.load(open(p)) if os.path.exists(p) else None

    def test_test_failure_waits_for_new_main_commit_then_merges_and_resumes(self):
        self.park('c1', 'ladder exhausted: test still failing after 2 round(s)')
        self.assertEqual(self.run_(), [])
        self.commit(self.repo, 'fix.py', 'ok\n', NOW - 100)
        self.assertEqual(self.run_(), [('c1', 'rescue')])
        st = self.active('c1')
        self.assertEqual((st['step'], st['round'], st['pid'], st['fail']), ('scope', 1, None, None))
        self.assertEqual(st['history'][-1]['event'], 'rescue')
        self.assertTrue(os.path.exists(os.path.join(self.wts, 'wt-c1', 'fix.py')))
        self.assertEqual(json.load(open(self.backlog))['tasks'][0]['status'], 'todo')
        acts = [json.loads(line)['action'] for line in open(os.path.join(self.state, 'scheduler-actions.jsonl'))]
        self.assertIn('rescue', acts)

    def test_transient_waits_15_minutes(self):
        self.park('t1', 'build failed: LockTimeout: lock busy')
        self.assertEqual(self.run_(), [])
        self.assertEqual(self.run_(NOW - 600 + 900), [('t1', 'rescue')])

    def test_transient_rescue_of_a_read_only_kind_restarts_its_first_step(self):
        self.park('p1', 'plan failed: LockTimeout: lock busy', wt=False, kind='plan')
        self.assertEqual(self.run_(NOW - 600 + 900), [('p1', 'rescue')])
        self.assertEqual(self.active('p1')['step'], 'plan')                 # not the build flow (no work copy for a planner)

    def test_merge_conflict_aborts_cleanly_and_stays_parked(self):
        self.park('m1', 'merge failed: conflict in app.py', rel='app.py')
        self.commit(self.repo, 'app.py', 'x = "main"\n', NOW - 100)
        self.assertEqual(self.run_(), [(('m1', 'rescue-conflict'))])
        self.assertIsNone(self.active('m1'))
        wt = os.path.join(self.wts, 'wt-m1')
        self.assertEqual(self.git(wt, 'status', '--porcelain'), '')
        self.assertEqual(self.run_(NOW + 60), [])           # not retried on the same main

    def test_tick_conflict_on_test_fail_card_records_merge_conflict_park(self):
        self.park('m2', 'test still failing after 2 round(s)', rel='app.py')
        self.commit(self.repo, 'app.py', 'x = "main"\n', NOW - 100)
        self.assertEqual(self.run_(), [('m2', 'rescue-conflict')])
        with open(os.path.join(self.state, 'quest-runs', 'parked', 'm2.json')) as f:
            h = json.load(f)['history'][-1]
        self.assertEqual((h['event'], h['cause']), ('park', 'merge_conflict'))
        self.assertEqual(rescue.classify(json.load(open(os.path.join(self.state, 'quest-runs', 'parked', 'm2.json'))))[0], 'merge')

    def test_build_timeout_park_with_quota_note_is_not_quota(self):
        self.park('bt', 'build still failing after 2 round(s): build hit the dispatch time limit (1350 s, exit 1); '
                  'ladder exhausted, and no quota to dispatch: codex (reset time: see dispatch who)', wt=False)
        st = json.load(open(os.path.join(self.state, 'quest-runs', 'parked', 'bt.json')))
        st['history'][-1]['cause'] = 'build_timeout'
        self.assertEqual(rescue.classify(st)[0], 'transient')

    def test_rescue_after_post_merge_revert_reapplies_the_change(self):
        self.park('r1', 'tests on main after merge failed (1); reverted', merge_sha='x')
        wt = os.path.join(self.wts, 'wt-r1')
        self.git(self.repo, 'merge', '--no-ff', '-qm', 'merge wt-r1', f'avalon/wt-r1')
        sha = self.git(self.repo, 'rev-parse', 'HEAD').strip()
        self.git(self.repo, 'revert', '--no-edit', '-m', '1', sha, ts=NOW - 100)
        st = json.load(open(os.path.join(self.state, 'quest-runs', 'parked', 'r1.json')))
        st['merge_sha'] = sha
        self.write(os.path.join('quest-runs', 'parked', 'r1.json'), st)
        self.assertEqual(self.run_(), [('r1', 'rescue')])
        self.assertIn('feature.py', self.git(self.repo, 'diff', '--name-only', 'main...avalon/wt-r1'))
        self.assertEqual(open(os.path.join(wt, 'feature.py')).read(), 'y = 2\n')

    def test_rescue_after_post_merge_revert_missing_is_not_rescued(self):
        self.park('r2', 'tests on main after merge failed (1); REVERT FAILED', merge_sha='deadbeef')
        self.commit(self.repo, 'fix.py', 'ok\n', NOW - 100)
        self.assertEqual(self.run_(), [('r2', 'rescue-conflict')])
        self.assertIsNone(self.active('r2'))

    def test_never_rescued_reasons(self):
        for i, d in enumerate(['scope check failed: outside allowed_paths', 'files in a locked area: policies/x',
                               'relaxed-zone change adds forbidden content', 'second review still REJECT (timeout)',
                               'paused by Arthur', 'deploy failed and was rolled back', 'read-only proposal empty']):
            self.park(f'b{i}', d, wt=False)
        acts = rescue.tick(NOW, CFG, self.backlog)
        self.assertEqual({a['action'] for a in acts}, {'rescue-skip'})
        self.assertEqual(len(acts), 7)
        self.assertEqual(rescue.tick(NOW + 60, CFG, self.backlog), [])  # the reason is recorded once

    def test_per_card_cap_and_same_reason(self):
        r = lambda ts, d: [{'ts': ts, 'event': 'park', 'detail': d}, {'ts': ts + 100, 'event': 'rescue'}]
        self.park('cap', 'LockTimeout c', hist=r(NOW - 9000, 'LockTimeout a') + r(NOW - 8000, 'LockTimeout b'), wt=False)
        self.park('same', 'LockTimeout same', hist=r(NOW - 9000, 'parked at round 1: LockTimeout same'), wt=False)
        self.assertEqual(self.run_(), [])

    def test_daily_cap_six(self):
        for i in range(7):
            self.park(f'd{i}', f'Connection reset {i}', ts=NOW - 1200 + i, wt=False)
        wide = dict(CFG, wip_live=10)                                   # enough slots: this test is only about the daily limit
        self.assertEqual([q for q, _ in self.run_(cfg=wide)], [f'd{i}' for i in range(6)])
        self.assertEqual(self.run_(NOW + 60, wide), [])
        self.assertEqual(self.run_(NOW + 86400, wide), [('d6', 'rescue')])

    def test_breaker_pauses_six_hours(self):
        for i in range(3):
            self.park(f'r{i}', 'scope check failed', ts=NOW - 100, wt=False, hist=[{'ts': NOW - 500, 'event': 'rescue'}])
        self.park('v', 'timed out', ts=NOW - 1200, wt=False)
        self.assertEqual(self.run_(), [(None, 'rescue-paused')])
        self.assertEqual(self.run_(NOW + 5 * 3600), [])
        self.assertEqual(self.run_(NOW + 6 * 3600 + 1), [('v', 'rescue')])

    def test_off_switch_and_quiet_hours(self):
        self.enterContext(mock.patch.object(scheduler, 'quiet_window', return_value=('22:30', '01:15')))
        self.park('q', 'temporarily unavailable', ts=NOW - 1200, wt=False)
        open(os.path.join(self.state, 'rescue.off'), 'w').close()
        self.assertEqual(self.run_(), [])
        os.remove(os.path.join(self.state, 'rescue.off'))
        self.assertEqual(self.run_(NOW + 9 * 3600), [])                 # 23:00 in Taipei
        self.assertEqual(self.run_(NOW + 11 * 3600 + 20 * 60), [('q', 'rescue')])

    def test_quota_waits_for_fresh_reading_then_resumes_child_and_parent(self):
        def roster(at, used):
            self.write('roster.json', {'checked_at': at, 'agents': [{'agent': 'claude', 'ready': True, 'quota': {
                'checked_at': at, 'windows': [{'name': w, 'used_pct': used, 'resets_at': at + 7200} for w in ('5h', 'week')]}}]})
        why = 'waiting for quota: claude has no quota to dispatch'
        self.park('kid', why)
        self.park('mom', f'child kid was parked: {why}', ts=NOW - 590, wt=False, children=['kid'], step='parked')
        roster(NOW - 60, 99)
        self.assertEqual(self.run_(), [])
        roster(NOW - 700, 10)                                           # the reading is older than the park
        self.assertEqual(self.run_(), [])
        self.assertEqual(json.load(open(os.path.join(self.state, 'rescue.json')))['count'], 0)
        roster(NOW - 30, 10)
        self.assertEqual(self.run_(), [('kid', 'rescue')])
        kid, mom = self.active('kid'), self.active('mom')
        self.assertEqual((kid['step'], kid['round'], kid['climbed'], kid['history'][-1]['event']), ('scope', 1, [], 'rescue'))
        self.assertEqual(mom['step'], 'children')
        self.assertEqual({t['status'] for t in json.load(open(self.backlog))['tasks']}, {'todo'})

    def test_quota_also_waits_for_the_vendor_named_in_the_park(self):
        def roster(codex_used):
            self.write('roster.json', {'checked_at': NOW - 30, 'agents': [{'agent': a, 'ready': True, 'quota': {
                'checked_at': NOW - 30, 'windows': [{'name': w, 'used_pct': u, 'resets_at': NOW + 7200} for w in ('5h', 'week')]}}
                for a, u in (('claude', 10), ('codex', codex_used))]})
        self.park('v2', 'waiting for quota: codex has no quota to dispatch (reset time: see dispatch who); '
                        'ladder otherwise exhausted: test still failing')
        roster(99)                                                      # the builder claude has quota; codex, which caused the park, has none
        self.assertEqual(self.run_(), [])
        self.assertIn('codex', rescue.evaluate(json.load(open(os.path.join(self.state, 'quest-runs', 'parked', 'v2.json'))),
                                               None, NOW, 0, {}, CFG, json.load(open(os.path.join(self.state, 'roster.json'))))['reason'])
        self.assertEqual(json.load(open(os.path.join(self.state, 'rescue.json')))['count'], 0)
        roster(10)
        self.assertEqual(self.run_(), [('v2', 'rescue')])

    def test_status_cli_and_scheduler_survives_rescue_error(self):
        self.park('s', 'LockTimeout', ts=NOW - 1200, wt=False)
        with mock.patch.object(scheduler, 'BACKLOG', self.backlog):
            out = rescue.status(NOW)
        self.assertIn('0/6', out)
        self.assertIn('s | transient | will resume: yes', out)
        err = io.StringIO()
        with mock.patch.object(scheduler, 'BACKLOG', self.backlog), mock.patch.object(scheduler, 'load_config', return_value=CFG), \
             mock.patch.object(scheduler, 'build_snapshot', return_value={'now': NOW, 'quests': [], 'running': [], 'quota_ok': {}}), \
             mock.patch.object(scheduler, 'decide', return_value={'action': 'idle', 'quest_id': None, 'reason': 'test'}), \
             mock.patch.object(scheduler, '_shadow'), \
             mock.patch.object(quest_runner, 'advance_all', return_value=[]), \
             mock.patch.object(rescue, 'tick', side_effect=RuntimeError('boom')) as rt, contextlib.redirect_stderr(err):
            self.assertIsInstance(scheduler.tick(NOW), list)
        rt.assert_called_once()
        self.assertIn('rescue failed: boom', err.getvalue())

    def quota_roster(self):
        self.write('roster.json', {'checked_at': NOW - 30, 'agents': [{'agent': a, 'ready': True, 'quota': {
            'checked_at': NOW - 30, 'windows': [{'name': w, 'used_pct': 10, 'resets_at': NOW + 7200} for w in ('5h', 'week')]}}
            for a in ('claude', 'codex')]})

    def test_auto_rescue_respects_live_slots_like_12_10(self):
        # One slot, taken by a build: a parked card whose quota is back is not moved, only rescue-wait is recorded; rescued when the slot is free
        cfg = dict(CFG, wip_live=1, p0_extra_slots=0)
        self.park('v', 'waiting for quota: codex has no quota to dispatch')
        self.tasks[-1]['priority'] = 'P0'
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': self.tasks}, f)
        self.quota_roster()
        self.write(os.path.join('quest-runs', 'busy.json'), {'id': 'busy', 'step': 'build'})
        acts = rescue.tick(NOW, cfg, self.backlog)
        self.assertEqual([(a['id'], a['action']) for a in acts], [('v', 'rescue-wait')])
        self.assertIn('rescue-wait: slots full (1/1)', acts[0]['reason'])
        self.assertIsNone(self.active('v'))
        self.assertTrue(os.path.exists(os.path.join(self.state, 'quest-runs', 'parked', 'v.json')))
        self.assertEqual(json.load(open(os.path.join(self.state, 'rescue.json')))['count'], 0)
        self.assertEqual(self.run_(NOW + 60, cfg), [])                  # recorded once for the same number of taken slots
        os.remove(os.path.join(self.state, 'quest-runs', 'busy.json'))
        self.assertEqual(self.run_(NOW + 120, cfg), [('v', 'rescue')])
        self.assertEqual(self.active('v')['step'], 'scope')

    def test_card_paused_by_a_person_is_never_auto_rescued(self):
        for who in ('avalon', 'Arthur'):
            self.park(f'p{who}', 'waiting for quota: codex has no quota to dispatch')
            self.tasks[-1]['paused_reason'] = f'paused by {who}: serialising cards'
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': self.tasks}, f)
        self.quota_roster()
        acts = rescue.tick(NOW, dict(CFG, wip_live=10), self.backlog)
        self.assertEqual({(a['action'], a['reason'][:6]) for a in acts}, {('rescue-skip', 'paused')})
        self.assertIsNone(self.active('pavalon'))
        self.assertIsNone(self.active('pArthur'))

    def test_parent_paused_by_avalon_stays_when_child_quota_returns(self):
        # A child ran out of quota, its mothership parked and was paused: when the child is rescued, the mothership keeps its pause and reason.
        why = 'waiting for quota: claude has no quota to dispatch'
        self.park('kid', why)
        self.park('mom', f'child kid was parked: {why}', ts=NOW - 590, wt=False, children=['kid'])
        self.tasks[-1]['paused_reason'] = 'paused by avalon: hold the chain'
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': self.tasks}, f)
        self.quota_roster()
        self.assertEqual(self.run_(cfg=dict(CFG, wip_live=10)), [('kid', 'rescue')])
        self.assertIsNone(self.active('mom'))
        mom = next(t for t in json.load(open(self.backlog))['tasks'] if t['id'] == 'mom')
        self.assertEqual((mom['status'], mom['paused_reason']), ('paused', 'paused by avalon: hold the chain'))

    def test_chain_unpause_waits_for_a_live_slot(self):
        self.park('n', 'chain predecessor pre parked')
        self.tasks.append({'id': 'pre', 'status': 'done'})
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': self.tasks}, f)
        self.write(os.path.join('quest-runs', 'busy.json'), {'id': 'busy', 'step': 'build'})
        acts = rescue.chain_unpause(NOW, self.backlog, cfg=dict(CFG, wip_live=1))
        self.assertEqual([(a['id'], a['action']) for a in acts], [('n', 'rescue-wait')])
        self.assertIsNone(self.active('n'))
        self.assertEqual(json.load(open(self.backlog))['tasks'][0]['status'], 'paused')
        os.remove(os.path.join(self.state, 'quest-runs', 'busy.json'))
        self.assertEqual([a['action'] for a in rescue.chain_unpause(NOW, self.backlog, cfg=dict(CFG, wip_live=1))], ['chain-unpause'])
        self.assertEqual(self.active('n')['step'], 'scope')

    def resume(self, *a, **kw):
        return rescue.resume(*a, now=NOW, cfg=dict(CFG, wip_live=1), backlog=self.backlog, actor='t', **kw)

    def test_resume_command_writes_event_and_backlog_action(self):
        self.park('m1', 'review still failing', wt=False)
        for args in (('test', 'flaky_check'), ('scope', 'nope'), ('scope', 'other')):     # the test step, an unknown code, `other` without a reason
            self.assertRaises(ValueError, self.resume, 'm1', *args)
        acts = self.resume('m1', 'scope', 'sandbox_artifact', 'report made in sandbox', fresh=True)
        self.assertEqual([(a['action'], a['step']) for a in acts], [('resume', 'scope'), ('resume-backlog', 'todo')])
        st, h = self.active('m1'), self.active('m1')['history'][-1]
        self.assertEqual((st['step'], st['round'], h['event'], h['actor'], h['cause']), ('scope', 1, 'resume', 't', 'sandbox_artifact'))
        self.assertFalse(os.path.exists(os.path.join(self.state, 'quest-runs', 'parked', 'm1.json')))
        self.assertEqual([json.loads(x)['action'] for x in open(os.path.join(self.state, 'scheduler-actions.jsonl'))], ['resume', 'resume-backlog'])
        self.assertEqual(json.load(open(self.backlog))['tasks'][0]['status'], 'todo')

    def test_resume_why_reaches_next_build_prompt_with_last_blockers(self):
        # A resume that carries instructions must show them in the build prompt, together with the blockers of the last round.
        task = {'id': 'rw', 'title': 't', 'contract': {}}
        for step in ('build', 'scope'):
            self.park('rw', 'review still failing', wt=False, fail='blocker: literal step in steps/x.py:3')
            self.resume('rw', step, 'wrong_contract', 'move this code to steps/, fix the literal step', fresh=True, force=True)
            st = self.active('rw')
            out = quest_runner.build_prompt(task, dict(st, max_diff=10))
            self.assertIn('instructions from the rescuer', out)
            self.assertIn('move this code to steps/, fix the literal step', out)
            self.assertIn('blocker: literal step in steps/x.py:3', out)              # the last round's blocker is still there
            os.remove(os.path.join(self.state, 'quest-runs', 'rw.json'))
        self.park('rw2', 'review still failing', wt=False)
        self.resume('rw2', 'merge', 'flaky_check', 'just merge', force=True)          # a step that does not build again: no instructions added
        self.assertNotIn('rescuer_why', self.active('rw2'))

    def test_resume_keeps_second_review_and_original_blockers_and_full_why(self):
        task = {'id': 'r2', 'title': 't', 'contract': {}}
        first = 'BLOCKER: keep the original timeout unit (seconds)'
        self.park('r2', f'second review still REJECT: BLOCKER: invalid mode retry still returns success | {first}', wt=False,
                  fail=f'review REJECT; fix these blockers:\n{first}', blockers=[first])
        why = 'diagnosis ' * 220 + 'FIX: return failure for an invalid mode'    # the fix is written only after the first 2,000 characters
        self.resume('r2', 'build', 'wrong_contract', why, fresh=True, force=True)
        st = self.active('r2')
        out = quest_runner.build_prompt(task, dict(st, max_diff=10))
        self.assertIn('FIX: return failure for an invalid mode', out)                # a long diagnosis is not cut off
        self.assertIn('invalid mode retry still returns success', out)              # the exact error that the second review left
        self.assertIn(first, out)
        st.update(step='parked')                                                    # resumed again before the build, this time without a why
        st['fail'] = 'hardcoded literal 30 added in steps/x.py'                     # the new error found by the scope check replaces `fail`
        self.write(os.path.join('quest-runs', 'parked', 'r2.json'), st)
        os.remove(os.path.join(self.state, 'quest-runs', 'r2.json'))
        self.resume('r2', 'scope', 'owner_request', '', fresh=True, force=True)
        st = self.active('r2')
        out = quest_runner.build_prompt(task, dict(st, max_diff=10))
        self.assertNotIn('instructions from the rescuer', out)                      # the old instructions are not used again
        self.assertNotIn('FIX: return failure', out)
        self.assertIn(first, out)                                                   # the original review blocker is still there
        self.assertIn('invalid mode retry still returns success', out)
        self.assertIn('hardcoded literal 30', out)

    def test_fresh_resume_shows_only_latest_review_open_blockers(self):
        # Reviews: first A and B, then A fixed and B open. The prompt after a resume holds only B and the rescue instructions.
        task, a, b = {'id': 'r3', 'title': 't', 'contract': {}}, 'BLOCKER: A drops the unit', 'BLOCKER: B keeps the literal step'
        self.park('r3', f'second review still REJECT: {b}', wt=False, fail=f'review REJECT; fix these blockers:\n{a}\n{b}', blockers=[a, b])
        self.resume('r3', 'build', 'wrong_contract', 'RESCUER: move the step into steps/', fresh=True, force=True)
        out = quest_runner.build_prompt(task, dict(self.active('r3'), max_diff=10))
        self.assertIn(b, out)
        self.assertIn('RESCUER: move the step into steps/', out)
        self.assertNotIn(a, out)

    def test_rescuer_instructions_cleared_when_build_finishes(self):
        st = {'id': 'rb', 'step': 'build', 'pid': 1, 'log': 'l', 'round': 1, 'rescuer_why': 'do X', 'review_blockers': 'B', 'history': [],
              'built_by': ['claude', 'opus']}
        with mock.patch.object(quest_runner, '_resume_or_wait_quota', return_value=None), \
                mock.patch.object(quest_runner, 'poll', return_value=0), mock.patch.object(quest_runner, '_tail', return_value=''), \
                mock.patch.object(quest_runner, '_retry', return_value={'action': 'retry'}) as retry:
            quest_runner._step_build(st, {'id': 'rb'}, CFG, lambda *a: True, NOW)
        retry.assert_called_once()
        self.assertNotIn('rescuer_why', st)
        self.assertNotIn('review_blockers', st)

    def test_resume_to_spawn_needs_an_approval_of_the_current_drafts(self):
        import hashlib
        self.park('pl1', 'spawn: cards no longer pass validation', wt=False, kind='plan', draft='{"cards": []}', approved_by=None)
        with self.assertRaisesRegex(RuntimeError, 'no approval'):
            self.resume('pl1', 'spawn', 'owner_request')
        self.park('pl2', 'spawn failed', wt=False, kind='plan', draft='{"cards": []}', approved_by='arthur', approved_hash='0' * 16)
        with self.assertRaisesRegex(RuntimeError, 'no approval'):
            self.resume('pl2', 'spawn', 'owner_request')                       # approval of other drafts
        self.park('pl3', 'spawn failed', wt=False, kind='plan', draft='{"cards": []}', approved_by='arthur',
                  approved_hash=hashlib.sha256(b'{"cards": []}').hexdigest()[:16])
        self.assertEqual(self.resume('pl3', 'spawn', 'owner_request', force=True)[0]['step'], 'spawn')

    def test_resume_checks_slots_and_waits_for_lock(self):
        self.park('m2', 'review still failing', wt=False)
        self.write(os.path.join('quest-runs', 'busy.json'), {'id': 'busy', 'step': 'build'})
        with self.assertRaisesRegex(RuntimeError, 'slots full'):
            self.resume('m2', 'scope', 'flaky_check')
        self.assertEqual(self.resume('m2', 'children', 'flaky_check')[0]['step'], 'children')   # a mothership step holds no slot
        os.remove(os.path.join(self.state, 'quest-runs', 'busy.json'))
        self.park('m3', 'review still failing', wt=False)
        with mock.patch.object(rescue.scheduler, 'dispatch_running', return_value=[{'id': 'dispatch:x', 'chain': None}]):
            with self.assertRaisesRegex(RuntimeError, 'slots full'):         # separate dispatch work holds a slot too
                self.resume('m3', 'scope', 'flaky_check')
            self.assertEqual(self.resume('m3', 'scope', 'owner_request', force=True)[0]['action'], 'resume')
        self.write(os.path.join('quest-runs', 'm3.json'), dict(self.active('m3'), step='build', pid=os.getpid()))
        with self.assertRaisesRegex(RuntimeError, 'still running'):          # the build is still running: sending it again does not clear the pid
            self.resume('m3', 'build', 'owner_request', force=True)
        self.assertEqual(self.active('m3')['pid'], os.getpid())
        self.park('m4', 'review still failing', wt=False)
        with open(os.path.join(self.state, 'scheduler.lock'), 'a') as lk, mock.patch.object(rescue, 'LOCK_WAIT_S', 1), \
                mock.patch.object(rescue.time, 'sleep'):
            rescue.fcntl.flock(lk, rescue.fcntl.LOCK_EX)
            with self.assertRaisesRegex(RuntimeError, 'lock busy'):           # the scheduler holds the lock (another open file)
                self.resume('m4', 'scope', 'flaky_check', force=True)
        self.assertIsNone(self.active('m4'))

    def test_resume_main_moved_merges_main_before_tests(self):
        # The test was fixed on main: a resume with main_moved must merge main into the branch before the retest, or it fails again.
        self.park('mm', 'test still failing after 2 round(s)')
        self.commit(self.repo, 'fix.py', 'fixed = 1\n', NOW - 60)
        self.assertEqual(self.resume('mm', 'scope', 'main_moved', force=True)[0]['action'], 'resume')
        br = os.path.join(self.wts, 'wt-mm')
        self.assertTrue(os.path.exists(os.path.join(br, 'fix.py')))
        self.git(self.repo, 'merge-base', '--is-ancestor', 'main', 'avalon/wt-mm')       # check=True: the branch now contains main
        self.assertEqual(self.active('mm')['step'], 'scope')

    def test_resume_main_moved_conflict_parks_with_merge_conflict(self):
        self.park('mc', 'test still failing after 2 round(s)')
        self.commit(self.repo, 'feature.py', 'y = 3\n', NOW - 60)                         # same file, other content: a conflict
        acts = self.resume('mc', 'scope', 'main_moved', force=True)
        self.assertEqual([(a['action'], a['cause']) for a in acts], [('park', 'merge_conflict')])
        self.assertIsNone(self.active('mc'))
        with open(os.path.join(self.state, 'quest-runs', 'parked', 'mc.json')) as f:
            h = json.load(f)['history'][-1]
        self.assertEqual((h['event'], h['cause']), ('park', 'merge_conflict'))
        self.assertEqual(self.git(os.path.join(self.wts, 'wt-mc'), 'status', '--porcelain'), '')     # the conflict was aborted
        self.assertEqual(json.load(open(self.backlog))['tasks'][-1]['status'], 'paused')

    def test_resume_to_review_whose_reapply_conflicts_goes_back_to_scope(self):
        # If applying again conflicts, the branch is reset and lacks this card's changes: a resume at review must not go on.
        self.park('rv', 'tests on main after merge failed (1); reverted')
        self.git(self.repo, 'merge', '--no-ff', '-qm', 'merge wt-rv', 'avalon/wt-rv', ts=NOW - 300)
        sha = self.git(self.repo, 'rev-parse', 'HEAD').strip()
        self.git(self.repo, 'revert', '--no-edit', '-m', '1', sha, ts=NOW - 200)
        self.commit(self.repo, 'feature.py', 'y = 9\n', NOW - 100)                       # main changed the same file: applying again conflicts
        p = os.path.join('quest-runs', 'parked', 'rv.json')
        self.write(p, dict(json.load(open(os.path.join(self.state, p))), merge_sha=sha))
        for step in ('review', 'verify', 'merge'):
            acts = self.resume('rv', step, 'main_moved', force=True)
            self.assertEqual((acts[0]['action'], acts[0]['step']), ('resume', 'scope'))
            st = self.active('rv')
            self.assertEqual((st['step'], st['reverted_merge'], st['reapply_sha']), ('scope', sha, None))
            self.assertIn('moved to scope', st['history'][-1]['detail'])
            os.rename(os.path.join(self.state, 'quest-runs', 'rv.json'), os.path.join(self.state, p))

    def test_resume_to_review_or_merge_refuses_empty_diff(self):
        # When the branch has no change against main, a manual resume at review or merge must be refused; an empty diff must not go on.
        self.park('em', 'review still failing')
        self.git(os.path.join(self.wts, 'wt-em'), 'reset', '--hard', 'main')
        for step in ('review', 'merge'):
            with self.assertRaisesRegex(RuntimeError, 'no changes against main'):
                self.resume('em', step, 'other', 'try again', force=True)
            self.assertIsNone(self.active('em'))

    def test_resume_to_review_or_merge_with_dropped_file_goes_back_to_scope(self):
        # When a file delivered earlier is missing from the branch diff, a manual resume at review or merge goes back to the scope step.
        self.park('dr', 'review still failing', files=['feature.py', 'dropped.py'])
        for step in ('review', 'merge'):
            acts = self.resume('dr', step, 'other', 'try again', force=True)
            self.assertEqual((acts[0]['action'], acts[0]['step']), ('resume', 'scope'))
            self.assertIn('dropped.py', self.active('dr')['history'][-1]['detail'])
            os.rename(os.path.join(self.state, 'quest-runs', 'dr.json'),
                      os.path.join(self.state, 'quest-runs', 'parked', 'dr.json'))

    def test_resume_to_review_merge_or_verify_with_an_unrecorded_file_goes_back_to_scope(self):
        self.park('ad', 'review still failing', files=['feature.py'])
        self.commit(os.path.join(self.wts, 'wt-ad'), 'extra.py', 'z = 1\n', NOW - 1700)
        for step in ('review', 'merge', 'verify'):
            self.assertEqual(self.resume('ad', step, 'other', 'try again', force=True)[0]['step'], 'scope')
            self.assertIn('extra.py', self.active('ad')['history'][-1]['detail'])
            os.rename(os.path.join(self.state, 'quest-runs', 'ad.json'),
                      os.path.join(self.state, 'quest-runs', 'parked', 'ad.json'))

    def test_resume_to_review_after_reapply_keeps_review(self):
        self.park('ok', 'review still failing', reverted_merge='abc', reapply_sha='def', files=['feature.py'])
        self.assertEqual(self.resume('ok', 'review', 'other', 'x', force=True)[0]['step'], 'review')


if __name__ == '__main__':
    unittest.main()
