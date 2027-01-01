"""orchestration/review_findings.py: parsing of BLOCKER / FOLLOWUP and of the three verdicts."""
import _util  # noqa: F401
import json, os, unittest
from unittest import mock

import paths    # defaults for host paths are written only in paths.py
import review_findings as rf


class ParseTest(unittest.TestCase):
    def test_new_format(self):
        r = rf.parse('BLOCKER: breaks x in orchestration/a.py\nFOLLOWUP: tidy tests/t.py\nVERDICT: ACCEPT_WITH_FOLLOWUPS')
        self.assertEqual(r['verdict'], 'ACCEPT_WITH_FOLLOWUPS')
        self.assertEqual(len(r['blockers']), 1)
        self.assertEqual(r['followups'][0]['files'], ['tests/t.py'])

    def test_old_format(self):
        r = rf.parse('BLOCKER: bad\nVERDICT: REJECT')
        self.assertEqual(r['verdict'], 'REJECT')
        self.assertEqual([b['text'] for b in r['blockers']], ['BLOCKER: bad'])
        self.assertEqual(r['followups'], [])
        self.assertEqual(rf.parse('ok\nVERDICT: ACCEPT')['verdict'], 'ACCEPT')

    def test_last_verdict_wins(self):
        self.assertEqual(rf.parse('VERDICT: REJECT\nVERDICT: ACCEPT')['verdict'], 'ACCEPT')

    def test_accept_needs_a_finished_review_and_the_last_line(self):
        for v in rf.ACCEPTS:
            self.assertEqual(rf.parse(f'ok\nVERDICT: {v}\n\n  \n')['verdict'], v)
            for text, rc in ((f'VERDICT: {v}', 1), (f'VERDICT: {v}', 'timeout'), (f'VERDICT: {v}\nmore', 0), (f'I say VERDICT: {v}', 0), (f'VERDICT: {v}.', 0)):
                with self.subTest(text=text, rc=rc):
                    self.assertIsNone(rf.parse(text, rc)['verdict'])
        for text, rc in (('VERDICT: REJECT', 1), ('so VERDICT: REJECT, sorry\nbye', 'timeout')):
            self.assertEqual(rf.parse(text, rc)['verdict'], 'REJECT')

    def test_reject_without_blocker_gets_placeholder(self):
        r = rf.parse('VERDICT: REJECT')
        self.assertEqual(r['blockers'][0]['text'], rf.PLACEHOLDER)

    def test_finding_marked_the_other_way_round(self):
        for bullet in ('', '- '):
            for mark, key in (('BLOCKER', 'blockers'), ('FOLLOWUP', 'followups')):
                with self.subTest(bullet=bullet, mark=mark):
                    tail = '\nBLOCKER: other\nVERDICT: REJECT'
                    turned = rf.parse(f'{bullet}Not fixed: {mark}: loses x in orchestration/a.py:3{tail}')
                    self.assertEqual(turned, rf.parse(f'{mark}: Not fixed: loses x in orchestration/a.py:3{tail}'))
                    self.assertEqual(turned[key][0]['files'], ['orchestration/a.py'])
        self.assertEqual(rf.finding_lines('沒修:BLOCKER: 少一筆\nVERDICT: REJECT'), ['BLOCKER: 沒修: 少一筆'])

    def test_fixed_line_is_never_a_finding(self):
        r = rf.parse('Fixed: BLOCKER: loses x\n- Fixed: the BLOCKER: about y\n已修:BLOCKER: z\nVERDICT: ACCEPT')
        self.assertEqual((r['verdict'], r['blockers'], r['followups']), ('ACCEPT', [], []))
        r = rf.parse('Fixed: BLOCKER: loses x\nVERDICT: REJECT')
        self.assertEqual([b['text'] for b in r['blockers']], [rf.PLACEHOLDER])

    def test_reject_that_names_something_gets_no_placeholder(self):
        for text, want in (('Not fixed: loses x', 'BLOCKER: Not fixed: loses x'), ('- BLOCKER: loses x', 'BLOCKER: loses x'),
                           ('Not fixed: FOLLOWUP: old label', 'BLOCKER: Not fixed: old label')):
            with self.subTest(text):
                self.assertEqual([b['text'] for b in rf.parse(text + '\nVERDICT: REJECT')['blockers']], [want])
        self.assertEqual(rf.finding_lines('Not fixed: loses x\nVERDICT: ACCEPT'), [])

    def test_list_number_and_bold_do_not_hide_a_finding(self):
        for head in ('1. Not fixed: BLOCKER:', '**Not fixed:** BLOCKER:', '- **Not fixed**: **BLOCKER:**', 'NOT FIXED: BLOCKER:', '2) BLOCKER:', '**BLOCKER:**', '1. Not fixed:'):
            with self.subTest(head):
                found = [b['text'].lower() for b in rf.parse(f'{head} loses x\nVERDICT: REJECT')['blockers']]
                self.assertEqual(found, ['blocker: not fixed: loses x' if 'not fixed' in head.lower() else 'blocker: loses x'])
        for head in ('1. Fixed: BLOCKER:', '**Fixed:** BLOCKER:', '- Fixed: Not fixed: BLOCKER:'):
            with self.subTest(head):
                self.assertEqual([b['text'] for b in rf.parse(f'{head} loses x\nVERDICT: REJECT')['blockers']], [rf.PLACEHOLDER])

    def test_missing_verdict(self):
        r = rf.parse('BLOCKER: x')
        self.assertIsNone(r['verdict'])
        self.assertEqual(len(r['blockers']), 1)
        self.assertEqual(rf.parse('')['verdict'], None)

    def test_marker(self):
        r = rf.parse('BLOCKER: a (could be a follow-up)\nBLOCKER: b\nVERDICT: REJECT')
        self.assertEqual([b['could_be_followup'] for b in r['blockers']], [True, False])

    def test_file_extraction(self):
        f = rf.parse('BLOCKER: orchestration/x.py:12 and tests/y.js differ, e.g. fine.')['blockers'][0]['files']
        self.assertEqual(f, ['orchestration/x.py', 'tests/y.js'])

    def test_extensionless_repo_path(self):
        f = rf.parse('BLOCKER: skills/dispatch/dispatch:972 breaks; and/or read/write ok')['blockers'][0]['files']
        self.assertEqual(f, ['skills/dispatch/dispatch'])

    def test_path_before_sentence_period(self):
        f = rf.parse('BLOCKER: the bug is in orchestration/foo.py.')['blockers'][0]['files']
        self.assertEqual(f, ['orchestration/foo.py'])
        f = rf.parse('BLOCKER: orchestration/foo.py. Also tests/bar.py.')['blockers'][0]['files']
        self.assertEqual(f, ['orchestration/foo.py', 'tests/bar.py'])


