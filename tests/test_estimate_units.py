"""Weighted units and safety checks of the estimate (estimate.py): units(), old and new ledger rows, no absurd costs from a shifted window
with r≈0 and a huge band, the limit in cost(), sanity(), a new reading right after a reset, weights_check. Temporary HOME, fixed time."""
import _util  # noqa: F401  replaces HOME first
import copy, json, os, random, unittest
from unittest import mock

import estimate as E
from test_estimate import EstCase, Sim, T0, HOUR, DAY

USAGE = {'input': 1000, 'output': 100, 'thinking': 50, 'cache_write': 400, 'cache_read': 10000}


class TestUnits(EstCase):
    def test_usage_row_is_weighted_by_kind_and_model(self):
        u, split = E.units({'model': 'claude-sonnet-4', 'usage': USAGE})
        self.assertTrue(split)
        self.assertAlmostEqual(u, 1000 + 5 * 100 + 5 * 50 + 1.25 * 400 + 0.1 * 10000)         # 3250
        self.assertAlmostEqual(E.units({'model': 'Claude-HAIKU-4', 'usage': USAGE})[0], 3250 / 3)
        self.assertAlmostEqual(E.units({'model': 'claude-opus-4', 'usage': USAGE})[0], 3250 * 5 / 3)
        self.assertAlmostEqual(E.units({'model': 'fable-5', 'usage': {'output': 10}})[0], 50 * 5 / 3)     # missing keys count as 0
        self.assertEqual(E.units({'model': 'gemini-3-pro', 'usage': {'input': 100}})[0], 100)          # 1.0 for other vendors

    def test_same_tokens_haiku_lt_sonnet_lt_opus(self):
        for extra in ({'usage': {'input': 5000}}, {'tokens': 5000}):
            us = [E.units(dict(extra, model=m))[0] for m in ('haiku', 'sonnet', 'opus')]
            self.assertTrue(us[0] < us[1] < us[2], us)

    def test_legacy_row_has_no_split(self):
        self.assertEqual(E.units({'model': 'sonnet', 'tokens': 1234}), (1234.0, False))
        self.assertAlmostEqual(E.units({'model': 'haiku', 'tokens': 900})[0], 300)
        self.assertEqual(E.units({'model': 'sonnet'}), (None, False))

    def test_jobs_and_intervals_use_units(self):
        rows = [{'to': 'claude', 'env': 'hub', 'ts': T0 + 500, 'seconds': 400, 'model': 'haiku', 'usage': {'input': 3e5}},
                {'to': 'claude', 'env': 'hub', 'ts': T0 + 9000, 'seconds': 100, 'model': 'sonnet', 'tokens': 777}]
        with open(E.LEDGER, 'w') as f:
            f.writelines(json.dumps(r) + '\n' for r in rows)
        js = E.jobs()
        self.assertEqual([j['split'] for j in js], [True, False])
        self.assertAlmostEqual(js[0]['units'], 1e5)
        self.assertEqual(js[1]['tokens'], 777)
        rd = [{'ts': T0, 'used': 10, 'resets_at': T0 + 5 * HOUR, 'window': '5h'}, {'ts': T0 + 600, 'used': 20, 'resets_at': T0 + 5 * HOUR, 'window': '5h'}]
        o = E.intervals(rd, js, E.cfg({}))[0]
        self.assertAlmostEqual(o['x'], 1.0)                       # weighted units / 100,000
        self.assertAlmostEqual(o['xr'], 3.0)                      # unweighted tokens / 100,000
        self.assertTrue(o['split'])

    def test_estimate_records_unit_assumption(self):
        sim = Sim(days=2)
        self.load_sim(sim)
        est = E.estimate(now=sim.end)
        self.assertEqual(est['version'], 2)
        self.assertTrue(est['unit']['assumed'])
        self.assertEqual(est['unit']['kind_weights']['output'], 5.0)
        w = self.pool(est)['windows']['5h']
        self.assertIsNone(w['weights_check']['holds'])             # the simulated ledger has only old rows, without split
        self.assertEqual(E.sanity(est), [])


