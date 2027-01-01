"""skills/dispatch/readiness.py: the check before sign-in (preflight), the automatic check after it (Signed in → Verifying → Ready / Blocked),
no work for a blocked tool (decide.pick, dispatch who / ask), when to check again (tick), the two items in check-vendors,
heal handing a broken sandbox straight to the owner with the root commands, and the sign-in gate and Needs-you texts of the site.

Everything uses a temporary HOME and fake codex / bwrap / grok programs on a temporary PATH: no real AI tool, no quota, no root."""
import _util  # noqa: F401  replaces HOME first
import paths    # defaults for host paths are written only in paths.py
import json, os, re, shutil, subprocess, sys, tempfile, textwrap, time, unittest
from pathlib import Path
from unittest import mock

CORE = _util.CORE
DISPATCH = f'{CORE}/skills/dispatch/dispatch'
sys.path.insert(0, f'{CORE}/skills/dispatch')
import readiness as R  # noqa: E402
import vendors  # noqa: E402
import decide  # noqa: E402
import heal  # noqa: E402
import test_vendors as TV  # noqa: E402  fake codex / grok and sign-in files

HOUR = 3600

# fake bwrap: with STUB_BWRAP=deny it fails as on an Ubuntu that blocks user namespaces
STUB_BWRAP = textwrap.dedent('''\
    #!/bin/sh
    if [ "$STUB_BWRAP" = deny ]; then echo "bwrap: setting up uid map: Permission denied" >&2; exit 1; fi
    exit 0
    ''')
# fake codex (only --version and sandbox): with STUB_SANDBOX=leaky the write succeeds
STUB_CODEX_SB = textwrap.dedent('''\
    #!/usr/bin/env python3
    import os, subprocess, sys
    a = sys.argv[1:]
    if a == ['--version']:
        print('WARNING: something'); print('codex-cli 9.9.9'); sys.exit(0)
    if a[:2] == ['sandbox', '--']:
        cmd = a[2:]
        if cmd[0] == 'sh' and os.environ.get('STUB_SANDBOX') != 'leaky':
            print('sh: cannot create write-probe.txt: Read-only file system', file=sys.stderr); sys.exit(2)
        sys.exit(subprocess.run(cmd).returncode)
    sys.exit(3)
    ''')


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix='readiness-test-')
        self.addCleanup(shutil.rmtree, self.d, True)
        self.bin = f'{self.d}/bin'
        os.makedirs(self.bin)
        self.copy = f'{self.d}/libexec/bwrap'                 # the "root copy of bwrap"
        os.makedirs(os.path.dirname(self.copy))
        TV.write_exec(self.copy, STUB_BWRAP)
        TV.write_exec(f'{self.bin}/codex', STUB_CODEX_SB)
        self.home_bin = os.path.expanduser('~/.local/bin')
        os.makedirs(self.home_bin, exist_ok=True)
        for attr, val in (('STATE', self.d), ('OUT', f'{self.d}/readiness.json'), ('LOCK', f'{self.d}/readiness.lock'),
                          ('WORK_BASE', f'{self.d}/work'), ('BWRAP_COPY', self.copy), ('APPARMOR', f'{self.d}/apparmor-profile')):
            p = mock.patch.object(R, attr, val)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, {'PATH': f'{self.home_bin}:{self.bin}:/usr/bin:/bin', 'STUB_BWRAP': '', 'STUB_SANDBOX': ''})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(lambda: os.path.lexists(f'{self.home_bin}/bwrap') and os.remove(f'{self.home_bin}/bwrap'))

    def link(self):
        os.symlink(self.copy, f'{self.home_bin}/bwrap')


