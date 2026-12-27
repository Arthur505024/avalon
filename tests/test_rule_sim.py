import _util  # noqa: F401  (replaces HOME, extends the path)
import importlib.util, os, unittest

_spec = importlib.util.spec_from_file_location('sim_core', os.path.join(_util.CORE, 'orchestration', 'sim', 'core.py'))
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)
from quota import Quota  # noqa: E402  (core.py puts sim/ on the path)
_spec = importlib.util.spec_from_file_location('sim_engine', os.path.join(_util.CORE, 'orchestration', 'sim', 'engine.py'))
engine = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(engine)
import json, sys, tempfile  # noqa: E402
_spec = importlib.util.spec_from_file_location('sim_metrics', os.path.join(_util.CORE, 'orchestration', 'sim', 'metrics.py'))
metrics = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(metrics)


def st(**kw):
    """st(build=(100, ['ok']), test=(40, ['fail', 'ok'])) -> deck stages."""
    return {k: {'seconds': s, 'attempts': len(o), 'outcome': o[-1], 'outcomes': o} for k, (s, o) in kw.items()}


def deck(n=12):
    vendors = ['claude', 'gemini', 'codex']
    return {'quests': [{'id': f'q{i}', 'arrival_ts': 1000 + 10 * i, 'priority': f'P{i % 3}', 'vendor': vendors[i % 3],
                        'outcome': 'done', 'has_stages': True,
                        'stages': st(build=(300 + i, ['ok']), test=(60, ['ok']), review=(90, ['ok']), deploy=(30, ['ok']))}
                       for i in range(n)]}


def intervals(res, name):
    """[(begin, end)] for every hold of the test slot or deploy lock, from the log."""
    begins, out = {}, []
    for e in res['log']:
        if e['ev'] == 'begin' and e['res'] == name:
            begins[e['id']] = e['t']
        elif e['ev'] == 'end' and e['step'] == name:
            out.append((begins.pop(e['id']), e['t']))
    return out


def qdeck(n, use=40):
    return [{'id': f'a{i}', 'arrival_ts': 1000 + i, 'vendor': 'claude', 'outcome': 'done', 'retries': 0,
             'quota_used_pct': {'claude': {'5h': use, 'week': 1}}} for i in range(n)]