class TestBasis(EstCase):
    """Each window uses one basis (split / legacy); old and new ledger rows never mix in one regression."""
    RUNS = {}

    def reset(self):
        for p in (E.HISTORY, E.LAST, E.LEDGER, E.OUT, E.PREDS):
            if os.path.exists(p):
                os.remove(p)

    def run_sim(self, n_split, seed=21):
        """The records of Sim with the last n_split in the new form (usage.input = tokens: same units, other form). Returns (est, (obs, prior) of
        all fits). The same arguments give the same result (fixed seed and clock) in about 1 second: tests share it and get a copy."""
        if (n_split, seed) not in self.RUNS:
            self.RUNS[n_split, seed] = self._run_sim(n_split, seed)
        return copy.deepcopy(self.RUNS[n_split, seed])

    def _run_sim(self, n_split, seed):
        self.reset()
        sim = Sim(seed=seed, days=10)
        jobs = sorted(sim.jobs, key=lambda j: j['ts'])
        cut = len(jobs) - n_split
        sim.jobs = [dict(j, usage={'input': j['tokens']}) if i >= cut else j for i, j in enumerate(jobs)]
        for j in sim.jobs:
            if 'usage' in j:
                del j['tokens']
        self.load_sim(sim)
        real, calls = E.fit, []

        def rec(obs, hl, prior=None, *a, **k):
            calls.append((list(obs), prior))
            return real(obs, hl, prior, *a, **k)
        with mock.patch.object(E, 'fit', rec), mock.patch.object(E, 'legacy_prior', lambda agents: {'5h': (5.0, 5.0), 'week': (0.8, 0.8)}):
            est = E.estimate(now=sim.end)
        return est, calls

    def test_mixed_ledger_with_few_new_rows_is_legacy_and_equals_all_legacy(self):
        est_all, _ = self.run_sim(0)
        est_mix, calls = self.run_sim(1)                         # only 1 new row: split observations < min_token_samples
        for wn in ('5h', 'week'):
            a, b = self.pool(est_all)['windows'][wn], self.pool(est_mix)['windows'][wn]
            self.assertEqual((a['basis'], b['basis']), ('legacy', 'legacy'))
            for k in ('rate', 'band', 'samples', 'token_samples', 'other_per_hour'):
                self.assertEqual(a[k], b[k], (wn, k))
        self.assertEqual(est_all['costs']['claude|review|m1'], est_mix['costs']['claude|review|m1'])
        self.assertTrue(any(p is not None for _, p in calls))    # legacy basis: the prior is used
        self.assertNotIn('units', est_mix['costs']['claude|review|m1'])      # fewer than 3 new rows: no split statistics

    def test_enough_new_rows_use_split_basis_and_drop_legacy_intervals(self):
        est_all, _ = self.run_sim(0)
        est, calls = self.run_sim(200)                           # the second half (about 5 days) is all new rows
        for wn in ('5h', 'week'):
            w = self.pool(est)['windows'][wn]
            self.assertEqual(w['basis'], 'split', wn)
            self.assertLess(w['samples'], self.pool(est_all)['windows'][wn]['samples'])      # periods with old rows stay out of the regression
        self.assertAlmostEqual(self.pool(est)['windows']['5h']['rate'], 5.0, delta=1.0)
        for obs, prior in calls:                                 # everything that enters fit is split, or its period has no job tokens at all
            self.assertTrue(all(o['split'] or o['xl'] == 0 for o in obs))
            self.assertIsNone(prior)                             # the split basis gets no legacy prior (different units)

    def test_costs_use_each_windows_own_basis(self):
        est, _ = self.run_sim(200)
        jc = est['costs']['claude|review|m1']
        self.assertIn('units', jc)
        self.assertIn('tokens', jc)
        self.assertNotEqual(jc['units'], jc['tokens'])           # split has only new rows, legacy has all
        rate = self.pool(est)['windows']['5h']['rate']
        self.assertAlmostEqual(jc['5h'][1], jc['units'][1] / 1e5 * rate, delta=0.02)      # 5h is on the split basis: use the distribution of units
        for k in ('n', 'seconds', 'tokens_p50'):
            self.assertIn(k, jc)
        est_l, _ = self.run_sim(1)
        jl = est_l['costs']['claude|review|m1']
        rate_l = self.pool(est_l)['windows']['5h']['rate']
        self.assertAlmostEqual(jl['5h'][1], jl['tokens'][1] / 1e5 * rate_l, delta=0.02)   # legacy basis: use the distribution of tokens

    def test_interval_carries_all_three_bases(self):
        rows = [{'to': 'claude', 'env': 'hub', 'ts': T0 + 300, 'seconds': 300, 'model': 'sonnet', 'usage': {'input': 2e5}},
                {'to': 'claude', 'env': 'hub', 'ts': T0 + 500, 'seconds': 200, 'model': 'sonnet', 'tokens': 1e5}]
        with open(E.LEDGER, 'w') as f:
            f.writelines(json.dumps(r) + '\n' for r in rows)
        js = E.jobs()
        self.assertAlmostEqual(js[0]['units_legacy'], 2e5)
        self.assertAlmostEqual(js[1]['units_legacy'], 1e5)
        rd = [{'ts': T0, 'used': 10, 'resets_at': T0 + 5 * HOUR, 'window': '5h'}, {'ts': T0 + 600, 'used': 20, 'resets_at': T0 + 5 * HOUR, 'window': '5h'}]
        o = E.intervals(rd, js, E.cfg({}))[0]
        self.assertAlmostEqual(o['xl'], 3.0)
        self.assertAlmostEqual(o['xr'], 3.0)
        self.assertFalse(o['split'])                             # a period with an old row is not split
        self.assertEqual(o['x'], 0.0)
        o = E.intervals(rd, js[:1], E.cfg({}))[0]
        self.assertTrue(o['split'])
        self.assertAlmostEqual(o['x'], 2.0)

    def test_token_stats_has_both_bases(self):
        now = T0 + 10 * DAY
        mk = lambda i, split: {'agent': 'claude', 'kind': 'review', 'model': 'm1', 'end': now - 100, 'tokens': 1000.0 * (i + 1), 'seconds': 60.0,
                               'units': 2000.0 * (i + 1) if split else 1000.0 * (i + 1), 'units_legacy': 1000.0 * (i + 1), 'split': split}
        ts = E.token_stats([mk(i, i >= 3) for i in range(6)], now)
        self.assertEqual(ts['legacy']['claude|review|m1']['n'], 6)
        self.assertEqual(ts['split']['claude|review|m1']['n'], 3)           # split uses only jobs with split=True
        self.assertEqual(ts['split']['claude|review|m1']['p50'], 10000.0)
        self.assertEqual(ts['legacy']['claude|review|m1']['p50'], 3500.0)


