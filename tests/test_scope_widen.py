"""Rebuild, park and stage records when build or review finds that the scope is too narrow. Temporary git repository, fixed clock."""
import _util  # noqa: F401  replaces HOME first
import json, os, subprocess, tempfile, unittest
from pathlib import Path
from unittest import mock

import quest_runner as qr, rescue, scheduler, tune
from steps import scope as scope_steps
from test_review_findings import _WT    # the work copy prefix in the original review text

LAUNCH_BUILD = qr._launch_build        # the real build start (kept before setUp replaces it)
NOW = 1796536800                       # a fixed "now"; other times are relative to it
WT = 'wt-5c0be001'
CONTRACT = ['orchestration/quest_runner.py', 'tests/test_scope_widen.py']


class ScopeWiden(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch('time.time', return_value=NOW))
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.repo, state = os.path.join(self.tmp, 'repo'), os.path.join(self.tmp, 'state')
        self.backlog = os.path.join(self.tmp, 'tasks.json')
        os.makedirs(os.path.join(self.repo, 'orchestration'))
        self.git('init', '-q', '-b', 'main')
        self.commit('orchestration/quest_runner.py', 'x = 1\n')
        self.git('branch', f'avalon/{WT}')
        self.task = {'id': 'sw1', 'title': 'widen test', 'note': 'n', 'status': 'running',
                     'contract': {'allowed_paths': list(CONTRACT), 'max_diff_lines': 100}}
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [dict(self.task, contract=dict(self.task['contract']))]}, f)
        self.launches = []

        def launch_build(st, task, cfg, now=None, crew=None):
            self.launches.append({'round': st['round'], 'fail': st.get('fail'), 'allowed': qr._scope_paths(st, task)})
            st['launch_head'] = self.git('rev-parse', f'avalon/{WT}').strip()
            st.update(step='build', pid=_util.NO_PID + 9999, log=None)
            qr.save(st)
        for p in (mock.patch.object(qr.paths, 'STATE', state), mock.patch.object(qr, 'BACKLOG', self.backlog),
                  mock.patch.object(qr, '_launch_build', side_effect=launch_build), mock.patch.object(qr, 'poll', return_value=0),
                  mock.patch.object(qr, '_launch_tests', side_effect=AssertionError('tests must not launch')),
                  mock.patch.object(qr, '_launch_review', side_effect=AssertionError('review must not launch'), create=True)):
            self.enterContext(p)

    def git(self, *args):
        env = dict(os.environ, GIT_AUTHOR_DATE=f'@{NOW - 600}', GIT_COMMITTER_DATE=f'@{NOW - 600}', GIT_AUTHOR_NAME='t',
                   GIT_AUTHOR_EMAIL='t@l', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@l')
        return subprocess.run(['git', '-C', self.repo, *args], check=True, capture_output=True, text=True, env=env).stdout

    def commit(self, rel, text):
        with open(os.path.join(self.repo, rel), 'w') as f:
            f.write(text)
        self.git('add', rel)
        self.git('commit', '-qm', rel)

    def built(self, output, launch_head=None):
        """The build is over: its log is written, and the state waits in build for the result."""
        log = os.path.join(self.tmp, 'build.log')
        with open(log, 'w') as f:
            f.write(output)
        st = {'id': 'sw1', 'step': 'build', 'round': 1, 'max_rounds': 2, 'max_diff': 100, 'wt': None, 'pid': _util.NO_PID + 4321, 'log': log,
              'repo': self.repo, 'history': [], 'kind': 'change', 'launch_head': launch_head, 'started': NOW - 900}
        qr.save(st)
        return st

    def step(self, st):
        return qr._step_build(st, self.task, {}, {}, NOW)

    def card(self):
        with open(self.backlog) as f:
            return json.load(f)['tasks'][0]

    def test_widen_rebuilds_same_round_with_note_and_timeline(self):
        st = self.built(f'worktree:{WT}(路徑 /tmp/x,分支 avalon/{WT})\nNEEDS_SCOPE: orchestration/rescue.py — classify the new park\n')
        a = self.step(st)
        self.assertEqual(a['action'], 'advance')
        self.assertEqual((st['step'], st['round']), ('build', 1))                 # the same round, no manual resume
        self.assertEqual(len(self.launches), 1)
        self.assertIn('orchestration/rescue.py', self.launches[0]['allowed'])
        self.assertIn('orchestration/rescue.py', st['allowed_extra'])
        card = self.card()
        self.assertEqual(card['contract']['allowed_paths'], CONTRACT + ['orchestration/rescue.py'])
        self.assertIn('scope widened: orchestration/rescue.py — classify the new park', card['note'])
        self.assertEqual([h['event'] for h in st['history']], ['scope-widen'])
        self.assertEqual(st['stages'][-1]['step'], 'scope-widen')
        self.assertIn('orchestration/rescue.py', st['stages'][-1]['summary'])

    def test_widen_keeps_previous_failure_for_rebuild(self):
        st = self.built(f'worktree:{WT}(路徑 /tmp/x,分支 avalon/{WT})\nNEEDS_SCOPE: orchestration/rescue.py — classify\n')
        st['round'], st['fail'] = 2, 'review REJECT; fix these blockers:\nBLOCKER: keep me'
        qr.save(st)
        self.assertEqual(self.step(st)['action'], 'advance')
        fail = self.launches[0]['fail']
        self.assertIn('BLOCKER: keep me', fail)                                  # the rejection stays, so the rebuild prompt says what to fix
        self.assertIn('orchestration/rescue.py', fail)
        self.assertLess(fail.index('BLOCKER: keep me'), fail.index('orchestration/rescue.py'))

    def test_protected_path_parks_at_once(self):
        st = self.built(f'worktree:{WT}(路徑 /tmp/x,分支 avalon/{WT})\nNEEDS_SCOPE: policy.json — needs a new key\n')
        a = self.step(st)
        self.assertEqual(a['action'], 'park')
        self.assertIn('needs scope: policy.json', a['reason'])
        self.assertEqual(self.launches, [])                                       # no extra round
        self.assertEqual(self.card()['status'], 'paused')
        self.assertEqual(qr.failure_cause(a['reason'])[0], 'guard')
        self.assertEqual(rescue.classify(st)[0], 'scope')

    def test_directory_or_glob_parks_never_widens(self):
        for ask in ('orchestration/', 'orchestration/*'):
            with self.subTest(ask=ask):
                self.launches.clear()
                st = self.built(f'worktree:{WT}(路徑 /tmp/x,分支 avalon/{WT})\nNEEDS_SCOPE: {ask} — need a few more files here\n')
                a = self.step(st)
                self.assertEqual(a['action'], 'park')
                self.assertIn(f'needs scope: {ask}', a['reason'])
                self.assertEqual(self.launches, [])
                self.assertNotIn(ask, self.card()['contract']['allowed_paths'])
                self.assertNotIn(ask, st.get('allowed_extra') or [])

    def test_widen_cap_parks(self):
        code = [f'orchestration/new_{i}.py' for i in range(qr.SCOPE_WIDEN_MAX + 1)]
        asks = ''.join(f'NEEDS_SCOPE: {p} — needed\n' for p in code)
        st = self.built(f'worktree:{WT}(路徑 /tmp/x,分支 avalon/{WT})\n' + asks)
        a = self.step(st)
        self.assertEqual(a['action'], 'park')
        self.assertIn(f'needs scope: {code[-1]} (widen cap {qr.SCOPE_WIDEN_MAX} reached)', a['reason'])
        for p in code:
            self.assertIn(p, a['reason'])

    def test_pinned_files_do_not_use_the_code_cap(self):
        pinned = ['tests/test_tasks_retired.py', 'tests/test_roster_text.py', 'docs/roster.md',
                  'tests/test_stale_quota.py', 'tests/test_working_now.py', 'tests/test_conductor.py', 'docs/map_lamps.md']
        asks = ''.join(f'NEEDS_SCOPE: {p} — needed\n' for p in pinned)
        st = self.built(f'worktree:{WT}(路徑 /tmp/x,分支 avalon/{WT})\n' + asks)
        a = self.step(st)
        self.assertEqual(a['action'], 'advance')
        self.assertEqual(st['allowed_extra'], pinned)
        self.assertEqual(self.card()['contract']['allowed_paths'], CONTRACT + pinned)

    def test_hub_web_avalon_tests_are_pinned(self):
        pinned = [f'hub-web/avalon/test_panel_{i}.py' for i in range(4)]
        asks = ''.join(f'NEEDS_SCOPE: {p} — needed\n' for p in pinned)
        st = self.built(f'worktree:{WT}(路徑 /tmp/x,分支 avalon/{WT})\n' + asks)
        a = self.step(st)
        self.assertEqual((a['action'], st['allowed_extra']), ('advance', pinned))

    def test_pinned_cap_is_twenty(self):
        from steps.scope import SCOPE_WIDEN_TESTS_MAX
        pinned = [f'tests/test_extra_{i}.py' for i in range(SCOPE_WIDEN_TESTS_MAX + 1)]
        asks = ''.join(f'NEEDS_SCOPE: {p} — needed\n' for p in pinned)
        st = self.built(f'worktree:{WT}(路徑 /tmp/x,分支 avalon/{WT})\n' + asks)
        a = self.step(st)
        self.assertEqual(a['action'], 'park')
        hit = f'needs scope: {pinned[SCOPE_WIDEN_TESTS_MAX]} (widen cap {SCOPE_WIDEN_TESTS_MAX} reached)'
        self.assertIn(hit, a['reason'])
        detail = next(h['detail'] for h in st['history'] if h['event'] == 'park')   # the action keeps 500 characters, the history all
        for p in pinned:
            self.assertIn(p, detail)
        self.assertEqual(self.launches, [])

    def test_one_line_adds_each_path_before_the_why(self):
        st = self.built(f'worktree:{WT}(路徑 /tmp/x,分支 avalon/{WT})\n'
                        'NEEDS_SCOPE: orchestration/scheduler.json, tests/test_x.py — both pin the text\n')
        a = self.step(st)
        self.assertEqual(a['action'], 'advance')
        self.assertEqual(st['allowed_extra'], ['orchestration/scheduler.json', 'tests/test_x.py'])

    def test_a_path_named_only_in_the_why_is_not_added(self):
        st = self.built(f'worktree:{WT}(路徑 /tmp/x,分支 avalon/{WT})\n'
                        'NEEDS_SCOPE: orchestration/a.py, tests/test_x.py is the one that pins it\n')
        a = self.step(st)
        self.assertEqual(a['action'], 'advance')
        self.assertEqual(st['allowed_extra'], ['orchestration/a.py'])
        self.assertNotIn('tests/test_x.py', self.card()['contract']['allowed_paths'])

    def test_widening_recomputes_tests_that_name_the_new_file(self):
        os.makedirs(os.path.join(self.repo, 'tests'), exist_ok=True)
        self.commit('tests/test_pin_json.py', 'TARGET = "orchestration/scheduler.json"\n')
        self.commit('orchestration/scheduler.json', '{}\n')
        self.task['contract'].update(related_tests=['tests/test_old.py'], related_for=list(CONTRACT))
        st = self.built(f'worktree:{WT}(路徑 /tmp/x,分支 avalon/{WT})\n'
                        'NEEDS_SCOPE: orchestration/scheduler.json — the text lives there\n')
        a = self.step(st)
        self.assertEqual(a['action'], 'advance')
        prompt = qr.build_prompt(self.task, st)
        self.assertIn('test_pin_json.py', prompt)
        self.assertNotIn('test_old.py', prompt)

    def test_unchanged_branch_retries_without_tests_or_review(self):
        st = self.built(f'worktree:{WT}(路徑 /tmp/x,分支 avalon/{WT})\ndone\n')
        a = self.step(st)
        self.assertEqual(a['action'], 'retry')
        self.assertEqual((st['step'], st['round']), ('build', 2))
        self.assertIn('no new commit', self.launches[0]['fail'])

    def test_new_commit_goes_on_to_scope(self):
        head = self.git('rev-parse', f'avalon/{WT}').strip()
        self.git('checkout', '-q', f'avalon/{WT}')
        self.commit('orchestration/quest_runner.py', 'x = 2\n')
        st = self.built(f'worktree:{WT}(路徑 /tmp/x,分支 avalon/{WT})\ndone\n', launch_head=head)
        a = self.step(st)
        self.assertEqual((a['action'], st['step']), ('advance', 'scope'))
        self.assertEqual(self.launches, [])

    def test_rescue_never_resumes_needs_scope(self):
        st = {'history': [{'ts': NOW - 60, 'event': 'park', 'detail': 'parked at round 1: needs scope: policy.json (protected)'}]}
        self.assertEqual(rescue.classify(st)[0], 'scope')

    def reviewed(self, text, blockers=None, rnd=1, **extra):
        """Write the review log, so that advance collects the result as in a real run."""
        for rel in ('orchestration/avalon_cli.py', 'orchestration/rescue.py', 'orchestration/README.md', 'policies/x.md', 'README.md', '.gitignore'):
            path = Path(self.repo, rel)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        log = os.path.join(self.tmp, 'review.log')
        with open(log, 'w') as f:
            f.write(text)
        st = {'id': 'sw1', 'step': 'review', 'round': rnd, 'max_rounds': 2, 'max_diff': 100, 'wt': WT, 'pid': _util.NO_PID + 4321, 'log': log,
              'repo': self.repo, 'wt_path': os.path.join(self.tmp, 'worktrees', WT), 'history': [], 'kind': 'change', 'started': NOW - 900,
              'reviewed_by': 'codex', 'review_actor': 'codex gpt', **({'blockers': blockers} if blockers else {}), **extra}
        qr.save(st)
        return st

    def review(self, st):
        return qr.advance(st, self.task, {}, {}, NOW)

    def test_review_citing_repo_file_widens_before_round_2(self):
        build = {'step': 'build', 'actor': 'claude sonnet', 'ended': NOW - 60}
        st = self.reviewed('BLOCKER: orchestration/avalon_cli.py:12 lacks the new flag\nBLOCKER: also see orchestration/ghost.py\nVERDICT: REJECT\n',
                           stages=[build])
        a = self.review(st)
        self.assertEqual((a['action'], st['round']), ('retry', 2))
        self.assertIn('orchestration/avalon_cli.py', self.launches[0]['allowed'])
        self.assertEqual(st['allowed_extra'], ['orchestration/avalon_cli.py'])
        self.assertNotIn('orchestration/ghost.py', self.launches[0]['allowed'])       # a file missing from the main repository does not count
        self.assertIn('orchestration/avalon_cli.py', self.card()['contract']['allowed_paths'])
        self.assertIn('scope widened: orchestration/avalon_cli.py', self.card()['note'])
        review, widen = st['stages'][1:]
        self.assertEqual((review['step'], review['outcome'], review['round']), ('review', 'reject', 1))
        self.assertEqual((widen['step'], widen['outcome']), ('scope-widen', 'ok'))
        self.assertEqual(tune._stage_reviews(st), [({'provider': 'claude', 'model': 'sonnet'}, False, NOW)])
        fail = self.launches[0]['fail']
        self.assertIn('lacks the new flag', fail)
        self.assertIn('範圍已放寬,加入:orchestration/avalon_cli.py', fail)

    def behind_main(self, main_text='fixed\n', branch_text='mine\n'):
        """The branch forked before main's fix of that test."""
        wt = os.path.join(self.tmp, 'worktrees', WT)
        self.git('worktree', 'add', '-q', wt, f'avalon/{WT}')
        with open(os.path.join(wt, 'orchestration', 'engine.txt'), 'w') as f:
            f.write(branch_text)
        self.git('-C', wt, 'add', '-A')                                    # fixed time (self.git sets the date)
        self.git('-C', wt, 'commit', '-qm', 'card')
        self.commit('orchestration/engine.txt', main_text)
        return wt

    TEST_REJECT = 'BLOCKER: tests/test_engine_files.py fails: the new module is not on the engine whitelist\nVERDICT: REJECT\n'

    def test_reject_naming_test_on_stale_branch_syncs_main_without_a_round(self):
        wt = self.behind_main(branch_text='fixed\n')
        st = self.reviewed(self.TEST_REJECT, stages=[{'step': 'build', 'actor': 'claude sonnet', 'ended': NOW - 60}])
        a = self.review(st)
        review, sync = st['stages'][1:]                                    # the review is recorded as rejected; cpu_wait does not make it a pass
        self.assertEqual((review['step'], review['outcome'], sync['step'], sync['commits']), ('review', 'reject', 'refresh', '1'))
        self.assertEqual(tune._stage_reviews(st), [({'provider': 'claude', 'model': 'sonnet'}, False, NOW)])
        self.assertEqual((a['action'], st['step'], st['round'], st['pid']), ('refresh', 'test', 1, None))
        self.assertIsNotNone(st['cpu_wait'])                               # the test step runs again when it has a slot, then comes a new review
        self.assertEqual((self.launches, st.get('blockers')), ([], None))  # no second round started and no blocker recorded
        self.assertIn('synced main before round 2 (1 commits)', [h for h in st['history'] if h['event'] == 'sync-main'][-1]['detail'])
        self.git('-C', wt, 'merge-base', '--is-ancestor', 'main', 'HEAD')    # main is merged into the work copy
        # still rejected after the retest: no second sync, a normal round 2
        st.update(step='review', pid=_util.NO_PID + 4321)
        self.commit('orchestration/more.txt', 'x\n')
        a = self.review(st)
        self.assertEqual((a['action'], st['round'], len(self.launches)), ('retry', 2, 1))

    def test_reject_naming_test_with_conflict_parks(self):
        self.behind_main()
        st = self.reviewed(self.TEST_REJECT)
        a = self.review(st)
        self.assertEqual((a['action'], st['step']), ('park', 'parked'))
        self.assertIn('before round 2 conflicts in orchestration/engine.txt', a['reason'])

    def test_reject_without_test_or_not_behind_goes_to_round_2(self):
        st = self.reviewed(self.TEST_REJECT)                               # not behind main: a normal round 2
        self.assertEqual((self.review(st)['action'], st['round']), ('retry', 2))
        self.launches.clear()
        self.behind_main(branch_text='fixed\n')
        st = self.reviewed('BLOCKER: the flag is ignored\nVERDICT: REJECT\n')   # no test named: no sync
        self.assertEqual((self.review(st)['action'], st['round']), ('retry', 2))

    def refused_twice(self, text, path, rnd=1):
        """Round 1 goes on with the file closed; the same rejection in the next round is returned to the caller.
        Tests named parks_at_once keep their old names: at once now means in that second round, before a third build."""
        a = self.review(st := self.reviewed(text, rnd=rnd))
        self.assertEqual((a['action'], st['round'], len(self.launches)), ('retry', rnd + 1, 1))
        self.assertNotIn(path, self.launches.pop()['allowed'])
        self.assertIn(f'stay closed, do not change them: {path}', st['fail'])
        st.update(step='review', pid=_util.NO_PID + 4321, log=os.path.join(self.tmp, 'review.log'))
        return st, self.review(st)

    def test_review_citing_protected_or_other_region_parks_at_once(self):
        st, a = self.refused_twice('BLOCKER: policies/x.md must change too\nVERDICT: REJECT\n', 'policies/x.md')
        self.assertEqual(a['action'], 'park')
        self.assertIn('needs scope: policies/x.md', a['reason'])
        self.assertEqual(self.launches, [])                                       # does not spend a third round
        self.assertEqual(rescue.classify(st)[0], 'scope')

    def test_review_citing_dotfile_parks_at_once(self):
        self.task['contract']['allowed_paths'] = ['orchestration/quest_runner.py']
        st, a = self.refused_twice('BLOCKER: .gitignore:9 must change too\nVERDICT: REJECT\n', '.gitignore')
        self.assertEqual((a['action'], a['reason']), ('park', 'needs scope: .gitignore (other_region)'))
        self.assertEqual(self.launches, [])

    def test_explicit_relative_citation_of_file_without_extension(self):
        Path(self.repo, 'Makefile').touch()
        st, a = self.refused_twice('BLOCKER: check ./Makefile:9\nVERDICT: REJECT\n', 'Makefile')
        self.assertEqual((a['action'], a['reason']), ('park', 'needs scope: Makefile (other_region)'))
        self.assertEqual(self.launches, [])

    def test_second_review_citing_protected_file_parks_before_owner_question(self):
        st = self.reviewed('BLOCKER: policies/x.md must change too (could be a follow-up)\nVERDICT: REJECT\n',
                           blockers=['BLOCKER: old'], rnd=2, closed_only=1)
        a = self.review(st)
        self.assertEqual((a['action'], a['reason']), ('park', 'needs scope: policies/x.md (protected)'))
        self.assertNotIn('owner_question', st)
        self.assertEqual(self.launches, [])

    def test_second_review_only_on_widened_path_gets_one_more_round(self):
        st = self.reviewed('BLOCKER: orchestration/avalon_cli.py still lacks the flag\nVERDICT: REJECT\n', blockers=['BLOCKER: old'], rnd=2)
        a = self.review(st)
        self.assertEqual((a['action'], st['round'], st['max_rounds']), ('retry', 3, 3))
        self.assertNotIn('second review still REJECT', str(a))
        self.assertIn('orchestration/avalon_cli.py', self.launches[0]['allowed'])

    def test_second_review_in_scope_still_parks(self):
        st = self.reviewed('BLOCKER: orchestration/quest_runner.py still wrong\nVERDICT: REJECT\n', blockers=['BLOCKER: old'], rnd=2)
        with mock.patch.object(qr, '_owner_why', return_value=None):
            a = self.review(st)
        self.assertEqual(a['action'], 'park')
        self.assertIn('second review still REJECT', a['reason'])

    def parked_second(self, st):
        with mock.patch.object(qr, '_owner_why', return_value=None):
            a = self.review(st)
        self.assertEqual(a['action'], 'park')
        self.assertIn('second review still REJECT', a['reason'])
        self.assertEqual(self.launches, [])

    def test_dot_slash_citation_of_allowed_file_is_in_scope(self):
        self.task['contract']['allowed_paths'].append('README.md')
        st = self.reviewed('BLOCKER: ./README.md:12 has a typo\nVERDICT: REJECT\n')
        a = self.review(st)
        self.assertEqual((a['action'], st['round']), ('retry', 2))
        self.assertNotIn('scope_widened', st)

    def test_markdown_link_widens_target_when_label_is_also_a_repo_file(self):
        target = os.path.join(self.tmp, 'worktrees', WT, 'orchestration', 'README.md')
        st = self.reviewed(f'BLOCKER: flag missing [README.md]({target}:12)\nVERDICT: REJECT\n')
        a = self.review(st)
        self.assertEqual(a['action'], 'retry')
        self.assertEqual(self.launches[0]['allowed'], CONTRACT + ['orchestration/README.md'])
        self.assertEqual(self.card()['contract']['allowed_paths'], CONTRACT + ['orchestration/README.md'])

    def test_markdown_link_to_worktree_only_file_ignores_matching_label(self):
        target = Path(self.tmp, 'worktrees', WT, 'orchestration', 'ghost.py')
        target.parent.mkdir(parents=True)
        target.touch()
        st = self.reviewed(f'BLOCKER: check [README.md]({target}:12)\nVERDICT: REJECT\n')
        a = self.review(st)
        self.assertEqual((a['action'], st['round']), ('retry', 2))
        self.assertEqual(self.launches[0]['allowed'], CONTRACT)

    def test_second_review_on_path_widened_in_round_1_gets_one_more_round(self):
        w = ['orchestration/avalon_cli.py']
        self.task['contract']['allowed_paths'] += w
        st = self.reviewed('BLOCKER: orchestration/avalon_cli.py still lacks the flag\nVERDICT: REJECT\n', blockers=['BLOCKER: old'], rnd=2,
                           scope_widened=list(w), allowed_extra=list(w))
        a = self.review(st)
        self.assertEqual((a['action'], st['round'], st['max_rounds']), ('retry', 3, 3))
        self.assertIn('範圍已含:orchestration/avalon_cli.py', self.launches[0]['fail'])

    def test_second_review_naming_in_scope_and_widened_file_parks(self):
        st = self.reviewed('BLOCKER: orchestration/quest_runner.py and orchestration/avalon_cli.py are both wrong\nVERDICT: REJECT\n',
                           blockers=['BLOCKER: old'], rnd=2)
        self.parked_second(st)

    def test_extra_round_is_given_only_once(self):
        w = ['orchestration/avalon_cli.py']
        self.task['contract']['allowed_paths'] += w
        st = self.reviewed('BLOCKER: orchestration/rescue.py has the same bug\nVERDICT: REJECT\n', blockers=['BLOCKER: old'], rnd=3,
                           max_rounds=3, scope_widened=list(w), allowed_extra=list(w), widen_round=True)
        self.parked_second(st)
        self.assertEqual(st['max_rounds'], 3)

    def test_api_card_citing_api_never_path_parks_at_once(self):
        self.task.update(source='api', contract={'allowed_paths': ['orchestration/avalon_cli.py'], 'max_diff_lines': 100})
        st, a = self.refused_twice('BLOCKER: orchestration/quest_runner.py must change too\nVERDICT: REJECT\n', 'orchestration/quest_runner.py')
        self.assertEqual(a['action'], 'park')
        self.assertIn('needs scope: orchestration/quest_runner.py (api never allows)', a['reason'])
        self.assertEqual(self.launches, [])
        self.assertNotIn('orchestration/quest_runner.py', self.task['contract']['allowed_paths'])

    def fa433c73(self, text):
        """A contract that changes only tests and documents; the work copy prefix in the review text is replaced by this test's."""
        self.task['contract']['allowed_paths'] = ['tests/test_scope_widen.py', 'docs/manual-resume.md']
        for rel in ('tests/test_scope_widen.py', 'orchestration/steps/review.py', 'hub-web/quest.html'):
            Path(self.repo, rel).parent.mkdir(parents=True, exist_ok=True)
            Path(self.repo, rel).touch()
        return self.reviewed(text.replace(_WT + 'wt-7713a61a', os.path.join(self.tmp, 'worktrees', WT)))

    def evidence_only(self, text):
        st = self.fa433c73(text)
        a = self.review(st)
        self.assertEqual((a['action'], st['round']), ('retry', 2))
        self.assertNotIn('scope_widened', st)
        self.assertEqual(self.launches[0]['allowed'], ['tests/test_scope_widen.py', 'docs/manual-resume.md'])

    def test_fa433c73_0244_review_neither_widens_nor_parks(self):     # 12-13 02:44 UTC
        from test_review_findings import FA433_R2
        self.evidence_only(FA433_R2)

    def test_fa433c73_0301_evidence_link_neither_widens_nor_parks(self):   # 12-13 03:01 UTC
        from test_review_findings import FA433_R3
        self.evidence_only(FA433_R3 + '\nVERDICT: REJECT\n')

    def test_fa433c73_named_change_out_of_scope_still_parks(self):
        st = self.fa433c73('BLOCKER: tests/test_scope_widen.py:273 fails; hub-web/quest.html:88 must change too\nVERDICT: REJECT\n')
        a = self.review(st)
        self.assertEqual((a['action'], st['round']), ('retry', 2))
        self.assertNotIn('hub-web/quest.html', self.launches[0]['allowed'])
        self.assertIn('stay closed, do not change them: hub-web/quest.html', self.launches[0]['fail'])
        self.launches.clear()                                                     # named alone in two rounds in a row: parks
        st, a = self.refused_twice('BLOCKER: hub-web/quest.html:88 must change too\nVERDICT: REJECT\n', 'hub-web/quest.html')
        self.assertEqual((a['action'], a['reason']), ('park', 'needs scope: hub-web/quest.html (other_region)'))
        self.assertEqual(self.launches, [])

    def test_25f510ca_first_review_line7_widens_to_engine_files(self):   # line 7 of the first review: the fix belongs outside the scope
        from test_review_findings import F25F_L7, F25F_ALLOWED
        self.task['contract']['allowed_paths'] = list(F25F_ALLOWED)
        for rel in ('orchestration/quest_runner.py', 'orchestration/scheduler.py', 'orchestration/engine-files.json'):
            Path(self.repo, rel).parent.mkdir(parents=True, exist_ok=True)
            Path(self.repo, rel).touch()
        st = self.reviewed(F25F_L7 + '\nVERDICT: REJECT\n')
        a = self.review(st)
        self.assertEqual((a['action'], st['round']), ('retry', 2))
        self.assertEqual(st['scope_widened'], ['orchestration/engine-files.json'])
        self.assertNotIn('orchestration/scheduler.py', self.launches[0]['allowed'])

    def test_b62bba0b_out_of_scope_only_link_still_widens(self):
        from test_review_findings import B62BB_R1
        Path(self.repo, 'hub-web').mkdir()
        Path(self.repo, 'hub-web', 'quest.html').touch()
        st = self.reviewed(B62BB_R1.replace(_WT + 'wt-291e9933', os.path.join(self.tmp, 'worktrees', WT)) + '\nVERDICT: REJECT\n')
        a = self.review(st)
        self.assertEqual(a['action'], 'retry')
        self.assertEqual(st['scope_widened'], ['hub-web/quest.html'])


    # ---- after widening, check the running cards again: 8d9287a0 is widened to hub-web/quest.html while 6f93d2b8 runs ----
    PAGE, MINE, OTHER = 'hub-web/quest.html', '8d9287a0', '6f93d2b8'

    def board_cards(self, *cards):
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [{'id': i, 'note': 'n', 'status': status, 'contract': {'allowed_paths': list(paths)}}
                                 for i, paths, status in cards]}, f)

    def widened(self, qid=MINE, by=None, **extra):
        st = {'id': qid, 'step': 'review', 'round': 2, 'max_rounds': 2, 'history': [], 'pid': _util.NO_PID + 4321, 'log': 'old.log', 'wt': None,
              'scope_widened': [self.PAGE], 'widen_check': True, **({'widen_hold': {'by': by}} if by else {}), **extra}
        qr.save(st)
        return st

    def real_launch(self):
        """The real _launch_build with only the outgoing dispatch replaced; returns the ids that were sent."""
        started = []
        for p in (mock.patch.object(qr, '_launch_build', LAUNCH_BUILD),
                  mock.patch.object(qr, 'launch', side_effect=lambda st, *a, **k: (started.append(st['id']), st.update(pid=_util.NO_PID + 55))),
                  mock.patch.object(qr, 'model_quota', return_value=(['claude', 'sonnet'], None)),
                  mock.patch.object(qr, '_fixed_reserve_short', return_value=None), mock.patch.object(qr, 'build_prompt', return_value='p'),
                  mock.patch.object(qr, '_outside', return_value=None), mock.patch.object(qr.test_select, 'prepare')):
            self.enterContext(p)
        return started

    def test_widened_path_held_by_running_card_waits_then_builds(self):
        """The wait is recorded once and nothing is dispatched. The build starts when 6f93d2b8 has stopped, and the timeline entry closes."""
        self.board_cards((self.MINE, CONTRACT + [self.PAGE], 'running'), (self.OTHER, [self.PAGE], 'running'))
        qr.save({'id': self.OTHER, 'step': 'build', 'round': 1, 'history': [], 'pid': _util.NO_PID + 777})
        task, started = {'id': self.MINE, 'contract': {'allowed_paths': CONTRACT + [self.PAGE]}}, self.real_launch()
        st = self.widened()
        a = qr._launch_build(st, task, {'soft_overlap': ['docs/*.md']}, NOW)          # the rebuild after the review widened the scope
        line = f'scope widened onto {self.PAGE} held by {self.OTHER}'
        self.assertEqual((a['action'], st['step'], st['pid'], started), ('wait', 'build', None, []))
        self.assertIn(line, a['reason'])
        self.assertEqual(st['blocked_by']['code'], 'scope_held')                       # no slot while waiting for the holder (as with quota)
        self.assertEqual(st['blocked_by']['params'], {'holder': self.OTHER, 'path': self.PAGE})
        self.assertEqual(scheduler.slot_step(st), scheduler.resume.BLOCKED_STEP)
        self.assertEqual(scheduler.live_occupants([], {st['id']: scheduler.slot_step(st)}, {}), {})
        for t in (NOW + 30, NOW + 60):                                                  # later ticks: check again, still waiting, not recorded twice
            a = qr._step_build(st, task, {}, {}, t)
            self.assertEqual((a['action'], started), ('wait', []))
        self.assertEqual([h['detail'] for h in st['history'] if h['event'] == 'widen-hold'], [line])
        self.assertEqual(self.card()['note'].count(line), 1)
        wait = [s for s in st['stages'] if s['step'] == 'widen-wait']
        self.assertEqual([(s['summary'], s['outcome']) for s in wait], [(line, 'wait')])
        os.remove(qr._path(self.OTHER))                                                 # 6f93d2b8 is no longer running (state file moved away)
        self.board_cards((self.MINE, CONTRACT + [self.PAGE], 'running'), (self.OTHER, [self.PAGE], 'done'))
        a = qr._step_build(st, task, {}, {}, NOW + 120)
        self.assertEqual((a['action'], started, st['pid']), ('advance', [self.MINE], _util.NO_PID + 55))
        self.assertEqual((wait[0]['outcome'], wait[0]['seconds']), ('ok', 120))
        self.assertNotIn('widen_check', st)
        self.assertNotIn('widen_hold', st)
        self.assertNotIn('blocked_by', st)
        self.assertEqual(scheduler.slot_step(st), 'build')

    def test_widen_wait_released_waits_for_a_free_slot(self):
        """After the holder lets go: with no free slot it keeps waiting (and holds none); with a free slot it returns to build."""
        self.board_cards((self.MINE, CONTRACT + [self.PAGE], 'running'), (self.OTHER, [self.PAGE], 'running'))
        qr.save({'id': self.OTHER, 'step': 'build', 'round': 1, 'history': [], 'pid': _util.NO_PID + 777})
        task, started = {'id': self.MINE, 'contract': {'allowed_paths': CONTRACT + [self.PAGE]}}, self.real_launch()
        st = self.widened()
        self.assertEqual(qr._launch_build(st, task, {}, NOW)['action'], 'wait')
        os.remove(qr._path(self.OTHER))
        self.board_cards((self.MINE, CONTRACT + [self.PAGE], 'running'), (self.OTHER, [self.PAGE], 'done'))
        room = [False]
        with mock.patch.object(qr, 'ROOM', lambda _st: room[0]):
            a = qr._step_build(st, task, {}, {}, NOW + 60)
            self.assertEqual((a['action'], started, st['blocked_by']['code']), ('wait', [], 'scope_held'))
            self.assertIn('waiting for a free slot', a['reason'])
            room[0] = True
            a = qr._step_build(st, task, {}, {}, NOW + 120)
        self.assertEqual((a['action'], started, st['step']), ('advance', [self.MINE], 'build'))
        self.assertNotIn('blocked_by', st)

    def test_widen_wait_moved_by_rescue_does_not_touch_running_tests(self):
        """A manual resume to scope clears the waiting mark. An old mark left after the tests started must not clear pid or log."""
        self.board_cards((self.MINE, CONTRACT + [self.PAGE], 'running'), (self.OTHER, [self.PAGE], 'running'))
        qr.save({'id': self.OTHER, 'step': 'build', 'round': 1, 'history': [], 'pid': _util.NO_PID + 777})
        task, started = {'id': self.MINE, 'contract': {'allowed_paths': CONTRACT + [self.PAGE]}}, self.real_launch()
        st = self.widened()
        self.assertEqual(qr._launch_build(st, task, {}, NOW)['action'], 'wait')
        stale = dict(st['blocked_by'])
        rescue._move_back(st, 'scope', 'owner_request', NOW + 30, event='resume')
        self.assertNotIn('blocked_by', st)
        self.assertNotIn('resume_step', st)
        self.assertEqual(st['history'][-1]['event'], 'resume')
        self.assertTrue(st.get('widen_check'))                                          # still checked again before the next build
        st.update(step='test', pid=_util.NO_PID + 4242, log='/tmp/t.log', blocked_by=stale, resume_step='build')   # a mark left by an older version
        self.assertIsNone(qr._resume_or_wait_quota(st, {}, NOW + 60, None, {}))
        self.assertEqual((st['step'], st['pid'], st['log'], started), ('test', _util.NO_PID + 4242, '/tmp/t.log', []))
        self.assertNotIn('blocked_by', st)
        self.assertNotIn('resume_step', st)

    def test_widened_path_soft_ignored_or_free_builds_at_once(self):
        self.board_cards(('other1', ['docs/a.md', 'hub-web/x.html', 'hub-web/z.html'], 'running'))
        qr.save({'id': 'other1', 'step': 'test', 'round': 1, 'history': []})
        st = {'id': 'sw1', 'step': 'build', 'round': 1, 'history': [], 'widen_check': True,
              'scope_widened': ['docs/a.md', 'hub-web/y.html', 'hub-web/z.html']}
        self.assertIsNone(qr._widen_held(st, self.task, {'soft_overlap': ['docs/*.md'], 'overlap_ignore': ['hub-web/z.html']}, NOW))
        self.assertEqual((st['history'], st.get('stages')), ([], None))
        self.assertNotIn('widen_check', st)

    def test_no_widen_no_check(self):
        self.board_cards(('other1', ['orchestration/quest_runner.py'], 'running'))
        qr.save({'id': 'other1', 'step': 'build', 'round': 1, 'history': []})
        self.assertIsNone(qr._widen_held({'id': 'sw1', 'step': 'build', 'round': 1, 'history': []}, self.task, {}, NOW))

    def test_dispatch_held_card_without_quest_state_is_checked(self):
        """Cards without a state file run when the work list or dispatch-active says so; compare with `allowed` on the card."""
        for status, dispatched in (('running', []), ('todo', [{'id': self.OTHER, 'chain': None}])):
            with self.subTest(status=status), mock.patch.object(scheduler, 'dispatch_running', return_value=dispatched):
                self.board_cards((self.MINE, CONTRACT, 'running'), (self.OTHER, [self.PAGE], status))
                a = qr._widen_held(self.widened(), self.task, {}, NOW)
                self.assertEqual(a['action'], 'wait')
                self.assertIn(f'held by {self.OTHER}', a['reason'])

    def test_holder_committed_files_count_before_its_build_finishes(self):
        """The holder's first build still runs (no wt recorded): find its work copy through the log; its committed files count as held."""
        wt = 'wt-0000beef'
        self.git('checkout', '-q', '-b', f'avalon/{wt}', 'main')
        os.makedirs(os.path.join(self.repo, 'hub-web'))
        self.commit(self.PAGE, '<p>x</p>\n')
        self.git('checkout', '-q', 'main')
        log = os.path.join(self.tmp, 'other.log')
        with open(log, 'w') as f:
            f.write(f'worktree:{wt}(路徑 /tmp/y,分支 avalon/{wt})\n')
        self.board_cards((self.MINE, CONTRACT, 'running'), (self.OTHER, ['hub-web/other.html'], 'running'))
        qr.save({'id': self.OTHER, 'step': 'build', 'round': 1, 'history': [], 'pid': _util.NO_PID + 777, 'wt': None, 'log': log, 'repo': self.repo})
        a = qr._widen_held(self.widened(), self.task, {}, NOW)
        self.assertEqual(a['action'], 'wait')
        self.assertIn(f'onto {self.PAGE} held by {self.OTHER}', a['reason'])

    def test_two_cards_widened_onto_each_other_do_not_deadlock(self):
        """Two cards wait for each other: the one with the smaller id builds first, whoever checks first; the other waits until it is gone."""
        self.board_cards((self.OTHER, [self.PAGE], 'running'), (self.MINE, ['hub-web/tasks.html'], 'running'))
        small = self.widened(self.OTHER, scope_widened=['hub-web/tasks.html'])     # 6f93d2b8 < 8d9287a0
        big = self.widened(self.MINE)
        a = qr._widen_held(big, self.task, {}, NOW)                                  # the larger id checks first: it waits for the smaller
        self.assertEqual((a['action'], big['widen_hold']['by']), ('wait', self.OTHER))
        self.assertIsNone(qr._widen_held(small, self.task, {}, NOW))                  # the smaller sees the deadlock and builds first
        qr.save(small)
        a = qr._widen_held(big, self.task, {}, NOW + 60)                             # the larger still waits while the smaller runs
        self.assertEqual(a['action'], 'wait')
        self.assertEqual(len([h for h in big['history'] if h['event'] == 'widen-hold']), 1)

    def test_three_card_ring_lets_only_the_smallest_go(self):
        ids = ['aaaa0001', 'bbbb0002', 'cccc0003']
        files = {i: f'hub-web/{i}.html' for i in ids}
        self.board_cards(*[(i, [files[i]], 'running') for i in ids])
        for i, j in zip(ids, ids[1:] + ids[:1]):                                      # a waits for b, b for c, c for a
            self.widened(i, by=j, scope_widened=[files[j]], widen_hold={'by': j, 'line': f'scope widened onto {files[j]} held by {j}'})
        got = {i: qr._widen_held(qr.load(i), self.task, {}, NOW) for i in ids}
        self.assertIsNone(got['aaaa0001'])
        self.assertEqual([got[i]['action'] for i in ids[1:]], ['wait', 'wait'])