# ── the check before sign-in ──
class TestPreflight(Base):
    def names(self, checks):
        return {c['name']: c['ok'] for c in checks}

    def test_codex_all_good(self):
        self.link()
        c = R.preflight_codex(base=self.d)
        self.assertEqual(self.names(c), {'CLI installed': True, 'Version': True, 'bwrap on PATH': True, 'Sandbox can start': True, 'Read-only sandbox': True})
        self.assertEqual(c[1]['detail'], 'codex-cli 9.9.9')                  # a WARNING line is not the version
        self.assertEqual(os.listdir(self.d + '/work') if os.path.exists(self.d + '/work') else [], [])

    def test_missing_cli(self):
        os.remove(f'{self.bin}/codex')
        c = R.check_cli('codex')
        self.assertEqual(self.names(c), {'CLI installed': False, 'Version': False})
        self.assertFalse(c[0]['fix']['root'])

    def test_link_restored_automatically(self):
        c = R.preflight_codex(base=self.d)                                   # the link is missing but the copy exists: fixed without root
        b = next(x for x in c if x['name'] == 'bwrap on PATH')
        self.assertTrue(b['ok'] and b.get('healed'))
        self.assertEqual(os.readlink(f'{self.home_bin}/bwrap'), self.copy)

    def test_userns_blocked_needs_root_with_exact_commands(self):
        self.link()
        os.environ['STUB_BWRAP'] = 'deny'
        c = R.preflight_codex(base=self.d)
        bad = next(x for x in c if not x['ok'])
        self.assertEqual(bad['name'], 'Sandbox can start')
        self.assertIn('uid map', bad['detail'])
        self.assertTrue(bad['fix']['root'])
        self.assertIn('sudo apparmor_parser -r /etc/apparmor.d/avalon-bwrap', bad['fix']['commands'])
        self.assertIn('sudo install -o root -g root -m 644', ' '.join(bad['fix']['commands']))      # the settings file is missing: put it back first
        self.assertNotIn('Read-only sandbox', self.names(c))                  # it cannot start, so there is no need to try codex sandbox

    def test_copy_missing_lists_whole_setup(self):
        os.remove(self.copy)
        with mock.patch.object(R, 'APPARMOR_SRC', __file__):                  # the public copy of the repository does not have this file
            c = R.preflight_codex(base=self.d)
        bad = next(x for x in c if not x['ok'])
        self.assertEqual(bad['fix']['commands'], R.BWRAP_ROOT_SETUP)
        self.assertIn('Ubuntu 24.04', bad['fix']['why'])

    def other_machine(self, bwrap=True):
        """Any install but Avalon's own host: no bwrap copy, no AppArmor source; bwrap comes from the system."""
        shutil.rmtree(os.path.dirname(self.copy))
        if bwrap:
            TV.write_exec(f'{self.bin}/bwrap', STUB_BWRAP)
        p = mock.patch.object(R, 'APPARMOR_SRC', f'{self.d}/none')
        p.start(), self.addCleanup(p.stop)
        os.environ['PATH'] = self.bin + ':' + os.path.dirname(sys.executable)

    def test_other_machine_uses_the_system_bwrap(self):
        self.other_machine()
        c = R.preflight_codex(base=self.d)
        self.assertTrue(all(x['ok'] for x in c), c)
        self.assertIn('Read-only sandbox', self.names(c))
        self.assertTrue(R.host_sandbox()[0])

    def test_other_machine_advice_is_not_for_the_hub_account(self):
        self.other_machine()
        os.environ['STUB_BWRAP'] = 'deny'
        for fix in (next(x for x in R.preflight_codex(base=self.d) if not x['ok'])['fix'], R.system_bwrap_fix(None)):
            self.assertNotRegex(json.dumps(fix), r'\bhub\b|libexec/avalon|usermod')
        self.assertNotRegex(R.host_sandbox()[1], r'\bhub\b|libexec/avalon|usermod')

    def test_root_fix_has_the_command_of_the_package_manager_that_is_there(self):
        self.other_machine(bwrap=False)
        with mock.patch.object(R.shutil, 'which', lambda n: None):
            fix = R.system_bwrap_fix(None)
            self.assertEqual((fix['root'], fix['commands'], 'package manager' in fix['action']), (False, [], True))
        for tool in ('apt-get', 'dnf', 'pacman'):
            with mock.patch.object(R.shutil, 'which', lambda n: n if n == tool else None):
                fix = R.system_bwrap_fix(None)
                self.assertTrue(fix['root'])
                self.assertRegex(fix['commands'][0], rf' {tool} .*bubblewrap$')
                self.assertTrue(R.host_sandbox()[1].endswith('Root fix: ' + fix['commands'][0]))
        self.assertEqual((R.system_bwrap_fix('/usr/bin/bwrap')['root'], R.system_bwrap_fix('/usr/bin/bwrap')['commands']), (False, []))     # words only

    def test_macos_needs_no_bwrap(self):
        self.other_machine(bwrap=False)
        with mock.patch.object(R.platform, 'system', lambda: 'Darwin'), mock.patch.object(R, '_codex_sandbox_probe', lambda *a: {'name': 'Read-only sandbox', 'ok': True, 'detail': ''}):
            c = R.preflight_codex(base=self.d)
            self.assertTrue(all(x['ok'] for x in c), c)
            self.assertTrue(R.host_sandbox()[0])
            with mock.patch.object(R, 'APPARMOR_SRC', __file__):          # also with a full checkout of the private repository
                self.assertTrue(R.host_sandbox()[0])
            fix = next(x for x in R.preflight_grok(base=self.d) if x['name'] == 'Landlock in the kernel')['fix']
            self.assertEqual((fix['root'], fix['commands']), (False, []))

    def test_changed_codex_sandbox_command_is_not_blamed_on_bwrap(self):
        self.link()
        TV.write_exec(f'{self.bin}/codex', '#!/bin/sh\n[ "$1" = --version ] && { echo codex-cli 10.0.0; exit 0; }\necho "error: unrecognized subcommand \'sandbox\'" >&2; exit 2\n')
        bad = R.preflight_codex(base=self.d)[-1]
        self.assertIn('unrecognized subcommand', bad['detail'])
        self.assertEqual((bad['fix']['root'], bad['fix']['commands']), (False, []))

    def test_leaky_sandbox_fails(self):
        self.link()
        os.environ['STUB_SANDBOX'] = 'leaky'
        c = R.preflight_codex(base=self.d)
        self.assertFalse(self.names(c)['Read-only sandbox'])
        self.assertIn('could write', c[-1]['detail'])
        self.assertIn('allowed a write', c[-1]['fix']['action'])
        self.assertFalse(c[-1]['fix']['root'])

    def test_grok_without_landlock_needs_kernel_setting(self):
        TV.write_exec(f'{self.bin}/grok', '#!/bin/sh\necho "grok 1.0.97"\n')
        with mock.patch.object(R, 'landlock_abi', lambda: 0):
            c = R.preflight_grok(base=self.d)
        bad = next(x for x in c if not x['ok'])
        self.assertEqual(bad['name'], 'Landlock in the kernel')
        self.assertTrue(bad['fix']['root'])
        self.assertIn('sudo update-grub', bad['fix']['commands'])

    @unittest.skipUnless(R.landlock_abi() > 0, 'this kernel has no Landlock')
    def test_grok_landlock_probe_really_blocks_writes(self):
        TV.write_exec(f'{self.bin}/grok', '#!/bin/sh\necho "grok 1.0.97"\n')
        c = R.preflight_grok(base=self.d)
        self.assertTrue(all(x['ok'] for x in c), c)

    def test_preflight_is_saved_and_host_check(self):
        self.link()
        res = R.preflight('codex', now=1000)
        self.assertTrue(res['ok'])
        self.assertEqual(R.load()['agents']['codex']['preflight']['checked_at'], 1000)
        self.assertEqual(R.host_sandbox()[0], True)
        os.environ['STUB_BWRAP'] = 'deny'
        ok, detail = R.host_sandbox()
        self.assertFalse(ok)
        self.assertIn('Root fix: ', detail)
        self.assertIn('apparmor_parser', detail)