class TestWeightsCheck(unittest.TestCase):
    def test_too_few_samples_is_undecided(self):
        r = E.weights_check([], 3, None, E.cfg({}))
        self.assertIsNone(r['holds'])
        self.assertEqual(r['n'], 0)
        self.assertIn('collecting', r['why'])
        legacy = [{'t0': T0, 't1': T0 + 1800, 'h': 0.5, 'x': 1.0, 'xr': 1.0, 'split': False, 'y': 3.0, 'jobs': {}}] * 30
        self.assertIsNone(E.weights_check(legacy, 3, None, E.cfg({}))['holds'])      # rows without split=True do not count

    def test_weighted_wins_when_it_explains_usage(self):
        rnd = random.Random(1)
        obs = []
        for i in range(60):
            x = rnd.uniform(0.2, 3.0)
            obs.append({'t0': T0 + i * 1800, 't1': T0 + (i + 1) * 1800, 'h': 0.5, 'x': x, 'xr': rnd.uniform(0.2, 3.0), 'split': True,
                        'y': 3.0 * x + 0.1 + rnd.gauss(0, 0.1), 'jobs': {}})
        r = E.weights_check(obs, 3, None, E.cfg({}))
        self.assertEqual(r['n'], 60)
        self.assertTrue(r['holds'])
        self.assertLess(r['weighted_mse'], r['raw_mse'])
        self.assertIn('better', r['why'])


