"""Subscription plans (orchestration/plans.py) and what depends on them: declared / detected / compared, the check of the home page data,
quota pool and the event for a changed plan, who, the ledger, sign-in on the site. plans.json, logins.json, roster.json are fake."""
import _util  # noqa: F401  replaces HOME first
import argparse, contextlib, io, json, os, shutil, subprocess, sys, tempfile, unittest
from unittest import mock

import plans
import checks
import quest_ledger
import estimate as E
from test_estimate import EstCase, Sim

PLANS = {'_note': 'x', 'claude': {'plan': 'Plan A', 'monthly_usd': 10, 'detected_aliases': ['tier_a']},
         'codex': {'plan': 'Plan B', 'monthly_usd': 7, 'detected_aliases': ['tier_b']}, 'gemini': {'plan': 'Plan C', 'monthly_usd': None}}
LOGINS = {'agents': [{'account': 'hub', 'providers': [{'provider': 'claude', 'plan': 'tier_x'}]}]}
ROSTER = {'agents': [{'agent': 'codex', 'quota': {'plan': 'tier_b'}}, {'agent': 'gemini', 'quota': {}}]}


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix='plans-test-')
        self.addCleanup(shutil.rmtree, self.d, True)
        self.write('plans.json', PLANS)
        self.write('logins.json', LOGINS)
        self.write('roster.json', ROSTER)
        for p in (mock.patch.object(plans, 'PLANS', f'{self.d}/plans.json'),
                  mock.patch.dict(os.environ, {'AVALON_STATUS': self.d, 'AVALON_STATE': self.d, 'HOME': self.d})):
            p.start()
            self.addCleanup(p.stop)

    def write(self, name, obj):
        with open(f'{self.d}/{name}', 'w') as f:
            json.dump(obj, f, ensure_ascii=False)


class TestCompare(Base):
    def test_declared_detected_compare(self):
        self.assertEqual(plans.declared('codex'), 'Plan B')
        self.assertIsNone(plans.declared('nobody'))
        self.assertEqual(plans.info('claude'), {'plan': 'Plan A', 'monthly_usd': 10})
        self.assertEqual(plans.detected('claude'), 'tier_x')
        self.assertEqual(plans.detected('codex'), 'tier_b')
        self.assertIsNone(plans.detected('gemini'))
        c = plans.compare()
        self.assertEqual(c['codex'], {'declared': 'Plan B', 'detected': 'tier_b', 'match': True})
        self.assertIs(c['claude']['match'], False)
        self.assertIsNone(c['gemini']['match'])

    def test_claude_rate_tier_wins_and_matches_alias(self):
        self.write('.claude.json', {'oauthAccount': {'userRateLimitTier': 'tier_a', 'subscriptionType': 'tier_x',
                                                     'organizationType': 'org_x', 'emailAddress': 'x'}})
        self.assertEqual(plans.detected('claude'), 'tier_a')
        c = plans.compare()['claude']
        self.assertIs(c['match'], True)
        self.assertEqual(sorted(c['claude_account']), sorted(plans.CLAUDE_FIELDS))      # only these fields are kept

    def test_check_warns_with_both_sides(self):
        ok, detail, level = checks.c_plans()
        self.assertTrue(ok)
        self.assertEqual(level, 'warn')
        self.assertIn('claude', detail)
        self.assertIn('Plan A', detail)
        self.assertIn('tier_x', detail)
        self.assertNotIn('codex', detail)

    def test_unset_plan_reads_as_not_set(self):
        self.write('plans.json', {v: {'plan': None, 'monthly_usd': None} for v in ('claude', 'codex')})
        self.assertEqual(plans.info('codex'), {'plan': plans.NOT_SET, 'monthly_usd': None})
        self.assertIsNone(plans.declared('nobody'))
        self.assertEqual(plans.compare()['codex'], {'declared': plans.NOT_SET, 'detected': 'tier_b', 'match': None})
        self.assertEqual(checks.c_plans()[0::2], (True, 'ok'))      # not filled in does not count as a mismatch

    def test_check_passes_when_unreadable(self):
        os.remove(f'{self.d}/logins.json')
        os.remove(f'{self.d}/roster.json')
        self.assertEqual(checks.c_plans()[0::2], (True, 'ok'))
        self.assertTrue(all(r['match'] is None for r in plans.compare().values()))


