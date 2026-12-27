"""The read-only API of the rules page (GET /api/rule-engine) and the engine's own record of holds (rule-holds.jsonl)."""
import _util
import copy, json, os, tempfile, unittest
from unittest import mock

import test_characterization as tc
import test_rule_engine_dualrun as td
from rules import catalog, dualrun, holds, readout, start

server = _util.load('rule_engine_server', f'{_util.CORE}/hub-web/server.py')
NOW = 1_800_000_000
CFG = {'wip': 3, 'psi_cpu_max': 25, 'gate': {'floor_5h': 15}}


def decide_only(cfg):
    from rules import evaluate, policy_hash
    rs = [r for r in start.start_rules() if r.id in start.DECIDE_ORDER]
    return evaluate, rs, policy_hash(rs), None


def row(ago, card, rule, reason='r'):
    return {'ts': holds.stamp(NOW - ago), 'card': card, 'rule_id': rule, 'reason': reason}


class Holds(unittest.TestCase):
    def setUp(self):
        self.dir = self.enterContext(tempfile.TemporaryDirectory())

    def test_engine_deny_writes_one_hold_row_per_card(self):
        got = []
        snap = dict(copy.deepcopy(td.SNAP), quests=[dict(td.HEAD)])
        with td.collect()[1], mock.patch.object(holds, 'append', lambda r, now: got.append(r)):
            dr = dualrun.DualRun({}, 1000, td.loader)
            for _ in range(2):
                dr.card(snap, snap['quests'][0], {'id': 'H'}, 'CPU pressure 50 >= 20')
        self.assertEqual(len(got), 1)
        self.assertEqual(set(got[0]), {'ts', 'card', 'rule_id', 'reason'})
        self.assertEqual((got[0]['card'], got[0]['rule_id'], got[0]['reason']), ('H', 'cpu', 'CPU pressure 50 >= 20'))

    def test_engine_allow_writes_nothing(self):
        got = []
        snap = dict(copy.deepcopy(td.SNAP), quests=[dict(td.HEAD)], psi_cpu=0)
        with td.collect()[1], mock.patch.object(holds, 'append', lambda r, now: got.append(r)):
            dualrun.DualRun({}, 1000, decide_only).card(snap, snap['quests'][0], {'id': 'H'}, None)
        self.assertEqual(got, [])

    def test_replay_records_holds_and_still_no_mismatch(self):
        got, rows, p = [], *td.collect()
        with p, mock.patch.object(holds, 'append', lambda r, now: got.append(r)):
            tc.replay()
        self.assertEqual([r for r in rows if 'old_reason' in r], [])
        self.assertTrue(got)
        self.assertTrue(all(r['rule_id'] in start.START_ORDER for r in got))

    def test_kept_seven_days(self):
        p = os.path.join(self.dir, holds.LOG)
        with open(p, 'w') as f:
            f.writelines(json.dumps(r) + '\n' for r in (row(8 * 86400, 'old', 'cpu'), row(86400, 'mid', 'cpu')))
        holds.append(row(0, 'new', 'cpu'), NOW, self.dir)
        self.assertEqual([r['card'] for r in holds.read(p)], ['mid', 'new'])