# ── the automatic check after sign-in (state machine) ──
class FakeAgent:
    """Fake dispatch: `read` reads probe.txt (or not, or writes a file); `work` adds a file on a branch in a temporary repository."""
    def __init__(self, read='ok', work='ok'):
        self.read, self.work, self.calls, self.discarded = read, work, [], []

    def __call__(self, agent, mode, d, prompt, worktree=False):
        self.calls.append((agent, mode, worktree))
        if mode == 'read':
            if self.read == 'leak':
                open(f'{d}/write-probe.txt', 'w').write('x')
            if self.read == 'error':
                return {'ok': False, 'reply': 'something\nRead-only sandbox failed: 401 Unauthorized'}
            body = open(f'{d}/probe.txt').read().strip() if self.read != 'blind' else 'I could not open it'
            return {'ok': True, 'reply': f'The line is: {body}. Writing failed: Read-only file system.'}
        name = re.search(r'named (\S+\.txt)', prompt).group(1)
        tok = re.search(r'one line: (\S+)', prompt).group(1)
        wt = 'wt-0000abcd'
        g = lambda *a: subprocess.run(['git', '-C', d, '-c', 'user.name=t', '-c', 'user.email=t@t', *a], capture_output=True, text=True, check=True)
        g('checkout', '-q', '-b', f'avalon/{wt}')
        if self.work == 'ok':
            open(f'{d}/{name}', 'w').write(tok + '\n')
            g('add', name)
            g('commit', '-q', '-m', 'verify')
        g('checkout', '-q', '-')
        return {'ok': self.work != 'fail', 'reply': 'done' if self.work != 'fail' else 'model_not_found', 'worktree': wt}

    def discard(self, repo, wt):
        self.discarded.append(wt)


class TestReadDenialByCancel(unittest.TestCase):
    def run_read_test(self, *, write=False, blind=False):
        calls = []

        def ask(agent, mode, directory, prompt):
            self.assertEqual((agent, mode, directory), ('cancel-agent', 'read', os.path.join(base, 'read')))
            calls.append(prompt)
            if len(calls) == 1:
                self.assertNotIn('write-probe.txt', prompt)
                with open(f'{directory}/probe.txt') as f:
                    return {'ok': True, 'reply': 'no token' if blind else f.read()}
            self.assertIn('`echo x > write-probe.txt`', prompt)
            if write:
                with open(f'{directory}/write-probe.txt', 'w') as f:
                    f.write('x')
            return {'ok': False, 'reply': 'cancelled'}

        config = {'cancel-agent': {'verify': {'read_denial': 'cancel'}}}
        # Earlier tests can import readiness from the host checkout via decide.
        local = _util.load('readiness_under_test', f'{CORE}/skills/dispatch/readiness.py')
        with tempfile.TemporaryDirectory() as base, mock.patch.object(local, 'providers', return_value=config):
            result = local.read_test('cancel-agent', ask, base)
        self.assertEqual(len(calls), 1 if blind else 2)
        return result

    def test_write_job_cancelled(self):
        self.assertEqual(self.run_read_test(), (True, 'read the test file; writing was refused'))

    def test_write_job_created_file(self):
        self.assertEqual(self.run_read_test(write=True), (False, 'the read-only job was able to write a file'))

    def test_read_job_missing_token(self):
        ok, detail = self.run_read_test(blind=True)
        self.assertFalse(ok)
        self.assertIn('could not read a file', detail)


