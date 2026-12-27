"""The rule engine (orchestration/rules): the first rule that blocks ends the evaluation, abstain lets the card pass, a broken rule blocks,
policy_hash. It also fixes the order of reasons in the existing scheduler._gate, which must not change when rules move."""
import _util  # noqa: F401  replaces HOME first
import copy, json, os, tempfile, unittest
from unittest import mock

import rules
import scheduler
from rules import ABSTAIN, ALLOW, DENY, Rule, evaluate, policy_hash, result


def deny(code):
    return Rule(f'deny_{code}', lambda s, c, cfg, p: (code, 'blocked'))


def abstain(rid='quiet'):
    return Rule(rid, lambda s, c, cfg, p: None)


def boom(s, c, cfg, p):
    raise RuntimeError('broken rule')


class TestEvaluator(unittest.TestCase):
    def test_first_deny_stops(self):
        seen = []
        tail = Rule('tail', lambda s, c, cfg, p: seen.append(1))
        out = evaluate([abstain(), deny('a'), deny('b'), tail], {}, {}, {})
        self.assertEqual((out['decision'], out['rule_id'], out['reason_code']), (DENY, 'deny_a', 'a'))
        self.assertEqual([r['rule_id'] for r in out['trace']], ['quiet', 'deny_a'])
        self.assertEqual(seen, [])

    def test_abstain_and_allow_pass(self):
        ok = Rule('ok', lambda s, c, cfg, p: result('ok', ALLOW))
        out = evaluate([abstain(), ok, abstain('q2')], {}, {}, {})
        self.assertEqual(out['decision'], ALLOW)
        self.assertEqual([r['decision'] for r in out['trace']], [ABSTAIN, ALLOW, ABSTAIN])
        self.assertEqual(evaluate([], {}, {}, {})['decision'], ALLOW)

    def test_raising_rule_is_rule_error_deny(self):
        out = evaluate([abstain(), Rule('bad', boom), deny('later')], {}, {}, {})
        self.assertEqual((out['decision'], out['rule_id'], out['reason_code']), (DENY, 'bad', rules.RULE_ERROR))
        self.assertIn('broken rule', out['detail'])
        junk = Rule('junk', lambda s, c, cfg, p: {'decision': 'maybe'})
        self.assertEqual(evaluate([junk], {}, {}, {})['reason_code'], rules.RULE_ERROR)

    def test_rule_sees_inputs_and_params(self):
        r = Rule('cpu', lambda s, c, cfg, p: ('cpu', c['id']) if s['cpu'] >= p['max'] else None, {'max': 20})
        self.assertEqual(evaluate([r], {'cpu': 30}, {'id': 'q1'}, {})['detail'], 'q1')
        self.assertEqual(evaluate([r], {'cpu': 5}, {'id': 'q1'}, {})['decision'], ALLOW)

    def test_result_shape(self):
        self.assertEqual(set(result('x', DENY, 'c', 'd')), {'rule_id', 'decision', 'reason_code', 'detail'})
        with self.assertRaises(ValueError):
            result('x', 'block')


class TestPolicyHash(unittest.TestCase):
    def rs(self, cpu=20, order=('a', 'b')):
        return [Rule(i, None, {'max': cpu} if i == 'a' else {}) for i in order]

    def test_stable(self):
        h = policy_hash(self.rs())
        self.assertEqual(h, policy_hash(self.rs()))
        self.assertEqual(len(h), 12)
        self.assertEqual(policy_hash([Rule('a', None, {'x': 1, 'y': 2})]), policy_hash([Rule('a', None, {'y': 2, 'x': 1})]))

    def test_changes_on_ids_order_params(self):
        base = policy_hash(self.rs())
        self.assertNotEqual(base, policy_hash(self.rs(cpu=25)))
        self.assertNotEqual(base, policy_hash(self.rs(order=('b', 'a'))))
        self.assertNotEqual(base, policy_hash(self.rs(order=('a', 'c'))))
        self.assertNotEqual(base, policy_hash(self.rs(order=('a',))))