import quest_runner as qr  # noqa: E402
import test_git_integration as GI  # noqa: E402
import test_review_no_verdict as nv  # noqa: E402
import test_quest_runner as T  # noqa: E402


class RunnerTest(nv.NoVerdict):
    """The review step: three verdicts, review.merge_on, st['followups'], stage records."""
    test_grok_402_output = test_unrecognised_vendor_error = test_empty_output = None
    test_two_consecutive_failures_park = test_same_vendor_fallback_skips_failed_reviewer = None
    test_real_reject_unchanged = test_verdict_resets_failure_count = test_cause_is_fixed_and_rescue_maps_it = None

    def review(self, output, merge_on=None):
        if merge_on is not None:
            self.cfg = dict(self.cfg, review={'merge_on': merge_on})
        self.at_review()
        self.finish('t1', 0, output)
        return self.step(), qr.load('t1')

    def test_prompts_ask_for_levels(self):
        for t in (qr.REVIEW_RULES, qr.REREVIEW_END):
            for k in ('BLOCKER:', 'FOLLOWUP:', '(could be a follow-up)', 'VERDICT: ACCEPT_WITH_FOLLOWUPS'):
                self.assertIn(k, t)

    def test_merge_on_setting_shape(self):
        import json, os                  # check only the format: the value is the owner's setting and may change
        with open(os.path.join(os.path.dirname(qr.__file__), 'scheduler.json')) as f:
            mo = json.load(f)['review']['merge_on']
        self.assertTrue(isinstance(mo, list) and set(mo) <= {'ACCEPT', 'ACCEPT_WITH_FOLLOWUPS'})

    def test_empty_merge_on_blocks_accept(self):
        a, st = self.review('VERDICT: ACCEPT', merge_on=[])
        self.assertEqual(a['action'], 'park')
        self.assertIn('merge_on', a['reason'])

    def test_recheck_reads_accept_with_followups_as_accept(self):
        import recheck
        self.assertEqual(recheck.VERDICT_LINE.findall('FOLLOWUP: x\nVERDICT: ACCEPT_WITH_FOLLOWUPS'), ['ACCEPT'])
        self.assertEqual(qr.VERDICT_RE.findall('VERDICT: REJECT\nVERDICT: ACCEPTED'), ['REJECT'])

    def test_accept_with_followups_merges(self):
        a, st = self.review('FOLLOWUP: wording in tests/t.py\nVERDICT: ACCEPT_WITH_FOLLOWUPS')
        self.assertEqual((a['action'], a['reason']), ('advance', 'review ACCEPT_WITH_FOLLOWUPS'))
        self.assertEqual(st['step'], 'merge')
        self.assertEqual([f['files'] for f in st['followups']], [['tests/t.py']])
        self.assertEqual(st['stages'][-1]['summary'].splitlines()[0], 'VERDICT: ACCEPT_WITH_FOLLOWUPS')

    def test_not_in_merge_on_is_reject(self):
        a, st = self.review('FOLLOWUP: wording\nVERDICT: ACCEPT_WITH_FOLLOWUPS', merge_on=['ACCEPT'])
        self.assertEqual(a['action'], 'retry')
        self.assertEqual(st['blockers'], ['BLOCKER: wording'])
        self.assertNotIn('followups', st)
        self.assertEqual(st['stages'][-1]['outcome'], 'reject')

    def test_plain_accept_unchanged(self):
        a, st = self.review('VERDICT: ACCEPT')
        self.assertEqual((a['reason'], st['step']), ('review ACCEPT', 'merge'))
        self.assertNotIn('followups', st)

    def test_unfinished_accept_switches_reviewer_and_the_log_says_so(self):
        self.at_review()
        self.finish('t1', 1, 'VERDICT: ACCEPT')
        log = qr.load('t1')['log']
        self.step(quota={'codex': True})
        st = qr.load('t1')
        self.assertEqual((st['step'], len(st['review_failed_by'])), ('review', 1))
        with open(log) as f:                             # whoever reads this log later reads no verdict either
            self.assertIsNone(rf.parse(f.read())['verdict'])

    def test_marker_blocker_rejects(self):
        a, st = self.review('BLOCKER: x (could be a follow-up)\nVERDICT: REJECT')
        self.assertEqual((a['action'], st['blockers']), ('retry', ['BLOCKER: x (could be a follow-up)']))


