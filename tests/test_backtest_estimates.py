"""Tests of orchestration/sim/backtest_estimates.py. The committed sample report comes from the same made-up data:
python3 tests/test_backtest_estimates.py --fixtures DIR, then the script with --state DIR --backlog DIR/tasks.json --now 1000000000 --sample."""
import _util  # noqa: F401  isolate HOME
import contextlib, io, json, os, random, shutil, sys, tempfile, unittest

sys.path.insert(0, os.path.join(_util.CORE, 'orchestration', 'sim'))
import backtest_estimates as bt

NOW = 1_000_000_000
H, DAY = 3600, 86400


def run(qid, start, hours, grade='simple', extra=()):
    return {'id': qid, 'grade': grade, 'history': [{'ts': start, 'event': 'launch'}, *extra, {'ts': start + int(hours * H), 'event': 'done'}]}


def ledger(qid, ts, usd, **more):
    return {'ts': ts, 'id': qid, 'field': 'ledger', 'ledger': {'equiv_usd_total': usd, **more}}


def quests(runs, events=(), backlog=None):
    return bt.quests_of([('done', r) for r in runs], events, backlog or {})[0]


def write_fixtures(d):
    """72 made-up quests in 24 chains over 12 days. Times keep the same spread; costs rise every day, so cost estimates come out too low."""
    rnd, tasks, events = random.Random(7), [], []
    for sub in ('done', 'parked'):
        os.makedirs(os.path.join(d, 'quest-runs', sub), exist_ok=True)
    for g in range(24):
        at = NOW - (25 - g) * DAY // 2
        for n in range(3):
            q, hours, grade = f'g{g:02d}c{n}', rnd.uniform(0.5, 3), 'dev' if n == 2 else 'simple'
            r = run(q, at, hours, grade)
            at = r['history'][-1]['ts'] + 60
            events.append(ledger(q, at, round((1 + g / 4) * rnd.uniform(0.9, 1.1), 3)))
            tasks.append({'id': q, 'status': 'done', 'grade': grade, 'chain': f'g{g:02d}c0', 'after': [f'g{g:02d}c{n - 1}'] if n else []})
            with open(os.path.join(d, 'quest-runs', 'done', q + '.json'), 'w') as f:
                json.dump(r, f)
    with open(os.path.join(d, 'quest-runs', 'parked', 'p1.json'), 'w') as f:
        json.dump({**run('p1', NOW - 2 * DAY, 1), 'step': 'parked'}, f)
    with open(os.path.join(d, 'quest-events.jsonl'), 'w') as f:
        f.writelines(json.dumps(e) + '\n' for e in events)
    with open(os.path.join(d, 'tasks.json'), 'w') as f:
        json.dump({'tasks': tasks}, f)


