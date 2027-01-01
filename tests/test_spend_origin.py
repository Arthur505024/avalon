"""The setting for the origin of spending, its classes, and what each paid entry point refuses and records."""
import _util  # noqa: F401  replaces HOME first
import io, json, os, shutil, subprocess, tempfile, unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import paths
import spend_origin as so

d = _util.load('dispatch_for_spend_origin', f'{_util.CORE}/skills/dispatch/dispatch')
FLOW = {'id': 'j1', 'request': None, 'parent': None, 'region': 'hub'}
NOW = so.GATE_SHIPPED + 3 * 86400


class Fresh(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, 'state')
        os.makedirs(self.state)
        for p in (mock.patch('time.time', return_value=NOW),
                  mock.patch.object(paths, 'STATE', self.state),
                  mock.patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'private')}),
                  mock.patch.object(so, '_my_unit', return_value=None),
                  mock.patch.object(so, '_in_tests', return_value=False)):
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop('CLAUDECODE', None)

    def log(self):
        with open(os.path.join(self.state, so.LOG)) as f:
            return [json.loads(x) for x in f]


class TestSettings(Fresh):
    def test_fresh_install_is_all_off_and_enforced(self):
        c = so.settings()
        self.assertEqual(c['mode'], 'enforce')
        self.assertFalse(any(a['on'] for a in c['automations']))
        self.assertEqual(so.schema_check.validate(c, so.SCHEMA), [])
        with mock.patch.object(so, '_in_tests', return_value=True):         # no settings file in tests: record only, block nothing
            self.assertEqual(so.settings()['mode'], 'record')

    def test_pre_gate_host_keeps_everything_on_record_only(self):
        os.makedirs(os.path.join(self.state, 'conductor-ledgers'), exist_ok=True)
        with open(os.path.join(self.state, 'conductor-ledgers', 'dispatch.jsonl'), 'w') as f:
            f.write(json.dumps({'ts': NOW - 7 * 86400}) + '\n')
        c = so.settings()
        self.assertEqual(c['mode'], 'record')
        self.assertTrue(all(a['on'] for a in c['automations']))
        self.assertTrue(os.path.exists(so.config_store.path(so.NAME)))      # written to the settings repository, and followed from then on

    def test_broken_file_is_not_taken_for_a_missing_one(self):
        os.makedirs(os.path.join(self.state, 'conductor-ledgers'))             # an old host: a missing file would be seeded "all on"
        with open(os.path.join(self.state, 'conductor-ledgers', 'dispatch.jsonl'), 'w') as f:
            f.write(json.dumps({'ts': NOW - 7 * 86400}) + '\n')
        p = so.config_store.path(so.NAME)
        cases = (('{"mode": "enforce", "automations": [],}', 'not valid JSON'),
                 ('{"mode": "enforced", "automations": []}', 'did you mean'), ('null', 'got null'))
        with self.assertLogs('avalon.settings', 'WARNING') as logs:
            for body, word in cases:
                with self.subTest(body=body):
                    with open(p, 'w') as f:
                        f.write(body)
                    c = so.settings()
                    self.assertEqual((c['mode'], [a['id'] for a in c['automations'] if a['on']]), ('enforce', []))
                    with open(p) as f:
                        self.assertEqual(f.read(), body)
                    for frm, unit in (('claude', 'avalon-improve'), ('hub', None)):
                        r = so.resolve(frm, 'claude', None, FLOW, {}, c, unit=unit)
                        self.assertFalse(r['valid'])
                        self.assertIn(f'settings/{so.NAME} is broken', r['reason'])
                        self.assertIn(word, r['reason'])
                    for flow, env in ((dict(FLOW, request='q1'), {}), (FLOW, {'CLAUDECODE': '1'})):
                        self.assertTrue(so.resolve('claude', 'claude', None, flow, env, c)['valid'])
        self.assertEqual(len(logs.records), 1)                                 # one warning a day
        self.assertEqual(len([r for r in self.log() if 'warning' in r]), 1)

    def test_warning_stays_when_the_first_reader_drops_its_messages(self):
        with open(so.config_store.path(so.NAME), 'w') as f:
            f.write('{"mode": "enforce", "automations": [],}')
        with mock.patch.object(so.schema_check.logging.Logger, 'warning'):      # like the quota refresh: stderr is thrown away
            so.gate('usage', 'claude', None, FLOW)
        so.gate('usage', 'claude', None, FLOW)
        kept = [r['warning'] for r in self.log() if 'warning' in r]
        self.assertEqual(len(kept), 1)
        self.assertIn(f'settings/{so.NAME} is broken', kept[0])
        self.assertIn('not valid JSON', kept[0])

    def test_existing_settings_gain_usage_off_without_changing_configured_automations(self):
        conf = so.defaults(on=True, mode='record')
        conf['automations'] = [a for a in conf['automations'] if a['id'] != 'usage']
        with open(so.config_store.path(so.NAME), 'w') as f:
            json.dump(conf, f)
        settings = so.settings()
        self.assertEqual(settings['mode'], 'record')
        self.assertEqual([a['id'] for a in settings['automations'] if not a['on']], ['usage'])