class FollowupCards(nv.NoVerdict):
    """At the close each FOLLOWUP opens one card with a fixed request_id (a rerun opens no second one); a reverted merge opens none."""
    for _n in [n for n in vars(nv.NoVerdict) if n.startswith('test_')]:
        locals()[_n] = None
    review = RunnerTest.review
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {'AVALON_REQUESTS_DIR': os.path.join(os.path.dirname(self.backlog), 'requests')})
        env.start()
        self.addCleanup(env.stop)

    def merged_with(self, output, rc=0, close=True, files=('orchestration/foo.py',)):
        self.review(output)
        self.set_state(wt='wt-x', files=list(files))
        self.step()
        self.finish('t1', rc, 'OK' if rc == 0 else 'FAIL: test_a (test_foo.C.test_a)\n')
        a = self.step()
        if close and rc == 0:
            self.assertEqual(self.cards(), [])            # verified but not closed yet: nothing is opened
            a = self.step()
        return a, self.final()

    @staticmethod
    def final(sub='done'):
        if (st := qr.load('t1')) is not None:
            return st
        with open(os.path.join(qr.state_dir(sub), 't1.json')) as f:
            return json.load(f)

    def cards(self):
        with open(self.backlog) as f:
            return [t for t in json.load(f)['tasks'] if t.get('followup_of')]

    def direct(self, files, **parent):
        st = {'id': 't1', 'step': 'done', 'round': 1, 'merge_sha': 'abc', 'history': [], 'followups': [{'text': 'FOLLOWUP: tidy it (could be a follow-up)', 'files': files}]}
        qr._submit_mod().open_followups(st, T.task(**parent), T.NOW, qr.BACKLOG, qr._note, qr._note_once)
        return st

    def test_one_card_per_finding_and_dedup(self):
        requests = qr._submit_mod()
        with mock.patch.object(requests, 'submit', wraps=requests.submit) as submit:
            _, st = self.merged_with('FOLLOWUP: wording in tests/t.py (could be a follow-up)\nFOLLOWUP: name the  helper better (could be a follow-up)\n'
                                     'FOLLOWUP: Name the helper better (could be a follow-up)\nVERDICT: ACCEPT_WITH_FOLLOWUPS')
            self.assertEqual(submit.call_count, 2)
        record = requests._read(requests._path(submit.call_args_list[0].args[0], None))
        self.assertEqual((record['followup_of'], record['origin']), ('t1', 'review follow-up of t1'))
        self.assertEqual(st['step'], 'done')
        cards = self.cards()
        self.assertEqual(len(cards), 2)
        self.assertEqual(st['followup_cards'], [c['id'] for c in cards])
        self.assertEqual({(c['followup_of'], c['priority'], c['grade'], c['source']) for c in cards}, {('t1', 'P2', 'dev', 'request')})
        self.assertEqual(cards[0]['contract']['allowed_paths'], ['tests/t.py'])
        self.assertEqual(cards[1]['contract']['allowed_paths'], T.task()['contract']['allowed_paths'])   # no file named: the original card's scope
        self.assertEqual(cards[0]['title'], 'wording in tests/t.py')
        self.assertIn('review follow-up of t1', cards[0]['note'])
        self.assertEqual(sum(h['event'] == 'followup-opened' for h in st['history']), 2)
        st['followups'][1]['text'] = 'FOLLOWUP: Name the helper   better (could be a follow-up)'   # round 2: same item, other capitals and spaces
        qr._open_followups(st, T.NOW)
        self.assertEqual(len(self.cards()), 2)
        self.assertEqual(len(st['followup_cards']), 2)
        with mock.patch.object(requests, 'submit') as submit:
            self.assertEqual(qr.advance_all({'t1': T.task()}, self.cfg, now=T.NOW), [])
        submit.assert_not_called()

    def test_end_to_end_accept_with_followups(self):
        _, st = self.merged_with('BLOCKER-free review\nFOLLOWUP: tidy tests/t.py (could be a follow-up)\nFOLLOWUP: tidy  TESTS/t.py (could be a follow-up)\nVERDICT: ACCEPT_WITH_FOLLOWUPS')
        [card] = self.cards()
        self.assertEqual((st['step'], st['merge_sha'] is not None), ('done', True))
        self.assertEqual((card['followup_of'], st['followup_cards']), ('t1', [card['id']]))

    def test_sentence_period_preserves_narrow_scope_and_parent_priority(self):
        named = 'docs/contract-admission.md'
        parent = T.task(priority='P2', contract=dict(T.CONTRACT, allowed_paths=[named, 'docs/settings/projects.md']))
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [parent]}, f)
        self.merged_with(f'FOLLOWUP: Improve wording in {named}. (could be a follow-up)\nVERDICT: ACCEPT_WITH_FOLLOWUPS')
        [card] = self.cards()
        self.assertEqual(card['title'], f'Improve wording in {named}.')
        self.assertEqual((card['contract']['allowed_paths'], card['priority']), ([named], 'P2'))

    def test_plain_accept_after_rescue_clears_old_findings(self):
        import rescue

        self.review('FOLLOWUP: Old wording in tests/t.py\nVERDICT: ACCEPT_WITH_FOLLOWUPS')
        self.set_state(wt='wt-x', files=['orchestration/foo.py'])
        self.merge_rc = 1
        self.assertEqual(self.step()['action'], 'park')
        self.assertEqual(self.cards(), [])
        parked = self.final('parked')
        self.assertTrue(parked['followups'])
        rescue._move_back(parked, 'review', 'retry after merge conflict', T.NOW + 1)
        self.merge_rc = 0
        self.step()
        self.finish('t1', 0, 'VERDICT: ACCEPT')
        self.assertEqual(self.step()['reason'], 'review ACCEPT')
        self.assertNotIn('followups', qr.load('t1'))
        self.step()
        self.finish('t1', 0, 'OK')
        self.step()
        self.assertEqual(self.step()['action'], 'close')
        self.assertEqual(self.cards(), [])

    def test_deploy_rehearsal_failure_opens_cards_if_merge_remains(self):
        for reverted in (False, True):
            with self.subTest(reverted=reverted):
                _, st = self.merged_with('FOLLOWUP: x in tests/t.py (could be a follow-up)\nVERDICT: ACCEPT_WITH_FOLLOWUPS',
                                         close=False, files=('hub-web/x.py',))
                self.assertEqual(st['step'], 'deploy')
                self.assertEqual(self.step()['action'], 'deploy')
                self.finish('t1', 3, 'NOT DEPLOYED: rehearsal failed')
                if reverted:
                    self.git[f'rev-list -1 --grep=This reverts commit {st["merge_sha"]} HEAD'] = 'feed\n'
                with mock.patch.object(qr._submit_mod(), 'submit', wraps=qr._submit_mod().submit) as submit:
                    a = self.step()
                    self.assertEqual(submit.call_count, 0 if reverted else 1)
                self.assertEqual(a['action'], 'park')
                parked = self.final('parked')
                if reverted:
                    self.assertTrue(any(h['event'] == 'followup-skipped' for h in parked['history']))
                else:
                    [card] = self.cards()
                    self.assertEqual(parked['followup_cards'], [card['id']])

    def test_submit_failure_does_not_block_merge(self):
        with mock.patch.object(qr._submit_mod(), 'submit', side_effect=ValueError('boom')):
            a, st = self.merged_with('FOLLOWUP: x (could be a follow-up)\nVERDICT: ACCEPT_WITH_FOLLOWUPS')
        self.assertEqual(st['step'], 'done')
        self.assertEqual(st['followup_cards'], [])
        self.assertTrue(any(h['event'] == 'followup-failed' and 'boom' in h['detail'] for h in st['history']))

    def test_submit_failure_does_not_skip_other_findings(self):
        requests = qr._submit_mod()
        real_submit = requests.submit

        def submit(request_id, title, *args, **kwargs):
            if title == 'first finding':
                raise ValueError('boom')
            return real_submit(request_id, title, *args, **kwargs)

        with mock.patch.object(requests, 'submit', side_effect=submit):
            _, st = self.merged_with('FOLLOWUP: first finding (could be a follow-up)\nFOLLOWUP: tidy tests/t.py (could be a follow-up)\nVERDICT: ACCEPT_WITH_FOLLOWUPS')
        [card] = self.cards()
        self.assertEqual((st['step'], st['followup_cards'], card['title']), ('done', [card['id']], 'tidy tests/t.py'))

    def test_reverted_merge_opens_nothing(self):
        a, _ = self.merged_with('FOLLOWUP: x in tests/t.py\nVERDICT: ACCEPT_WITH_FOLLOWUPS', rc=1)
        self.step()
        self.assertEqual(self.cards(), [])

    def test_reverted_after_tests_passed_opens_nothing(self):   # the tests on main pass, and the merge is undone before the next tick
        a, st = self.merged_with('FOLLOWUP: x in tests/t.py\nVERDICT: ACCEPT_WITH_FOLLOWUPS', close=False)
        self.assertEqual(st['step'], 'done')
        self.git[f'rev-list -1 --grep=This reverts commit {st["merge_sha"]} HEAD'] = 'feed\n'
        self.step()
        st = self.final()
        self.assertEqual(self.cards(), [])
        self.assertTrue(any(h['event'] == 'followup-skipped' for h in st['history']))

    def test_api_parent_stays_in_admitted_scope(self):
        st = self.direct(['tests/run.sh'], source='api', api={'source': 'api', 'token': 'tk', 'trust': 'outside', 'digest': 'd'},
                         contract=dict(T.CONTRACT, allowed_paths=['docs/contract-admission.md']))
        [c] = self.cards()
        self.assertEqual((c['contract']['allowed_paths'], c['source']), (['docs/contract-admission.md'], 'api'))
        self.assertEqual(st['followup_cards'], [c['id']])

    def test_fallback_keeps_wide_scope_why(self):
        st = self.direct([], contract=dict(T.CONTRACT, allowed_paths=['docs/'], wide_scope_why='rename across all docs'))
        [c] = self.cards()
        self.assertEqual((c['contract']['allowed_paths'], c['contract'].get('wide_scope_why')), (['docs/'], 'rename across all docs'))
        self.assertFalse(any(h['event'] == 'followup-failed' for h in st['history']))