class TestGuards(EstCase):
    def test_dec3_shifted_with_zero_rate_is_thin_and_harmless(self):
        """Status shifted with rate 0.0 ± 103082 must be thin, have no 5h cost, not block in fit_check and pass sanity."""
        sim = Sim(seed=2, days=3)
        self.load_sim(sim)
        real = E.fit

        def broken(obs, *a, **k):
            f = real(obs, *a, **k)
            if 'r' in f:
                f.update(r=0.0, r_se=51541.0)
            return f
        alarm = {'at': sim.end - HOUR, 'since': T0, 'direction': 'up'}
        cp = {'shifted': True, 'h': 3.0, 'scale': 1.0, 'alarm': alarm, 'why': 'test'}
        with mock.patch.object(E, 'fit', broken), mock.patch.object(E, 'cusum', lambda *a, **k: dict(cp)):
            est = E.estimate(now=sim.end)
        w = self.pool(est)['windows']['5h']
        self.assertEqual(w['status'], 'thin')
        self.assertTrue(w['shifted_unconfirmed'])
        self.assertEqual((w['rate'], w['band']), (0.0, 0.0))
        self.assertTrue(est['costs'])
        for v in est['costs'].values():
            self.assertNotIn('5h', v)
        self.assertEqual(E.fit_check('claude', 'review', 'm1', 90, sim.end + HOUR, sim.end, est), (None, None))
        self.assertEqual(E.sanity(est), [])

    def test_fit_check_ignores_untrusted_estimates(self):
        def est(status, five):
            return {'agents': {'claude': 'claude@x'}, 'pools': {'claude@x': {'windows': {'5h': {'status': status, 'rate': 5.0, 'band': 1.0}}}},
                    'costs': {'claude|review|*': {'5h': five, 'seconds': 600}}}
        self.assertEqual(E.fit_check('claude', 'review', 'x', 90, T0 + HOUR, T0, est('shifted', [0, 5, 177502])), (None, None))
        self.assertEqual(E.fit_check('claude', 'review', 'x', 90, T0 + HOUR, T0, est('thin', [1, 5, 10])), (None, None))
        self.assertEqual(E.fit_check('claude', 'review', 'x', 90, T0 + HOUR, T0, est('ok', [-1, 5, 10])), (None, None))
        self.assertTrue(E.fit_check('claude', 'review', 'x', 90, T0 + HOUR, T0, est('ok', [1, 5, 10]))[0])

    def test_cost_is_none_when_band_is_huge_and_values_stay_in_range(self):
        tok = {'p10': 1e4, 'p50': 5e4, 'p90': 1e5}
        self.assertIsNone(E.cost(tok, {'rate': 0.0, 'band': 103082.0}))
        self.assertIsNone(E.cost(tok, {'rate': 5.0, 'band': 4.0}))          # upper value 9% > 3 × the median 2.5%
        self.assertIsNone(E.cost(tok, {'rate': 200.0, 'band': 0.0}))        # anything above 100 is limited to 100
        ok = E.cost(tok, {'rate': 5.0, 'band': 1.0})
        self.assertEqual(ok, [0.4, 2.5, 6.0])
        for win in ({'rate': 5.0, 'band': 1.0}, {'rate': 5.0, 'band': 0.0}, {'rate': 0.0, 'band': 0.0}, {'rate': 40.0, 'band': 1.0}):
            c = E.cost(tok, win)
            self.assertTrue(c is None or all(0 <= v <= 100 for v in c), c)

    def test_sanity_flags_absurd_estimates(self):
        bad = {'version': 2, 'costs': {'claude|*|*': {'5h': [0, 1, 177502]}},
               'pools': {'p': {'windows': {'5h': {'status': 'shifted', 'rate': 0.0, 'band': 103082.0}, 'week': {'status': 'ok', 'rate': 150.0, 'band': 1.0}}}}}
        found = E.sanity(bad)
        self.assertGreaterEqual(len(found), 3)
        self.assertTrue(any('177502' in x for x in found))
        self.assertTrue(any('band' in x for x in found))
        self.assertTrue(any('rate 150' in x for x in found))
        self.assertTrue(E.sanity({'version': 1}))
        self.assertTrue(E.sanity({'version': 2, 'costs': {'k': {'5h': [-1, 2, 3]}}}))
        self.assertEqual(E.sanity({'version': 2, 'costs': {'k': {'5h': [1, 2, 3]}}, 'pools': {'p': {'windows': {'5h': {'status': 'thin', 'rate': 0.0, 'band': 0.0}}}}}), [])

    def test_arthur_expected_and_reserve_are_clamped(self):
        prof = {'per_hour': {'weekday': [50.0] * 24, 'weekend': [50.0] * 24}, 'enough': True}
        est = {'agents': {'claude': 'claude@x'}, 'pools': {'claude@x': {'windows': {'week': {'status': 'ok', 'arthur': prof}}}}}
        self.assertEqual(E.arthur_expected('claude', 'week', T0, T0 + 10 * HOUR, est)[0], 100.0)
        self.assertEqual(E.week_reserve('claude', 15, T0 + 5 * DAY, T0, est), (100.0, 'predicted'))
        self.assertEqual(E.week_reserve('claude', 150, None, T0, est)[0], 100.0)


class TestResetUnread(EstCase):
    def test_fresh_reading_window_reset_detected_without_roster(self):
        now = T0 + 10 * HOUR
        q = {'checked_at': now - 180, 'windows': [{'name': 'week', 'resets_at': now + DAY}, {'name': '5h', 'resets_at': now - 300, 'checked_at': now - 600}]}
        self.assertTrue(E.reset_unread(q, now))
        q['windows'][1]['checked_at'] = now - 100
        self.assertFalse(E.reset_unread(q, now))
        self.assertFalse(E.reset_unread({}, now))