class RuleSimTest(unittest.TestCase):
    def test_quota_drains_per_card(self):
        q = Quota(config={'claude': {'5h': {'cap': 100}}}, t0=0)
        q.drain({'claude': {'5h': 30, 'week': 5}})
        q.drain({'claude': {'5h': 20}})
        self.assertEqual(q.left('claude'), 50)
        self.assertIsNone(q.left('gemini'))

    def test_quota_resets_at_window_boundary(self):
        q = Quota([{'agent': 'claude', 'window': '5h', 'ts': 90, 'used': 80, 'resets_at': 500}], t0=100)
        self.assertEqual(q.advance(499), [])
        self.assertEqual(q.left('claude'), 20)
        ev = q.advance(500)
        self.assertEqual([(e['t'], e['unused']) for e in ev], [(400, 20)])
        self.assertEqual(q.left('claude'), 100)
        self.assertEqual(q.win[('claude', '5h')]['reset'], 500 + 5 * 3600)

    def test_vendor_at_zero_not_dispatched_until_reset(self):
        cfg = {'claude': {'5h': {'cap': 100, 'used': 0, 'reset': 1000 + 3600}}}
        res = core.simulate(qdeck(4), quota=([], cfg))
        starts = sorted(e['t'] for e in res['log'] if e['ev'] == 'start')
        self.assertEqual(len(starts), 4)
        self.assertTrue(all(t < 3600 for t in starts[:3]))  # 40+40 ok, third still sees 20 left
        self.assertGreaterEqual(starts[3], 3600 - 4)  # 120 >= 100: the 4th waits for the reset
        resets = [e for e in res['log'] if e['ev'] == 'quota_reset' and e['window'] == '5h']
        self.assertEqual(resets[0]['t'], 3600)
        self.assertEqual(resets[0]['unused'], 0)

    def test_no_quota_given_unchanged(self):
        self.assertEqual(core.log_text(core.simulate(deck(), seed=2)), core.log_text(core.simulate(deck(), seed=2, quota=None)))

    def test_same_seed_byte_identical(self):
        a = core.log_text(core.simulate(deck(), seed=7, order='shuffle'))
        b = core.log_text(core.simulate(deck(), seed=7, order='shuffle'))
        self.assertEqual(a.encode(), b.encode())

    def test_different_seeds_different_order(self):
        def order(seed):
            return [e['id'] for e in core.simulate(deck(), seed=seed, order='shuffle')['log'] if e['ev'] == 'arrive']
        self.assertNotEqual(order(1), order(2))
        self.assertEqual(sorted(order(1)), sorted(order(2)))
        real = [e['id'] for e in core.simulate(deck(), seed=1)['log'] if e['ev'] == 'arrive']
        self.assertEqual(real, [f'q{i}' for i in range(12)])

    def test_no_slot_over_capacity(self):
        res = core.simulate(deck(), slots={'claude': 2, 'gemini': 1}, seed=3, order='shuffle')
        used = {}
        for e in res['log']:
            if e['ev'] == 'begin':
                used[e['res']] = used.get(e['res'], 0) + 1
                cap = res['slots'][e['res']]['cap']
                self.assertLessEqual(used[e['res']], cap, e)
            elif e['ev'] == 'end':
                r = core.resource_for(e['step'], next(q['vendor'] for q in deck()['quests'] if q['id'] == e['id']))
                used[r] -= 1
        self.assertEqual(res['slots']['model:claude']['cap'], 2)
        self.assertEqual(res['slots']['model:claude']['max_used'], 2)
        for r in res['slots'].values():
            self.assertLessEqual(r['max_used'], r['cap'])
        self.assertTrue(all(q['result'] == 'done' for q in res['quests'].values()))

    def test_test_slot_and_deploy_lock_serialised(self):
        res = core.simulate(deck(), slots={'claude': 4, 'gemini': 4, 'codex': 4})
        for name in ('test', 'deploy'):
            iv = sorted(intervals(res, name))
            self.assertEqual(len(iv), 12)
            for (b1, e1), (b2, _) in zip(iv, iv[1:]):
                self.assertLessEqual(e1, b2, name)
            s = res['slots'][name]
            self.assertEqual(s['cap'], 1)
            self.assertAlmostEqual(s['busy_s'], 12 * (60 if name == 'test' else 30))
            self.assertAlmostEqual(s['busy_s'] + s['idle_s'], res['makespan'])
        self.assertGreater(res['slots']['test']['wait_s'], 0)

    def test_replayed_retries_and_park(self):
        d = {'quests': [
            {'id': 'r', 'arrival_ts': 0, 'vendor': 'claude', 'outcome': 'done', 'has_stages': True,
             'stages': st(build=(200, ['ok', 'ok']), test=(50, ['fail', 'ok']), review=(30, ['ok']), deploy=(10, ['ok']))},
            {'id': 'p', 'arrival_ts': 5, 'vendor': 'gemini', 'outcome': 'parked', 'park_cause': 'review_reject',
             'has_stages': True, 'stages': st(build=(100, ['ok']), test=(20, ['ok']), review=(40, ['reject']))},
            {'id': 'n', 'arrival_ts': 6, 'vendor': 'codex', 'outcome': 'done', 'retries': 1, 'stages': {}}]}
        res = core.simulate(d)
        steps = {q: [(e['step'], e['outcome']) for e in res['log'] if e['ev'] == 'end' and e['id'] == q] for q in 'rpn'}
        self.assertEqual(steps['r'], [('build', 'ok'), ('test', 'fail'), ('review', 'ok'), ('build', 'ok'),
                                      ('test', 'ok'), ('deploy', 'ok')])
        self.assertEqual(steps['p'], [('build', 'ok'), ('test', 'ok'), ('review', 'reject')])
        self.assertIn({'t': res['quests']['p']['end'], 'ev': 'park', 'id': 'p', 'cause': 'review_reject'}, res['log'])
        self.assertEqual(res['quests']['p']['result'], 'parked')
        self.assertEqual([s for s, _ in steps['n']], ['build', 'test', 'review'] * 2 + ['deploy'])
        self.assertEqual(res['slots']['model:claude']['busy_s'], 230)   # 2 x 100 build + 30 review
        self.assertEqual(res['slots']['deploy']['busy_s'], 10 + core.DEFAULTS['deploy'])

    def test_pluggable_pick_and_priority(self):
        d = deck(6)
        for q in d['quests']:
            q['vendor'] = 'claude'
        first = [e['id'] for e in core.simulate(d)['log'] if e['ev'] == 'start']
        self.assertEqual(first[0], 'q0')
        self.assertEqual(first[1:3], ['q3', 'q1'])                     # P0 before P1 once both are waiting
        last = lambda cands, now: max(cands, key=lambda q: q['n'])
        self.assertEqual([e['id'] for e in core.simulate(d, pick=last)['log'] if e['ev'] == 'start'][1], 'q5')