class RemoteFollowupCards(GI.GitIntegration):
    for _n in (n for n in vars(GI.GitIntegration) if n.startswith('test_')):
        locals()[_n] = None
    final = staticmethod(FollowupCards.final)
    cards = FollowupCards.cards

    def push_and_sync(self):
        env = mock.patch.dict(os.environ, {'AVALON_REQUESTS_DIR': os.path.join(os.path.dirname(self.backlog), 'requests')})
        env.start()
        self.addCleanup(env.stop)
        qr.save(dict(qr.load('t1'), followups=[{'text': 'BLOCKER: tidy b.txt (could be a follow-up)', 'files': ['b.txt']}]))
        return super().push_and_sync()

    def test_deleted_branch_with_unrelated_commit_opens_nothing(self):
        self.push_and_sync()
        self.commit(self.other, 'a.txt', 'unrelated change\n')
        GI.git(self.other, 'push', '-q', 'origin', 'trunk', f':{GI.BR}')
        self.assert_closed_without_followups()

    def assert_closed_without_followups(self):
        self.assertEqual(self.step()['action'], 'close')
        self.assertEqual(self.cards(), [])
        self.assertTrue(any(h['event'] == 'followup-skipped' for h in self.final()['history']))

    def test_ordinary_merge_opens_card_with_actual_landing_commit(self):
        self.push_and_sync()
        self.commit(self.other, 'a.txt', 'unrelated change before landing\n')
        GI.git(self.other, 'merge', '-q', '--no-ff', '-m', 'merge pr', f'origin/{GI.BR}')
        merged = GI.git(self.other, 'rev-parse', 'HEAD')
        self.commit(self.other, 'a.txt', 'unrelated change after landing\n')
        GI.git(self.other, 'push', '-q', 'origin', 'trunk')
        self.assertEqual(self.step()['action'], 'close')
        [card] = self.cards()
        self.assertEqual(self.final()['followup_cards'], [card['id']])
        self.assertEqual(self.final()['merge_sha'], merged)

    def test_ordinary_merge_reverted_before_landing_tick_opens_nothing(self):
        self.push_and_sync()
        GI.git(self.other, 'merge', '-q', '--no-ff', '-m', 'merge pr', f'origin/{GI.BR}')
        GI.git(self.other, 'revert', '--no-edit', '-m', '1', 'HEAD')
        GI.git(self.other, 'push', '-q', 'origin', 'trunk')
        self.assert_closed_without_followups()

    def test_fast_forward_opens_card_after_target_advances_again(self):
        self.push_and_sync()
        merged = GI.git(self.other, 'rev-parse', f'origin/{GI.BR}')
        GI.git(self.other, 'merge', '-q', '--ff-only', merged)
        self.commit(self.other, 'a.txt', 'unrelated change after landing\n')
        GI.git(self.other, 'push', '-q', 'origin', 'trunk')
        self.assertEqual(self.step()['action'], 'close')
        self.assertEqual(len(self.cards()), 1)
        self.assertEqual(self.final()['merge_sha'], merged)

    def test_squash_opens_card_with_actual_landing_commit(self):
        self.push_and_sync()
        self.commit(self.other, 'a.txt', 'unrelated change before landing\n')
        self.commit(self.other, 'b.txt', 'branch\n')
        merged = GI.git(self.other, 'rev-parse', 'HEAD')
        self.commit(self.other, 'a.txt', 'unrelated change after landing\n')
        GI.git(self.other, 'push', '-q', 'origin', 'trunk', f':{GI.BR}')
        self.assertEqual(self.step()['action'], 'close')
        self.assertEqual(len(self.cards()), 1)
        self.assertEqual(self.final()['merge_sha'], merged)

    def test_squash_reverted_before_landing_tick_opens_nothing(self):
        self.push_and_sync()
        self.commit(self.other, 'b.txt', 'branch\n')
        GI.git(self.other, 'revert', '--no-edit', 'HEAD')
        GI.git(self.other, 'push', '-q', 'origin', 'trunk', f':{GI.BR}')
        self.assert_closed_without_followups()

    def test_squash_with_independent_edits_to_the_same_file(self):
        self.commit(self.wt, 'a.txt', 'one\nfeature change\n')
        self.push_and_sync()
        self.commit(self.other, 'a.txt', 'upstream change\none\n')
        GI.git(self.other, 'merge', '-q', '--squash', f'origin/{GI.BR}')
        GI.git(self.other, 'commit', '-qm', 'squash pr')
        merged = GI.git(self.other, 'rev-parse', 'HEAD')
        GI.git(self.other, 'push', '-q', 'origin', 'trunk', f':{GI.BR}')
        self.assertEqual(self.step()['action'], 'close')
        self.assertEqual(len(self.cards()), 1)
        self.assertEqual(self.final()['merge_sha'], merged)


