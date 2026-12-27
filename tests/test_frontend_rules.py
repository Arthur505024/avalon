"""The life cycle of the front-end rules (orchestration/frontend_rules.py).
- loading: git + local merged, a broken file counts as empty; status and params overrides in the effective rules
- ingest: live rows only, continues at the cursor, no duplicates after the file was cut, no half line lost; hits and their end
- moves: trial→active / retired (not with evidence), active→demoted, demoted→active / retired, retired never returns, reports for design rules
- every change has numbers and a reason in history; automatic thresholds have limits and a cooldown
- conflicts: contradicting params for one probe, duplicate ids, flapping
- propose without duplicates, sync_missed, health and needs_attention, tick survives broken files
Temporary folders (AVALON_FQ_DIR + a fake core) and a fixed now."""
import _util  # noqa: F401  replaces HOME first
import contextlib, io, json, os, shutil, tempfile, unittest
from unittest import mock

import frontend_rules as F

NOW = 1_796_287_353
DAY = 86400


def day_of(ts):
    return F._date(ts)


def mk(rid, **kw):
    r = {'id': rid, 'kind': 'render', 'probe': 'p1', 'params': {}, 'status': 'trial', 'category': 'c',
         'source': {'type': 'review', 'ref': 'x'}, 'created': day_of(NOW - 10 * DAY), 'text': f'rule {rid}'}
    r.update(kw)
    return r


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='fr-test-')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.core = f'{self.tmp}/core'
        self.fq = f'{self.tmp}/fq'
        os.makedirs(f'{self.core}/hub-web/quality')
        os.makedirs(f'{self.core}/memory')
        p = mock.patch.dict(os.environ, {'AVALON_FQ_DIR': self.fq})
        p.start()
        self.addCleanup(p.stop)

    def git(self, *rules):
        with open(f'{self.core}/hub-web/quality/rules.json', 'w') as f:
            json.dump({'version': 1, 'rules': list(rules)}, f)

    def local(self, *rules):
        os.makedirs(self.fq, exist_ok=True)
        with open(f'{self.fq}/rules-local.json', 'w') as f:
            json.dump({'version': 1, 'rules': list(rules)}, f)

    def runs(self, rows, mode='w'):
        os.makedirs(self.fq, exist_ok=True)
        with open(f'{self.fq}/runs.jsonl', mode) as f:
            for r in rows:
                f.write(json.dumps(r) + '\n')

    @staticmethod
    def row(ts, hits, mode='live'):
        return {'ts': ts, 'mode': mode, 'results': [{'id': k, 'status': 'trial', 'hit': v, 'detail': '', 'where': 'index@390x844'} for k, v in hits.items()]}

    def set_rs(self, rid, **kw):
        st = F.state()
        F._rs(st, rid).update(kw)
        F.save_state(st)

    def set_lc(self, **kw):
        st = F.state()
        st['lifecycle'].update(kw)
        F.save_state(st)

    def rs(self, rid):
        return F.state()['rules'][rid]

    def tune(self, now=NOW):
        return F.tune(now, self.core)


class TestLoad(Base):
    def test_merge_git_wins_and_missing_files_are_empty(self):
        self.assertEqual(F.definitions(self.core), {})
        self.git(mk('a', text='git'))
        self.local(mk('a', text='local'), mk('b'))
        d = F.definitions(self.core)
        self.assertEqual(sorted(d), ['a', 'b'])
        self.assertEqual(d['a']['text'], 'git')

    def test_broken_files_are_empty_not_errors(self):
        with open(f'{self.core}/hub-web/quality/rules.json', 'w') as f:
            f.write('{not json')
        os.makedirs(self.fq, exist_ok=True)
        with open(f'{self.fq}/rules-local.json', 'w') as f:
            f.write('[1,2]')
        with open(f'{self.fq}/rules-state.json', 'w') as f:
            f.write('garbage')
        self.assertEqual(F.definitions(self.core), {})
        st = F.state()
        self.assertEqual((st['cursor'], st['rules']), (0, {}))

    def test_effective_state_overrides_status_and_params_per_key(self):
        r = mk('a', status='trial', params={'max': 0, 'min': 1})
        self.assertEqual(F.effective(r, {'rules': {}}), ('trial', {'max': 0, 'min': 1}))
        st = {'rules': {'a': {'status': 'active', 'params': {'max': 2}}}}
        self.assertEqual(F.effective(r, st), ('active', {'max': 2, 'min': 1}))

    def test_fq_dir_is_computed_at_call_time_and_created_private(self):
        F.fq()
        self.assertEqual(os.stat(self.fq).st_mode & 0o777, 0o700)


class TestIngest(Base):
    def test_only_live_rows_count_with_runs_hits_last_hit(self):
        self.runs([self.row(NOW - 300, {'a': True}), self.row(NOW - 200, {'a': False}, mode='fixture'), self.row(NOW - 100, {'a': False})])
        r = F.ingest(NOW)
        self.assertEqual((r['lines'], r['live']), (3, 2))
        a = self.rs('a')
        self.assertEqual((a['runs'], a['hits'], a['last_hit'], a['last_run']), (2, 1, NOW - 300, NOW - 100))

    def test_cursor_reads_only_new_lines(self):
        self.runs([self.row(NOW - 300, {'a': True})])
        F.ingest(NOW)
        F.ingest(NOW)
        self.assertEqual(self.rs('a')['runs'], 1)
        self.runs([self.row(NOW - 200, {'a': False})], mode='a')
        F.ingest(NOW)
        self.assertEqual((self.rs('a')['runs'], F.state()['cursor']), (2, 2))

    def test_truncated_file_recovers_and_dedups_by_ts(self):
        self.runs([self.row(NOW - 300 + i, {'a': False}) for i in range(5)])
        F.ingest(NOW)
        # the file was cut and got one new row: skip old rows by ts, take only the new one
        self.runs([self.row(NOW - 300 + 4, {'a': False}), self.row(NOW - 100, {'a': True})])
        r = F.ingest(NOW)
        self.assertTrue(r['recovered'])
        a = self.rs('a')
        self.assertEqual((a['runs'], a['hits'], F.state()['cursor']), (6, 1, 2))

    def test_partial_last_line_is_not_consumed(self):
        self.runs([self.row(NOW - 300, {'a': False})])
        with open(f'{self.fq}/runs.jsonl', 'a') as f:
            f.write('{"ts": 1, "mode": "li')
        F.ingest(NOW)
        self.assertEqual((self.rs('a')['runs'], F.state()['cursor']), (1, 1))

    def test_bad_lines_are_skipped_without_error(self):
        os.makedirs(self.fq)
        with open(f'{self.fq}/runs.jsonl', 'w') as f:
            f.write('nonsense\n[]\n' + json.dumps(self.row(NOW, {'a': True})) + '\n')
        self.assertEqual(F.ingest(NOW)['live'], 1)

    def test_episodes_count_transitions_and_record_cleared_at(self):
        seq = [True, True, False, True]
        self.runs([self.row(NOW - 1000 + i * 100, {'a': h}) for i, h in enumerate(seq)])
        F.ingest(NOW)
        a = self.rs('a')
        self.assertEqual((a['runs'], a['hits'], a['episodes']), (4, 3, 2))
        self.assertEqual(a['cleared_at'], NOW - 1000 + 200)
        self.assertTrue(a['episode_log'][1]['after_clear'])

    def test_missing_runs_file_is_fine(self):
        self.assertEqual(F.ingest(NOW)['live'], 0)