def rdeck(**cards):
    """rdeck(a={...}, b={...}): one quest per card, each its own vendor (no shared model slot), P1, arriving 1 s apart."""
    return {'quests': [{'id': k, 'arrival_ts': 1000 + i, 'priority': 'P1', 'vendor': f'v{i}', 'outcome': 'done',
                        'has_stages': True, 'stages': st(build=(100, ['ok']), deploy=(1, ['ok'])), **c}
                       for i, (k, c) in enumerate(cards.items())]}


WIDE = {'wip': 9, 'wip_live': 9}
# Settings the tests own (Q 89f4eab2): never the live scheduler.json, which the owner / tuning layer may change any time.
SHIPPED = dict(_util.fixture_config('scheduler.json', load=True), wip=2, wip_live=2, p0_extra_slots=1,
               live_grades=['simple', 'dev', 'heavy'], rules={'edition': 'personal'})
ONE_AT_A_TIME = dict(SHIPPED, wip_live=1, p0_extra_slots=0)     # what avalon set on 12-10 and turned main red
MAX_PARALLEL = _util.fixture_config('policy.json', load=True)['max_parallel']


def simcfg(sched=SHIPPED):
    """'The current rules' with a fixed scheduler.json and policy max_parallel, so current_config reads no live file."""
    return {'scheduler': dict(sched), 'max_parallel': dict(MAX_PARALLEL)}


def as_live(sched, d):
    """Write sched (+ the frozen policy.json) into dir d, as the live files would be -> the scheduler.json path."""
    for name, body in (('scheduler.json', sched), ('policy.json', {'max_parallel': MAX_PARALLEL})):
        with open(os.path.join(d, name), 'w', encoding='utf-8') as f:
            json.dump(body, f)
    return os.path.join(d, 'scheduler.json')


def starts(d, config):
    eng = engine.Engine(config)
    res = core.simulate(d, pick=eng, slots={})
    return {e['id']: e['t'] for e in res['log'] if e['ev'] == 'start'}, eng, res