class OwnerChoice(nv.NoVerdict):
    """A second REJECT that could become a follow-up or root fix waits for the owner (merge|round|park; `round` after 2 hours); others park."""
    for _n in [n for n in vars(nv.NoVerdict) if n.startswith('test_')]:
        locals()[_n] = None
    SOFT = 'BLOCKER: x in tests/t.py (could be a follow-up)\nVERDICT: REJECT'

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(qr.time, 'time', return_value=T.NOW))

    def second(self, output, *others, **state):
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [T.task(chain='c'), *others]}, f)
        self.at_review()
        self.set_state(blockers=['BLOCKER: old'], **state)
        self.finish('t1', 0, output)
        return self.step(), qr.load('t1')

    def asked(self, output=SOFT, *others):
        a, st = self.second(output, *others)
        self.assertEqual((a['action'], st['step'], st['owner_step'], st['owner_question']['options']), ('wait', 'review', 'owner', ['merge', 'round', 'park']))
        return st

    def test_followup_trigger(self):
        self.assertIn('follow-up', self.asked()['owner_question']['why'])

    def test_chain_follower_trigger(self):
        st = self.asked('BLOCKER: hard\nVERDICT: REJECT', T.task('t2', chain='c', after=['t1']), T.task('t9', chain='c', status='done'))
        self.assertIn('chain', st['owner_question']['why'])

    def test_paused_reason_trigger(self):
        st = self.asked('BLOCKER: hard\nVERDICT: REJECT', T.task('t3', status='paused', paused_reason='waits for t1 fix'))
        self.assertIn('paused reason', st['owner_question']['why'])

    def test_plain_reject_still_parks(self):
        a, st = self.second('BLOCKER: hard\nVERDICT: REJECT', T.task('t3', status='done', paused_reason='t1'))
        self.assertEqual(a['action'], 'park')
        self.assertIn('second review still REJECT', a['reason'])

    def test_second_owner_stop_parks(self):
        a, _ = self.second(self.SOFT, owner_asked=True)
        self.assertEqual(a['action'], 'park')

    def choice(self, choice, now=T.NOW):
        self.asked()
        if choice:
            self.assertTrue(qr.answer_owner('t1', choice, 'arthur', 'my  reason'))
        return self.step(now=now), qr.load('t1')

    def last_choice(self, st):
        return [h['detail'] for h in st['history'] if h['event'] == 'owner-choice'][-1]

    def test_merge(self):
        a, st = self.choice('merge', now=T.NOW + 2 * 3600 + 60)
        self.assertEqual((a['action'], st['step']), ('advance', 'merge'))
        self.assertEqual(st['followups'], [{'text': 'FOLLOWUP: x in tests/t.py (could be a follow-up)', 'files': ['tests/t.py'], 'kind': 'blocker'}])
        self.assertEqual(self.last_choice(st), 'merge by owner: my reason')
        self.assertNotIn('owner_step', st)
        self.assertFalse(os.path.exists(qr.owner_file('t1')))

    def test_unmarked_blocker_merged_by_owner_still_opens_card(self):
        st = self.asked('BLOCKER: orchestration/x.py drops the lock, two ticks can double-start a card\nVERDICT: REJECT',
                        T.task('t2', chain='c', after=['t1']))
        self.assertIn('chain', st['owner_question']['why'])
        self.assertTrue(qr.answer_owner('t1', 'merge', 'arthur', 'ship it'))
        a, st = self.step(), qr.load('t1')
        self.assertEqual(a['action'], 'advance')
        self.assertEqual([(f['text'], f['kind']) for f in st['followups']],
                         [('FOLLOWUP: orchestration/x.py drops the lock, two ticks can double-start a card', 'blocker')])
        import requests as rq, shutil, tempfile
        calls, tmp = [], tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        with mock.patch.dict(os.environ, {'AVALON_REQUESTS_DIR': os.path.join(tmp, 'requests')}), \
                mock.patch.object(rq, 'submit', side_effect=lambda rid, *a, **k: calls.append(rid) or {'backlog_id': 'c1'}):
            rq.open_followups(dict(st, merge_sha='abc'), {'id': 't1', 'contract': {'allowed_paths': ['orchestration']}},
                              T.NOW, None, lambda *a: None, lambda *a: None)
            self.assertEqual(len(calls), 1)                      # a real problem the owner merged still gets a card
            self.assertFalse(rq.followups_index_path().exists())

    def test_round(self):
        a, st = self.choice('round')
        self.assertEqual((a['action'], st['step'], st['round']), ('retry', 'build', 2))
        self.assertEqual(st['blockers'], ['BLOCKER: x in tests/t.py (could be a follow-up)'])
        self.assertEqual(self.last_choice(st), 'round by owner: my reason')
        self.assertTrue(st['owner_asked'])

    def test_park(self):
        a, st = self.choice('park')
        self.assertEqual(a['action'], 'park')
        self.assertIn('my reason', a['reason'])
        import owner_questions
        with open(qr._path('t1', ('parked',)), encoding='utf-8') as f:
            run = json.load(f)
        self.assertTrue(owner_questions._he_parked(run))          # the list of what waits for him shows it as put off
        self.assertFalse(owner_questions._he_parked(dict(run, history=run['history'] + [{'event': 'rescue'}, {'event': 'park'}])))

    def test_default_round_after_2h(self):
        a, st = self.choice(None, now=T.NOW + 2 * 3600 - 1)
        self.assertIsNone(a)
        self.assertEqual(st['owner_step'], 'owner')
        a = self.step(now=T.NOW + 2 * 3600)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step']), ('retry', 'build'))
        self.assertIn('round by default', self.last_choice(st))

    def test_bad_choice(self):
        with self.assertRaises(ValueError):
            qr.answer_owner('t1', 'later', 'arthur')

    def test_answer_refused_when_not_waiting(self):
        self.at_review()
        self.assertFalse(qr.answer_owner('t1', 'merge', 'arthur'))
        self.assertFalse(os.path.exists(qr.owner_file('t1')))

    def test_wait_holds_no_live_slot(self):
        import scheduler
        st = self.asked()
        self.assertEqual(scheduler.slot_step(st), 'owner')
        self.assertEqual(scheduler.live_occupants([{'id': 't1'}], {'t1': scheduler.slot_step(st)}, {}), {})

    def test_answer_waits_for_a_free_slot(self):      # no slot is held while waiting: with both slots full, `round` does not dispatch at once
        import owner_wait
        self.asked()
        for qid in ('b1', 'b2'):
            qr.wjson(qr._path(qid), {'id': qid, 'step': 'build', 'round': 1})
        a = self.step(now=T.NOW + 2 * 3600)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['owner_step']), ('wait', 'review', 'owner'))
        self.assertIn('waiting for a live slot', a['reason'])
        self.assertEqual(st['owner_decision']['answer'], 'round')
        self.assertIsNone(owner_wait.pending_step(st, 'running'))
        self.assertFalse(qr.answer_owner('t1', 'merge', 'arthur'))  # the saved decision closes the question on its own
        self.assertFalse(os.path.exists(qr.owner_file('t1')))
        for qid in ('b1', 'b2'):
            os.remove(qr._path(qid))
        a = self.step(now=T.NOW + 2 * 3600 + 60)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['round']), ('retry', 'build', 2))
        self.assertIn('round by default', self.last_choice(st))
        self.assertNotIn('owner_decision', st)

    def test_decide_starts_next_card_beside_the_wait(self):
        import scheduler
        from test_scheduler import q, snap
        s = snap([q('a', state='running'), q('b', state='running'), q('c', 'P1')], running=['a', 'b'], steps={'a': 'owner', 'b': 'build'})
        self.assertEqual(scheduler._running_slots(s, {x['id']: x for x in s['quests']})[2], 1)
        d = scheduler.decide(s, T.CFG)
        self.assertEqual((d['action'], d['quest_id']), ('start', 'c'))

    def test_legacy_parked_wait_resumes_at_chosen_step(self):   # owner fields left by an older version: the resume goes to the given step
        import owner_wait, rescue
        st = self.asked()
        st['step'] = 'parked'
        qr.answer_owner('t1', 'round', 'arthur')
        rescue._move_back(st, 'scope', 'manual resume', T.NOW + 3 * 3600)
        st = qr.load('t1')
        self.assertEqual(owner_wait.step(st), 'scope')
        for k in ('owner_step', 'owner_items', 'owner_since', 'owner_question'):
            self.assertNotIn(k, st)
        self.assertFalse(os.path.exists(qr.owner_file('t1')))

    def test_other_park_clears_the_question(self):
        st = self.asked()
        qr.answer_owner('t1', 'merge', 'arthur')
        with mock.patch('steps.review._owner_slot_full', return_value='2/2'):
            self.step()
        st = qr.load('t1')
        self.assertEqual(st['owner_decision']['answer'], 'merge')
        qr.park(st, 'paused by Arthur', T.NOW + 60)
        for k in ('owner_step', 'owner_items', 'owner_since', 'owner_question', 'owner_decision'):
            self.assertNotIn(k, st)
        self.assertTrue(st['owner_asked'])
        self.assertFalse(os.path.exists(qr.owner_file('t1')))