class TestReports(Base):
    def test_false_positive_counts_and_records_who_and_why(self):
        self.git(mk('a'))
        self.assertEqual(F.false_positive('a', 'not a real overflow', 'review:codex', NOW, core=self.core), 1)
        h = self.rs('a')['history'][-1]
        self.assertEqual((h['by'], h['reason'], h['from'], h['to']), ('review:codex', 'not a real overflow', 'trial', 'trial'))
        with self.assertRaises(ValueError):
            F.false_positive('nope', 'x', 'arthur', NOW, core=self.core)

    def test_hit_report_for_design_rule(self):
        self.git(mk('d', kind='design', probe=None))
        F.hit('d', 'button clipped on talk', 'review:gemini', NOW, core=self.core)
        a = self.rs('d')
        self.assertEqual((a['hits'], a['episodes'], a['last_hit']), (1, 1, NOW))
        self.assertEqual(a['reports'][0]['by'], 'review:gemini')


class TestTune(Base):
    def setUp(self):
        super().setUp()
        self.set_lc(trial_min_runs=2)

    def test_trial_promoted_when_hit_cleared_no_false_positive_and_observed_enough(self):
        self.git(mk('a'))
        self.runs([self.row(NOW - 300 + i * 100, {'a': i < 2}) for i in range(3)])  # hit in two patrols, then clear: somebody fixed it
        F.ingest(NOW)
        ch = self.tune()
        self.assertEqual([(c['id'], c['from'], c['to']) for c in ch], [('a', 'trial', 'active')])
        h = self.rs('a')['history'][-1]
        self.assertEqual((h['from'], h['to'], h['ts']), ('trial', 'active', NOW))
        self.assertIn('2 hits', h['reason'])
        self.assertEqual((h['numbers']['hits'], h['numbers']['false_positives'], h['numbers']['hit_runs'], h['numbers']['confirmed']), (2, 0, 2, True))
        self.assertTrue(10 <= h['numbers']['days'] < 11.1)  # `created` has only the date
        self.assertEqual(F.effective(F.definitions(self.core)['a'], F.state())[0], 'active')

    def test_persistent_hits_without_confirmation_are_not_promoted_until_confirmed(self):
        self.git(mk('a'))
        self.runs([self.row(NOW - 400 + i * 100, {'a': True}) for i in range(4)])  # hits all the time and nobody looked at it
        F.ingest(NOW)
        self.assertEqual(self.tune(), [])
        self.assertEqual(F.confirm('a', 'review:codex', NOW, 'real overflow on talk', core=self.core), 1)
        self.assertEqual(self.tune()[0]['to'], 'active')

    def test_hit_cleared_in_a_single_run_is_not_enough(self):
        self.git(mk('a'))
        self.runs([self.row(NOW - 300 + i * 100, {'a': i == 0}) for i in range(3)])  # hits in a single patrol (may be a glitch of the patrol)
        F.ingest(NOW)
        self.assertEqual(self.rs('a')['hit_runs'], 1)
        self.assertEqual(self.tune(), [])

    def test_trial_with_false_positive_is_not_promoted(self):
        self.git(mk('a'))
        self.set_rs('a', runs=50, hits=3, episodes=1, false_positives=1)
        self.assertEqual(self.tune(), [])

    def test_trial_without_enough_runs_or_days_is_not_promoted(self):
        self.git(mk('a'), mk('b', created=day_of(NOW)))
        self.set_rs('a', runs=1, hits=1, episodes=1)
        self.set_rs('b', runs=50, hits=1, episodes=1)
        self.assertEqual(self.tune(), [])

    def test_quiet_trial_without_evidence_value_is_retired(self):
        self.git(mk('a', created=day_of(NOW - 40 * DAY)))
        self.set_rs('a', runs=200)
        ch = self.tune()
        self.assertEqual(ch[0]['to'], 'retired')
        self.assertEqual(self.rs('a')['history'][-1]['numbers']['runs'], 200)

    def test_quiet_trial_with_evidence_value_stays(self):
        old = day_of(NOW - 40 * DAY)
        self.git(mk('repro', created=old, repro='tests/x.py::T.t'), mk('arthur', created=old, source={'type': 'arthur', 'ref': 'chat'}),
                 mk('missed', created=old, source={'type': 'missed-detection', 'ref': 'm'}))
        for r in ('repro', 'arthur', 'missed'):
            self.set_rs(r, runs=500)
        self.assertEqual(self.tune(), [])

    def test_active_demoted_on_high_false_positive_rate(self):
        self.git(mk('a', status='active'))
        self.set_rs('a', runs=40, hits=4, episodes=2, false_positives=2)
        ch = self.tune()
        self.assertEqual(ch[0]['to'], 'demoted')
        n = self.rs('a')['history'][-1]['numbers']
        self.assertEqual((n['false_positives'], n['episodes'], n['fp_rate']), (2, 2, 1.0))
        self.assertIn('2 false positives / 2 hit events', self.rs('a')['history'][-1]['reason'])

    def test_active_kept_when_few_or_low_rate_false_positives(self):
        self.git(mk('a', status='active'), mk('b', status='active'))
        self.set_rs('a', episodes=5, hits=5, false_positives=1)
        self.set_rs('b', episodes=5, hits=5, false_positives=2)
        self.assertEqual(self.tune(), [])

    def test_false_positive_report_leads_to_demotion_end_to_end(self):
        self.git(mk('a', status='active'))
        self.set_rs('a', episodes=1, hits=1)
        for i in range(2):
            F.false_positive('a', 'wrong', 'reverted', NOW + i, core=self.core)
        self.assertEqual(self.tune(NOW + 10)[0]['to'], 'demoted')

    DEMOTED = [{'ts': NOW - 10 * DAY, 'from': 'active', 'to': 'demoted', 'reason': 'r', 'numbers': {}}]

    def test_demoted_recovers_only_with_new_confirmed_event_and_no_new_false_positive(self):
        self.git(mk('a', status='active'))
        self.set_rs('a', status='demoted', hits=5, hits_base=3, hit_runs=2, false_positives=2, false_positives_base=2, episodes=3, episodes_base=2,
                    confirmations=1, history=self.DEMOTED)
        self.assertEqual(self.tune()[0]['to'], 'active')

    def test_demoted_not_recovered_without_new_event_or_without_confirmation(self):
        self.git(mk('a'), mk('b'))
        # a: only the hit that began before the demotion goes on; no new episode
        self.set_rs('a', status='demoted', hits=5, hits_base=3, hit_runs=2, episodes=2, episodes_base=2, confirmations=1, history=self.DEMOTED)
        # b: a new episode with hits, but no confirmation
        self.set_rs('b', status='demoted', hits=5, hits_base=3, hit_runs=2, episodes=3, episodes_base=2, history=self.DEMOTED)
        self.assertEqual(self.tune(), [])

    def test_continuous_hit_after_demotion_never_returns_to_active(self):
        """A questioned hit that lasts 30 days is no evidence after the demotion, so the rule does not swing back to active."""
        self.git(mk('a', status='active', source={'type': 'arthur', 'ref': 'c'}))
        H = 3600
        self.runs([self.row(NOW - 5 * H + i * H, {'a': True}) for i in range(3)])
        F.ingest(NOW)
        for i in range(2):
            F.false_positive('a', 'not real', 'review:codex', NOW - 1 - i, core=self.core)
        self.assertEqual(self.tune()[0]['to'], 'demoted')
        self.assertTrue(self.rs('a')['episode_log'][-1]['disputed'])
        self.runs([self.row(NOW + k * 6 * H, {'a': True}) for k in range(1, 121)], mode='a')  # 30 days, one hit every 6 hours
        F.ingest(NOW + 30 * DAY)
        a = self.rs('a')
        self.assertEqual((a['hits'], a['disputed_hits'], a['episodes']), (3, 120, 1))
        for d in (8, 15, 30):
            self.assertEqual(self.tune(NOW + d * DAY), [])
        self.assertEqual(self.rs('a')['status'], 'demoted')
        # it returns only after a new episode that began after the demotion and ended again (somebody fixed it)
        t = NOW + 30 * DAY
        self.runs([self.row(t + H, {'a': False}), self.row(t + 2 * H, {'a': True}), self.row(t + 3 * H, {'a': True}), self.row(t + 4 * H, {'a': False})], mode='a')
        F.ingest(t + 5 * H)
        self.assertEqual(self.tune(t + DAY)[0]['to'], 'active')

    def test_demoted_not_recovered_with_new_false_positive_or_too_soon(self):
        self.git(mk('a'), mk('b'))
        self.set_rs('a', status='demoted', hits=5, hits_base=3, false_positives=3, false_positives_base=2,
                    history=[{'ts': NOW - 10 * DAY, 'from': 'active', 'to': 'demoted', 'reason': 'r', 'numbers': {}}])
        self.set_rs('b', status='demoted', hits=5, hits_base=3,
                    history=[{'ts': NOW - 1 * DAY, 'from': 'active', 'to': 'demoted', 'reason': 'r', 'numbers': {}}])
        self.assertEqual(self.tune(), [])

    def test_demoted_retired_when_quiet_for_long_or_false_positives_persist(self):
        old = [{'ts': NOW - 40 * DAY, 'from': 'active', 'to': 'demoted', 'reason': 'r', 'numbers': {}}]
        self.git(mk('quiet'), mk('noisy', source={'type': 'arthur', 'ref': 'c'}), mk('keep', source={'type': 'arthur', 'ref': 'c'}))
        self.set_rs('quiet', status='demoted', history=old)
        self.set_rs('noisy', status='demoted', history=old, false_positives=3)  # false alarms go on: evidence does not help
        self.set_rs('keep', status='demoted', history=old)  # has evidence and is only quiet: stays
        ids = {c['id'] for c in self.tune()}
        self.assertEqual(ids, {'quiet', 'noisy'})

    def test_retired_never_comes_back_automatically(self):
        self.git(mk('a', status='retired'))
        self.set_rs('a', runs=100, hits=50, episodes=50)
        self.assertEqual(self.tune(), [])
        self.assertEqual(F.effective(F.definitions(self.core)['a'], F.state())[0], 'retired')

    def test_design_rule_promoted_through_reported_hits(self):
        self.git(mk('d', kind='design', probe=None))
        self.assertEqual(self.tune(), [])
        F.hit('d', 'clipped', 'review:codex', NOW, core=self.core)
        self.assertEqual(self.tune()[0]['to'], 'active')

    def test_thresholds_come_from_state_not_code(self):
        self.git(mk('a'))
        self.set_rs('a', runs=50, hits=2, hit_runs=2, episodes=1, confirmations=1)
        self.set_lc(trial_min_days=30)  # out of bounds, limited to 14; only 10 days in trial, so still no promotion
        self.assertEqual(self.tune(), [])
        self.set_lc(trial_min_days=1)
        self.assertEqual(len(self.tune()), 1)


