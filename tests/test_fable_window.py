"""Fable's own weekly quota (fable_week) in the quota estimate, outlook, the choice of a model, dispatch's quota reading, and "mark reset as used"
on the site. Temporary HOME and fake readings; Claude is not called."""
import _util  # noqa: F401  replaces HOME first
import json, os, random, shutil, tempfile, time, unittest
from unittest import mock

import decide
import estimate as E

HOUR, DAY = 3600, 86400
POL = _util.fixture_config('policy.json', load=True)
TIERS = {'claude': ['fable', 'opus', 'sonnet', 'haiku']}


def claude(week_used=20, week_in=3 * DAY, five_used=10, five_in=4 * HOUR, fable_used=None, fable_in=None, now=None):
    now = now or time.time()
    w = [{'name': 'week', 'used_pct': week_used, 'resets_at': now + week_in}, {'name': '5h', 'used_pct': five_used, 'resets_at': now + five_in}]
    if fable_used is not None:
        w.append({'name': 'fable_week', 'used_pct': fable_used, 'resets_at': now + (fable_in or week_in), 'checked_at': now - 600, 'model': 'fable'})
    return {'agent': 'claude', 'ready': True, 'quota': {'checked_at': now, 'windows': w}}


class DecideFable(unittest.TestCase):
    def setUp(self):
        _util.use_fixture_policy(self, decide)
        self.state = tempfile.mkdtemp(prefix='fable-test-')
        self.addCleanup(shutil.rmtree, self.state, True)
        for attr, val in (('STATE', self.state), ('LEDGER', f'{self.state}/ledger.jsonl')):
            p = mock.patch.object(decide, attr, val)
            p.start(); self.addCleanup(p.stop)
        for target, val in (('decide.model_tiers', lambda pol: TIERS), ('decide._estimates', lambda: (None, {}))):
            p = mock.patch(target, val)
            p.start(); self.addCleanup(p.stop)
        self.pol = dict(POL, model_choice=dict(POL.get('model_choice') or {}, explore_rate=0))

    def roster(self, *agents):
        json.dump({'agents': list(agents)}, open(f'{self.state}/roster.json', 'w'))

    def test_outlook_fable_row(self):
        now = time.time()
        self.roster(claude(week_used=30, week_in=2 * DAY, fable_used=85, fable_in=2 * DAY, now=now))
        r = decide.outlook(now)[0]
        f = r['fable']
        self.assertEqual(f['left'], 15)
        self.assertEqual(f['hours_to_reset'], 48.0)
        self.assertEqual(f['level'], 'tight')               # (15 − reserve × 2/7 − floor × 2/7) ÷ 2 days ≈ 3.9
        self.assertAlmostEqual(f['usable'], 15 - POL['reserve']['claude'] * 2 / 7 - POL['floor']['week_left'] * 2 / 7, delta=0.1)
        self.assertLess(f['need_per_day'], 4)
        self.assertEqual(r['level'], 'waste')                # the weekly quota for all models would still be wasted

    def test_fable_window_decays_toward_its_reset(self):
        """Reserve and floor of fable_week follow its own reset: 15% left is tight 6 days before it, and not 6 hours before it."""
        now = time.time()
        self.roster(claude(week_used=30, week_in=2 * DAY, fable_used=85, fable_in=6 * DAY, now=now))
        far = decide.outlook(now)[0]['fable']
        self.assertEqual(far['usable'], 0.0)                 # 15 − 15×6/7 − 10×6/7 < 0
        self.roster(claude(week_used=30, week_in=2 * DAY, fable_used=85, fable_in=6 * HOUR, now=now))
        near = decide.outlook(now)[0]['fable']
        self.assertAlmostEqual(near['usable'], 15 - 15 * 6 / 168 - max(POL.get('floor_min', 1), 10 * 6 / 168), delta=0.1)
        self.assertEqual(near['level'], 'waste')

    def test_outlook_without_fable_reading(self):
        now = time.time()
        self.roster(claude(now=now))
        self.assertIsNone(decide.outlook(now)[0].get('fable'))

    def test_fable_only_when_both_windows_allow(self):
        now = time.time()
        self.roster(claude(week_used=10, week_in=2 * DAY, fable_used=10, fable_in=2 * DAY, now=now))
        m, why, info = decide.choose_model(self.pol, 'claude', 'review', now=now)
        self.assertEqual(m, 'fable')
        self.roster(claude(week_used=10, week_in=2 * DAY, fable_used=85, fable_in=2 * DAY, now=now))
        m, why, info = decide.choose_model(self.pol, 'claude', 'review', now=now)
        self.assertEqual(m, 'opus')
        self.assertIn('Fable', why)
        self.assertTrue(info.get('fable_limited'))

    def test_fable_use_level_hard_only(self):
        now = time.time()
        # Fable's weekly quota is at "steady use": hard work may still get Fable; simple work (whose quota for all models would be wasted) does not
        self.roster(claude(week_used=10, week_in=2 * DAY, fable_used=65, fable_in=4 * DAY, now=now))
        row = decide.outlook(now)[0]
        self.assertEqual(row['fable']['level'], 'use')
        hard = next(k for k, v in (self.pol.get('difficulty') or {}).items() if v != 'easy')
        easy = next(k for k, v in (self.pol.get('difficulty') or {}).items() if v == 'easy')
        self.assertEqual(decide.choose_model(self.pol, 'claude', hard, now=now)[0], 'fable')
        self.assertEqual(decide.choose_model(self.pol, 'claude', easy, now=now)[0], 'opus')

    def test_no_fable_reading_does_not_block(self):
        now = time.time()
        self.roster(claude(week_used=10, week_in=2 * DAY, now=now))
        self.assertEqual(decide.choose_model(self.pol, 'claude', 'review', now=now)[0], 'fable')

    def test_week_tight_still_steps_down_without_fable_help(self):
        now = time.time()
        self.roster(claude(week_used=80, week_in=5 * DAY, fable_used=0, fable_in=5 * DAY, now=now))
        m = decide.choose_model(self.pol, 'claude', 'review', now=now)[0]
        self.assertNotEqual(m, 'fable')