class TestResolve(Fresh):
    def r(self, frm='x', kind=None, flow=None, env=None, conf=None, unit=None):
        return so.resolve(frm, 'claude', kind, flow or FLOW, env or {}, conf or so.defaults(), unit=unit)

    def test_valid_origins(self):
        self.assertEqual(self.r(flow=dict(FLOW, request='q1'))['why'], {'kind': 'quest', 'id': 'q1'})
        self.assertEqual(self.r(flow=dict(FLOW, parent='p1'))['why']['kind'], 'job')
        self.assertTrue(self.r('arthur', env={'AVALON_FROM_CONSOLE': '1'})['valid'])
        self.assertEqual(self.r('claude', env={'CLAUDECODE': '1'})['why']['kind'], 'conversation')
        local = self.r('local_triage', kind='ollama')
        self.assertTrue(local['valid'] and local['why']['free'])
        self.assertEqual((local['who'], local['account']['id'], local['data']), ({'person': 'owner', 'role': 'owner'}, 'claude:default', {'project': 'hub'}))

    def test_automation_off_on_and_weekly_limit(self):
        off = self.r('claude', env={'CLAUDECODE': '1'}, unit='avalon-improve')
        self.assertFalse(off['valid'])
        self.assertIn('"improve" is off', off['reason'])
        on = so.defaults(on=True, mode='record')
        self.assertTrue(self.r('exam', conf=on)['valid'])
        for a in on['automations']:
            a['weekly_calls'] = 0
        self.assertIn('weekly limit', self.r('exam', conf=on)['reason'])

    def test_unknown_caller_and_timer_in_conversation_are_invalid(self):
        self.assertEqual(self.r('hub')['why'], {'kind': 'none'})
        tidy = self.r('claude', env={'CLAUDECODE': '1'}, unit='avalon-tidy')
        self.assertEqual((tidy['valid'], tidy['why']), (False, {'kind': 'automation', 'automation': 'tidy'}))

    @_util.skipUnless('orchestration/weekly-tidy.sh')
    def test_every_model_calling_timer_has_an_automation(self):
        units = {u for a in so.defaults()['automations'] for u in a['units']}
        for u in ('avalon-tidy', 'avalon-improve', 'avalon-heal', 'avalon-jev-review', 'avalon-reboot', 'avalon-scheduler'):
            self.assertIn(u, units)
        self.assertIn('AVALON_AUTOMATION=tidy', open(f'{_util.CORE}/orchestration/weekly-tidy.sh').read())

    def test_personal_subscription_must_be_its_owners(self):
        conf = dict(so.defaults(), accounts=[{'vendor': 'claude', 'id': 'max-a', 'plan': 'personal', 'person': 'ann'}])
        rec = self.r(flow=dict(FLOW, request='q1'), conf=conf)
        self.assertFalse(rec['valid'])
        self.assertEqual(rec['reason'], 'for team use see docs/team-use.md')
        conf['accounts'][0]['plan'] = 'api'
        self.assertTrue(self.r(flow=dict(FLOW, request='q1'), conf=conf)['valid'])
        page = open(os.path.join(_util.CORE, so.TEAM_DOC)).read().lower()
        self.assertNotIn('violat', page)

    def test_unit_of(self):
        self.assertEqual(so.unit_of('0::/user.slice/user-1001.slice/user@1001.service/app.slice/avalon-improve.service\n'), 'avalon-improve')
        self.assertIsNone(so.unit_of('0::/user.slice/user-1001.slice/session-3.scope\n'))

    def test_record_mode_allows_but_logs(self):
        conf = so.defaults(mode='record')
        with mock.patch.object(so, 'settings', return_value=conf):
            self.assertEqual(so.gate('hub', 'claude', None, FLOW), (True, mock.ANY))
        self.assertEqual(self.log()[-1]['caller'], 'hub')
        self.assertFalse(self.log()[-1]['valid'])