class OwnerBoard(unittest.TestCase):
    """The board: fields of a card that waits for the owner's choice and of a follow-up card; the endpoint writes the answer file."""
    def test_board_snapshot_fields(self):
        import tempfile, scheduler, quest_board
        from pathlib import Path
        import test_board_schema as B
        tasks = {'p1': B.card('p1'), 'f1': B.card('f1', followup_of='p1'), 'f2': B.card('f2', followup_of='p1', status='done'),
                 'w1': B.card('w1')}
        snap = {'quests': scheduler._quests(list(tasks.values())), 'running': [{'id': 'w1', 'chain': None}],
                'unmerged_count': 0, 'now': B.NOW}
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'quest-runs').mkdir()
            Path(d, 'quest-runs', 'w1.json').write_text(json.dumps({
                'id': 'w1', 'step': 'review', 'owner_step': 'owner', 'owner_since': B.NOW - 60, 'round': 2,
                'owner_question': {'why': 'every remaining blocker could be a follow-up', 'options': ['merge', 'round', 'park'],
                                   'blockers': ['BLOCKER: a', 'FOLLOWUP: b']}}))
            quest_board.publish(d, tasks, snap, B.CFG, [], lambda v, c, t: [(q['id'], 'next') for q in v['quests'] if q['state'] == 'queued'])
            board = json.loads(Path(d, 'quest-board.json').read_text())
        with open(B.SCHEMA_PATH, encoding='utf-8') as f:
            self.assertEqual(B.validate(board, json.load(f)), [])
        cards = {c['id']: c for lane in board['lanes'].values() for c in lane}
        w = next(c for c in board['lanes']['review'] if c['id'] == 'w1')
        self.assertEqual((w['step'], w['owner_question']['blockers'], w['owner_question']['since']), ('owner', ['BLOCKER: a', 'FOLLOWUP: b'], B.NOW - 60))
        self.assertEqual(w['lights']['state'], 'active')
        self.assertEqual(cards['f1']['followup_of'], 'p1')
        self.assertEqual(cards['p1']['followups'], [{'id': 'f1', 'title': 'f1', 'done': False}, {'id': 'f2', 'title': 'f2', 'done': True}])
        self.assertNotIn('owner_question', cards['p1'])
        page = Path(_util.CORE, 'hub-web', 'quest.html').read_text(encoding='utf-8')
        for k in ("'/api/quest-owner'", 'One more round', 'Merge now', 'Park', 'raw.followups', 'raw.followup_of', "if(c.step === 'owner') out.parked.push("):
            self.assertIn(k, page)

    def test_board_and_detail_report_only_open_questions(self):
        import scheduler, tempfile
        from pathlib import Path
        from test_board_schema import CFG, card
        server = _util.load('owner_board_server', f'{_util.CORE}/hub-web/server.py')

        def get(path):
            h = mock.Mock(path=path)
            h.who.return_value = ('owner', True)
            server.Handler.do_GET(h)
            code, body, _ = h._send.call_args.args
            self.assertEqual(code, 200)
            return json.loads(body)

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(server, 'STATE_DIR', tmp), \
                mock.patch.object(server, 'BACKLOG', str(Path(tmp, 'tasks.json'))), \
                mock.patch.object(qr.time, 'time', return_value=T.NOW), mock.patch.object(scheduler, 'load_config', return_value=CFG):
            qr.wjson(server.BACKLOG, {'tasks': [card('w1')]})
            qr.wjson(f'{tmp}/quest-board.json', {'lanes': {'review': [{'id': 'w1', 'step': 'owner'}]}})
            run = {'id': 'w1', 'step': 'review', 'owner_step': 'owner', 'owner_since': T.NOW - 60}
            qr.wjson(f'{tmp}/quest-runs/w1.json', run)
            wait = {'kind': 'owner', 'step': 'owner'}
            for offered in (get('/api/quest-board')['lanes']['review'][0], get('/api/quest/w1')):
                self.assertEqual(offered['waiting_for'], wait)
                self.assertEqual(offered['options'], [])  # owner choices are submitted to the dedicated endpoint

            qr.wjson(f'{tmp}/quest-runs/w1.json', dict(run, owner_decision={'answer': 'round', 'who': 'default'}))
            self.assertIsNone(get('/api/quest-board')['lanes']['review'][0]['waiting_for'])
            self.assertIsNone(get('/api/quest/w1')['waiting_for'])

    def test_endpoint_writes_owner_answer(self):
        import fcntl, io, tempfile
        from pathlib import Path
        server = _util.load('owner_answer_server', f'{_util.CORE}/hub-web/server.py')

        def post(body, user='owner', **headers):
            raw = json.dumps(body).encode()
            h = mock.Mock(path='/api/quest-owner', rfile=io.BytesIO(raw),
                          headers={'Origin': server.ORIGIN, 'X-Avalon': '1', 'Content-Length': str(len(raw)), **headers})
            h.who.return_value = (user, True)
            server.Handler.do_POST(h)
            return h._send.call_args.args[0]
        import scheduler
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(server, 'STATE_DIR', temp), \
                mock.patch.object(server, 'TEST_MODE', False), mock.patch.object(qr.time, 'time', return_value=T.NOW), \
                mock.patch.object(scheduler, 'load_config', return_value={'review': {'owner_default_h': 1}}):
            runs = Path(temp, 'quest-runs')
            runs.mkdir()
            waiting = {'step': 'review', 'owner_step': 'owner'}
            (runs / 'w1.json').write_text(json.dumps(dict(waiting, id='w1', owner_since=T.NOW - 3599)))
            (runs / 'late.json').write_text(json.dumps(dict(waiting, id='late', owner_since=T.NOW - 3600)))
            (runs / 'r1.json').write_text(json.dumps({'id': 'r1', 'step': 'review'}))
            self.assertEqual(post({'quest': 'w1', 'choice': 'merge'}, user='local'), 403)
            self.assertEqual(post({'quest': 'w1', 'choice': 'later'}), 400)
            self.assertEqual(post({'quest': 'r1', 'choice': 'park'}), 409)
            self.assertEqual(post({'quest': 'w1', 'choice': 'merge'}, Origin='https://evil.example'), 403)
            self.assertEqual(post({'quest': 'w1', 'choice': 'merge'}, **{'X-Avalon': '0'}), 403)
            token = 'ghp_' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8'
            self.assertEqual(post({'quest': 'w1', 'choice': 'merge', 'reason': f'use {token}'}), 400)
            self.assertEqual(post({'quest': 'late', 'choice': 'merge'}), 409)
            self.assertFalse((runs / 'owner').exists())
            with open(Path(temp, 'scheduler.lock'), 'a') as lk:          # scheduler mid-tick → 409, nothing written
                fcntl.flock(lk, fcntl.LOCK_EX)
                self.assertEqual(post({'quest': 'w1', 'choice': 'merge'}), 409)
            self.assertFalse((runs / 'owner').exists())
            self.assertEqual(post({'quest': 'w1', 'choice': 'merge', 'reason': ' blockers  are minor '}), 202)
            self.assertEqual(post({'quest': 'w1', 'choice': 'round'}), 409)
            got = json.loads((runs / 'owner' / 'w1.json').read_text())
            self.assertEqual((got['answer'], got['who'], got['reason']), ('merge', 'owner', 'blockers are minor'))


