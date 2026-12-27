"""The quota watcher (orchestration/quota_watch.py) and hooks/agent-quota.py: each kind of problem has one case with a finding and one normal case
without. State files are in a temporary folder and times are fixed."""
import _util
import datetime, json, os, subprocess, sys, tempfile, types, unittest
from pathlib import Path
from unittest import mock

import quota_watch
import estimate as real_estimate   # Base.setUp replaces sys.modules['estimate'] with a fake; use this one where the real module is needed

NOW = 1_800_000_000
H = 3600
TZ = datetime.timezone(datetime.timedelta(hours=8))


def iso(ts):
    return datetime.datetime.fromtimestamp(ts, TZ).isoformat()


def fake_estimate(with_sanity):
    """A fake estimate module, so the tests do not depend on whether the real one has sanity() (which requires version 2)."""
    m = types.ModuleType('estimate')
    if with_sanity:
        m.sanity = lambda est: [] if est.get('version') == 2 else ['fake sanity: unsupported version']
    return m


def fake_decide(new_api):
    """A fake decide module: planned_refill reads claude-resets.json. The new keep takes `plan` (a weekly window with a plan has no reserve and no
    floor); the old one has no such parameter. Reserve and floor come from the policy and the days to the reset (3 days → f=3/7)."""
    m = types.ModuleType('decide')

    def planned_refill(agent, reset, now, path=None):
        try:
            data = json.loads(Path(path).read_text())
        except (OSError, ValueError, TypeError):
            return None
        for r in data.get('resets') or []:
            p = r.get('planned')
            if r.get('used') or not p:
                continue
            if datetime.datetime.fromisoformat(p['not_before']).timestamp() <= now < datetime.datetime.fromisoformat(r['expires']).timestamp():
                return {'press_when_used_pct': p['press_when_used_pct']}
        return None

    def base(pol, agent, reset, now):
        f = max(0.0, (reset - now) / (7 * 86400))
        return {'reserve': pol['reserve'][agent] * f,
                'floor': max(pol.get('floor_min', 0), pol['floor']['week_left'] * f)}

    m.planned_refill = planned_refill
    if new_api:
        m.keep = lambda pol, agent, reset, now, window='week', plan=None: (
            {'reserve': 0.0, 'floor': 0.0} if plan else base(pol, agent, reset, now))
    else:
        m.keep = lambda pol, agent, reset, now, window='week': base(pol, agent, reset, now)
    return m


class Base(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(sys.modules, {'estimate': fake_estimate(False), 'decide': fake_decide(False)}))
        self.enterContext(mock.patch.object(quota_watch, 'STATE', str(self.root)))
        self.enterContext(mock.patch.object(quota_watch, 'POLICY', str(self.root / 'policy.json')))
        self.enterContext(mock.patch.object(quota_watch, 'DISPATCH', str(self.root / 'dispatch')))

    def write(self, name, data):
        (self.root / name).write_text(data if isinstance(data, str) else json.dumps(data))

    def keys(self, now=NOW):
        return [f['key'] for f in quota_watch.findings(now)]


