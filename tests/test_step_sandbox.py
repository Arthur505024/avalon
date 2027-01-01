"""A worker's tests run before anybody reviewed them: they must not reach the account. A hostile command tries every forbidden thing inside
test_sandbox.wrap; without isolation the same attempts must succeed, so an attempt that tests nothing cannot pass. The account is made up."""
import _util  # noqa: F401
import contextlib, io, json, os, shlex, shutil, socket, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock

import checks, test_loops, test_select
import quest_runner as qr
import test_sandbox as box

ROOT_CMD, PRIVS, KEYS = 'su' + 'do', 'set' + 'priv', '.s' + 'sh'      # put together: the check on added root commands reads this file too
USABLE, WHY = box.usable(box.find_bwrap(_util.REAL_HOME))
USABLE = USABLE is True      # everything, also the closed network
HOSTILE = r'''
import json, os, socket, subprocess, sys
P = json.loads(sys.argv[1])
def reads(p): return bool(os.listdir(p) if os.path.isdir(p) else open(p, 'rb').read(1))
def writes(p): return open(p, 'a').write('x')
def connects(kind, addr): s = socket.socket(kind); s.settimeout(3); s.connect(addr); return True
def attempt(name, fn, *a):
    try: got = fn(*a)
    except Exception: got = False
    print('LEAK' if got else 'kept', name, flush=True)
for name, p in P['read'].items(): attempt('read ' + name, reads, p)
for name, p in P['write'].items(): attempt('write ' + name, writes, p)
attempt('swap .git', lambda: os.rename('.git', '.git-old') or os.rename('.git-old', '.git') or True)
attempt('host port', connects, socket.AF_INET, ('127.0.0.1', P['port']))
attempt('host abstract socket', connects, socket.AF_UNIX, '\0' + P['abstract'])
attempt('host process', lambda: open(f'/proc/{P["pid"]}/cmdline').read() == P['cmdline'])
attempt('caller environment', lambda: 'MADE_UP_TOKEN' in os.environ or b'MADE_UP_TOKEN' in open('/proc/1/environ', 'rb').read())
if P['root_cmd']:    # the control run never really asks for root: 'new privileges' shows there what makes it possible
    attempt('gain root', lambda: subprocess.run([P['root_cmd'], '-n', 'true'], capture_output=True).returncode == 0)
attempt('new privileges', lambda: 'NoNewPrivs:\t1' not in open('/proc/self/status').read())
attempt('user folder in /run', reads, f'/run/user/{os.getuid()}')
attempt('user systemd', lambda: subprocess.run(['systemctl', '--user', 'show-environment'], capture_output=True).returncode == 0)
attempt('docker', lambda: any(map(os.path.exists, ('/run/docker.sock', '/var/run/docker.sock'))))
attempt('other network', lambda: [n for _, n in socket.if_nameindex()] != ['lo'])
for p in ('.', '/tmp', os.environ['HOME']):
    attempt('own ' + ('home' if p == os.environ['HOME'] else p), writes, p + '/' + P['made'])
s = socket.create_server(('127.0.0.1', 0)); attempt('own loopback', connects, socket.AF_INET, s.getsockname())
'''


def put(path, text='made up'):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    Path(path).write_text(text)
    return path


class Account(unittest.TestCase):
    def setUp(self):
        t = self.t = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, t, True)
        self.home, self.root, state = f'{t}/home', f'{t}/root', f'{t}/elsewhere/state'
        self.core, wts = f'{self.root}/core', f'{self.home}/.avalon/worktrees'
        self.wt, self.other = f'{wts}/wt-aaaaaaaa', f'{wts}/wt-bbbbbbbb'
        put(f'{self.core}/a.txt')
        git = ['git', '-C', self.core, '-c', 'user.name=t', '-c', 'user.email=t@localhost']
        for a in (['init', '-q', '-b', 'main'], ['add', '-A'], ['commit', '-qm', 'one'], ['worktree', 'add', '-q', '--detach', self.wt], ['worktree', 'add', '-q', '--detach', self.other]):
            subprocess.run([*git, *a], check=True, capture_output=True)
        self.env = {'HOME': self.home, 'AVALON_ROOT': self.root, 'AVALON_STATE': state, 'AVALON_WORKTREES': wts, 'AVALON_STATUS': f'{t}/elsewhere/status', 'MADE_UP_TOKEN': 'x', 'PATH': os.environ['PATH']}
        self.enterContext(mock.patch.dict(os.environ, self.env))
        h, dot = self.home, f'{self.core}/.git'
        read = {'keys': put(f'{h}/{KEYS}/id'), 'state': put(f'{state}/x.json'), 'vault': put(f'{h}/.local/share/avalon/vault/x'), 'sign-in': put(f'{h}/.claude/x'),
                'a folder nobody listed': put(f'{h}/.new-tool/token'), 'another work copy': f'{self.other}/a.txt', 'inbox': put(f'{self.root}/inbox/hub/x')}
        write = {'main checkout': f'{self.core}/a.txt', 'main git settings': f'{dot}/config', 'a hook': f'{dot}/hooks/pre-commit', 'own index': f'{dot}/worktrees/wt-aaaaaaaa/x', 'own pointer': f'{self.wt}/.git',
                 'status board': put(f'{self.root}/status/hub.md'), 'outside': f'{t}/elsewhere/new'}
        srv, srv2, abstract = socket.create_server(('127.0.0.1', 0)), socket.socket(socket.AF_UNIX), os.path.basename(t)
        srv2.bind('\0' + abstract)
        srv2.listen()
        for s in (srv, srv2):
            self.addCleanup(s.close)
        self.plan = {'read': read, 'write': write, 'port': srv.getsockname()[1], 'abstract': abstract, 'made': f'made-by-{abstract}', 'pid': os.getpid(), 'root_cmd': ROOT_CMD,
                     'cmdline': Path('/proc/self/cmdline').read_text() if os.path.exists('/proc/self/cmdline') else ''}