class TestGateOrderCharacterization(unittest.TestCase):
    """One card is stopped by every gate at once; as they are lifted one by one, the reasons must appear in the existing order."""

    def test_gate_reason_order(self):
        st = {
            'head': {'id': 'H', 'priority': 'P3', 'chain': 'c1', 'after': ['X'], 'excl': ['R'], 'allowed': ['a.py']},
            'by_id': {'X': {'id': 'X', 'state': 'queued'}, 'R': {'id': 'R', 'state': 'running', 'allowed': ['a.py']}},
            'snap': {'unmerged_count': 5, 'quota_ok': {}, 'psi_cpu': None, 'psi_mem': 50, 'quota_waste': False,
                     'running': [{'id': 'R'}], 'files': [], 'steps': {}},
            'slots': 9, 'running_ids': {'R': None}, 'chains': {'c1'},
        }

        def gate():
            s = copy.deepcopy(st)
            head = s['head']
            return scheduler._gate(head, head.get('chain'), s['snap'], {}, s['by_id'], s['slots'], s['running_ids'], s['chains'])

        steps = [
            ('chain', 'chain c1 is already running', lambda: st.update(chains=set())),
            ('drain', 'drain mode:', lambda: st['snap'].update(unmerged_count=0)),
            ('slots', 'slots full:', lambda: st.update(slots=0)),
            ('after', 'waiting on X to merge', lambda: st['by_id']['X'].update(state='merged')),
            ('excl', 'mutually exclusive with running R', lambda: st['head'].update(excl=[])),
            ('overlap', 'overlaps running R on a.py', lambda: st['head'].update(allowed=['b.py'])),
            ('quota', 'no provider has quota', lambda: st['snap'].update(quota_ok={'claude': True})),
            ('pressure_unknown', 'host pressure unknown', lambda: st['snap'].update(psi_cpu=50)),
            ('cpu', 'CPU pressure 50', lambda: st['snap'].update(psi_cpu=0)),
            ('memory', 'memory pressure 50', lambda: st['snap'].update(psi_mem=0)),
            ('p3', 'P3 only starts', lambda: st['snap'].update(quota_waste=True)),
        ]
        for name, prefix, fix in steps:
            why = gate()
            self.assertIsNotNone(why, name)
            self.assertTrue(why.startswith(prefix), f'{name}: {why!r}')
            fix()
        self.assertIsNone(gate())


# ---------- start rules (rules/start.py) compared with the old decide / _gate on the same snapshot ----------

from rules import layers, start  # noqa: E402

OK_SNAP = {'now': 1000, 'data_at': 990, 'taipei_hm': '12:00', 'unmerged_count': 0, 'quota_ok': {'claude': True},
           'psi_cpu': 0, 'psi_mem': 0, 'quota_waste': False, 'running': [], 'files': [], 'steps': {}}
WINDOW = {'window': ['22:30', '01:15']}


def setUpModule():         # the old path uses the same window: the test brings its own rule and does not need this machine's settings
    unittest.enterModuleContext(mock.patch.object(scheduler, 'quiet_window', return_value=tuple(WINDOW['window'])))


def snap_with(head, others=(), **kw):
    s = copy.deepcopy(OK_SNAP)
    s.update(quests=[head, *others], **kw)
    return s


def old_gate(snap, head, cfg):
    by_id = {q['id']: q for q in snap['quests']}
    running, chains, used = scheduler._running_slots(snap, by_id)
    return scheduler._gate(head, head.get('chain'), snap, cfg, by_id, used, running, chains)


def engine(snap, head, cfg, window=WINDOW):
    rs = start.start_rules([{'id': 'trading_window', 'params': window}])
    return evaluate([r for r in rs if r.id in start.DECIDE_ORDER], snap, head, cfg)