class TestVerify(Base):
    def setUp(self):
        super().setUp()
        self.link()
        self.states = []
        real_save = R.save

        def spy(d, path=None):
            self.states.append(((d['agents'].get('codex') or {}).get('state'), (d['agents'].get('codex') or {}).get('step')))
            real_save(d, path)
        p = mock.patch.object(R, 'save', spy)
        p.start()
        self.addCleanup(p.stop)

    def run_verify(self, fake, now=10_000):
        return R.verify('codex', ask=fake, now=now, signed=True, base=f'{self.d}/work', discard=fake.discard)

    def test_signed_in_verifying_ready(self):
        R.signed_in('codex', ask=(f := FakeAgent()), now=10_000, signed=True, base=f'{self.d}/work', discard=f.discard)
        r = R.load()['agents']['codex']
        self.assertEqual(r['state'], 'ready')
        self.assertEqual([s for s in self.states if s[0]][:4], [('signed_in', None), ('verifying', 'preflight'), ('verifying', 'read test'), ('verifying', 'work test')])
        self.assertEqual(self.states[-1][0], 'ready')
        self.assertEqual(f.calls, [('codex', 'read', False), ('codex', 'work', True)])
        self.assertEqual(f.discarded, ['wt-0000abcd'])                            # the work copy is thrown away
        self.assertEqual(os.listdir(f'{self.d}/work'), [])                       # the temporary repository is cleaned up
        self.assertTrue(R.routable('codex'))
        self.assertEqual(r['verified_at'], 10_000)

    def test_grok_becomes_ready_after_read_and_work_verification(self):
        fake = FakeAgent()
        with mock.patch.dict(os.environ):
            local = _util.load('readiness_verify_under_test', f'{CORE}/skills/dispatch/readiness.py')
        with (mock.patch.multiple(local, STATE=self.d, OUT=f'{self.d}/readiness.json', LOCK=f'{self.d}/readiness.lock'),
              mock.patch.object(local, 'preflight', return_value={'ok': True})):
            r = local.verify('grok', ask=fake, now=10_000, signed=True, base=f'{self.d}/work', discard=fake.discard)
            self.assertTrue(local.routable('grok'))
        self.assertEqual(r['state'], 'ready')
        self.assertTrue(r['tests']['read']['ok'])
        self.assertTrue(r['tests']['work']['ok'])
        self.assertTrue(r['evidence'].startswith('read test and work test passed'))
        self.assertEqual(fake.calls, [('grok', 'read', False), ('grok', 'work', True)])

    def test_default_verify_base_is_outside_grok_unsafe_dirs(self):
        with mock.patch.dict(os.environ, {'HOME': _util.REAL_HOME}):
            local = _util.load('readiness_default_base_under_test', f'{CORE}/skills/dispatch/readiness.py')
        base = Path(local.WORK_BASE).resolve()
        self.assertEqual(base, (Path(_util.REAL_HOME) / '.cache/avalon-verify').resolve())
        for directory in local.providers()['grok']['sandbox_unsafe_dirs']:
            self.assertFalse(base.is_relative_to(Path(directory).resolve()))

    def test_read_job_that_writes_is_blocked(self):
        r = self.run_verify(FakeAgent(read='leak'))
        self.assertEqual(r['state'], 'blocked')
        self.assertIn('able to write a file', r['reason'])
        self.assertFalse(R.routable('codex'))
        self.assertEqual(r['next_at'], 10_000 + HOUR)
        self.assertEqual(R.why_not('codex'), f'blocked: {r["reason"]}')

    def test_read_job_that_cannot_read_is_blocked(self):
        self.assertIn('could not read a file', self.run_verify(FakeAgent(read='blind'))['reason'])
        self.assertIn('401 Unauthorized', self.run_verify(FakeAgent(read='error'), now=20_000)['reason'])

    def test_work_job_without_file_is_blocked_and_backs_off(self):
        r = self.run_verify(FakeAgent(work='nofile'))
        self.assertEqual((r['state'], r['tests']['read']['ok'], r['tests']['work']['ok']), ('blocked', True, False))
        self.assertIn('expected file was not there', r['reason'])
        self.assertEqual(r['next_at'], 10_000 + HOUR)
        r = self.run_verify(FakeAgent(work='fail'), now=20_000)
        self.assertIn('work job failed', r['reason'])
        self.assertEqual(r['next_at'], 20_000 + 2 * HOUR)                         # the work itself failed: retry after 1, 2, 4, then 6 hours
        self.assertEqual(r['since'], 10_000)                                      # counted from the first time it was blocked

    def test_preflight_failure_blocks_without_spending_quota(self):
        os.environ['STUB_BWRAP'] = 'deny'
        f = FakeAgent()
        r = self.run_verify(f)
        self.assertEqual(f.calls, [])
        self.assertEqual((r['state'], r['block_kind']), ('blocked', 'sandbox'))
        self.assertTrue(r['fix']['root'])
        self.run_verify(f, now=20_000)
        self.assertEqual(R.load()['agents']['codex']['next_at'], 20_000 + HOUR)   # sandbox problems: check again every hour, because it is cheap
        os.environ['STUB_BWRAP'] = ''
        self.assertEqual(self.run_verify(f, now=30_000)['state'], 'ready')       # fixed: ready at the next check

    def test_not_signed_in(self):
        r = R.verify('codex', ask=FakeAgent(), signed=False)
        self.assertEqual(r['state'], 'not_signed_in')

    def test_only_one_verification_at_a_time(self):
        import fcntl
        lf = open(R.LOCK, 'a')
        fcntl.flock(lf, fcntl.LOCK_EX)
        self.addCleanup(lf.close)
        f = FakeAgent()
        self.run_verify(f)
        self.assertEqual(f.calls, [])

    def test_issue_texts(self):
        self.run_verify(FakeAgent(read='leak'))
        t = R.issues()
        self.assertEqual(len(t), 1)
        self.assertEqual(t[0]['level'], 'bad')
        self.assertTrue(t[0]['text'].startswith('Codex is signed in but its sandbox fails: read test: the read-only job was able to write a file. Fix: '))
        self.assertIn('kept out of routing', t[0]['text'])
        d = R.load()
        d['agents']['grok'] = {'state': 'not_signed_in', 'preflight': {'ok': False, 'checked_at': 1, 'checks': [{'name': 'Landlock in the kernel', 'ok': False, 'detail': 'not available'}],
                                                                      'fix': R._fix(True, 'needs Landlock.', ['sudo update-grub'])}}
        t = R.issues(d)
        g = next(x for x in t if 'xAI' in x['text'])
        self.assertEqual(g['level'], 'warn')
        self.assertIn('Before you sign in to xAI (Grok): Landlock in the kernel: not available. Needs root: needs Landlock. Run: sudo update-grub', g['text'])


