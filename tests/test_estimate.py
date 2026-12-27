"""Quota estimates (orchestration/estimate.py) on made-up readings and ledgers (temporary HOME, no real state). The rate is found although jobs
overlap and readings are rounded; also use outside the ledger, decay, change detection, cost forecast, calibration, fit_check, a weekly reserve
never below the policy, and one pool per account (the real email address is never stored)."""
import _util  # noqa: F401  replaces HOME first
import datetime, json, os, random, shutil, tempfile, unittest
from unittest import mock

import estimate as E

HOUR, DAY = 3600, 86400
T0 = 1_790_000_000 - 1_790_000_000 % DAY - 8 * HOUR       # 00:00 of a day in Taipei
TZ = datetime.timezone(datetime.timedelta(hours=8))


def taipei_hour(ts):
    return datetime.datetime.fromtimestamp(ts, TZ).hour


class Sim:
    """Simulate one quota pool: a 5-hour and a weekly window, read every 30 minutes (whole %), with jobs that overlap."""

    def __init__(self, seed=1, rate=5.0, rate_week=0.8, other=lambda t: 2.0, other_week=lambda t: 0.2, days=10,
                 jobs_per_hour=1.5, agent='claude', change_at=None, rate_after=None, read_every=1800):
        rnd = random.Random(seed)
        self.jobs, self.readings = [], []
        end = T0 + days * DAY
        t = T0
        while t < end:                       # jobs: Poisson arrivals, 2 to 40 minutes long, 10,000 to 150,000 tokens
            t += rnd.expovariate(jobs_per_hour / HOUR)
            dur = rnd.uniform(120, 2400)
            self.jobs.append({'to': agent, 'kind': rnd.choice(['review', 'chore']), 'model': 'm1', 'env': 'hub', 'frm': 'claude',
                              'seconds': dur, 'ok': True, 'tokens': int(rnd.uniform(1e4, 1.5e5)), 'ts': int(t + dur)})
        u5 = uw = 0.0
        reset5, resetw = T0 + 5 * HOUR, T0 + 7 * DAY
        t, step = T0, 60
        pend, active = sorted(self.jobs, key=lambda j: j['ts'] - j['seconds']), []
        nxt_read = T0
        while t < end:
            r5 = rate if change_at is None or t < change_at else rate_after
            rw = rate_week if change_at is None or t < change_at else rate_week * rate_after / rate
            while pend and pend[0]['ts'] - pend[0]['seconds'] < t + step:
                active.append(pend.pop(0))
            active = [j for j in active if j['ts'] > t]
            tok = 0.0
            for j in active:
                ov = max(0.0, min(t + step, j['ts']) - max(t, j['ts'] - j['seconds']))
                tok += j['tokens'] * ov / j['seconds']
            u5 += r5 * tok / 1e5 + other(t) * step / HOUR + rnd.gauss(0, 0.02)
            uw += rw * tok / 1e5 + other_week(t) * step / HOUR
            t += step
            if t >= reset5:
                u5, reset5 = 0.0, reset5 + 5 * HOUR
            if t >= resetw:
                uw, resetw = 0.0, resetw + 7 * DAY
            if t >= nxt_read:
                nxt_read += read_every + rnd.uniform(-60, 60)
                self.readings.append({'t': int(t), 'u5': min(100, round(max(0, u5))), 'uw': min(100, round(uw)), 'r5': reset5, 'rw': resetw})
        self.end = end