class NeedsScopeTest(unittest.TestCase):
    FORBIDDEN = staticmethod(lambda p: p.startswith(('policies/', '.claude/', 'skills/vault/')) or p in ('policy.json', 'CLAUDE.md'))

    def test_parse_separators_dedupe_last_block(self):
        t = ('NEEDS_SCOPE: old/x.py - stale\nprose\n'
             'NEEDS_SCOPE: tests/a.py \u2014 covers it\nNEEDS_SCOPE: docs/b.md: spec\n'
             'NEEDS_SCOPE: tests/a.py - dup\nNEEDS_SCOPE: hub-web/c.js - ui')
        self.assertEqual(rf.parse_needs_scope(t), [
            {'path': 'old/x.py', 'why': 'stale'}, {'path': 'tests/a.py', 'why': 'covers it'}, {'path': 'docs/b.md', 'why': 'spec'},
            {'path': 'hub-web/c.js', 'why': 'ui'}])
        self.assertEqual(rf.parse_needs_scope(''), [])
        self.assertEqual(rf.parse_needs_scope(None), [])

    def test_quotes_and_blank_lines(self):
        t = ('NEEDS_SCOPE: `a/x.py` - one\n\nNEEDS_SCOPE: "b/y.py": two\n\n\nNEEDS_SCOPE: \'c/z.md\' \u2014 three')
        self.assertEqual([g['path'] for g in rf.parse_needs_scope(t)], ['a/x.py', 'b/y.py', 'c/z.md'])
        self.assertEqual(rf.parse_needs_scope(t)[1]['why'], 'two')

    def test_builder_prose_as_needs_scope_lines(self):
        # builder texts of real cards, rewritten as standard lines
        t = 'NEEDS_SCOPE: tests/test_quest_runner.py \u2014 new case must live here\nNEEDS_SCOPE: hub-web/app.js - button wiring'
        got = rf.parse_needs_scope(t)
        self.assertEqual([g['path'] for g in got], ['tests/test_quest_runner.py', 'hub-web/app.js'])
        allowed = ['orchestration/quest_runner.py']
        self.assertEqual([rf.scope_decision(g['path'], allowed, self.FORBIDDEN) for g in got], ['widen', 'widen'])

    def test_cited_out_of_scope(self):
        r = rf.parse('BLOCKER: breaks orchestration/a.py and tests/t.py and docs/x/y.md\nFOLLOWUP: skills/z.py')
        self.assertEqual(rf.cited_out_of_scope(r, ['orchestration/a.py', 'docs/']), ['tests/t.py'])
        self.assertEqual(rf.cited_out_of_scope(r['blockers'], ['orchestration/*', 'tests/*']), ['docs/x/y.md'])
        self.assertEqual(rf.cited_out_of_scope([], ['a']), [])

    def test_scope_decision_branches(self):
        d = lambda p, a=('orchestration/x.py',): rf.scope_decision(p, list(a), self.FORBIDDEN)
        self.assertEqual(d('policies/a.md'), 'protected')
        self.assertEqual(d('docs/policies/a.md'), 'widen')
        self.assertEqual(d('policy.json', ['tests/t.py']), 'protected')
        self.assertEqual(d('tests/new.py', ['skills/a.py']), 'widen')
        self.assertEqual(d('docs/a.md', ['skills/a.py']), 'widen')
        self.assertEqual(d('orchestration/y.py'), 'widen')
        self.assertEqual(d('hub-web/app.js'), 'widen')
        self.assertEqual(d('orchestration/y.py', ['hub-web/a.js']), 'widen')
        self.assertEqual(d('skills/a/run'), 'other_region')
        self.assertEqual(d('README.md'), 'other_region')


# Real review texts, only the work copy prefix replaced. Links outside the scope: evidence in the first two, the file to change in the third.
_WT = os.path.join(os.path.expanduser(paths.DEFAULTS['WORKTREES']), '')   # prefix of the work copy (below the test HOME)
FA433_R2 = ('BLOCKER: 12-11 的 52893dfb 第二次審查實際 BLOCKER 沒有引用檔案路徑；[測試](' + _WT + 'wt-7713a61a/tests/test_scope_widen.py:279)卻改用自造的 `hub-web/quest.html:88`。推演原文進入 [review.py](' + _WT + 'wt-7713a61a/orchestration/steps/review.py:205)：找不到可放寬的路徑，仍會走到 `second review still REJECT`，因此未完成重播原紀錄並驗證續跑\n'
            'FOLLOWUP: [手動續跑文件](' + _WT + 'wt-7713a61a/docs/manual-resume.md:28)說自動放寬限於既有檔案，'
            '但 builder 的 `NEEDS_SCOPE` 路徑沒有存在性檢查；建議區分 builder 請求與審查引用。\n'
            '白話原因：測試替原始審查加上了原本沒有的檔案位置，因此通過的情境無法證明當時卡住的工作能繼續。\nVERDICT: REJECT\n')   # the BLOCKER line comes from a log excerpt, cut off at its end
