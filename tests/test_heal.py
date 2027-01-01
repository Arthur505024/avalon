import _util  # replaces HOME and extends the path
import ast
import json, os, shutil, subprocess, tempfile, unittest
from pathlib import Path
from unittest import mock

import heal
import checks
import deploy_guard
from avalon import schedules

GIT_ENV = {'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t', 'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t',
           'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null'}

TB = """1700000000.100000 host python3[1]: Traceback (most recent call last):
1700000000.100000 host python3[1]:   File "/usr/lib/python3.12/socketserver.py", line 692, in process_request_thread
1700000000.100000 host python3[1]:     self.finish_request(request, client_address)
1700000000.100000 host python3[1]:   File "{core}/hub-web/server.py", line {line}, in do_GET
1700000000.100000 host python3[1]:     return self._page('talk.html')
1700000000.100000 host python3[1]: FileNotFoundError: [Errno 2] No such file or directory: 'x'
1700000000.200000 host python3[1]: 127.0.0.1 - - "GET / HTTP/1.1" 200 -""".replace('{core}', _util.PATH_DEFAULTS['CORE'])   # paths default


def sh(cwd, *a):
    return subprocess.run(a, cwd=cwd, capture_output=True, text=True, check=True, env={**os.environ, **GIT_ENV}).stdout.strip()


HOST_LIST = f'{_util.CORE}/orchestration/schedules_host.json'      # private: this host's own units


class SharedSchedules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        reboot = f'{_util.CORE}/orchestration/reboot.py'
        if not os.path.exists(reboot):
            raise unittest.SkipTest('orchestration/reboot.py is not part of this checkout')
        cls.heal = _util.load('heal_schedules_test', f'{_util.CORE}/orchestration/heal.py')
        cls.reboot = _util.load('reboot_schedules_test', reboot)

    def test_hub_services(self):
        with mock.patch.object(self.heal, 'CORE', _util.CORE):
            services = self.heal.hub_services()
        self.assertEqual(services, [
            (unit, name) for kind, unit, owner, name, _ in schedules.SCHEDULES
            if kind == 'service' and owner == 'hub'
        ])

    def test_reboot_schedules(self):
        with mock.patch.object(self.reboot, 'SCHEDULES_PY', schedules.__file__):
            rows = self.reboot.schedules()
        self.assertEqual(rows, [list(row[:4]) for row in schedules.SCHEDULES])

    @unittest.skipUnless(os.path.exists(HOST_LIST), 'names units of the maintainer\'s host: needs orchestration/schedules_host.json')
    def test_units_of_this_host(self):
        with mock.patch.object(self.heal, 'CORE', _util.CORE), mock.patch.object(self.reboot, 'SCHEDULES_PY', schedules.__file__):
            services, rows = self.heal.hub_services(), self.reboot.schedules()
        self.assertIn(('screen.service', 'Virtual screen'), services)
        self.assertGreaterEqual(len(rows), 20)

    def test_unreadable_or_invalid_schedules(self):
        cases = {
            'missing file': None,
            'syntax error': 'SCHEDULES = [',
            'missing list': 'OTHER = []',
            'invalid row': "SCHEDULES = [('service', 'bad.service', 'hub', 'Bad')]",
            'side effects': 'import os\nraise SystemExit(1)\nSCHEDULES = []',
            'non-literal list': "SCHEDULES = [('service', 'a.service', 'hub', 'A', 'x')] + []",
        }
        for case, source in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / 'hub-web' / 'avalon' / 'schedules.py'
                if source is not None:
                    path.parent.mkdir(parents=True)
                    path.write_text(source, encoding='utf-8')
                with mock.patch.object(self.heal, 'CORE', tmp), mock.patch.object(self.reboot, 'SCHEDULES_PY', path):
                    for read in (self.heal.hub_services, self.reboot.schedules):
                        with self.subTest(reader=read.__name__):
                            try:
                                self.assertEqual(read(), [])
                            except SystemExit as exc:
                                self.fail(f'{read.__name__} raised SystemExit({exc.code})')

    def test_schedules_module_contains_only_data(self):
        source = Path(schedules.__file__).read_text(encoding='utf-8')
        tree = ast.parse(source)
        self.assertIsNotNone(ast.get_docstring(tree))
        assignment = tree.body[1]    # the first SCHEDULES is plain data (for readers that use ast); plugin entries are merged after it
        self.assertIsInstance(assignment, ast.Assign)
        self.assertEqual(len(assignment.targets), 1)
        target = assignment.targets[0]
        self.assertIsInstance(target, ast.Name)
        self.assertEqual(target.id, 'SCHEDULES')
        rows = ast.literal_eval(assignment.value)
        self.assertIsInstance(rows, list)
        for row in rows:
            self.assertIsInstance(row, tuple)
            self.assertEqual(len(row), 5)
            self.assertTrue(all(isinstance(value, str) for value in row))
            self.assertIn(row[0], ('timer', 'service'))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        st = f'{self.tmp}/state'
        for k, v in {'STATE': st, 'INCIDENTS': f'{st}/incidents.json', 'EVENTS': f'{st}/incidents.jsonl', 'CURSOR': f'{st}/cur',
                     'LOCK': f'{st}/heal.lock', 'OFF': f'{st}/heal.off', 'BACKLOG': f'{self.tmp}/tasks.json',
                     'LEDGER': f'{st}/ledger.jsonl', 'DISPATCH_LOG': f'{st}/dispatch.jsonl', 'NIGHTLY': f'{st}/nightly'}.items():
            p = mock.patch.object(heal, k, v)
            p.start()
            self.addCleanup(p.stop)
        # scan of job results: do not read the real systemd or the real git state
        p = mock.patch.dict(heal.HOOKS, {'unit_results': lambda now=None, window=0: [], 'busy_paths': lambda **k: set(),
                                         'changed_since': lambda files, ts: []})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, GIT_ENV)
        p.start()
        self.addCleanup(p.stop)

        def no_dispatch(*a, **k):
            raise AssertionError('a real agent call was attempted')
        p = mock.patch.object(heal, 'DISPATCH_RUNNER', no_dispatch)
        p.start()
        self.addCleanup(p.stop)