class TestSelfTune(Base):
    def promote_then_demote(self, n=1):
        self.set_lc(trial_min_runs=1)
        ids = [f'r{i}' for i in range(n)]
        self.git(*[mk(i) for i in ids])
        for i in ids:
            self.set_rs(i, runs=5, hits=2, hit_runs=2, episodes=1, confirmations=1)
        self.assertEqual(len(F.tune(NOW, self.core)), n)  # → active
        for i in ids:
            self.set_rs(i, false_positives=2)
        return F.tune(NOW + DAY, self.core)  # → demoted

    def test_reversed_promotion_makes_threshold_more_conservative_with_reason(self):
        ch = self.promote_then_demote()
        self.assertEqual(ch[0]['to'], 'demoted')
        st = F.state()
        self.assertEqual(st['lifecycle']['trial_min_days'], F.LIFECYCLE['trial_min_days'] + 1)
        h = st['lifecycle_history'][0]
        self.assertEqual((h['key'], h['from'], h['to'], h['rule']), ('trial_min_days', 3, 4, 'r0'))
        self.assertIn('reversed', h['reason'])

    def test_cooldown_limits_to_one_step_per_period(self):
        self.promote_then_demote(n=2)
        st = F.state()
        self.assertEqual(st['lifecycle']['trial_min_days'], 4)
        self.assertEqual(len(st['lifecycle_history']), 1)

    def test_upper_bound_is_respected(self):
        hi = F.BOUNDS['trial_min_days'][1]
        self.set_lc(trial_min_days=hi)
        self.git(mk('a', created=day_of(NOW - 30 * DAY)))
        self.set_lc(trial_min_runs=1)
        self.set_rs('a', runs=5, hits=2, hit_runs=2, episodes=1, confirmations=1)
        F.tune(NOW, self.core)
        self.set_rs('a', false_positives=2)
        F.tune(NOW + DAY, self.core)
        st = F.state()
        self.assertEqual(st['lifecycle']['trial_min_days'], hi)
        self.assertEqual(st['lifecycle_history'], [])

    def test_reversed_demotion_raises_demote_min_fp(self):
        self.git(mk('a', status='active'))
        self.set_rs('a', status='demoted', hits=5, hits_base=2, hit_runs=2, episodes=1, confirmations=1, false_positives=2, false_positives_base=2,
                    history=[{'ts': NOW - 10 * DAY, 'from': 'active', 'to': 'demoted', 'reason': 'r', 'numbers': {}}])
        self.assertEqual(F.tune(NOW, self.core)[0]['to'], 'active')
        self.assertEqual(F.state()['lifecycle']['demote_min_fp'], F.LIFECYCLE['demote_min_fp'] + 1)

    def test_lifecycle_override_ignores_unknown_or_non_numeric(self):
        st = {'lifecycle': {'trial_min_days': 9, 'bogus': 1, 'demote_min_fp': 'x'}}
        L = F.lifecycle(st)
        self.assertEqual((L['trial_min_days'], L['demote_min_fp']), (9, F.LIFECYCLE['demote_min_fp']))
        self.assertNotIn('bogus', L)