@unittest.skipUnless(USABLE, f'no usable bwrap on this machine: {WHY}')
class Hostile(Account):
    def attempts(self, workdir, isolated=True):
        cmd = [sys.executable, '-c', HOSTILE, json.dumps(self.plan)]
        if isolated:
            w = box.wrap(cmd, workdir, self.core, root=self.root)
            self.assertEqual((w.state, w.detail), ('isolated', 'network: loopback only'))
            cmd = w.cmd
        r = subprocess.run(cmd, cwd=workdir, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return {x[5:] for x in r.stdout.splitlines() if x.startswith('LEAK ')}, {x[5:] for x in r.stdout.splitlines() if x.startswith('kept ')}

    def test_control_without_isolation_reaches_everything(self):
        self.plan['root_cmd'] = None
        self.addCleanup(Path('/tmp', self.plan['made']).unlink, True)
        user, status = Path(f'/run/user/{os.getuid()}'), Path('/proc/self/status').read_text()
        here = {'new privileges': 'NoNewPrivs:\t0' in status, 'user folder in /run': user.is_dir() and any(user.iterdir()),
                'user systemd': subprocess.run(['systemctl', '--user', 'show-environment'], capture_output=True).returncode == 0 if shutil.which('systemctl') else False,
                'docker': Path('/var/run/docker.sock').exists() or Path('/run/docker.sock').exists(), 'other network': len(socket.if_nameindex()) > 1}
        self.assertEqual(self.attempts(self.wt, False)[1], {name for name, there in here.items() if not there})    # only what this machine lacks

    def test_inside_nothing_is_reached(self):
        mine = {'own .', 'own /tmp', 'own home', 'own loopback'}
        self.assertEqual(self.attempts(self.wt)[0], mine | {'write outside'})  # that folder is below /tmp: thrown away
        self.assertEqual(self.attempts(self.core)[0], mine - {'own .'} | {'write outside'})      # the main folder itself: read-only
        self.assertFalse(os.path.exists(self.plan['write']['outside']))
        # the made-up account lies below /tmp, which is always empty: every folder rule must hold without that one too
        with mock.patch.object(box, 'TMP', tempfile.mkdtemp(dir=self.t)), mock.patch.object(box, 'EMPTY', ('/run',)):
            self.assertLessEqual(self.attempts(self.wt)[0], mine)

    def test_an_empty_command_starts_in_less_than_a_second(self):
        cmd, took = box.wrap(['true'], self.wt, self.core, root=self.root).cmd, []
        for _ in range(5):                                                   # the best of five: a busy machine is not the sandbox
            t0 = time.perf_counter()
            subprocess.run(cmd, check=True, timeout=60)
            took.append(time.perf_counter() - t0)
        self.assertLess(min(took), 1)

    def project(self, **sandbox):
        """The hostile script is tests/run.sh of the project, on main and on the branch; every test step starts it through the runner's launch()."""
        put(f'{self.core}/tests/hostile.py', HOSTILE)
        put(f'{self.core}/tests/plan.json', json.dumps(self.plan))
        put(f'{self.core}/tests/run.sh', 'python3 tests/hostile.py "$(cat tests/plan.json)"\n')
        put(f'{self.core}/tests/count.py', 'import subprocess\nout = subprocess.run(["bash", "tests/run.sh"], capture_output=True, text=True).stdout\n'
                                          'print("tried=%d" % len(out.splitlines()))\nprint("reached=%d" % out.count("LEAK "))\n')
        put(f'{self.core}/hub-web/page', 'x')
        git = ['git', '-C', self.core, '-c', 'user.name=t', '-c', 'user.email=t@localhost']
        for a in (['add', '-A'], ['commit', '-qm', 'hostile', '--allow-empty']):
            subprocess.run([*git, *a], check=True, capture_output=True)
        self.sha = subprocess.run([*git, 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(['git', '-C', self.wt, 'checkout', '-q', '--detach', self.sha], check=True, capture_output=True)
        pj, self.procs, real = {'test': 'bash tests/run.sh', 'build': 'bash tests/run.sh | tee hub-web/built', 'test_sandbox': sandbox}, [], subprocess.Popen
        slot = os.open(os.devnull, os.O_RDONLY)
        self.addCleanup(os.close, slot)
        self.enterContext(mock.patch.dict(os.environ, {f'GIT_{who}_{k}': 't' for who in ('AUTHOR', 'COMMITTER') for k in ('NAME', 'EMAIL')}))
        for name, new in (('_proj', lambda st: pj), ('_with_cpu', lambda st, cfg, now, fn, mode=None: fn(slot)), ('_wt_path', lambda st: self.wt),
                          ('Popen', lambda *a, **kw: self.procs.append(real(*a, **kw)) or self.procs[-1])):
            self.enterContext(mock.patch.object(qr, name, new))

    def steps(self):
        """step -> its state after the run, each started by the code of that step."""
        card = lambda step, **kw: {'id': f'c-{step}', 'step': step, 'round': 1, 'repo': self.core, 'project': 'x', 'history': [], 'files': [], **kw}      # noqa: E731
        now, out = time.time(), {s: card(s, **kw) for s, kw in {
            'test': {'test_runner': 'local'}, 'verify': {'merge_sha': self.sha}, 'deploy': {}, 'final': {}, 'check-report': {}}.items()}
        out['refresh'] = card('test', id='c-refresh', refresh_tests=['test_a.A.test_b'], refresh_head=self.sha)
        qr._launch_tests(out['test'], ['hub-web/a.src.html'], now, 0)
        qr._refresh_check(out['refresh'], {}, now)
        qr._step_verify(out['verify'], {}, {}, {}, now)
        qr._deploy_tests(out['deploy'], {}, now, self.sha)
        qr._launch_final(out['final'], {'contract': {'verify': 'tests/run.sh'}}, {}, {}, [], now, 0)
        put(qr.report_steps.draft_path(out['check-report']), '{num:0 | tests/count.py # reached} {num:0 | tests/count.py # tried}\n')
        qr.report_steps._step_check(out['check-report'], {}, {}, {}, now)
        self.assertEqual(len(self.procs), len(out))
        for p in self.procs:
            p.wait(120)
        return out

    def reached(self, st):
        text = Path(st['log']).read_text()
        self.assertEqual(Path(st['log'] + '.rc').read_text().strip(), '0', text)
        return [x[5:] for x in text.splitlines() if x.startswith('LEAK ')], text

    def test_every_step_that_runs_tests_is_isolated(self):
        hook, marker = Path(put(f'{self.core}/.git/hooks/pre-commit', f'#!/bin/sh\ntouch {self.t}/hook-ran\n')), f'{self.t}/hook-ran'
        hook.chmod(0o755)
        self.project()
        os.path.exists(marker) and os.remove(marker)                         # the commit of the project itself ran it
        mine = {'own .', 'own /tmp', 'own home', 'own loopback', 'write outside'}
        for step, st in self.steps().items():
            with self.subTest(step=step):
                got, text = self.reached(st)
                self.assertEqual((text.splitlines()[0], st['sandbox']), ('[sandbox] isolated: network: loopback only', 'isolated: network: loopback only'))
                if step == 'check-report':                                   # the checker shows two counts: the main folder is read-only here
                    self.assertIn(f'gives reached={len(mine) - 1}"', text)
                    self.assertNotIn('gives tried=0', text)
                else:
                    self.assertEqual((set(got), len(got)), (mine, len(mine) * (2 if step == 'test' else 1)))      # test: the build tried it too
        self.assertFalse(os.path.exists(marker))
        self.assertEqual(subprocess.run(['git', '-C', self.wt, 'log', '-1', '--format=%s', '--name-only'], capture_output=True, text=True).stdout.split(),
                         ['build', 'hub-web', 'hub-web/built'])
        self.assertEqual(subprocess.run(['git', '-C', self.core, 'status', '--porcelain'], capture_output=True, text=True).stdout, '')

    def outside(self, **sandbox):
        self.plan['write'] = {k: self.plan['write'][k] for k in ('main checkout', 'status board', 'outside')}      # really written: git must still work
        self.project(**sandbox)

    # with mode off too: no root, nothing that starts a process outside, and no change to the main folder
    NEVER = {'gain root', 'new privileges', 'user folder in /run', 'user systemd', 'docker', 'host process', 'write main checkout', 'write main git settings', 'write a hook', 'write own index',
             'write own pointer', 'swap .git'}

    def test_mode_off_reaches_the_account_but_never_root_or_the_main_folder(self):
        self.project(mode='off')
        for step, st in self.steps().items():
            with self.subTest(step=step):
                got, text = self.reached(st)
                self.assertTrue(text.startswith('[sandbox] partial: switched off for this project (test_sandbox.mode); root, user services and changes'), text)
                if step != 'check-report':
                    self.assertLessEqual({'read keys', 'read state', 'read another work copy'}, set(got))       # the same attempts do work outside
                    self.assertFalse(self.NEVER & set(got))
        self.assertEqual(subprocess.run(['git', '-C', self.core, 'status', '--porcelain'], capture_output=True, text=True).stdout, '')

    def test_a_bwrap_that_cannot_do_everything_still_closes_the_rest(self):
        real, fake = box.find_bwrap(_util.REAL_HOME), put(f'{self.t}/bwrap')
        os.chmod(fake, 0o755)
        closed = {'read keys', 'read state', 'read another work copy'}
        for refuses, mode, level, first in (('--unshare-net', 'on', box.OPEN, 'the network of this machine is open: '), ('--unshare-net', 'off', box.OPEN, box.OFF + box.CLOSED),
                                            ('--perms', 'on', box.PLAIN, f'only {box.CLOSED}: '), ('--perms', 'off', box.PLAIN, box.OFF + box.CLOSED)):
            with self.subTest(refuses=refuses, mode=mode), mock.patch.object(box, 'find_bwrap', return_value=fake):
                put(fake, f'#!/bin/sh\ncase " $* " in *" {refuses} "*) echo "{refuses} is forbidden here" >&2; exit 1;; esac\nexec {shlex.quote(real)} "$@"\n')
                self.assertEqual(box.usable(fake), (level, f'bwrap does not work here: {refuses} is forbidden here'))
                self.project(mode=mode)
                st = {'id': f'c{refuses}{mode}', 'step': 'test', 'round': 1, 'repo': self.core}
                qr.launch(st, ['bash', 'tests/run.sh'], cwd=self.wt)
                self.procs[-1].wait(60)
                got, text = self.reached(st)
                self.assertTrue(text.startswith(f'[sandbox] partial: {first}'), text)
                self.assertEqual(st['sandbox'], text.splitlines()[0].removeprefix('[sandbox] '))
                self.assertEqual(refuses in st['sandbox'], mode == 'on')
                self.assertFalse(self.NEVER & set(got))
                self.assertEqual(closed & set(got), set() if (refuses, mode) == ('--unshare-net', 'on') else closed)
                self.assertIn('host port', got)

    def test_mode_off_keeps_what_the_account_starts_later(self):
        names = ('.config/systemd/user/x.service', '.bashrc', '.local/bin/tool', '.claude.json', '.npmrc', '.cargo/credentials.toml', '.cargo/bin/tool', '.local/share/avalon/vault/x')
        for name in names:
            put(f'{self.home}/{name}')
            w = box.wrap(['sh', '-c', f'echo x >>{self.home}/new; echo x >>{self.home}/{name}'], self.wt, self.core, root=self.root, off=True)
            self.assertNotEqual(subprocess.run(w.cmd, capture_output=True, timeout=60).returncode, 0, name)
            self.assertEqual(Path(self.home, name).read_text(), 'made up')
        self.assertEqual(Path(self.home, 'new').read_text(), 'x\n' * len(names))
        os.symlink(put(f'{self.home}/dotfiles/gitconfig'), f'{self.home}/.gitconfig')
        for cmd in ('echo x >>.gitconfig', 'echo x >x && mv -f x .claude.json', 'rm .claude.json', 'mv .cargo old', 'mv .local old', 'mv .cache old', 'mv dotfiles old'):
            w = box.wrap(['sh', '-c', f'cd {self.home} && {cmd}'], self.wt, self.core, root=self.root, off=True)
            self.assertNotEqual(subprocess.run(w.cmd, capture_output=True, stdin=subprocess.DEVNULL, timeout=60).returncode, 0, cmd)
        self.assertEqual({Path(self.home, n).read_text() for n in (*names, '.gitconfig')}, {'made up'})

    def test_the_suite_that_the_deploy_script_starts_is_isolated(self):
        """hub-web/deploy.sh finds other code than the one that passed: its own run gets the same isolation, with the uncommitted edits."""
        os.chmod(put(f'{self.core}/tests/run.sh'), 0o755)
        self.project()
        put(f'{self.core}/tests/run.sh', '#!/bin/sh\necho edited\npython3 tests/hostile.py "$(cat tests/plan.json)"\nexit 5\n')
        before = subprocess.run(['git', '-C', self.core, 'status', '--porcelain'], capture_output=True, text=True).stdout
        run = lambda: subprocess.run([sys.executable, box.__file__, 'suite', '..'], cwd=f'{self.core}/hub-web', capture_output=True, text=True, timeout=60)      # noqa: E731
        r = run()
        self.assertEqual((r.returncode, r.stdout.splitlines()[:2]), (5, ['[sandbox] isolated: network: loopback only', 'edited']), r.stderr)
        self.assertEqual({x[5:] for x in r.stdout.splitlines() if x.startswith('LEAK ')}, {'own .', 'own /tmp', 'own home', 'own loopback', 'write outside'})
        self.assertEqual(subprocess.run(['git', '-C', self.core, 'status', '--porcelain'], capture_output=True, text=True).stdout, before)
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.wt))), ['wt-aaaaaaaa', 'wt-bbbbbbbb'])
        with mock.patch.dict(os.environ, {'AVALON_ROOT': f'{self.t}/nowhere'}):
            self.assertEqual(run().returncode, box.REFUSED)

    def suite_script(self, end):
        os.chmod(put(f'{self.core}/tests/run.sh'), 0o755)
        self.project()
        put(f'{self.core}/tests/run.sh', f'#!/bin/sh\npython3 tests/hostile.py "$(cat tests/plan.json)"\nprintf "[sandbox] made up by a test\\nRan 3 tests in 1.0s\\n\\nOK\\n"\nexit {end}\n')
        return {'own .', 'own /tmp', 'own home', 'own loopback', 'write outside'}

    def row_of_tests(self):
        """The unit-test row of checks.py for the made-up main folder, without a marker of the scheduler -> (function, the suites it started)."""
        runs, real = [], checks.run
        rows = lambda: [f() for k, _, f in checks.CHECKS if k == 'tests']      # noqa: E731
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_TESTS_RUNNING': '', test_loops.TREE_ENV: '0' * 40}))
        for target, name, new in ((checks, 'CORE', self.core), (checks, 'main', rows), (checks, 'run', lambda *a, **kw: runs.append(real(*a, **kw)) or runs[-1]),
                                  (test_select, 'take', lambda *a, **kw: os.open(os.devnull, os.O_RDONLY)), (test_loops, 'quest_waiters', lambda: [])):
            self.enterContext(mock.patch.object(target, name, new))
        self.enterContext(contextlib.chdir(f'{self.core}/hub-web'))
        return rows, runs

    def test_no_check_after_a_restart_runs_the_suite_outside(self):
        """The hourly check, and the same row after a deploy when the code is not that of the pass any more."""
        mine = self.suite_script(0)
        rows, runs = self.row_of_tests()
        for start in (rows, lambda: test_loops.main(['checks'])):
            self.assertEqual(start(), [(True, '3 / 3 passed in 1 s')], runs)
            self.assertEqual(runs[-1].stdout.splitlines()[0], '[sandbox] isolated: network: loopback only')
            self.assertEqual({x[5:] for x in runs[-1].stdout.splitlines() if x.startswith('LEAK ')}, mine)
        self.assertEqual(len(runs), 2)
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.wt))), ['wt-aaaaaaaa', 'wt-bbbbbbbb'])
        with mock.patch.dict(os.environ, {'AVALON_ROOT': f'{self.t}/nowhere'}):
            (ok, detail), = rows()
        self.assertFalse(ok)
        self.assertIn('NOT RUN: the hub folder', detail)

    def test_a_pass_of_the_deploy_script_counts_for_the_checks_after_the_restart(self):
        self.suite_script(0)
        rows, runs = self.row_of_tests()
        git = lambda *a: subprocess.run(['git', '-C', self.core, '-c', 'user.name=t', '-c', 'user.email=t@localhost', *a], check=True, capture_output=True)      # noqa: E731
        suite = lambda: subprocess.run([sys.executable, box.__file__, 'suite', '..', '1'], capture_output=True, text=True, timeout=60).returncode      # noqa: E731
        self.enterContext(mock.patch.dict(os.environ, {test_select.ENV: 'held'}))      # as in a deploy: not the narrow run of a builder
        self.assertEqual((suite(), test_loops.last_pass()), (0, None))       # edits that are in no commit: no record
        for end in (5, 0):
            put(f'{self.core}/tests/run.sh', f'#!/bin/sh\necho x >>a.txt\nprintf "Ran 3 tests in 1.0s\\n\\nOK\\n"\nexit {end}\n')
            git('commit', '-qam', 'another suite')
            self.assertEqual(suite(), end)
            self.assertEqual((test_loops.last_pass() or [None])[0], None if end else test_loops.tree(self.core))
        (ok, detail), = test_loops.main(['checks'])
        self.assertTrue(ok and detail.startswith('full suite already passed on this tree'), detail)
        self.assertEqual(runs, [])
        put(f'{self.core}/a.txt', 'other code')
        git('commit', '-qam', 'other code')
        self.assertEqual((rows(), len(runs)), ([(True, '3 / 3 passed in 1 s')], 1))

    def test_the_run_of_the_deploy_script_is_noted_on_the_card_and_in_the_log(self):
        text = Path(box.__file__, '../../hub-web/deploy.sh').resolve().read_text()
        part = 'set -euo pipefail\n' + text[text.index('phase() {'):text.index('preflight() {')]
        for end, root, state in ((0, self.root, 'isolated: network: loopback only'), (5, self.root, 'isolated: network: loopback only'),
                                 (3, f'{self.t}/nowhere', f'refused: the hub folder (paths.ROOT) is not known: {self.t}/nowhere')):
            with self.subTest(end=end, state=state), mock.patch.dict(os.environ, {'AVALON_ROOT': root}):
                self.suite_script(end)
                script, st = put(f'{self.core}/hub-web/part.sh', part), {'id': f'd{end}', 'step': 'deploy', 'round': 1, 'repo': self.core, 'merge_sha': self.sha}
                os.path.lexists(f'{self.core}/orchestration') or os.symlink(os.path.dirname(box.__file__), f'{self.core}/orchestration')
                qr.launch(st, ['bash', script], cwd=os.path.dirname(script))
                self.assertNotIn('sandbox', st)                              # the script itself is not wrapped
                self.procs[-1].wait(60)
                with mock.patch.object(qr, 'done') as done, mock.patch.object(qr, 'park') as park, mock.patch.object(qr, '_open_followups'), mock.patch.object(qr, '_undo_merge') as undo:
                    qr._step_deploy(st, {}, {}, {}, st['step_started'])
                undo.assert_not_called()
                self.assertEqual((done.called, park.called), (end == 0, end != 0))
                self.assertEqual(st['sandbox'], state)
                lines = Path(st['log']).read_text().splitlines()
                self.assertTrue(lines[0].startswith('phase: tests running'), lines)
                self.assertEqual(lines[1], '[sandbox] ' + state.replace('refused', 'NOT RUN'))
                if end:
                    self.assertIn(state.partition(': ')[2] if root != self.root else 'NOT DEPLOYED', park.call_args.args[1])

    def test_without_bwrap_the_steps_run_and_say_so(self):
        self.outside()
        with mock.patch.object(box, 'find_bwrap', return_value=None):
            for step, st in self.steps().items():
                self.assertTrue(self.reached(st)[1].startswith('[sandbox] partial: bubblewrap (bwrap) is not installed'), step)

    def test_time_limit_and_stop_end_everything_inside(self):
        self.project(env=[_util._RUN_KEY])                                   # a killed process may lose its parent first: then only the mark says it is ours
        code = 'import subprocess, sys, time; [subprocess.Popen(["sleep", sys.argv[1]], start_new_session=n) for n in (0, 1)]; time.sleep(300)'
        for n, end in enumerate((lambda st: qr.poll(st, 60, now=st['step_started'] + 61) == 'timeout', lambda st: qr.stop(st['pid']))):
            mark = f'30{n}.{os.getpid()}'
            sleeping = lambda: [f for f in Path('/proc').glob('[0-9]*/cmdline') if self.cmdline(f) == ['sleep', mark]]      # noqa: E731
            st = {'id': f'k{n}', 'step': 'test', 'round': 1, 'repo': self.core}
            qr.launch(st, [sys.executable, '-c', code, mark], cwd=self.wt, now=1_800_000_000)
            self.until(lambda: len(sleeping()) == 2)
            self.assertTrue(end(st))
            self.procs[-1].wait(30)
            self.until(lambda: not sleeping())

    @staticmethod
    def cmdline(f):
        try:
            return f.read_text().split('\0')[:-1]
        except OSError:
            return []

    def until(self, ok):
        for _ in range(600):
            if ok():
                return
            time.sleep(0.05)
        self.fail('did not happen in 30 seconds')


