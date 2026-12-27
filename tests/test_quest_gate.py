"""The start gates decide.gate and scheduler.quota_gate: fake data only, no real state."""
import _util  # noqa: F401  replaces HOME first
import datetime, json, os, shutil, tempfile, time, unittest
from unittest import mock

import decide
import scheduler
from rules import start as rules_start

NOW = 1_800_000_000
H = 3600
CFG = _util.fixture_config('scheduler.json', load=True)


def ag(name='claude', five_used=50, five_in=2 * H, week_used=30, week_in=3 * 86400, at=NOW - 60):
    return {'agent': name, 'ready': True, 'quota': {'checked_at': at, 'windows': [
        {'name': '5h', 'used_pct': five_used, 'resets_at': NOW + five_in},
        {'name': 'week', 'used_pct': week_used, 'resets_at': NOW + week_in}]}}


def roster(*a, at=NOW - 60):
    return {'checked_at': at, 'agents': list(a)}


def gate(window, grade, r, **kw):
    kw.setdefault('events', [])
    kw.setdefault('grades', {})
    kw.setdefault('pol', {})
    kw.setdefault('cfg', CFG)
    with mock.patch.object(decide, '_estimates', return_value=(None, {})), \
         mock.patch.object(decide, 'five_hour_share', return_value=(15.0, 'assumed')):
        return decide.gate('claude', window, grade, now=NOW, roster=r, **kw)


def ev(qid, delta, dirty=False, window='5h'):
    return {'id': qid, 'field': 'ledger', 'ledger': {'dirty': dirty, 'quota_delta_pct': {'claude': {window: delta}}}}


class TestGate(unittest.TestCase):
    def test_seed_pass_and_block_5h(self):
        # 20% left, estimate for dev 6, floor 10: 14 ≥ 10 is left, so it starts; with 15% left, 9 < 10 is blocked, 1 short
        self.assertTrue(gate('5h', 'dev', roster(ag(five_used=80)))['ok'])
        r = gate('5h', 'dev', roster(ag(five_used=85)))
        self.assertFalse(r['ok'])
        self.assertEqual(r['short'], 1.0)
        self.assertIn('claude 5h', r['reason'])
        self.assertIn('short by 1.00', r['reason'])

    def test_grade_seeds(self):
        for grade, est in (('simple', 2), ('dev', 6), ('heavy', 15), ('long', 30)):
            self.assertEqual(gate('5h', grade, roster(ag()))['est'], est)
        self.assertEqual(gate('5h', 'weird', roster(ag()))['est'], 6)      # an unknown grade counts as dev

    def test_floor_ramps_to_zero_before_5h_reset(self):
        r = gate('5h', 'simple', roster(ag(five_used=95, five_in=15 * 60)))       # floor 5; 5 left − 2 = 3 < 5
        self.assertEqual(r['floor'], 5.0)
        self.assertFalse(r['ok'])
        r = gate('5h', 'simple', roster(ag(five_used=97, five_in=60)))            # floor ≈0.33; 3 left − 2 = 1 ≥ 0.33
        self.assertTrue(r['ok'])

    def test_week_floor_linear_and_share(self):
        r = gate('week', 'dev', roster(ag(week_used=90, week_in=84 * H)))         # floor 15 × 0.5 = 7.5; estimate 6 × 15% = 0.9; 10 left − 0.9 ≥ 7.5
        self.assertEqual((r['floor'], r['est'], r['ok']), (7.5, 0.9, True))
        r = gate('week', 'dev', roster(ag(week_used=92, week_in=84 * H)))         # 8 left − 0.9 = 7.1 < 7.5
        self.assertFalse(r['ok'])
        self.assertEqual(r['short'], 0.4)

    def test_measured_p80_after_five_clean_samples(self):
        grades = {f'q{i}': 'dev' for i in range(8)}
        evs = [ev('q0', 1), ev('q1', 2), ev('q2', 3), ev('q3', 4), ev('q4', 10)]
        r = gate('5h', 'dev', roster(ag()), events=evs, grades=grades)
        self.assertEqual((r['est'], r['samples']), (4.0, 5))                       # p80 of 5 samples = the 4th
        # 4 samples are not enough: still the seed value
        self.assertEqual(gate('5h', 'dev', roster(ag()), events=evs[:4], grades=grades)['est'], 6)
        # dirty samples, another grade, another window and an unknown grade do not count
        evs2 = evs[:4] + [ev('q4', 10, dirty=True), ev('q5', 10, window='week'), ev('zz', 10)]
        g2 = dict(grades, q5='dev')
        self.assertEqual(gate('5h', 'dev', roster(ag()), events=evs2, grades=g2)['samples'], 4)
        self.assertEqual(gate('5h', 'heavy', roster(ag()), events=evs, grades=grades)['samples'], 0)

    def test_zero_delta_clean_sample_counts(self):
        # changes of 0, 1, 1, 1, 1 are 5 samples: p80 = 1, and 11.5% left − 1 ≥ 10 may start (the seed value 2 would block)
        grades = {f'q{i}': 'simple' for i in range(5)}
        evs = [ev(f'q{i}', d) for i, d in enumerate((0, 1, 1, 1, 1))]
        r = gate('5h', 'simple', roster(ag(five_used=88.5)), events=evs, grades=grades)
        self.assertEqual((r['est'], r['samples'], r['ok']), (1.0, 5, True))
        self.assertFalse(gate('5h', 'simple', roster(ag(five_used=88.5)), events=evs[:4], grades=grades)['ok'])

    def test_unreadable_never_raises_and_blocks(self):
        for r in (None, {}, {'agents': 'x'}, roster(), roster(ag(at=NOW - 3 * H), at=NOW - 3 * H)):
            res = gate('5h', 'dev', r)
            self.assertFalse(res['ok'], r)
            self.assertTrue(res['reason'])
        bad = ag()
        bad['quota']['windows'][0]['used_pct'] = None
        self.assertFalse(gate('5h', 'dev', roster(bad))['ok'])
        self.assertFalse(decide.gate('claude', '5h', 'dev', now=NOW, cfg=CFG, roster=roster(ag()), events=[{'ledger': 5}, 'x'], grades=7, pol=[])['ok'] is None)

    def test_no_window_is_not_gated(self):
        free = {'agent': 'aistudio', 'ready': True, 'quota': {'windows': []}}
        self.assertTrue(decide.gate('aistudio', '5h', 'dev', now=NOW, cfg=CFG, roster=roster(free), events=[], grades={}, pol={})['ok'])

    def test_stale_window_after_reset_counts_as_fresh(self):
        a = ag(five_used=99, five_in=-60)                                           # past the reset with an old reading: counts as 0%
        self.assertTrue(gate('5h', 'dev', roster(a))['ok'])