class EstCase(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix='estimate-test-')
        self.addCleanup(shutil.rmtree, self.d, True)
        paths = {'STATE': self.d, 'HISTORY': f'{self.d}/quota-history.jsonl', 'LAST': f'{self.d}/last.json', 'PREDS': f'{self.d}/preds.jsonl',
                 'OUT': f'{self.d}/estimates.json', 'LEDGER': f'{self.d}/ledger.jsonl', 'ROSTER': f'{self.d}/roster.json',
                 'LOGINS': f'{self.d}/logins.json', 'PROVIDERS': f'{self.d}/providers.json', 'POLICY': f'{self.d}/policy.json'}
        for k, v in paths.items():
            p = mock.patch.object(E, k, v)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(E, 'legacy_prior', lambda agents: {})
        p.start()
        self.addCleanup(p.stop)
        json.dump({'claude': {'quota': 'claude', 'login': 'claude'}, 'gemini': {'quota': 'antigravity', 'login': 'antigravity'},
                   'agclaude': {'quota': 'antigravity_other', 'login': 'antigravity'}, 'local': {'kind': 'ollama'}}, open(E.PROVIDERS, 'w'))
        self.email = 'someone' + '@' + 'example.com'
        json.dump({'agents': [{'account': 'hub', 'providers': [{'provider': 'claude', 'account': self.email}, {'provider': 'antigravity', 'account': 'g' + self.email}]},
                              {'account': 'researcher', 'providers': [{'provider': 'claude', 'account': 'other' + self.email}]}]}, open(E.LOGINS, 'w'))
        json.dump({}, open(E.POLICY, 'w'))

    def load_sim(self, sim, agent='claude'):
        with open(E.LEDGER, 'a') as f:
            for j in sim.jobs:
                f.write(json.dumps(j) + '\n')
        # one roster holding every reading in time order: ingest keeps them all, same rows as one call per reading, one write
        E.ingest({'environment': 'hub', 'agents': [{'agent': agent, 'quota': {'checked_at': r['t'], 'windows': [
            {'name': '5h', 'used_pct': r['u5'], 'resets_at': r['r5']}, {'name': 'week', 'used_pct': r['uw'], 'resets_at': r['rw']}]}}
            for r in sim.readings]})

    def pool(self, est, agent='claude'):
        return est['pools'][est['agents'][agent]]


class TestPools(EstCase):
    def test_account_keyed_and_hashed(self):
        pm = E.pool_map()
        self.assertNotEqual(pm[('claude', 'hub')]['pool'], pm[('claude', 'researcher')]['pool'])       # different account, different pool
        self.assertEqual(pm[('gemini', 'hub')]['account'], pm[('agclaude', 'hub')]['account'])       # the same Google sign-in
        self.assertNotEqual(pm[('gemini', 'hub')]['pool'], pm[('agclaude', 'hub')]['pool'])          # but separate quota groups
        self.assertNotIn(('local', 'hub'), pm)
        sim = Sim(days=2)
        self.load_sim(sim)
        E.estimate(now=sim.end)
        for p in (E.HISTORY, E.OUT):
            self.assertNotIn('example.com', open(p).read())
        self.assertEqual(os.stat(E.OUT).st_mode & 0o777, 0o600)

    def test_ingest_dedupes_and_skips_other_group(self):
        r = {'environment': 'hub', 'agents': [{'agent': 'gemini', 'quota': {'checked_at': T0, 'windows': [
            {'name': '5h', 'used_pct': 10, 'resets_at': T0 + 3 * HOUR, 'group': 'gemini'},
            {'name': '5h (Claude/GPT via Antigravity)', 'used_pct': 50, 'group': 'other'}]}}]}
        self.assertEqual(E.ingest(r), 1)
        self.assertEqual(E.ingest(r), 0)
        self.assertEqual(len(E.read_jsonl(E.HISTORY)), 1)