class TestConflicts(Base):
    def test_same_probe_overlapping_pages_contradicting_params(self):
        defs = {'a': mk('a', status='active', params={'max': 0}, pages=['index']), 'b': mk('b', params={'max': 3}, pages=['index', 'talk'])}
        out = F.conflicts(defs, F.state())
        self.assertEqual([(c['type'], c['ids'], c['key'], c['values']) for c in out], [('params', ['a', 'b'], 'max', [0, 3])])

    def test_no_conflict_for_disjoint_pages_viewports_retired_or_other_probe(self):
        defs = {'a': mk('a', params={'max': 0}, pages=['index']), 'b': mk('b', params={'max': 3}, pages=['talk']),
                'c': mk('c', params={'max': 3}, pages=['index'], viewports=['1440x900']), 'd': mk('d', params={'max': 3}, probe='p2'),
                'e': mk('e', params={'max': 3}, status='retired')}
        defs['a']['viewports'] = ['390x844']
        self.assertEqual(F.conflicts(defs, F.state()), [])

    def test_state_params_count_as_effective(self):
        defs = {'a': mk('a', params={'max': 0}), 'b': mk('b', params={'max': 0})}
        st = {'rules': {'b': {'params': {'max': 2}}}}
        self.assertEqual(len(F.conflicts(defs, st)), 1)

    def test_duplicate_id_with_different_content(self):
        self.git(mk('a', text='one'), mk('same'))
        self.local(mk('a', text='two'), mk('same'))
        out = F.conflicts(F.definitions(self.core), F.state())
        self.assertEqual([(c['type'], c['id']) for c in out], [('duplicate-id', 'a')])

    def test_flapping_hit_clear_hit_within_window(self):
        self.git(mk('a', status='active'), mk('calm', status='active'))
        self.runs([self.row(NOW - 6 * 3600 + i * 3600, {'a': h, 'calm': i == 0}) for i, h in enumerate([True, False, True, False, True])])
        F.ingest(NOW)
        fl = F.flapping(F.definitions(self.core), F.state(), NOW)
        self.assertEqual([(f['id'], f['recurrences']) for f in fl], [('a', 2)])
        self.assertEqual(F.conflicts(F.definitions(self.core), F.state(), NOW)[0]['type'], 'flapping')
        self.assertEqual(F.state()['rules']['a']['false_positives'], 0)  # only proposes, adds no false alarm by itself

    def test_flapping_ignores_old_cycles_and_uses_rule_window(self):
        self.git(mk('a', status='active', params={'window_days': 1}))
        self.runs([self.row(NOW - 3 * DAY + i * 3600, {'a': h}) for i, h in enumerate([True, False, True, False, True])])
        F.ingest(NOW)
        self.assertEqual(F.flapping(F.definitions(self.core), F.state(), NOW), [])
        self.assertEqual(len(F.flapping(F.definitions(self.core), F.state(), NOW - 3 * DAY + 5 * 3600)), 1)