class TestQuotaGate(unittest.TestCase):
    def run_gate(self, r, task=None, cfg=None):
        task = task or {'id': 't', 'grade': 'dev'}
        with mock.patch.object(decide, '_estimates', return_value=(None, {})), \
             mock.patch.object(decide, 'five_hour_share', return_value=(15.0, 'assumed')), \
             mock.patch.object(decide, '_quest_events', return_value=[]), mock.patch.object(decide, '_quest_grades', return_value={}), \
             mock.patch.object(decide, 'rjson', return_value={}):
            return scheduler.quota_gate(task, cfg or CFG, NOW, roster=r)

    def test_open_and_blocked_reason_names_vendor_window(self):
        self.assertIsNone(self.run_gate(roster(ag())))
        why = self.run_gate(roster(ag(five_used=90)))
        self.assertIn('claude 5h', why)
        self.assertIn('short by', why)

    def test_only_build_vendor_counts(self):
        # the reviewer (codex) has quota, the builder (claude) has only 5% left: blocked
        r = roster(ag('claude', five_used=95), ag('codex'))
        task = {'id': 't', 'grade': 'simple', 'contract': {'crew': {'build': 'claude', 'review': 'codex'}, 'crew_by': {'by': 'test', 'words': 'pinned on purpose'}}}
        why = self.run_gate(r, task)
        self.assertIn('claude 5h', why)
        # allowed only when codex builds
        task['contract']['crew'] = {'build': 'codex', 'review': 'claude'}
        self.assertIsNone(self.run_gate(r, task))

    def test_stale_window_not_masked_by_fresh_roster(self):
        # the window's own checked_at is 31 minutes old, while the roster and the vendor say now
        a = ag()
        a['quota']['windows'][0]['checked_at'] = NOW - 31 * 60
        why = self.run_gate(roster(a, at=NOW), {'id': 't', 'grade': 'simple'})
        self.assertIn('older than', why)
        self.assertFalse(gate('5h', 'dev', roster(a, at=NOW))['ok'])

    def test_invisible_subscription_quota_blocks(self):
        # codex quota cannot be read (visible False, no windows): blocked; aistudio and local are still allowed
        cx = {'agent': 'codex', 'ready': True, 'quota': {'windows': [], 'visible': False, 'checked_at': NOW}}
        task = {'id': 't', 'grade': 'simple', 'contract': {'crew': {'build': 'codex'}, 'crew_by': {'by': 'test', 'words': 'pinned on purpose'}}}
        why = self.run_gate(roster(cx), task)
        self.assertTrue(why and 'codex' in why and 'unreadable' in why, why)
        for name in ('aistudio', 'local'):
            free = {'agent': name, 'ready': True, 'quota': {'windows': []}}
            self.assertIsNone(self.run_gate(roster(free), {'id': 't', 'grade': 'simple', 'contract': {'crew': {'build': name}, 'crew_by': {'by': 'test', 'words': 'pinned on purpose'}}}))

    def test_unreadable_blocks_with_reason_not_exception(self):
        for r in ({}, {'agents': []}, 'x'):
            why = self.run_gate(r)
            self.assertTrue(why and why.startswith('quota gate'), (r, why))

    def test_exception_becomes_reason(self):
        with mock.patch.object(decide, 'gate', side_effect=RuntimeError('boom')):
            self.assertIn('boom', scheduler.quota_gate({'grade': 'dev'}, CFG, NOW, roster=roster(ag())))

    def test_switch_off(self):
        self.assertIsNone(self.run_gate(roster(ag(five_used=99)), cfg=dict(CFG, quota_gate=False)))

    def test_config_has_gate_seeds(self):
        g = CFG['gate']
        self.assertEqual((g['floor_5h'], g['floor_5h_ramp_min'], g['floor_week'], g['min_samples']), (10, 30, 15, 5))
        self.assertEqual(g['est_5h'], {'simple': 2, 'dev': 6, 'heavy': 15, 'long': 30})



