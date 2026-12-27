"""The cost ledger of cards: orchestration/quest_ledger.py. Pure functions and a temporary state folder, no real state."""
import _util  # noqa: F401  replaces HOME first
import json, os, tempfile, unittest
from unittest import mock

import estimate
import quest_ledger as ql

Q = 'abcd1234'
T0, T1 = 1000, 5000


def row(ts, to, model, usage, request=Q, **kw):
    return {'ts': ts, 'seconds': 100, 'from': 'scheduler', 'to': to, 'model': model, 'model_source': 'reported',
            'request': request, 'mode': 'work', 'round': 1, 'exit': 0, 'usage': usage, **kw}


def fake_equiv(r):
    m = r.get('model')
    if m == 'long':
        return 5.0, 'long-unknown'
    if m == 'nop':
        return None, 'unverified-price'
    if m == 'local':
        return 0.0, 'free'
    return float((r.get('usage') or {}).get('input', 0)) / 1000, 'ok'


def hist(agent, win, ts, used, resets_at=None):
    return {'ts': ts, 'agent': agent, 'window': win, 'used': used, 'resets_at': resets_at}


class BuildTest(unittest.TestCase):
    def build(self, rows, history=(), resets=()):
        return ql.build(Q, T0, T1, rows, history, resets, equiv=fake_equiv)

    def test_steps_totals_and_unpriced(self):
        led = self.build([
            row(1100, 'claude', 'sonnet', {'input': 2000, 'output': 5, 'cache_read': 9}),
            row(1200, 'codex', 'nop', {'input': 1}, mode='read', exit=1),
            row(1300, 'claude', 'long', {'input': 1}, round=2),
            row(1400, 'claude', 'sonnet', {'input': 1}, request='other')])
        self.assertEqual([s['step'] for s in led['steps']], ['build', 'review', 'build'])
        self.assertEqual(led['steps'][0]['tokens'], {'input': 2000, 'output': 5, 'cache_read': 9})
        self.assertEqual(led['steps'][1]['exit'], 1)
        self.assertEqual(led['steps'][1]['equiv_usd'], None)
        self.assertEqual(led['equiv_usd_by_provider'], {'claude': 7.0})
        self.assertEqual(led['equiv_usd_total'], 7.0)
        self.assertEqual(led['unpriced'], {'codex': {'unverified-price': 1}})
        self.assertEqual(led['long_unknown_steps'], 1)
        self.assertFalse(led['dirty'])

    def test_no_rows_is_empty_not_error(self):
        led = self.build([])
        self.assertEqual((led['steps'], led['equiv_usd_total'], led['quota_delta_pct']), ([], 0.0, {}))

    def test_dirty_by_other_host_activity_only(self):
        mine = row(1100, 'claude', 'sonnet', {'input': 1})
        host = row(2000, 'claude', 'sonnet', {'input': 1}, request=None, **{'from': 'avalon'})
        other_sched = row(2000, 'claude', 'sonnet', {'input': 1}, request='zzz')
        other_vendor = row(2000, 'gemini', 'g', {'input': 1}, request=None, **{'from': 'avalon'})
        after = row(T1 + 10, 'claude', 'sonnet', {'input': 1}, request=None, **{'from': 'avalon'})
        led = self.build([mine, host, other_sched, other_vendor, after])
        self.assertEqual(led['dirty_reasons'], ['host-activity:claude'])
        self.assertFalse(self.build([mine, other_sched, other_vendor, after])['dirty'])

    def test_quota_delta_and_stale(self):
        rows = [row(1100, 'claude', 'sonnet', {'input': 1})]
        ok = self.build(rows, [hist('claude', '5h', 900, 99), hist('claude', '5h', 1000, 10), hist('claude', '5h', 3000, 12),
                               hist('claude', '5h', 5000, 14), hist('claude', '5h', 5100, 50), hist('gemini', '5h', 1100, 1)])
        self.assertEqual(ok['quota_delta_pct'], {'claude': {'5h': 4}})     # the earliest and the latest inside the window (limits included)
        self.assertFalse(ok['dirty'])
        stale = self.build(rows, [hist('claude', '5h', 4000, 10), hist('claude', '5h', 4100, 14)])
        self.assertEqual(stale['dirty_reasons'], ['quota-stale:claude/5h'])
        for few in ([], [hist('claude', '5h', 2000, 10)], [hist('claude', '5h', 900, 10), hist('claude', '5h', 5100, 20)]):
            self.assertEqual(self.build(rows, few)['quota_delta_pct'], {})

    def test_reset_marked_without_readings_in_window(self):
        rows = [row(1100, 'claude', 'sonnet', {'input': 1})]
        led = self.build(rows, [hist('claude', 'week', 900, 90, resets_at=3000)])
        self.assertEqual((led['quota_delta_pct'], led['dirty_reasons']), ({}, ['crossed-reset:claude/week']))

    def test_active_same_vendor_job_is_host_activity(self):
        rows = [row(1100, 'claude', 'sonnet', {'input': 1})]

        def act(to, frm, req=None):
            return {'request': req, 'from': frm, 'to': to, 'active': True}

        def b(active):
            return ql.build(Q, T0, T1, rows, equiv=fake_equiv, active_rows=active)
        self.assertEqual(b([act('claude', 'avalon')])['dirty_reasons'], ['host-activity:claude'])
        self.assertFalse(b([act('claude', 'scheduler'), act('claude', 'avalon', Q), act('gemini', 'avalon')])['dirty'])

    def test_read_active_parses_real_format_and_skips_dead(self):
        d = tempfile.mkdtemp(prefix='active-')

        def put(name, **kw):
            with open(os.path.join(d, f'{name}.json'), 'w') as f:
                json.dump({'id': 'j', 'request': None, 'agent': 'claude', 'frm': 'avalon', 'kind': 'write', 'mode': 'work', **kw}, f)
        n = _util.NO_PID
        put(n + 1, start='7')
        put(n + 2, start='8')
        put(n + 3)
        put('x', start='7')
        with open(os.path.join(d, f'{n + 4}.json'), 'w') as f:
            f.write('{bad')
        got = ql.read_active(d, alive=lambda pid, start: (pid, start) == (str(n + 1), '7'))
        self.assertEqual(got, [{'request': None, 'from': 'avalon', 'to': 'claude', 'active': True}])
        self.assertEqual(ql.read_active('/nonexistent-dir'), [])

    def test_step_kind_from_mode_and_explicit_kind_wins(self):
        led = self.build([row(1100, 'claude', 'sonnet', {'input': 1}),
                          row(1200, 'codex', 'sonnet', {'input': 1}, mode='read'),
                          row(1300, 'codex', 'sonnet', {'input': 1}, mode='work', kind='review')])
        self.assertEqual([s['step'] for s in led['steps']], ['build', 'review', 'review'])

    def test_plan_step_from_kind_or_plan_launch_event(self):
        rows = [row(1100, 'claude', 'opus', {'input': 1}, mode='read'),             # planning of a mothership: no kind, matched to plan-launch
                row(1150, 'claude', 'opus', {'input': 1}, mode='read', kind='plan'),
                row(3000, 'codex', 'sonnet', {'input': 1}, mode='read')]            # too far from any event: go by mode
        led = ql.build(Q, T0, T1, rows, equiv=fake_equiv, plan_launches=[1098, 'x'])
        self.assertEqual([s['step'] for s in led['steps']], ['plan', 'plan', 'review'])
        self.assertEqual([s['step'] for s in self.build(rows[:1])['steps']], ['review'])

    def test_rollup_lists_child_without_ledger(self):
        own = self.build([row(1100, 'claude', 'sonnet', {'input': 400}, mode='read')])
        led = ql.rollup(own, ['c1', 'c2', 'fix1'], {'c1': {'equiv_usd_total': 2.5}, 'fix1': {'equiv_usd_total': 1.0}})
        self.assertEqual(led['equiv_usd_total'], 0.4)                       # the mothership's own calls; the meaning has not changed
        self.assertEqual((led['children_usd_total'], led['total_with_children']), (3.5, 3.9))
        self.assertEqual((led['children_unpriced'], led['children_priced'], led['children_count']), (['c2'], 2, 3))

    def test_rollup_splits_own_calls_by_step_and_recomputes(self):
        own = {'equiv_usd_total': 1.5, 'steps': [{'step': 'plan', 'equiv_usd': 1.0}, {'step': 'review', 'equiv_usd': 0.5}]}
        old = ql.rollup(own, ['c1'], {'c1': {'equiv_usd_total': 2.0}})
        led = ql.rollup(old, ['c1', 'c2'], {'c1': {'equiv_usd_total': 2.0}, 'c2': {'equiv_usd_total': 3.0}})
        self.assertEqual(led['own_by_step'], {'plan': 1.0, 'review': 0.5})
        self.assertEqual((led['children_usd_total'], led['total_with_children'], led['children_priced']), (5.0, 6.5, 2))

    def test_mothership_without_children_yet_gets_zero_rollup(self):
        led = ql.with_children({'equiv_usd_total': 0.4, 'steps': []}, {'children': [], 'history': []}, tempfile.mkdtemp())
        self.assertEqual((led['children_usd_total'], led['total_with_children'], led['children_count']), (0.0, 0.4, 0))
        led = ql.with_children({'equiv_usd_total': 0.4}, {'history': [{'ts': 1, 'event': 'plan-launch'}]}, tempfile.mkdtemp())
        self.assertEqual(led['total_with_children'], 0.4)
        self.assertNotIn('total_with_children', ql.with_children({'equiv_usd_total': 1}, {'history': []}, '/nonexistent'))

    def test_relabel_old_ledger_review_row_near_plan_launch(self):
        old = {'steps': [{'step': 'review', 'ts': 1001}, {'step': 'review', 'ts': 5000}]}
        self.assertEqual([x['step'] for x in ql.relabel(old, [1000])['steps']], ['plan', 'review'])
        self.assertEqual(old['steps'][0]['step'], 'review')                   # old rows are not rewritten

    def test_crossed_reset_natural_and_unscheduled(self):
        rows = [row(1100, 'claude', 'sonnet', {'input': 1})]
        nat = self.build(rows, [hist('claude', 'week', 900, 90, resets_at=3000), hist('claude', 'week', 5100, 2)])
        self.assertEqual(nat['dirty_reasons'], ['crossed-reset:claude/week'])
        un = self.build(rows, [], [{'agent': 'claude', 'window': '5h', 'ts': 2000}, {'agent': 'claude', 'window': '5h', 'ts': 9000},
                                   {'agent': 'codex', 'window': '5h', 'ts': 2000}])
        self.assertEqual(un['dirty_reasons'], ['unscheduled-reset:claude/5h'])


