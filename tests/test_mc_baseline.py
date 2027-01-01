"""Tests of orchestration/sim/mc_baseline.py. The committed sample report comes from the same made-up data:
python3 tests/test_mc_baseline.py --fixtures DIR, then the script with --state DIR --backlog DIR/tasks.json --history DIR/none.json --now 1000000000 --sample."""
import _util  # noqa: F401  isolate HOME
import contextlib, io, json, os, random, shutil, sys, tempfile, time, unittest

sys.path.insert(0, os.path.join(_util.CORE, 'orchestration', 'sim'))
import mc_baseline as mc

NOW = 1_000_000_000
H, DAY = 3600, 86400
TODAY = (NOW + mc.TPE) // DAY * DAY - mc.TPE          # the last midnight in Taipei


def merged(start, *merges):
    return {'started': start, 'history': [{'ts': t, 'event': 'merged'} for t in merges]}


def write_fixtures(d, days=42):
    """Made-up quests: 2 to 8 start on each of the last `days` whole days, each released 2 hours before its start; one is parked for good."""
    rnd, tasks, events = random.Random(7), [], []
    for sub in ('done', 'parked'):
        os.makedirs(os.path.join(d, 'quest-runs', sub), exist_ok=True)

    def write(sub, q, t, stages, history):
        at, st = 0, []
        for step, secs in stages:
            st.append({'step': step, 'started': t + at, 'ended': t + at + secs, 'outcome': 'ok'})
            at += secs
        with open(os.path.join(d, 'quest-runs', sub, q + '.json'), 'w') as f:
            json.dump({'id': q, 'started': t, 'grade': 'dev', 'built_by': ['claude'], 'files': [q + '.py'], 'stages': st,
                       'history': [{'ts': t + dt, 'event': e} for e, dt in history]}, f)
        tasks.append({'id': q, 'priority': 'P1', 'contract': {'allowed_paths': [q + '.py']}})
        events.append({'ts': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t - 2 * H)), 'id': q, 'field': 'status', 'from': None, 'to': 'todo'})
    for day in range(days):
        n = rnd.randint(2, 8)
        for i in range(n):
            build = rnd.randint(1200, 5400)
            a, b = build + 600, build + 900
            write('done', f'd{day:02d}q{i}', TODAY - (days - day) * DAY + i * 20 * H // n, [('build', build), ('test', 600), ('review', 300), ('verify', 600)],
                  [('launch', 0), ('built', build), ('tests-ok', a), ('accepted', b), ('merged', b), ('verified', b + 600), ('done', b + 600)])
    write('parked', 'p1', TODAY - 3 * DAY, [('build', 1800)], [('launch', 0), ('built', 1800), ('park', 1800)])
    with open(os.path.join(d, 'quest-events.jsonl'), 'w') as f:
        f.writelines(json.dumps(e) + '\n' for e in events)
    with open(os.path.join(d, 'tasks.json'), 'w') as f:
        json.dump({'tasks': tasks}, f)


class DailyTest(unittest.TestCase):
    def test_whole_days_only_and_a_quest_counts_once_at_its_first_merge(self):
        runs = [merged(TODAY - 3 * DAY - H, TODAY - 3 * DAY - 60), merged(TODAY - 3 * DAY, TODAY - 3 * DAY), merged(TODAY - 2 * DAY, TODAY - DAY - 1, TODAY - 5),
                merged(TODAY - DAY), merged(TODAY, TODAY + 60)]
        self.assertEqual(mc.daily(runs, NOW), (TODAY - 3 * DAY, [1, 1, 0]))      # the cut first day and today are not in it
        self.assertEqual(mc.daily([], NOW), (None, []))


class ResamplingTest(unittest.TestCase):
    def test_same_days_give_the_same_total_and_only_the_last_k_count(self):
        self.assertEqual(mc.resample([99] * 5 + [3] * 7, 7, 50), (21, 21, 21))
        self.assertIsNone(mc.resample([3] * 6, 7, 50))

    def test_range_matches_the_known_distribution(self):
        # each day is 0 or 10 with equal chance: the total is 10 x binomial(7, 1/2), whose p15 / p50 / p85 are 2, 3 or 4, and 5
        lo, mid, hi = mc.resample([0, 10] * 7, 14, 5000)
        self.assertEqual((lo, hi), (20, 50))
        self.assertIn(mid, (30, 40))

    def test_same_seed_same_forecast(self):
        past = [random.Random(1).randint(0, 30) for _ in range(28)]
        self.assertEqual(mc.resample(past, 28, 300, 'a'), mc.resample(past, 28, 300, 'a'))