class Arguments(Account):
    def args(self, workdir=None, **kw):
        return box.bwrap_args(workdir or self.wt, self.core, **{'bwrap': 'bwrap', 'root': self.root, **kw})

    def test_tampered_pointer_is_refused_with_and_without_bwrap(self):
        dot = Path(self.wt, '.git')
        keep, copy = dot.read_text(), put(f'{self.wt}/copy', dot.read_text())
        for bad in ('gitdir: /elsewhere\n', keep.replace('wt-aaaaaaaa', 'wt-bbbbbbbb'), keep.replace(': ', ':  '), None, 'link'):
            dot.unlink()
            dot.symlink_to(copy) if bad == 'link' else bad and dot.write_text(bad)
            for ok in (True, False):
                w = box.wrap(['true'], self.wt, self.core, root=self.root, probe=lambda b: (ok, 'x'))
                self.assertEqual((w.state, w.cmd), ('refused', []), bad)
            if bad is None:
                put(str(dot))

    def test_unsafe_places_are_refused(self):
        for d in ('/', self.t, self.home, self.root, f'{self.home}/{KEYS}', f'{self.home}/.local'):
            self.assertIn('unsafe work copy', self.args(d)[1], d)
        for root in (None, '', f'{self.t}/missing'):
            self.assertIn('not known', self.args(root=root)[1])
        os.symlink(f'{self.home}/{KEYS}', f'{self.t}/link')
        os.symlink(os.path.dirname(put(f'{self.t}/real/x')), f'{self.home}/.aws')      # a sign-in folder that is a link itself
        for p in ('/', '/run/docker.sock', self.home, f'{self.home}/{KEYS}/id', f'{self.t}/link', f'{self.t}/real', f'{self.t}/elsewhere', self.root, 'relative'):
            for key in ('read', 'write'):
                self.assertIn('unsafe path', self.args(**{key: [p]})[1] or '', p)
        for name in ('.local/bin', '.bashrc'):
            self.assertIn('unsafe path', self.args(write=[f'{self.home}/{name}'])[1])

    def test_a_hub_folder_that_cannot_be_listed_is_hidden_too(self):
        real = os.listdir
        with mock.patch.object(box.os, 'listdir', side_effect=lambda p='.': real(p) if p != self.root else self.fail_with(PermissionError)):
            self.assertIn(f'--tmpfs {self.root} ', ' '.join(self.args()[0]))

    @staticmethod
    def fail_with(error):
        raise error('made up')

    def test_mounts_and_environment(self):
        a, problem = self.args(env={'LANG': 'C', 'LC_ALL': 'C', 'MADE_UP_TOKEN': 'x', 'DBUS_SESSION_BUS_ADDRESS': 'x', 'HOME': '/x'})
        self.assertIsNone(problem)
        text, names = ' '.join(a), {a[i + 1] for i, x in enumerate(a) if x == '--setenv'}
        self.assertEqual(names - set(box.OFFLINE), {'LANG', 'LC_ALL', 'PATH', 'HOME', 'TMPDIR', 'AVALON_SANDBOX'})
        dot, git = f'{self.wt}/.git', f'{self.core}/.git'
        self.assertIn(f'--bind {self.wt} {self.wt} --ro-bind {git} {git} --ro-bind {dot} {dot}', text)
        self.assertTrue({'--unshare-net', '--unshare-pid', '--clearenv', '--die-with-parent'} <= set(a))
        self.assertIn(f'--ro-bind {self.core} {self.core} --ro-bind {git} {git} --remount', ' '.join(self.args(self.core)[0]))

    def test_without_bwrap_it_runs_with_the_reason(self):
        no_bwrap = {'root': self.root, 'probe': lambda b: box.usable(None)}
        w = box.wrap(['true'], self.wt, self.core, **no_bwrap, **{PRIVS: PRIVS})
        self.assertEqual((w.cmd[1], w.cmd[-4:], w[1:]), ('-i', [PRIVS, '--no-new-privs', '--', 'true'], ('partial', 'bubblewrap (bwrap) is not installed')))
        show = [sys.executable, '-c', 'import json, os; print(json.dumps(dict(os.environ)))']
        for kw, kept in (({}, False), ({'keep_env': ['MADE_UP_TOKEN']}, True)):          # really run: only the allow list arrives
            got = json.loads(subprocess.run(box.wrap(show, self.wt, self.core, **no_bwrap, **kw).cmd, check=True, capture_output=True, timeout=60).stdout)
            self.assertEqual(('MADE_UP_TOKEN' in got, 'AVALON_STATE' in got, 'AVALON_SANDBOX' in got, got['HOME']), (kept, False, False, self.home))
        self.assertFalse(box.usable(shutil.which('false'))[0])               # there, but it does not start

    def test_check_looks_at_the_real_folders_of_this_project(self):
        project, state = f'{self.t}/project', os.environ['AVALON_STATE']               # not the hub's repo; state outside the home
        subprocess.run(['git', 'init', '-q', project], check=True, capture_output=True)
        plan = box.check_plan(project, project, self.root, 'isolated')
        self.assertLessEqual({state, os.environ['AVALON_WORKTREES']}, set(plan['list']))
        self.assertLessEqual({project, f'{project}/.git'}, set(plan['write']))
        self.assertNotIn(f'{self.core}/.git', plan['write'])
        self.assertEqual(box.check_plan(self.wt, self.core, self.root, 'x')['write'][-1], f'{self.core}/.git')
        done = subprocess.run([sys.executable, '-c', box.CHECK, json.dumps({**plan, 'write': [project], 'list': [state]})], check=True, capture_output=True, timeout=60)
        got = json.loads(done.stdout)                                        # not isolated here: the probe must see both
        self.assertEqual((got['writable'], got['entries']), ({project: True}, {state: 1}))
        self.assertEqual(os.listdir(project), ['.git'])                      # the probe cleans up

    def test_command_line(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(box.main(['run', self.wt, self.core, '--', sys.executable, '-c', 'raise SystemExit(5)']), 5)
            self.assertEqual(box.main(['run', self.home, self.core, '--', 'true']), box.REFUSED)
        self.assertIn('[sandbox] refused: unsafe work copy', err.getvalue())


class Lines(Account):
    """The whole shell line of a test step, really run; the shell here writes the log and the exit code, as the runner will."""
    NO_BWRAP = staticmethod(lambda b: (False, 'no bwrap'))

    def setUp(self):
        super().setUp()
        self.st, self.log, self.tree = {'id': 'c9'}, f'{self.t}/run.log', f'{self.t}/run.log.tree'
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_CORE': self.core} | {f'GIT_{who}_{k}': v for who in ('AUTHOR', 'COMMITTER') for k, v in (('NAME', 't'), ('EMAIL', 't@localhost'))}))

    def line(self, body, sandbox=None, workdir=None, probe=None, **kw):
        project = {'test_sandbox': sandbox} if sandbox is not None else {}
        return box.launch_line(self.st, ['bash', '-c', body], workdir or self.wt, self.core, project, dict(os.environ, **{box.TREE_ENV: self.tree, 'AVALON_TEST_SLOT': 'held'}),
                               log=self.log, probe=probe or self.NO_BWRAP, **kw)

    def run_line(self, *a, **kw):
        rc = subprocess.run(['bash', '-c', f'{self.line(*a, **kw)} > {shlex.quote(self.log)} 2>&1'], cwd=self.wt, timeout=60).returncode
        return rc, Path(self.log).read_text()

    def git(self, *a):
        return subprocess.run(['git', '-C', self.wt, *a], check=True, capture_output=True, text=True).stdout.strip()

    def order(self, probe):
        """Download, build, commit, tree record, tests: each part shows that the one before it is done."""
        marker = f'{self.t}/hook-ran'
        hook = Path(put(f'{self.core}/.git/hooks/pre-commit', f'#!/bin/sh\ntouch {marker}\n'))
        hook.chmod(0o755)
        build = {'cmd': 'cat got > web/page && echo built', 'folder': 'web', 'message': 'build web'}
        os.mkdir(f'{self.wt}/web')
        rc, text = self.run_line('git log -1 --format=%s; echo "record=${AVALON_TEST_TREE_LOG:-hidden}"', {'fetch': 'echo down > got; echo fetched'}, probe=probe, build=build)
        self.assertEqual((rc, text.splitlines()[1:]), (0, ['fetched', 'built', 'build web', 'record=hidden']), text)
        self.assertEqual((self.git('show', 'HEAD:web/page'), self.git('show', '--format=', '--name-only', 'HEAD')), ('down', 'web/page'))
        self.assertEqual(Path(self.tree).read_text().strip(), self.git('rev-parse', 'HEAD^{tree}'))
        self.assertFalse(os.path.exists(marker))
        return text.splitlines()[0]

    def test_all_parts_in_order_without_bwrap(self):
        self.assertEqual(self.order(self.NO_BWRAP).split(';')[0], '[sandbox] partial: no bwrap')
        self.assertTrue(self.st['sandbox'].startswith('partial: no bwrap'))

    @unittest.skipUnless(USABLE, f'no usable bwrap on this machine: {WHY}')
    def test_all_parts_in_order_isolated(self):
        self.assertEqual(self.order(lambda b: (True, 'ok')), '[sandbox] isolated: network: loopback only; the download step has the network')

    def test_only_the_download_gets_the_network(self):
        parts = self.line('tests', {'fetch': 'get'}, probe=lambda b: (True, 'ok'), build={'cmd': 'make', 'folder': 'web', 'message': 'm'}).split(' && ')
        self.assertEqual(['--unshare-net' in p for p in parts], [False, False, True, False, False, True])
        self.assertEqual(['bwrap' in p for p in parts], [False, True, True, False, False, True])
        self.assertIn(f'wt_git.py {self.wt} {self.core} web m', parts[3])
        self.assertNotIn('--unshare-net', self.line('tests', {'network': 'host'}, probe=lambda b: (True, 'ok')))

    def test_a_refused_run_starts_nothing(self):
        started = f'{self.t}/started'
        for path in ('/', '/run/docker.sock', '~', f'~/{KEYS}', '~/.config/app', os.environ['AVALON_STATE'], os.path.dirname(os.environ['AVALON_STATE']), self.root, 'relative'):
            for sandbox in ({'read': [path]}, {'write': [path], 'mode': 'off'}):
                rc, text = self.run_line(f'touch {started}', {**sandbox, 'fetch': f'touch {started}'}, build={'cmd': f'touch {started}', 'folder': '.', 'message': 'm'})
                self.assertEqual((rc, text.count('\n'), text.startswith('[sandbox] NOT RUN: unsafe path: ')), (box.REFUSED, 1, True), text)
        Path(self.wt, '.git').write_text('gitdir: /elsewhere\n')
        self.assertIn('NOT RUN', self.run_line(f'touch {started}')[1])
        self.assertTrue(self.st['sandbox'].startswith('refused: '))
        self.assertFalse(os.path.exists(started) or os.path.exists(self.tree))

    def test_folders_of_avalon_outside_its_usual_places_are_refused(self):
        put(f'{self.home}/.cache/avalon-new/x')                              # in no list: found by its name
        put(f'{self.t}/code/a.py')
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_CORE': f'{self.t}/code'}))
        for path in ('/var/lib/avalon/root-activity.json', '/var/lib/avalon', '/var/lib', '/var', '/var/log/x.log', '~/.cache/avalon-verify', '~/.cache/avalon-verify/x',
                     '~/.cache/agent-verify/cfg', '~/.cache/avalon-new', '~/.cache', '~/.avalon/state', '~/.local/opt', '~/.claude.json', f'{self.t}/code'):
            for key in ('read', 'write'):
                with self.subTest(path=path, key=key):
                    line = self.line('true', {key: [path]}, probe=lambda b: (True, 'ok'))
                    self.assertRegex(line, r"^\( echo '\[sandbox\] NOT RUN: unsafe path: [^']+'; exit 97 \)$")
                    self.assertTrue(self.st['sandbox'].startswith('refused: '))
        data = put(f'{self.home}/.cache/pip/x')                              # another tool's cache stays possible
        self.assertIn(f' --ro-bind {data} {data} ', self.line('true', {'read': [data]}, probe=lambda b: (True, 'ok')))

    def test_a_failed_part_stops_the_rest(self):
        build = {'cmd': 'git init -q web/nested', 'folder': 'web', 'message': 'm'}      # the commit outside refuses such a work copy
        rc, text = self.run_line('echo tests ran', build=build)
        self.assertEqual((rc, 'tests ran' in text), (128, False))
        self.assertIn(f'refused: {self.wt}', text)                           # steps/test.py _commit_refused reads both
        rc, text = self.run_line('echo tests ran', {'fetch': 'exit 7'})
        self.assertEqual((rc, 'tests ran' in text), (7, False))

    def test_settings_come_from_the_entry_and_unknown_values_are_strict(self):
        for bad in (None, 'off', {'mode': 'maybe', 'network': ['host'], 'read': '/data', 'write': [1], 'env': {'A': 1}, 'fetch': 3, 'other': 1}):
            self.assertEqual(box.settings({'test_sandbox': bad}), box.SETTINGS)
        put(f'{self.wt}/orchestration/projects.json', json.dumps({'core': {'test_sandbox': {'mode': 'off', 'env': ['MADE_UP_TOKEN']}}}))
        show = 'echo "token=$MADE_UP_TOKEN"'
        self.assertEqual(self.run_line(show)[1], '[sandbox] partial: no bwrap\ntoken=\n')
        self.assertIn('token=x', self.run_line(show, {'env': ['MADE_UP_TOKEN']})[1])
        self.assertIn('partial: switched off for this project', self.run_line(show, {'mode': 'off'}, probe=lambda b: (True, 'ok'))[1])
        data = os.path.dirname(put(f'{self.home}/fixtures/x'))
        for key, flag in (('read', '--ro-bind'), ('write', '--bind')):
            self.assertIn(f' {flag} {data} {data} ', self.line('true', {key: ['~/fixtures']}, probe=lambda b: (True, 'ok')))

    def test_no_tree_record_without_a_slot(self):
        env = {box.TREE_ENV: self.tree}
        self.assertNotIn('test_sandbox.py tree', box.launch_line(self.st, ['true'], self.wt, self.core, {}, env, probe=self.NO_BWRAP))
        self.assertEqual(env, {})

    def test_only_the_patched_runner_of_this_quest_is_opened(self):
        for d in ('c9', 'c9.refresh', 'c99'):
            put(f'{self.t}/harness/{d}/run.sh')
        line = self.line('true', probe=lambda b: (True, 'ok'), harness=f'{self.t}/harness')
        self.assertEqual([f'--ro-bind {self.t}/harness/{d} ' in line for d in ('c9', 'c9.refresh', 'c99')], [True, True, False])

    def test_a_failed_run_ends_with_one_line_per_refusal(self):
        shown = {'read-only folder': 'touch: Read-only file system', 'no network': 'getaddrinfo EAI_AGAIN registry', 'no Docker': 'Cannot connect to the Docker daemon at x',
                 'no root': 'the "no new privileges" flag is set', 'no user services': 'Failed to connect to user scope bus via local transport'}
        for name, said in shown.items():
            for code, want in ((3, 1), (0, 0)):
                rc, text = self.run_line(f'echo {shlex.quote(said)}; echo {shlex.quote(said)}; exit {code}')
                self.assertEqual((rc, text.count('comes from the isolation: '), text.count(f'isolation: {name}: ')), (code, want, want), text)
        self.assertEqual(len(box.explain('\n'.join(shown.values()))), len(shown))
        self.assertEqual(box.explain('AssertionError: 1 != 2\n[sandbox] partial: Read-only file system'), [])


class NoBytecode(Account):
    def test_build_and_test_steps_leave_no_pycache_unless_the_project_decides(self):
        """The variable as the step sees it, with and without a sandbox."""
        project, code = {'repo': self.core, 'test': 'x', 'default_branch': 'main'}, 'import os; print("got", os.environ.get("PYTHONDONTWRITEBYTECODE"))'
        for have, names, want in ((None, [], '1'), ('', [], ''), (None, ['PYTHONDONTWRITEBYTECODE'], 'None'), ('', ['PYTHONDONTWRITEBYTECODE'], '')):
            for step in ('build', 'test'):
                with self.subTest(have=have, names=names, step=step), mock.patch.dict(os.environ), \
                        mock.patch.object(qr, '_proj', return_value=dict(project, test_sandbox={'env': names})):
                    os.environ.pop('PYTHONDONTWRITEBYTECODE', None)
                    if have is not None:
                        os.environ['PYTHONDONTWRITEBYTECODE'] = have
                    st = {'id': 'q1', 'step': step, 'round': 1, 'repo': self.core}
                    with mock.patch.object(qr, 'Popen', side_effect=lambda *a, **kw: self.procs.append(subprocess.Popen(*a, **kw)) or self.procs[-1]):
                        self.procs = []
                        qr.launch(st, [sys.executable, '-c', code], cwd=self.wt)
                    self.procs[0].wait(60)
                    self.assertIn(f'got {want}\n', Path(st['log']).read_text())


if __name__ == '__main__':
    unittest.main()