FA433_R3 = ('BLOCKER: 以 52893dfb 第二輪未引用路徑的審查紀錄為輸入，[test_scope_widen.py](' + _WT + 'wt-7713a61a/tests/test_scope_widen.py:273) '
            '預期並驗證擱置、保留 `second review still REJECT`，且沒有放寬或繼續執行；這與完成條件要求兩個案例都驗證放寬並繼續執行不符。'
            '這是依測試及 [review.py](' + _WT + 'wt-7713a61a/orchestration/steps/review.py:217) 的流程推演；受唯讀限制，未執行會建立暫存檔的測試。')
EA730_R2 = ('BLOCKER: Codex 退回 Claude 的實作並引用範圍外的 `orchestration/avalon_cli.py:12` 時，放寬範圍會將這筆 `VERDICT: REJECT` 的審查結果記為 `ok`。'
            '實測模型評分把這次退件算成通過，任務時間軸也會顯示「Review accepted」。[quest_runner.py:1806](' + _WT + 'wt-a5bfa934/orchestration/quest_runner.py:1806) '
            '[tune.py:115](' + _WT + 'wt-a5bfa934/orchestration/tune.py:115) [quest.html:1228](' + _WT + 'wt-a5bfa934/hub-web/quest.html:1228)')
# A real first review: only quest_runner.py is in scope. scheduler.py is evidence; engine-files.json is "needed for the fix": change it.
F25F_L7 = ('BLOCKER: 合併前已存在的白名單故障 → `orchestration/quest_runner.py:2302` 建出缺少 `brief` 的 P0 卡 → 用現行設定實測，'
           '`orchestration/scheduler.py:796` 回傳 `brief missing (needs what and see)`，卡無法開工。卡的 `tests/` 範圍也會擋下實際修復所需的 `orchestration/engine-files.json`。')
F25F_ALLOWED = ['orchestration/quest_runner.py', 'tests/test_quest_runner.py', 'tests/test_preexisting_check.py']
B62BB_R1 = ('BLOCKER: 開啟看板時有 1 條執行中、4 條擱置、5 條超過 48 小時的孤兒分支，接著計入數升到門檻 3 條 → '
            '[hub-web/quest.html:1378](' + _WT + 'wt-291e9933/hub-web/quest.html:1378) → 兩次快照都有排除明細，但狀態列在首次載入及後續進入 drain 時都保持空白。')


class ChangeRequestsTest(unittest.TestCase):
    def test_fa433c73_review_link_is_evidence(self):          # a card that changes tests and documents: the fix is inside tests/
        allowed = ['tests/test_scope_widen.py', 'docs/manual-resume.md']
        self.assertEqual(rf.change_requests(FA433_R3, ['tests/test_scope_widen.py', 'orchestration/steps/review.py'], allowed), [])

    def test_fa433c73_0244_review_link_is_evidence(self):    # the BLOCKER is about a test in scope; quest.html and review.py are only evidence
        allowed = ['tests/test_scope_widen.py', 'docs/manual-resume.md']
        r = rf.parse(FA433_R2)
        self.assertEqual((r['verdict'], len(r['blockers'])), ('REJECT', 1))
        self.assertTrue(r['blockers'][0]['text'].startswith('BLOCKER: 12-11 的 52893dfb'))
        files = ['tests/test_scope_widen.py', 'hub-web/quest.html', 'orchestration/steps/review.py']
        self.assertEqual(rf.change_requests(r['blockers'][0]['text'], files, allowed), [])
        self.assertEqual(rf.change_requests(r['followups'][0]['text'], ['docs/manual-resume.md'], allowed), [])

    def test_25f510ca_first_review_line7_asks_for_engine_files(self):
        b = rf.parse(F25F_L7)['blockers'][0]
        self.assertEqual(b['files'], ['orchestration/quest_runner.py', 'orchestration/scheduler.py', 'orchestration/engine-files.json'])
        self.assertEqual(rf.change_requests(b['text'], b['files'], F25F_ALLOWED), ['orchestration/engine-files.json'])
        self.assertEqual(rf.scope_decision('orchestration/engine-files.json', F25F_ALLOWED, lambda p: False), 'widen')   # same area: widen as before

    def test_quoted_return_value_is_not_an_ask(self):
        en = 'BLOCKER: tests/t.py fails; orchestration/a.py returns "value missing" as designed; add the module to orchestration/b.json'
        self.assertEqual(rf.change_requests(en, ['tests/t.py', 'orchestration/a.py', 'orchestration/b.json'], ['tests/t.py']), ['orchestration/b.json'])

    def test_ea730154_page_link_is_evidence(self):
        allowed = ['orchestration/quest_runner.py', 'orchestration/tune.py', 'tests/test_scope_widen.py']
        files = ['orchestration/avalon_cli.py', 'orchestration/quest_runner.py', 'orchestration/tune.py', 'hub-web/quest.html']
        self.assertEqual(rf.change_requests(EA730_R2, files, allowed), [])

    def test_b62bba0b_only_out_of_scope_file_counts(self):    # names only a page outside the scope: the fix can only be there
        allowed = ['orchestration/quest_board.py', 'orchestration/scheduler.py', 'tests/test_quest_board.py']
        self.assertEqual(rf.change_requests(B62BB_R1, ['hub-web/quest.html'], allowed), ['hub-web/quest.html'])

    def test_explicit_ask_next_to_in_scope_file_counts(self):
        allowed = ['tests/t.py']
        for text in ('BLOCKER: tests/t.py fails; orchestration/a.py must change too',
                     'BLOCKER: tests/t.py 失敗 → orchestration/a.py 也要改',
                     'BLOCKER: tests/t.py and orchestration/a.py are both wrong'):
            self.assertEqual(rf.change_requests(text, ['tests/t.py', 'orchestration/a.py'], allowed), ['orchestration/a.py'], text)
        self.assertEqual(rf.change_requests('BLOCKER: tests/t.py fails. see orchestration/a.py:3', ['tests/t.py', 'orchestration/a.py'], allowed), [])
        self.assertEqual(rf.change_requests('x', [], allowed), [])


if __name__ == '__main__':
    unittest.main()