class NeedsScopeLines(unittest.TestCase):
    def paths(self, text):
        return [a['path'] for a in qr.review_findings.parse_needs_scope(text)]

    def test_counts_paths_only_until_the_why(self):
        self.assertEqual(self.paths('NEEDS_SCOPE: orchestration/scheduler.json, tests/test_x.py — both pin the text'),
                         ['orchestration/scheduler.json', 'tests/test_x.py'])
        self.assertEqual(self.paths('NEEDS_SCOPE: orchestration/a.py,tests/test_x.py — both'),
                         ['orchestration/a.py', 'tests/test_x.py'])
        self.assertEqual(self.paths('NEEDS_SCOPE: orchestration/a.py, because the caller lives there'),
                         ['orchestration/a.py'])
        self.assertEqual(self.paths('NEEDS_SCOPE: orchestration/a.py, because, tests/test_x.py'),
                         ['orchestration/a.py'])
        self.assertEqual(self.paths('NEEDS_SCOPE: orchestration/a.py, tests/test_x.py is the one that pins it'),
                         ['orchestration/a.py'])
        self.assertEqual(self.paths('NEEDS_SCOPE: `orchestration/a.py` — why, with a comma and x/y.py'),
                         ['orchestration/a.py'])
        self.assertEqual(qr.review_findings.parse_needs_scope('NEEDS_SCOPE: docs/b.md: spec')[0]['why'], 'spec')


