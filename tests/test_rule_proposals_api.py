"""The owner API for rule proposals (GET/POST /api/rule-proposals): groups, every action, veto with a reason, approval mode, undo."""
import _util
import datetime, io, json, os, shutil, tempfile, unittest
from unittest import mock

from rules import proposals as rp

server = _util.load('rule_proposals_server', f'{_util.CORE}/hub-web/server.py')
VAL = {'kind': 'value', 'point': 'start', 'rule_id': 'drain', 'param': 'drain_at', 'before': 3, 'after': 2, 'evidence': ['e']}


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class Api(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_PRIVATE': f'{tmp}/private', 'AVALON_STATE': f'{tmp}/state'}))
        self.enterContext(mock.patch.object(server, 'STATE_DIR', f'{tmp}/state'))

    def get(self, user='owner@x', **headers):
        h = mock.Mock(path='/api/rule-proposals', headers=headers)
        h.who.return_value = (user, True)
        server.Handler.do_GET(h)
        status, payload, _ = h._send.call_args.args
        return status, json.loads(payload)

    def post(self, body, user='owner@x', **headers):
        raw = json.dumps(body).encode()
        h = mock.Mock(path='/api/rule-proposals', rfile=io.BytesIO(raw),
                      headers={'Origin': server.ORIGIN, 'X-Avalon': '1', 'Content-Length': str(len(raw)), **headers})
        h.who.return_value = (user, True)
        server.Handler.do_POST(h)
        status, payload, _ = h._send.call_args.args
        return status, json.loads(payload)

    def shadow_passed(self, fields, waits=True, now=None):
        p = rp.propose(fields, 'tune', 'x', now=now)
        for to in ('Simulated', 'Shadow'):
            rp.move(p['id'], to, 'tune', 'ok')
        data = rp.load()
        q = next(x for x in data['proposals'] if x['id'] == p['id'])
        at = q['stage_at']
        q.update(sim={'state': 'done', 'passed': True, 'verdict': 'PASS', 'policy_hash': None},
                 shadow={'entered': at, 'state': 'done', 'started_at': at, 'days': 3, 'gate': {'passed': True, 'at': at, 'ticks': 200}},
                 **({'approval': {'gate_at': at, 'state': 'owner'}} if waits else {}))
        rp._save(data, 'test', 'gates')
        return p['id']

    def fill(self):
        c = rp.add_candidate(dict(VAL, after=1), 'tune', 'seen')
        a = self.shadow_passed(VAL)
        running = rp.propose(dict(VAL, rule_id='cpu', param='psi_cpu_max', before=20, after=15), 'tune', 'x')['id']
        closed = rp.propose({'kind': 'switch', 'point': 'merge', 'rule_id': 'p3', 'before': True, 'after': False}, 'tune', 'x')['id']
        rp.reject(closed, 'arthur', 'no', owner=True)
        return c['id'], a, running, closed

    def test_list_shape_and_grouping(self):
        c, a, running, closed = self.fill()
        status, body = self.get()
        self.assertEqual(status, 200)
        g = body['groups']
        self.assertEqual([x['id'] for x in g['needs_you']], [c, a])
        self.assertEqual(([x['id'] for x in g['running']], [x['id'] for x in g['recently_closed']]), ([running], [closed]))
        self.assertEqual(body['needs_you_count'], 2)
        self.assertEqual(body['approval_mode'], {'value': 'guarded', 'choices': ['guarded', 'manual', 'model', 'auto'], 'default': 'guarded'})
        cand, prop = g['needs_you']
        self.assertEqual((cand['type'], cand['needs'], cand['direction'], cand['stage']), ('candidate', 'promote', 'tighter', 'Candidate'))
        self.assertEqual((prop['needs'], prop['direction'], prop['stage']), ('approve', 'tighter', 'Shadow'))
        self.assertEqual(prop['results']['sim'], {'state': 'done', 'passed': True, 'verdict': 'PASS'})
        sh = prop['results']['shadow']
        self.assertEqual((sh['day'], sh['days'], sh['divergences'], sh['gate']['passed']), (1, 3, 0, True))
        self.assertIsNone(prop['results']['contribution'])
        self.assertEqual((g['recently_closed'][0]['stage'], g['recently_closed'][0]['reason']), ('Rejected', 'no'))
        self.assertEqual(g['running'][0]['results'], {'sim': None, 'shadow': None, 'contribution': None})

    def test_cannot_simulate_is_a_code(self):
        p = rp.propose({'kind': 'switch', 'point': 'merge', 'rule_id': 'p3', 'before': True, 'after': False}, 'tune', 'x')
        rp.move(p['id'], 'Simulated', 'tune', 'ok')
        data = rp.load()
        data['proposals'][0]['sim'] = {'state': 'cannot', 'passed': False, 'reason': rp._change(p)}
        rp._save(data, 'test', 'sim')
        item = self.get()[1]['groups']['needs_you'][0]
        self.assertEqual((item['needs'], item['results']['sim']['cannot']), ('cannot_simulate', {'code': 'point_not_simulated', 'point': 'merge'}))

    def test_finished_simulation_has_per_scenario_numbers(self):
        from sim import abtest
        a = self.shadow_passed(VAL)
        res, diff = os.path.join(os.environ['AVALON_STATE'], 'cmp.json'), abtest.diff_stats
        os.makedirs(os.environ['AVALON_STATE'], exist_ok=True)
        with open(res, 'w', encoding='utf-8') as f:      # shape of the result file of sim compare (`scenarios` of abtest.evaluate)
            json.dump({'scenarios': {'last_week': {'target': 'merged_per_day', 'diff': {
                'merged_per_day': diff('merged_per_day', [50, 54], [60, 62]), 'lead_p50_s': diff('lead_p50_s', [2000, 2080], [2200, 2280]),
                'parked_rate': diff('parked_rate', [0.1, 0.1], [0.1, 0.1]), 'quota_unused_pct': diff('quota_unused_pct', [40, 36], [30, 28]),
                'run_p50_s': diff('run_p50_s', [1, 1], [2, 2])}}}}, f)
        data = rp.load()
        data['proposals'][0]['sim'].update(path=res)
        rp._save(data, 'test', 'sim path')
        sim = next(x for x in self.get()[1]['groups']['needs_you'] if x['id'] == a)['results']['sim']
        self.assertEqual(sim['scenarios'], {'last_week': {
            'merged_per_day': {'before': 52.0, 'after': 61.0, 'outcome': 'better'},
            'lead_p50_s': {'before': 2040.0, 'after': 2240.0, 'outcome': 'worse'},
            'parked_rate': {'before': 0.1, 'after': 0.1, 'outcome': 'same'},
            'quota_unused_pct': {'before': 38.0, 'after': 29.0, 'outcome': 'better'}}})
        os.remove(res)                                   # the result file is gone: no table, the page shows a sentence instead
        self.assertNotIn('scenarios', next(x for x in self.get()[1]['groups']['needs_you'] if x['id'] == a)['results']['sim'])

    def test_each_action_and_undo(self):
        c, a, running, closed = self.fill()
        k = self.shadow_passed(dict(VAL, rule_id='cpu', param='psi_cpu_max', before=20, after=10), waits=False,
                               now=datetime.datetime.now() - datetime.timedelta(days=1))     # at most 3 per day
        status, out = self.post({'action': 'proposals.promote', 'id': c})
        self.assertEqual((status, out['ok'], out['stage'], out['reason']), (200, True, 'Refused', 'daily limit reached'))   # the ordinary checks
        self.assertEqual(self.post({'action': 'proposals.promote', 'id': c}), (409, {'ok': False, 'error': 'not_allowed_now'}))
        self.assertEqual(self.post({'action': 'proposals.keep_shadow', 'id': k})[1]['stage'], 'Shadow')
        self.assertTrue(next(p for p in rp.load()['proposals'] if p['id'] == k)['shadow']['extended'])
        self.assertEqual(self.post({'action': 'proposals.approve', 'id': a})[1]['stage'], 'Live')
        self.assertEqual(rp._engine()['_cfg'], {'drain_at': 2})
        self.assertEqual(self.post({'action': 'proposals.undo', 'id': a})[1]['stage'], 'Undone')
        self.assertEqual(rp._engine(), {'rules': []})
        self.assertEqual(self.post({'action': 'proposals.undo', 'id': a}), (409, {'ok': False, 'error': 'illegal_move'}))
        self.assertEqual(self.post({'action': 'proposals.reject', 'id': running}), (400, {'ok': False, 'error': 'reason_required'}))
        self.assertEqual(self.post({'action': 'proposals.reject', 'id': running, 'reason': '  '})[1]['error'], 'reason_required')
        self.assertEqual(self.post({'action': 'proposals.reject', 'id': running, 'reason': 'too strict'})[1]['stage'], 'Rejected')
        self.assertEqual(self.post({'action': 'proposals.approve', 'id': 'nope'}), (404, {'ok': False, 'error': 'not_found'}))
        self.assertEqual(self.post({'action': 'proposals.zap', 'id': a})[1], {'ok': False, 'error': 'unknown_action'})

    def test_approval_mode_owner_only(self):
        self.assertEqual(self.post({'action': 'approval_mode.get'})[1], {'ok': True, 'value': 'guarded', 'choices': ['guarded', 'manual', 'model', 'auto']})
        self.assertEqual(self.post({'action': 'approval_mode.set', 'value': 'manual'}), (200, {'ok': True, 'value': 'manual', 'changed': True}))
        self.assertEqual(self.post({'action': 'approval_mode.set', 'value': 'yolo'})[1], {'ok': False, 'error': 'bad_mode'})
        for user, hdr in (('local', {}), (server.NEED_LOCAL_TOKEN, {}), ('owner@x', {'Authorization': 'Bearer t'})):
            self.assertEqual(self.post({'action': 'approval_mode.set', 'value': 'auto'}, user, **hdr), (403, {'ok': False, 'error': 'owner_only'}))
            self.assertEqual(self.get(user, **hdr), (403, {'ok': False, 'error': 'owner_only'}))
        self.assertEqual(self.post({'action': 'approval_mode.set', 'value': 'auto'}, Origin='https://evil.example')[1]['error'], 'bad_origin')
        self.assertEqual(self.get()[1]['approval_mode']['value'], 'manual')
        h = mock.Mock(path='/api/v1/rule-proposals', headers={'Authorization': 'Bearer t', 'Content-Length': '0'}, client_address=('127.0.0.1', 1))
        h.who.return_value = ('owner@x', True)
        server.Handler._api_v1(h, 'GET')
        self.assertNotEqual(h._send.call_args.args[0], 200)

    def test_mode_through_a_proposal_refused(self):
        p = self.shadow_passed(VAL)
        self.assertEqual(self.post({'action': 'proposals.approve', 'id': p, 'value': 'auto'})[1], {'ok': False, 'error': 'approval_mode_via_proposal'})
        c = rp.add_candidate({'kind': 'switch', 'point': 'start', 'rule_id': 'approval_mode', 'before': 0, 'after': 1}, 'tune', 'x')
        self.assertEqual(self.post({'action': 'proposals.promote', 'id': c['id']}), (403, {'ok': False, 'error': 'approval_mode_via_proposal'}))
        self.assertEqual(self.get()[1]['approval_mode']['value'], 'guarded')


if __name__ == '__main__':
    unittest.main()