class TestDue(EstCase):
    def roster(self, resets_at, checked_at):
        return {'environment': 'hub', 'agents': [{'agent': 'claude', 'quota': {'checked_at': checked_at, 'windows': [
            {'name': '5h', 'used_pct': 50, 'resets_at': resets_at}]}}]}

    def test_reset_passed_and_reading_older_forces_reread(self):
        now = T0 + 10 * HOUR
        est = {'read_hint': {'claude': 1500, 'antigravity': 600}}
        self.assertEqual(E.due(now, est, self.roster(now - 60, now - HOUR)), {'claude': 0, 'antigravity': 600})

    def test_not_reset_or_read_after_reset_keeps_hint(self):
        now = T0 + 10 * HOUR
        est = {'read_hint': {'claude': 1500}}
        self.assertEqual(E.due(now, est, self.roster(now + 60, now - HOUR)), {'claude': 1500})
        self.assertEqual(E.due(now, est, self.roster(now - 60, now - 30)), {'claude': 1500})       # already read again after the reset
        self.assertEqual(E.due(now, est, {}), {'claude': 1500})                                    # no roster: as before

    def test_reread_stops_two_hours_after_reset(self):
        now = T0 + 10 * HOUR
        est = {'read_hint': {'claude': 1500}}
        self.assertEqual(E.due(now, est, self.roster(now - E.REREAD_AFTER_RESET_S, now - 3 * HOUR)), {'claude': 0})
        self.assertEqual(E.due(now, est, self.roster(now - E.REREAD_AFTER_RESET_S - 1, now - 3 * HOUR)), {'claude': 1500})

    def test_model_window_does_not_trigger_reread(self):
        """fable_week is read only when that model is used; the default probe cannot update it, so an old value triggers no new reading."""
        now = T0 + 10 * HOUR
        est = {'read_hint': {'claude': 1500}}
        ro = {'environment': 'hub', 'agents': [{'agent': 'claude', 'quota': {'checked_at': now, 'windows': [
            {'name': 'fable_week', 'used_pct': 50, 'resets_at': now - 60, 'checked_at': now - HOUR, 'model': 'fable'}]}}]}
        self.assertEqual(E.due(now, est, ro), {'claude': 1500})
        ro['agents'][0]['quota']['windows'][0].pop('model')                                      # without the model field it triggers as before
        self.assertEqual(E.due(now, est, ro), {'claude': 0})


def split_sim(seed=31, days=8, **kw):
    sim = Sim(seed=seed, days=days, **kw)
    for j in sim.jobs:
        j['usage'] = {'input': j.pop('tokens')}
    return sim


class TestUsageValidity(unittest.TestCase):
    def test_usage_needs_a_valid_known_key(self):
        for bad in ({'input_tokens': 5, 'output_tokens': 3}, {'foo': 1}, {'input': float('inf')}, {'input': float('nan')}, {'input': -1},
                    {'input': True}, {'input': '5'}, {}):
            self.assertIsNone(E.usage_of({'usage': bad}), bad)
        self.assertEqual(E.usage_of({'usage': {'input': 5}}), {'input': 5})
        self.assertEqual(E.usage_of({'usage': {'input': 0}}), {'input': 0})
        self.assertIsNotNone(E.usage_of({'usage': {'input': float('inf'), 'output': 3}}))      # one valid known key is enough

    def test_invalid_usage_falls_back_to_legacy_tokens_not_zero_units(self):
        row = {'model': 'sonnet', 'tokens': 700, 'usage': {'input_tokens': 5}}
        self.assertEqual(E.units(row), (700.0, False))
        self.assertEqual(E.raw_tokens(row), 700.0)
        self.assertEqual(E.units({'model': 'sonnet', 'usage': {'input_tokens': 5}}), (None, False))      # no tokens and no valid usage: no units
        self.assertIsNone(E.raw_tokens({'model': 'sonnet', 'usage': {'foo': 1}}))
        self.assertEqual(E.units({'model': 'sonnet', 'tokens': float('inf')}), (None, False))

    def test_num_blocks_inf_and_nan(self):
        for v in (float('inf'), float('nan'), -3, None, True):
            self.assertEqual(E._num(v), 0.0)
        self.assertEqual(E._num(4), 4.0)
        u, split = E.units({'model': 'gemini', 'usage': {'input': float('inf'), 'output': 3}})
        self.assertTrue(split)
        self.assertEqual(u, 15.0)
        self.assertEqual(E.raw_tokens({'usage': {'input': float('nan'), 'output': 3, 'cache_read': 99}}), 3.0)


class TestShiftEvidence(EstCase):
    def test_post_change_with_one_token_interval_is_thin(self):
        sim = Sim(seed=2, days=3)
        self.load_sim(sim)
        n = 50 + 9
        obs = []
        for i in range(n):
            t0 = T0 + i * 1800
            x = 1.0 + (i % 3) * 0.5 if i < 50 else (1.0 if i == 55 else 0.0)        # only 1 of the 9 periods after the change contains job use
            obs.append({'t0': t0, 't1': t0 + 1800, 'h': 0.5, 'x': x, 'xl': x, 'xr': x, 'split': False, 'y': 4.0 * x + 0.1 + (i % 2) * 0.05, 'jobs': {}, 'jobs_l': {}})
        alarm = {'at': obs[-1]['t1'], 'since': obs[50]['t1'], 'direction': 'up'}       # `since` in cusum is the end of that step; t1 >= since: after
        cp = {'shifted': True, 'h': 3.0, 'scale': 1.0, 'alarm': alarm, 'why': 'test'}
        with mock.patch.object(E, 'intervals', lambda *a, **k: [dict(o) for o in obs]), mock.patch.object(E, 'cusum', lambda *a, **k: dict(cp)):
            est = E.estimate(now=obs[-1]['t1'] + 60)
        w = self.pool(est)['windows']['5h']
        self.assertEqual(w['token_samples'], 1)                  # counted over the periods used for the new estimate, not the 50 before the change
        self.assertEqual(w['status'], 'thin')
        self.assertTrue(w['shifted_unconfirmed'])
        self.assertEqual(w['basis'], 'legacy')                   # a thin window has a basis too
        self.assertNotIn('5h', est['costs'].get('claude|review|m1', {}))