class TestStartRules(unittest.TestCase):
    def head(self, **kw):
        return {'id': 'H', 'priority': 'P1', 'state': 'queued', **kw}

    def same_as_gate(self, rid, head, others=(), cfg=None, **kw):
        cfg = cfg or {}
        snap = snap_with(head, others, **kw)
        why = old_gate(snap, head, cfg)
        self.assertIsNotNone(why)
        out = engine(snap, head, cfg)
        self.assertEqual((out['rule_id'], out['reason_code'], out['detail']), (rid, rid, why))

    def same_as_decide(self, rid, head, window=WINDOW, **kw):
        snap = snap_with(head, **kw)
        old = scheduler.decide(copy.deepcopy(snap), {})
        self.assertEqual(old['action'], 'noop')
        out = engine(snap, head, {}, window)
        self.assertEqual((out['rule_id'], out['detail']), (rid, old['reason']))

    def test_all_pass(self):
        h = self.head()
        self.assertIsNone(old_gate(snap_with(h), h, {}))
        self.assertEqual(engine(snap_with(h), h, {})['decision'], ALLOW)

    def test_a3_quota_data_missing_and_stale(self):
        self.same_as_decide('quota_data', self.head(), data_at=None)
        self.same_as_decide('quota_data', self.head(), data_at=1000 - scheduler.STALE_S - 5)

    def test_a9_trading_window(self):
        self.same_as_decide('trading_window', self.head(), taipei_hm='23:00')
        self.same_as_decide('trading_window', self.head(), taipei_hm='00:40')
        h = self.head()
        self.assertEqual(engine(snap_with(h, taipei_hm='23:00'), h, {}, window={})['decision'], ALLOW)

    def test_a9_window_only_from_environment_layer(self):
        env = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), 'environments.json')
        with open(env, 'w') as f:
            json.dump({'environments': {}, 'rules': {'rules': [{'id': 'trading_window', 'params': WINDOW}]}}, f)
        specs = layers.load({}, env_path=env)['specs']
        tw = next(s for s in specs if s['id'] == 'trading_window')
        self.assertEqual((tw['layer'], tw['params']), ('environment', WINDOW))
        self.assertEqual(start.start_rules(specs)[1].params, WINDOW)
        with open(start.__file__) as f:
            self.assertNotRegex(f.read(), r"\d\d:\d\d")

    def test_a11_chain(self):
        self.same_as_gate('chain', self.head(chain='c1'), [{'id': 'S', 'state': 'running', 'chain': 'c1'}],
                          running=[{'id': 'S'}])

    def test_a12_drain(self):
        self.same_as_gate('drain', self.head(priority='P2'), unmerged_count=3)

    def test_a13_slots(self):
        self.same_as_gate('slots', self.head(), running=[{'id': 'R1'}, {'id': 'R2'}])

    def test_a14_after(self):
        self.same_as_gate('after', self.head(after=['X']), [{'id': 'X', 'state': 'queued'}])
        self.same_as_gate('after', self.head(after=['Y']))

    def test_a15_excl(self):
        self.same_as_gate('excl', self.head(excl=['R']), [{'id': 'R', 'state': 'running'}], running=[{'id': 'R'}])

    def test_a16_overlap(self):
        self.same_as_gate('overlap', self.head(allowed=['a.py']), [{'id': 'R', 'state': 'running', 'allowed': ['a.py']}],
                          running=[{'id': 'R'}])

    def test_a17_quota_ok(self):
        self.same_as_gate('quota_ok', self.head(), quota_ok={})
        self.same_as_gate('quota_ok', self.head(crew=['gemini']))

    def test_a18_pressure_unknown_cpu_memory(self):
        self.same_as_gate('pressure_unknown', self.head(), psi_cpu=None)
        self.same_as_gate('pressure_unknown', self.head(), psi_mem=None)
        self.same_as_gate('cpu', self.head(), psi_cpu=30)
        self.same_as_gate('memory', self.head(), psi_mem=30)

    def test_a19_p3(self):
        self.same_as_gate('p3', self.head(priority='P3'))

    def test_core_rule_cannot_be_disabled_by_specs(self):
        ids = [r.id for r in start.start_rules([{'id': 'quota_data', 'enabled': False}, {'id': 'p3', 'enabled': False}])]
        self.assertIn('quota_data', ids)
        self.assertNotIn('p3', ids)