def fixed(vendor='claude', pct=25, until=NOW + 4 * 86400):
    g = dict(CFG['gate'], fixed_floor_week={vendor: {'pct': pct, 'until': until}})
    return dict(CFG, gate=g)


class TestFixedWeekFloor(unittest.TestCase):
    """gate.fixed_floor_week: until `until`, the weekly floor is max(shrinking floor, pct); after it, and for other vendors, nothing changes."""
    def test_blocks_under_pct_at_4d_1d_1h_before_until(self):
        for lead in (4 * 86400, 86400, H):
            cfg = fixed(until=NOW + lead)
            r = gate('week', 'dev', roster(ag(week_used=75, week_in=lead)), cfg=cfg)        # 25 left − 0.9 = 24.1 < 25
            self.assertFalse(r['ok'], lead)
            self.assertEqual(r['floor'], 25.0)
            self.assertEqual(r['fixed_until'], NOW + lead)
            self.assertIn('< floor 25.00', r['reason'])
            self.assertTrue(gate('week', 'dev', roster(ag(week_used=74, week_in=lead)), cfg=cfg)['ok'], lead)   # 26 − 0.9 ≥ 25

    def test_iso_until_with_zone(self):
        until = datetime.datetime.fromtimestamp(NOW + 86400, datetime.timezone(datetime.timedelta(hours=8))).isoformat()
        r = gate('week', 'dev', roster(ag(week_used=75, week_in=86400)), cfg=fixed(until=until))
        self.assertEqual((r['floor'], r['ok']), (25.0, False))
        self.assertIsNone(decide.fixed_floor('claude', NOW, fixed(until='2030-01-01T00:00')))   # no time zone: cannot be read, so it is not applied

    def test_after_until_uses_decaying_floor(self):
        for until in (NOW, NOW - H):
            r = gate('week', 'dev', roster(ag(week_used=75, week_in=84 * H)), cfg=fixed(until=until))
            self.assertEqual((r['floor'], r['ok']), (7.5, True))
            self.assertNotIn('fixed_until', r)

    def test_vendor_without_entry_unchanged(self):
        r = gate('week', 'dev', roster(ag(week_used=90, week_in=84 * H)), cfg=fixed(vendor='codex'))
        self.assertEqual((r['floor'], r['ok']), (7.5, True))

    def test_higher_decaying_floor_wins(self):
        r = gate('week', 'dev', roster(ag(week_used=75, week_in=7 * 86400)), cfg=fixed(pct=10))   # 15 × 1 > 10
        self.assertEqual(r['floor'], 15.0)

    def test_5h_window_not_touched(self):
        self.assertEqual(gate('5h', 'dev', roster(ag(five_used=80)), cfg=fixed())['floor'], 10.0)

    def test_live_config_ships_no_fixed_reserve(self):
        with open(os.path.join(os.path.dirname(decide.__file__), 'scheduler.json'), encoding='utf-8') as f:
            self.assertNotIn('fixed_floor_week', json.load(f)['gate'])

    def test_home_page_line_names_pct_and_end_date(self):
        until = NOW + 86400
        txt = decide.keep_text(0.5, 'policy', until, {'pct': 25.0, 'until': until})
        end = time.strftime('%a %m-%d %H:%M', time.gmtime(until + 8 * H))
        self.assertEqual(txt, f'Kept for you now: 25% (fixed until {end} Taipei)')

    def test_outlook_row_shows_fixed_line_and_caps_usable(self):
        state = tempfile.mkdtemp(prefix='fixed-floor-')
        self.addCleanup(shutil.rmtree, state, True)
        _util.use_fixture_policy(self, decide)
        with open(f'{state}/roster.json', 'w') as f:
            json.dump(roster(ag(week_used=60, week_in=86400, at=NOW)), f)
        with mock.patch.object(decide, 'STATE', state), mock.patch.object(decide, '_estimates', return_value=(None, {})):
            on = next(x for x in decide.outlook(NOW, cfg=fixed(until=NOW + 86400)) if x['agent'] == 'claude')
            off = next(x for x in decide.outlook(NOW, cfg=fixed(until=NOW - 1)) if x['agent'] == 'claude')
        self.assertIn('Kept for you now: 25% (fixed until', on['keep_text'])
        self.assertLessEqual(on['usable'], 15.0)                                           # 100 − 60 − 25
        self.assertNotIn('fixed until', off['keep_text'] or '')
        self.assertNotIn('fixed_floor', off)

    def test_short_by_less_than_a_hundredth_still_blocks(self):
        # 26% left, estimate 1.002%: 24.998% must not be rounded to 25.00% and pass
        cfg = fixed(until=NOW + H)
        with mock.patch.object(decide, '_estimates', return_value=(None, {})), \
             mock.patch.object(decide, 'five_hour_share', return_value=(1.002 / 6 * 100, 'measured')):
            r = decide.gate('claude', 'week', 'dev', now=NOW, roster=roster(ag(week_used=74, week_in=H)), cfg=cfg, events=[], grades={}, pol={})
        self.assertFalse(r['ok'], r['reason'])
        self.assertIn('< floor 25.00', r['reason'])