class HookPrograms(unittest.TestCase):
    """Programs that git starts as hooks in the registered folder: only the exact name in the contract lets a card change them."""
    git, commit, card, step, built = ScopeWiden.git, ScopeWiden.commit, ScopeWiden.card, ScopeWiden.step, ScopeWiden.built

    def setUp(self):
        ScopeWiden.setUp(self)
        # hooks of another project than core; global settings of this machine do not count
        self.enterContext(mock.patch.object(qr.projects, 'load', return_value={n: {'repo': self.repo, 'default_branch': 'main', 'test_runners': ['local']} for n in ('core', 'pilot')}))
        self.enterContext(mock.patch.object(qr, '_launch_tests', return_value=False))
        self.enterContext(mock.patch.object(qr, '_with_cpu', side_effect=lambda st, cfg, now, go: go(0)))
        self.enterContext(mock.patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull))

    def scope(self, files, allowed, hooks=None, **card):
        """The scope step for a branch that changes these files. -> the reason it gives"""
        self.git('checkout', '-q', '-B', f'avalon/{WT}', 'main')
        for f in [files] if isinstance(files, str) else files:
            Path(self.repo, f).parent.mkdir(parents=True, exist_ok=True)
            self.commit(f, 'echo changed\n')
        self.git('checkout', '-q', 'main')
        self.git('config', 'core.hooksPath', hooks) if hooks is not None else None
        task = {'id': 'sw1', 'title': 't', 'project': 'pilot', 'contract': {'allowed_paths': allowed, 'max_diff_lines': 100}, **card}
        st = {'id': 'sw1', 'step': 'scope', 'round': 1, 'max_rounds': 2, 'max_diff': 100, 'wt': WT, 'repo': self.repo, 'project': 'pilot', 'history': [], 'kind': 'change',
              'source': card.get('source') or 'quest', 'grade': 'simple', 'started': NOW}
        with mock.patch.object(qr, 'climb', return_value={'action': 'escalate', 'reason': 'climbed'}):
            a = qr._step_scope(st, task, {}, {}, NOW)
        self.assertEqual(a['action'], 'park' if 'scope check failed' in a['reason'] else 'escalate' if a['reason'] == 'climbed' else 'advance')
        return a['reason']

    def locked(self, reason, *files):
        self.assertIn('files in a locked area: ', reason)
        for f in files:
            self.assertIn(f'{f} (git hook programs and their settings)', reason)

    def test_files_below_the_hooks_folder_are_locked_unless_named(self):
        real = os.path.realpath(self.repo)
        for hooks in ('tools/hooks', 'tools/hooks/', './tools/x/../hooks', f'{self.repo}/tools/hooks', f'{real}/Tools/Hooks'):
            for allowed in (['src/'], ['*'], ['tools/*'], ['tools/hooks/*'], ['tools/'], ['tools/hooks'], ['tools/hooks/pre-pus?']):
                with self.subTest(hooks=hooks, allowed=allowed):
                    self.locked(self.scope('tools/hooks/pre-push', allowed, hooks), 'tools/hooks/pre-push')
            self.assertIn('tests launched', self.scope(['tools/hooks/pre-push', 'tools/other.sh'], ['tools/other.sh', 'tools/hooks/pre-push'], hooks))
        self.locked(self.scope(['tools/hooks/pre-push', 'tools/hooks/lib/a.sh'], ['tools/hooks/pre-push', '*'], 'tools/hooks'), 'tools/hooks/lib/a.sh')
        self.assertIn('tests launched', self.scope('tools/other.sh', ['*'], 'tools/hooks'))

    def test_a_hooks_folder_elsewhere_or_none_locks_nothing_more(self):
        for hooks in (None, '', '/usr/share/hooks', '../hooks', '~/hooks', '.git/hooks'):
            with self.subTest(hooks):
                self.assertIn('tests launched', self.scope('tools/hooks/pre-push', ['*'], hooks))

    def test_the_whole_repository_as_hooks_folder(self):
        self.locked(self.scope('pre-commit', ['*'], '.'), 'pre-commit')
        self.assertIn('tests launched', self.scope('pre-commit', ['pre-commit'], '.'))

    def test_links_to_the_hooks_and_a_file_in_the_place_of_a_folder_are_locked(self):
        Path(self.repo, 'real').mkdir()
        os.symlink('real', os.path.join(self.repo, 'hooks'))
        self.locked(self.scope('real/pre-commit', ['*'], 'hooks'), 'real/pre-commit')
        self.assertEqual([f for f, _ in scope_steps.hook_files({'repo': self.repo}, ['hooks', 'other'])], ['hooks'])
        self.locked(self.scope('tools', ['*'], 'tools/hooks'), 'tools')               # a link here would bring other hooks
        self.locked(self.scope('packages/web/.husky/pre-commit', ['*'], 'packages/web/.husky/_'), 'packages/web/.husky/pre-commit')

    def test_known_places_are_locked_without_the_setting(self):
        for f in ('.husky/pre-commit', '.Husky/pre-commit', '.githooks/post-merge', 'lefthook.yml', '.pre-commit-config.yaml'):
            with self.subTest(f):
                self.locked(self.scope(f, ['*']), f)
                self.locked(self.scope(f, ['src/']), f)
                self.assertIn('tests launched', self.scope(f, [f]))

    def test_an_api_card_never_may(self):
        for f, hooks in (('tools/hooks/pre-push', 'tools/hooks'), ('.husky/pre-commit', None), ('lefthook.yml', None)):
            with self.subTest(f):
                self.assertIn('scope check failed: ', self.scope(f, [f], hooks, source='api'))
        self.assertTrue(all(qr._api_never(f) for f in ('.husky', '.Husky/x', 'web/.husky/x', '.githooks/x', '.lefthook/a', 'lefthook.yml', '.lefthook-local.toml', '.pre-commit-config.yaml')))
        self.assertFalse(any(qr._api_never(f) for f in ('src/husky.py', 'docs/lefthook.md', 'pre-commit.md')))

    def test_an_adopted_card_goes_on_when_its_contract_names_the_file(self):
        with mock.patch.object(qr, '_restore_protected', return_value=None):
            for f, hooks in (('.husky/pre-commit', None), ('tools/hooks/pre-push', 'tools/hooks')):
                self.assertIn('tests launched', self.scope(f, [f], hooks, source='adopted'))
                self.locked(self.scope(f, [], hooks, source='adopted'), f)
            self.assertIn('CLAUDE.md (agent instructions', self.scope('CLAUDE.md', ['CLAUDE.md'], source='adopted'))

    def test_a_card_cannot_add_a_hook_to_its_own_contract(self):
        self.git('config', 'core.hooksPath', 'orchestration/hooks')
        for ask in ('orchestration/hooks/pre-push', './orchestration/Hooks/pre-push'):
            a = self.step(self.built(f'worktree:{WT}(路徑 /tmp/x,分支 avalon/{WT})\nNEEDS_SCOPE: {ask} — fix the hook\n'))
            self.assertEqual((a['action'], self.launches), ('park', []))
            self.assertIn('(protected)', a['reason'])
            self.assertEqual(self.card()['contract']['allowed_paths'], CONTRACT)

    def test_git_that_cannot_say_locks_every_file_not_named(self):
        real = qr._rgit
        with mock.patch.object(qr, '_rgit', side_effect=lambda st, *a: None if a[0] == 'config' else real(st, *a)):
            self.assertIn('src/a.py (core.hooksPath of the registered folder could not be read)', self.scope('src/a.py', ['*']))
            self.assertIn('tests launched', self.scope('src/a.py', ['src/a.py']))

    def test_a_card_resumed_from_the_board_goes_on_when_its_contract_names_the_file(self):
        for f, hooks in (('.githooks/post-merge', None), ('tools/hooks/pre-push', 'tools/hooks')):
            for allowed, ok in ([f], True), (['*'], False), (['src/'], False):
                with self.subTest(f=f, allowed=allowed):
                    self.scope(f, allowed, hooks)
                    task = {'id': 'sw1', 'project': 'pilot', 'contract': {'allowed_paths': allowed}}
                    st = {'id': 'sw1', 'step': 'scope', 'strict_scope': True, 'round': 1, 'max_diff': 100, 'wt': WT, 'repo': self.repo, 'history': []}
                    with mock.patch.object(qr, 'active', return_value=['sw1']), mock.patch.object(qr, 'load', return_value=st), \
                            mock.patch.object(qr, 'park', side_effect=lambda st, why, now, cause: why):
                        got = scheduler._check_resumed_scope(qr, {'sw1': task}, NOW)
                    self.assertEqual(got == [], ok, got)

    def test_a_child_of_a_plan_may_name_a_hook_only_when_its_parent_does(self):
        self.git('config', 'core.hooksPath', 'tools/hooks')
        for f in ('.githooks/post-merge', 'tools/hooks/pre-push'):
            card = {'title': 'c', 'done_when': 'd', 'verify': 'v', 'grade': 'simple', 'max_diff_lines': 10, 'allowed_paths': [f, 'src/a.py']}
            text = 'PLAN_BEGIN\n' + json.dumps({'cards': [card]}) + '\nPLAN_END'
            for allowed, source, ok in ([f, 'src/'], 'quest', True), (['*'], 'quest', False), (['tools/', '.githooks/', 'src/'], 'quest', False), ([f, 'src/'], 'api', False):
                task = {'id': 'sw1', 'project': 'pilot', 'source': source, 'contract': {'allowed_paths': allowed}}
                with self.subTest(f=f, allowed=allowed, source=source), mock.patch.object(qr, 'load', return_value={'id': 'sw1', 'repo': self.repo}):
                    cards, why = qr.parse_plan(text, task, {})
                    self.assertEqual((bool(cards), 'locked area' in (why or '')), (ok, not ok), why)

    def test_a_hooks_folder_set_after_the_scope_check_is_seen_before_the_merge(self):
        self.assertIn('tests launched', self.scope('orchestration/hooks/commit-msg', ['orchestration/']))
        self.git('config', 'core.hooksPath', 'orchestration/hooks')
        st = {'id': 'sw1', 'step': 'merge', 'round': 1, 'wt': WT, 'repo': self.repo, 'project': 'pilot', 'history': [], 'started': NOW}
        for remote in (None, 'up'):
            for allowed, ok in (['orchestration/'], False), (['orchestration/hooks/commit-msg'], True):
                task = {'id': 'sw1', 'project': 'pilot', 'contract': {'allowed_paths': allowed}}
                with self.subTest(remote=remote, allowed=allowed), mock.patch.object(qr, '_remote_mode', return_value=remote), \
                        mock.patch.object(qr, '_merge_with_slot', return_value='merged'), mock.patch.object(qr, '_push', return_value='merged'), \
                        mock.patch.object(qr, 'park', side_effect=lambda st, why, now, cause: why):
                    got = qr._step_merge(dict(st), task, {}, {}, NOW)
                    self.assertEqual(got, 'merged') if ok else self.locked(got, 'orchestration/hooks/commit-msg')
                    with mock.patch.object(qr, '_changed_names', return_value=None):       # git failed: no merge without the answer
                        self.assertEqual(qr._step_merge(again := dict(st), task, {}, {}, NOW)['action'], 'wait')
                        self.assertIn('could not list the changed files', qr._step_merge(again, task, {}, {}, NOW + 60))        # parked, not asked for ever
                        self.assertEqual(qr._step_merge(dict(st, merging='abc'), task, {}, {}, NOW), 'merged')     # merged, the branch is gone

    def test_a_work_copy_thrown_away_before_the_merge_parks_the_card(self):
        self.assertIn('tests launched', self.scope('src/a.py', ['src/']))
        self.git('branch', '-D', f'avalon/{WT}')
        st = {'id': 'sw1', 'step': 'merge', 'round': 1, 'wt': WT, 'repo': self.repo, 'project': 'pilot', 'history': [], 'started': NOW}
        task = {'id': 'sw1', 'project': 'pilot', 'contract': {'allowed_paths': ['src/']}}
        with mock.patch.object(qr, '_merge_with_slot') as merge:
            self.assertEqual([qr._step_merge(st, task, {}, {}, NOW + i)['action'] for i in (0, 60)], ['wait', 'park'])
        merge.assert_not_called()

    def test_the_hooks_of_the_project_still_run_at_a_merge(self):
        Path(self.repo, 'tools/hooks').mkdir(parents=True)
        self.commit('tools/hooks/post-merge', '#!/bin/sh\ntouch "$(git rev-parse --git-dir)/hook-ran"\n')
        os.chmod(os.path.join(self.repo, 'tools/hooks/post-merge'), 0o755)
        self.assertIn('tests launched', self.scope('src/a.py', ['src/'], 'tools/hooks'))
        self.assertFalse(Path(self.repo, '.git/hook-ran').exists())
        self.assertIsNotNone(qr._git('merge', '--no-ff', '--no-edit', f'avalon/{WT}', cwd=self.repo))
        self.assertTrue(Path(self.repo, '.git/hook-ran').exists())


if __name__ == '__main__':
    unittest.main()
