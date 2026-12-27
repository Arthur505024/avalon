"""Switches of goals: each goal, the main switch, who / when / why, the start rule goal_off equal to the old gate, cards without a goal, API."""
import _util
import _api
import json, os, shutil, subprocess, tempfile, unittest
from unittest.mock import patch

import config_store as cs
import goals
import scheduler
from rules import DENY, ALLOW, evaluate, dualrun, start
from avalon import api_tokens as tk, api_v1

CONTRACT = {'done_when': 'x', 'allowed_paths': ['a.py'], 'verify': 'tests/run.sh'}
CFG = {'live_grades': ['simple'], 'live_priorities': ['P1']}


def task(tid='T', **kw):
    return {'id': tid, 'grade': 'simple', 'priority': 'P1', 'contract': CONTRACT, **kw}


def live_engine(card):
    rules = [r for r in start.start_rules() if r.id in start.LIVE_ORDER]
    return evaluate(rules, {'running': [], 'steps': {}}, card, CFG)


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class SwitchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, 'private')
        p = patch.dict(os.environ, {'AVALON_PRIVATE': self.root})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.gid = goals.create('Run a marathon', 'arthur')['id']

    def log(self):
        return subprocess.run(['git', '-C', self.root, 'log', '--format=%s'], capture_output=True, text=True).stdout.split('\n')

    def test_switch_is_recorded_with_who_when_why(self):
        goals.set_switch(self.gid, False, 'arthur', 'travelling')
        sw = goals.switch_state(goals.read(self.gid)['goal'])
        self.assertEqual((sw['on'], sw['reason']), (False, 'owner'))
        self.assertEqual({k: sw['log'][-1][k] for k in ('on', 'by', 'why', 'reason')},
                         {'on': False, 'by': 'arthur', 'why': 'travelling', 'reason': 'owner'})
        self.assertRegex(sw['log'][-1]['at'], r'^\d{4}-\d\d-\d\dT')
        self.assertEqual(self.log()[0], f'arthur: switch {self.gid} off: travelling')
        goals.patch_settings(self.gid, {'on': True}, 'api:t1', 'change goal settings')
        sw = goals.switch_state(goals.read(self.gid)['goal'])
        self.assertEqual((sw['on'], sw['reason'], len(sw['log']), sw['log'][-1]['by']), (True, None, 2, 'api:t1'))
        with self.assertRaises(cs.SettingsError):
            goals.set_switch(self.gid, False, 'arthur', '')         # why is required
        with self.assertRaises(cs.SettingsError):
            goals.set_switch(self.gid, 'off', 'arthur', 'x')

    def test_all_switch(self):
        self.assertEqual(goals.all_switch(), {'on': True, 'tz': 'Asia/Taipei', 'log': []})
        out = goals.set_all(False, 'arthur', 'stop everything', tz='Europe/London')
        self.assertEqual((out['on'], out['tz'], out['log'][-1]['why']), (False, 'Europe/London', 'stop everything'))
        self.assertEqual(goals.all_switch(), out)
        self.assertEqual(self.log()[0], 'arthur: all goals off: stop everything')
        self.assertNotIn('_all.json', [g['id'] for g in goals.list_goals()])
        with self.assertRaises(cs.SettingsError):
            goals.set_all(True, 'arthur', 'x', tz='Mars/Base')

    def test_goal_off_rule_matches_old_gate(self):
        mine, other, listed = task(goal=self.gid), task('U'), task('V')
        goals.add_milestone(self.gid, {'name': 'Base', 'short': 'base', 'state': 'now', 'needs': [], 'quests': ['V']}, 'a', 'x')
        for t in (mine, other, listed):                             # on: all may start
            self.assertIsNone(scheduler.live_gate(t, CFG, 0, ()))
            self.assertEqual(live_engine(t)['decision'], ALLOW)
        goals.set_switch(self.gid, False, 'arthur', 'pause')
        for t in (mine, listed):
            why = scheduler.live_gate(t, CFG, 0, ())
            out = live_engine(t)
            self.assertEqual((out['decision'], out['rule_id'], out['reason_code'], out['detail']), (DENY, 'goal_off', 'goal_off', why))
            self.assertEqual(out['params'], {'goal': self.gid, 'switch': 'goal', 'reason': 'owner'})
        self.assertIsNone(scheduler.live_gate(other, CFG, 0, ()))     # cards without a goal are not affected
        self.assertEqual(live_engine(other)['decision'], ALLOW)
        self.assertIn('a dispatch job', scheduler.live_gate(mine, CFG, 0, ('T',)))    # running cards go on: the goal is not what blocks them
        goals.set_switch(self.gid, True, 'arthur', 'back')
        goals.set_all(False, 'arthur', 'all off')
        out = live_engine(mine)
        self.assertEqual((out['rule_id'], out['params']['switch']), ('goal_off', 'all'))
        self.assertEqual(out['detail'], scheduler.live_gate(mine, CFG, 0, ()))
        self.assertIsNone(scheduler.live_gate(other, CFG, 0, ()))

    def test_core_rule_cannot_be_disabled(self):
        self.assertIn('goal_off', start.CORE_START)
        ids = [r.id for r in start.start_rules([{'id': 'goal_off', 'enabled': False}])]
        self.assertEqual(ids[ids.index('dispatch_running') + 1], 'goal_off')

    def test_dualrun_zero_mismatch(self):
        rows = []
        goals.set_switch(self.gid, False, 'arthur', 'pause')
        loader = lambda cfg: (evaluate, [r for r in start.start_rules() if r.id in start.LIVE_ORDER], 'h', {})  # noqa: E731
        with patch.object(dualrun, 'append', rows.append), patch('rules.holds.append'):
            d = dualrun.DualRun(CFG, 1000, loader=loader)
            for t in (task('A'), task('B', priority='P3'), task('C', goal=self.gid)):
                d.card({'running': [], 'steps': {}}, {'id': t['id'], 'state': 'queued'}, t,
                       scheduler.live_gate(t, CFG, 0, ()))
        self.assertEqual(rows, [])


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class SwitchApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        p = patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'private')})
        p.start()
        self.addCleanup(p.stop)
        self.ctx = {'tokens': os.path.join(self.tmp, 'tokens.json'), 'backlog': os.path.join(self.tmp, 'tasks.json'), 'state_dir': self.tmp}
        self.enterContext(patch('time.time', return_value=1_000_000_000))
        self.secret = tk.create('t', ['goals:read', 'goals:write'], {'core': ['hub-web/']}, path=self.ctx['tokens'])[1]
        _api.switch_all()
        self.gid = goals.create('Read more books', 'arthur')['id']

    def call(self, method, path, b=None):
        return api_v1.handle(method, path, {'Authorization': f'Bearer {self.secret}'} if self.secret else {},
                             json.dumps(b).encode() if b is not None else b'', True, lambda: not self.secret, self.ctx)

    def test_goal_switch_endpoint(self):
        code, out = self.call('PUT', f'/api/v1/goals/{self.gid}/switch', {'on': False, 'why': 'busy month'})
        self.assertEqual((code, out['id'], out['on'], out['reason'], out['log'][-1]['why']), (200, self.gid, False, 'owner', 'busy month'))
        self.assertTrue(out['log'][-1]['by'].startswith('api:'))
        self.assertEqual(self.call('GET', f'/api/v1/goals/{self.gid}')[1]['switch'], {k: out[k] for k in ('on', 'reason', 'log')})
        self.assertEqual(self.call('PUT', f'/api/v1/goals/{self.gid}/switch', {'on': True, 'why': 'x'})[0], 403)
        self.assertFalse(goals.read(self.gid)['goal']['on'])
        self.secret = None
        code, out = self.call('PUT', f'/api/v1/goals/{self.gid}/switch', {'on': True})
        self.assertEqual((code, out['errors'][0]['path']), (422, 'why'))
        self.assertEqual(self.call('PUT', f'/api/v1/goals/{self.gid}/switch', {'on': True, 'why': 'x', 'x': 1})[0], 422)
        self.assertEqual(self.call('PUT', '/api/v1/goals/nope/switch', {'on': True, 'why': 'x'})[0], 404)

    def test_all_switch_endpoint(self):
        for change in ({'on': True}, {'on': False, 'tz': 'Asia/Tokyo'}):
            self.assertEqual(self.call('PUT', '/api/v1/goals/switch', dict(change, why='x'))[0], 403)
        self.assertTrue(goals.all_switch()['on'])
        self.secret = None
        code, out = self.call('PUT', '/api/v1/goals/switch', {'on': False, 'why': 'holiday', 'tz': 'Asia/Tokyo'})
        self.assertEqual((code, out['on'], out['tz'], out['log'][-1]['why']), (200, False, 'Asia/Tokyo', 'holiday'))
        self.assertEqual(self.call('GET', '/api/v1/goals')[1]['switch'], out)
        self.assertEqual(self.call('PUT', '/api/v1/goals/switch', {'on': 'no', 'why': 'x'})[1]['errors'][0]['path'], 'on')
        self.assertEqual(self.call('PUT', '/api/v1/goals/switch', {'on': True, 'why': 'x', 'tz': 'Nowhere'})[1]['errors'][0]['path'], 'tz')


if __name__ == '__main__':
    unittest.main()
