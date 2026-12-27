import _util  # noqa: F401  (replaces HOME, extends the path)
import contextlib, importlib.util, io, json, os, shutil, sys, tempfile, threading, unittest
from unittest.mock import patch

SIM = os.path.join(_util.CORE, 'orchestration', 'sim')
_spec = importlib.util.spec_from_file_location('sim_conservation', os.path.join(SIM, 'conservation.py'))
cons = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cons)
import estimate, nightly, quest_events, quest_ledger  # noqa: E402  (orchestration/ is on sys.path after loading conservation)

NOW = 1796500000                               # pinned clock; all fixture times are relative to it
T0, T1 = cons.day_range(NOW)


def _w(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write('\n'.join(json.dumps(r) for r in data) + '\n' if isinstance(data, list) else json.dumps(data))


def _read(path):
    with open(path) as f:
        return f.read()


def ev(cid, dt, a, b):
    return {'ts': T0 + dt, 'id': cid, 'field': 'status', 'from': a, 'to': b}


def ledger(qid, usds, until=T0 + 500):
    steps = [{'step': 'build', 'provider': 'claude', 'equiv_usd': u} for u in usds]
    by = sum(u for u in usds if u is not None)
    return {'id': qid, 'until': until, 'steps': steps, 'equiv_usd_by_provider': {'claude': by}, 'equiv_usd_total': by}


class FlowTest(unittest.TestCase):
    def test_in_minus_out_equals_change_in_present(self):
        evs = [ev('a', -50, None, 'todo'), ev('a', 100, 'todo', 'review'), ev('a', 200, 'review', 'done'),
               ev('b', 300, None, 'todo'), ev('c', -10, None, 'review'), ev('c', 90000, 'review', 'done')]
        r = cons.flow(evs, T0, T1)
        self.assertEqual(r['imbalances'], [])
        self.assertEqual(r['stages']['todo'], {'in': 1, 'out': 1, 'start': 1, 'end': 1, 'balance': 0})
        self.assertEqual(r['stages']['done']['end'], 1)
        self.assertTrue(all(s['in'] - s['out'] == s['end'] - s['start'] for s in r['stages'].values()))

    def test_missed_transition_is_listed_with_its_id(self):
        evs = [ev('a', 10, None, 'todo'), ev('a', 20, 'review', 'done'),      # todo -> review never recorded
               ev('b', 30, None, 'paused'), ev('b', 40, 'done', None)]       # paused -> done never recorded
        r = cons.flow(evs, T0, T1)
        self.assertIn({'check': 'flow', 'id': 'a', 'expected_from': 'todo', 'from': 'review'}, r['imbalances'])
        self.assertTrue(any(i.get('stage') == 'todo' and i['ids'] == ['a'] for i in r['imbalances']))
        self.assertTrue(any(i.get('stage') == 'paused' and i['ids'] == ['b'] for i in r['imbalances']))

    def test_snapshot_baseline_and_drift(self):
        evs = [ev('a', 10, None, 'todo'), ev('a', 20, 'todo', 'done')]
        snap = {'ts': T1 + 60, 'cards': {'a': {'status': 'done'}, 'legacy-done': {'status': 'done'}, 'legacy-paused': {'status': 'paused'}}}
        r = cons.flow(evs, T0, T1, snap)
        self.assertEqual(r['imbalances'], [])
        self.assertEqual(r['stages']['done'], {'in': 1, 'out': 0, 'start': 1, 'end': 2, 'balance': 0})
        self.assertEqual(r['stages']['paused'], {'in': 0, 'out': 0, 'start': 1, 'end': 1, 'balance': 0})
        drift = cons.flow([ev('a', 10, None, 'todo')], T0, T1, {'ts': T1 + 60, 'cards': {'a': {'status': 'done'}}})
        self.assertIn({'check': 'flow', 'id': 'a', 'expected_status': 'todo', 'snapshot': 'done'}, drift['imbalances'])
        self.assertTrue(any(i.get('stage') == 'done' and i['ids'] == ['a'] for i in drift['imbalances']))


class CostTest(unittest.TestCase):
    def test_ledger_total_equals_priced_steps(self):
        self.assertEqual(cons.ledger_check('a', ledger('a', [1.5, None, 2.25])), [])
        bad = {**ledger('a', [1.5, 2.25]), 'equiv_usd_total': 0.4}
        self.assertEqual({i['check'] for i in cons.ledger_check('a', bad)}, {'ledger'})

    def test_ledger_build_keeps_the_balance(self):
        rows = [{'request': 'q', 'ts': NOW - 300 + i, 'to': p, 'mode': 'work', 'kind': 'write'} for i, p in enumerate(('claude', 'codex', 'claude'))]
        prices = iter([(0.5, 'ok'), (None, 'long-unknown'), (1.25, 'ok')])
        led = quest_ledger.build('q', NOW - 400, NOW, rows, equiv=lambda r: next(prices))
        self.assertEqual(cons.ledger_check('q', led), [])

    def test_mothership_equals_own_plus_children(self):
        led, kids = ledger('m', [0.4]), {'c1': ledger('c1', [20.0, 6.27]), 'c2': ledger('c2', [1.0])}
        run = {'id': 'm', 'children': ['c1', 'c2', 'c3']}
        rolled = quest_ledger.rollup(led, run['children'], kids)       # the code the site shows must keep the balance
        res, bad = cons.mothership_check('m', run, rolled, kids, shown=rolled['total_with_children'])
        self.assertEqual(bad, [])
        self.assertEqual((res['expected'], res['unpriced_children']), (27.67, ['c3']))
        _, bad = cons.mothership_check('m', run, {**led, 'total_with_children': 0.4}, kids)   # the 12-09 case
        self.assertEqual(bad[0]['which'], 'stored')

    def test_mothership_lists_child_with_no_usage_step_as_unpriced(self):
        model = next(k for k, v in (estimate.prices().get('models') or {}).items()
                     if isinstance(v, dict) and v.get('verified') is not None)
        no_use = {'request': 'q-child', 'ts': NOW - 200, 'to': 'claude', 'model': model, 'mode': 'work'}
        c_led = quest_ledger.build('q-child', NOW - 300, NOW, [no_use], equiv=estimate.equiv_usd)
        self.assertEqual(c_led['unpriced'], {'claude': {'no-usage': 1}})
        p_led = ledger('q-part', [2.0, None])
        m_led = ledger('m', [0.5])
        kids = {'q-child': c_led, 'q-part': p_led}
        rolled = quest_ledger.rollup(m_led, ['q-child', 'q-part'], kids)
        res, bad = cons.mothership_check('m', {'id': 'm', 'children': ['q-child', 'q-part']}, rolled, kids, shown=rolled['total_with_children'])
        self.assertEqual((bad, res['expected'], res['unpriced_children']), ([], 2.5, ['q-child', 'q-part']))


def done_run(**kw):
    return {'id': 'q', '_where': 'done', 'started': T0 + 100,
                'stages': [{'step': 'build', 'seconds': 300, 'ended': T0 + 400}, {'step': 'test', 'seconds': 100, 'ended': T0 + 1500}],
                'history': [{'event': 'park', 'ts': T0 + 450}, {'event': 'rescue', 'ts': T0 + 1050},
            {'event': 'owner-wait', 'ts': T0 + 1050}, {'event': 'owner-answered', 'ts': T0 + 1350}], **kw}


class TimeTest(unittest.TestCase):

    def test_lead_equals_parts_plus_residual(self):
        self.assertEqual(cons.time_parts(done_run(), T0),          # 1500 = 100 + 400 + 600 + 300 + 100
                         {'lead': 1500, 'waiting': 100, 'steps': 400, 'parked': 600, 'blocked': 300, 'residual': 100})

    def test_double_counted_time_is_an_imbalance(self):
        run = done_run(stages=[{'step': 'build', 'seconds': 1300, 'ended': T0 + 1500}])   # build overlaps the park
        stats, bad = cons.time_check([run], {'q': T0}, T0, T1)
        self.assertEqual((stats['quests'], [b['id'] for b in bad]), (1, ['q']))
        self.assertLess(bad[0]['residual'], -cons.TIME_TOL_S)

    def test_residual_percentiles_are_reported(self):
        runs = [done_run(id=f'q{i}', stages=[{'step': 'build', 'seconds': 400 - i * 10, 'ended': T0 + 1500}]) for i in range(10)]
        stats, bad = cons.time_check(runs, {f'q{i}': T0 for i in range(10)}, T0, T1)
        self.assertEqual((bad, stats['quests'], stats['residual_p50_s'], stats['residual_p95_s']), ([], 10, 150, 190))

    def test_confirm_wait_stage_is_not_double_counted_with_owner_wait(self):
        run = {'id': 'c1', '_where': 'done', 'started': T0 + 100,
               'stages': [{'step': 'build', 'started': T0 + 100, 'ended': T0 + 400, 'seconds': 300},
                          {'step': 'confirm', 'started': T0 + 400, 'ended': T0 + 1000, 'seconds': 600},
                          {'step': 'deploy', 'started': T0 + 1100, 'ended': T0 + 1200, 'seconds': 100}],
               'history': [{'event': 'owner-wait', 'ts': T0 + 400}, {'event': 'owner-answered', 'ts': T0 + 1000}]}
        self.assertEqual(cons.time_parts(run, T0),
                         {'lead': 1200, 'waiting': 100, 'steps': 400, 'parked': 0, 'blocked': 600, 'residual': 100})
        self.assertEqual(cons.time_check([run], {'c1': T0}, T0, T1)[1], [])

    def test_system_blocked_span_and_trimmed_blocked_seconds_counted(self):
        run = {'id': 'b1', '_where': 'done', 'started': T0 + 100,
               'stages': [{'step': 'build', 'started': T0 + 100, 'ended': T0 + 300, 'seconds': 200},
                          {'step': 'test', 'started': T0 + 800, 'ended': T0 + 1000, 'seconds': 200}],
               'history': [{'event': 'blocked', 'rule': 'quiet_window', 'ts': T0 + 300},
                           {'event': 'unblocked', 'rule': 'quiet_window', 'ts': T0 + 800}]}
        self.assertEqual(cons.time_parts(run, T0),
                         {'lead': 1000, 'waiting': 100, 'steps': 400, 'parked': 0, 'blocked': 500, 'residual': 0})
        trimmed = {**run, 'blocked_seconds': {'quiet_window': 700},
                   'stages': [{'step': 'build', 'started': T0 + 100, 'ended': T0 + 300, 'seconds': 200},
                              {'step': 'test', 'started': T0 + 1000, 'ended': T0 + 1200, 'seconds': 200}],
                   'history': [{'event': 'blocked', 'rule': 'quiet_window', 'ts': T0 + 800},
                               {'event': 'unblocked', 'rule': 'quiet_window', 'ts': T0 + 1000}]}
        self.assertEqual(cons.time_parts(trimmed, T0)['blocked'], 700)


class DailyTest(unittest.TestCase):
    def setUp(self):
        self.s = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.s, True)
        self.bl = os.path.join(self.s, 'tasks.json')
        _w(self.bl, {'tasks': [{'id': 'q', 'added': T0}]})
        _w(f'{self.s}/quest-runs/done/q.json', done_run())

    def test_clean_day_writes_report_without_note(self):
        _w(f'{self.s}/quest-events.jsonl', [ev('q', 0, None, 'todo'), ev('q', 1500, 'todo', 'done'),
                                            {'id': 'q', 'field': 'ledger', 'ledger': ledger('q', [1.0])}])
        out = cons.daily(NOW, self.s, self.bl)
        rep = json.loads(_read(out))
        self.assertEqual((rep['imbalances'], rep['ledgers_checked'], rep['time']['residual_p50_s']), ([], 1, 100))
        self.assertFalse(os.path.exists(f'{self.s}/conservation-notes.jsonl'))
        self.assertIsNone(cons.daily(NOW + 60, self.s, self.bl))           # once a day

    def test_imbalance_raises_one_note(self):
        _w(f'{self.s}/quest-events.jsonl', [{'id': 'q', 'field': 'ledger', 'ledger': {**ledger('q', [1.0]), 'equiv_usd_total': 3}}])
        cons.daily(NOW, self.s, self.bl)
        notes = _read(f'{self.s}/conservation-notes.jsonl').splitlines()
        self.assertEqual((len(notes), json.loads(notes[0])['ids']), (1, ['q']))

    def test_report_catches_missing_shown_rollup_for_mothership(self):
        mom = {**done_run(id='m'), 'children': ['c1'], 'ledger': ledger('m', [0.4])}
        _w(f'{self.s}/quest-runs/done/m.json', mom)
        _w(f'{self.s}/quest-events.jsonl', [{'id': 'c1', 'field': 'ledger', 'ledger': ledger('c1', [26.27])},
                                            {'id': 'm', 'field': 'ledger', 'ledger': ledger('m', [0.4])}])
        with patch.object(quest_ledger, 'with_children', side_effect=lambda led, run, sd: led):
            rep = cons.report(self.s, T0, T1, self.bl)
        self.assertTrue(any(i.get('check') == 'mothership' and i.get('id') == 'm' and i.get('which') == 'shown'
                            for i in rep['imbalances']))

    def test_nightly_and_quest_events_sync_hook(self):
        _w(f'{self.s}/quest-events.jsonl', [ev('q', 0, None, 'todo'), ev('q', 1500, 'todo', 'done')])
        out = nightly.conservation(NOW, self.s, self.bl)
        self.assertTrue(out and os.path.exists(out))
        self.assertIsNone(nightly.conservation(NOW + 60, self.s, self.bl))
        called = []
        with patch.object(quest_events, 'sync', return_value=[]), \
                patch.object(nightly, 'conservation', side_effect=lambda: called.append(1) or None), \
                patch('quest_survival.run_daily', return_value=None), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(quest_events.main(['sync']), 0)
        self.assertEqual(called, [1])
        with patch.object(quest_events, 'sync', return_value=[]), \
                patch.object(nightly, 'conservation', side_effect=RuntimeError('boom')), \
                patch('quest_survival.run_daily', return_value=None), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(quest_events.main(['sync']), 0)

    def test_cli_exit_codes_with_pinned_range(self):
        _w(f'{self.s}/quest-events.jsonl', [ev('q', 0, None, 'todo'), ev('q', 1500, 'todo', 'done')])
        t0, t1 = cons.datetime.fromtimestamp(T0, cons.TZ).isoformat(), cons.datetime.fromtimestamp(T1, cons.TZ).isoformat()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cons.main(['report', '--from', t0, '--to', t1, '--state', self.s, '--backlog', self.bl])
        self.assertEqual((rc, json.loads(buf.getvalue())['imbalances']), (0, []))
        _w(f'{self.s}/quest-events.jsonl', [{'id': 'q', 'field': 'ledger', 'ledger': {**ledger('q', [1.0]), 'equiv_usd_total': 9}}])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cons.main(['report', '--from', t0, '--to', t1, '--state', self.s, '--backlog', self.bl]), 1)

    def test_removed_backlog_card_falls_back_to_status_event_arrival(self):
        _w(self.bl, {'tasks': []})
        arch = {'id': 'q-arch', '_where': 'done', 'started': T0 + 800,
                'stages': [{'step': 'build', 'started': T0 + 800, 'ended': T0 + 1000, 'seconds': 200}],
                'history': [{'event': 'done', 'ts': T0 + 1100}]}
        _w(f'{self.s}/quest-runs/done/q-arch.json', arch)
        _w(f'{self.s}/quest-events.jsonl', [ev('q-arch', 100, None, 'todo'), ev('q-arch', 1100, 'todo', 'done')])
        runs, _, _, arrivals, _ = cons.load(self.s, self.bl)
        self.assertEqual(arrivals['q-arch'], T0 + 100)
        got = cons.time_parts(next(r for r in runs if r['id'] == 'q-arch'), arrivals['q-arch'])
        self.assertEqual(got, {'lead': 1000, 'waiting': 700, 'steps': 200, 'parked': 0, 'blocked': 0, 'residual': 100})

    def test_concurrent_daily_writes_only_one_note(self):
        _w(f'{self.s}/quest-events.jsonl', [{'id': 'q', 'field': 'ledger', 'ledger': {**ledger('q', [1.0]), 'equiv_usd_total': 3}}])
        barrier, real_report, results = threading.Barrier(2), cons.report, []

        def synced_report(*a, **kw):
            barrier.wait(timeout=5)
            return real_report(*a, **kw)

        with patch.object(cons, 'report', side_effect=synced_report):
            ts = [threading.Thread(target=lambda: results.append(cons.daily(NOW, self.s, self.bl))) for _ in range(2)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(timeout=5)
        self.assertEqual(sum(r is not None for r in results), 1)
        self.assertEqual(len(_read(f'{self.s}/conservation-notes.jsonl').splitlines()), 1)
        self.assertEqual([n for n in os.listdir(f'{self.s}/conservation') if n.endswith('.tmp')], [])


if __name__ == '__main__':
    unittest.main()