class Fingerprint(Base):
    def test_same_problem_same_fingerprint_line_numbers_ignored(self):
        a = heal.parse_tracebacks(TB.format(line=100).splitlines())
        b = heal.parse_tracebacks(TB.format(line=250).splitlines())
        self.assertEqual(len(a), 1)
        self.assertEqual((a[0]['type'], a[0]['func']), ('FileNotFoundError', 'do_GET'))
        self.assertEqual(a[0]['file'], _util.PATH_DEFAULTS['CORE'] + '/hub-web/server.py')     # the last frame that lies in core
        d = heal.load()
        heal.scan_journal(d, 1700000100, a and TB.format(line=100).splitlines())
        heal.scan_journal(d, 1700000200, TB.format(line=250).splitlines())
        self.assertEqual(len(d['items']), 1)
        self.assertEqual(next(iter(d['items'].values()))['count'], 2)

    def test_different_type_or_place_differs(self):
        self.assertNotEqual(heal.fingerprint('traceback', 'KeyError@a.py:f'), heal.fingerprint('traceback', 'KeyError@a.py:g'))
        self.assertNotEqual(heal.fingerprint('check', 'site'), heal.fingerprint('service', 'site'))
        self.assertEqual(heal.fingerprint('check', 'site'), heal.fingerprint('check', 'site'))

    def test_check_fingerprint_ignores_detail(self):
        d = heal.load()
        heal.scan_checks(d, 1, {'ts': 1, 'checks': [{'key': 'route', 'name': 'R', 'ok': False, 'detail': 'nobody: chore'}]})
        heal.scan_checks(d, 2, {'ts': 2, 'checks': [{'key': 'route', 'name': 'R', 'ok': False, 'detail': 'nobody: write'}]})
        self.assertEqual(len(d['items']), 1)

    def test_tests_fingerprint_by_first_failure(self):
        d = heal.load()
        heal.scan_checks(d, 1, {'ts': 1, 'checks': [{'key': 'tests', 'ok': False, 'detail': '3 / 4 passed; first failure: test_x (t.A)'}]})
        self.assertEqual(next(iter(d['items'].values()))['kind'], 'tests')


class Triage(Base):
    def test_transient_and_resolution(self):
        d = heal.load()
        tb = TB.format(line=1).replace('FileNotFoundError: [Errno 2] No such file or directory: \'x\'', 'BrokenPipeError: [Errno 32] Broken pipe')
        heal.scan(d, now=1700000100, journal=tb.splitlines(), checks={'checks': []}, services=[])
        inc = next(iter(d['items'].values()))
        self.assertEqual(inc['status'], 'transient')
        heal.scan(d, now=1700000100 + 2 * 86400, journal=[], checks={'checks': []}, services=[])
        self.assertEqual(inc['status'], 'resolved')

    def test_check_needs_two_runs_then_resolves(self):
        d = heal.load()
        bad = lambda ts: {'ts': ts, 'checks': [{'key': 'route', 'name': 'Routing', 'ok': False, 'detail': 'x'}]}
        heal.scan(d, now=10, journal=[], checks=bad(1), services=[])
        inc = next(iter(d['items'].values()))
        self.assertEqual(inc['status'], 'watching')
        heal.scan(d, now=20, journal=[], checks=bad(1), services=[])          # the same check result: still only watching
        self.assertEqual(inc['status'], 'watching')
        heal.scan(d, now=30, journal=[], checks=bad(2), services=[])
        self.assertEqual((inc['status'], inc['triage']), ('open', 'real'))
        heal.scan(d, now=40, journal=[], checks={'ts': 3, 'checks': [{'key': 'route', 'ok': True}]}, services=[])
        self.assertEqual(inc['status'], 'resolved')

    def test_no_result_opens_no_test_incident_and_closes_none(self):
        d = heal.load()
        row = {'key': 'tests', 'name': 'Unit tests', 'ok': False, 'detail': '3 / 4 passed; first failure: test_x'}
        def scan(ts, **k):
            heal.scan(d, now=ts, journal=[], checks={'ts': ts, 'checks': [dict(row, **k)]}, services=[], work={'rows': [], 'runs': [], 'units': []})
            return {i['kind']: i['status'] for i in d['items'].values()}
        cut = {'ok': None, 'detail': 'the suite did not finish in 900 s: no result'}
        busy = {'ok': None, 'slot_busy': True, 'detail': 'test slot busy; no result this hour'}
        self.assertEqual(scan(1, **cut, no_result=1), {})
        self.assertEqual(scan(2), {'tests': 'open'})
        self.assertEqual(scan(3, **busy, no_result=1), {'tests': 'open'})
        self.assertEqual(scan(4, **cut, no_result=2), {'tests': 'open'})
        self.assertEqual(scan(5, **cut, no_result=3), {'tests': 'open', 'no-result': 'open'})
        self.assertEqual(scan(6, **cut, no_result=4), {'tests': 'open', 'no-result': 'open'})
        self.assertEqual(len(d['items']), 2)                                    # one incident, however long it lasts
        inc = next(i for i in d['items'].values() if i['kind'] == 'no-result')
        self.assertIn('The hourly test check gives no answer: the suite did not finish', inc['title'])
        self.assertIn(inc, heal.candidates(d, 7000))
        self.assertEqual(scan(8), {'tests': 'open', 'no-result': 'resolved'})   # failing tests are an answer
        self.assertEqual(scan(9, ok=True, detail='4 / 4 passed'), {'tests': 'resolved', 'no-result': 'resolved'})

    def test_busy_slot_three_times_is_recorded_but_not_diagnosed(self):
        d = heal.load()
        heal.scan(d, now=3, journal=[], checks={'ts': 3, 'checks': [{'key': 'tests', 'name': 'Unit tests', 'ok': None, 'no_result': 3, 'slot_busy': True,
                                                                     'detail': 'test slot busy; no result this hour'}]}, services=[])
        self.assertEqual([(i['kind'], i['status']) for i in d['items'].values()], [('no-result', 'watching')])
        self.assertEqual(heal.candidates(d, 7000), [])

    def test_service_only_after_layer_one_gave_up(self):
        d = heal.load()
        rows = [{'action': 'self-heal', 'ts': 990, 'ok': False, 'detail': {'unit': 'screen.service', 'attempt': 2}}]
        heal.scan(d, now=1000, journal=[], checks={'checks': []}, services=[('screen.service', 'Screen')], active=lambda u: 'failed', audit_rows=rows)
        self.assertEqual(d['items'], {})
        rows.append({'action': 'self-heal', 'ts': 995, 'ok': False, 'detail': {'unit': 'screen.service', 'attempt': 3}})
        heal.scan(d, now=1000, journal=[], checks={'checks': []}, services=[('screen.service', 'Screen')], active=lambda u: 'failed', audit_rows=rows)
        inc = next(iter(d['items'].values()))
        self.assertEqual((inc['kind'], inc['status']), ('service', 'open'))
        heal.scan(d, now=2000, journal=[], checks={'checks': []}, services=[('screen.service', 'Screen')], active=lambda u: 'active', audit_rows=rows)
        self.assertEqual(inc['status'], 'resolved')

    def test_traceback_fixed_by_later_change_and_restart_is_watched(self):
        d = heal.load()
        f = f'{self.tmp}/core/hub-web/x.py'
        os.makedirs(os.path.dirname(f))
        open(f, 'w').write('x')
        os.utime(f, (1500, 1500))                  # changed during the error period (1000 to 2000)
        with mock.patch.object(heal, 'CORE', f'{self.tmp}/core'):
            inc = heal.observe(d, 'traceback', 'KeyError@hub-web/x.py:g', 'KeyError', 'tb', files=['hub-web/x.py'], now=1000, ts=1000)
            inc['last_seen'] = 2000
            with mock.patch.dict(heal.HOOKS, hubweb_started=lambda: 2100):
                self.assertEqual(heal.triage(inc, now=3000), 'watching')
            with mock.patch.dict(heal.HOOKS, hubweb_started=lambda: 1900):     # not restarted yet: the error is real
                self.assertEqual(heal.triage(inc, now=3000), 'real')

    def test_classifier_hook(self):
        inc = {'kind': 'check', 'check_key': 'route', 'check_runs': [1, 2]}
        with mock.patch.object(heal, 'CLASSIFIERS', [lambda i: 'transient']):
            self.assertEqual(heal.triage(inc), 'transient')
        with mock.patch.object(heal, 'CLASSIFIERS', [lambda i: 1 / 0]):
            self.assertEqual(heal.triage(inc), 'real')