class TestFallbackBelowFloor(unittest.TestCase):
    """Below a fixed Claude floor the start gate takes the next vendor on the ladder, not only when a reading is missing."""
    def setUp(self):
        import quest_runner as qr
        self.qr = qr
        for obj, name, kw in ((decide, '_estimates', {'return_value': (None, {})}), (decide, 'five_hour_share', {'return_value': (15.0, 'assumed')}),
                              (decide, '_quest_events', {'return_value': []}), (decide, '_quest_grades', {'return_value': {}}),
                              (decide, 'rjson', {'return_value': {}}), (qr, '_crew', {'return_value': ('claude', 'opus')}),
                              (qr, '_ranked', {'side_effect': lambda v, cfg: [(0, f'{v}-top')]}), (qr, '_can_work', {'return_value': True}),
                              # dev/gemini is off in the shipped matrix
                              (rules_start, '_matrix_row', {'return_value': {'gemini': {'value': 'strong', 'resolved_model': None}}})):
            self.enterContext(mock.patch.object(obj, name, **kw))
        self.enterContext(mock.patch.dict(qr.GATED, clear=True))
        self.enterContext(mock.patch.dict(scheduler.FALLBACK, clear=True))
        self.cfg = dict(fixed(until=NOW + 3 * 86400), ladder=dict(CFG.get('ladder') or {}, vendors=['claude', 'gemini']))
        self.task = {'id': 'q1214', 'grade': 'dev'}

    def gate(self, gemini_week_used, **kw):
        r = roster(ag(week_used=75, at=NOW), ag('gemini', five_used=10, week_used=gemini_week_used, at=NOW), at=NOW)
        return scheduler.quota_gate(self.task, self.cfg, NOW, roster=r, **kw)

    def test_fixed_floor_blocks_claude_and_gemini_starts(self):
        self.assertIsNone(self.gate(20))
        alt, model, why = scheduler.FALLBACK.pop('q1214')
        self.assertEqual((alt, model), ('gemini', 'gemini-top'))
        self.assertIn('claude below its floor', why)
        self.assertIn('< floor 25.00', why)
        self.assertNotIn('unreadable', why)
        self.assertEqual(self.qr.GATED.pop('q1214'), 'gemini')

    def test_nobody_with_quota_waits_with_the_original_reason(self):
        why = self.gate(99)
        self.assertTrue(why.startswith('quota gate: claude week:'), why)
        self.assertIn('< floor 25.00', why)
        self.assertNotIn('gemini', why)
        self.assertEqual((dict(scheduler.FALLBACK), dict(self.qr.GATED)), ({}, {}))

    def test_pinned_vendor_never_falls_back(self):
        why = self.gate(20, vendor='claude')
        self.assertTrue(why.startswith('quota gate: claude week:'), why)
        self.assertEqual((dict(scheduler.FALLBACK), dict(self.qr.GATED)), ({}, {}))

    def test_unreadable_without_stale_mark_notes_unreadable_not_floor(self):
        r = roster(ag('gemini', five_used=10, week_used=20, at=NOW), at=NOW)   # claude is not in the roster (not just an old reading)
        self.assertIsNone(scheduler.quota_gate(self.task, self.cfg, NOW, roster=r))
        alt, model, why = scheduler.FALLBACK.pop('q1214')
        self.assertEqual((alt, model), ('gemini', 'gemini-top'))
        self.assertIn('claude quota reading unreadable', why)
        self.assertNotIn('below its floor', why)