class EstimateFable(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix='estimate-fable-')
        self.addCleanup(shutil.rmtree, self.d, True)
        paths = {'STATE': self.d, 'HISTORY': f'{self.d}/quota-history.jsonl', 'LAST': f'{self.d}/last.json', 'PREDS': f'{self.d}/preds.jsonl',
                 'OUT': f'{self.d}/estimates.json', 'LEDGER': f'{self.d}/ledger.jsonl', 'ROSTER': f'{self.d}/roster.json',
                 'LOGINS': f'{self.d}/logins.json', 'PROVIDERS': f'{self.d}/providers.json', 'POLICY': f'{self.d}/policy.json'}
        for k, v in paths.items():
            p = mock.patch.object(E, k, v)
            p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(E, 'legacy_prior', lambda agents: {})
        p.start(); self.addCleanup(p.stop)
        json.dump({'claude': {'quota': 'claude', 'login': 'claude'}}, open(E.PROVIDERS, 'w'))
        json.dump({'agents': [{'account': 'hub', 'providers': [{'provider': 'claude', 'account': 'acct'}]}]}, open(E.LOGINS, 'w'))
        json.dump({}, open(E.POLICY, 'w'))

    def test_ingest_uses_window_timestamp(self):
        t = 1_790_000_000
        r = {'environment': 'hub', 'agents': [{'agent': 'claude', 'quota': {'checked_at': t, 'windows': [
            {'name': 'week', 'used_pct': 50, 'resets_at': t + DAY},
            {'name': 'fable_week', 'used_pct': 70, 'resets_at': t + DAY, 'checked_at': t - 3000, 'model': 'fable'}]}}]}
        self.assertEqual(E.ingest(r), 2)
        rows = {x['window']: x for x in E.read_jsonl(E.HISTORY)}
        self.assertEqual(rows['fable_week']['ts'], t - 3000)
        self.assertEqual(rows['week']['ts'], t)
        self.assertEqual(E.ingest(r), 0)                  # the same Fable reading is recorded once

    def test_fable_rate_counts_only_fable_jobs(self):
        rnd = random.Random(7)
        t0 = 1_790_000_000
        fu = wu = 0.0
        jobs, t = [], t0
        rf, rw = 2.0, 0.5
        for i in range(72):                       # 36 hours, one Fable job and one Opus job every 30 minutes
            ft, ot = rnd.uniform(2e4, 1e5), 1e5
            jobs.append({'to': 'claude', 'kind': 'review', 'model': 'fable', 'env': 'hub', 'seconds': 600, 'ok': True, 'tokens': int(ft), 'ts': t + 900})
            jobs.append({'to': 'claude', 'kind': 'review', 'model': 'opus', 'env': 'hub', 'seconds': 600, 'ok': True, 'tokens': int(ot), 'ts': t + 1000})
            fu += rf * int(ft) / 1e5
            wu += rw * (int(ft) + ot) / 1e5
            t += 1800
            E.ingest({'environment': 'hub', 'agents': [{'agent': 'claude', 'quota': {'checked_at': t, 'windows': [
                {'name': 'week', 'used_pct': round(wu), 'resets_at': t0 + 5 * DAY},
                {'name': 'fable_week', 'used_pct': round(fu), 'resets_at': t0 + 5 * DAY, 'checked_at': t}]}}]})
        with open(E.LEDGER, 'w') as f:
            for j in jobs:
                f.write(json.dumps(j) + '\n')
        est = E.estimate(now=t)
        pid = est['agents']['claude']
        fw = est['pools'][pid]['windows']['fable_week']
        # The rate is per 100,000 model-weighted units, so the true value = rate per 100,000 tokens ÷ model weight.
        mw = E.model_weight('fable')
        self.assertEqual(fw['basis'], 'legacy')
        self.assertAlmostEqual(fw['rate'], rf / mw, delta=0.5 / mw)          # only Fable's tokens count
        self.assertAlmostEqual(est['pools'][pid]['windows']['week']['rate'], rw / E.model_weight('opus'), delta=0.25)    # week: same weight for both
        c = est['costs']
        self.assertIn('fable_week', c['claude|review|fable'])
        self.assertNotIn('fable_week', c['claude|review|opus'])
        self.assertNotIn('fable_week', c['claude|review|*'])
        self.assertIn('fable_week', E.panel(now=t, est=est)['rows'][0]['windows'])