class Forbidden(Base):
    def test_paths(self):
        bad = ['policies/secrets.md', 'orchestration/policy.json', 'skills/vault/vault', _util.PATH_DEFAULTS['CORE'] + '/skills/vault/x',
               'home/.ssh/id_ed25519', 'skills/agent-logins/distribute.sh', 'reference/agents.json', 'trading/bot.py',
               'skills/cloudflared/x', 'orchestration/secretscan.py', 'skills/hardening/x', '/etc/sudoers.d/x',
               'config/.env', 'x/credentials.json', 'CLAUDE.md', 'AGENTS.md', 'AGENTS-BASE.md', '.claude/settings.json']
        for p in bad:
            self.assertTrue(heal.forbidden_path(p), p)
            self.assertIsNone(heal.relaxed_path(p), p)               # a path that is still locked is not treated as relaxed
        for p in ['hub-web/server.py', 'hub-web/index.src.html', 'orchestration/decide.py', 'orchestration/checks.py', 'tests/test_decide.py']:
            self.assertIsNone(heal.forbidden_path(p), p)
            self.assertIsNone(heal.relaxed_path(p), p)

    def test_git_hook_programs_and_their_settings_are_locked_at_the_top(self):
        for p in ('.husky', '.husky/pre-commit', '.Husky/_/h', '.githooks/post-merge', './.githooks/x', '.lefthook/pre-push/a.sh', '.lefthook-local/x', 'lefthook.yml',
                  '.lefthook.toml', 'Lefthook-Local.yaml', '.config/lefthook.json', '.pre-commit-config.yaml', '.pre-commit-config.yml', '.githooks/é\nb'):
            self.assertEqual(heal.forbidden_path(p), 'git hook programs and their settings', p)
            self.assertFalse(heal.judge_diff(self._diff([(p.replace('\n', ' '), 1, 0, 'x')]))['ok'], p)
        for p in ('src/husky.py', 'docs/lefthook.yml', 'lefthook.md', 'githooks/x', 'tests/test_githooks.py', '.huskyx/a', 'x/.husky/a'):
            self.assertIsNone(heal.forbidden_path(p), p)
        self.assertIn('.husky/', heal.FORBIDDEN_TEXT)

    def test_letter_case_and_invisible_characters_do_not_unlock(self):
        for p in ('Policies/secrets.md', 'Orchestration/Policy.JSON', '.Claude/settings.json', 'sub/.CODEX/x', '.Mcp.json', 'agents.md', 'Claude.Local.md', '.SSH/config',
                  'Skills/Vault/x', 'skills/Agent-Logins/x', 'Skills/Hardening/x', 'Orchestration/SecretScan.py', '.\u017fsh/config',
                  'a\nb/x\n.pem', '.claude/\udcff', '.claude/é\n', 'policies/a\tb.md'):
            self.assertTrue(heal.forbidden_path(p), p)
            self.assertIsNone(heal.relaxed_path(p), p)
        # relaxed only in the exact spelling
        for p in ('Skills/dispatch/wt.py', 'skills/Dispatch/wt.py', 'skills/dispatch/Dispatch', 'skills/dispatch/wt.PY', 'skills/dispatch/wt.py\n', 'skills/dispatch/wt.py ',
                  'skills/dispatch/\udcff.py', 'Orchestration/heal.py', 'orchestration/Heal.py', 'orchestration/heal.py\n', ' hub-web/access.py', 'hub-web/Access.py', 'Hub-Web/deploy.sh'):
            self.assertTrue(heal.forbidden_path(p), p)
            self.assertIsNone(heal.relaxed_path(p), p)
        for p in ('說明.md', 'docs/é.md', 'src/Policy.py', 'Hub-Web/x.py'):
            self.assertIsNone(heal.forbidden_path(p), p)

    def test_relaxed_zone_not_forbidden_but_flagged(self):
        relaxed = {'orchestration/heal.py': 'self-healer, deploy and backup safety nets',
                   'orchestration/deploy_guard.py': 'self-healer, deploy and backup safety nets',
                   'hub-web/deploy.sh': 'self-healer, deploy and backup safety nets',
                   'tests/test_heal.py': 'self-healer, deploy and backup safety nets',
                   'orchestration/backup.sh': 'self-healer, deploy and backup safety nets',
                   'orchestration/snapshot.sh': 'self-healer, deploy and backup safety nets',
                   'hub-web/access.py': 'sign-in checks', 'skills/dispatch/providers.json': 'dispatch',
                   'skills/dispatch/dispatch': 'dispatch', 'skills/dispatch/wt.py': 'dispatch',
                   f'{heal.CORE}/skills/dispatch/dispatch': 'dispatch'}     # the checkout of this test (in the live folder, the default CORE)
        for p, kind in relaxed.items():
            self.assertIsNone(heal.forbidden_path(p), p)
            self.assertEqual(heal.relaxed_path(p), kind, p)
        # In skills/dispatch/ only code files are relaxed; other files, subfolders, credentials, tokens and AGENTS*.md stay blocked.
        for p in ('skills/dispatch/README.md', 'skills/dispatch/vendors.md', _util.PATH_DEFAULTS['CORE'] + '/skills/dispatch/README.md',
                  'skills/dispatch/.claude/commands/review.md', 'skills/dispatch/credentials.json', 'skills/dispatch/token.json',
                  'skills/dispatch/AGENTS-LOCAL.md', 'skills/dispatch/skills/hardening/setup.sh', 'skills/dispatch/x.key',
                  'skills/dispatch/x.pem', 'skills/dispatch/token_refresh.py', 'skills/dispatch/sub/run.py', 'AGENTS-LOCAL.md'):
            self.assertTrue(heal.forbidden_path(p), p)
            self.assertIsNone(heal.relaxed_path(p), p)
        # similar paths that are not listed are not relaxed: heal treats them exactly as before
        for p in ('hub-web/avalon/selfheal.py', 'hub-web/avalon/test_selfheal.py', 'x/orchestration/heal.py',
                  'orchestration/deploy.sh', 'hub-web/heal.py', 'tests/test_selfheal.py'):
            self.assertIsNone(heal.relaxed_path(p), p)
        j = heal.judge_diff(self._diff([('orchestration/heal.py', 2, 1, 'x = 1'), ('hub-web/access.py', 1, 0, 'y = 2')]))
        self.assertTrue(j['ok'], j['problems'])
        # relaxed does not mean that new sudo calls or paths that are still locked are allowed
        for cmd in ('sudo', 'setpriv', 'pkexec'):
            self.assertFalse(heal.judge_diff(self._diff([('orchestration/heal.py', 1, 0, f"run(['{cmd}', 'x'])")]))['ok'], cmd)
            self.assertTrue(heal.forbidden_added(heal.parse_diff(self._diff([('orchestration/heal.py', 1, 0, f"run(['{cmd}', 'x'])")]))), cmd)
        self.assertEqual(heal.forbidden_added(heal.parse_diff(self._diff([('orchestration/heal.py', 1, 0, 'x = 1')]))), [])
        self.assertFalse(heal.judge_diff(self._diff([('orchestration/heal.py', 1, 0, 'x'), ('policies/a.md', 1, 0, 'x')]))['ok'])

    def _diff(self, files):
        out = []
        for path, add, rem, text in files:
            out += [f'diff --git a/{path} b/{path}', f'--- a/{path}', f'+++ b/{path}', '@@ -1 +1 @@']
            out += [f'-old {i}' for i in range(rem)] + [f'+{text} {i}' for i in range(add)]
        return '\n'.join(out) + '\n'

    def test_diff_in_forbidden_path(self):
        j = heal.judge_diff(self._diff([('hub-web/server.py', 2, 1, 'x = 1'), ('orchestration/policy.json', 1, 1, '{}')]))
        self.assertFalse(j['ok'])
        self.assertTrue(any('policy.json' in p for p in j['problems']))

    def test_diff_adding_sudo(self):
        j = heal.judge_diff(self._diff([('hub-web/server.py', 1, 0, "run(['sudo', 'systemctl'])")]))
        self.assertFalse(j['ok'])

    def test_size_limits(self):
        self.assertTrue(heal.judge_diff(self._diff([('hub-web/server.py', 20, 20, 'a')]))['ok'])          # exactly 40 lines
        self.assertFalse(heal.judge_diff(self._diff([('hub-web/server.py', 21, 20, 'a')]))['ok'])
        four = [(f'hub-web/f{i}.py', 1, 0, 'a') for i in range(4)]
        self.assertFalse(heal.judge_diff(self._diff(four))['ok'])
        self.assertTrue(heal.judge_diff(self._diff(four[:3]))['ok'])
        # test files count separately
        self.assertTrue(heal.judge_diff(self._diff([('hub-web/server.py', 10, 0, 'a'), ('tests/test_x.py', 60, 0, 'b')]))['ok'])
        self.assertFalse(heal.judge_diff(self._diff([('hub-web/server.py', 10, 0, 'a'), ('tests/test_x.py', 81, 0, 'b')]))['ok'])
        self.assertFalse(heal.judge_diff('')['ok'])

    def test_repair_blockers_rechecks_paths(self):
        dg = {'forbidden': False, 'files': ['skills/vault/vault'], 'est_lines': 3, 'confidence': 'high'}
        self.assertIsNotNone(heal.repair_blockers(dg))
        self.assertIsNotNone(heal.repair_blockers(dict(dg, files=['hub-web/server.py'], est_lines=200)))
        self.assertIsNotNone(heal.repair_blockers(dict(dg, files=['hub-web/server.py'], confidence='low')))
        self.assertIsNotNone(heal.repair_blockers(dict(dg, files=['hub-web/server.py'], arthur_needed='sign in')))
        self.assertIsNone(heal.repair_blockers(dict(dg, files=['hub-web/server.py'])))
        self.assertIsNone(heal.repair_blockers(dict(dg, files=['tests/test_remote.py'])))

    def test_backup_scan_tracks_recovery_and_replaces_legacy_owner_card(self):
        d = {'items': {}}
        inc = heal.observe(d, 'check', 'backup', 'Legacy alert', '', now=100)
        heal.hand_to_arthur(inc, 'the diagnosis names no file to change', 'review a larger fix', now=100)
        task_id = inc['backlog_task']
        unit = {'unit': 'avalon-backup.service', 'result': 'exit-code', 'status': '1', 'ts': 100}
        with open(f'{self.tmp}/backup.json', 'w') as f:
            json.dump({'ok': False, 'detail': 'Not pushed: legacy scan failure', 'ts': 100}, f)

        for ts, rc, stdout, expected in [(101, 1, '', 'scan_error'), (102, 1, 'finding', 'scan_findings'), (103, 0, '', 'scan_clear')]:
            with self.subTest(expected=expected), mock.patch.object(checks, 'STATE', self.tmp), \
                    mock.patch.object(checks, 'run', return_value=subprocess.CompletedProcess([], rc, stdout)) as probe:
                ok, detail, phase = checks.c_backup()
                self.assertEqual((ok, phase), (False, expected))
                self.assertEqual(probe.call_args.args[0][-2:], ['--range', 'origin/main..main'])
                heal.scan(d, now=ts, journal=[], checks={'ts': ts, 'checks': [
                    {'key': 'backup', 'ok': ok, 'detail': detail, 'phase': phase}
                ]}, services=[], work={'rows': [], 'runs': [], 'units': [unit]})
                self.assertEqual(inc['status'], 'waiting_for_backup')
                self.assertIsNone(inc['handoff'])
                self.assertEqual(len(d['items']), 1)
                task, = heal.rjson(heal.BACKLOG)['tasks']
                self.assertEqual((task['id'], task['blocked_on']['owner']), (task_id, 'system'))
                self.assertNotIn('review a larger fix', task['note'])
                self.assertIsNone(heal.process(d, now=ts))
        heal.scan(d, now=104, journal=[], checks={'checks': [{'key': 'backup', 'ok': True}]},
                  services=[], work={'rows': [], 'runs': [], 'units': []})
        self.assertEqual(heal.backlog_close_resolved(d), [task_id])