class TestEstimateAbsurd(Base):
    def est(self, rate, band, status, cost):
        return {'version': 2,
                'pools': {'claude@a': {'windows': {'5h': {'status': status, 'rate': rate, 'band': band}}}},
                'costs': {'claude|write|x': {'pool': 'claude@a', 'tokens': [1, 2, 3], 'n': 9, '5h': cost}}}

    def test_sanity_hook_present_or_absent(self):
        """With sanity() in the estimate module, its findings are added; without it, the built-in checks work alone. Both use fake modules."""
        ok, old = self.est(3.2, 0.8, 'ok', [0.5, 1.2, 2.9]), self.est(3.2, 0.8, 'ok', [0.5, 1.2, 2.9])
        del old['version']
        for with_sanity in (True, False):
            with mock.patch.dict(sys.modules, {'estimate': fake_estimate(with_sanity)}):
                self.write('estimates.json', ok)
                self.assertEqual(self.keys(), [])
                self.write('estimates.json', old)
                self.assertEqual(self.keys(), ['estimate_absurd'] if with_sanity else [])

    def test_bad_shapes_are_skipped_per_entry(self):
        e = self.est(3.2, 0.8, 'ok', [0.5, 1.2, 177502])
        e['pools'].update({'bad-str': 'oops', 'bad-list': [1], 'bad-win': {'windows': 'x'}, 'bad-w2': {'windows': {'5h': 'y'}}})
        e['costs'].update({'bad-cost': 'oops', 'bad-cost2': ['a']})
        self.write('estimates.json', e)
        fs = quota_watch.findings(NOW)
        self.assertEqual([f['key'] for f in fs], ['estimate_absurd'])
        self.assertIn('177502', fs[0]['text'])
        for top in ('pools', 'costs'):                      # even a broken top level raises nothing
            self.write('estimates.json', {top: 'oops'})
            self.assertEqual(quota_watch.estimate_absurd(), [])

    def test_1203_estimate_is_flagged(self):
        self.write('estimates.json', self.est(0.0, 103082, 'shifted', [0, 0, 177502]))
        fs = quota_watch.findings(NOW)
        self.assertEqual([f['key'] for f in fs], ['estimate_absurd'])
        self.assertEqual(fs[0]['level'], 'bad')
        self.assertIn('claude@a 5h', fs[0]['text'])
        self.assertIn('177502', fs[0]['text'])

    def test_sane_estimate_is_quiet(self):
        self.write('estimates.json', self.est(3.2, 0.8, 'ok', [0.5, 1.2, 2.9]))
        self.assertEqual(self.keys(), [])

    def test_missing_file_is_quiet(self):
        self.assertEqual(self.keys(), [])

    def test_units_and_tokens_big_numbers_are_ignored(self):
        e = self.est(3.2, 0.8, 'ok', [0.5, 1.2, 2.9])
        e['costs']['claude|write|x'].update({'units': [500, 12000, 90000], 'tokens': [150000, 400000, 900000]})
        self.write('estimates.json', e)
        self.assertEqual(self.keys(), [])

    def test_fable_week_cost_is_scanned(self):
        e = self.est(3.2, 0.8, 'ok', [0.5, 1.2, 2.9])
        e['costs']['claude|write|x']['fable_week'] = [1, 2, 250]
        self.write('estimates.json', e)
        self.assertEqual(self.keys(), ['estimate_absurd'])