class RuleSimEngineTest(unittest.TestCase):
    def test_after_holds_until_merged_and_off_switch(self):
        d = rdeck(a={}, b={'after': ['a']})
        s, eng, res = starts(d, {'scheduler': WIDE})
        self.assertGreaterEqual(s['b'], res['quests']['a']['end'] - 1)      # from a's deploy (merged) on
        self.assertIn(('b', 'after'), [(x['id'], x['rule_id']) for x in eng.decisions])
        s2, _, _ = starts(d, {'scheduler': WIDE, 'off': ['after']})
        self.assertEqual(s2['b'], 1)

    def test_chain_one_at_a_time_and_layer_switch(self):
        d = rdeck(a={'chain': 'c'}, b={'chain': 'c'})
        s, eng, res = starts(d, {'scheduler': WIDE})
        self.assertGreaterEqual(s['b'], res['quests']['a']['end'] - 1)      # from a's deploy (merged) on
        self.assertIn('chain', {x['rule_id'] for x in eng.decisions})
        off = {'scheduler': WIDE, 'layers': {'default': {'rules': [{'id': 'chain', 'enabled': False}]}}}
        self.assertEqual(starts(d, off)[0]['b'], 1)

    def test_slots_cap(self):
        d = rdeck(a={}, b={}, c={})
        s, eng, _ = starts(d, {'scheduler': {'wip': 2, 'wip_live': 9}})
        self.assertEqual((s['a'], s['b']), (0, 1))
        self.assertGreaterEqual(s['c'], 100)                             # a deploying (merged) card frees its slot
        self.assertEqual(eng.holds, {})
        self.assertIn(('c', 'slots'), [(x['id'], x['rule_id']) for x in eng.decisions])
        self.assertEqual(starts(d, {'scheduler': {'wip': 2, 'wip_live': 9}, 'off': ['slots']})[0]['c'], 2)

    def test_snapshot_shape_and_passing_card_fields(self):
        d = rdeck(a={}, b={})
        d['psi'] = {'cpu': 3, 'mem': 1}
        eng = engine.Engine({'scheduler': WIDE})
        core.Sim(d, pick=eng)
        snap = eng.snapshot(0)
        self.assertEqual((snap['now'], snap['data_at'], snap['psi_cpu'], snap['psi_mem']), (1000, 1000, 3, 1))
        self.assertEqual(snap['taipei_hm'], '08:16')
        self.assertEqual(snap['quota_ok'], {'v0': True, 'v1': True})
        self.assertEqual([q['state'] for q in snap['quests']], ['queued', 'queued'])
        self.assertTrue(snap['quests'][0]['contract']['verify'] and snap['quests'][0]['brief']['see'])
        self.assertNotIn('quota_gate', [r.id for r in eng.rules])

    def test_writes_nothing_outside_tmp(self):
        tmp = os.path.realpath(tempfile.gettempdir())
        bad, on = [], [True]

        def hook(ev, args):
            if not on[0] or ev not in ('open', 'os.rename', 'os.replace', 'os.mkdir', 'os.remove'):
                return
            path, mode = args[0], (args[1] if ev == 'open' and len(args) > 1 else 'w')
            writes = ('w' in str(mode) or 'a' in str(mode) or '+' in str(mode)) if isinstance(mode, str) or mode is None \
                else bool(mode & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND))
            if writes and isinstance(path, (str, bytes)) and '__pycache__' not in str(path) \
                    and not os.path.realpath(path).startswith(tmp):
                bad.append((ev, path))
        sys.addaudithook(hook)
        old, sys.dont_write_bytecode = sys.dont_write_bytecode, True
        try:
            starts(rdeck(a={}, b={'after': ['a']}, c={'chain': 'x'}, d={'chain': 'x'}), {'scheduler': WIDE})
            starts(deck(6), {'off': ['live_priority', 'drain', 'p3']})
        finally:
            on[0], sys.dont_write_bytecode = False, old
        self.assertEqual(bad, [])


def tiny():
    """a, b merge 1h / 2h after arriving (own vendors), c parks; observed merged_ts match."""
    def q(i, v, secs, outcome='done', merged=None):
        return {'id': i, 'arrival_ts': 1000, 'vendor': v, 'outcome': outcome, 'has_stages': True,
                'stages': st(build=(secs, ['ok'])), 'merged_ts': merged}
    return {'quests': [q('a', 'x', 3600, merged=4600), q('b', 'y', 7200, merged=8200), q('c', 'z', 1800, 'parked')]}