class RecordCloseTest(unittest.TestCase):
    def test_appends_event_and_never_raises(self):
        sd = tempfile.mkdtemp(prefix='ledger-')
        with open(os.path.join(sd, 'dispatch.jsonl'), 'w') as f:
            f.write(json.dumps(row(1100, 'local', 'local', {'input': 3})) + '\nnot json\n')
        led = ql.record_close(Q, T0, T1, state_dir=sd, now=T1)
        self.assertEqual(led['equiv_usd_by_provider'], {'local': 0.0})
        self.assertEqual(led['steps'][0]['equiv_reason'], 'free')
        ev = [json.loads(l) for l in open(os.path.join(sd, 'quest-events.jsonl'))]
        self.assertEqual((len(ev), ev[0]['field'], ev[0]['id'], ev[0]['ledger']['id']), (1, 'ledger', Q, Q))
        self.assertIsNone(ql.record_close(Q, T0, T1, state_dir='/proc/nope/x', now=T1))

    def test_idempotent_second_close_writes_nothing(self):
        sd = tempfile.mkdtemp(prefix='ledger-')
        with open(os.path.join(sd, 'dispatch.jsonl'), 'w') as f:
            f.write(json.dumps(row(1100, 'local', 'local', {'input': 3})) + '\n')
        first = ql.record_close(Q, T0, T1, state_dir=sd, now=T1)
        again = ql.record_close(Q, T0, T1 + 60, state_dir=sd, now=T1 + 60)
        self.assertEqual(again, first)
        self.assertEqual(len(open(os.path.join(sd, 'quest-events.jsonl')).readlines()), 1)
        ql.record_close('other999', T0, T1, state_dir=sd, now=T1)      # other cards are still written
        self.assertEqual(len(open(os.path.join(sd, 'quest-events.jsonl')).readlines()), 2)

    def test_mothership_close_rolls_up_children_and_names_the_plan(self):
        sd = tempfile.mkdtemp(prefix='ledger-')
        os.makedirs(os.path.join(sd, 'quest-runs'))
        with open(os.path.join(sd, 'quest-runs', f'{Q}.json'), 'w') as f:
            json.dump({'id': Q, 'children': ['k1', 'k2'], 'history': [{'ts': 1100, 'event': 'plan-launch'}]}, f)
        with open(os.path.join(sd, 'dispatch.jsonl'), 'w') as f:
            f.write(json.dumps(row(1101, 'local', 'local', {'input': 3}, mode='read')) + '\n')
        with open(os.path.join(sd, 'quest-events.jsonl'), 'w') as f:      # old ledger rows are still read and not rewritten
            f.write(json.dumps({'id': 'k1', 'field': 'ledger', 'ledger': {'equiv_usd_total': 4.0}}) + '\n')
        led = ql.record_close(Q, T0, T1, state_dir=sd, now=T1)
        self.assertEqual(led['steps'][0]['step'], 'plan')
        self.assertEqual((led['equiv_usd_total'], led['children_usd_total'], led['total_with_children']), (0.0, 4.0, 4.0))
        self.assertEqual(led['children_unpriced'], ['k2'])
        self.assertIn('k1', open(os.path.join(sd, 'quest-events.jsonl')).readline())


    def test_resumed_mothership_close_again_recomputes_children(self):
        sd = tempfile.mkdtemp(prefix='ledger-')
        os.makedirs(os.path.join(sd, 'quest-runs'))
        with open(os.path.join(sd, 'quest-runs', f'{Q}.json'), 'w') as f:
            json.dump({'id': Q, 'children': ['k1', 'k2'], 'history': [{'ts': 1100, 'event': 'plan-launch'}]}, f)
        parked = ql.rollup({'equiv_usd_total': 0.4, 'steps': []}, ['k1', 'k2'], {'k1': {'equiv_usd_total': 2.0}})
        with open(os.path.join(sd, 'quest-events.jsonl'), 'w') as f:
            for e in ({'id': Q, 'field': 'ledger', 'ledger': parked}, {'id': 'k1', 'field': 'ledger', 'ledger': {'equiv_usd_total': 2.0}},
                      {'id': 'k2', 'field': 'ledger', 'ledger': {'equiv_usd_total': 3.0}}):
                f.write(json.dumps(e) + '\n')
        led = ql.record_close(Q, T0, T1, state_dir=sd, now=T1)
        self.assertEqual((led['total_with_children'], led['children_priced']), (5.4, 2))
        self.assertEqual(len(open(os.path.join(sd, 'quest-events.jsonl')).readlines()), 3)

    def test_parked_then_resumed_card_rebuilds_and_retry_is_idempotent(self):
        sd = tempfile.mkdtemp(prefix='ledger-')
        dp = os.path.join(sd, 'dispatch.jsonl')
        evp = os.path.join(sd, 'quest-events.jsonl')
        with mock.patch.object(estimate, 'equiv_usd', fake_equiv):
            with open(dp, 'w') as f:
                f.write(json.dumps(row(1100, 'claude', 'sonnet', {'input': 100}, round=1)) + '\n')
            parked = ql.record_close(Q, T0, T1, state_dir=sd, now=T1)
            self.assertEqual((len(parked['steps']), parked['equiv_usd_total']), (1, 0.1))
            self.assertEqual(len(open(evp).readlines()), 1)

            with open(dp, 'a') as f:
                f.write(json.dumps(row(5200, 'claude', 'sonnet', {'input': 500}, round=2)) + '\n')
            closed = ql.record_close(Q, T0, T1 + 1000, state_dir=sd, now=T1 + 1000)
            self.assertEqual([s['round'] for s in closed['steps']], [1, 2])
            self.assertEqual([s['equiv_usd'] for s in closed['steps']], [0.1, 0.5])
            self.assertEqual(closed['equiv_usd_total'], 0.6)
            self.assertEqual(ql.ledgers(sd, [Q])[Q]['equiv_usd_total'], 0.6)
            self.assertEqual(len(open(evp).readlines()), 2)

            retry = ql.record_close(Q, T0, T1 + 1060, state_dir=sd, now=T1 + 1060)
            self.assertEqual(retry, closed)
            self.assertEqual(len(open(evp).readlines()), 2)

if __name__ == '__main__':
    unittest.main()