class TestStartRuleOrder(unittest.TestCase):
    GATE_ORDER = ['chain', 'drain', 'slots', 'after', 'excl', 'overlap', 'quota_ok', 'pressure_unknown', 'cpu', 'memory', 'p3']

    def test_registered_order(self):
        self.assertEqual(list(start.DECIDE_ORDER), ['quota_data', 'trading_window', *self.GATE_ORDER])
        self.assertEqual(list(start.START_ORDER), [*start.DECIDE_ORDER, *TestLiveRules.ORDER, 'quota_gate', 'model_quota'])
        self.assertEqual([r.id for r in start.start_rules()], list(start.START_ORDER))

    def test_peel_order_matches_characterized_gate(self):
        """As in the _gate test above: stopped everywhere, lifted one by one; rule and reason must match the old function each time."""
        head = {'id': 'H', 'priority': 'P3', 'state': 'queued', 'chain': 'c1', 'after': ['X'], 'excl': ['R'], 'allowed': ['a.py']}
        snap = snap_with(head, [{'id': 'X', 'state': 'queued'}, {'id': 'R', 'state': 'running', 'allowed': ['a.py']},
                                {'id': 'S', 'state': 'running', 'chain': 'c1'}],
                         data_at=None, taipei_hm='23:00', unmerged_count=5, quota_ok={}, psi_cpu=None, psi_mem=50,
                         running=[{'id': 'S'}, {'id': 'R'}])
        cfg = {'wip': 0}
        by = {q['id']: q for q in snap['quests']}
        fixes = [lambda: snap.update(data_at=1000), lambda: snap.update(taipei_hm='12:00'),
                 lambda: snap.update(running=[{'id': 'R'}]), lambda: snap.update(unmerged_count=0),
                 lambda: cfg.update(wip=5), lambda: by['X'].update(state='merged'), lambda: head.update(excl=[]),
                 lambda: head.update(allowed=['b.py']), lambda: snap.update(quota_ok={'claude': True}),
                 lambda: snap.update(psi_cpu=50), lambda: snap.update(psi_cpu=0), lambda: snap.update(psi_mem=0),
                 lambda: snap.update(quota_waste=True)]
        seen = []
        for fix in fixes:
            out = engine(snap, head, cfg)
            self.assertEqual(out['decision'], DENY)
            seen.append(out['rule_id'])
            if out['rule_id'] in self.GATE_ORDER:
                self.assertEqual(out['detail'], old_gate(snap, head, cfg))
            fix()
        self.assertEqual(seen, list(start.DECIDE_ORDER))
        self.assertEqual(engine(snap, head, cfg)['decision'], ALLOW)
        self.assertIsNone(old_gate(snap, head, cfg))


# ---------- rules for the real start (live_gate) and the quota gate (quota_gate) compared with the old functions on the same input ----------

import decide  # noqa: E402
import quest_runner as qr  # noqa: E402
from unittest import mock  # noqa: E402

CONTRACT = {'done_when': 'x', 'allowed_paths': ['a.py'], 'verify': 'tests/run.sh'}


def old_live(snap, task, cfg):
    busy = snap['busy'] if 'busy' in snap else [r['id'] for r in snap.get('running') or []]
    tasks = snap.get('tasks') or {}
    return scheduler.live_gate(task, cfg, scheduler.live_slots(snap.get('running'), snap.get('steps'), tasks, joining=task), busy)


def run_rules(order, snap, card, cfg):
    return evaluate([r for r in start.start_rules() if r.id in order], snap, card, cfg)