class TestPropose(Base):
    def test_design_rule_when_no_probe_and_dedup(self):
        r = F.propose('Buttons look 土, too cramped!', 'arthur', 'chat 2026-12-03', NOW, quote='好土', core=self.core)
        self.assertTrue(r['created'])
        rule = r['rule']
        self.assertEqual((rule['kind'], rule['status'], rule['created'], rule['source']['type'], rule['source']['quote']), ('design', 'trial', day_of(NOW), 'arthur', '好土'))
        self.assertEqual(r['needs'], ['probe', 'repro'])
        self.assertRegex(rule['id'], r'^[a-z0-9-]+$')
        again = F.propose('buttons LOOK 土 too cramped', 'arthur', 'other', NOW + 5, core=self.core)
        self.assertFalse(again['created'])
        self.assertEqual(again['rule']['id'], rule['id'])
        self.assertEqual(len(json.load(open(f'{self.fq}/rules-local.json'))['rules']), 1)

    def test_cjk_only_text_gets_stable_id_and_probe_rule_is_render(self):
        a = F.propose('標題太小', 'review', 'r', NOW, core=self.core)['rule']['id']
        self.assertEqual(a, F.make_id('標題太小'))
        self.assertTrue(a.startswith('rule-'))
        r = F.propose('contrast too low', 'review', 'r', NOW, probe='contrast', params={'min': 4.5}, pages=['index'], category='readability', core=self.core)
        self.assertEqual((r['rule']['kind'], r['rule']['probe'], r['rule']['params'], r['needs']), ('render', 'contrast', {'min': 4.5}, ['repro']))

    def test_proposed_rule_is_visible_to_definitions_and_validates_input(self):
        r = F.propose('x overflows', 'backlog', 'b1', NOW, core=self.core)
        self.assertIn(r['rule']['id'], F.definitions(self.core))
        with self.assertRaises(ValueError):
            F.propose('', 'arthur', 'r', NOW, core=self.core)
        with self.assertRaises(ValueError):
            F.propose('y', 'whim', 'r', NOW, core=self.core)

    def test_existing_git_rule_with_same_id_is_not_duplicated(self):
        rid = F.make_id('same words here')
        self.git(mk(rid, text='Same words, here!'))  # a duplicate only when the normalised text is equal
        self.assertFalse(F.propose('same words here', 'review', 'r', NOW, core=self.core)['created'])
        self.assertFalse(os.path.exists(f'{self.fq}/rules-local.json'))


class TestSyncMissed(Base):
    TABLE = ('| 日期 | Arthur 發現的事 | 訊號 | 偵測器 | 盲點類別 |\n|---|---|---|---|---|\n'
             '| 2026-12-03 | 首頁手機版主按鈕被截斷但主控台沒有任何錯誤所以沒人發現 | s | d | 前端渲染層的盲點 |\n'
             '| 2026-12-02 | reader-app 寫不進資料庫 | s | d | 只看自己內部 |\n'
             '| 2026-12-01 | Tasks page spacing broke on iPad | s | d | FrontEnd layout |\n')

    def test_frontend_rows_become_trial_rules_once(self):
        with open(f'{self.core}/memory/missed-detections.md', 'w') as f:
            f.write('# x\n\n' + self.TABLE)
        made = F.sync_missed(self.core, NOW)
        self.assertEqual(len(made), 2)
        rules = F.definitions(self.core)
        self.assertEqual({r['source']['type'] for r in rules.values()}, {'missed-detection'})
        self.assertTrue(any('2026-12-03' in r['source']['ref'] and '首頁手機版主按鈕被截斷' in r['source']['quote'] for r in rules.values()))
        self.assertFalse(any('reader' in r['text'] for r in rules.values()))
        self.assertEqual(F.sync_missed(self.core, NOW + 10), [])

    def test_row_already_covered_by_a_rule_is_not_proposed_again(self):
        with open(f'{self.core}/memory/missed-detections.md', 'w') as f:
            f.write(self.TABLE)
        self.git(mk('mine', source={'type': 'review', 'ref': 'backlog 2026-12-03', 'quote': '首頁手機版主按鈕被截斷但主控台沒有任何錯誤所以沒人發現'}))
        self.assertEqual(len(F.sync_missed(self.core, NOW)), 1)

    def test_missing_file_is_fine(self):
        self.assertEqual(F.sync_missed(self.core, NOW), [])

    def test_match_length_comes_from_lifecycle(self):
        with open(f'{self.core}/memory/missed-detections.md', 'w') as f:
            f.write(self.TABLE)
        self.set_lc(missed_key_chars=10)
        F.sync_missed(self.core, NOW)
        refs = {r['source']['ref'] for r in F.definitions(self.core).values()}
        self.assertIn('memory/missed-detections.md#2026-12-03|首頁手機版主按鈕被截', refs)


