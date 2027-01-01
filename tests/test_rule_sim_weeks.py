import _util  # noqa: F401  (換 HOME、加路徑)
import contextlib, importlib.util, io, json, os, shutil, sys, tempfile, time, unittest
from unittest.mock import patch

SIM = os.path.join(_util.CORE, 'orchestration', 'sim')


def load(name):
    spec = importlib.util.spec_from_file_location(f'sim_{name}', os.path.join(SIM, f'{name}.py'))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


sys.path.insert(0, SIM)
weekdeck, pipe, weekcal = load('weekdeck'), load('pipe'), load('weekcal')
H, D = 3600, 86400
T0 = 1796486400                                        # 2026-12-06 00:00 Taipei
CFG = {'wip': 2, 'wip_live': 2, 'p0_extra_slots': 1, 'live_grades': ['simple', 'dev', 'heavy'], 'cpu_slots': 1}
BEFORE = {'delays': {'park': [2 * H], 'confirm': [10 * H]}, 'scope_s': 0, 'merge_s': 0, 'burn': {}, 'quota_start': {}}
STEPS = [['build', 600, 'ok'], ['test', 300, 'ok'], ['review', 120, 'ok'], ['merge', 0, 'ok'], ['verify', 300, 'ok']]


def card(i, steps=STEPS, at=0, **kw):
    return {'id': i, 'priority': 'P1', 'grade': 'dev', 'vendor': 'claude', 'chain': None, 'after': [], 'children': [], 'files': [f'{i}.py'],
            'allowed': [f'{i}.py'], 'arrival_ts': T0 + at, 'eligible_ts': T0 + at, 'started_ts': T0 + at, 'merged_ts': None, 'finished_ts': None,
            'begun': None, 'usd_per_build': 1.0, 'steps': [list(s) for s in steps], **kw}


def run(cards, before=BEFORE, days=7, **kw):
    e = pipe.engine.Engine({'scheduler': dict(CFG), 'max_parallel': {'claude': 4}, 'cores': 2})
    r = pipe.PipeSim({'header': {'t0': T0, 't1': T0 + days * D}, 'quests': cards}, before, e, dict(CFG), **kw).run()
    return r, {x['id']: x for x in r['rows']}