class BacktestTest(unittest.TestCase):
    COUNTS = [random.Random(i).randint(0, 20) for i in range(30)]

    def test_split(self):
        rows = mc.backtest(self.COUNTS, 14, 50)
        self.assertEqual([r['day'] for r in rows], list(range(14, 24)))
        self.assertEqual((rows[0]['naive'], rows[0]['real']), (sum(self.COUNTS[7:14]), sum(self.COUNTS[14:21])))
        self.assertEqual(mc.backtest(self.COUNTS[:20], 14, 50), [])

    def test_later_days_never_change_a_forecast(self):
        guess = lambda rows: [(r['lo'], r['mid'], r['hi'], r['naive']) for r in rows if r['day'] <= 20]
        changed = self.COUNTS[:20] + [1000] * 10
        for k in mc.WINDOWS[:2]:
            self.assertEqual(guess(mc.backtest(self.COUNTS, k, 200)), guess(mc.backtest(changed, k, 200)))
        self.assertNotEqual([r['real'] for r in mc.backtest(self.COUNTS, 7, 50)], [r['real'] for r in mc.backtest(changed, 7, 50)])

    def test_verdicts(self):
        row = lambda mid, naive, real=100: {'lo': mid - 10, 'mid': mid, 'hi': mid + 10, 'naive': naive, 'real': real}
        j = mc.judge([row(100, 130)] * 6 + [row(120, 105)])
        self.assertEqual((j['n'], j['hits'], j['naive_hits'], j['verdict']), (7, 6, 1, 'beats it'))
        self.assertAlmostEqual(j['miss'], 20 / 7)
        self.assertAlmostEqual(j['naive_miss'], 185 / 7)
        self.assertEqual(mc.judge([row(100, 130)] * 6)['verdict'], 'too few')
        self.assertEqual(mc.judge([])['verdict'], 'too few')
        self.assertEqual(mc.judge([row(120, 120)] * 9)['verdict'], 'does not beat it')          # a tie is not a win
        self.assertEqual(mc.judge([row(109.8, 110)] * 9)['verdict'], 'does not beat it')        # nor is a hair

    def test_drop_rule(self):
        said = lambda *v: mc.conclusion({k: {'verdict': x} for k, x in zip(mc.WINDOWS, v)})
        self.assertIn('It applies', said('does not beat it', 'does not beat it', 'too few'))
        self.assertIn('Not proven yet', said('too few', 'too few', 'too few'))
        self.assertIn('last 14 days beats', said('does not beat it', 'beats it', 'too few'))


class LittleTest(unittest.TestCase):
    def test_exact_when_the_week_starts_and_ends_empty(self):
        r = mc.little([(0, DAY), (DAY, 4 * DAY), (2 * DAY, 4 * DAY)], 0, 6 * DAY)      # 1 + 3 + 2 quest days in 6 days
        self.assertEqual((r['left'], r['wip'], r['rate'], r['lead'], r['gap']), (3, 1.0, 0.5, 2.0, 0.0))

    def test_gap_is_the_open_quests_minus_the_time_before_the_week(self):
        r = mc.little([(-4 * DAY, 2 * DAY), (6 * DAY, None), (8 * DAY, 11 * DAY), (-DAY, -5), (10 * DAY, 12 * DAY)], 0, 10 * DAY)
        # inside: 2 + 4 + 2 quest days in 10 days; one left, after 6 days
        for k, want in {'left': 1, 'wip': 0.8, 'rate': 0.1, 'lead': 6.0, 'product': 0.6, 'gap': 0.2, 'open': 0.6, 'before': 0.4, 'bad': 0}.items():
            self.assertAlmostEqual(r[k], want, msg=k)

    def test_impossible_and_missing_quests(self):
        self.assertEqual(mc.little([(5 * H, 4 * H)], 0, DAY)['bad'], 1)
        r = mc.little([], 0, DAY)
        self.assertEqual((r['wip'], r['gap']), (0, 0))

    def test_which_quests_count_and_when_they_leave(self):
        q = lambda i, merges=(), end='done', closed=None: {'id': i, 'merges': list(merges), 'end': end, 'closed_ts': closed}
        deck = {'header': {'t0': 100}, 'quests': [q('twice', [150, 190]), q('before', [50, 160]), q('report'), q('closed', end='dropped', closed=170),
                                                     q('closed-first', end='dropped', closed=110), q('never-started')]}
        rows = [{'id': x['id'], 'start': None if x['id'] == 'never-started' else 120, 'merges': x['merges'], 'done': 200} for x in deck['quests']]
        self.assertEqual(mc.spans(deck, rows, 'start'), [(120, 150), (120, 200), (120, 170)])