class TestShiftEvidence2(EstCase):
    def run_obs(self, obs, since_i):
        self.load_sim(Sim(seed=2, days=3))
        alarm = {'at': obs[-1]['t1'], 'since': obs[since_i]['t1'], 'direction': 'up'}
        cp = {'shifted': True, 'h': 3.0, 'scale': 1.0, 'alarm': alarm, 'why': 'test'}
        with mock.patch.object(E, 'intervals', lambda *a, **k: [dict(o) for o in obs]), mock.patch.object(E, 'cusum', lambda *a, **k: dict(cp)):
            est = E.estimate(now=obs[-1]['t1'] + 60)
        return self.pool(est)['windows']['5h']

    def mk(self, n):
        obs = []
        for i in range(n):
            t0 = T0 + i * 1800
            x = 1.0 + (i % 3) * 0.5
            obs.append({'t0': t0, 't1': t0 + 1800, 'h': 0.5, 'x': x, 'xl': x, 'xr': x, 'split': False, 'y': 4.0 * x + 0.1 + (i % 2) * 0.05, 'jobs': {}, 'jobs_l': {}})
        return obs

    def test_post_change_with_two_intervals_is_thin_not_shifted(self):
        w = self.run_obs(self.mk(52), 50)                        # only 2 with t1 >= since
        self.assertEqual(w['status'], 'thin')
        self.assertTrue(w['shifted_unconfirmed'])
        self.assertIn('rate', w)

    def test_rounded_rate_and_band_decide_enough(self):
        # rate=0.0504 / band=0.0496 round to 0.05 / 0.05, so band < rate is false
        r, band = 0.0504, 0.0496
        self.assertTrue(band < r)                                # without rounding it would pass
        self.assertFalse(0 < round(r, 3) <= 100 and 0 <= round(band, 3) < round(r, 3))

    def test_fit_check_reads_rate_cap_and_band_floor(self):
        now = T0
        base = {'agents': {'claude': 'claude@x'}, 'costs': {'claude|review|*': {'5h': [1.0, 5.0, 10.0], 'seconds': 100}}}
        for rate, band in ((150.0, 1.0), (5.0, -1.0)):
            est = dict(base, pools={'claude@x': {'windows': {'5h': {'status': 'ok', 'rate': rate, 'band': band, 'basis': 'legacy'}}}})
            self.assertEqual(E.fit_check('claude', 'review', 'x', 15, now + HOUR, now, est), (None, None), (rate, band))