class Pipeline(Base):
    """The whole flow with fake AI tools: after the diagnosis it only opens a card; repair, merge and deploy are the scheduler's work."""
    def setUp(self):
        super().setUp()
        self.calls = []
        self.fix_path, self.est = 'hub-web/app.py', 2

        def runner(agent, prompt, mode='read', kind='review', worktree=False, timeout=0):
            self.calls.append((agent, mode, kind))
            return {'ok': True, 'reply': 'Looked.\n```json\n' + json.dumps({'cause': 'division by zero in f', 'transient': False, 'forbidden': False,
                    'fix': 'return 1', 'files': [self.fix_path], 'est_lines': self.est, 'confidence': 'high', 'arthur_needed': '',
                    'verify': 'f() returns 1', 'root_cause_evidence': 'app.py:2 divides by zero'}) + '\n```'}

        for k, v in (('DISPATCH_RUNNER', runner), ('spare_agents', lambda exclude=(): ['gemini', 'agclaude', 'claude'])):
            p = mock.patch.object(heal, k, v)
            p.start()
            self.addCleanup(p.stop)

    def _incident(self, d, kind='traceback', key='ZeroDivisionError@hub-web/app.py:f'):
        inc = heal.observe(d, kind, key, 'ZeroDivisionError in hub-web/app.py (f)', 'Traceback ...', files=['hub-web/app.py'], now=1000)
        inc['triage'] = 'real'
        return inc

    def _cards(self):
        return (heal.rjson(heal.BACKLOG) or {}).get('tasks', [])

    def test_diagnosis_opens_one_card_with_a_full_contract_and_never_dispatches_a_fixer(self):
        d = heal.load()
        inc = self._incident(d)
        heal.process(d, now=2000)
        self.assertEqual(inc['status'], 'queued_for_system', inc['history'])
        self.assertEqual(self.calls, [('gemini', 'read', 'review')])           # only the diagnosis: no repair written, no review
        (card,) = self._cards()
        self.assertEqual((card['source'], card['incident'], card['status'], card['kind'], card['grade']), ('heal', inc['id'], 'todo', 'write', 'simple'))
        self.assertEqual(card['priority'], 'P2')                                 # a traceback is not a check or service that is failing right now
        c = card['contract']
        self.assertEqual(c['allowed_paths'], ['hub-web/app.py'])
        self.assertTrue(c['done_when'] and c['verify'])
        self.assertIn('f() returns 1', c['verify'])
        self.assertEqual(c['max_diff_lines'], 20)                                # estimate of 2 lines × 2, but at least 20
        self.assertEqual(inc['backlog_task'], card['id'])
        self.assertEqual(card['brief'], heal.FALLBACK_BRIEF)                     # the diagnosis gave no plain explanation: use the fixed text
        import scheduler
        self.assertTrue(__import__('quest_runner').contract_ok(card))
        self.assertEqual(scheduler.load_tasks(heal.BACKLOG)[card['id']]['priority'], 'P2')
        heal.process(d, now=2000 + 7200)                                         # no second card and no second diagnosis
        self.assertEqual((len(self._cards()), len(self.calls)), (1, 1))

    def test_diagnosis_brief_is_kept_and_copied_to_the_card(self):
        good = {'what': '修好除以零的錯。', 'why': '頁面會壞掉。', 'steps': ['找原因。', '修掉。', '跑測試。'], 'see': ['頁面正常。'], 'scope': '只修這一處。'}
        reply = {'cause': 'x', 'files': ['hub-web/app.py'], 'brief': good}
        with mock.patch.object(heal, 'DISPATCH_RUNNER', lambda *a, **k: {'ok': True, 'reply': '```json\n' + json.dumps(reply) + '\n```'}):
            dg = heal.diagnose(self._incident(heal.load()), now=2000)
        self.assertEqual(dg['brief'], good)                                      # the allowlist keeps `brief`
        for b, want in ((good, good), (dict(good, what='fix app.py'), heal.FALLBACK_BRIEF)):
            heal.wjson(heal.BACKLOG, {'tasks': []})
            heal.open_fix_card(self._incident(heal.load()), dict(dg, brief=b), now=3000)
            self.assertEqual(self._cards()[0]['brief'], want)

    def test_service_and_check_incidents_are_p1(self):
        d = heal.load()
        inc = self._incident(d, kind='check', key='check:disk')
        heal.process(d, now=2000)
        self.assertEqual(self._cards()[0]['priority'], 'P1')
        self.assertEqual(inc['status'], 'queued_for_system')

    def _capacity(self, ts, marker, ok=False):
        detail = f'disk full in ~9.0 days at +1.40 GB/day; outside hub (not visible without root) +1.10 GB/day; {marker}'
        return {'ts': ts, 'checks': [{'key': 'capacity', 'name': 'Capacity forecast', 'ok': ok, 'detail': detail}]}

    def test_capacity_growth_hub_can_clean_never_goes_to_arthur(self):
        d = heal.load()
        for ts in (1, 2):
            heal.scan(d, now=1000 + ts, journal=[], checks=self._capacity(ts, heal.capacity.HUB_CLEANABLE + '~/.cache'), services=[], work={'rows': [], 'runs': [], 'units': []})
        inc, = d['items'].values()
        self.assertEqual((inc['status'], inc['triage']), ('open', 'real'))
        heal.hand_to_arthur(inc, 'diagnosis says deletion', 'delete caches', {'arthur_needed': 'delete', 'arthur_reason': 'deletion'}, None, 2000)
        self.assertEqual(inc['status'], 'queued_for_system')
        card, = self._cards()
        self.assertNotIn('needs_arthur', card)

    def test_capacity_growth_outside_hub_goes_to_arthur_once_per_day(self):
        d = heal.load()
        work = {'rows': [], 'runs': [], 'units': []}
        marker = heal.capacity.NEEDS_ARTHUR + 'most growth is outside hub'
        for ts in (1, 2):
            heal.scan(d, now=1000 + ts, journal=[], checks=self._capacity(ts, marker), services=[], work=work)
        inc, = d['items'].values()
        self.assertEqual(inc['status'], 'handed_to_arthur')
        card, = self._cards()
        self.assertEqual(card['needs_arthur']['category'], 'access')
        self.assertIn('+1.10 GB/day', card['needs_arthur']['because'])
        self.assertEqual(self.calls, [])                                      # no quota spent on a diagnosis
        heal.scan(d, now=2000, journal=[], checks=self._capacity(3, marker, ok=True), services=[], work=work)
        self.assertEqual(inc['status'], 'resolved')
        heal.scan(d, now=3000, journal=[], checks=self._capacity(4, marker), services=[], work=work)
        self.assertEqual(inc['status'], 'watching')                           # fixed and broken again on the same day: not handed over again
        heal.scan(d, now=1002 + 86400, journal=[], checks=self._capacity(5, marker), services=[], work=work)
        self.assertEqual(inc['status'], 'handed_to_arthur')
        self.assertEqual(d['capacity_handed_at'], 1002 + 86400)

    def test_p2_intake_limit_holds_the_card_and_records_an_idea_without_rediagnosing(self):
        heal.wjson(heal.BACKLOG, {'tasks': [{'id': f'q{i}', 'title': f'x{i}', 'status': 'todo', 'priority': 'P2', 'source': 'heal',
                                              'added': 1500 + i} for i in range(2)]})
        d = heal.load()
        inc = self._incident(d)
        heal.process(d, now=2000)
        self.assertEqual((inc['status'], len(self._cards())), ('open', 2))     # heal already opened 2 P2 cards today: not in the work list
        self.assertTrue(inc['held_card'])
        self.assertIn('card-held', [h['event'] for h in inc['history']])
        self.assertTrue(os.path.exists(os.path.expanduser(_util.PATH_DEFAULTS['STATE'] + '/ideas.jsonl')))
        n = len(self.calls)
        heal.process(d, now=2000 + 3600)                                         # half an hour later: the diagnosis is fresh, no quota is spent
        self.assertEqual(len(self.calls), n)

    def test_scheduler_failure_to_read_never_blocks_a_card(self):
        with mock.patch.dict('sys.modules', {'scheduler': None}):
            self.assertTrue(heal._admit({'source': 'heal', 'priority': 'P2'}, [])['admit'])

    def test_finished_card_marks_the_incident_fixed_or_verifying(self):
        d = heal.load()
        inc = self._incident(d)
        work = heal.observe(d, 'jobs', 'agent-stops', 'Jobs stop early', 'rows', now=1000)
        work['triage'] = 'real'
        heal.process(d, now=2000)
        heal.process(d, now=2100)
        self.assertEqual({i['status'] for i in (inc, work)}, {'queued_for_system'})
        data = heal.rjson(heal.BACKLOG)
        for t in data['tasks']:
            t['status'] = 'done'
            t['summary'] = 'scheduler: live at v1'
        heal.wjson(heal.BACKLOG, data)
        heal.card_progress(d, now=3000)
        self.assertEqual((inc['status'], work['status']), ('fixed', 'verifying'))
        self.assertEqual(work['fix']['deployed_at'], 3000)                      # verified_fixed needs a later job past the old point of failure

    def test_cancelled_or_superseded_card_marks_incident_ignored_not_fixed_or_reopened(self):
        for closed_as, extra in (('cancelled', {}),
                                 ('superseded', {'closed_into': 'abcd1234'}),
                                 ('cancelled', {'last_run': {'ok': False, 'summary': 'failed earlier'}})):
            with self.subTest(closed_as=closed_as, extra=extra):
                heal.wjson(heal.BACKLOG, {'tasks': []})
                d = heal.load()
                inc = self._incident(d)
                work = heal.observe(d, 'jobs', 'agent-stops', 'Jobs stop early', 'rows', now=1000)
                work['triage'] = 'real'
                heal.process(d, now=2000)
                heal.process(d, now=2100)
                self.assertEqual({i['status'] for i in (inc, work)}, {'queued_for_system'})
                data = heal.rjson(heal.BACKLOG)
                for t in data['tasks']:
                    t.update(status='done', closed_as=closed_as, closed_reason='not wanted', **extra)
                heal.wjson(heal.BACKLOG, data)
                heal.card_progress(d, now=3000)
                self.assertEqual((inc['status'], work['status']), ('ignored', 'ignored'))
                self.assertNotIn('fixed_at', inc)
                self.assertNotIn('fix', work)
                heal.process(d, now=6000)                                       # not reopened, and no new repair card
                self.assertEqual((inc['status'], work['status']), ('ignored', 'ignored'))
                self.assertEqual(len(heal.rjson(heal.BACKLOG)['tasks']), 2)

    def test_paused_or_failed_card_sends_the_incident_back_to_open_and_a_new_card_opens(self):
        for patch in ({'status': 'paused', 'paused_reason': 'second review still REJECT'},
                      {'status': 'done', 'last_run': {'ok': False, 'summary': 'check still failing'}}):
            d = heal.load()
            inc = self._incident(d)
            heal.process(d, now=2000)
            data = heal.rjson(heal.BACKLOG)
            data['tasks'][0].update(patch)
            heal.wjson(heal.BACKLOG, data)
            heal.card_progress(d, now=3000)
            self.assertEqual(inc['status'], 'open')
            self.assertIn('attempt-failed', [h['event'] for h in inc['history']])
            self.assertEqual(heal.open_fix_card(inc, {'files': ['x.py']}, now=9000), 'opened')    # a stopped card does not count: open a new one
            self.assertEqual(len(heal.rjson(heal.BACKLOG)['tasks']), 2)
            heal.wjson(heal.BACKLOG, {'tasks': []})

    def test_owner_pause_keeps_the_same_p1_card_after_retry_delay(self):
        import quest_requests
        d = heal.load()
        inc = self._incident(d, kind='check', key='check:disk')
        heal.process(d, now=2000)
        card, = self._cards()
        move = quest_requests._Move({'quests': [{'id': card['id'], 'state': 'queued'}]}, {}, {card['id']: card}, set(), 2100, heal.BACKLOG)
        self.assertTrue(move.pause({'quest': card['id']})[0])
        heal.process(d, now=2200)
        heal.process(d, now=5000)
        self.assertEqual([(t['id'], t['status']) for t in self._cards()], [(card['id'], 'paused')])
        self.assertEqual(len(self.calls), 1)

    def test_deleted_card_sends_the_incident_back_to_open(self):
        d = heal.load()
        inc = self._incident(d)
        heal.process(d, now=2000)
        heal.wjson(heal.BACKLOG, {'tasks': []})
        heal.card_progress(d, now=3000)
        self.assertEqual(inc['status'], 'open')

    def test_legacy_fixing_incident_returns_to_open_and_nothing_merges(self):
        d = heal.load()
        inc = self._incident(d)
        inc.update(status='fixing', stage='merge')
        heal.process(d, now=2000, diagnose_only=True)
        self.assertEqual(inc['status'], 'open')
        self.assertFalse(any(hasattr(heal, n) for n in ('repair', 'merge_and_deploy', 'deploy', 'merge', 'run_tests', 'revert_merge')))

    def test_forbidden_fix_in_diagnosis_opens_no_card(self):
        self.fix_path = 'orchestration/policy.json'
        d = heal.load()
        inc = self._incident(d)
        heal.process(d, now=2000)
        self.assertEqual(inc['status'], 'handed_to_arthur')
        self.assertEqual(self._cards()[0]['owner'], 'arthur')
        self.assertNotIn('contract', self._cards()[0])

    def test_forbidden_diagnosis_goes_to_backlog_without_repair(self):
        self.fix_path = 'skills/vault/vault'
        d = heal.load()
        inc = self._incident(d)
        heal.process(d, now=2000)
        self.assertEqual(inc['status'], 'handed_to_arthur')
        self.assertEqual([c[1] for c in self.calls], ['read'])
        task = next(t for t in heal.rjson(heal.BACKLOG)['tasks'] if t['id'] == inc['backlog_task'])
        self.assertEqual(task['owner'], 'arthur')
        self.assertEqual(task['needs_arthur']['category'], 'access')
        self.assertIn('permissions', task['needs_arthur']['because'])
        self.assertNotIn('decision', task)

    def test_fix_size_or_missing_files_creates_a_system_write_task(self):
        for files in ([], ['hub-web/app.py']):
            with self.subTest(files=files):
                dg = {'files': files, 'est_lines': heal.LIMIT_LINES + 1}
                needs, why = heal.repair_blockers(dg)
                inc = {'id': 'size-' + str(len(files)), 'title': 'Check failing: Backup'}
                heal.hand_to_arthur(inc, why, needs, dg, now=2000)
                task = next(t for t in heal.rjson(heal.BACKLOG)['tasks'] if t['id'] == inc['backlog_task'])
                self.assertEqual(inc['status'], 'queued_for_system')
                self.assertEqual((task['owner'], task['kind']), ('system', 'write'))
                self.assertTrue(task['decision_queued'])
                self.assertNotIn('decision', task)

    def test_one_incident_per_run(self):
        d = heal.load()
        inc = self._incident(d)
        other = heal.observe(d, 'traceback', 'KeyError@hub-web/app.py:g', 'KeyError', 'x', now=1500)
        other['triage'] = 'real'
        heal.process(d, now=2000)
        self.assertEqual(sorted([inc['status'], other['status']]), ['open', 'queued_for_system'])
        self.assertEqual(len(self._cards()), 1)

    def test_no_quota_records_only(self):
        d = heal.load()
        inc = self._incident(d)
        with mock.patch.object(heal, 'spare_agents', lambda exclude=(): []):
            heal.process(d, now=2000)
        self.assertEqual(self.calls, [])
        self.assertEqual(inc['status'], 'open')
        self.assertIn('no-quota', [h['event'] for h in inc['history']])

    def test_diagnose_only(self):
        d = heal.load()
        inc = self._incident(d)
        heal.process(d, now=2000, diagnose_only=True)
        self.assertEqual([c[1] for c in self.calls], ['read'])
        self.assertEqual(inc['diagnosis']['cause'], 'division by zero in f')