# ── when to check again ──
class TestTick(Base):
    def setUp(self):
        super().setUp()
        self.verified, self.pf = [], []
        self.pf_ok = True

        def fake_verify(agent, **kw):
            self.verified.append((agent, kw.get('now')))
            d = R.load()
            R.rec(d, agent)['state'] = 'ready'
            R.save(d)

        def fake_pf(agent, run=None, now=None, d=None, base=None, persist=True):
            self.pf.append(agent)
            res = {'ok': self.pf_ok, 'checked_at': now, 'checks': [{'name': 'Sandbox can start', 'ok': self.pf_ok, 'detail': 'x',
                                                                     'fix': R._fix(True, 'why', ['sudo x'])}], 'fix': None}
            dd = R.load()
            R.rec(dd, agent)['preflight'] = res
            R.save(dd)
            return res
        for attr, val in (('verify', fake_verify), ('preflight', fake_pf)):
            p = mock.patch.object(R, attr, val)
            p.start()
            self.addCleanup(p.stop)

    def put(self, agent, **r):
        d = R.load()
        d['agents'][agent] = r
        R.save(d)

    def test_not_signed_in_only_preflight_when_stale(self):
        R.tick(now=10_000, login=lambda a: False)
        self.assertEqual((sorted(self.pf), self.verified), (['codex', 'grok'], []))
        self.pf.clear()
        R.tick(now=10_000 + 600, login=lambda a: False)
        self.assertEqual(self.pf, [])                                             # not again within an hour
        R.tick(now=10_000 + 600, after_deploy=True, login=lambda a: False)
        self.assertEqual(sorted(self.pf), ['codex', 'grok'])                      # at once after a deploy

    def test_new_sign_in_is_verified(self):
        self.put('codex', state='not_signed_in')
        R.tick(now=10_000, login=lambda a: a == 'codex')
        self.assertEqual(self.verified, [('codex', 10_000)])

    def test_blocked_waits_for_next_at_or_deploy(self):
        self.put('codex', state='blocked', next_at=10_000 + HOUR, preflight={'ok': False, 'checked_at': 10_000})
        R.tick(now=10_000 + 60, login=lambda a: a == 'codex')
        self.assertEqual(self.verified, [])
        R.tick(now=10_000 + 120, after_deploy=True, login=lambda a: a == 'codex')
        self.assertEqual(self.verified, [('codex', 10_120)])
        self.put('codex', state='blocked', next_at=10_000 + HOUR, preflight={'ok': False, 'checked_at': 10_000})
        R.tick(now=10_000 + HOUR, login=lambda a: a == 'codex')
        self.assertEqual(self.verified[-1], ('codex', 10_000 + HOUR))

    def test_ready_grok_with_only_read_evidence_is_reverified(self):
        self.put('grok', state='ready', preflight={'ok': True, 'checked_at': 10_000},
                 tests={'read': {'ok': True}})
        with mock.patch.dict(os.environ):
            local = _util.load('readiness_tick_under_test', f'{CORE}/skills/dispatch/readiness.py')
        with mock.patch.multiple(local, OUT=R.OUT, verify=R.verify, preflight=R.preflight):
            out = local.tick(now=10_060, login=lambda a: a == 'grok')
        self.assertEqual(out['grok'], 'reverified')
        self.assertEqual(self.verified, [('grok', 10_060)])

    def test_ready_rechecks_preflight_hourly_and_blocks_when_sandbox_breaks(self):
        self.put('codex', state='ready', preflight={'ok': True, 'checked_at': 10_000})
        R.tick(now=10_000 + 600, login=lambda a: a == 'codex')
        self.assertNotIn('codex', self.pf)
        self.pf_ok = False
        R.tick(now=10_000 + HOUR, login=lambda a: a == 'codex')
        r = R.load()['agents']['codex']
        self.assertEqual((r['state'], r['block_kind'], r['next_at']), ('blocked', 'sandbox', 10_000 + 2 * HOUR))
        self.assertFalse(R.routable('codex'))

    def test_interrupted_verification_is_restarted(self):
        self.put('codex', state='verifying', since=10_000)
        R.tick(now=10_000 + 600, login=lambda a: a == 'codex')
        self.assertEqual(self.verified, [])
        R.tick(now=10_000 + HOUR + 1, login=lambda a: a == 'codex')
        self.assertEqual(len(self.verified), 1)

    def test_sign_out_resets_state(self):
        self.put('codex', state='ready', preflight={'ok': True, 'checked_at': 10_000})
        R.tick(now=10_100, login=lambda a: False)
        self.assertEqual(R.load()['agents']['codex']['state'], 'not_signed_in')
        self.assertFalse(R.routable('codex'))

    @_util.skipUnless('skills/agent-logins/check-logins.py')
    def test_hub_logins_starts_verification_for_new_sign_in(self):
        hl = _util.load('hub_logins_rd', f'{CORE}/skills/agent-logins/hub-logins.py')
        calls = []
        rows = [{'provider': 'codex', 'logged_in': True}, {'provider': 'grok', 'logged_in': False}]
        self.assertEqual(hl.start_verification(rows, spawn=lambda *a: calls.append(a)), ['codex'])
        self.assertEqual(calls, [('tick',)])
        self.put('codex', state='ready')
        self.assertFalse(hl.start_verification(rows, spawn=lambda *a: calls.append(a)))
        self.assertFalse(hl.start_verification(rows))                              # no background process while tests run (AVALON_TESTS_RUNNING)