class TestFixedFloorOnRetry(unittest.TestCase):
    """A fix round passes the same weekly gate: below the fixed floor Claude is not called; the next vendor gets it, or it waits."""
    def setUp(self):
        import quest_runner as qr
        self.qr = qr
        for obj, name, val in ((decide, '_estimates', (None, {})), (decide, 'five_hour_share', (15.0, 'assumed')),
                               (decide, '_quest_events', []), (decide, '_quest_grades', {}), (decide, 'rjson', {}),
                               (qr, '_matrix_crew', ('claude', 'opus', None, None)), (qr, 'save', None)):
            self.enterContext(mock.patch.object(obj, name, return_value=val))
        self.launch = self.enterContext(mock.patch.object(qr, 'launch'))

    def st(self):
        return {'id': 't1', 'step': 'build', 'round': 1, 'max_rounds': 3, 'history': [], 'grade': 'dev', 'wt': 'wt-00000000',
                'max_diff': 200, 'crew': ['claude', 'opus']}

    def retry(self, used, until):
        r = roster(ag(week_used=used, week_in=H), ag('codex', week_used=10, week_in=H))
        with mock.patch.object(self.qr, '_roster', return_value=r):
            st = self.st()
            return st, self.qr._retry(st, {'id': 't1', 'title': 'x', 'grade': 'dev'}, fixed(until=until), 'build exited 1', NOW)

    def test_retry_does_not_dispatch_claude_inside_reserve(self):
        with mock.patch.object(self.qr, '_can_work', return_value=False):          # no other vendor to change to: wait for quota
            st, a = self.retry(75, NOW + H)
        self.launch.assert_not_called()
        self.assertEqual((a['action'], st['blocked_by']['code']), ('wait', 'quota'))
        self.assertIn('< floor 25.00', next(h['detail'] for h in st['history'] if h.get('event') == 'fixed-reserve'))

    def test_retry_falls_through_to_next_vendor(self):
        with mock.patch.object(self.qr, '_can_work', return_value=True), \
             mock.patch.object(self.qr, '_matrix_crew', side_effect=lambda g, c, v, m: (v, m, None, None)):
            st, a = self.retry(75, NOW + H)
        self.assertEqual(self.launch.call_args[0][1][2], 'codex')
        self.assertEqual(st['crew'][0], 'codex')

    def test_unreadable_quota_does_not_park_retry(self):
        # a node has no roster: the fixed floor must not block there (the main window's gate decides), or node.py run would wait for quota forever
        with mock.patch.object(self.qr, '_roster', return_value={}):
            self.assertIsNone(self.qr._fixed_reserve_short('claude', self.st(), {'grade': 'dev'}, fixed(until=NOW + H), NOW))
            st = self.st()
            self.qr._retry(st, {'id': 't1', 'title': 'x', 'grade': 'dev'}, fixed(until=NOW + H), 'build exited 1', NOW)
        self.assertEqual(self.launch.call_args[0][1][2], 'claude')

    def test_retry_after_until_still_uses_claude(self):
        st, a = self.retry(75, NOW - 1)
        self.assertEqual(self.launch.call_args[0][1][2], 'claude')


if __name__ == '__main__':
    unittest.main()