class TestHealth(Base):
    def test_labels_and_needs_attention(self):
        old = day_of(NOW - 60 * DAY)
        self.git(mk('r-catch', status='active', repro='t.py::T.t', category='cat-a'),
                 mk('r-noisy', category='cat-b'),
                 mk('r-quiet', created=old, source={'type': 'arthur', 'ref': 'c'}, category='cat-c'),
                 mk('r-dead', created=old, category='cat-d'),
                 mk('r-unk', probe='nope', created=day_of(NOW - 5 * DAY), category='cat-e'),
                 mk('r-gone', status='retired', category='cat-f'))
        self.set_rs('r-catch', runs=10, hits=3, episodes=3, last_hit=NOW - 2 * DAY)
        self.set_rs('r-noisy', runs=10, hits=1, episodes=1, false_positives=3, last_hit=NOW - DAY)
        h = F.health(NOW, self.core)
        lab = {k: v['labels'] for k, v in h['rules'].items()}
        self.assertEqual(lab['r-catch'], ['catching'])
        self.assertIn('noisy', lab['r-noisy'])
        self.assertIn('quiet', lab['r-quiet'])
        self.assertNotIn('dead', lab['r-quiet'])
        self.assertIn('dead', lab['r-dead'])
        self.assertIn('untested', lab['r-dead'])
        self.assertIn('unknown_probe', lab['r-unk'])
        self.assertEqual(lab['r-gone'], ['retired'])
        self.assertTrue(h['needs_attention'])
        self.assertEqual(h['rules']['r-catch']['days_since_last_hit'], 2.0)
        self.assertTrue(os.path.exists(f'{self.fq}/health.json'))

    def test_catching_label_and_calm_state_needs_no_attention(self):
        self.git(mk('a', status='active', repro='t.py::T.t'))
        self.set_rs('a', runs=10, hits=3, episodes=3, last_hit=NOW - DAY)
        h = F.health(NOW, self.core)
        self.assertEqual(h['rules']['a']['labels'], ['catching'])
        self.assertFalse(h['needs_attention'])
        self.assertEqual((h['conflicts'], h['flapping'], h['arthur']), ([], [], []))

    def test_only_category_existence_goes_to_arthur_with_a_suggestion(self):
        old = day_of(NOW - 60 * DAY)
        self.git(mk('a', created=old, category='x'), mk('b', created=old, category='x'), mk('c', created=old, category='y'))
        h = F.health(NOW, self.core)
        self.assertEqual([a['category'] for a in h['arthur']], ['x'])
        self.assertIn('retire', h['arthur'][0]['suggestion'])
        self.assertTrue(h['needs_attention'])
        self.assertIn('請主人決定', h['markdown'])

    def test_conflicts_and_status_changes_listed_and_proposed_without_probe(self):
        self.git(mk('a', status='active', params={'max': 0}), mk('b', status='active', params={'max': 1}))
        F.propose('looks cheap', 'arthur', 'chat', NOW, core=self.core)
        self.set_rs('a', history=[{'ts': NOW - DAY, 'from': 'trial', 'to': 'active', 'reason': 'caught it', 'numbers': {}},
                                  {'ts': NOW - 30 * DAY, 'from': 'x', 'to': 'trial', 'reason': 'old', 'numbers': {}}])
        h = F.health(NOW, self.core)
        self.assertEqual(len(h['conflicts']), 1)
        self.assertEqual([c['id'] for c in h['changes']], ['a'])
        self.assertEqual(len(h['proposed_without_probe']), 1)
        self.assertTrue(h['needs_attention'])

    def test_markdown_is_short_chinese_summary(self):
        self.git(*[mk(f'r{i}', created=day_of(NOW - 60 * DAY), category=f'c{i}') for i in range(12)])
        md = F.health(NOW, self.core)['markdown']
        self.assertLessEqual(len(md.strip().split('\n')), 20)
        self.assertIn('前端規則健康度', md)

    def test_write_md_only_when_asked(self):
        F.health(NOW, self.core)
        self.assertFalse(os.path.exists(f'{self.core}/hub-web/reviews'))
        F.health(NOW, self.core, write_md=True)
        self.assertTrue(os.path.exists(f'{self.core}/hub-web/reviews/{day_of(NOW)}-frontend-rules-health.md'))


class TestTick(Base):
    def test_works_without_any_rules_file(self):
        self.assertIn('ingest 0 live runs', F.tick(NOW, self.core))

    def test_corrupt_files_do_not_raise(self):
        os.makedirs(self.fq)
        for name in ('rules-state.json', 'runs.jsonl', 'rules-local.json'):
            with open(f'{self.fq}/{name}', 'w') as f:
                f.write('\x00{{{ garbage\n')
        with open(f'{self.core}/hub-web/quality/rules.json', 'w') as f:
            f.write('nope')
        self.assertIsInstance(F.tick(NOW, self.core), str)

    def test_step_errors_are_caught_and_reported(self):
        with mock.patch.object(F, 'ingest', side_effect=RuntimeError('boom')):
            out = F.tick(NOW, self.core)
        self.assertIn('ingest failed: RuntimeError: boom', out)
        self.assertIn('tune 0 changes', out)

    def test_health_runs_weekly_and_writes_file(self):
        out = F.tick(NOW, self.core)
        self.assertIn('health written', out)
        self.assertTrue(os.path.exists(f'{self.core}/hub-web/reviews/{day_of(NOW)}-frontend-rules-health.md'))
        self.assertNotIn('health', F.tick(NOW + DAY, self.core))
        self.assertIn('health written', F.tick(NOW + 8 * DAY, self.core))

    def test_tick_end_to_end_ingest_sync_tune(self):
        self.git(mk('a'))
        self.set_lc(trial_min_runs=2)
        self.runs([self.row(NOW - 300 + i * 100, {'a': i < 2}) for i in range(3)])
        self.assertIn('a trial→active', F.tick(NOW, self.core))