class TestReadSide(EstCase):
    def est(self, rate=5.0, band=1.0, five=(1.0, 5.0, 10.0), **extra):
        return {'agents': {'claude': 'claude@x'}, 'pools': {'claude@x': {'windows': {'5h': {'status': 'ok', 'rate': rate, 'band': band, 'basis': 'legacy'}}}},
                'costs': {'claude|review|*': dict({'5h': list(five), 'seconds': 100}, **extra)}}

    def test_old_snapshot_rate_zero_does_not_block(self):
        now = T0
        self.assertEqual(E.fit_check('claude', 'review', 'x', 15, now + HOUR, now, self.est(rate=0.0, band=12.0, five=(0, 5, 30))), (None, None))
        self.assertEqual(E.fit_check('claude', 'review', 'x', 15, now + HOUR, now, self.est(rate=5.0, band=5.0)), (None, None))        # band ≥ rate
        self.assertEqual(E.fit_check('claude', 'review', 'x', 15, now + HOUR, now, self.est(rate=None, band=1.0)), (None, None))
        self.assertEqual(E.fit_check('claude', 'review', 'x', 15, now + HOUR, now, self.est(rate=5.0, band=float('nan'))), (None, None))
        self.assertFalse(E.fit_check('claude', 'review', 'x', 5, now + HOUR, now, self.est())[0])                                      # still blocks

    def test_job_cost_drops_out_of_range_values(self):
        self.assertIsNone(E.job_cost('claude', 'review', 'x', self.est(five=(1.0, 5.0, 150.0))))
        self.assertIsNone(E.job_cost('claude', 'review', 'x', self.est(five=(-1.0, 5.0, 10.0))))
        self.assertIsNone(E.job_cost('claude', 'review', 'x', self.est(five=(1.0, float('nan'), 10.0))))
        self.assertEqual(E.job_cost('claude', 'review', 'x', self.est())['5h'], [1.0, 5.0, 10.0])

    def test_fit_check_uses_seconds_by_5h(self):
        now = T0
        args = ('claude', 'review', 'x', 15, now + 1000, now)
        self.assertFalse(E.fit_check(*args, self.est(five=(1.0, 10.0, 20.0)))[0])                         # 100 seconds: all in this window, 20 > 15
        ok, _ = E.fit_check(*args, self.est(five=(1.0, 10.0, 20.0), seconds_by={'5h': 10000}))         # longer jobs: 1/10 falls before the reset
        self.assertTrue(ok)
        self.assertFalse(E.fit_check(*args, self.est(five=(1.0, 10.0, 20.0), seconds_by={'week': 10000}))[0])    # no 5h: fall back to seconds

    def test_panel_carries_basis_even_when_thin(self):
        est = {'computed_at': 1, 'agents': {'claude': 'claude@x'}, 'pools': {'claude@x': {'vendor': 'claude', 'windows': {
            '5h': {'status': 'thin', 'basis': 'legacy'}, 'week': {'status': 'ok', 'basis': 'split', 'rate': 1.0, 'band': 0.1}}}}}
        ws = E.panel(T0, est)['rows'][0]['windows']
        self.assertEqual((ws['5h']['basis'], ws['week']['basis']), ('legacy', 'split'))


class TestBasisCalibration(EstCase):
    def setUp(self):
        super().setUp()
        self.sim = split_sim()
        self.load_sim(self.sim)

    def w5(self, est):
        return self.pool(est)['windows']['5h']

    def set_prev_calibration(self, **cal):
        est = E.load()
        self.pool(est)['windows']['5h']['calibration'] = dict({'n': 9, 'inflate': 3.0}, **cal)
        E.wjson(E.OUT, est)

    def test_calibration_row_and_costs_carry_basis(self):
        est = E.estimate(now=self.sim.end)
        self.assertEqual(self.w5(est)['basis'], 'split')
        self.assertEqual(self.w5(est)['calibration']['basis'], 'split')
        self.assertEqual(est['costs']['claude|review|m1']['basis']['5h'], 'split')
        self.assertIn('split', [b.get('5h') for b in E.read_jsonl(E.PREDS)[-1]['pool_basis'].values()])

    def test_legacy_inflate_is_not_applied_to_split(self):
        base = self.w5(E.estimate(now=self.sim.end))['band']
        for cal in ({'basis': 'legacy'}, {}):                    # an old estimates.json without the basis field is not reused either
            self.set_prev_calibration(**cal)
            est = E.estimate(now=self.sim.end)
            self.assertEqual(self.w5(est)['band'], base, cal)
            self.assertEqual(self.w5(est)['calibration']['inflate'], 1.0)
        self.set_prev_calibration(basis='split')                 # for comparison: inflate on the same basis is reused
        self.assertGreater(self.w5(E.estimate(now=self.sim.end))['band'], base)

    def test_only_same_basis_predictions_are_scored(self):
        bad = {'ts': T0, 'preds': {'claude|*|*': {'5h': [40.0, 41.0, 42.0]}}}
        E.append(E.PREDS, [bad])                                 # an old snapshot has no basis, so it is 'legacy'; now it is split: no score
        cal = self.w5(E.estimate(now=self.sim.end))['calibration']
        self.assertEqual((cal['n'], cal['inflate']), (0, 1.0))
        E.append(E.PREDS, [dict(bad, ts=T0 + 1, basis={'5h': 'legacy'})])
        self.assertEqual(self.w5(E.estimate(now=self.sim.end))['calibration']['n'], 0)
        E.append(E.PREDS, [dict(bad, ts=T0 + 2, basis={'5h': 'split'})])
        cal = self.w5(E.estimate(now=self.sim.end))['calibration']
        self.assertGreaterEqual(cal['n'], 5)
        self.assertGreater(cal['inflate'], 1.0)

    def test_seconds_by_comes_from_the_windows_basis(self):
        est = E.estimate(now=self.sim.end)
        jc = est['costs']['claude|review|m1']
        secs = [j['seconds'] for j in self.sim.jobs if j['kind'] == 'review' and j['model'] == 'm1']
        self.assertEqual(jc['seconds_by']['5h'], round(E.quantile(secs, 0.5)))
        self.assertIn('week', jc['seconds_by'])


