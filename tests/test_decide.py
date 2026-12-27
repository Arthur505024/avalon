"""Dispatch decisions (orchestration/decide.py): pace, waste, choice of a vendor, ledger statistics without stopped jobs and the test site."""
import _util  # noqa: F401  replaces HOME first
import json, os, shutil, tempfile, time, unittest
from unittest import mock

import decide

DAY, HOUR = 86400, 3600
POL = _util.fixture_config('policy.json', load=True)


def agent(name, week_used=20, week_reset_in=3 * DAY, five_used=10, five_reset_in=2 * HOUR, ready=True, now=None):
    now = now or time.time()
    return {'agent': name, 'ready': ready, 'quota': {'checked_at': now, 'windows': [
        {'name': 'week', 'used_pct': week_used, 'resets_at': now + week_reset_in},
        {'name': '5h', 'used_pct': five_used, 'resets_at': now + five_reset_in}]}}


class DecideCase(unittest.TestCase):
    def setUp(self):
        _util.use_fixture_policy(self, decide)
        self.state = tempfile.mkdtemp(prefix='decide-test-')
        self.addCleanup(shutil.rmtree, self.state, True)
        for attr, val in (('STATE', self.state), ('LEDGER', f'{self.state}/ledger.jsonl')):
            p = mock.patch.object(decide, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def roster(self, *agents):
        json.dump({'agents': list(agents)}, open(f'{self.state}/roster.json', 'w'))

    def ledger(self, *rows):
        with open(decide.LEDGER, 'a') as f:
            for r in rows:
                f.write(json.dumps(r) + '\n')


class AntigravityEnvs(DecideCase):
    def test_star_means_every_environment_and_empty_means_none(self):
        self.roster(agent('gemini'))
        for envs, allowed in ((['*'], True), (['env-a'], True), (['env-b'], False), ([], False)):
            real = decide.rjson
            with self.subTest(envs), mock.patch.object(decide, 'rjson', lambda p, d=None: dict(POL, antigravity_envs=envs) if p == decide.POLICY else real(p, d)):
                env_ok = decide._pick_inputs('review', 'env-a', (), (), False)['env_ok']
                self.assertEqual(env_ok is None, allowed)


class TestPace(unittest.TestCase):
    def test_even(self):
        now = 1_800_000_000
        self.assertEqual(decide.pace(50, now + 3.5 * DAY, 'week', now), 1.0)
        self.assertEqual(decide.pace(20, now + 2.5 * HOUR, '5h', now), 0.4)
        self.assertEqual(decide.pace(90, now + 2.5 * HOUR, '5h', now), 1.8)

    def test_unknown_or_too_early(self):
        now = 1_800_000_000
        self.assertIsNone(decide.pace(50, None, 'week', now))
        self.assertIsNone(decide.pace(50, now + DAY, 'month', now))
        self.assertIsNone(decide.pace(1, now + 6.9 * DAY, 'week', now))       # only 1.4% of the window has passed: the reading is not reliable
        self.assertEqual(decide.pace(100, now - 10, 'week', now), 1.0)          # past the reset: the whole window counts as over


class TestOutlook(DecideCase):
    def test_levels_and_skips(self):
        now = time.time()
        self.roster(agent('gemini', week_used=10, week_reset_in=1 * DAY, now=now),
                    agent('claude', week_used=60, week_reset_in=5 * DAY, now=now),
                    agent('local', now=now), {'agent': 'codex', 'ready': True, 'quota': {'checked_at': now, 'windows': [], 'visible': False}},
                    agent('agclaude', ready=False, now=now))     # a window past its reset stays a candidate at 0%: see test_quota_decisions
        rows = decide.outlook(now)
        self.assertEqual([r['agent'] for r in rows], ['gemini', 'claude'])     # sorted by need_per_day, largest first
        g, c = rows
        # reserve and floor shrink as the reset comes closer: × time left ÷ one week, and the floor never goes below floor_min
        fl = lambda f: max(POL.get('floor_min', 1), POL['floor']['week_left'] * f)
        self.assertEqual(g['usable'], round(100 - 10 - POL['reserve'].get('gemini', 0) / 7 - fl(1 / 7), 1))
        self.assertEqual(g['level'], 'waste')
        self.assertEqual(c['usable'], round(100 - 60 - round(POL['reserve'].get('claude', 0) * 5 / 7, 2) - fl(5 / 7), 1))
        self.assertEqual((c['reserve'], c['floor']), (round(POL['reserve'].get('claude', 0) * 5 / 7, 1), round(fl(5 / 7), 1)))
        self.assertEqual(c['need_per_day'], round(c['usable'] / 5, 1))
        self.assertIn(c['level'], ('use', 'tight'))
        self.assertEqual(g['five_hour']['left'], 90)

    def test_outlook_follows_new_reading_after_unscheduled_reset(self):
        """After an unscheduled reset, outlook takes its level and days from the new reading in the roster; no old values."""
        now = 1_800_000_000
        self.roster(agent('codex', week_used=69, week_reset_in=5.9 * DAY, five_used=10, now=now))
        before = decide.outlook(now)[0]
        self.roster(agent('codex', week_used=0, week_reset_in=7 * DAY, five_used=10, now=now))
        after = decide.outlook(now)[0]
        self.assertEqual((before['week_left'], after['week_left']), (31, 100))
        self.assertEqual((before['days_to_reset'], after['days_to_reset']), (5.9, 7.0))
        self.assertGreater(after['usable'], before['usable'] + 60)
        self.assertEqual(after['resets_at'], now + 7 * DAY)
        self.assertNotEqual(after['level'], 'tight')

    def test_other_group_windows_ignored(self):
        now = time.time()
        a = agent('gemini', week_used=10, now=now)
        a['quota']['windows'] = [dict(w, group='other', used_pct=99) for w in a['quota']['windows']]
        self.roster(a)
        self.assertEqual(decide.outlook(now), [])


class TestOutlookVendors(DecideCase):
    def test_codex_with_visible_quota_counts(self):
        """Codex shows its quota (app-server), so it is judged for waste like every other vendor."""
        now = time.time()
        self.roster(agent('codex', week_used=10, week_reset_in=1 * DAY, now=now), agent('claude', week_used=60, week_reset_in=5 * DAY, now=now))
        self.assertEqual([r['agent'] for r in decide.outlook(now)], ['codex', 'claude'])


class TestPick(DecideCase):
    def test_busy_agent_skipped(self):
        self.roster(agent('claude'), agent('gemini'))
        r = decide.pick('review', busy=('gemini',))
        self.assertEqual(r['agent'], 'claude')
        self.assertIn('busy', r['reason'])
        self.assertEqual([s['agent'] for s in r['scores']], ['claude'])

    def test_all_busy_or_none_ready(self):
        self.roster(agent('claude'), agent('gemini', ready=False))
        r = decide.pick('review', busy=('claude',))
        self.assertIsNone(r['agent'])
        self.assertEqual(r['scores'], [])

    def test_exclude_and_local(self):
        self.roster(agent('local'), agent('gemini'), agent('claude'))
        r = decide.pick('review', exclude=['gemini'])
        self.assertEqual([s['agent'] for s in r['scores']], ['claude'])

    def test_week_floor_and_reserve(self):
        reserve = POL['reserve'].get('claude', 0)
        floor = POL['floor']['week_left']
        used = 100 - reserve - floor + 1          # after the reserve it is just 1 point below the floor (the week has just begun: both at maximum)
        self.roster(agent('claude', week_used=used, week_reset_in=7 * DAY), agent('gemini', week_used=used, week_reset_in=7 * DAY))
        r = decide.pick('review')
        names = [s['agent'] for s in r['scores']]
        if reserve:
            self.assertNotIn('claude', names)     # the same amount left, but not enough after the owner's reserve
        self.assertIn('gemini', names)
        g = next(s for s in r['scores'] if s['agent'] == 'gemini')
        self.assertEqual(g['week_left'], 100 - used)

        # the same amount left, but the reset is one day away: the reserve is down to 1/7 and the floor is smaller, so Claude may be used
        self.roster(agent('claude', week_used=used, week_reset_in=DAY), agent('gemini', week_used=used, week_reset_in=7 * DAY))
        r = decide.pick('review')
        self.assertIn('claude', [s['agent'] for s in r['scores']])

    def test_five_hour_floor(self):
        f5 = POL['floor']['five_hour_left']
        self.roster(agent('claude', five_used=100 - f5 + 1, five_reset_in=5 * HOUR), agent('gemini', five_used=100 - f5, five_reset_in=5 * HOUR))
        names = [s['agent'] for s in decide.pick('review')['scores']]
        self.assertEqual(names, ['gemini'])
        # 1 hour left in the 5-hour window: floor = 15% × 1/5 = 3%, so 14% left is still usable
        self.roster(agent('claude', five_used=100 - f5 + 1, five_reset_in=HOUR), agent('gemini', five_used=100 - f5, five_reset_in=5 * HOUR))
        names = [s['agent'] for s in decide.pick('review')['scores']]
        self.assertIn('claude', names)

    def test_nobody_has_quota(self):
        self.roster(agent('claude', week_used=99), agent('gemini', five_used=99))
        r = decide.pick('review')
        self.assertIsNone(r['agent'])
        self.assertIn('No agent has enough quota', r['reason'])

    def test_gemini_preferred_when_quota_would_be_wasted(self):
        """First choice for the same kind (review): Gemini resets within a day with much left, which would be wasted; Claude has 6 days."""
        self.roster(agent('claude', week_used=20, week_reset_in=6 * DAY), agent('gemini', week_used=20, week_reset_in=20 * HOUR))
        r = decide.pick('review')
        self.assertEqual(r['agent'], 'gemini')
        g = next(s for s in r['scores'] if s['agent'] == 'gemini')
        self.assertTrue(g['resets_soon'])

    def test_work_kind_needs_edit_files(self):
        caps = _util.fixture_config('capabilities.json', load=True)
        self.roster(agent('claude'), agent('gemini'))
        r = decide.pick('write')
        self.assertEqual(r['mode'], 'work')
        for s in r['scores']:
            self.assertTrue(caps[s['agent']]['can'].get('edit_files'), s['agent'])
        self.assertIsNotNone(r['review_by'] if len(r['scores']) > 1 else True)

    def test_result_shape(self):
        self.roster(agent('claude'), agent('gemini'))
        r = decide.pick('research')
        for k in ('agent', 'model', 'mode', 'autonomy', 'review_by', 'kind', 'reason', 'scores'):
            self.assertIn(k, r)
        self.assertEqual(r['scores'], sorted(r['scores'], key=lambda s: -s['score']))

    def test_unknown_kind_falls_back_to_chore(self):
        self.roster(agent('gemini'))
        r = decide.pick('no-such-kind')
        self.assertEqual(r['mode'], POL['kinds']['chore']['mode'])

    def test_tripped_agent_paused(self):
        now = time.time()
        self.roster(agent('claude'), agent('gemini'))
        self.ledger(*({'to': 'gemini', 'kind': 'review', 'ok': False, 'ts': now - 600 + i} for i in range(3)))
        r = decide.pick('review')
        self.assertNotIn('gemini', [s['agent'] for s in r['scores']])
        self.assertIn('paused', r['reason'])


class TestModelChoice(DecideCase):
    """Choose the model from model_tiers by difficulty × quota pressure, step down in the 5-hour window, apply the changes of tune.py."""
    def setUp(self):
        super().setUp()
        import tune
        self.tune = tune
        _util.use_fixture_policy(self, tune)
        for attr, val in (('STATE', self.state), ('LEDGER', decide.LEDGER), ('OUT', f'{self.state}/model-tuning.json')):
            p = mock.patch.object(tune, attr, val)
            p.start()
            self.addCleanup(p.stop)
        self.pol = json.loads(json.dumps(POL))
        self.tiers = self.pol['model_tiers']['claude']

    def lv(self, level, left=None, hours=None):
        return {'agent': 'claude', 'level': level, 'week_left': 60, 'days_to_reset': 0.75, 'hours_to_reset': 18.0, 'need_per_day': 12,
                'five_hour': None if left is None else {'left': left, 'hours': hours}}

    def choose(self, kind, level, **k):
        return decide.choose_model(self.pol, 'claude', kind, level_row=self.lv(level, **k))

    def test_policy_tiers_and_difficulty(self):
        t = POL['model_tiers']
        self.assertEqual(t['claude'], ['fable', 'opus', 'sonnet', 'haiku'])
        self.assertEqual(t['agclaude'], ['claude-opus-5-5-high', 'claude-sonnet-5-5-high', 'claude-sonnet-5-5-medium'])
        self.assertEqual(t['gemini'], ['gemini-4-carbon-high', 'gemini-4-carbon-medium', 'gemini-4-carbon-low'])
        for cands in POL.get('model_candidates', {}).values():
            if isinstance(cands, list):
                for a in t.values():
                    self.assertFalse(set(cands) & set(a))          # models that were never tried may not enter the tiers
        self.assertEqual({k: POL['difficulty'][k] for k in POL['kinds']},
                         {'write': 'hard', 'review': 'hard', 'research': 'hard', 'chat': 'hard', 'chore': 'easy'})
        self.assertLessEqual(POL['model_choice']['explore_rate'], 0.1)

    def test_shipped_policy_shape(self):
        """The only test that reads the shipped policy.json: it checks the keys, the types and the limit of the trial rate, no other values."""
        live = json.load(open(f'{_util.CORE}/orchestration/policy.json'))
        for k, t in (('kinds', dict), ('reserve', dict), ('floor', dict), ('floor_min', (int, float)), ('weights', dict),
                     ('model_tiers', dict), ('difficulty', dict), ('model_choice', dict), ('jev', dict)):
            self.assertIsInstance(live.get(k), t, k)
        for k in ('week_left', 'five_hour_left'):
            self.assertIsInstance(live['floor'].get(k), (int, float), k)
        self.assertIsInstance(live['reserve'].get('claude'), (int, float))
        self.assertTrue(all(isinstance(v, dict) and 'mode' in v for v in live['kinds'].values()))
        self.assertLessEqual(live['model_choice']['explore_rate'], 0.1)

    def test_level_by_difficulty(self):
        t = self.tiers
        want = {('waste', 'write'): t[0], ('waste', 'chore'): t[0],
                ('use', 'write'): t[0], ('use', 'chore'): t[1],
                ('tight', 'write'): t[1], ('tight', 'chore'): t[-1]}
        for (level, kind), model in want.items():
            m, why, info = self.choose(kind, level)
            self.assertEqual(m, model, (level, kind))
            self.assertEqual(info['level'], level)
            self.assertTrue(why.startswith(decide.model_label(model) + ' because'), why)
        self.assertIn('resets in 18 h with 60% left', self.choose('write', 'waste')[1])

    def test_three_tier_agent(self):
        g = self.pol['model_tiers']['gemini']
        row = dict(self.lv('tight'), agent='gemini')
        self.assertEqual(decide.choose_model(self.pol, 'gemini', 'chore', level_row=row)[0], g[2])
        self.assertEqual(decide.choose_model(self.pol, 'gemini', 'review', level_row=row)[0], g[1])

    def test_five_hour_step_down(self):
        t = self.tiers
        f5 = self.pol['floor']['five_hour_left'] + self.pol['model_choice']['five_hour_margin']
        m, why, _ = self.choose('write', 'waste', left=f5 - 1, hours=3)       # too little left
        self.assertEqual(m, t[1])
        self.assertIn('one tier down', why)
        m, why, _ = self.choose('write', 'waste', left=50, hours=4)           # half used in one hour: at this speed it runs out before the reset
        self.assertEqual(m, t[1])
        self.assertEqual(self.choose('write', 'waste', left=80, hours=2)[0], t[0])   # normal pace
        self.assertEqual(self.choose('chore', 'tight', left=5, hours=3)[0], t[-1])   # already the cheapest: goes no lower
        m, why, _ = self.choose('write', 'waste', left=70, hours=4.95)        # the window has just begun, the reading is not reliable: no step down
        self.assertEqual(m, t[0])

    def test_resets_soon_exception(self):
        self.pol['model_choice']['five_hour_margin'] = 50                        # make "60% left" count as low too
        t = self.tiers
        self.assertEqual(self.choose('write', 'waste', left=60, hours=3)[0], t[1])
        m, why, _ = self.choose('write', 'waste', left=60, hours=0.5)          # resets within half an hour with more than half left: no step down
        self.assertEqual(m, t[0])
        self.assertIn('no step-down', why)
        self.assertEqual(self.choose('write', 'waste', left=40, hours=0.5)[0], t[1])   # less than half left: step down

    def test_fallback_without_tiers(self):
        del self.pol['model_tiers']
        m, why, info = decide.choose_model(self.pol, 'claude', 'chore', five_left=90, level_row=self.lv('waste'))
        self.assertEqual(m, self.pol['models']['claude']['chore'])
        self.assertEqual(info['source'], 'models')
        self.assertIsNone(why)
        m, _, _ = decide.choose_model(self.pol, 'gemini', 'review', five_left=10)
        self.assertEqual(m, self.pol['models']['gemini']['low_quota'])
        self.roster(agent('claude'))
        with mock.patch.object(decide, 'rjson', lambda p, d=None: self.pol if p.endswith('policy.json') else json.load(open(p)) if os.path.exists(p) else d):
            r = decide.pick('write')
        self.assertEqual(r['model'], self.pol['models']['claude']['write'])

    def test_pick_uses_tiers_and_explains(self):
        now = time.time()
        self.roster(agent('claude', week_used=20, week_reset_in=18 * HOUR, five_used=10, five_reset_in=2 * HOUR, now=now))
        r = decide.pick('write')
        self.assertEqual(r['model'], self.tiers[0])
        self.assertEqual(r['model_choice']['level'], 'waste')
        self.assertIn("Fable because Claude's week resets in 18 h", r['reason'])

    def tuning(self, *adj):
        now = int(time.time())
        json.dump({'ts': now, 'adjustments': [dict(a, evidence_ts=a.get('evidence_ts', now), reason=a.get('reason', 'test')) for a in adj]},
                  open(self.tune.OUT, 'w'))

    def test_tuning_cheaper_applies_unless_waste(self):
        t = self.tiers
        self.tuning({'agent': 'claude', 'kind': 'write', 'rule': 'cheaper', 'from': t[0], 'to': t[1]})
        m, why, info = self.choose('write', 'use')
        self.assertEqual(m, t[1])
        self.assertEqual(info['tuned'], 'cheaper')
        self.assertIn('tuned', why)
        self.assertEqual(self.choose('write', 'waste')[0], t[0])               # no saving when quota would be wasted
        self.assertEqual(self.choose('review', 'use')[0], t[0])                # only that kind is affected

    def test_tuning_weak_bumps_up(self):
        t = self.tiers
        self.tuning({'agent': 'claude', 'kind': 'chore', 'rule': 'weak', 'from': t[-1], 'to': t[-2]})
        m, _, info = self.choose('chore', 'tight')
        self.assertEqual(m, t[-2])
        self.assertEqual(info['tuned'], 'weak')

    def test_tuning_ignores_stale_and_foreign_models(self):
        t = self.tiers
        old = int(time.time()) - (self.pol['model_choice']['tune_decay_days'] + 1) * DAY
        self.tuning({'agent': 'claude', 'kind': 'write', 'rule': 'cheaper', 'from': t[0], 'to': t[1], 'evidence_ts': old},
                    {'agent': 'claude', 'kind': 'chore', 'rule': 'weak', 'from': t[-1], 'to': 'gpt-unknown'},
                    {'agent': 'claude', 'kind': 'review', 'rule': 'cheaper', 'from': t[0], 'to': 'gpt-unknown'})
        self.assertEqual(self.choose('write', 'use')[0], t[0])
        self.assertEqual(self.choose('chore', 'tight')[0], t[-1])
        self.assertEqual(self.choose('review', 'use')[0], t[0])
        for kind in ('write', 'chore', 'review', 'research'):
            for level in ('waste', 'use', 'tight'):
                self.assertIn(self.choose(kind, level)[0], t)

    def test_exploration_rate_bound(self):
        t = self.tiers
        tried = 0
        for i in range(200):
            m, why, info = self.choose('chore', 'use')
            tried += info['explored']
            if info['explored']:
                self.assertEqual(m, t[2])
                self.assertIn('collect evidence', why)
            self.ledger({'to': 'claude', 'kind': 'chore', 'model': m, 'ok': True, 'ts': i})
        self.assertEqual(tried, 20)                                             # 0.1 → once in every 10 jobs
        self.pol['model_choice']['explore_rate'] = 0.9                          # the policy asks for too much: the code allows at most 10%
        n = 0
        for _ in range(100):
            n += self.choose('chore', 'use')[2]['explored']
            self.ledger({'to': 'claude', 'kind': 'chore', 'ok': True})
        self.assertLessEqual(n, 10)
        self.pol['model_choice']['explore_rate'] = 0
        self.assertFalse(any(self.choose('chore', 'use')[2]['explored'] for _ in range(3)))

    def test_no_exploration_when_waste_tight_or_hard(self):
        for i in range(30):
            for kind, level in (('chore', 'waste'), ('chore', 'tight'), ('write', 'use')):
                self.assertFalse(self.choose(kind, level)[2]['explored'], (kind, level, i))
            self.ledger({'to': 'claude', 'kind': 'chore', 'ok': True, 'ts': i})

    def test_model_label(self):
        self.assertEqual(decide.model_label('claude-fable-5-2'), 'Fable 5.2')
        self.assertEqual(decide.model_label('opus'), 'Opus')
        self.assertEqual(decide.model_label('claude-sonnet-5-5-medium'), 'Sonnet 5.5 medium')
        self.assertEqual(decide.model_label('gemini-4-carbon-high'), 'Carbon high')


class TestLedger(DecideCase):
    def test_stats_ignore_stopped_and_test(self):
        self.ledger({'to': 'gemini', 'kind': 'review', 'ok': True, 'seconds': 10, 'ts': 1},
                    {'to': 'gemini', 'kind': 'review', 'ok': False, 'seconds': 99, 'stopped': True, 'ts': 2},
                    {'to': 'gemini', 'kind': 'review', 'ok': False, 'seconds': 99, 'frm': 'test', 'ts': 3},
                    {'to': 'claude', 'kind': 'review', 'ok': False, 'frm': 'test', 'ts': 4})
        s = decide.stats()
        self.assertEqual(len(s), 1)
        self.assertEqual((s[0]['agent'], s[0]['runs'], s[0]['success'], s[0]['avg_seconds']), ('gemini', 1, 1.0, 10))

    def test_stats_quota_deltas(self):
        self.ledger({'to': 'gemini', 'kind': 'chore', 'ok': True, 'q0': [10, 20], 'q1': [12, 30], 'tokens': 1000, 'ts': 1},
                    {'to': 'gemini', 'kind': None, 'ok': False, 'q0': [12, 80], 'q1': [13, 5], 'tokens': 3000, 'ts': 2})   # 5-hour reset in between
        s = decide.stats()[0]
        self.assertEqual(s['kind'], 'chore')
        self.assertEqual(s['runs'], 2)
        self.assertEqual(s['success'], 0.5)
        self.assertEqual(s['avg_week_pct'], 2.0)          # the row with q1[1] < q0[1]-50 does not count
        self.assertEqual(s['avg_5h_pct'], 10.0)
        self.assertEqual(s['avg_tokens'], 2000)

    def test_tripped(self):
        now = time.time()
        fail = lambda dt, **k: {'to': 'gemini', 'ok': False, 'ts': now - dt, **k}
        self.ledger(fail(300), fail(200), fail(100))
        self.assertTrue(decide.tripped('gemini', now))
        self.assertFalse(decide.tripped('claude', now))
        self.assertFalse(decide.tripped('gemini', now + 1801))      # recovers by itself after 30 minutes

    def test_tripped_ignores_stopped_test_and_success(self):
        now = time.time()
        fail = lambda dt, **k: {'to': 'gemini', 'ok': False, 'ts': now - dt, **k}
        self.ledger(fail(300), fail(200, stopped=True), fail(100, frm='test'), fail(50))
        self.assertFalse(decide.tripped('gemini', now))               # only 2 rows count
        self.ledger({'to': 'gemini', 'ok': True, 'ts': now - 40}, fail(30), fail(20))
        self.assertFalse(decide.tripped('gemini', now))               # one success among the last 3
        self.ledger(fail(10))
        self.assertTrue(decide.tripped('gemini', now))

    def test_rates(self):
        row = lambda **k: {'to': 'gemini', 'ok': True, 'q0': [10, 10], 'q1': [11, 15], 'tokens': 100000, 'ts': 1, **k}
        self.ledger(row(), row())
        self.assertEqual(decide.rates(), {})                          # fewer than 3 samples
        self.ledger(row(stopped=True), row(frm='test'), row(tokens=500), row(q1=[11, 90]))   # none of these count
        self.assertEqual(decide.rates(), {})
        self.ledger(row())
        r = decide.rates()['gemini']
        self.assertEqual(r, {'five_hour_per_100k': 5.0, 'week_per_100k': 1.0, 'samples': 3})

    def test_record_and_bad_lines(self):
        decide.record(to='gemini', kind='chore', ok=True, seconds=3)
        self.assertEqual(os.stat(decide.LEDGER).st_mode & 0o777, 0o600)
        rows = decide.ledger()
        self.assertEqual(rows[0]['to'], 'gemini')
        self.assertIn('ts', rows[0])

    def test_missing_ledger(self):
        self.assertEqual(decide.ledger(), [])
        self.assertEqual(decide.stats(), [])


if __name__ == '__main__':
    unittest.main()