class TestCallersOutsideDispatch(Fresh):
    """Sign-in check and Gemini website jobs pass the gate first: `record` writes and sends, `enforce` without automation does not send."""
    RECORD = mock.patch.object(so, 'settings', return_value=so.defaults(mode='record'))

    def verify_run(self):
        v = _util.load('verify_long_lived', f'{_util.CORE}/skills/agent-logins/verify-long-lived.py')
        reg, tok = os.path.join(self.tmp, 'reg.json'), os.path.join(self.tmp, 'tok')
        json.dump({'credentials': [{'provider': 'claude', 'long_lived': True}]}, open(reg, 'w'))
        open(tok, 'w').close()
        ok = mock.Mock(stdout=json.dumps({'result': 'ok'}))
        with mock.patch.multiple(v, REG=reg, TOKEN=tok), mock.patch.object(v.subprocess, 'run', return_value=ok) as run, \
                redirect_stdout(io.StringIO()) as out:
            v.main()
        return run.call_count, json.load(open(reg))['credentials'][0], out.getvalue()

    @_util.skipUnless('skills/agent-logins/check-logins.py')
    def test_daily_sign_in_check(self):
        n, row, out = self.verify_run()
        self.assertEqual((n, 'last_check_at' in row), (0, False))           # new install: no call, the register is unchanged
        self.assertIn('"verify" is off', out)
        self.assertEqual((self.log()[-1]['caller'], self.log()[-1]['allowed']), ('verify', False))
        with self.RECORD:
            n, row, _ = self.verify_run()
        self.assertEqual((n, row['last_check_ok']), (1, True))
        self.assertEqual((self.log()[-1]['why'], self.log()[-1]['allowed']), ({'kind': 'automation', 'automation': 'verify'}, True))

    def test_gemini_web_work_orders(self):
        import drive, drive_jobs as dj
        s = os.path.join(self.tmp, 'drive')
        with mock.patch.multiple(dj, DRIVE_DIR=s, JOBS_DIR=f'{s}/jobs', LEDGER=f'{s}/jobs.json'), \
                mock.patch.object(drive, 'push', return_value=True) as push, mock.patch.object(drive, '_log'):
            with self.assertRaisesRegex(PermissionError, '"drive" is off'):
                dj.new('model_weekly', 'q?', ['system'], 'md', now=NOW)
            self.assertEqual((push.call_count, os.path.exists(f'{s}/jobs')), (0, False))
            self.assertFalse(self.log()[-1]['allowed'])
            with self.RECORD:
                jid = dj.new('model_weekly', 'q?', ['system'], 'md', now=NOW)
                with self.assertRaisesRegex(ValueError, 'job exists'):
                    dj.new('model_weekly', 'q?', ['system'], 'md', now=NOW)
            self.assertEqual(push.call_count, 1)
            refused, sent = self.log()
            self.assertEqual((sent['job_id'], sent['why'], sent['allowed']), (jid, refused['why'], True))
            jid = dj.new('research', 'q?', ['system'], 'md', card='c1', now=NOW)
            self.assertEqual((push.call_count, self.log()[-1]['job_id'], self.log()[-1]['why']), (2, jid, {'kind': 'quest', 'id': 'c1'}))

    def test_gemini_upload_retry_rechecks_current_mode(self):
        import drive, drive_jobs as dj
        s = os.path.join(self.tmp, 'drive')
        with mock.patch.multiple(dj, DRIVE_DIR=s, JOBS_DIR=f'{s}/jobs', LEDGER=f'{s}/jobs.json', SEEN=f'{s}/seen.json'), \
                mock.patch.object(drive, 'push', side_effect=[False, True]) as push, \
                mock.patch.object(drive, 'ls', return_value=[]), mock.patch.object(drive, '_log'):
            with self.RECORD:
                jid = dj.new('research', 'q?', ['system'], 'md', now=NOW)
            dj.poll(now=NOW + 60)
            self.assertEqual(push.call_count, 1)
            self.assertFalse(self.log()[-1]['allowed'])
            self.assertFalse(dj._load(dj.LEDGER, {})[jid]['pushed'])
            with self.RECORD:
                dj.poll(now=NOW + 120)
            self.assertEqual(push.call_count, 2)
            self.assertTrue(self.log()[-1]['allowed'])
            self.assertTrue(dj._load(dj.LEDGER, {})[jid]['pushed'])

    def usage_run(self, mode, model=()):
        """Quota readings: when the free /usage fails, the paid probe passes the gate first (fake claude, only arguments recorded)."""
        b, calls, priv = os.path.join(self.tmp, 'bin'), os.path.join(self.tmp, 'calls'), os.path.join(self.tmp, 'private', 'settings')
        os.makedirs(b, exist_ok=True)
        os.makedirs(priv, exist_ok=True)
        json.dump(so.defaults(mode=mode), open(os.path.join(priv, so.NAME), 'w'))
        with open(f'{b}/claude', 'w') as f:
            f.write(f'#!/bin/sh\necho "$*" >> {calls}\necho unreadable\n')
        os.chmod(f'{b}/claude', 0o755)
        open(calls, 'w').close()
        with open(os.path.join(self.tmp, 'sitecustomize.py'), 'w') as f:
            f.write(f'import time\ntime.time = lambda: {NOW}\n')
        env = _util.safe_env(self.tmp, PATH=f'{b}:/usr/bin:/bin', PYTHONPATH=self.tmp,
                             AVALON_STATE=self.state, AVALON_PRIVATE=os.path.join(self.tmp, 'private'))
        result = subprocess.run([f'{_util.CORE}/skills/claude-usage/claude-usage.sh', '--json', *model],
                                env=env, capture_output=True, text=True, timeout=10)
        return result, [x for x in open(calls).read().splitlines() if x != '-p /usage']

    def test_usage_paid_probe(self):
        os.rmdir(self.state)  # a script run on its own must record the refusal too, even with a completely new state folder
        for model, args in [('haiku', ()), ('fable', ('--model', 'fable'))]:
            with self.subTest(model=model):
                result, paid = self.usage_run('enforce', args)
                self.assertEqual((result.returncode, paid), (2, []))
                self.assertIn('not sent:', result.stderr)
                self.assertEqual((self.log()[-1]['caller'], self.log()[-1]['allowed']), ('usage', False))
                result, paid = self.usage_run('record', args)
                self.assertEqual(len(paid), 1)
                self.assertIn(f'--model {model} ', paid[0])
                self.assertEqual((self.log()[-1]['caller'], self.log()[-1]['allowed']), ('usage', True))
        for unit in (None, 'avalon-usage'):                                 # the scheduler's unit would match first, so check the mapping directly
            r = so.resolve('usage', 'claude', None, FLOW, {}, so.defaults(on=True, mode='record'), unit=unit)
            self.assertEqual(r['why'], {'kind': 'automation', 'automation': 'usage'})


class TestFreshInstallIdle(Fresh):
    def test_dispatch_refuses_automation_before_calling_vendor(self):
        who = {'agents': [{'agent': 'claude', 'ready': True, 'quota': {}}]}
        a = d.argparse.Namespace(to='claude', task='t', frm='claude', mode='read', model=None, dir=self.tmp, timeout=5,
                                 allow_self=True, kind='chore', resume=None, json=True, public=False, worktree=False,
                                 conductor=False, title_stdin=False, request=None, effort=None, parent=None,
                                 verifying=False, use_worktree=None)
        with mock.patch.object(so, '_my_unit', return_value='avalon-improve'), mock.patch.object(d, 'who', return_value=who), \
                mock.patch.object(d, 'model_blocked', return_value=None), mock.patch.object(d, 'STATE', self.state), \
                mock.patch.object(d, 'run_ask') as run, redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit):
            d.cmd_ask(a)
        run.assert_not_called()
        self.assertIn('not sent', json.loads(out.getvalue())['reply'])
        self.assertEqual(self.log()[0]['unit'], 'avalon-improve')