class RuleSimMetricsTest(unittest.TestCase):
    def test_metric_arithmetic(self):
        m = metrics.measure(core.simulate(tiny()))
        self.assertEqual((m['merged'], m['parked']), (2, 1))
        self.assertEqual(m['merged_per_day'], 24.0)          # 2 merged in 2 h
        self.assertEqual(m['lead_p50_s'], 5400)              # median(3600, 7200)
        self.assertEqual(m['parked_rate'], 0.3333)
        self.assertEqual(m['slot_idle_share'], 0.4167)       # idle 0 + 3600 + 5400 of 3 slots x 7200 s
        self.assertIsNone(m['quota_unused_pct'])
        self.assertEqual((m['calibrated'], m['label']), (False, 'not calibrated'))
        o = metrics.observed(tiny())
        self.assertEqual((o['merged_per_day'], o['lead_p50_s'], o['parked_rate']), (24.0, 5400, 0.3333))

    def test_quota_unused_mean(self):
        cfg = {'x': {'5h': {'cap': 100, 'used': 30, 'reset': 1000 + 600}}}
        m = metrics.measure(core.simulate(tiny(), quota=([], cfg)))
        self.assertEqual(m['quota_unused_pct'], 70)          # one reset with 70 left

    def test_flag_both_sides_of_tolerance(self):
        obs = {'merged_per_day': 10.0, 'run_p50_s': 1000}
        inside = metrics.compare(obs, {'merged_per_day': 11.9, 'run_p50_s': 820})
        self.assertEqual((inside['calibrated'], inside['label']), (True, 'calibrated'))
        edge = metrics.compare(obs, {'merged_per_day': 12.0, 'run_p50_s': 800})
        self.assertTrue(edge['calibrated'])
        out = metrics.compare(obs, {'merged_per_day': 12.1, 'run_p50_s': 1000})
        self.assertEqual((out['calibrated'], out['label']), (False, 'not calibrated'))
        self.assertFalse(out['checks']['merged_per_day']['within'])
        self.assertTrue(metrics.compare(obs, {'merged_per_day': 12.1, 'run_p50_s': 1000}, {'merged_per_day': 0.25})['calibrated'])
        self.assertFalse(metrics.compare(obs, {'merged_per_day': 10, 'run_p50_s': 1300}, 0.25)['calibrated'])
        self.assertFalse(metrics.compare({'merged_per_day': None, 'run_p50_s': 1000}, obs)['calibrated'])

    def test_calibrate_carries_flag(self):
        r = metrics.calibrate(tiny(), config={'scheduler': WIDE})
        for part in (r, r['observed'], r['simulated'], r['verdict']):
            self.assertIn(part['calibrated'], (True, False))
            self.assertEqual(part['label'], 'calibrated' if part['calibrated'] else 'not calibrated')
        self.assertEqual(r['verdict']['checks']['run_p50_s']['tolerance'], 0.2)

    def test_calibrate_uses_live_scheduler_cfg(self):
        with tempfile.TemporaryDirectory() as d:        # the path's file is what it reads, whatever its values
            for sched in (SHIPPED, ONE_AT_A_TIME):
                c = metrics.current_config(scheduler_path=as_live(sched, d))
                self.assertEqual((c['scheduler'], c['max_parallel']), (sched, MAX_PARALLEL))
        self.assertEqual(metrics.LIVE_SCHEDULER, os.path.join(_util.CORE, 'orchestration', 'scheduler.json'))
        self.assertEqual(metrics.current_config({'scheduler': WIDE})['scheduler'], WIDE)
        two = {'quests': [{'id': i, 'priority': 'P1', 'arrival_ts': 1000, 'started_ts': 1000, 'vendor': v, 'outcome': 'done',
                           'has_stages': True, 'stages': st(build=(1000, ['ok'])), 'merged_ts': 2000} for i, v in (('a', 'x'), ('b', 'y'))]}
        r = metrics.calibrate(two, config=simcfg(SHIPPED))  # wip_live 2: both start together, both merge at +1000
        self.assertEqual((r['simulated']['merged'], r['simulated']['lead_p50_s']), (2, 1000))
        self.assertTrue(r['calibrated'])
        one = metrics.calibrate(two, config=simcfg(ONE_AT_A_TIME))   # wip_live 1: the second waits for the first
        self.assertEqual(one['simulated']['merged'], 2)
        self.assertGreater(one['simulated']['lead_p50_s'], r['simulated']['lead_p50_s'])


_spec = importlib.util.spec_from_file_location('sim_scenarios', os.path.join(_util.CORE, 'orchestration', 'sim', 'scenarios.py'))
scenarios = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(scenarios)


def wdeck():
    """Three weeks of cards, one every 12 h; vendors alternate, files a.py/b.py; every 4th card parked."""
    w = scenarios.WEEK
    return {'header': {'v': 1}, 'quests': [
        {'id': f'w{i}', 'arrival_ts': 10 * w + i * 43200, 'priority': 'P2', 'vendor': ['claude', 'gemini', 'claude'][i % 3],
         'outcome': 'parked' if i % 4 == 3 else 'done', 'park_cause': 'test' if i % 4 == 3 else None, 'has_stages': True,
         'files': ['a.py' if i % 2 else 'b.py'], 'after': [], 'chain': f'c{i % 2}',
         'stages': st(build=(100 + i, ['ok']), test=(30, ['ok']), deploy=(10, ['ok']))} for i in range(42)]}