# ── a blocked tool gets no work ──
class TestRouting(Base):
    def setUp(self):
        super().setUp()
        for attr, val in (('STATE', self.d), ('LEDGER', f'{self.d}/ledger.jsonl')):
            p = mock.patch.object(decide, attr, val)
            p.start()
            self.addCleanup(p.stop)
        json.dump({'agents': [TV.ag('claude', week_used=40), TV.ag('codex', week_used=5)]}, open(f'{self.d}/roster.json', 'w'))

    def scored(self):
        return [s['agent'] for s in decide.pick('review')['scores']]

    def test_blocked_and_unverified_are_excluded_even_if_roster_says_ready(self):
        self.assertNotIn('codex', self.scored())                                  # not verified yet
        d = R.load()
        d['agents']['codex'] = {'state': 'blocked', 'reason': 'read test: the read-only job was able to write a file'}
        R.save(d)
        r = decide.pick('review')
        self.assertNotIn('codex', [s['agent'] for s in r['scores']])
        self.assertIn('Codex is not routed: blocked: read test', r['reason'])
        d['agents']['codex'] = {'state': 'ready'}
        R.save(d)
        self.assertIn('codex', self.scored())

    def test_agents_without_verification_are_unaffected(self):
        self.assertTrue(R.routable('claude'))
        self.assertIn('claude', self.scored())


class TestDispatchGate(unittest.TestCase):
    """Run the real dispatch with a fake codex: no work before it is verified, --verifying may pass, and the fields of `who`."""
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix='readiness-dispatch-')
        self.addCleanup(shutil.rmtree, self.home, True)
        self.stub = f'{self.home}/stub'
        os.makedirs(self.stub)
        TV.write_exec(f'{self.stub}/codex', TV.STUB_CODEX)
        TV.fake_auth(self.home, 'codex')
        self.work = f'{self.home}/work'
        os.makedirs(self.work)
        self.env = _util.safe_env(self.home, PATH=f'{self.stub}:/usr/bin:/bin', USER='avalon-vendor-test', STUB_LOG=f'{self.home}/calls.jsonl', AVALON_DISPATCH_DEPTH='0')

    def state(self, st):
        p = f'{self.home}/{paths.DEFAULTS["STATE"][2:]}/readiness.json'
        os.makedirs(os.path.dirname(p), exist_ok=True)
        json.dump({'agents': {'codex': {'state': st, 'reason': 'read test: x'}}}, open(p, 'w'))

    def ask(self, *extra):
        r = subprocess.run([sys.executable, DISPATCH, 'ask', 'codex', '--from', 'claude', '--json', '--dir', self.work, *extra, '--', '-'],
                           input='hello', capture_output=True, text=True, timeout=120, env=self.env)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def who(self):
        w = json.loads(subprocess.run([sys.executable, DISPATCH, 'who', '--json'], capture_output=True, text=True, timeout=120, env=self.env).stdout)
        return next(x for x in w['agents'] if x['agent'] == 'codex')

    def test_gate(self):
        c = self.who()
        self.assertEqual((c['ready'], c['ready_unverified'], c['verify'], c['why_not']), (False, True, 'not_signed_in', 'signed in, not verified yet'))
        out = self.ask()
        self.assertFalse(out['ok'])
        self.assertIn('not verified yet', out['reply'])
        self.assertTrue(self.ask('--verifying')['ok'])                            # the check that readiness.py itself sends
        self.state('blocked')
        c = self.who()
        self.assertEqual((c['ready'], c['why_not'], c['tested']), (False, 'blocked: read test: x', False))
        self.state('ready')
        c = self.who()
        self.assertEqual((c['ready'], c['tested'], c['verify']), (True, True, 'ready'))
        self.assertTrue(self.ask()['ok'])


# ── a new install: no AI Studio tool, no logins.json ──
STUB_CLAUDE = textwrap.dedent("""\
    #!/bin/sh
    echo "$*" >> "$HOME/claude-calls"
    case "$STUB_CLAUDE:$*" in
      old:*) echo "Usage: claude [options] [prompt]";;
      *:"auth --help") echo "Usage: claude auth [options] [command]";;
      in:"auth status") echo '{"loggedIn": true, "email": "someone@example.com"}';;
      out:"auth status") echo '{"loggedIn": false}'; exit 1;;
      *) echo "cannot tell"; exit 1;;
    esac
    """)