class TimeOrderTest(unittest.TestCase):
    def test_only_quests_that_ended_before_the_start_count(self):
        qs = quests([run('old', NOW - 9 * H, 1), run('overlaps', NOW - H, 2), run('ends-now', NOW - H, 1), run('later', NOW + H, 1)])
        self.assertEqual(bt.history(qs, NOW)['time'], {'simple': [H]})

    def test_later_data_never_changes_an_estimate(self):
        past = [run(f'p{i}', NOW - (20 - i) * DAY, i + 1) for i in range(5)]
        later = [run('q', NOW, 1)] + [run(f'f{i}', NOW + i * H, 500) for i in range(5)]

        def est(runs):
            rows = bt.replay(quests(runs), [], {}, (None,), min_history=5)
            return next((r['p50'], r['p80']) for r in rows if (r['id'], r['by'], r['measure']) == ('q', 'grade', 'time'))
        self.assertEqual(est(past + later[:1]), (3 * H, 5 * H))
        self.assertEqual(est(past + later), (3 * H, 5 * H))

    def test_a_ledger_row_written_later_is_not_known_yet(self):
        qs = quests([run('a', NOW - 9 * H, 1)], [ledger('a', NOW - 8 * H, 1.0), ledger('a', NOW + H, 50.0)])
        self.assertEqual(bt.history(qs, NOW)['cost'], {'simple': [1.0]})
        self.assertEqual(qs['a']['cost'], 50.0)

    def test_grade_is_the_one_before_a_climb(self):
        climbed = run('a', NOW, 2, 'dev', [{'ts': NOW + H, 'event': 'escalate', 'detail': 'grade -> dev: tests failed'}])
        other = run('b', NOW, 2, 'dev', [{'ts': NOW + H, 'event': 'escalate', 'detail': 'vendor -> x/y: tests failed'}])
        self.assertEqual([q['grade'] for q in quests([climbed, other]).values()], ['simple', 'dev'])

    def test_window_drops_old_quests(self):
        qs = quests([run('old', NOW - 20 * DAY, 1), run('new', NOW - 2 * DAY, 2)])
        self.assertEqual(bt.history(qs, NOW, 14)['time'], {'simple': [2 * H]})

    def test_too_little_history_and_unknown_cost_give_no_estimate(self):
        rows = bt.replay(quests([run(f'q{i}', NOW + i * DAY, 1) for i in range(4)]), [], {}, (None,), min_history=3)
        t = [r for r in rows if (r['measure'], r['by']) == ('time', 'grade')]
        self.assertEqual([r.get('why') for r in t], ['not enough history'] * 3 + [None])
        self.assertTrue(all('real cost unknown' in r['why'] for r in rows if r['measure'] == 'cost'))

    def test_a_total_with_an_unpriced_step_is_used_and_counted(self):
        qs = quests([run('a', NOW, 1), run('b', NOW, 1)], [ledger('a', NOW + H, 2.0, unpriced={'x': {'no price': 1}}), ledger('b', NOW + H, 0)])
        self.assertEqual([(q['cost'], q['partial']) for q in qs.values()], [(2.0, True), (None, False)])

    def test_each_row_says_if_the_real_value_is_at_or_under_p50_and_p80(self):
        rows = bt.replay(quests([run(f'p{i}', NOW - (20 - i) * DAY, i + 1) for i in range(5)] + [run('q', NOW, 4)]), [], {}, (None,), min_history=5)
        row = next(r for r in rows if (r['id'], r['by'], r['measure']) == ('q', 'grade', 'time'))
        self.assertEqual((row['at_or_under_p50'], row['at_or_under_p80']), (False, True))