class Scenarios(unittest.TestCase):
    def test_all_named_with_target_and_deterministic(self):
        a, b = scenarios.build(wdeck(), seed=3), scenarios.build(wdeck(), seed=3)
        self.assertEqual(list(a), list(scenarios.NAMES))
        self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))
        for s in a.values():
            self.assertIn(s['target'], ('merged_per_day', 'lead_p50_s', 'parked_rate', 'slot_idle_share', 'quota_unused_pct'))
            core.simulate(s['deck'], quota=s['quota'])          # every scenario runs
        self.assertNotEqual(json.dumps(scenarios.build(wdeck(), seed=4)['same_file_pileup']), json.dumps(a['same_file_pileup']))

    def test_weeks_and_held_out_disjoint(self):
        s, w = scenarios.build(wdeck()), scenarios.WEEK
        held, last = s['held_out_week'], s['last_week']
        newest = max(q['arrival_ts'] for q in wdeck()['quests'])
        self.assertTrue(all(newest - q['arrival_ts'] < w for q in held['deck']['quests']))
        self.assertTrue(all(w <= newest - q['arrival_ts'] < 2 * w for q in last['deck']['quests']))
        self.assertEqual((len(held['source']), len(last['source'])), (14, 14))
        for name in ('last_week', 'vendor_no_quota', 'p0_burst', 'same_file_pileup'):
            self.assertFalse(set(held['source']) & set(s[name]['source']), name)
            self.assertFalse({q.get('cloned_from') for q in s[name]['deck']['quests']} & set(held['source']), name)

    def test_vendor_no_quota(self):
        s = scenarios.vendor_no_quota(wdeck())
        self.assertEqual(s['quota'][1]['claude'], {'5h': {'cap': 0, 'used': 0}, 'week': {'cap': 0, 'used': 0}})
        self.assertEqual(len(s['deck']['quests']), len(scenarios.last_week(wdeck())['deck']['quests']))
        res = core.simulate(s['deck'], quota=s['quota'])
        claude = {q['id'] for q in s['deck']['quests'] if q['vendor'] == 'claude'}
        self.assertTrue(claude and not [e for e in res['log'] if e.get('res') == 'model:claude'])
        self.assertTrue({e['id'] for e in res['log'] if e.get('res') == 'model:gemini'} >= claude)
        m = metrics.measure(res)
        self.assertTrue(m['merged_per_day'] and m['quota_unused_pct'] is not None)
        self.assertIn('gemini', scenarios.vendor_no_quota(wdeck(), vendor='gemini')['quota'][1])

    def test_p0_burst_clones_real_cards(self):
        s, base = scenarios.p0_burst(wdeck()), scenarios.last_week(wdeck())
        real = {q['id']: q for q in wdeck()['quests']}
        syn = [q for q in s['deck']['quests'] if q.get('synthetic')]
        self.assertEqual(len(syn), scenarios.P0_BURST)
        self.assertEqual(len(s['deck']['quests']), len(base['deck']['quests']) + len(syn))
        self.assertEqual({q['priority'] for q in syn}, {'P0'})
        self.assertEqual(len({q['arrival_ts'] for q in syn}), 1)
        self.assertEqual(len({q['id'] for q in s['deck']['quests']}), len(s['deck']['quests']))
        for q in syn:
            src = real[q['cloned_from']]
            self.assertEqual((q['stages'], q['outcome'], q['vendor']), (src['stages'], src['outcome'], src['vendor']))
            self.assertEqual((q['after'], q['chain']), ([], None))
        self.assertFalse(any(q.get('synthetic') for q in base['deck']['quests']))

    def test_same_file_pileup(self):
        s = scenarios.same_file_pileup(wdeck(), seed=1)
        syn = [q for q in s['deck']['quests'] if q.get('synthetic')]
        self.assertEqual(len(syn), scenarios.PILEUP)
        hot = syn[0]['files'][0]
        self.assertIn(hot, ('a.py', 'b.py'))
        self.assertTrue(all(q['files'][0] == hot for q in syn))
        self.assertGreaterEqual(sum(hot in q['files'] for q in s['deck']['quests']), scenarios.PILEUP + 7)
        lo = min(s['source'], key=lambda i: int(i[1:]))
        self.assertTrue(all(q['arrival_ts'] >= next(r['arrival_ts'] for r in wdeck()['quests'] if r['id'] == lo) for q in syn))
        self.assertEqual(scenarios.build([], seed=0)['p0_burst']['deck']['quests'], [])