class ParseAnswer(unittest.TestCase):
    def test_variants(self):
        self.assertEqual(heal.parse_answer('x ```json\n{"a": 1}\n``` y ```json\n{"a": 2}\n```'), {'a': 2})
        self.assertEqual(heal.parse_answer('text {"a": {"b": 1}} end'), {'a': {'b': 1}})
        self.assertIsNone(heal.parse_answer('no json here'))


class DeployDecision(unittest.TestCase):
    def test_decide(self):
        D = deploy_guard.decide
        self.assertTrue(D(False, [], {})[0])
        self.assertFalse(D(True, [], {'site': (True, ''), 'pages': (True, '')})[0])
        self.assertTrue(D(True, [], {'pages': (False, '/talk 500')})[0])                 # a regression
        self.assertFalse(D(True, ['pages'], {'pages': (False, '/talk 500')})[0])         # already broken before
        self.assertTrue(D(True, ['pages'], {'js': (False, 'parse error')}, last_failing=[])[0])
        self.assertFalse(D(True, [], {'js': (False, 'parse error')}, last_failing=['js'])[0])   # file checks: compare with the last good deploy


class DeployRollback(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = f'{self.tmp}/repo'
        os.makedirs(f'{self.repo}/hub-web')
        sh(self.tmp, 'git', 'init', '-q', '-b', 'main', self.repo)
        self.w('hub-web/server.py', 'v1\n')
        self.w('notes.md', 'n1\n')
        self.commit('init')
        for k, v in (('REPO', self.repo), ('LAST_GOOD', f'{self.tmp}/last-good'), ('STATE', f'{self.tmp}/state')):
            p = mock.patch.object(deploy_guard, k, v)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, GIT_ENV)
        p.start()
        self.addCleanup(p.stop)

    def w(self, path, text):
        os.makedirs(os.path.dirname(f'{self.repo}/{path}'), exist_ok=True)
        open(f'{self.repo}/{path}', 'w').write(text)

    def commit(self, msg):
        sh(self.repo, 'git', 'add', '-A')
        sh(self.repo, 'git', 'commit', '-qm', msg)
        return sh(self.repo, 'git', 'rev-parse', 'HEAD')

    def read(self, path):
        return open(f'{self.repo}/{path}').read()

    def test_no_record_no_rollback(self):
        self.assertFalse(deploy_guard.rollback()[0])

    def test_revert_merge_keeps_history(self):
        good = sh(self.repo, 'git', 'rev-parse', 'HEAD')
        deploy_guard.write_last(good, [])
        sh(self.repo, 'git', 'checkout', '-qb', 'avalon/wt-1')
        self.w('hub-web/server.py', 'v2 broken\n')
        self.commit('fix')
        sh(self.repo, 'git', 'checkout', '-q', 'main')
        self.w('notes.md', 'n2\n')
        self.commit('unrelated notes')
        sh(self.repo, 'git', 'merge', '--no-ff', '--no-edit', '-q', 'avalon/wt-1')
        n_before = int(sh(self.repo, 'git', 'rev-list', '--count', 'HEAD'))
        did, notes = deploy_guard.rollback()
        self.assertTrue(did, notes)
        self.assertEqual(self.read('hub-web/server.py'), 'v1\n')
        self.assertEqual(self.read('notes.md'), 'n2\n')                 # a commit that touches no deployed path is not reverted
        self.assertEqual(int(sh(self.repo, 'git', 'rev-list', '--count', 'HEAD')), n_before + 1)   # adds one revert commit; no reset
        self.assertIn('Revert', sh(self.repo, 'git', 'log', '-1', '--format=%s'))

    def test_uncommitted_changes_are_stashed(self):
        deploy_guard.write_last(sh(self.repo, 'git', 'rev-parse', 'HEAD'), [])
        self.w('hub-web/server.py', 'dirty\n')
        did, notes = deploy_guard.rollback()
        self.assertTrue(did)
        self.assertEqual(self.read('hub-web/server.py'), 'v1\n')
        self.assertIn('avalon deploy rollback', sh(self.repo, 'git', 'stash', 'list'))
        self.assertTrue(any('.patch' in n for n in notes))

    def test_conflicting_revert_falls_back_to_restore(self):
        good = sh(self.repo, 'git', 'rev-parse', 'HEAD')
        deploy_guard.write_last(good, [])
        self.w('hub-web/server.py', 'v2\n')
        self.commit('a')
        self.w('hub-web/server.py', 'v3\n')
        self.w('hub-web/new.py', 'x\n')
        self.commit('b')
        # Force a revert conflict: let plan_reverts return the oldest commit first.
        orig = deploy_guard.plan_reverts
        with mock.patch.object(deploy_guard, 'plan_reverts', lambda l, h, p=deploy_guard.DEPLOY_PATHS: list(reversed(orig(l, h, p)))):
            did, notes = deploy_guard.rollback()
        self.assertTrue(did, notes)
        self.assertEqual(self.read('hub-web/server.py'), 'v1\n')
        self.assertFalse(os.path.exists(f'{self.repo}/hub-web/new.py'))
        self.assertFalse(os.path.exists(f'{self.repo}/.git/REVERT_HEAD'))

    def test_record_roundtrip(self):
        deploy_guard.write_last('abc', ['js'], now=5)
        self.assertEqual(deploy_guard.read_last(), {'commit': 'abc', 'ts': 5, 'failing': ['js']})