class TestCli(Base):
    def run_cli(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = F.main(list(argv), core=self.core)
        return code, buf.getvalue()

    def test_propose_list_and_conflicts_commands(self):
        code, out = self.run_cli('propose', '--text', 'hero too small', '--source-type', 'arthur', '--ref', 'chat')
        self.assertEqual(code, 0)
        self.assertIn('created', out)
        self.assertIn('needs: probe, repro', out)
        code, out = self.run_cli('list', '--json')
        self.assertEqual(json.loads(out)[0]['status'], 'trial')
        self.assertEqual(self.run_cli('conflicts')[1].strip(), 'no conflicts')

    def test_fp_on_unknown_rule_is_an_error_not_a_traceback(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, _ = self.run_cli('fp', 'ghost', '--reason', 'x')
        self.assertEqual(code, 1)


class TestConfirmAndTriage(Base):
    def test_confirm_records_who_and_hit_report_counts_as_confirmation(self):
        self.git(mk('a'), mk('d', kind='design', probe=None))
        self.assertEqual(F.confirm('a', 'review:grok', NOW, 'seen on talk', core=self.core), 1)
        h = self.rs('a')['history'][-1]
        self.assertEqual((h['type'], h['by'], h['reason'], h['from'], h['to']), ('confirm', 'review:grok', 'seen on talk', 'trial', 'trial'))
        F.hit('d', 'clipped', 'arthur', NOW, core=self.core)
        self.assertEqual(self.rs('d')['confirmations'], 1)
        with self.assertRaises(ValueError):
            F.confirm('ghost', 'arthur', NOW, core=self.core)

    def test_confirm_cli(self):
        self.git(mk('a'))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = F.main(['confirm', 'a', '--by', 'review:grok', '--detail', 'real'], core=self.core)
        self.assertEqual(code, 0)
        self.assertEqual(self.rs('a')['confirmations'], 1)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(F.main(['confirm', 'ghost'], core=self.core), 1)

    def unconfirmed_setup(self, first_hit_days=8, **kw):
        self.git(mk('a'))
        self.set_rs('a', runs=200, hits=50, hit_runs=50, episodes=1, in_hit=True, last_hit=NOW - 3600, first_hit=NOW - first_hit_days * DAY, **kw)

    def test_persistent_unconfirmed_trial_rule_needs_triage(self):
        self.unconfirmed_setup()
        h = F.health(NOW, self.core)
        self.assertEqual(h['unconfirmed'], ['a'])
        self.assertIn('unconfirmed', h['rules']['a']['labels'])
        self.assertTrue(h['needs_attention'])
        self.assertIn('needs triage: confirm or report false positive', h['markdown'])
        self.assertLessEqual(len(h['markdown'].strip().split('\n')), 20)
        F.confirm('a', 'arthur', NOW, core=self.core)
        h = F.health(NOW + 1, self.core)
        self.assertEqual(h['unconfirmed'], [])
        self.assertFalse(h['needs_attention'])

    def test_not_unconfirmed_when_recent_or_false_positive_reported(self):
        self.unconfirmed_setup(first_hit_days=2)
        self.assertEqual(F.health(NOW, self.core)['unconfirmed'], [])
        self.set_rs('a', first_hit=NOW - 8 * DAY, false_positives=1)
        self.assertEqual(F.health(NOW, self.core)['unconfirmed'], [])

    def test_cleared_hit_event_counts_as_confirmation_for_triage(self):
        self.unconfirmed_setup(episode_log=[{'start': NOW - 7 * DAY, 'end': NOW - 6 * DAY, 'after_clear': False}])
        self.assertEqual(F.health(NOW, self.core)['unconfirmed'], [])


class TestStorm(Base):
    def test_all_rules_hitting_in_one_run_is_suspect_and_not_counted(self):
        ids = ['a', 'b', 'c', 'd']
        self.git(*[mk(i) for i in ids])
        self.runs([self.row(NOW - 300, dict.fromkeys(ids, True)), self.row(NOW - 200, dict.fromkeys(ids, True))])
        r = F.ingest(NOW, self.core)
        self.assertEqual((r['live'], r['suspect']), (2, 2))
        st = F.state()
        self.assertEqual((st['rules'], st['suspect_runs'], st['suspect_last']), ({}, 2, NOW - 200))
        self.runs([self.row(NOW - 100, {'a': True, 'b': True, 'c': True, 'd': False})], mode='a')
        F.ingest(NOW, self.core)
        self.assertEqual((self.rs('a')['hits'], self.rs('a')['episodes'], F.state()['suspect_runs']), (1, 1, 2))
        h = F.health(NOW, self.core)
        self.assertEqual(h['suspect_runs']['count'], 2)
        self.assertIn('疑似巡檢故障', h['markdown'])

    def test_retired_and_too_few_rules_do_not_make_a_storm(self):
        self.git(mk('a'), mk('b'), mk('c'), mk('e', status='retired'))  # only 3 effective rules < storm_min_rules
        self.runs([self.row(NOW - 100, dict.fromkeys(['a', 'b', 'c', 'e'], True))])
        self.assertEqual(F.ingest(NOW, self.core)['suspect'], 0)
        self.assertEqual(self.rs('a')['hits'], 1)

    def test_storm_thresholds_come_from_state(self):
        ids = ['a', 'b', 'c']
        self.git(*[mk(i) for i in ids])
        self.set_lc(storm_min_rules=3)
        self.runs([self.row(NOW - 100, dict.fromkeys(ids, True))])
        self.assertEqual(F.ingest(NOW, self.core)['suspect'], 1)


class TestSafety(Base):
    def hold_lock(self):
        import fcntl
        os.makedirs(self.fq, exist_ok=True)
        fd = open(f'{self.fq}/.lock', 'a')
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.addCleanup(fd.close)
        return fd

    def test_locked_state_means_no_write_tick_skips_and_cli_fails(self):
        self.git(mk('a'))
        self.set_lc(lock_wait_seconds=0.2)
        self.runs([self.row(NOW - 100, {'a': True})])
        fd = self.hold_lock()
        with self.assertRaises(F.LockTimeout):
            F.false_positive('a', 'x', 'arthur', NOW, core=self.core)
        out = F.tick(NOW, self.core)
        self.assertIn('skipped: state locked', out)
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(F.main(['confirm', 'a'], core=self.core), 1)
        self.assertIn('locked', err.getvalue())
        st = F.state()
        self.assertEqual((st['rules'], st['cursor']), ({}, 0))  # nothing was written
        fd.close()
        self.assertEqual(F.false_positive('a', 'x', 'arthur', NOW, core=self.core), 1)

    def test_corrupt_state_is_moved_aside_not_overwritten_and_reported(self):
        self.git(mk('a'))
        os.makedirs(self.fq)
        with open(f'{self.fq}/rules-state.json', 'w') as f:
            f.write('{"rules": {"a": {"hits": 99')  # a broken file, written only halfway
        self.assertIn('state_recovered', F.tick(NOW, self.core))
        moved = [p for p in os.listdir(self.fq) if p.startswith('rules-state.json.corrupt-')]
        self.assertEqual(len(moved), 1)
        self.assertEqual(open(f'{self.fq}/{moved[0]}').read(), '{"rules": {"a": {"hits": 99')
        self.assertEqual(F.state()['state_recovered']['moved_to'], moved[0])

    def test_read_only_calls_do_not_touch_a_corrupt_state_file(self):
        os.makedirs(self.fq)
        with open(f'{self.fq}/rules-state.json', 'w') as f:
            f.write('garbage')
        F.state()
        self.assertEqual(os.listdir(self.fq), ['rules-state.json'])

    def test_health_reports_state_recovered_and_keeps_at_most_three_copies(self):
        self.git(mk('a'))
        os.makedirs(self.fq)
        for i in range(5):
            with open(f'{self.fq}/rules-state.json', 'w') as f:
                f.write(f'garbage {i}')
            F.tune(NOW, self.core)
        self.assertEqual(len([p for p in os.listdir(self.fq) if '.corrupt-' in p]), 3)
        with open(f'{self.fq}/rules-state.json', 'w') as f:
            f.write('garbage again')
        h = F.health(NOW, self.core)
        self.assertTrue(h['state_recovered'])
        self.assertIn('state_recovered', h['markdown'])

    def test_corrupt_local_rules_are_kept_and_not_overwritten_by_propose(self):
        os.makedirs(self.fq)
        with open(f'{self.fq}/rules-local.json', 'w') as f:
            f.write('[1, 2')
        r = F.propose('hero too small', 'arthur', 'chat', NOW, core=self.core)
        self.assertTrue(r['created'])
        moved = [p for p in os.listdir(self.fq) if p.startswith('rules-local.json.corrupt-')]
        self.assertEqual(len(moved), 1)
        self.assertEqual(open(f'{self.fq}/{moved[0]}').read(), '[1, 2')
        self.assertEqual([x['id'] for x in json.load(open(f'{self.fq}/rules-local.json'))['rules']], [r['rule']['id']])
        self.assertEqual(F.state()['state_recovered']['file'], 'rules-local.json')

    def test_ingest_skips_oversize_and_non_json_lines_and_counts_them(self):
        self.set_lc(max_line_bytes=300)
        self.runs([self.row(NOW - 300, {'a': False})])
        with open(f'{self.fq}/runs.jsonl', 'a') as f:
            f.write('x' * 5000 + '\n' + 'not json\n')
        self.runs([self.row(NOW - 100, {'a': True})], mode='a')
        r = F.ingest(NOW, self.core)
        self.assertEqual((r['lines'], r['live'], r['skipped']), (4, 2, 2))
        st = F.state()
        self.assertEqual((st['cursor'], st['skipped_lines'], self.rs('a')['runs']), (4, 2, 2))
        self.assertNotIn('bad lines', F.tick(NOW, self.core))  # old lines are not counted twice
        self.assertEqual(F.state()['skipped_lines'], 2)

    def test_ingest_does_not_read_the_whole_file_at_once(self):
        self.runs([self.row(NOW - 100, {'a': False})])
        real_open = open
        reads = []

        class Spy:
            def __init__(self, f):
                self.f = f

            def __enter__(self):
                self.f.__enter__()
                return self

            def __exit__(self, *a):
                return self.f.__exit__(*a)

            def read(self, *a):
                reads.append(a)
                return self.f.read(*a)

            def readline(self, *a):
                return self.f.readline(*a)

        def spy_open(path, *a, **k):
            f = real_open(path, *a, **k)
            return Spy(f) if str(path).endswith('runs.jsonl') else f

        with mock.patch('builtins.open', spy_open):
            self.assertEqual(F.ingest(NOW, self.core)['live'], 1)
        self.assertEqual(reads, [])

    def test_tick_signature_and_return_type(self):
        import inspect
        sig = inspect.signature(F.tick)
        self.assertEqual(list(sig.parameters), ['now', 'core'])
        self.assertIs(sig.parameters['core'].default, F.CORE)
        with mock.patch.object(F, 'ingest', side_effect=RuntimeError('x' * 500)):
            out = F.tick(NOW, self.core)
        self.assertIsInstance(out, str)
        self.assertLessEqual(len(out), 240)
        self.assertIsInstance(F.tick(NOW + 1, self.core), str)


class TestIdAndLimits(Base):
    def test_id_collision_with_different_text_makes_a_new_rule(self):
        text = 'alpha beta gamma'
        self.git(mk(F.make_id(text), text='something completely different'))
        r = F.propose(text, 'review', 'r', NOW, core=self.core)
        self.assertTrue(r['created'])
        self.assertNotEqual(r['rule']['id'], F.make_id(text))
        self.assertEqual(r['rule']['text'], text)
        self.assertFalse(F.propose('Alpha, beta GAMMA', 'review', 'r2', NOW, core=self.core)['created'])

    def test_second_collision_gets_longer_hash_then_a_sequence_number(self):
        text = 'alpha beta gamma'
        self.git(mk(F.make_id(text), text='x1'), mk(F.make_id(text, 12), text='x2'), mk(F.make_id(text, 40), text='x3'))
        rid = F.propose(text, 'review', 'r', NOW, core=self.core)['rule']['id']
        self.assertEqual(rid, F.make_id(text, 40) + '-2')

    def test_bounds_come_from_state_and_overrides_are_clamped_and_reported(self):
        self.set_lc(trial_min_days=30)
        self.assertEqual(F.lifecycle(F.state())['trial_min_days'], 14)
        self.git(mk('a'))
        h = F.health(NOW, self.core)
        self.assertEqual([(x['key'], x['value'], x['clamped_to']) for x in h['lifecycle_clamped']], [('trial_min_days', 30, 14)])
        st = F.state()
        st['lifecycle_bounds'] = {'trial_min_days': [1, 30, 1], 'demote_min_fp': 'bad'}
        F.save_state(st)
        st = F.state()
        self.assertEqual(F.lifecycle(st)['trial_min_days'], 30)
        self.assertEqual(F.bounds(st)['trial_min_days'], (1, 30, 1))
        self.assertEqual(F.bounds(st)['demote_min_fp'], F.BOUNDS['demote_min_fp'])

    def test_self_tune_respects_overridden_bounds(self):
        st = F.state()
        st['lifecycle_bounds'] = {'trial_min_days': [1, 3, 1]}
        F.save_state(st)
        self.set_lc(trial_min_runs=1)
        self.git(mk('a'))
        self.set_rs('a', runs=5, hits=2, hit_runs=2, episodes=1, confirmations=1)
        F.tune(NOW, self.core)
        self.set_rs('a', false_positives=2)
        F.tune(NOW + DAY, self.core)
        self.assertEqual(F.state()['lifecycle_history'], [])  # the default 3 is already at the limit 3

    def test_history_limit_and_lock_wait_come_from_lifecycle(self):
        self.git(mk('a'))
        self.set_lc(history_limit=3)
        for i in range(6):
            F.confirm('a', 'arthur', NOW + i, f'n{i}', core=self.core)
        self.assertEqual([e['reason'] for e in self.rs('a')['history']], ['n3', 'n4', 'n5'])
        self.assertIn('lock_wait_seconds', F.LIFECYCLE)
        self.assertIn('missed_key_chars', F.LIFECYCLE)


if __name__ == '__main__':
    unittest.main()