class TestRates(EstCase):
    def test_recovers_rate_and_intercept_with_overlap_and_noise(self):
        sim = Sim(seed=3, rate=5.0, other=lambda t: 2.0, days=10)
        self.assertTrue(any(a['ts'] > b['ts'] - b['seconds'] and a is not b and a['ts'] < b['ts'] for a in sim.jobs for b in sim.jobs[:30]))
        self.load_sim(sim)
        est = E.estimate(now=sim.end)
        w = self.pool(est)['windows']['5h']
        self.assertEqual(w['status'], 'ok')
        self.assertAlmostEqual(w['rate'], 5.0, delta=max(0.8, w['band']))
        self.assertLess(abs(w['rate'] - 5.0), w['band'] * 1.5 + 0.3)
        self.assertAlmostEqual(w['other_per_hour'], 2.0, delta=0.7)
        self.assertGreater(w['cap_tokens'], 1.5e6)
        self.assertLess(w['cap_tokens'], 2.7e6)                  # 100 / 5 × 100,000 = 2 million
        ww = self.pool(est)['windows']['week']
        self.assertAlmostEqual(ww['rate'], 0.8, delta=0.4)

    def test_thin_evidence_is_labelled(self):
        sim = Sim(seed=4, days=0.1)
        self.load_sim(sim)
        est = E.estimate(now=sim.end)
        self.assertEqual(self.pool(est)['windows']['5h']['status'], 'thin')
        self.assertIsNone(E.fit_check('claude', 'review', 'm1', 50, sim.end + HOUR, sim.end, est)[0])

    def test_decay_follows_recent_rate(self):
        sim = Sim(seed=5, rate=4.0, days=12, change_at=T0 + 6 * DAY, rate_after=8.0)
        self.load_sim(sim)
        est = E.estimate(now=sim.end)
        w = self.pool(est)['windows']['5h']
        self.assertGreater(w['rate'], 6.0)                       # closer to the recent 8 than to the average of 6
        self.assertIn(w['half_life_days'], (1.0, 3.0, 7.0))
        self.assertTrue(w['half_life_why'])

    def test_half_life_is_chosen_by_prediction_error(self):
        obs = [{'t0': T0 + i * HOUR, 't1': T0 + (i + 1) * HOUR, 'h': 1, 'x': 1.0 if i % 2 else 0.0, 'y': (5.0 if i < 200 else 12.0) * (i % 2) + 1, 'jobs': {}}
               for i in range(260)]
        c = E.cfg({})
        hl, f, why, scores = E.choose_half_life(obs, c, None, T0 + 261 * HOUR)
        self.assertEqual(hl, min(float(x) for x in scores))           # after the change, the fastest decay predicts best
        self.assertIn('lowest one-step error', why)


class TestChange(EstCase):
    def test_stable_series_not_shifted(self):
        sim = Sim(seed=6, days=8)
        self.load_sim(sim)
        est = E.estimate(now=sim.end)
        self.assertFalse(self.pool(est)['shifted'])
        self.assertEqual(est['read_hint']['claude'], 25 * 60)

    def test_plan_change_detected_and_reads_more_often(self):
        sim = Sim(seed=7, rate=2.0, days=9, change_at=T0 + 8 * DAY, rate_after=6.0)
        self.load_sim(sim)
        est = E.estimate(now=sim.end)
        p = self.pool(est)
        w = p['windows']['5h']
        self.assertTrue(p['shifted'])
        self.assertEqual(w['status'], 'shifted')
        self.assertEqual(w['change']['alarm']['direction'], 'up')
        self.assertEqual(est['read_hint']['claude'], 10 * 60)
        self.assertAlmostEqual(w['rate'], 6.0, delta=1.5)        # estimated again from data after the change only (true value 6)

    def test_threshold_adapts_to_noise_and_reading_rate(self):
        c = E.cfg({})
        noisy = [{'t': T0 + i * 1800, 'z': (2.5 if i % 2 else -2.5)} for i in range(200)]
        r = E.cusum(noisy, c, T0 + 200 * 1800)
        self.assertGreater(r['scale'], 2)                         # much noise: divide by the robust scale first
        self.assertFalse(r['shifted'])
        drift = noisy[:100] + [{'t': T0 + i * 1800, 'z': 2.5 + 4} for i in range(100, 130)]
        self.assertTrue(E.cusum(drift, c, T0 + 131 * 1800)['shifted'])
        calm = lambda every: [{'t': T0 + i * every, 'z': 0.1 * ((-1) ** i)} for i in range(100)]
        self.assertGreater(E.cusum(calm(1800), c, T0)['h'], E.cusum(calm(86400), c, T0)['h'])   # more frequent readings mean a higher threshold
        one_bad_evening = [{'t': T0 + i * 1800, 'z': 0.0} for i in range(300)]
        for i in range(200, 206):
            one_bad_evening[i]['z'] = 2.0                      # one evening of very heavy use by the owner is not a change of the plan
        self.assertFalse(E.cusum(one_bad_evening, c, T0 + 300 * 1800)['shifted'])
        self.assertLessEqual(E.cusum(calm(60), c, T0)['h'], c['cusum_h_bounds'][1])

    def test_saturated_readings_are_ignored(self):
        rd = [{'ts': T0 + i * 1800, 'used': min(100, 40 + 20 * i), 'resets_at': T0 + 5 * HOUR, 'window': '5h'} for i in range(6)]
        obs = E.intervals(rd, [], E.cfg({}))
        self.assertTrue(all(o['y'] == 20 for o in obs))
        self.assertEqual(len(obs), 2)                              # nothing after 40→60→80→100 (the limit) is used