class TestWhoAndLedger(Base):
    def who(self):
        d = _util.load('dispatch_for_plans', f'{_util.CORE}/skills/dispatch/dispatch')
        fake = {'environment': 'hub', 'agents': [{'agent': 'codex', 'label': 'Codex', 'ready': True, 'installed': True, 'tested': True, 'quota': None}]}
        out = io.StringIO()
        with mock.patch.object(d, 'who', lambda r: fake), mock.patch.object(d, 'STATE', self.d), contextlib.redirect_stdout(out):
            d.cmd_who(argparse.Namespace(refresh=False, json=False, due=False, refresh_only=None))
        return out.getvalue()

    def test_who_line_has_plan(self):
        self.assertIn('; plan Plan B;', self.who())
        with mock.patch('projects.interface_language', return_value='zh-TW'):
            self.assertIn(';方案 Plan B;', self.who())

    def test_who_says_plan_not_set(self):
        self.write('plans.json', {'codex': {'plan': None, 'monthly_usd': None}})
        self.assertIn('ready; plan not set;', self.who())

    def test_ledger_step_has_plan(self):
        rows = [{'request': 'q1', 'to': 'codex', 'ts': 10, 'mode': 'work'}, {'request': 'q1', 'to': 'local', 'ts': 20, 'mode': 'read'}]
        led = quest_ledger.build('q1', 0, 100, rows, equiv=lambda r: (None, 'x'))
        self.assertEqual([s['plan'] for s in led['steps']], ['Plan B', None])


class TestEstimatePlan(EstCase):
    def test_pool_plan_and_plan_change_event(self):
        own = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), 'plans.json')      # not the engine's copy: in public no plan is set
        with open(own, 'w') as f:
            json.dump(PLANS, f)
        self.enterContext(mock.patch.object(plans, 'PLANS', own))
        prov = json.load(open(E.PROVIDERS))
        prov['codex'] = {'quota': 'codex', 'login': 'codex'}
        json.dump(prov, open(E.PROVIDERS, 'w'))
        sim = Sim(seed=3, days=4, agent='codex')
        self.load_sim(sim, agent='codex')
        json.dump({'agents': [{'agent': 'codex', 'quota': {'plan': 'tier_b'}}]}, open(E.ROSTER, 'w'))
        p = self.pool(E.estimate(now=sim.end), 'codex')
        self.assertEqual((p['plan'], p['monthly_usd'], p['plan_detected']), ('Plan B', 7, 'tier_b'))
        self.assertNotIn('plan_unconfirmed', p)
        self.assertNotIn('plan_change', p)
        self.assertEqual(self.pool(json.load(open(E.OUT)), 'codex')['plan'], 'Plan B')
        json.dump({'agents': [{'agent': 'codex', 'quota': {'plan': 'tier_c'}}]}, open(E.ROSTER, 'w'))
        est = E.estimate(now=sim.end + 600)
        p = self.pool(est, 'codex')
        self.assertEqual(p['plan_change']['text'], '方案從 tier_b 變 tier_c')
        self.assertTrue(p['shifted'])
        self.assertTrue(p['plan_unconfirmed'])
        self.assertTrue(p['windows']['5h']['change']['shifted'])
        self.assertEqual(est['read_hint']['codex'], 10 * 60)


class TestSigninWarning(Base):
    @_util.skipUnless('plugins/signin-auto/signin_auto.py')
    def test_signin_warns_but_completes(self):
        import server
        work = f'{self.d}/work'
        os.makedirs(f'{work}/cfg')
        with open(f'{work}/cfg/.cred' + 'entials.json', 'w') as f:
            json.dump({'claudeAiOauth': {'refreshToken': 'fake'}}, f)
        os.makedirs(f'{self.d}/status')
        self.write('status/logins.json', LOGINS)
        server._signin['t1'] = {'work': work, 'kind': 'claude-full', 'env': 'hub', 'tmux': 'x', 'who': 'test'}
        ok = subprocess.CompletedProcess([], 0, '', '')
        with mock.patch.object(server, 'ROOT', self.d), mock.patch.object(server, '_as_account', lambda *a: ok), \
                mock.patch.object(server.subprocess, 'run', lambda *a, **k: ok), mock.patch.object(server, '_tmux', lambda *a: ok), \
                mock.patch.object(server, 'audit', lambda *a: None):
            server._signin_finish('t1')
        s = server._signin.pop('t1')
        self.assertEqual(s['state'], 'done')
        self.assertIn('tier_x plan, not the declared Plan A', s['message'])


if __name__ == '__main__':
    unittest.main()