class ServerResetAction(unittest.TestCase):
    def test_mark_used_action(self):
        import server
        import resets
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        path = f'{d}/r.json'
        json.dump({'resets': [{'kind': 'full', 'expires': '2026-12-11T06:00+08:00', 'used': False}]}, open(path, 'w'))
        with mock.patch.object(resets, 'RESETS', path):
            self.assertIn('claude.reset_used', server.ACTIONS)
            self.assertNotIn('claude.reset_used', server.SLOW_ACTIONS)
            msg, detail = server.ACTIONS['claude.reset_used']('arthur', {'kind': 'full'})
            self.assertIn('Full reset', msg)
            self.assertTrue(json.load(open(path))['resets'][0]['used'])
            with self.assertRaises(server.Bad):
                server.ACTIONS['claude.reset_used']('arthur', {'kind': 'full'})
            with self.assertRaises(server.Bad):
                server.ACTIONS['claude.reset_used']('arthur', {'kind': 'nope'})


class DispatchQuota(unittest.TestCase):
    def test_quota_claude_merges_and_marks_fable(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        disp = _util.load('dispatch_mod', f'{_util.CORE}/skills/dispatch/dispatch')
        now = int(time.time())
        os.makedirs(f'{d}/usage')
        json.dump({'checked_at': now, 'five_hour': {'used_pct': 40, 'resets_at': now + 3600, 'checked_at': now},
                   'seven_day': {'used_pct': 75, 'resets_at': now + DAY, 'checked_at': now}}, open(f'{d}/usage/claude.json', 'w'))
        json.dump({'checked_at': now - 7200, 'five_hour': {'used_pct': 30, 'resets_at': now + 3600},
                   'seven_day': {'used_pct': 70, 'resets_at': now + DAY}, 'fable_week': {'used_pct': 77, 'resets_at': now + DAY, 'checked_at': now - 7200}},
                  open(f'{d}/status.json', 'w'))
        with mock.patch.object(disp, 'USAGE_DIR', f'{d}/usage'), mock.patch.object(disp, 'CLAUDE_STATUS', f'{d}/status.json'):
            q = disp.quota_claude(False)
        w = {x['name']: x for x in q['windows']}
        self.assertEqual(w['week']['used_pct'], 75)
        self.assertEqual(w['fable_week']['used_pct'], 77)
        self.assertEqual(w['fable_week']['checked_at'], now - 7200)
        self.assertEqual(w['fable_week']['model'], 'fable')


if __name__ == '__main__':
    unittest.main()