class TestArthur(EstCase):
    def test_profile_by_taipei_hour(self):
        evening = lambda t: 8.0 if 20 <= taipei_hour(t) < 23 else 0.3
        sim = Sim(seed=8, days=10, other=evening, jobs_per_hour=0.8)
        self.load_sim(sim)
        est = E.estimate(now=sim.end)
        prof = self.pool(est)['windows']['5h']['arthur']
        self.assertTrue(prof['enough'])
        self.assertGreater(prof['per_hour']['weekday'][21], 4 * prof['per_hour']['weekday'][10] + 1)
        day = sim.end - sim.end % DAY + DAY - 8 * HOUR                  # 00:00 in Taipei on a later day
        night, ok = E.arthur_expected('claude', '5h', day + 20 * HOUR, day + 23 * HOUR, est)
        morning, _ = E.arthur_expected('claude', '5h', day + 9 * HOUR, day + 12 * HOUR, est)
        self.assertTrue(ok)
        self.assertGreater(night, 12)
        self.assertLess(morning, 5)

    def test_week_reserve_never_below_decayed_policy(self):
        """The policy's reserve is the maximum at the start of the week and shrinks toward the reset; a larger estimate of use replaces it."""
        for other_week in (0.0, 0.05, 0.5):
            with self.subTest(other_week=other_week):
                d = tempfile.mkdtemp(dir=self.d)
                with mock.patch.multiple(E, HISTORY=f'{d}/h', LAST=f'{d}/l', LEDGER=f'{d}/L', OUT=f'{d}/o', PREDS=f'{d}/p'):
                    sim = Sim(seed=9, days=6, other_week=lambda t, v=other_week: v)
                    self.load_sim(sim)
                    est = E.estimate(now=sim.end)
                    for pol_res in (0, 15, 40):
                        res, basis = E.week_reserve('claude', pol_res, sim.end + 3 * DAY, sim.end, est)
                        self.assertGreaterEqual(res, round(pol_res * 3 / 7, 2))
                    res, basis = E.week_reserve('claude', 15, sim.end + 3 * DAY, sim.end, est)
                    if other_week >= 0.5:                      # 0.5 %/h × 72 h ≈ 36% > 15 × 3/7
                        self.assertEqual(basis, 'predicted')
                        self.assertGreater(res, 25)
                    elif other_week == 0.0:
                        self.assertIn(basis, ('policy', 'policy floor'))
                        self.assertEqual(res, round(15 * 3 / 7, 2))
                    else:                                      # 0.05 %/h × 72 h ≈ 4%, close to 6.4%: noise decides, but never below the policy value
                        self.assertGreaterEqual(res, round(15 * 3 / 7, 2))
                    # start of the week = maximum; half = half; 1 hour before the reset ≈ maximum / 168; decay other than linear = a fixed value
                    if other_week == 0.0:
                        self.assertEqual(E.week_reserve('claude', 14, sim.end + 7 * DAY, sim.end, est)[0], 14)
                        self.assertEqual(E.week_reserve('claude', 14, sim.end + 3.5 * DAY, sim.end, est)[0], 7)
                        self.assertAlmostEqual(E.week_reserve('claude', 15, sim.end + HOUR, sim.end, est)[0], 15 / 168, places=2)
                        self.assertEqual(E.week_reserve('claude', 15, sim.end + HOUR, sim.end, est, decay='none')[0], 15)