class GroupTest(unittest.TestCase):
    def card(self, i, **more):
        return {'id': i, 'status': 'done', **more}

    def test_groups_join_by_after_parent_and_chain(self):
        cards = [self.card('a'), self.card('b', after=['a']), self.card('c', parent='b'), self.card('d', chain='k'), self.card('e', chain='k'),
                 self.card('f'), self.card('g', after=['h']), self.card('h', status='todo')]
        backlog = {c['id']: c for c in cards}
        got, left = bt.groups_of(backlog, quests([run(i, NOW + n * H, 1) for n, i in enumerate('abcdefg')]))
        self.assertEqual(sorted(g['ids'] for g in got), [['a', 'b', 'c'], ['d', 'e']])
        self.assertEqual((got[0]['start'], got[0]['time']), (NOW, 3 * H))
        self.assertEqual(left['not finished yet'], 1)

    def test_group_with_a_cancelled_card_is_not_finished_but_a_named_successor_counts(self):
        cards = [self.card('a'), self.card('b', after=['a']), self.card('c', after=['b'], closed_as='cancelled'),
                 self.card('d'), self.card('e', after=['d']), self.card('f', after=['e'], closed_as='merged_into', closed_into='d')]
        got, left = bt.groups_of({c['id']: c for c in cards}, quests([run(i, NOW, 1) for i in 'abde']))
        self.assertEqual([g['ids'] for g in got], [['d', 'e', 'f']])
        self.assertEqual(sum(left.values()), 1)

    def test_cards_added_after_the_start_are_not_in_the_estimate(self):
        cards = [self.card('a', added=NOW - 9), self.card('b', after=['a'], added=NOW - 5)]
        later = [self.card(f'n{i}', after=['b'], added=NOW + 60) for i in range(5)]
        past = [run(f'p{i}', NOW - (9 - i) * DAY, i + 1) for i in range(5)]

        def est(cards):
            backlog = {c['id']: c for c in cards}
            qs = quests(past + [run(c['id'], NOW + n * H, 1) for n, c in enumerate(cards)])
            groups = bt.groups_of(backlog, qs)[0]
            rows = bt.replay(qs, groups, backlog, (None,), min_history=5)
            parts = bt.summarise(rows)['group', 'time']['parts']
            self.assertEqual('no cards added later' in parts, len(cards) == 2)
            return groups[0], next((r['p50'], r['p80'], r['real']) for r in rows if (r['kind'], r['by'], r['measure']) == ('group', 'grade', 'time'))
        (_, before), (group, after) = est(cards), est(cards + later)
        self.assertEqual((group['known'], len(group['ids'])), (['a', 'b'], 7))
        self.assertEqual(before[:2], after[:2])
        self.assertEqual((before[2], after[2]), (2 * H, 7 * H))          # the real value is that of the whole group

    def test_a_chain_runs_one_card_at_a_time(self):
        free, five = {i: set() for i in 'abc'}, dict.fromkeys('abc', (5, 5))
        self.assertEqual(bt.makespan(free, five), 10)
        self.assertEqual(bt.makespan(free, five, dict.fromkeys('abc', 'k')), 15)
        self.assertEqual(bt.makespan(free, five, {'a': 'k', 'b': 'k'}), 10)              # c uses the second slot

    def test_the_next_card_starts_at_the_merge_and_the_slot_is_free_at_the_end(self):
        after = {'a': set(), 'b': {'a'}}
        self.assertEqual(bt.makespan(after, {'a': (2, 9), 'b': (3, 3)}), 9)
        self.assertEqual(bt.makespan(after, {'a': (2, 9), 'b': (3, 8)}), 10)
        self.assertEqual(bt.makespan(after, {'a': (2, 9), 'b': (3, 8)}, slots=1), 17)
        self.assertEqual(bt.makespan(after, {'a': (2, 9), 'b': (3, 8)}, dict.fromkeys('ab', 'k'), slots=1), 10)    # a chain shares its slot
        merged = run('a', NOW, 5, extra=[{'ts': NOW + H, 'event': 'merged'}])
        self.assertEqual([(q['merge'], q['time']) for q in quests([merged]).values()], [(H, 5 * H)])

    def test_makespan_respects_dependencies_and_two_slots(self):
        one = dict.fromkeys('abcd', (1, 1))
        self.assertEqual(bt.makespan({i: set() for i in 'abcd'}, one), 2)
        self.assertEqual(bt.makespan({'a': set(), 'b': {'a'}, 'c': {'b'}, 'd': set()}, one), 3)
        self.assertEqual(bt.makespan({'a': set(), 'b': {'a'}, 'c': {'b'}}, {'a': (1, 1), 'c': (1, 1)}), 2)      # b never ran
        self.assertIsNone(bt.makespan({'a': {'b'}, 'b': {'a'}}, one))

    def test_parent_ends_with_its_children_and_children_wait_for_what_it_waits_for(self):
        backlog = {c['id']: c for c in (self.card('x'), self.card('m', after=['x']), self.card('c1', parent='m'), self.card('c2', parent='m'),
                                        self.card('z', after=['m']))}
        deps, parents = bt.graph(list(backlog), backlog)
        self.assertEqual((parents, deps['m'], deps['m/plan'], deps['c1']), ({'m'}, {'m/plan', 'c1', 'c2'}, {'x'}, {'m/plan'}))
        self.assertEqual(bt.makespan(deps, {i: (n, n) for i, n in {'x': 1, 'c1': 1, 'c2': 5, 'z': 1}.items()}), 7)

    def test_planning_and_final_check_of_a_parent_are_in_the_group_time(self):
        mother = run('m', NOW, 3, 'heavy', [{'ts': NOW + 159, 'event': 'planned'}, {'ts': NOW + 3 * H - 240, 'event': 'final-start'}])
        backlog = {c['id']: c for c in (self.card('m'), self.card('c', parent='m'))}
        qs = quests([mother, run('c', NOW + 159, 2)])
        self.assertEqual((qs['m']['own'], qs['c']['own']), ((159, 240), None))
        group, known = bt.groups_of(backlog, qs)[0][0], bt.history(qs, NOW + DAY)
        pools = bt.pools_of(group, qs, backlog, known, 'time', 'grade')
        self.assertEqual(bt.simulate(group, backlog, pools, 'time', 3), [159 + 2 * H + 240] * 3)

    def test_simulated_total_is_not_the_sum_of_the_p80_values(self):
        cards = [self.card('c0')] + [self.card(f'c{i}', after=[f'c{i - 1}']) for i in range(1, 10)]
        backlog, qs = {c['id']: c for c in cards}, quests([run(f'c{i}', NOW + i * H, 1) for i in range(10)])
        group, pool = bt.groups_of(backlog, qs)[0][0], list(range(1, 11))
        for m in bt.MEASURES:                              # a chain of ten: time and cost are both the sum of ten draws from 1..10
            pools = {i: [(v, v) for v in pool] if m == 'time' else pool for i in backlog}
            got = bt.simulate(group, backlog, pools, m)
            self.assertEqual((len(got), got), (2000, bt.simulate(group, backlog, pools, m)))
            self.assertAlmostEqual(bt.pct(got, 0.5), 55, delta=2)
            self.assertAlmostEqual(bt.pct(got, 0.8), 62.6, delta=2)          # mean 55 + 0.84 * sqrt(10 * 8.25)
            self.assertLess(bt.pct(got, 0.8), 10 * bt.pct(pool, 0.8))