# Sensitivity self-check: with the current config the start rules must bind (Q 0d6f2a74).
_spec = importlib.util.spec_from_file_location('sim_abtest', os.path.join(_util.CORE, 'orchestration', 'sim', 'abtest.py'))
abtest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(abtest)
T0, STEP, BURST = 1796313600, 10800, 6
# The Sensitivity class deals a burst every 12 h instead of every 3 h. The rules bind inside each burst of six cards
# arriving together (and in the synthetic p0 / pileup bursts), so every property below holds the same on 168 cards as on
# 672; the engine snapshots every card on every start decision, so the sim's cost grows with the square of the deck
# (12-11: ~100 s -> ~4 s for the class).
SPARSE_STEP = 43200


def sdeck(weeks=2, step=STEP):
    """Six cards every `step` s (default 3 h: 48/day, near the real 44), three vendors, mixed grades, four files; every
    9th card parks, every 5th was parked once before. Two weeks: last_week is the first (held_out_week the second)."""
    so = lambda s: {'seconds': s, 'attempts': 1, 'outcome': 'ok', 'outcomes': ['ok']}
    return {'header': {}, 'quests': [
        {'id': f'q{i}', 'arrival_ts': T0 + i // BURST * step, 'started_ts': T0 + i // BURST * step,
         'priority': ['P1', 'P1', 'P1', 'P2', 'P1', 'P0'][i % BURST],
         'vendor': ['claude', 'claude', 'codex', 'gemini'][i % 4], 'grade': ['simple', 'dev', 'heavy'][i % 3],
         'outcome': 'parked' if i % 9 == 4 else 'done', 'parks': (i % 9 == 4) + (i % 5 == 0),
         'merged_ts': T0 + i // BURST * step + 2400 + 900 * (i % BURST), 'has_stages': True, 'files': [f'f{i % 4}.py'], 'after': [], 'chain': None,
         'stages': {'build': so(900 + 7 * (i % 11)), 'test': so(120), 'review': so(150), 'deploy': so(300)}}
        for i in range(weeks * 7 * 86400 // step * BURST)]}


def changed_(r, name, ms):
    return any(not r[name]['diff'][m]['zero'] for m in ms)


class Sensitivity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cur, cls.deck = abtest.config(simcfg()), sdeck(step=SPARSE_STEP)

    def ablate(self, rules, names):
        return abtest.run(self.deck, self.cur, abtest.config(simcfg(), rules), n=1, names=names)

    def test_concurrency_follows_config(self):
        eng = abtest.engine.Engine(self.cur)
        self.assertEqual(eng.caps['model:claude'], self.cur['max_parallel']['claude'])
        self.assertGreater(eng.caps['model:claude'], 1)

    def test_wip_rules_bind(self):
        r = self.ablate(['live_wip'], ('last_week', 'p0_burst'))
        for nm in ('last_week', 'p0_burst'):
            self.assertTrue(changed_(r, nm, ('merged_per_day', 'lead_p50_s')), nm)
        r = self.ablate(['slots', 'live_wip'], ('last_week', 'p0_burst'))
        for nm in ('last_week', 'p0_burst'):
            self.assertTrue(changed_(r, nm, ('merged_per_day', 'lead_p50_s')), nm)

    def test_overlap_binds_in_pileup(self):
        r = self.ablate(['overlap'], ('same_file_pileup',))
        self.assertTrue(changed_(r, 'same_file_pileup', ('parked_rate', 'lead_p50_s')))

    def test_scenarios_differ_and_measure(self):
        r = abtest.run(self.deck, self.cur, self.cur, n=1)
        a = lambda nm, m: r[nm]['before'][m]['mean']
        self.assertNotEqual([a('p0_burst', m) for m in abtest.METRICS], [a('same_file_pileup', m) for m in abtest.METRICS])
        self.assertEqual(r['vendor_no_quota']['quests'], r['last_week']['quests'])
        for m in ('merged_per_day', 'lead_p50_s', 'lead_p90_s', 'heavy_wait_p50_s', 'quota_unused_pct'):
            self.assertIsNotNone(a('vendor_no_quota', m), m)
            self.assertIsNotNone(a('last_week', m), m)
        self.assertEqual(abtest.gate(r)['verdict'], 'INSENSITIVE')

    def test_short_history_uses_newest_week(self):
        """Real shape (review of Q 0d6f2a74): one old card, then a dense recent stretch. last_week (and every scenario
        built from it) must hold the recent cards, not the lone old one, and the WIP rules must bind there."""
        recent = [q for q in sdeck(1)['quests'] if q['arrival_ts'] < T0 + 2 * 86400]
        old = dict(recent[0], id='old', arrival_ts=T0 - 10 * 86400, started_ts=T0 - 10 * 86400)
        dk = {'header': {}, 'quests': [old] + recent}
        lw = scenarios.last_week(dk)
        self.assertEqual(len(lw['deck']['quests']), len(recent))
        self.assertTrue(lw['deck']['header']['short_history'])
        self.assertFalse(scenarios.build(wdeck())['last_week']['deck']['header']['short_history'])
        r = abtest.run(dk, self.cur, abtest.config(simcfg(), ['live_wip']), n=1, names=('last_week', 'p0_burst'))
        for nm in ('last_week', 'p0_burst'):
            self.assertGreater(r[nm]['quests'], len(recent) - 1, nm)
            self.assertTrue(changed_(r, nm, ('merged_per_day', 'lead_p50_s')), nm)

    def test_calibration_replays_parks(self):
        c = abtest.calibration(self.deck, self.cur)
        self.assertEqual(set(c['verdict']['checks']), {'merged_per_day', 'run_p50_s', 'park_per_start'})
        self.assertGreater(c['simulated']['park_per_start'], 0)
        self.assertEqual(c['label'], 'calibrated' if c['calibrated'] else 'not calibrated')


class LiveSettingsIndependence(unittest.TestCase):
    """Q 89f4eab2: changing scheduler.json (12-10: wip_live 1 / p0_extra_slots 0) turned main red. Every test above
    must pass whatever the live file says: rerun the two that broke (and a cheap one per class) with the default path
    pointing at each variant. The rest of the file passes explicit configs too (simcfg)."""
    CASES = ((RuleSimMetricsTest, 'test_calibrate_uses_live_scheduler_cfg'), (Sensitivity, 'test_overlap_binds_in_pileup'),
             (Sensitivity, 'test_concurrency_follows_config'))

    def test_pass_with_any_live_scheduler(self):
        import contextlib, functools
        from unittest import mock
        mods = {metrics, abtest.metrics}
        for sched in (ONE_AT_A_TIME, SHIPPED):
            with self.subTest(wip_live=sched['wip_live'], p0_extra_slots=sched['p0_extra_slots']), \
                    tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack, open(os.devnull, 'w') as null:
                path = as_live(sched, d)
                for m in mods:
                    stack.enter_context(mock.patch.object(m, 'current_config', functools.partial(m.current_config, scheduler_path=path)))
                for m in mods:      # the swap took: a test still reading the default path would see these values
                    self.assertEqual(m.current_config()['scheduler']['wip_live'], sched['wip_live'])
                res = unittest.TextTestRunner(stream=null, verbosity=0).run(unittest.TestSuite(c(n) for c, n in self.CASES))
                self.assertTrue(res.wasSuccessful(), [str(t) for t, _ in res.failures + res.errors])
                self.assertEqual(res.testsRun, len(self.CASES))


if __name__ == '__main__':
    unittest.main()