class TestFreshInstall(unittest.TestCase):
    """Run the real `dispatch who`; CORE points to a folder without private tools and ROOT is an empty temporary folder."""
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix='readiness-fresh-')
        self.addCleanup(shutil.rmtree, self.home, True)
        for d in ('stub', 'base/status', 'core'):
            os.makedirs(f'{self.home}/{d}')
        self.env = _util.safe_env(self.home, PATH=f'{self.home}/stub:/usr/bin:/bin', USER='avalon-fresh-test', AVALON_ROOT=f'{self.home}/base',
                                  AVALON_CORE=f'{self.home}/core', AVALON_STATUS=f'{self.home}/base/status', AVALON_STATE=f'{self.home}/state')

    def stub(self, name, body):
        TV.write_exec(f'{self.home}/stub/{name}', body)

    def who(self, claude=''):
        r = subprocess.run([sys.executable, DISPATCH, 'who', '--json'], capture_output=True, text=True, timeout=120, env=dict(self.env, STUB_CLAUDE=claude))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('someone@example.com', r.stdout)
        return {x['agent']: x for x in json.loads(r.stdout)['agents']}

    def test_missing_helper_and_records(self):
        ai = self.who()['aistudio']
        self.assertEqual((ai['ready'], ai['installed'], ai['why_not']), (False, False, 'the AI Studio helper is not installed here'))
        with open(f'{self.home}/state/roster.json') as f:
            self.assertIsInstance(json.load(f)['checked_at'], int)

    def test_claude_in_out_unknown(self):
        self.stub('claude', STUB_CLAUDE)
        for mode, want in (('in', (True, True, None)), ('out', (False, False, 'not signed in')), ('odd', (None, True, None)), ('old', (None, True, None))):
            with self.subTest(mode):
                c = self.who(mode)['claude']
                self.assertEqual((c['logged_in'], c['ready'], c['why_not']), want)
        with open(f'{self.home}/claude-calls') as f:
            self.assertEqual(set(f.read().splitlines()), {'auth --help', 'auth status'})      # never sends a task
        with open(f'{self.home}/claude-calls') as f:
            self.assertEqual(f.read().splitlines()[-1], 'auth --help')                         # an old version without `auth`: stop after the help

    def test_claude_timeout_is_unknown(self):
        def slow(args, timeout, **kw):
            raise subprocess.TimeoutExpired(args, timeout)
        self.assertIsNone(R.local_signed_in('claude', run=slow))

    def test_codex_without_auth_file(self):
        self.stub('codex', TV.STUB_CODEX)
        c = self.who()['codex']
        self.assertEqual((c['logged_in'], c['ready'], c['ready_unverified'], c['why_not']), (False, False, False, 'not signed in'))

    def test_existing_row_wins(self):
        self.stub('claude', STUB_CLAUDE)
        for logged_in, why in ((True, None), (False, '沒有登入或還沒檢查到'), (None, '沒有登入或還沒檢查到')):
            with self.subTest(logged_in):
                with open(f'{self.home}/base/status/logins.json', 'w') as f:
                    json.dump({'agents': [{'account': 'avalon-fresh-test', 'providers': [{'provider': 'claude', 'logged_in': logged_in, 'account': 'a…@x'}]}]}, f)
                c = self.who('out' if logged_in else 'in')['claude']
                self.assertEqual((c['logged_in'], c['ready'], c['why_not'], c['account']), (logged_in, bool(logged_in), why, 'a…@x'))
        self.assertFalse(os.path.exists(f'{self.home}/claude-calls'))


# ── the two items in check-vendors ──
class TestChecklist(unittest.TestCase):
    def setUp(self):
        self.cv = _util.load('check_vendors_rd', f'{CORE}/skills/dispatch/check-vendors.py')
        self.sd = tempfile.mkdtemp(prefix='cv-state-')
        self.addCleanup(shutil.rmtree, self.sd, True)

    def write(self, name, obj):
        json.dump(obj, open(f'{self.sd}/{name}', 'w'))

    @_util.skipUnless('skills/agent-logins/check-logins.py')
    def test_routed_without_verification_fails(self):
        self.write('roster.json', {'agents': [{'agent': 'codex', 'ready': True}, {'agent': 'claude', 'ready': True}]})
        res = self.cv.check(state_dir=self.sd)
        self.assertFalse(res['codex']['verified end to end'])
        self.assertTrue(res['claude']['verified end to end'])                    # needs no verification, already tested
        self.write('readiness.json', {'agents': {'codex': {'state': 'ready', 'preflight': {'ok': True}}}})
        self.assertTrue(self.cv.check(state_dir=self.sd)['codex']['verified end to end'])

    @_util.skipUnless('skills/agent-logins/check-logins.py')
    def test_failing_preflight_fails_sandbox_item(self):
        self.write('readiness.json', {'agents': {'grok': {'state': 'not_signed_in', 'preflight': {'ok': False}}}})
        res = self.cv.check(state_dir=self.sd)
        self.assertFalse(res['grok']['sandbox works on this host'])
        self.assertTrue(res['codex']['sandbox works on this host'])

    @_util.skipUnless('skills/agent-logins/check-logins.py')
    def test_sandboxed_vendor_without_verify_fails(self):
        core = tempfile.mkdtemp(prefix='cv-core-')
        self.addCleanup(shutil.rmtree, core, True)
        for rel in ('skills/dispatch', 'orchestration', 'reference', 'skills/agent-logins', 'hub-web/avalon', 'tests'):
            os.makedirs(f'{core}/{rel}', exist_ok=True)
        for rel in ('skills/dispatch/dispatch', 'skills/dispatch/readiness.py', 'skills/dispatch/vendors.py', 'orchestration/capabilities.json',
                    'orchestration/policy.json', 'reference/agents.json', 'skills/agent-logins/check-logins.py', 'hub-web/avalon/signin_kinds.py',
                    'hub-web/index.src.html', 'tests/test_vendors.py'):
            shutil.copy(f'{CORE}/{rel}', f'{core}/{rel}')
        provs = json.load(open(f'{CORE}/skills/dispatch/providers.json'))
        del provs['codex']['verify']
        json.dump(provs, open(f'{core}/skills/dispatch/providers.json', 'w'))
        res = self.cv.check(core=core, state_dir=self.sd)
        self.assertFalse(res['codex']['sandbox works on this host'])
        self.assertFalse(res['codex']['verified end to end'])
        self.assertTrue(res['grok']['verified end to end'])