class Record(unittest.TestCase):
    """Reading one card's record: own work only, waits cut out, nothing from after the cut."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        os.makedirs(os.path.join(self.dir, 'quest-runs', 'done'))
        t = T0 + H
        ev = lambda dt, e, **k: {'ts': t + dt, 'event': e, 'step': '', **k}
        st = lambda s, a, b, o='ok': {'step': s, 'started': t + a, 'ended': t + b, 'seconds': b - a, 'outcome': o, 'round': 1}
        self.run_ = {'id': 'a', 'started': t, 'grade': 'dev', 'built_by': ['claude', 'opus'], 'files': ['a.py'],
                     'history': [ev(0, 'launch'), ev(600, 'built'), ev(660, 'scope-ok'), ev(900, 'park', cause='test_fail'), ev(900 + 5 * H, 'resume'),
                                 ev(930 + 5 * H, 'scope-ok'), ev(1200 + 5 * H, 'tests-ok'), ev(1200 + 5 * H, 'reviewer'),
                                 ev(1700 + 5 * H, 'review-switch'), ev(1800 + 5 * H, 'accepted'), ev(1860 + 5 * H, 'merged'), ev(2100 + 5 * H, 'verified'),
                                 ev(2160 + 5 * H, 'done')],
                     'stages': [st('build', 0, 600), st('test', 660, 900, 'fail'), st('scope', 900, 930 + 5 * H), st('test', 930 + 5 * H, 1200 + 5 * H),
                                st('review', 1700 + 5 * H, 1800 + 5 * H), st('merge', 1800 + 5 * H, 1860 + 5 * H), st('verify', 1860 + 5 * H, 2100 + 5 * H)],
                     'ledger': {'steps': [{'step': 'build', 'provider': 'claude', 'ts': t, 'equiv_usd': 2.0}]}}
        with open(os.path.join(self.dir, 'quest-runs', 'done', 'a.json'), 'w') as f:
            json.dump(self.run_, f)
        iso = lambda ts: time.strftime('%Y-%m-%dT%H:%M:%S+08:00', time.gmtime(ts + 8 * H))      # the host's own offset, as quest_events.py writes it
        rows = [{'ts': iso(t - 9 * H), 'id': 'a', 'field': 'status', 'from': None, 'to': 'todo'}, {'ts': iso(t - 8 * H), 'id': 'a', 'field': 'status', 'from': 'todo', 'to': 'paused'},
                {'ts': iso(t - 600), 'id': 'a', 'field': 'status', 'from': 'paused', 'to': 'todo'}]
        with open(os.path.join(self.dir, 'quest-events.jsonl'), 'w') as f:
            f.writelines(json.dumps(r) + '\n' for r in rows)
        self.backlog = os.path.join(self.dir, 'tasks.json')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [{'id': 'a', 'priority': 'P1', 'after': ['gone'], 'contract': {'allowed_paths': ['a.py']}}]}, f)

    def test_steps_waits_and_release(self):
        q, = weekdeck.week(weekdeck.load(self.dir, self.backlog), T0, T0 + 7 * D)['quests']
        self.assertEqual([[s, n] for s, n, _ in q['steps']], [['build', 600], ['test', 240], ['park', 0], ['test', 270], ['silent', 500], ['review', 100], ['merge', 0], ['verify', 240]])
        self.assertEqual(q['eligible_ts'], T0 + H - 600)           # released again, not the first time it was written
        self.assertEqual(q['after'], [])                           # a card outside the week cannot hold it for ever
        self.assertEqual(q['merged_ts'], T0 + H + 1860 + 5 * H)

    def test_parameters_come_from_before_the_week_only(self):
        rec = weekdeck.load(self.dir, self.backlog)
        self.assertEqual(weekdeck.before(rec, T0)['delays'], {})
        self.assertEqual(weekdeck.before(rec, T0 + D)['delays'], {'park': [5 * H]})
        cut = weekdeck.load(self.dir, self.backlog, until=T0 + H + 1000)     # the hold-out guard: the park is known, its end is not
        self.assertEqual(weekdeck.idle_periods(cut['runs'][0])[0][1], None)

    def test_a_card_under_way_at_the_start_keeps_the_rest_of_its_work(self):
        q, = weekdeck.week(weekdeck.load(self.dir, self.backlog), T0 + H + 300, T0 + 7 * D)['quests']
        self.assertEqual((q['begun'], q['steps'][0][:2]), ('running', ['build', 300]))

    def test_manual_merge_of_parked_card_is_a_finish_and_a_merge(self):
        parked = ran([('build', H, H + 300)], [(H + 300, 'park')])
        closed = T0 + 2 * H
        with open(os.path.join(self.dir, 'quest-runs', 'done', 'a.json'), 'w') as f:
            json.dump(parked, f)
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [{'id': 'a', 'priority': 'P1', 'status': 'done', 'closed_as': 'merged'}]}, f)
        with open(os.path.join(self.dir, 'quest-events.jsonl'), 'a') as f:
            f.write(json.dumps({'id': 'a', 'field': 'status', 'from': 'paused', 'to': 'done',
                                'ts': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(closed))}) + '\n')
        data = weekdeck.load(self.dir, self.backlog)
        d = weekdeck.week(data, T0, T0 + D)
        self.assertEqual((d['quests'][0]['merges'], d['quests'][0]['done_ts']), ([closed], closed))
        result, _ = run(d['quests'])
        for totals in (weekdeck.real(d), weekdeck.score(result['rows'], T0, T0 + D)):
            self.assertEqual((totals['finished'], totals['merged']), (1, 1))
        self.assertEqual(weekdeck.before(data, T0 + D)['delays'], {})
        cut = weekdeck.week(weekdeck.load(self.dir, self.backlog, until=closed), T0, T0 + D)
        self.assertEqual((weekdeck.real(cut)['finished'], weekdeck.real(cut)['merged']), (0, 0))

    def test_github_retest_reads_the_marker_beside_the_recorded_log(self):
        path = os.path.join('old-state', 'quest-runs', 'logs', 'a.test.r1.2.log')
        r = ran([('test', H, H + 540), ('test', 2 * H, 2 * H + 715, 'ok', path)], [(2 * H, 'refresh')])
        with open(os.path.join(self.dir, 'quest-runs', 'done', 'a.json'), 'w') as f:
            json.dump(r, f)
        logs = os.path.join(self.dir, 'quest-runs', 'logs')
        os.makedirs(logs)
        log = os.path.join(logs, os.path.basename(path))
        for name in (log + '.elsewhere', os.path.splitext(log)[0] + '.select.json'):
            with open(name, 'w'):
                pass
            data = weekdeck.load(self.dir, self.backlog)
            q, = weekdeck.week(data, T0, T0 + D)['quests']
            remote_only = name.endswith('.elsewhere')
            self.assertEqual(q['steps'][-1], ['retest', 715, 'elsewhere' if remote_only else 'ok'])
            busy = round((540 if remote_only else 1255) / D, 3)
            self.assertEqual(weekdeck.load_of(data, T0, T0 + D)['test_busy'], busy)
            self.assertEqual(run([q], days=1, opts={'overheads': False})[0]['test_busy'], busy)


def ran(stages, events=(), i='a', **kw):
    """A run record: stages (step, from, to[, outcome[, log]]) and events (seconds, name), seconds from T0."""
    st = [{'step': s, 'started': T0 + a, 'ended': T0 + b, 'outcome': (*m, 'ok')[0], 'log': m[1] if len(m) > 1 else 'x.log'} for s, a, b, *m in stages]
    return {'id': i, 'started': st[0]['started'], 'grade': 'dev', 'built_by': ['claude'], 'files': [f'{i}.py'], 'stages': st, 'closed': None,
            'history': [{'ts': T0 + t, 'event': e} for t, e in events], **kw}


def rec(*runs):
    return {'runs': list(runs), 'flips': {}, 'quota': [], 'cards': {r['id']: {'id': r['id'], 'priority': 'P1'} for r in runs}}


def deck(*runs, at=0, days=7):
    return weekdeck.week(rec(*runs), T0 + at, T0 + at + days * D)


class FromTheRecord(unittest.TestCase):
    """What a run record says must be what the replay does."""

    def test_finished_is_not_merged(self):
        report = ran([('build', 0, 600)], [(600, 'done')])
        merged = ran([('build', 0, 600)], [(600, 'merged')], i='b')
        d = deck(report, merged)
        self.assertEqual([weekdeck.real(d)[k] for k in ('finished', 'merged')], [1, 1])
        r, x = run(d['quests'], opts={'overheads': False})
        self.assertEqual([weekdeck.score(r['rows'], T0, T0 + 7 * D)[k] for k in ('finished', 'merged')], [1, 1])
        self.assertIsNone(x['b']['done'])                  # still open in the records: it does not finish here either
        dropped = deck({**report, 'history': [], 'closed': T0 + 700})
        self.assertEqual((weekdeck.real(dropped)['finished'], run(dropped['quests'])[1]['a']['done']), (0, None))

    def test_a_second_merge_counts_again_with_only_one_finished_quest(self):
        r = ran([('test', 0, 200), ('test', D + 100, D + 200)], [(200, 'merged'), (D + 200, 'merged'), (D + 200, 'done')])
        d = deck(r, days=2)
        sim, _ = run(d['quests'], opts={'overheads': False})
        for rows in (weekdeck.real(d), weekdeck.score(sim['rows'], T0, T0 + 2 * D)):
            self.assertEqual((rows['finished'], rows['merged']), (1, 2))
        self.assertEqual(weekdeck.real(d)['by_day'], [1, 1])
        for at, totals in ((0, (0, 1)), (D, (1, 1)), (D + 200, (1, 1))):
            rows = weekdeck.real(deck(r, at=at, days=1))
            self.assertEqual((rows['finished'], rows['merged']), totals)

    def test_a_test_after_the_owner_said_merge_and_main_was_synced_is_a_repeat(self):
        r = ran([('build', 0, 300), ('test', 360, 900), ('owner', 900, 2600), ('refresh', 2660, 2660), ('test', 2660, 3201)],
                [(900, 'owner-question'), (2600, 'owner-choice'), (2660, 'refresh'), (3201, 'merged'), (3300, 'done')])
        q, = deck(r)['quests']
        self.assertEqual([s[0] for s in q['steps']], ['build', 'test', 'owner', 'retest', 'merge'])
        b = {**BEFORE, 'delays': {'owner': [0]}}
        busy = [run([q], before=b, days=1, opts={'overheads': False, 'resync': on})[0]['test_busy'] for on in (True, False)]
        self.assertEqual(busy, [round(1081 / D, 3), round(540 / D, 3)])

    def test_a_check_on_main_under_way_at_the_start_holds_slot_and_lock(self):
        v = ran([('build', -900, -500), ('verify', -100, 4000)], [(-100, 'merged'), (4000, 'done')], i='v')
        q, = deck(v)['quests']
        self.assertEqual((q['under_way'], q['steps'][0][:2]), (True, ['verify', 4000]))
        late = [card('t', [['test', 100, 'ok']]), card('d', [['deploy', 100, 'ok']])]
        for order in ([q, *late], [*late, q]):
            x = run(order, opts={'overheads': False})[1]
            self.assertEqual([x[i]['done'] - T0 for i in 'vtd'], [4000, 4100, 4100])

    def test_a_card_nobody_rescued_stays_parked(self):
        r = ran([('build', -900, -600)], [(-600, 'park')])
        self.assertEqual([run(deck(x)['quests'])[1]['a']['done'] is None for x in (r, {**r, 'history': r['history'] + [{'ts': T0 + H, 'event': 'resume'}, {'ts': T0 + H + 9, 'event': 'done'}]})],
                         [True, False])

    def test_a_reused_check_and_a_test_on_github_take_no_test_slot(self):
        r = ran([('build', 0, 300), ('test', 300, 900, 'ok', None), ('test', 900, 1500), ('verify', 1500, 1563)],
                [(1500, 'merged'), (1500, 'verify-skipped'), (1563, 'done')])
        q, = deck(r)['quests']
        self.assertEqual([s[2] for s in q['steps']], ['ok', 'elsewhere', 'ok', 'ok', 'reused'])
        self.assertEqual(weekdeck.load_of(rec(r), T0, T0 + D)['test_busy'], round(600 / D, 3))
        self.assertEqual(run([q], days=1, opts={'overheads': False})[0]['test_busy'], round(600 / D, 3))
        x = run([card('m', [['merge', 0, 'ok'], ['verify', 500, 'reused']]), card('t', [['test', 100, 'ok']], at=10)], opts={'overheads': False})[1]
        self.assertEqual(x['t']['done'] - T0, 110)          # the slot is free, the main lock is not
        r['history'].append({'ts': T0 + 1500, 'event': 'verify-relaunch'})
        self.assertEqual(deck(r)['quests'][0]['steps'][-1][2], 'ok')

    def test_a_repeat_on_github_that_still_names_the_review_log_takes_no_test_slot(self):
        r = ran([('build', 0, 300), ('test', 300, 900, 'ok', 'a.test.r1.1.log'), ('review', 900, 1000, 'ok', 'a.review.r1.2.log'),
                 ('test', 1000, 1600, 'ok', '/logs/a.review.r1.2.log')], [(1000, 'refresh'), (1600, 'merged')])
        q, = deck(r)['quests']
        self.assertEqual([s[::2] for s in q['steps'] if 'test' in s[0]], [['test', 'ok'], ['retest', 'elsewhere']])
        self.assertEqual(weekdeck.load_of(rec(r), T0, T0 + D)['test_busy'], round(600 / D, 3))

    def test_a_step_across_the_end_of_the_week_counts_up_to_it(self):
        r = ran([('build', D - 900, D - 500), ('test', D - 400, D + 5000)], [(D + 5000, 'tests-ok')])
        self.assertEqual(weekdeck.load_of(rec(r), T0, T0 + D)['test_busy'], round(400 / D, 3))
        self.assertEqual(run([card('a', [['test', 5400, 'ok']], at=D - 400)], days=1, opts={'overheads': False})[0]['test_busy'], round(400 / D, 3))

    def test_test_slots_count_as_they_were_that_day(self):
        hist = [{'ts': T0 - D, 'commit': 'x', 'set': {'sim': {'test_slots': 4}}}, {'ts': T0 + D, 'commit': 'y', 'set': {'sim': {'test_slots': None}}}]
        self.assertEqual(weekcal.slot_seconds(T0, T0 + 7 * D, hist, 1), 10 * D)
        self.assertEqual(weekcal.slot_seconds(T0, T0 + 7 * D, [], 2), 14 * D)
        self.assertEqual(run([card('a', [['test', D, 'ok']])], history=hist)[0]['test_busy'], 0.1)
        self.assertEqual(weekdeck.load_of(rec(ran([('test', 0, D)])), T0, T0 + 7 * D, 10 * D)['test_busy'], 0.1)

    @_util.skipUnless('design/proposals/rule-engine/rule-history.json')
    def test_the_shipped_history_knows_the_slots_of_a_past_week(self):
        cfg = {}
        for h in weekcal.rule_history():
            if h['ts'] <= T0:
                cfg.update(h['set'])
        self.assertEqual((cfg['wip'], cfg['wip_live']), (2, 2))

    @_util.skipUnless('design/proposals/rule-engine/rule-history.json')
    def test_the_shipped_history_returns_to_two_slots_after_the_reset(self):
        history = weekcal.rule_history()
        reset = T0 + 25 * D + 16 * H + 50 * 60
        for now, limit in ((reset - 1, 4), (reset, 2)):
            cfg = {k: v for h in history if h['ts'] <= now for k, v in h['set'].items()}
            self.assertEqual((cfg['wip'], cfg['wip_live']), (limit, limit))


class Numbers(unittest.TestCase):
    def test_two_readers_a_point_apart_burn_nothing(self):
        rows = [{'agent': 'claude', 'window': 'week', 'ts': T0 + i * 600, 'used': u} for i, u in enumerate([10, 11, 10, 11, 10, 12, 11, 0, 1, 0, 1])]
        self.assertEqual([p for _, p in weekdeck.rises({'quota': rows}, 'claude', 'week', T0, T0 + D)], [1, 1, 1])

    def test_burn_splits_card_cost_from_the_owners_use(self):
        used, rows, spent = 0.0, [], []
        for i in range(32):                                        # 3-hour bins: cards cost 0 or 10 USD at 0.2 points, the owner 0.5 points an hour
            usd = 10 * (i % 2)
            spent.append({'provider': 'claude', 'ts': T0 + i * 3 * H, 'equiv_usd': usd})
            rows += [{'agent': 'claude', 'window': w, 'ts': T0 + i * 3 * H + k, 'used': used + v} for w in ('5h', 'week') for k, v in ((0, 0), (9000, 0.2 * usd + 1.5))]
            used += 0.2 * usd + 1.5
        b = weekdeck.burn({'quota': rows, 'runs': [{'ledger': {'steps': spent}}]}, T0 + 32 * 3 * H)['week']
        self.assertAlmostEqual(b['per_usd'], 0.2, 2)
        self.assertAlmostEqual(b['bg_per_h'], 0.5, 1)

    def test_one_late_card_does_not_stretch_the_week(self):
        rows = [{'eligible': T0, 'start': T0, 'merged': T0 + i * H} for i in range(1, 15)] + [{'eligible': T0, 'start': T0, 'merged': T0 + 30 * D}]
        self.assertEqual(weekdeck.score(rows, T0, T0 + 7 * D)['merged_per_day'], 2.0)


class Pipeline(unittest.TestCase):
    def test_every_step_costs_time_and_the_merge_is_before_the_verify(self):
        r, x = run([card('a')], opts={'overheads': False})
        self.assertEqual((x['a']['merged'] - T0, x['a']['done'] - T0), (1020, 1320))

    def test_one_test_slot_is_shared_by_branch_tests_and_main_verify(self):
        cards = [card(i, [['test', 1000, 'ok'], ['merge', 0, 'ok'], ['verify', 1000, 'ok']]) for i in 'ab']
        one, two = (run(cards, opts={'overheads': False}, test_slots=n)[1] for n in (1, 2))
        self.assertEqual(max(v['done'] for v in one.values()) - T0, 4000)
        self.assertLess(max(v['done'] for v in two.values()) - T0, 4000)

    def test_a_rescued_card_comes_back_over_the_limit(self):
        cards = [card('p', [['build', 600, 'ok'], ['park', 0, 'guard'], ['build', 600, 'ok'], ['merge', 0, 'ok']])] + \
                [card(f'l{i}', [['build', 9 * H, 'ok'], ['merge', 0, 'ok']], at=700 + i) for i in range(2)]
        free = run(cards, opts={'overheads': False})[1]['p']['merged']
        held = run(cards, opts={'overheads': False, 'resume_free': False})[1]['p']['merged']
        self.assertEqual(free - T0, 600 + 2 * H + 600)
        self.assertGreater(held - T0, 9 * H)

    def test_an_open_confirmation_stops_deploys_and_the_waiting_deploys_keep_their_slots(self):
        dep = [['build', 600, 'ok'], ['merge', 0, 'ok'], ['verify', 60, 'ok'], ['deploy', 60, 'ok']]
        cards = [card('v', dep[:3] + [['confirm', 0, 'other']] + dep[3:])] + [card(i, dep, at=1000) for i in 'ab'] + [card('late', at=4000)]
        r, x = run(cards, opts={'overheads': False})
        self.assertGreaterEqual(x['a']['done'] - T0, 10 * H)
        self.assertGreaterEqual(x['late']['start'] - T0, 10 * H)
        self.assertGreater(r['stuck_at_deploy_h'], 15)
        r, x = run(cards, opts={'overheads': False, 'confirm_frees': True})
        self.assertEqual(x['late']['start'] - T0, 4000)

    def test_quota_floor_holds_starts_until_the_reset(self):
        b = {**BEFORE, 'burn': {'claude': {w: {'per_usd': 0.1, 'bg_per_h': 0} for w in ('5h', 'week')}},
             'quota_start': {'claude:5h': {'used': 0, 'resets_at': T0 + H}, 'claude:week': {'used': 90, 'resets_at': T0 + 6 * D}}}
        x = run([card('a')], before=b)[1]
        self.assertGreater(x['a']['start'] - T0, 3 * D)            # floor 15% x time left: 10% left is enough only later
        self.assertLess(x['a']['start'] - T0, 6 * D)
        self.assertLess(run([card('a')], before=b, resets=[T0 + 2 * H])[1]['a']['start'] - T0, 3 * H)

    def test_rules_change_during_the_week(self):
        cards = [card(i, [['build', 5 * H, 'ok'], ['merge', 0, 'ok']]) for i in 'abc']
        up = [{'ts': T0 + H, 'commit': 'x', 'set': {'wip_live': 3, 'wip': 3}}]
        self.assertEqual(run(cards, opts={'overheads': False})[1]['c']['start'] - T0, 5 * H)
        self.assertEqual(run(cards, opts={'overheads': False}, history=up)[1]['c']['start'] - T0, H)

    def test_same_seed_same_week_and_unknown_option(self):
        cards = [card(f'q{i}', at=i * 900) for i in range(12)]
        self.assertEqual(run(cards, seed=3), run(cards, seed=3))
        with self.assertRaises(ValueError):
            run(cards, opts={'confrim': False})



def records(root, weeks=2, step=6 * H):
    """A made-up install with one finished card every `step` seconds for some weeks from T0; returns the command's options."""
    os.makedirs(os.path.join(root, 'quest-runs', 'done'))
    rows = []
    for i in range(weeks * 7 * D // step):
        t, at = T0 + i * step, 0
        st = []
        for s, secs in (('build', 1800), ('test', 600), ('review', 300), ('verify', 600)):
            st.append({'step': s, 'started': t + at, 'ended': t + at + secs, 'outcome': 'ok'})
            at += secs
        ev = [('launch', 0), ('built', 1800), ('tests-ok', 2400), ('accepted', 2700), ('merged', 2700), ('verified', 3300), ('done', 3300)]
        with open(os.path.join(root, 'quest-runs', 'done', f'q{i}.json'), 'w') as f:
            json.dump({'id': f'q{i}', 'started': t, 'grade': 'dev', 'built_by': ['claude'], 'files': [f'q{i}.py'], 'stages': st,
                       'history': [{'ts': t + dt, 'event': e} for e, dt in ev]}, f)
        rows.append({'id': f'q{i}', 'priority': 'P1', 'contract': {'allowed_paths': [f'q{i}.py']}})
    with open(os.path.join(root, 'tasks.json'), 'w') as f:
        json.dump({'tasks': rows}, f)
    return ['--state', root, '--backlog', os.path.join(root, 'tasks.json'), '--history', os.path.join(root, 'rule-history.json'), '--seeds', '1']


class Command(unittest.TestCase):
    """python3 -m sim weeks: what it prints, and when it may use the word."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.args = records(self.dir)
        with open(self.args[5], 'w') as f:
            json.dump({'changes': []}, f)
        p = patch.object(weekcal, 'quiet_window', lambda: None)
        p.start()
        self.addCleanup(p.stop)

    def weeks(self, *more, now=T0 + 15 * D):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = weekcal.main(self.args + list(more), now=now)
        return code, out.getvalue()

    def test_every_whole_week_with_counts_difference_and_verdict(self):
        code, out = self.weeks(now=T0 + 14 * D + H)
        self.assertEqual((code, out.count('1 seeds: calibrated\n')), (0, 2), out)
        self.assertEqual(out.count('finished quests  real 28  simulated 28.0  difference +0.0%'), 2, out)

    def test_the_word_needs_every_limit(self):
        real = {k: 100 for k in weekcal.SHOWN}
        w = {'real': real, 'deck': {'header': {'t0': T0}, 'quests': []}}
        self.assertIn('calibrated', weekcal.report(w, [{**real, 'test_busy': 120}], 1, False)[0][0])
        for k in weekcal.CHECKS:
            for bad in (79, 121, None):
                lines, ok = weekcal.report(w, [{**real, k: bad}], 1, False)
                self.assertFalse(ok)
                self.assertNotIn('calibrated', '\n'.join(lines).lower())

    def test_a_changed_week_gets_no_verdict(self):
        for more in (['--off', 'resync'], ['--set', 'wip_live=3'], ['--test-slots', '2']):
            code, out = self.weeks(*more)
            self.assertEqual((code, 'calibrated' in out, 'what-if' in out), (1, False, True), out)

    def test_no_history_file_is_said_and_todays_rules_are_used(self):
        self.assertNotIn('no rule history file', self.weeks()[1])
        os.remove(self.args[5])
        code, out = self.weeks()
        self.assertIn("no rule history file", out)
        self.assertIn("under today's rules", out)
        self.assertIn('finished quests', out)
        self.assertEqual(weekcal.rule_history(self.args[5]), [])
        self.assertIn("under today's rules", self.weeks(now=T0 + D)[1])      # also when there is no whole week to replay

    def test_a_week_says_the_same_alone_and_beside_the_next(self):
        path = os.path.join(self.dir, 'quest-runs', 'done', 'late.json')      # a test that runs across the end of the first week
        with open(path, 'w') as f:
            json.dump(ran([('build', 7 * D - 900, 7 * D - 800), ('test', 7 * D - 800, 7 * D + 9000)], [(7 * D + 9000, 'done')], i='late'), f)
        day = [time.strftime('%Y-%m-%d', time.gmtime(T0 + i * 7 * D + 8 * H)) for i in (0, 1)]
        alone, both = self.weeks('--weeks', day[0])[1], self.weeks('--weeks', ','.join(day))[1]
        self.assertTrue(both.startswith(alone), both)

    def test_the_command_creates_and_changes_nothing(self):
        store, home = weekcal.config_store, os.path.join(self.dir, 'private')
        with patch.dict(os.environ, {'AVALON_PRIVATE': home}), patch.object(store, '_migrated', set()):
            self.assertEqual(store.paths.get('PRIVATE'), home)
            seen = []
            with patch.object(weekcal, 'prepare', side_effect=lambda *a, _p=weekcal.prepare, **k: seen.append(store.read_engine('plans.json', os.path.join(store.ENGINE, 'plans.json'))) or _p(*a, **k)):
                self.weeks()
            self.assertTrue(seen[0])                       # the defaults of the engine are read
            self.assertFalse(os.path.exists(home))
            with store.reading_only(), self.assertRaises(OSError):
                store.write('scheduler.json', {}, 'x', 'y')
            self.assertFalse(os.path.exists(home))

    def test_a_history_that_misses_the_present_rules_is_said(self):
        self.assertNotIn('add a row', self.weeks()[1])
        with open(self.args[5], 'w') as f:
            json.dump({'changes': [{'at': time.strftime('%Y-%m-%d', time.gmtime(T0 - D)), 'commit': 'x', 'set': {'wip': 99}}]}, f)
        self.assertIn('scheduler.json for wip: add a row', self.weeks()[1])

    def test_no_records_and_a_week_that_is_not_over(self):
        self.assertEqual(self.weeks(now=T0 + D), (1, 'no whole week in the records yet: nothing to replay\n'))
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            self.weeks('--weeks', time.strftime('%Y-%m-%d', time.gmtime(T0 + 8 * H)), now=T0 + 6 * D)
        self.assertIn('not over yet', err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            self.weeks('--backlog', os.path.join(self.dir, 'none.json'))
        self.assertIn('no backlog file', err.getvalue())


if __name__ == '__main__':
    unittest.main()