class TestCost(EstCase):
    def test_cost_prediction_and_range(self):
        sim = Sim(seed=10, rate=5.0, days=8)
        self.load_sim(sim)
        est = E.estimate(now=sim.end)
        jc = E.job_cost('claude', 'review', 'm1', est)
        self.assertIsNotNone(jc)
        lo, mid, hi = jc['5h']
        toks = sorted(j['tokens'] for j in sim.jobs if j['kind'] == 'review')
        self.assertAlmostEqual(mid, toks[len(toks) // 2] / 1e5 * 5.0, delta=0.8)
        self.assertLess(lo, mid)
        self.assertLess(mid, hi)
        self.assertIsNotNone(E.job_cost('claude', 'review', 'unknown-model', est))      # falls back to agent × kind
        self.assertIsNone(E.job_cost('gemini', 'review', 'm1', est))

    def _est(self, hi=20.0, arthur_rate=0.0, enough=True):
        prof = {'per_hour': {'weekday': [arthur_rate] * 24, 'weekend': [arthur_rate] * 24}, 'enough': enough, 'hours_observed': 100}
        return {'agents': {'claude': 'claude@x'}, 'pools': {'claude@x': {'windows': {'5h': {'status': 'ok', 'rate': 5.0, 'band': 1.0, 'arthur': prof}}}},
                'costs': {'claude|review|*': {'5h': [1.0, hi / 2, hi], 'seconds': 600}}}

    def test_fit_check(self):
        now = T0
        ok, why = E.fit_check('claude', 'review', 'x', 50, now + 3 * HOUR, now, self._est(hi=20))
        self.assertTrue(ok)
        self.assertIn('fits', why)
        ok, why = E.fit_check('claude', 'review', 'x', 15, now + 3 * HOUR, now, self._est(hi=20))
        self.assertFalse(ok)
        ok, why = E.fit_check('claude', 'review', 'x', 30, now + 3 * HOUR, now, self._est(hi=20, arthur_rate=5))   # the owner uses 15% in 3 hours
        self.assertFalse(ok)
        self.assertIn('your own use', why)
        ok, _ = E.fit_check('claude', 'review', 'x', 30, now + 3 * HOUR, now, self._est(hi=20, arthur_rate=5, enough=False))
        self.assertTrue(ok)                                     # too little evidence for the spread over the day: do not subtract it
        ok, _ = E.fit_check('claude', 'review', 'x', 5, now + 60, now, self._est(hi=20))
        self.assertTrue(ok)                                     # resets in one minute: only the part before the reset counts
        self.assertEqual(E.fit_check('gemini', 'review', 'x', 5, now + HOUR, now, self._est()), (None, None))


class TestCalibration(EstCase):
    def test_bad_predictions_widen_bands(self):
        sim = Sim(seed=11, rate=5.0, days=8)
        self.load_sim(sim)
        E.append(E.PREDS, [{'ts': T0, 'preds': {'claude|*|*': {'5h': [40.0, 41.0, 42.0]}}}])      # an old forecast that is far off
        est1 = E.estimate(now=sim.end)
        cal = self.pool(est1)['windows']['5h']['calibration']
        self.assertGreaterEqual(cal['n'], 5)
        self.assertLess(cal['coverage'], 0.5)
        self.assertGreater(cal['inflate'], 1.0)
        b1 = self.pool(est1)['windows']['5h']['band']
        est2 = E.estimate(now=sim.end + 1)
        self.assertGreater(self.pool(est2)['windows']['5h']['band'], b1)
        self.assertTrue(E.read_jsonl(E.PREDS)[-1]['preds'])               # each estimate stores the forecasts made at that time

    def test_good_predictions_keep_bands(self):
        sim = Sim(seed=12, rate=5.0, days=8)
        self.load_sim(sim)
        E.append(E.PREDS, [{'ts': T0, 'preds': {'claude|*|*': {'5h': [0.0, 4.0, 9.0]}}}])
        cal = self.pool(E.estimate(now=sim.end))['windows']['5h']['calibration']
        self.assertGreaterEqual(cal['coverage'], 0.8)
        self.assertEqual(cal['inflate'], 1.0)

    def test_panel_shape(self):
        sim = Sim(seed=13, days=3)
        self.load_sim(sim)
        E.estimate(now=sim.end)
        rows = E.panel(sim.end)['rows']
        self.assertEqual(rows[0]['agent'], 'claude')
        self.assertIn('calibration', rows[0]['windows']['5h'])


class TestDecideIntegration(EstCase):
    """decide.pick() skips what does not fit and says so; outlook() uses the owner's predicted use, but never less than the policy reserve."""

    def setUp(self):
        super().setUp()
        import decide
        self.decide = decide
        _util.use_fixture_policy(self, decide)
        for attr, val in (('STATE', self.d), ('LEDGER', E.LEDGER)):
            p = mock.patch.object(decide, attr, val)
            p.start()
            self.addCleanup(p.stop)
        now = __import__('time').time()
        self.now = now

        def ag(name, five_used):
            return {'agent': name, 'ready': True, 'quota': {'checked_at': now, 'windows': [
                {'name': 'week', 'used_pct': 20, 'resets_at': now + 3 * DAY}, {'name': '5h', 'used_pct': five_used, 'resets_at': now + 3 * HOUR}]}}
        json.dump({'agents': [ag('claude', 70), ag('gemini', 10)]}, open(f'{self.d}/roster.json', 'w'))

    def write_est(self, hi=40.0, arthur_week=0.0):
        prof = lambda v: {'per_hour': {'weekday': [v] * 24, 'weekend': [v] * 24}, 'enough': True, 'hours_observed': 200}
        win = lambda v: {'status': 'ok', 'rate': 5.0, 'band': 1.0, 'arthur': prof(v)}
        est = {'agents': {'claude': 'claude@a', 'gemini': 'antigravity@b'},
               'pools': {'claude@a': {'windows': {'5h': win(0.0), 'week': win(arthur_week)}}, 'antigravity@b': {'windows': {'5h': win(0.0), 'week': win(0.0)}}},
               'costs': {'claude|review|*': {'5h': [5.0, 20.0, hi], 'seconds': 300}, 'gemini|review|*': {'5h': [1.0, 3.0, 6.0], 'seconds': 300}}}
        E.wjson(E.OUT, est)

    def test_pick_skips_agent_whose_job_does_not_fit(self):
        self.write_est(hi=40.0)                              # Claude has 30% left, the estimate goes up to 40%
        d = self.decide.pick('review', exclude=())
        self.assertNotEqual(d['agent'], 'claude')
        self.assertIn('skipped: predicted up to 40% of the 5-hour window', d['reason'])
        if d['agent'] == 'gemini':
            self.assertIn('predicted ~3% of the 5-hour window', d['reason'])
            self.assertIn('fits', d['reason'])

    def test_pick_keeps_agent_when_it_fits(self):
        self.write_est(hi=10.0)
        rows = {r['agent']: r for r in self.decide.pick('review')['scores']}
        self.assertIn('claude', rows)
        self.assertIn('fits', rows['claude']['fit'])

    def test_outlook_reserve_uses_prediction_with_policy_floor(self):
        pol_res = (_util.fixture_config('policy.json', load=True).get('reserve') or {}).get('claude', 0)
        self.write_est(arthur_week=1.0)                      # 1 %/h × 72 h ≈ 72% > the policy reserve
        row = next(r for r in self.decide.outlook(self.now) if r['agent'] == 'claude')
        self.assertEqual(row['reserve_basis'], 'predicted')
        self.assertGreater(row['reserve'], 60)
        decayed = round(round(pol_res * 3 / 7, 2), 1)          # reset in 3 days: policy reserve × 3/7
        self.write_est(arthur_week=0.01)                     # the forecast is below the reduced policy value: use the policy value
        row = next(r for r in self.decide.outlook(self.now) if r['agent'] == 'claude')
        self.assertEqual((row['reserve'], row['reserve_basis']), (decayed, 'policy floor'))
        E.wjson(E.OUT, {})                                   # no estimate: the reduced policy value
        row = next(r for r in self.decide.outlook(self.now) if r['agent'] == 'claude')
        self.assertEqual((row['reserve'], row['reserve_basis']), (decayed, 'policy'))


if __name__ == '__main__':
    unittest.main()