class CoverageTest(unittest.TestCase):
    def rows(self, reals, kind='quest'):
        return [{'kind': kind, 'measure': 'time', 'window': None, 'by': 'grade', 'grade': 'dev' if n % 2 else 'simple', 'week': 'w', 'real': r,
                 'p50': 5, 'p80': 8, 'at_or_under_p50': r <= 5, 'at_or_under_p80': r <= 8} for n, r in enumerate(reals)]

    def test_share_at_or_under(self):
        rows = self.rows(range(1, 11)) + [{**self.rows([1])[0], 'grade': 'heavy', 'why': 'not enough history'}]
        del rows[-1]['p80']
        self.assertEqual(bt.coverage(rows), {'scored': 10, 'none': 1, 'p50': 0.5, 'p80': 0.8})
        self.assertEqual({p: (c[None, 'grade']['scored'], c[None, 'grade']['p80']) for p, c in bt.summarise(rows)['quest', 'time']['parts'].items()},
                         {'all': (10, 0.8), 'grade dev': (5, 0.8), 'grade heavy': (0, None), 'grade simple': (5, 0.8), 'week w': (10, 0.8)})

    def test_drop_rule(self):
        ok, low, few = ({'scored': n, 'p80': p} for n, p in ((20, 0.7), (20, 0.69), (9, 0.8)))
        self.assertEqual(bt.verdict({'a': low, 'b': ok})['good'], ['b'])
        self.assertEqual([(v['show'], v['why']) for v in (bt.verdict({'a': low, 'b': few}), bt.verdict({'a': few}))],
                         [(False, 'outside the range'), (False, 'too few checks')])


class ReportTest(unittest.TestCase):
    def test_command_on_fixtures_reads_only_and_states_the_verdicts(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        write_fixtures(d)
        files = {os.path.join(p, n) for p, _, ns in os.walk(d) for n in ns}
        before, buf = {p: os.stat(p).st_mtime_ns for p in files}, io.StringIO()
        with contextlib.redirect_stdout(buf):
            bt.main(['--state', d, '--backlog', os.path.join(d, 'tasks.json'), '--draws', '200', '--now', str(NOW), '--sample'])
        text = buf.getvalue()
        self.assertTrue(text.startswith('SAMPLE: generated from fixtures\n'))
        self.assertIn('72 finished quests and 24 finished dependency groups', text)
        self.assertIn('- **quest time**: may be shown', text)
        self.assertIn('- **quest cost**: **must not be shown**', text)
        self.assertEqual(before, {os.path.join(p, n): os.stat(os.path.join(p, n)).st_mtime_ns for p, _, ns in os.walk(d) for n in ns})


if __name__ == '__main__':
    if '--fixtures' in sys.argv:
        write_fixtures(sys.argv[sys.argv.index('--fixtures') + 1])
    else:
        unittest.main()