class TestTopUnpicked(Base):
    def picks(self, chosen_for_top=None, n=6, skip='busy'):
        rows = [{'ts': NOW - i * H // 2, 'kind': 'write', 'chosen': chosen_for_top or 'codex', 'top_need': 'claude',
                 'skipped': {'claude': skip}} for i in range(n)]
        self.write('picks.jsonl', '\n'.join(json.dumps(r) for r in rows) + '\n')

    def test_1203_top_quota_never_chosen(self):
        self.picks(skip='cost forecast 177502%')
        fs = quota_watch.findings(NOW)
        self.assertEqual([f['key'] for f in fs], ['top_quota_unpicked'])
        self.assertEqual(fs[0]['level'], 'warn')
        self.assertIn('177502', fs[0]['text'])

    def test_excluded_row_does_not_silence(self):
        rows = [{'ts': NOW - i * H // 2, 'chosen': 'codex', 'top_need': 'claude', 'skipped': {'claude': 'busy'}} for i in range(6)]
        rows.append({'ts': NOW - 100, 'chosen': 'codex', 'top_need': 'claude', 'skipped': {}})
        self.write('picks.jsonl', '\n'.join(json.dumps(r) for r in rows) + '\n')
        fs = quota_watch.findings(NOW)
        self.assertEqual([f['key'] for f in fs], ['top_quota_unpicked'])
        self.assertIn('in 6 picks', fs[0]['text'])

    def test_non_dict_skipped_does_not_raise(self):
        rows = [{'ts': NOW - i * H // 2, 'chosen': 'codex', 'top_need': 'claude', 'skipped': {'claude': 'busy'}} for i in range(6)]
        rows.append({'ts': NOW - 100, 'chosen': 'codex', 'top_need': 'claude', 'skipped': 'oops'})
        self.write('picks.jsonl', '\n'.join(json.dumps(r) for r in rows) + '\n')
        self.assertEqual(self.keys(), ['top_quota_unpicked'])

    def test_picked_once_is_quiet(self):
        self.picks(chosen_for_top='claude')
        self.assertEqual(self.keys(), [])

    def test_too_few_samples_or_no_file_is_quiet(self):
        self.assertEqual(self.keys(), [])
        self.picks(n=4)
        self.assertEqual(self.keys(), [])

    def test_preview_picks_are_not_counted(self):
        rows = [{'ts': NOW - i * H // 2, 'kind': 'write', 'chosen': 'codex', 'top_need': 'claude',
                 'skipped': {'claude': 'busy'}, 'source': 'preview'} for i in range(6)]
        self.write('picks.jsonl', '\n'.join(json.dumps(r) for r in rows) + '\n')
        self.assertEqual(self.keys(), [])                    # only previews: too few samples
        rows += [{'ts': NOW - i * H // 2, 'chosen': 'codex', 'top_need': 'claude', 'skipped': {'claude': 'busy'}, 'source': 'pick'}
                 for i in range(5)]
        self.write('picks.jsonl', '\n'.join(json.dumps(r) for r in rows) + '\n')
        self.assertEqual(self.keys(), ['top_quota_unpicked'])  # the 5 that are not previews count

    def test_old_picks_are_ignored(self):
        self.picks()
        self.assertEqual(self.keys(NOW + 7 * H), [])


class TestStaleAfterReset(Base):
    def roster(self, resets_at, checked_at, group='main'):
        w = {'name': '5h', 'used_pct': 88, 'resets_at': resets_at, 'checked_at': checked_at, 'group': group}
        self.write('roster.json', {'agents': [{'agent': 'claude', 'quota': {'checked_at': checked_at, 'windows': [w]}}]})

    def test_1203_reading_older_than_reset(self):
        self.roster(NOW - 60 * 60, NOW - 2 * H)
        fs = quota_watch.findings(NOW)
        self.assertEqual([f['key'] for f in fs], ['stale_after_reset'])
        self.assertEqual(fs[0]['level'], 'bad')
        self.assertIn('claude 5h reset 60 min ago', fs[0]['text'])

    def test_fresh_reading_after_reset_is_quiet(self):
        self.roster(NOW - 60 * 60, NOW - 5 * 60)
        self.assertEqual(self.keys(), [])

    def test_grace_period_covers_read_gap_and_midnight_pause(self):
        """Readings come every 10 to 25 minutes and pause in quiet hours: none within 45 minutes of a reset is not a problem."""
        self.roster(NOW - 10 * 60, NOW - 2 * H)
        self.assertEqual(self.keys(), [])
        self.roster(NOW - 40 * 60, NOW - 2 * H)
        self.assertEqual(self.keys(), [])
        self.roster(NOW - 46 * 60, NOW - 2 * H)
        self.assertEqual(self.keys(), ['stale_after_reset'])

    def test_reset_at_window_start_read_by_0030_is_quiet(self):
        """A reset right before the quiet window, the next reading 45 minutes later at most: exactly the limit, not reported."""
        reset = datetime.datetime.fromtimestamp(NOW, TZ).replace(hour=22, minute=30, second=0).timestamp()
        self.roster(reset, reset - 10 * 60)
        self.assertEqual(self.keys(reset + 45 * 60), [])

    def test_future_or_other_group_is_quiet(self):
        self.roster(NOW + H, NOW - 2 * H)
        self.assertEqual(self.keys(), [])
        self.roster(NOW - 60 * 60, NOW - 2 * H, group='other')
        self.assertEqual(self.keys(), [])

    def test_model_window_is_warn_others_are_bad_each_reported(self):
        old = NOW - 2 * H
        ws = [{'name': 'fable_week', 'model': 'fable', 'used_pct': 30, 'resets_at': NOW - H, 'checked_at': old},
              {'name': '5h', 'used_pct': 88, 'resets_at': NOW - H, 'checked_at': old}]
        self.write('roster.json', {'agents': [{'agent': 'claude', 'quota': {'windows': ws}}]})
        fs = quota_watch.findings(NOW)
        self.assertEqual([(f['key'], f['level']) for f in fs], [('stale_after_reset', 'warn'), ('stale_after_reset', 'bad')])
        self.assertIn('fable_week', fs[0]['text'])
        self.assertIn('5h', fs[1]['text'])

    def test_falls_back_to_quota_checked_at(self):
        w = {'name': 'week', 'used_pct': 50, 'resets_at': NOW - H}
        self.write('roster.json', {'agents': [{'agent': 'gemini', 'quota': {'checked_at': NOW - 3 * H, 'windows': [w]}}]})
        self.assertEqual(self.keys(), ['stale_after_reset'])


class TestCannotBurnDry(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(sys.modules, {'decide': fake_decide(False)}))   # the old keep (no `plan`); the real decide is not imported
        self.write('policy.json', {'reserve': {'claude': 20}, 'floor': {'week_left': 10}, 'floor_min': 1})
        self.reset_at = NOW + 3 * 86400            # 3 days to the reset: f = 3/7, reserve 8.57, floor 4.29, so it stops at about 87%
        self.write('roster.json', {'agents': [{'agent': 'claude', 'quota': {'checked_at': NOW, 'windows': [
            {'name': 'week', 'used_pct': 60, 'resets_at': self.reset_at, 'checked_at': NOW}]}}]})
        self.write('dispatch', '# no block_threshold here\n')

    def plan(self, press):
        self.write('claude-resets.json', {'resets': [{'kind': 'full', 'expires': iso(NOW + 5 * 86400),
                                                      'planned': {'press_when_used_pct': press, 'not_before': iso(NOW - H)}}]})

    def test_1203_plan_to_100_stops_early(self):
        self.plan(100)
        fs = quota_watch.findings(NOW)
        self.assertEqual([f['key'] for f in fs], ['cannot_burn_dry'])
        self.assertEqual(fs[0]['level'], 'warn')
        self.assertIn('stops at about 87% used', fs[0]['text'])
        self.assertIn('presses the reset at 100%', fs[0]['text'])
        self.assertIn('about 13% would be wasted', fs[0]['text'])

    def test_new_keep_accepts_plan_so_reserve_is_zero(self):
        """The new keep (takes `plan`): a weekly window with a refill plan has no reserve and no floor, so it stops at 100 and wastes nothing."""
        self.plan(100)
        with mock.patch.dict(sys.modules, {'decide': fake_decide(True)}):
            self.write('dispatch', 'def block_threshold(w):\n    return 100\n')
            self.assertEqual(self.keys(), [])
            self.write('dispatch', '# no block_threshold here\n')
            self.assertEqual(self.keys(), ['cannot_burn_dry'])   # no block_threshold: the fixed 95 < 99

    def test_plan_reachable_is_quiet(self):
        self.plan(85)
        self.assertEqual(self.keys(), [])

    def test_no_plan_or_not_yet_or_used_is_quiet(self):
        self.assertEqual(self.keys(), [])
        self.plan(100)
        self.assertEqual(self.keys(NOW - 2 * H), [])          # before not_before
        d = json.loads((self.root / 'claude-resets.json').read_text())
        d['resets'][0]['used'] = True
        self.write('claude-resets.json', d)
        self.assertEqual(self.keys(), [])

    def test_block_threshold_in_dispatch_defers_to_it(self):
        self.write('policy.json', {'reserve': {'claude': 0}, 'floor': {'week_left': 0}, 'floor_min': 1})
        self.plan(100)
        self.assertEqual(self.keys(), ['cannot_burn_dry'])    # the fixed 95: stops at 95 < 99
        self.write('dispatch', 'def block_threshold(w):\n    return 100\n')
        self.assertEqual(self.keys(), [])                     # go by block_threshold: only keep(99) ≥ 99 is left


class TestKeepWithPlan(Base):
    """The new decide.keep takes `plan` (refill plan: reserve=0, floor=0): no finding. The old one is called without `plan`."""
    def fake_decide(self, new_api):
        import types
        m = types.ModuleType('decide')
        m.planned_refill = lambda agent, reset, now, path: {'press_when_used_pct': 100}
        if new_api:
            m.keep = lambda pol, agent, reset, now, window, plan=None: (
                {'reserve': 0.0, 'floor': 0.0} if plan else {'reserve': 8.57, 'floor': 4.29})
        else:
            m.keep = lambda pol, agent, reset, now, window: {'reserve': 8.57, 'floor': 4.29}
        return m

    def run_with(self, new_api):
        self.write('roster.json', {'agents': [{'agent': 'claude', 'quota': {'windows': [
            {'name': 'week', 'used_pct': 60, 'resets_at': NOW + 3 * 86400, 'checked_at': NOW}]}}]})
        self.write('dispatch', 'def block_threshold(w):\n    return 100\n')
        with mock.patch.dict(sys.modules, {'decide': self.fake_decide(new_api)}):
            return quota_watch.cannot_burn_dry(NOW)

    def test_new_keep_with_plan_is_quiet(self):
        self.assertEqual(self.run_with(True), [])

    def test_old_keep_without_plan_param_still_flags(self):
        fs = self.run_with(False)
        self.assertEqual([f['key'] for f in fs], ['cannot_burn_dry'])
        self.assertIn('stops at about 87% used', fs[0]['text'])


class TestBrokenDetectorIsolated(Base):
    def test_one_detector_failure_does_not_stop_others(self):
        self.write('estimates.json', {'version': 2, 'pools': {'p': {'windows': {'5h': {'status': 'ok', 'rate': 500, 'band': 1}}}}})
        with mock.patch.object(quota_watch, 'top_quota_unpicked', side_effect=RuntimeError('boom')):
            self.assertEqual(self.keys(), ['estimate_absurd'])


class TestChecksIntegration(Base):
    def test_check_fails_on_bad_and_passes_on_warn(self):
        import checks
        with mock.patch.object(quota_watch, 'findings', return_value=[{'key': 'a', 'level': 'bad', 'text': 'x'}]):
            self.assertFalse(checks.c_quota_sane()[0])
        with mock.patch.object(quota_watch, 'findings', return_value=[{'key': 'b', 'level': 'warn', 'text': 'y'}]):
            ok, detail = checks.c_quota_sane()
            self.assertTrue(ok)
            self.assertIn('warn: y', detail)
        with mock.patch.object(quota_watch, 'findings', return_value=[]):
            self.assertTrue(checks.c_quota_sane()[0])

    def test_registered_and_not_a_rollback_check(self):
        import checks, deploy_guard
        self.assertIn('quota_sane', [k for k, _, _ in checks.CHECKS])
        self.assertNotIn('quota_sane', deploy_guard.DEFAULT_CHECKS)


def T(m, d, hh, mm):
    """Taipei time 2026-m-d hh:mm → epoch (for fixed data; does not read the clock)."""
    return int(datetime.datetime(2026, m, d, hh, mm, tzinfo=TZ).timestamp())


def R(pool, win, ts, used, resets, agent=None):
    return {'ts': ts, 'pool': pool, 'window': win, 'used': used, 'resets_at': resets, 'agent': agent or pool.split('@')[0], 'env': 'hub'}


CX = 'codex@unknown'
# A copy of real history (Taipei time): Codex was reset twice without a schedule (12/02 12:40→13:05 week and 5h; 12/03 15:25→15:45 week);
# the 5-hour drop on 12/03 was scheduled (resets_at 15:26); plus scheduled resets of claude and antigravity, and broken resets_at.
CODEX_ROWS = [
    R(CX, 'week', T(12, 2, 12, 40), 15, T(12, 8, 22, 9)), R(CX, 'week', T(12, 2, 13, 5), 0, T(12, 9, 12, 59)),
    R(CX, '5h', T(12, 2, 12, 40), 70, T(12, 2, 14, 39)), R(CX, '5h', T(12, 2, 13, 5), 3, T(12, 2, 17, 59)),
    R(CX, 'week', T(12, 2, 13, 30), 2, T(12, 9, 12, 59)), R(CX, 'week', T(12, 3, 15, 25), 69, T(12, 9, 12, 59)),
    R(CX, 'week', T(12, 3, 15, 45), 0, T(12, 10, 15, 45)),
    R(CX, '5h', T(12, 3, 15, 25), 94, T(12, 3, 15, 26)), R(CX, '5h', T(12, 3, 15, 45), 0, T(12, 3, 20, 45)),
]
SCHEDULED_ROWS = [
    R('claude@abc', 'week', T(12, 3, 15, 45), 98, T(12, 3, 16, 0)), R('claude@abc', 'week', T(12, 3, 16, 5), 0, T(12, 10, 16, 0)),
    R('claude@abc', 'fable_week', T(12, 3, 15, 45), 88, T(12, 3, 16, 0)), R('claude@abc', 'fable_week', T(12, 3, 16, 5), 10, T(12, 10, 16, 0)),
    R('antigravity@x', '5h', T(12, 3, 14, 0), 60, T(12, 3, 14, 30)), R('antigravity@x', '5h', T(12, 3, 14, 35), 5, T(12, 3, 19, 30)),
]
BAD_RESETS_ROWS = [
    R('antigravity@x', 'other', T(12, 3, 14, 0), 50, 0), R('antigravity@x', 'other', T(12, 3, 14, 30), 2, 0),
    R('antigravity@y', 'other', T(12, 3, 14, 0), 50, None), R('antigravity@y', 'other', T(12, 3, 14, 30), 2, None),
    R('antigravity@z', 'other', T(12, 3, 14, 0), 50, 3600), R('antigravity@z', 'other', T(12, 3, 14, 30), 2, 3600),   # a value from 1970
]
AFTER = T(12, 3, 16, 10)


class TestUnscheduledResets(unittest.TestCase):
    def test_real_codex_history_gives_exactly_three_events(self):
        ev = quota_watch.unscheduled_resets(CODEX_ROWS + SCHEDULED_ROWS + BAD_RESETS_ROWS)
        self.assertEqual([(e['agent'], e['window'], e['ts']) for e in ev],
                         [('codex', 'week', T(12, 2, 13, 5)), ('codex', '5h', T(12, 2, 13, 5)), ('codex', 'week', T(12, 3, 15, 45))])
        e = ev[-1]
        self.assertEqual((e['pool'], e['prev_ts'], e['used_before'], e['used_after'], e['old_resets_at'], e['new_resets_at'], e['cause']),
                         (CX, T(12, 3, 15, 25), 69, 0, T(12, 9, 12, 59), T(12, 10, 15, 45), 'unknown'))
        self.assertEqual(set(e), {'pool', 'agent', 'window', 'ts', 'prev_ts', 'used_before', 'used_after', 'old_resets_at', 'new_resets_at', 'cause'})

    def test_scheduled_resets_are_not_events(self):
        self.assertEqual(quota_watch.unscheduled_resets(SCHEDULED_ROWS), [])
        self.assertEqual(quota_watch.unscheduled_resets([r for r in CODEX_ROWS if r['window'] == '5h' and r['ts'] >= T(12, 3, 0, 0)]), [])

    def test_missing_or_zero_resets_at_not_flagged(self):
        self.assertEqual(quota_watch.unscheduled_resets(BAD_RESETS_ROWS), [])

    def test_small_drop_and_bad_rows_ignored(self):
        small = [R(CX, 'week', 1000, 10, 900000), R(CX, 'week', 1100, 8, 900000)]
        junk = [None, 'x', {}, {'ts': 'a', 'used': 1}, R(CX, 'week', 1000, 'many', 900000), R(CX, 5, 1000, 9, 900000), {'pool': CX, 'window': 'week'}]
        self.assertEqual(quota_watch.unscheduled_resets(small + junk), [])
        # broken rows in between do not hide the real events
        self.assertEqual(len(quota_watch.unscheduled_resets(junk + CODEX_ROWS)), 3)

    def test_unsorted_input(self):
        self.assertEqual(len(quota_watch.unscheduled_resets(list(reversed(CODEX_ROWS)))), 3)


class TestRecordResets(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.dict(sys.modules, {'estimate': real_estimate}))
        self.enterContext(mock.patch.object(real_estimate, 'HISTORY', str(self.root / 'quota-history.jsonl')))
        self.enterContext(mock.patch.object(quota_watch, 'RESETS', str(self.root / 'quota-resets.jsonl')))
        self.hist = self.root / 'quota-history.jsonl'

    def put_history(self, rows):
        self.hist.write_text(''.join(json.dumps(r) + '\n' for r in rows) + 'not json\n')

    def test_rerun_does_not_duplicate_and_file_is_600(self):
        self.put_history(CODEX_ROWS)
        self.assertEqual(len(quota_watch.record_resets()), 3)
        self.assertEqual(quota_watch.record_resets(), [])
        lines = (self.root / 'quota-resets.jsonl').read_text().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(os.stat(quota_watch.RESETS).st_mode & 0o777, 0o600)

    def test_only_new_events_appended(self):
        self.put_history(CODEX_ROWS[:4])
        self.assertEqual(len(quota_watch.record_resets()), 2)
        self.put_history(CODEX_ROWS)
        new = quota_watch.record_resets()
        self.assertEqual([(e['window'], e['ts']) for e in new], [('week', T(12, 3, 15, 45))])

    def test_events_survive_history_rotation(self):
        self.put_history(CODEX_ROWS)
        quota_watch.record_resets()
        self.hist.write_text('')
        self.assertEqual(len(quota_watch.recent_resets(AFTER)), 3)            # two on 12/02 (about 27 hours ago), one on 12/03: all within 72 hours
        self.assertEqual(len(quota_watch.recent_resets(AFTER, hours=24)), 1)  # only the one on 12/03 is left
        self.assertEqual(len(quota_watch.recent_resets(AFTER, hours=24 * 30)), 3)

    def test_estimate_run_swallows_errors(self):
        with mock.patch.object(quota_watch, 'record_resets', side_effect=RuntimeError('boom')), \
                mock.patch.object(real_estimate, 'ingest'), mock.patch.object(real_estimate, 'estimate', return_value={'pools': {}, 'costs': {}}), \
                mock.patch.object(sys, 'argv', ['estimate.py', 'run']):
            real_estimate.main()                                                  # raises nothing


class TestResetFindings(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(quota_watch, 'RESETS', str(self.root / 'quota-resets.jsonl')))

    def put_events(self, rows):
        (self.root / 'quota-resets.jsonl').write_text(''.join(json.dumps(e) + '\n' for e in quota_watch.unscheduled_resets(rows)))

    def test_info_text_and_window(self):
        self.put_events(CODEX_ROWS)
        fs = [f for f in quota_watch.findings(AFTER) if f['key'] == 'unscheduled_reset']
        self.assertEqual([f['level'] for f in fs], ['info', 'info', 'info'])   # newest first: week 12/03, then the two on 12/02
        self.assertEqual(fs[0]['text'], 'codex week reset early 12/03 15:45 (69% -> 0%, was due 12/09 12:59, now 12/10 15:45; cause unknown)')
        later = T(12, 6, 16, 10)                                              # not shown any more after 72 hours
        self.assertEqual([f for f in quota_watch.findings(later) if f['key'] == 'unscheduled_reset'], [])

    def test_no_file_scans_history_live(self):
        with mock.patch.dict(sys.modules, {'estimate': real_estimate}), mock.patch.object(real_estimate, 'HISTORY', str(self.root / 'h.jsonl')):
            (self.root / 'h.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in CODEX_ROWS))
            self.assertEqual(len(quota_watch.recent_resets(AFTER)), 3)

    def test_info_does_not_fail_or_warn_check(self):
        import checks
        info = {'key': 'unscheduled_reset', 'level': 'info', 'text': 'codex week reset early'}
        with mock.patch.object(quota_watch, 'findings', return_value=[info]):
            ok, detail = checks.c_quota_sane()
        self.assertTrue(ok)
        self.assertIn('info: codex week reset early', detail)
        self.assertNotIn('warn', detail)
        with mock.patch.object(quota_watch, 'findings', return_value=[info, {'key': 'b', 'level': 'warn', 'text': 'y'}]):
            ok, detail = checks.c_quota_sane()
        self.assertTrue(ok)
        self.assertIn('warn: y', detail)
        self.assertIn('info: codex', detail)
        with mock.patch.object(quota_watch, 'findings', return_value=[info, {'key': 'a', 'level': 'bad', 'text': 'x'}]):
            self.assertFalse(checks.c_quota_sane()[0])


class TestEstimateDoesNotCrossReset(unittest.TestCase):
    """The pair of readings on both sides of a reset gives no observation; readings after the reset are used as usual."""
    def obs(self, rows, win):
        import estimate
        return estimate.intervals([r for r in rows if r['window'] == win], [], estimate.cfg({}))

    def test_pair_across_unscheduled_reset_gives_no_observation(self):
        week = [r for r in CODEX_ROWS if r['window'] == 'week' and r['ts'] <= T(12, 2, 13, 5)]
        self.assertEqual(self.obs(week, 'week'), [])                              # 15 → 0, and resets_at changed too
        self.assertEqual(self.obs([r for r in CODEX_ROWS if r['window'] == '5h' and r['ts'] <= T(12, 2, 13, 5)], '5h'), [])

    def test_readings_after_reset_still_usable(self):
        week = [r for r in CODEX_ROWS if r['window'] == 'week' and r['ts'] <= T(12, 2, 13, 30)]    # 15 → 0 → 2 (the same new resets_at)
        o = self.obs(week, 'week')
        self.assertEqual([(x['t0'], x['t1'], x['y']) for x in o], [(T(12, 2, 13, 5), T(12, 2, 13, 30), 2.0)])

    def test_rise_with_moved_resets_at_also_broken(self):
        rows = [R(CX, 'week', 1000, 10, 900000), R(CX, 'week', 1000 + 3600, 14, 900000 + 7200)]    # higher again after a reset: resets_at changed
        self.assertEqual(self.obs(rows, 'week'), [])

    def test_five_hour_share_skips_reset_pairs(self):
        import decide
        rows = []
        for ts, u5, uw, r5, rw in ((1000, 10, 10, 50000, 900000), (2000, 40, 13, 50000, 900000), (3000, 5, 0, 70000, 990000), (4000, 35, 3, 70000, 990000)):
            rows += [R('c@x', '5h', ts, u5, r5, 'c'), R('c@x', 'week', ts, uw, rw, 'c')]
        # before the reset 5h +30 / week +3, after it 5h +30 / week +3; the pair across the reset (40→5, 13→0) does not count: 100 × 6 ÷ 60
        self.assertEqual(decide.five_hour_share('c', est={}, hist=rows), (10.0, 'observed'))


class TestAgentQuotaHook(unittest.TestCase):
    HOOK = f'{_util.CORE}/orchestration/hooks/agent-quota.py'

    def run_hook(self, roster=None, raw=None):
        with tempfile.TemporaryDirectory() as d:
            if roster is not None:
                Path(d, 'roster.json').write_text(raw if raw is not None else json.dumps(roster))
            r = subprocess.run([sys.executable, self.HOOK], input='{"tool_name":"Agent"}', capture_output=True, text=True,
                               env=_util.safe_env(d, AVALON_STATE=d, AVALON_NOW=str(NOW)), timeout=20)
        return r

    def test_summary_with_stale_window(self):
        roster = {'agents': [{'agent': 'claude', 'quota': {'checked_at': NOW - 3 * H, 'windows': [
            {'name': '5h', 'used_pct': 40, 'resets_at': NOW + 2 * H},
            {'name': 'week', 'used_pct': 71, 'resets_at': NOW - H}]}},
            {'agent': 'codex', 'quota': {'windows': [{'name': 'week', 'used_pct': 5, 'resets_at': NOW + 5 * H}]}}]}
        r = self.run_hook(roster)
        self.assertEqual(r.returncode, 0)
        out = json.loads(r.stdout)['hookSpecificOutput']
        self.assertEqual(out['hookEventName'], 'PreToolUse')
        self.assertIn('5h 40% used, resets in', out['additionalContext'])
        self.assertIn('week 71% used (reset passed, reading is stale)', out['additionalContext'])
        self.assertNotIn('codex', out['additionalContext'])

    def text(self, windows, quota_checked=None):
        q = {'windows': windows}
        if quota_checked is not None:
            q['checked_at'] = quota_checked
        return json.loads(self.run_hook({'agents': [{'agent': 'claude', 'quota': q}]}).stdout)['hookSpecificOutput']['additionalContext']

    def test_reset_passed_but_reading_is_newer_shows_normally(self):
        t = self.text([{'name': '5h', 'used_pct': 12, 'resets_at': NOW - H, 'checked_at': NOW - 5 * 60}])
        self.assertIn('5h 12% used', t)
        self.assertNotIn('stale', t)
        t = self.text([{'name': '5h', 'used_pct': 12, 'resets_at': NOW - H}], quota_checked=NOW - 60)   # falls back to the vendor's quota.checked_at
        self.assertNotIn('stale', t)
        t = self.text([{'name': '5h', 'used_pct': 88, 'resets_at': NOW - H, 'checked_at': NOW - 2 * H}], quota_checked=NOW - 60)
        self.assertIn('reset passed, reading is stale', t)    # the window's own checked_at comes first

    def test_missing_or_broken_roster_is_silent_exit_0(self):
        for kw in ({}, {'roster': {}, 'raw': 'not json'}, {'roster': {'agents': []}}):
            r = self.run_hook(**kw)
            self.assertEqual((r.returncode, r.stdout), (0, ''))


if __name__ == '__main__':
    unittest.main()