class TestPoolBasis(unittest.TestCase):
    def test_snap_basis_per_pool_and_window(self):
        snap = {'pool_basis': {'a@x': {'5h': 'split'}, 'b@x': {'5h': 'legacy'}}}
        self.assertEqual(E.snap_basis(snap, 'a@x', '5h'), 'split')
        self.assertEqual(E.snap_basis(snap, 'b@x', '5h'), 'legacy')
        self.assertIsNone(E.snap_basis(snap, 'c@x', '5h'))
        self.assertEqual(E.snap_basis({'basis': {'5h': 'split'}}, 'a@x', '5h'), 'split')      # an old snapshot
        self.assertEqual(E.snap_basis({}, 'a@x', '5h'), 'legacy')
        self.assertEqual(E.snap_basis(None, 'a@x', '5h'), 'legacy')


class TestPoolBasisScoring(EstCase):
    def setUp(self):
        super().setUp()
        self.sim = split_sim()
        self.load_sim(self.sim)

    def test_new_snapshot_scores_by_pool_basis_and_is_written(self):
        est = E.estimate(now=self.sim.end)
        last = E.read_jsonl(E.PREDS)[-1]
        self.assertNotIn('basis', last)
        pid = next(iter(est['pools']))
        self.assertEqual(last['pool_basis'][pid]['5h'], 'split')
        bad = {'ts': T0, 'preds': {'claude|*|*': {'5h': [40.0, 41.0, 42.0]}}}
        E.append(E.PREDS, [dict(bad, ts=T0 + 1, pool_basis={pid: {'5h': 'split'}, 'other@y': {'5h': 'legacy'}})])
        cal = self.pool(E.estimate(now=self.sim.end))['windows']['5h']['calibration']
        self.assertGreaterEqual(cal['n'], 5)                     # another pool with a different basis does not affect the score of this one


class TestEquivUsd(unittest.TestCase):
    def usd(self, model, **u):
        return E.equiv_usd({'to': 'claude', 'model': model, 'usage': u})

    def test_prices(self):
        self.assertEqual(self.usd('sonnet', input=1e6, output=1e6), (12.0, 'ok'))
        self.assertEqual(self.usd('claude-sonnet-5-5', input=1e6, thinking=1e6)[0], 12.0)        # thinking is priced as output
        self.assertAlmostEqual(self.usd('claude-opus-5-5', cache_write=1e6)[0], 5.0)
        self.assertAlmostEqual(self.usd('haiku', input=99999, output=1)[0], 99999 * 1e-7 + 5e-7)  # below 100,000: the ordinary price
        # past the threshold: ordinary price + mark
        self.assertEqual(self.usd('haiku', input=100001), (round(100001 * 0.1 / 1e6, 10), 'long-unknown'))
        self.assertAlmostEqual(self.usd('haiku', cache_read=1e6)[0], 0.01)
        self.assertEqual(self.usd('gpt-6.2-sol', input=300000), (0.6, 'long-unknown'))           # two requests of 150,000 are not long context
        self.assertEqual(self.usd('gpt-6.2-sol', input=272000), (0.544, 'ok'))
        self.assertEqual(self.usd('grok-4.7', input=200000, output=1e5)[1], 'long-unknown')
        self.assertAlmostEqual(self.usd('grok-4.7', input=199999)[0], 199999 * 2e-6)
        self.assertEqual(self.usd('gemini-4-carbon-high', input=1e6, output=1e6), (24.0, 'ok'))

    def test_none_and_free(self):
        self.assertEqual(self.usd('grok', input=1000), (None, 'unverified-price'))
        self.assertEqual(self.usd('no-such-model', input=1000), (None, 'unverified-price'))
        self.assertEqual(self.usd('gpt-6.2-sol', cache_write=5)[1], 'unverified-price')
        self.assertEqual(E.equiv_usd({'to': 'claude', 'model': 'sonnet', 'tokens': 5})[1], 'no-usage')
        self.assertEqual(E.equiv_usd({'to': 'local', 'model': 'qwen', 'usage': {'input': 9}}), (0.0, 'free'))
        self.assertEqual(E.equiv_usd({'to': 'aistudio', 'model': 'x'})[0], 0.0)
        self.assertEqual(E.equiv_usd({'to': 'agclaude', 'model': 'claude-sonnet-5-5', 'usage': {'output': 1e6}})[0], 10.0)
        self.assertEqual(E.equiv_usd({'to': 'agclaude', 'model': 'claude-sonnet-5-5-high', 'usage': {'input': 10000, 'output': 1000}}), (0.03, 'ok'))
        self.assertEqual(E.equiv_usd({'to': 'agclaude', 'model': 'claude-opus-5-5-low', 'usage': {'output': 1e6}})[0], 20.0)


if __name__ == '__main__':
    unittest.main()
