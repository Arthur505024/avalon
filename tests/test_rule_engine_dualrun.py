"""Double run of the rule engine: the old gates decide, the engine evaluates every waiting card once per round, only a difference is written."""
import _util  # noqa: F401  replaces HOME first
import copy, json, unittest
from unittest import mock

import rules
import scheduler
import test_characterization as tc
from rules import dualrun

SNAP = {'now': 1000, 'data_at': 990, 'taipei_hm': '12:00', 'unmerged_count': 0, 'quota_ok': {'claude': True},
        'psi_cpu': 50, 'psi_mem': 0, 'quota_waste': False, 'running': [], 'files': [], 'steps': {}}
HEAD = {'id': 'H', 'priority': 'P1', 'state': 'queued', 'after': [], 'excl': [], 'crew': [], 'allowed': []}


def loader(cfg):
    from rules import evaluate, policy_hash, start
    rs = start.start_rules()
    return evaluate, rs, policy_hash(rs), None


def windowed(cfg):
    from rules import evaluate, policy_hash, start
    rs = start.start_rules(WINDOW)
    return evaluate, rs, policy_hash(rs), None


WINDOW = [{'id': 'trading_window', 'params': {'window': ['22:30', '01:15']}}]     # the test brings its own window, not this machine's


def setUpModule():
    unittest.enterModuleContext(mock.patch.object(scheduler, 'quiet_window', return_value=tuple(WINDOW[0]['params']['window'])))


def collect():
    rows = []
    return rows, mock.patch.object(dualrun, 'append', rows.append)


def replay_counting():
    """Play the recorded script; returns (records, stderr, lines written by the double run, number of cards the engine compared)."""
    rows, p = collect()
    seen, orig = [], dualrun.DualRun.card

    def card(self, snap, quest, task, old, *a):
        seen.append((quest['id'], old))
        return orig(self, snap, quest, task, old, *a)
    with p, mock.patch.object(dualrun.DualRun, 'card', card):
        records, err = tc.replay()
    return records, err, rows, seen


def golden():
    with open(tc.GOLDEN) as f:
        return json.load(f)


class DualRunUnit(unittest.TestCase):
    def run_one(self, old):
        rows, p = collect()
        snap = dict(copy.deepcopy(SNAP), quests=[dict(HEAD)])
        with p:
            dualrun.DualRun({}, 1000, loader).card(snap, snap['quests'][0], {'id': 'H'}, old)
        return rows

    def test_agreement_writes_nothing(self):
        self.assertEqual(self.run_one('CPU pressure 50 >= 20'), [])

    def test_mismatch_one_line_with_both_reasons(self):
        rows = self.run_one('something the old path said')
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(set(r), {'ts', 'card', 'old_reason', 'new_reason', 'rule_id', 'policy_hash'})
        self.assertEqual((r['card'], r['old_reason'], r['new_reason'], r['rule_id']),
                         ('H', 'something the old path said', 'CPU pressure 50 >= 20', 'cpu'))
        self.assertEqual(r['policy_hash'], loader({})[2])

    def test_started_vs_engine_deny_is_a_mismatch(self):
        rows = self.run_one(None)
        self.assertEqual([(r['old_reason'], r['new_reason']) for r in rows], [(None, 'CPU pressure 50 >= 20')])

    def test_same_card_compared_once_per_tick(self):
        rows, p = collect()
        snap = dict(copy.deepcopy(SNAP), quests=[dict(HEAD)])
        dr = dualrun.DualRun({}, 1000, loader)
        with p:
            for _ in range(3):
                dr.card(snap, snap['quests'][0], {'id': 'H'}, 'x')
        self.assertEqual(len(rows), 1)

    def test_quiet_and_stale_ticks_compare_the_noop_reason(self):
        for kw in ({'taipei_hm': '23:00'}, {'data_at': None}):
            snap = dict(copy.deepcopy(SNAP), quests=[dict(HEAD)], psi_cpu=0, **kw)
            d = scheduler.decide(copy.deepcopy(snap), {})
            rows, p = collect()
            seen = []
            dr = dualrun.DualRun({}, 1000, windowed)
            orig = dr.card
            dr.card = lambda s, q, t, old, *a: (seen.append(old), orig(s, q, t, old, *a))
            with p:
                dr.decided(snap, d, {})
            self.assertEqual(seen, [d['reason']])
            self.assertEqual(rows, [])