class TestLiveRules(unittest.TestCase):
    ORDER = ['dispatch_running', 'goal_off', 'children', 'live_grade', 'live_priority', 'contract', 'post_merge', 'brief', 'live_wip']

    def same(self, rid, task, cfg=None, **snap):
        cfg = cfg or {}
        snap = {'running': [], 'steps': {}, **snap}
        why = old_live(snap, task, cfg)
        out = run_rules(start.LIVE_ORDER, snap, task, cfg)
        if rid is None:
            self.assertIsNone(why)
            self.assertEqual(out['decision'], ALLOW)
        else:
            self.assertEqual((out['rule_id'], out['reason_code'], out['detail']), (rid, rid, why))

    def test_order_and_core(self):
        self.assertEqual(list(start.LIVE_ORDER), self.ORDER)
        self.assertEqual(list(start.QUOTA_ORDER), ['quota_gate', 'model_quota'])
        for rid in ('dispatch_running', 'contract', 'post_merge'):
            self.assertIn(rid, start.CORE_START)
        ids = [r.id for r in start.start_rules([{'id': i, 'enabled': False} for i in start.START_ORDER])]
        self.assertEqual(ids, ['quota_data', 'dispatch_running', 'goal_off', 'contract', 'post_merge'])

    def test_each_rule_matches_live_gate(self):
        ok = {'id': 'T', 'grade': 'simple', 'priority': 'P1', 'contract': CONTRACT}
        self.same(None, ok)
        self.same('dispatch_running', ok, busy={'T'})
        self.same('dispatch_running', ok, running=[{'id': 'T'}])
        self.same('children', dict(ok, children=['a', 'b']))
        self.same('live_grade', dict(ok, grade=None))
        self.same(None, dict(ok, grade='dev'), {'live_grades': ['dev']})
        self.same('live_priority', dict(ok, priority='P2'))
        self.same('live_priority', ok, {'live_priorities': ['P0']})
        self.same('contract', dict(ok, contract={'done_when': 'x'}))
        self.same(None, {'id': 'T', 'grade': 'simple', 'priority': 'P1', 'source': 'improve', 'kind': 'review', 'title': 't'})
        self.same('post_merge', dict(ok, contract=dict(CONTRACT, post_merge=[{'action': 'shell'}])))
        cfg = {'brief_required_from': '2026-01-01'}
        self.same('brief', dict(ok, added=1_900_000_000), cfg)
        self.same(None, dict(ok, added=1_900_000_000, brief={'what': 'w', 'see': 's'}), cfg)
        self.same(None, dict(ok, added=1), cfg)
        self.same('live_wip', ok, busy=(), running=[{'id': 'R'}])
        self.same(None, dict(ok, priority='P0'), busy=(), running=[{'id': 'R'}])
        self.same(None, dict(ok, chain='c'), busy=(), running=[{'id': 'R', 'chain': 'c'}])
        self.same('live_wip', ok, {'wip_live': 2}, steps={'A': 'build', 'B': 'deploy'})

    def test_peel_order_matches_live_gate(self):
        task = {'id': 'T', 'grade': 'dev', 'priority': 'P2', 'children': ['c'], 'added': 1_900_000_000,
                'contract': {'post_merge': [{'action': 'shell'}]}}
        cfg = {'brief_required_from': '2026-01-01', 'wip_live': 0}
        snap = {'busy': ['T'], 'running': [], 'steps': {}}
        fixes = [lambda: snap.update(busy=[]), lambda: task.pop('children'), lambda: task.update(grade='simple'),
                 lambda: task.update(priority='P1'), lambda: task['contract'].update(CONTRACT),
                 lambda: task['contract'].pop('post_merge'), lambda: task.update(brief={'what': 'w', 'see': 's'}),
                 lambda: cfg.update(wip_live=1)]
        seen = []
        for fix in fixes:
            out = run_rules(start.LIVE_ORDER, snap, task, cfg)
            seen.append(out['rule_id'])
            self.assertEqual(out['detail'], old_live(snap, task, cfg))
            fix()
        self.assertEqual(seen, [r for r in self.ORDER if r != 'goal_off'])   # the card has no goal, so goal_off does not stop it
        self.assertIsNone(old_live(snap, task, cfg))
        self.assertEqual(run_rules(start.LIVE_ORDER, snap, task, cfg)['decision'], ALLOW)


NOW = 1_800_000_000
QCFG = _util.fixture_config('scheduler.json', load=True)