class Api(unittest.TestCase):
    def setUp(self):
        self.dir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(server, 'STATE_DIR', self.dir))

    def write(self, name, rows):
        with open(os.path.join(self.dir, name), 'w') as f:
            f.writelines(json.dumps(r) + '\n' for r in rows)

    def build(self):
        return readout.build(self.dir, CFG, NOW)

    def get(self, user='owner@x'):
        h = mock.Mock(path='/api/rule-engine')
        h.who.return_value = (user, True)
        server.Handler.do_GET(h)
        status, payload, _ = h._send.call_args.args
        return status, payload

    def test_order_names_layers(self):
        body = self.build()
        self.assertEqual([r['id'] for r in body['rules']], list(start.START_ORDER))
        self.assertEqual({r['id']: r['layer'] for r in body['rules']}, {i: l for i, _f, l, _a in start.START_RULES})
        self.assertEqual(set(catalog.START), set(start.START_ORDER))      # every rule has a name and an explanation
        for r in body['rules']:
            self.assertEqual((r['name'], r['what']), catalog.START[r['id']][:2])
            self.assertTrue(r['enabled'])
        self.assertRegex(body['policy'], r'^[0-9a-f]{12}$')

    def test_param_values_and_sources(self):
        by = {r['id']: r['params'] for r in self.build()['rules']}
        self.assertEqual(by['slots'], [
            {'label': 'Cards at work', 'value': '3', 'allowed': '1–4', 'source': 'default'},
            {'label': 'Extra for P0', 'value': '1', 'allowed': '0–2', 'source': 'built-in'}])
        self.assertEqual(by['quota_gate'][0], {'label': '5-hour floor', 'value': '15', 'allowed': '5–40', 'source': 'default'})
        self.assertEqual(by['chain'], [])
        with mock.patch.object(readout.layers, 'load', return_value={'specs': [
                {'id': 'trading_window', 'enabled': True, 'params': {'window': ['22:30', '01:15']},
                 'sources': {'window': 'environment'}}], 'notes': []}):
            tw = {r['id']: r for r in self.build()['rules']}['trading_window']
        self.assertEqual(tw['params'], [{'label': 'Window', 'value': '22:30–01:15', 'allowed': None, 'source': 'environment'}])

    def test_disabled_rule_shown_off_core_stays_on(self):
        with mock.patch.object(readout.layers, 'load', return_value={'specs': [
                {'id': 'cpu', 'enabled': False, 'params': {}}, {'id': 'contract', 'enabled': False, 'params': {}}], 'notes': []}):
            by = {r['id']: r['enabled'] for r in self.build()['rules']}
        self.assertEqual((by['cpu'], by['contract'], by['memory']), (False, True, True))

    def test_counts_and_mismatch(self):
        self.write(holds.LOG, [row(3 * 86400, 'A', 'cpu', 'old'), row(3600, 'B', 'cpu', 'b1'), row(1800, 'B', 'cpu', 'b2'),
                               row(60, 'C', 'cpu', 'c'), row(60, 'D', 'slots', 'full')])
        self.write(dualrun.LOG, [{'ts': holds.stamp(NOW - 5 * 86400), 'card': 'X', 'old_reason': 'a', 'new_reason': 'b'},
                                 {'ts': holds.stamp(NOW - 100), 'error': 'boom'}])
        body = self.build()
        by = {r['id']: r for r in body['rules']}
        self.assertEqual(by['cpu']['held_24h'], 2)                       # different cards: B and C (A is older than 24 hours)
        self.assertEqual(by['cpu']['last_hold'], {'card': 'C', 'reason': 'c'})
        self.assertEqual((by['slots']['held_24h'], by['memory']['held_24h'], by['memory']['last_hold']), (1, 0, None))
        self.assertEqual(body['mismatch'], {'count': 1, 'errors': 1, 'since': holds.stamp(NOW - 5 * 86400)})
        pts = {p['id']: p for p in body['points']}
        self.assertEqual([p['id'] for p in body['points']], ['start', 'crew', 'failure', 'rescue', 'merge'])
        self.assertEqual((pts['start']['n'], pts['start']['live'], pts['merge']['n']), (len(start.START_RULES), True, 21))

    @_util.skipUnless('design/proposals')
    def test_point_counts_match_inventory(self):
        import re
        text = open(f'{_util.CORE}/design/proposals/rule-engine/inventory.md', encoding='utf-8').read()
        n = lambda *ps: sum(len(set(re.findall(rf'\b{p}\d+\b', text))) for p in ps)
        want = {'crew': n('B'), 'failure': n('C'), 'rescue': n('G'), 'merge': n('E', 'F')}
        self.assertEqual(want, {'crew': 6, 'failure': 21, 'rescue': 8, 'merge': 21})
        self.assertEqual({p[0]: p[2] for p in catalog.POINTS if p[2] is not None}, want)

    def test_empty_state(self):
        body = self.build()
        self.assertEqual(body['mismatch'], {'count': 0, 'errors': 0, 'since': None})
        self.assertEqual(sum(r['held_24h'] for r in body['rules']), 0)

    def test_auth_and_read_only(self):
        status, payload = self.get()
        self.assertEqual(status, 200)
        self.assertEqual([r['id'] for r in json.loads(payload)['rules']], list(start.START_ORDER))
        self.assertEqual(self.get('local')[0], 403)
        h = mock.Mock(path='/api/rule-engine', headers={'Origin': server.ORIGIN, 'X-Avalon': '1', 'Content-Length': '2'})
        h.who.return_value = ('owner@x', True)
        server.Handler.do_POST(h)
        self.assertNotEqual(h._send.call_args.args[0], 200)
        self.assertEqual(os.listdir(self.dir), [])                     # reads, writes nothing


if __name__ == '__main__':
    unittest.main()