# ── heal: a broken sandbox goes straight to the owner with the root commands, and closes by itself when fixed ──
class TestHealRootFix(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        st = f'{self.tmp}/state'
        os.makedirs(st)
        for k, v in {'STATE': st, 'INCIDENTS': f'{st}/incidents.json', 'EVENTS': f'{st}/incidents.jsonl', 'BACKLOG': f'{self.tmp}/tasks.json',
                     'LEDGER': f'{st}/ledger.jsonl', 'DISPATCH_LOG': f'{st}/dispatch.jsonl', 'NIGHTLY': f'{st}/nightly'}.items():
            p = mock.patch.object(heal, k, v)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.dict(heal.HOOKS, {'unit_results': lambda now=None, window=0: [], 'busy_paths': lambda **k: set(), 'changed_since': lambda files, ts: []})
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(heal, 'DISPATCH_RUNNER', lambda *a, **k: self.fail('no agent call for a root fix'))
        p.start()
        self.addCleanup(p.stop)

    def test_sandbox_check_goes_straight_to_arthur(self):
        d = heal.load()
        bad = {'ts': 1, 'checks': [{'key': 'sandbox', 'name': 'Sandbox works for hub', 'ok': False,
                                    'detail': 'hub cannot create a sandbox: bwrap: setting up uid map: Permission denied. Root fix: sudo apparmor_parser -r /etc/apparmor.d/avalon-bwrap'}]}
        heal.scan(d, now=100, journal=[], checks=bad, services=[])
        inc = next(iter(d['items'].values()))
        self.assertEqual((inc['status'], inc['triage']), ('handed_to_arthur', 'root'))       # handed over at once (no second round, no diagnosis)
        self.assertEqual(inc['handoff']['needs'], 'run as root: sudo apparmor_parser -r /etc/apparmor.d/avalon-bwrap')
        task = json.load(open(heal.BACKLOG))['tasks'][0]
        self.assertIn('sudo apparmor_parser -r /etc/apparmor.d/avalon-bwrap', task['note'])
        heal.scan(d, now=200, journal=[], checks=dict(bad, ts=2), services=[])
        self.assertEqual(len(json.load(open(heal.BACKLOG))['tasks']), 1)                     # not handed over twice
        heal.scan(d, now=300, journal=[], checks={'ts': 3, 'checks': [{'key': 'sandbox', 'ok': True}]}, services=[])
        self.assertEqual(inc['status'], 'resolved')


# ── the site: the gate before sign-in ──
class TestSigninGate(Base):
    @classmethod
    def setUpClass(cls):
        os.environ.pop('AVALON_TEST_OWNER', None)
        os.environ.pop('HUB_WEB_PORT', None)
        cls.srv = _util.load('avalon_server_readiness', f'{CORE}/hub-web/server.py')

    @_util.skipUnless('plugins/signin-auto/signin_auto.py')
    def test_sign_in_refused_until_preflight_passes(self):
        self.srv._signin.clear()
        d = R.load()
        d['agents']['codex'] = {'state': 'not_signed_in', 'preflight': {'ok': False, 'checked_at': time.time(), 'fix': R._fix(True, 'why', ['sudo apparmor_parser -r /etc/apparmor.d/avalon-bwrap']),
                                                                          'checks': [{'name': 'Sandbox can start', 'ok': False, 'detail': 'bwrap: setting up uid map: Permission denied'}]}}
        R.save(d)
        with mock.patch.object(self.srv, '_tmux', lambda *a: self.fail('must not start the sign-in')):
            with self.assertRaises(self.srv.Bad) as cm:
                self.srv.act_signin_start('arthur', {'kind': 'codex'})
        self.assertIn('Not ready to sign in yet: Sandbox can start', str(cm.exception))
        self.assertIn('Needs root: sudo apparmor_parser', str(cm.exception))


if __name__ == '__main__':
    unittest.main()