class DualRunInTick(unittest.TestCase):
    def test_characterization_replay_has_zero_mismatches(self):
        records, err, rows, seen = replay_counting()
        self.assertEqual(err, '')
        self.assertEqual(rows, [])
        self.assertGreaterEqual(len(seen), 10)
        olds = [o for _, o in seen]
        self.assertIn(None, olds)                                   # a start
        for needle in ('slots full', 'waiting on char-b to merge', 'quota gate:'):
            self.assertTrue(any(o and needle in o for o in olds), needle)
        self.assertEqual(json.loads(json.dumps(records)), golden())

    def actions_hashes(self, env_rules=None):
        """Play the script; returns the policy_hash of every scheduler-actions line (rules of the environment layer can be given)."""
        import os, tempfile
        import environments
        out, orig = [], scheduler._append

        def cap(path, row):
            if os.path.basename(path) == 'scheduler-actions.jsonl':
                out.append(row)
            else:
                orig(path, row)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(scheduler, '_append', cap), \
                mock.patch.object(environments, 'DEFAULT_PATH', os.path.join(d, 'environments.json')), mock.patch.object(dualrun, 'append', lambda r: None):
            with open(os.path.join(d, 'environments.json'), 'w') as f:
                json.dump({'rules': {'rules': env_rules}} if env_rules else {}, f)
            tc.replay()
        return out

    def test_actions_carry_policy_hash_and_follow_environment_layer(self):
        base = self.actions_hashes()
        self.assertTrue(base)
        self.assertTrue(all(r.get('policy_hash') not in (None, 'unknown') for r in base))
        self.assertEqual(len({r['policy_hash'] for r in base}), 1)  # computed once per round, the same rules for the whole script
        changed = self.actions_hashes(WINDOW)
        self.assertNotEqual({r['policy_hash'] for r in changed}, {r['policy_hash'] for r in base})

    def test_actions_policy_hash_unknown_when_engine_fails_to_load(self):
        with mock.patch('rules.layers.load', side_effect=RuntimeError('no engine')):
            rows = self.actions_hashes()
        self.assertTrue(rows)
        self.assertEqual({r['policy_hash'] for r in rows}, {'unknown'})

    def test_engine_exception_leaves_tick_unchanged(self):
        def boom(*a, **k):
            raise RuntimeError('engine exploded')
        with mock.patch.object(rules, 'evaluate', boom):
            records, err, rows, seen = replay_counting()
        self.assertEqual(err, '')
        self.assertEqual(json.loads(json.dumps(records)), golden())
        self.assertTrue(rows)
        self.assertTrue(all(set(r) == {'ts', 'card', 'error'} and 'engine exploded' in r['error'] for r in rows))
        self.assertEqual(len(rows), len({(r['ts'], r['card']) for r in rows}))  # at most one line per card and round

    def test_loader_failure_logs_one_line_per_tick(self):
        rows, p = collect()
        dr = dualrun.DualRun({}, 1000, lambda cfg: 1 / 0)
        snap = dict(copy.deepcopy(SNAP), quests=[dict(HEAD), dict(HEAD, id='J')])
        with p:
            for q in snap['quests']:
                dr.card(snap, q, {}, 'x')
        self.assertEqual(len(rows), 1)
        self.assertIn('ZeroDivisionError', rows[0]['error'])

    def test_log_write_failure_never_raises(self):
        with mock.patch.object(dualrun, 'append', side_effect=OSError('disk full')):
            snap = dict(copy.deepcopy(SNAP), quests=[dict(HEAD)])
            dualrun.DualRun({}, 1000, loader).card(snap, snap['quests'][0], {}, 'x')


if __name__ == '__main__':
    unittest.main()