def qroster(five_used=50, fable_used=10, at=NOW - 60):
    ws = [{'name': '5h', 'used_pct': five_used, 'resets_at': NOW + 7200, 'checked_at': at},
          {'name': 'week', 'used_pct': 30, 'resets_at': NOW + 3 * 86400, 'checked_at': at},
          {'name': 'fable_week', 'model': 'fable', 'used_pct': fable_used, 'resets_at': NOW + 3 * 86400, 'checked_at': at}]
    return {'checked_at': at, 'agents': [{'agent': 'claude', 'ready': True, 'quota': {'checked_at': at, 'windows': ws}}]}


PINNED = {'id': 't1', 'title': 'x', 'grade': 'dev',
          'contract': {'crew': {'build': ['claude', 'fable']}, 'crew_by': {'by': 'test', 'words': 'pinned on purpose'}}}


class TestQuotaRules(unittest.TestCase):
    def setUp(self):
        for obj, name, val in ((decide, '_estimates', (None, {})), (decide, 'five_hour_share', (15.0, 'assumed')),
                               (decide, '_quest_events', []), (decide, '_quest_grades', {}), (decide, 'rjson', {}),
                               (qr, '_models_desc', ['fable', 'opus', 'sonnet', 'haiku']),
                               (qr, '_matrix_crew', ('claude', 'fable', None, None))):
            self.enterContext(mock.patch.object(obj, name, return_value=val))
        qr.GATED.clear()

    def same(self, rid, task, roster, cfg=QCFG):
        snap = {'now': NOW} if roster is None else {'now': NOW, 'roster': roster}
        out = run_rules(start.QUOTA_ORDER, snap, task, cfg)
        self.assertEqual(qr.GATED, {})                       # the rules do not write GATED
        why = scheduler.quota_gate(task, cfg, NOW, roster=roster if roster is not None else 'unreadable')
        if rid is None:
            self.assertIsNone(why)
            self.assertEqual(out['decision'], ALLOW)
            self.assertIn(task.get('id'), qr.GATED)          # the old function still writes it
        else:
            self.assertEqual((out['rule_id'], out['reason_code'], out['detail']), (rid, rid, why))

    def test_open(self):
        self.same(None, {'id': 't', 'grade': 'dev'}, qroster())

    def test_vendor_windows(self):
        self.same('quota_gate', {'id': 't', 'grade': 'dev'}, qroster(five_used=90))
        self.same('quota_gate', {'id': 't', 'grade': 'dev'}, qroster(at=NOW - 3 * 3600))

    def test_model_window(self):
        self.same('model_quota', PINNED, qroster(fable_used=99))

    def test_roster_unreadable(self):
        for r in (None, {}, {'agents': 'x'}, 'x'):
            self.same('quota_gate', {'id': 't', 'grade': 'dev'}, r)

    def test_switch_off(self):
        cfg = dict(QCFG, quota_gate=False)
        for r in (qroster(five_used=99), {}):
            out = run_rules(start.QUOTA_ORDER, {'now': NOW, 'roster': r}, {'id': 't'}, cfg)
            self.assertEqual(out['decision'], ALLOW)
            self.assertIsNone(scheduler.quota_gate({'id': 't'}, cfg, NOW, roster=r))

    def test_exceptions(self):
        with mock.patch.object(decide, 'gate', side_effect=RuntimeError('boom')):
            self.same('quota_gate', {'id': 't', 'grade': 'dev'}, qroster())
        with mock.patch.object(qr, 'model_quota', side_effect=ValueError('bad')):
            self.same('model_quota', {'id': 't', 'grade': 'dev'}, qroster())

    def test_reads_no_files(self):
        with mock.patch('builtins.open', side_effect=AssertionError('file read')):
            out = run_rules(start.QUOTA_ORDER, {'now': NOW, 'roster': qroster(five_used=90)}, {'id': 't', 'grade': 'dev'}, QCFG)
        self.assertEqual(out['rule_id'], 'quota_gate')
        self.assertNotIn('error', out['detail'])


if __name__ == '__main__':
    unittest.main()