if __name__ == '__main__':
    unittest.main()


class TestCloseResolvedCards(unittest.TestCase):
    """When an incident clears by itself, the card that handed it to the owner closes too."""
    def test_only_heal_cards_of_closed_incidents(self):
        d = tempfile.mkdtemp(prefix='avalon_heal_bl_')
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, 'tasks.json')
        tasks = [{'id': 'a', 'source': 'heal', 'incident': 'i1', 'status': 'todo', 'blocked_on': 'x'},
                 {'id': 'b', 'source': 'heal', 'incident': 'i2', 'status': 'todo'},
                 {'id': 'c', 'source': 'arthur', 'incident': 'i1', 'status': 'todo'},
                 {'id': 'e', 'source': 'heal', 'incident': 'gone', 'status': 'todo'},
                 {'id': 'f', 'source': 'heal', 'incident': 'i1', 'status': 'todo', 'running': True}]
        json.dump({'tasks': tasks}, open(p, 'w'))
        inc = {'items': {'i1': {'status': 'resolved'}, 'i2': {'status': 'handed_to_arthur'}}}
        self.assertEqual(sorted(heal.backlog_close_resolved(inc, p)), ['a', 'e'])
        got = {t['id']: t for t in json.load(open(p))['tasks']}
        self.assertEqual(got['a']['status'], 'done')
        self.assertIsNone(got['a']['blocked_on'])
        self.assertEqual((got['b']['status'], got['c']['status'], got['f']['status']), ('todo', 'todo', 'todo'))
        self.assertEqual(heal.backlog_close_resolved(inc, p), [])