class ClosedByHandTest(unittest.TestCase):
    T0 = TODAY - 7 * DAY

    def load(self, history, closed_as, closed, until=NOW):
        """One quest started a day before the week and closed on the board at `closed`, read from files as the command does."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        start, iso = self.T0 - DAY, lambda t: time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(t))
        os.makedirs(os.path.join(d, 'quest-runs', 'done'))
        files = {'quest-runs/done/a.json': {'id': 'a', 'started': start, 'history': [{'ts': t, 'event': e} for t, e in history],
                                            'stages': [{'step': 'build', 'started': start, 'ended': start + H, 'outcome': 'ok'}]},
                 'tasks.json': {'tasks': [{'id': 'a', 'priority': 'P1', 'status': 'done', 'closed_as': closed_as, 'closed_at': closed}]},
                 'quest-events.jsonl': {'ts': iso(closed), 'id': 'a', 'field': 'status', 'from': 'paused', 'to': 'done'}}
        for name, body in files.items():
            with open(os.path.join(d, name), 'w') as f:
                f.write(json.dumps(body) + '\n')
        return mc.weekdeck.load(d, os.path.join(d, 'tasks.json'), until=until)

    def merges(self, rec):
        return [h['ts'] for h in rec['runs'][0]['history'] if h['event'] == 'merged']

    def test_a_merge_by_hand_counts_once_also_when_the_run_has_a_finish_event(self):
        park, t = (self.T0 - DAY + H, 'park'), self.T0 + 2 * DAY + H
        for kind in mc.weekdeck.BY_HAND:
            for more in ([], [(t, 'done')], [(t, 'done'), (t, 'merged')], [(t - 60, 'merged'), (t, 'done')]):
                rec = self.load([park, *more], kind, t)
                self.assertEqual(len(self.merges(rec)), 1, (kind, more))
                self.assertEqual(sum(h['event'] == 'done' for h in rec['runs'][0]['history']), 1)
                self.assertEqual(mc.daily(rec['runs'], NOW)[1], [0, 0, 0, 1, 0, 0, 0, 0])
                self.assertEqual(mc.weekdeck.before(rec, NOW)['delays'], {})        # no sample of how long a rescue takes
        self.assertEqual(self.merges(self.load([park, (t, 'done')], 'superseded', t)), [])
        self.assertEqual(self.merges(self.load([park, (t, 'done')], 'merged', t, until=t)), [])
        again = self.load([(park[0] - 60, 'merged'), park, (t, 'done')], 'relanded_by_avalon', t)      # undone, then merged again
        self.assertEqual(self.merges(again), [park[0] - 60, t])

    def test_a_replaced_card_is_in_progress_until_it_was_closed(self):
        rec = self.load([(self.T0 - DAY + H, 'park')], 'superseded', self.T0 + 1.75 * DAY)
        rows = mc.law(rec, TODAY, [])
        self.assertEqual(len(rows), 4)
        for who, what, r in rows:                           # 1 day before the week and 1.75 days in it
            for k, want in {'left': 1, 'wip': 0.25, 'lead': 2.75, 'before': 1 / 7, 'gap': -1 / 7, 'open': 0, 'bad': 0}.items():
                self.assertAlmostEqual(r[k], want, msg=f'{who} {what} {k}')


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def report(self, days, *more):
        write_fixtures(self.dir, days)
        seen = lambda: {os.path.join(p, f): os.stat(os.path.join(p, f)).st_mtime_ns for p, _, fs in os.walk(self.dir) for f in fs}
        before, out = seen(), io.StringIO()
        with contextlib.redirect_stdout(out):
            mc.main(['--state', self.dir, '--backlog', os.path.join(self.dir, 'tasks.json'), '--history', os.path.join(self.dir, 'none.json'),
                     '--now', str(NOW), '--draws', '200', *more])
        self.assertEqual(seen(), before)                    # read-only
        return out.getvalue()

    def test_sample_has_every_part(self):
        text = self.report(22, '--sample')
        self.assertTrue(text.startswith('SAMPLE: generated from fixtures\n'))
        for part in (f'--out {mc.REPORT}`', 'Drop rule', '| last 28 days | not enough days', '| records | released |', '| simulator | released |',
                     '| records | started |', '| simulator | started |', 'How to read the gap', 'What is unknown'):
            self.assertIn(part, text)

    def test_short_history_says_what_is_missing(self):
        text = self.report(5)
        self.assertFalse(text.startswith('SAMPLE'))
        self.assertIn('Not proven yet', text)
        self.assertIn('Not computed: it needs 7 whole days', text)

    def test_no_records(self):
        write_fixtures(self.dir, 0)
        os.remove(os.path.join(self.dir, 'quest-runs', 'parked', 'p1.json'))
        with self.assertRaises(SystemExit):
            mc.main(['--state', self.dir, '--backlog', os.path.join(self.dir, 'tasks.json'), '--now', str(NOW)])


if __name__ == '__main__':
    if sys.argv[1:2] == ['--fixtures']:
        write_fixtures(sys.argv[2])
    else:
        unittest.main()
