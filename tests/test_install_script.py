"""install.sh: --dry-run lists every action and changes nothing; macOS and Linux (fake uname); no privilege command; a second run writes nothing."""
import _util  # noqa: F401  replaces HOME first
import os, shutil, subprocess, tempfile, unittest, unittest.mock

SCRIPT = os.path.join(_util.CORE, 'install.sh')
ELEVATE = 'su' + 'do'           # put together, not written out in full


def _stub(d, name, body):
    p = os.path.join(d, name)
    with open(p, 'w') as f:
        f.write('#!/bin/sh\n' + body + '\n')
    os.chmod(p, 0o755)


class InstallScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='avalon-install-')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = os.path.join(self.tmp, 'home')
        self.bin = os.path.join(self.tmp, 'bin')
        self.log = os.path.join(self.tmp, 'calls.log')
        os.makedirs(self.home), os.makedirs(self.bin)
        for name in (ELEVATE, 'systemctl', 'launchctl'):   # record every call; launchctl print returns non-zero = not loaded yet
            _stub(self.bin, name, f'echo "{name} $*" >> "{self.log}"; [ "$1" != print ]')

    def run_install(self, system, *args, repo=True, script=SCRIPT):
        _stub(self.bin, 'uname', f'echo {system}')
        env = {'HOME': self.home, 'PATH': self.bin + os.pathsep + os.environ['PATH'], 'LANG': 'C'}
        pre = ['--repo', self.repo()] if repo else []
        r = subprocess.run(['sh', script, *pre, *args], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def repo(self):
        src = os.path.join(self.tmp, 'src')
        if not os.path.isdir(src):
            env = dict(os.environ, GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.invalid',
                       GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.invalid')
            subprocess.run(['git', 'init', '-q', '-b', 'main', src], check=True)
            subprocess.run(['git', '-C', src, 'commit', '-q', '--allow-empty', '-m', 'init'], check=True, env=env)
        return src

    def calls(self):
        return open(self.log).read() if os.path.exists(self.log) else ''

    def files(self):
        return sorted(os.path.relpath(os.path.join(r, f), self.home) for r, _, fs in os.walk(self.home) for f in fs)

    def test_dry_run_linux_lists_actions_changes_nothing(self):
        out = self.run_install('Linux', '--dry-run')
        for want in ('git clone', 'python3 -m venv', 'write ' + self.home + '/.config/avalon/paths.json',
                     'local-token', 'avalon-scheduler.timer', 'avalon-site.service',
                     'systemctl --user enable --now', 'avalon setup', 'avalon doctor'):
            self.assertIn(want, out)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.calls(), '')
        self.assertNotIn(ELEVATE, out)

    def test_dry_run_macos_lists_launch_agents(self):
        out = self.run_install('Darwin', '--dry-run')
        for want in ('Library/LaunchAgents/dev.avalon.scheduler.plist', 'Library/LaunchAgents/dev.avalon.site.plist',
                     'launchctl bootstrap', 'git clone', 'paths.json'):
            self.assertIn(want, out)
        self.assertNotIn('systemctl', out)
        self.assertEqual(self.files(), [])
        self.assertEqual(self.calls(), '')

    def test_script_never_elevates(self):
        self.assertNotIn(ELEVATE, open(SCRIPT).read())

    def test_rerun_is_idempotent(self):
        for system, unit in (('Linux', '.config/systemd/user/avalon-site.service'),
                             ('Darwin', 'Library/LaunchAgents/dev.avalon.site.plist')):
            with self.subTest(system=system):
                shutil.rmtree(self.home), os.makedirs(self.home)
                open(self.log, 'w').close()
                first = self.run_install(system)
                self.assertIn('git clone', first)
                made = {f: open(os.path.join(self.home, f), 'rb').read() for f in self.files() if '/venv/' not in f and '/.git/' not in f}
                self.assertIn(unit, made)
                self.assertIn('.config/avalon/paths.json', made)
                self.assertIn('"EDITION": "public"', made['.config/avalon/paths.json'].decode())
                self.assertEqual(os.stat(os.path.join(self.home, '.local/share/avalon/state/local-token')).st_mode & 0o077, 0)
                second = self.run_install(system)
                self.assertNotIn('git clone', second)
                self.assertNotIn('+ write', second)
                self.assertIn('pull --ff-only', second)
                self.assertEqual({f: open(os.path.join(self.home, f), 'rb').read() for f in made}, made)
                self.assertNotIn(ELEVATE, self.calls())

    def test_what_the_install_writes_is_for_you_only(self):
        for system in ('Linux', 'Darwin'):
            with self.subTest(system=system):
                shutil.rmtree(self.home), os.makedirs(self.home, mode=0o755)
                old = os.umask(0o022)
                try:
                    for before in ('.config/avalon', '.local/share/avalon/state'):       # there already, open to others
                        os.makedirs(os.path.join(self.home, before))
                    self.run_install(system)
                finally:
                    os.umask(old)
                base = os.path.join(self.home, '.local/share/avalon')
                for top in (os.path.join(base, 'state'), os.path.join(base, 'core/backlog'), os.path.join(self.home, '.config/avalon')):
                    found = [top] + [os.path.join(r, n) for r, ds, fs in os.walk(top) for n in ds + fs]
                    self.assertGreater(len(found), 1, top)
                    for p in found:
                        self.assertEqual(os.stat(p).st_mode & 0o777, 0o700 if os.path.isdir(p) else 0o600, p)

    def test_dry_run_without_repo_still_lists_actions(self):
        lone = os.path.join(self.tmp, 'lone')                 # as with curl | sh: the script is not in a checkout and AVALON_REPO is not set
        os.makedirs(lone)
        shutil.copy(SCRIPT, lone)
        for system in ('Linux', 'Darwin'):
            with self.subTest(system=system):
                out = self.run_install(system, '--dry-run', repo=False, script=os.path.join(lone, 'install.sh'))
                self.assertIn('git clone <repository-url>', out)
                self.assertIn('paths.json', out)
                self.assertIn('avalon doctor', out)

    def test_paths_with_ampersand_make_valid_plist_and_json(self):
        import json, plistlib
        d = os.path.join(self.home, 'R&D <x> "q"')
        self.run_install('Darwin', '--dir', d)
        for name in ('dev.avalon.scheduler', 'dev.avalon.site'):
            with open(os.path.join(self.home, 'Library/LaunchAgents', name + '.plist'), 'rb') as f:
                pl = plistlib.load(f)
            self.assertEqual(pl['WorkingDirectory'], os.path.join(d, 'core'))
        with open(os.path.join(self.home, '.config/avalon/paths.json')) as f:
            self.assertEqual(json.load(f)['ROOT'], d)

    def test_install_again_restarts_the_site_so_it_runs_the_new_code(self):
        for system, want in (('Linux', 'systemctl --user try-restart avalon-site.service'), ('Darwin', f'launchctl kickstart -k gui/{os.getuid()}/dev.avalon.site')):
            with self.subTest(system=system):
                shutil.rmtree(self.home), os.makedirs(self.home)
                _stub(self.bin, 'launchctl', f'echo "launchctl $*" >> "{self.log}"; [ "$1" != print ]')
                self.run_install(system)
                self.assertNotIn(want, self.calls())
                _stub(self.bin, 'launchctl', f'echo "launchctl $*" >> "{self.log}"')     # print returns zero = loaded now
                out = self.run_install(system)
                self.assertNotIn('+ write', out)               # same port, same unit
                self.assertEqual(self.calls().splitlines().count(want), 1)
                self.assertNotIn('kickstart -k ' + f'gui/{os.getuid()}/dev.avalon.scheduler', self.calls())

    def test_port_without_services_is_remembered(self):
        import doctor
        port_file = os.path.join(self.home, '.config/avalon/site-port')
        env = {k: v for k, v in os.environ.items() if k != 'HUB_WEB_PORT'}

        def port():
            with unittest.mock.patch.dict(os.environ, {**env, 'HOME': self.home}, clear=True):
                return doctor.probe_site_port()
        self.run_install('Linux', '--port', '8792')
        self.assertEqual((os.path.exists(port_file), port()), (False, 8792))
        out = self.run_install('Linux', '--no-services', '--port', '8791')
        self.assertIn(' open --port 8791 ', out.splitlines()[-1])
        self.assertEqual(port(), 8791)
        self.run_install('Linux', '--services', '--port', '8793')            # services again: the unit file names the port
        self.assertEqual((os.path.exists(port_file), port()), (False, 8793))

    def test_port_change_restarts_running_site(self):
        self.run_install('Linux')
        self.assertNotIn('try-restart', self.calls())         # first time: the units are new, so enable --now starts them
        open(self.log, 'w').close()
        out = self.run_install('Linux', '--port', '8791')
        self.assertIn('+ write ' + self.home + '/.config/systemd/user/avalon-site.service', out)
        calls = self.calls().splitlines()
        self.assertIn('systemctl --user try-restart avalon-site.service', calls)
        self.assertLess(calls.index('systemctl --user daemon-reload'), calls.index('systemctl --user try-restart avalon-site.service'))

    def test_relative_dir_becomes_absolute_and_task_list_exists(self):
        work = os.path.join(self.tmp, 'work')
        os.makedirs(work)
        env = {'HOME': self.home, 'PATH': self.bin + os.pathsep + os.environ['PATH'], 'LANG': 'C'}
        _stub(self.bin, 'uname', 'echo Linux')
        r = subprocess.run(['sh', SCRIPT, '--repo', self.repo(), '--dir', './avalon'], cwd=work, env=env,
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        root = os.path.realpath(os.path.join(work, 'avalon'))
        unit = open(os.path.join(self.home, '.config/systemd/user/avalon-site.service')).read()
        exe = [l for l in unit.splitlines() if l.startswith('ExecStart=')][0]
        self.assertTrue(exe.startswith('ExecStart="/'), exe)   # systemd refuses a relative path to the program
        import json
        with open(os.path.join(root, 'core/backlog/tasks.json')) as f:
            self.assertEqual(json.load(f), {'tasks': []})        # the public export has no work list, but the scheduler's first round must read one

    def test_usage_refresh_service_on_both_systems(self):
        import plistlib
        dirs = [os.path.join(self.tmp, n) for n in ('cli a&b', 'cli-codex', 'cli-agy')]
        for d, name in zip(dirs, ('claude', 'codex', 'agy')):
            os.makedirs(d), _stub(d, name, 'exit 0')
        env = {'HOME': self.home, 'PATH': os.pathsep.join([self.bin, *dirs, os.environ['PATH']]), 'LANG': 'C'}
        root = os.path.join(self.home, 'R&D x')
        cmd = ['sh', SCRIPT, '--repo', self.repo(), '--dir', root]
        run = lambda *a: subprocess.run([*cmd, *a], env=env, capture_output=True, text=True, timeout=120, check=True).stdout
        py, script = os.path.join(root, 'venv/bin/python3'), os.path.join(root, 'core/skills/dispatch/dispatch')
        for system, want in (('Linux', 'avalon-usage.timer'), ('Darwin', 'dev.avalon.usage.plist')):
            _stub(self.bin, 'uname', f'echo {system}')
            shutil.rmtree(self.home), os.makedirs(self.home)
            self.assertIn(want, run('--dry-run'))
            self.assertNotIn('usage', ' '.join(self.files()))
            self.assertNotIn('usage', run('--no-services'))
            self.assertNotIn('usage', ' '.join(self.files()))
            run('--services'), self.assertNotIn('+ write', run())
            if system == 'Linux':
                read = lambda n: open(os.path.join(self.home, '.config/systemd/user', n)).read().splitlines()
                unit = read('avalon-usage.service')
                self.assertIn(f'ExecStart="{py}" "{script}" who --due', unit)
                self.assertIn('Environment=AVALON_AUTOMATION=usage', unit)
                path = [l for l in unit if l.startswith('Environment="PATH=')][0][len('Environment="PATH='):-1]
                self.assertIn(f'Environment="PATH={path}"', read('avalon-scheduler.service'))     # the cards it starts need the same CLIs
                self.assertTrue(path.endswith(':/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/sbin:/usr/games:/usr/local/games:/snap/bin'), path)
                self.assertIn('OnUnitActiveSec=10min', read('avalon-usage.timer'))
                self.assertIn('enable --now avalon-scheduler.timer avalon-usage.timer', self.calls())
            else:
                load = lambda n: plistlib.load(open(os.path.join(self.home, f'Library/LaunchAgents/dev.avalon.{n}.plist'), 'rb'))
                pl = load('usage')
                self.assertEqual(pl['ProgramArguments'], [py, script, 'who', '--due'])
                self.assertEqual(pl['StartInterval'], 600)
                self.assertEqual(pl['EnvironmentVariables']['AVALON_AUTOMATION'], 'usage')
                path = pl['EnvironmentVariables']['PATH']
                self.assertEqual(list(load('site')['EnvironmentVariables']), ['HUB_WEB_PORT', 'PATH'])
                self.assertEqual({load(n)['EnvironmentVariables']['PATH'] for n in ('scheduler', 'quest-events', 'site')}, {path})
                self.assertEqual(path.split(':')[0], os.path.dirname(shutil.which('python3', path=env['PATH'])))
                self.assertIn('dev.avalon.usage.plist', self.calls())
                stand_in = os.path.join(path.split(':')[-1], 'timeout')     # macOS has no timeout: the stand-in passes the exit code, or 124
                for args, code in ((['60', 'sh', '-c', 'exit 7'], 7), (['0.1', 'tail', '-f', '/dev/null'], 124)):
                    self.assertEqual(subprocess.run([stand_in, *args], timeout=60).returncode, code)
            first = 1 if system == 'Darwin' else 0          # macOS: after the folder of python3
            self.assertEqual(path.split(':')[first:first + 3], dirs)

    def test_linux_services_keep_the_path_of_the_session_without_windows_disks(self):
        mine = os.path.join(self.home, 'my tools')
        _stub(self.bin, 'systemctl', f'[ "$2" != show-environment ] || echo "PATH=/mnt/c/Windows:{mine}:/usr/bin:/mnt/d:relative:/snap/bin"')
        for _ in range(2):
            out = self.run_install('Linux')
            for name in ('scheduler', 'usage'):
                with open(os.path.join(self.home, f'.config/systemd/user/avalon-{name}.service')) as f:
                    path = [l for l in f.read().splitlines() if l.startswith('Environment="PATH=')][0][len('Environment="PATH='):-1].split(':')
                self.assertEqual([path.count(p) for p in (mine, '/usr/bin', '/snap/bin', 'relative')], [1, 1, 1, 0], path)
                self.assertLess(path.index(mine), path.index('/usr/local/bin'))
                self.assertEqual([p for p in path if p.startswith('/mnt/')], [])
        self.assertNotIn('+ write', out)

    def service_path(self, name):
        with open(os.path.join(self.home, f'.config/systemd/user/avalon-{name}.service')) as f:
            line, = [l for l in f.read().splitlines() if l.startswith('Environment="PATH=')]
        return line[len('Environment="PATH='):-1].split(':')

    def session_path(self, value):
        """The PATH line of `systemctl --user show-environment`, exactly as systemd prints it."""
        with open(os.path.join(self.tmp, 'environment'), 'w') as f:
            f.write(f'LANG=C\nPATH={value}\nXPATH=/wrong\n')
        _stub(self.bin, 'systemctl', f'[ "$2" != show-environment ] || cat "{self.tmp}/environment"')

    def test_linux_services_read_a_path_that_systemd_escaped(self):
        home = self.home
        self.session_path(rf"$'{home}/.cargo/bin:/mnt/c/Program Files/nodejs:{home}/it\'s mine:{home}/tab\there:{home}/bell\001:{home}/a\\b:/usr/bin'")
        self.run_install('Linux')
        for name in ('scheduler', 'usage'):
            mine = [p for p in self.service_path(name) if p.startswith((home + '/', '/mnt/'))]
            self.assertEqual(mine, [f'{home}/.cargo/bin', f"{home}/it's mine", home + r'/a\\b'])  # a unit escapes the backslash

    def test_linux_services_leave_out_windows_disks_mounted_elsewhere(self):
        _stub(self.bin, 'mount', """cat <<'E'
/dev/sda1 on / type ext4 (rw,relatime)
C:\\ on /win/c type 9p (rw,noatime,aname=drvfs;path=C:\\;uid=1000,trans=fd)
D: on /win/my disk type drvfs (rw,noatime)
E""")
        user_bin = os.path.join(self.home, 'bin')
        self.session_path(f"$'/win/c/Windows/System32:/win/my disk/bin:/win/c:/win/cargo/bin:{user_bin}'")
        self.run_install('Linux')
        for name in ('scheduler', 'usage'):
            path = self.service_path(name)
            self.assertEqual([p for p in path if p.startswith(('/win/', self.home + '/'))], ['/win/cargo/bin', user_bin], path)

    def test_linux_services_keep_a_system_folder_with_a_cli_at_the_end(self):
        """`npm install -g` as administrator puts codex in /usr/local/bin: that must not move it before the folders of the user."""
        user_bin = os.path.join(self.home, 'bin')
        self.session_path(f'/usr/local/bin:{user_bin}')
        with open(SCRIPT) as f:
            text = f.read()
        fake = os.path.join(self.tmp, 'install.sh')
        with open(fake, 'w') as f:           # the test cannot write to /usr/local/bin: only the lookup of codex is replaced
            f.write(text.replace('p="$(command -v "$cli" || true)"', 'p="$(command -v "$cli" || true)"; [ "$cli" != codex ] || p=/usr/local/bin/codex'))
        self.assertNotEqual(text, open(fake).read())
        self.run_install('Linux', script=fake)
        for name in ('scheduler', 'usage'):
            path = self.service_path(name)
            self.assertEqual(path.count('/usr/local/bin'), 1, path)
            self.assertLess(path.index(user_bin), path.index('/usr/local/bin'))

    def test_macos_services_find_node_outside_the_codex_folder(self):
        """Codex starts through `env node`: with only the PATH in the plist it must still run."""
        import plistlib
        cli, node = os.path.join(self.home, '.local/bin'), os.path.join(self.tmp, 'node only')
        os.makedirs(cli), os.makedirs(node)
        _stub(node, 'node', 'echo "node ran $1"')
        _stub(cli, 'claude', 'exit 0'), _stub(cli, 'agy', 'exit 0')      # this host's own folders must not come first
        _stub(cli, 'python3', f'exec {shutil.which("python3")} "$@"')
        with open(os.path.join(cli, 'codex'), 'w') as f:
            f.write('#!/usr/bin/env node\n')
        os.chmod(os.path.join(cli, 'codex'), 0o755)
        _stub(self.bin, 'uname', 'echo Darwin')
        root = os.path.join(self.home, 'avalon')
        for dirs in ([cli, node], [cli]):
            env = {'HOME': self.home, 'PATH': os.pathsep.join([self.bin, *dirs, os.environ['PATH']]), 'LANG': 'C'}
            subprocess.run(['sh', SCRIPT, '--repo', self.repo(), '--dir', root], env=env, capture_output=True, timeout=120, check=True)
            for name in ('scheduler', 'usage'):
                with open(os.path.join(self.home, f'Library/LaunchAgents/dev.avalon.{name}.plist'), 'rb') as f:
                    path = plistlib.load(f)['EnvironmentVariables']['PATH']
                self.assertEqual(path.split(':').count('/opt/homebrew/bin'), 1)     # there even when node was not found
                if node in dirs:
                    r = subprocess.run(['codex'], env={'PATH': path}, capture_output=True, text=True, timeout=60)
                    self.assertEqual((r.returncode, r.stdout.split()[:2]), (0, ['node', 'ran']), r.stderr)

    def run_raw(self, *args, path=(), system='Linux', cwd=None, **more):
        _stub(self.bin, 'uname', f'echo {system}')
        env = {'HOME': self.home, 'PATH': os.pathsep.join([self.bin, *path, os.environ['PATH']]), 'LANG': 'C', **more}
        return subprocess.run(['sh', SCRIPT, '--repo', self.repo(), *args], env=env, cwd=cwd, capture_output=True, text=True, timeout=120)

    def plists(self):
        import plistlib
        out = {}
        for name in ('scheduler', 'usage', 'quest-events', 'site'):
            with open(os.path.join(self.home, f'Library/LaunchAgents/dev.avalon.{name}.plist'), 'rb') as f:
                out[name] = plistlib.load(f)['EnvironmentVariables']
        return out

    def test_macos_services_use_the_packages_of_the_python3_in_the_terminal(self):
        mine = os.path.join(self.tmp, 'my python')
        subprocess.run(['python3', '-m', 'venv', '--without-pip', mine], check=True, timeout=120)
        site = subprocess.run([mine + '/bin/python3', '-c', 'import sysconfig; print(sysconfig.get_path("purelib"))'], check=True, capture_output=True, text=True).stdout.strip()
        with open(os.path.join(site, 'only_in_mine.py'), 'w') as f:
            f.write('found = 1\n')
        for path, cwd in ((['bin'], mine), ([''], mine + '/bin'), ([mine + '/bin'], None)):       # as in PATH=.venv/bin:$PATH
            r = self.run_raw(system='Darwin', path=path, cwd=cwd, CDPATH=mine)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual({e['PATH'].split(':')[0] for e in self.plists().values()}, {mine + '/bin'})
        own = os.path.join(self.home, '.local/share/avalon/venv/bin')
        test = ['python3', '-c', 'import only_in_mine']
        self.assertNotEqual(subprocess.run([own + '/python3', *test[1:]], capture_output=True).returncode, 0)
        for name, env in self.plists().items():
            with self.subTest(service=name):
                dirs = env['PATH'].split(':')
                self.assertEqual((dirs[0], dirs[-1], dirs.count(own)), (mine + '/bin', own, 1))
                r = subprocess.run(['/usr/bin/env', *test], env={'PATH': env['PATH']}, capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_linux_units_are_byte_for_byte_the_ones_before_the_macos_changes(self):
        """The sum was taken from the script of 2026-12-31, when the scheduler and the usage service got the PATH of the user. A wanted change of a Linux unit changes it here too."""
        import hashlib
        for cli in ('claude', 'codex', 'agy'):
            _stub(self.bin, cli, 'exit 0')
        r = self.run_raw(HTTPS_PROXY='http://proxy.example.invalid:3128', SSL_CERT_FILE='/nowhere.pem')
        self.assertEqual((r.returncode, 'HTTPS_PROXY' in r.stdout, 'SSL_CERT_FILE' in r.stdout), (0, False, False), r.stderr)
        units = os.path.join(self.home, '.config/systemd/user')
        self.assertEqual(len(os.listdir(units)), 7)
        text = ''.join(f'== {n}\n' + open(os.path.join(units, n)).read() for n in sorted(os.listdir(units))).replace(self.tmp, '/T')
        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), '8f9d4ca50c5c54f691bc3707ad89c7494113488d7c8ba1021c6faf848bab19a2', text)

    def test_no_user_bus_skips_services_and_prints_manual_start(self):
        _stub(self.bin, 'systemctl', f'echo "systemctl $*" >> "{self.log}"; echo "Failed to connect to bus: No medium found" >&2; exit 1')
        d = os.path.join(self.home, "it's here")
        r = self.run_raw('--dir', d, '--port', '8791')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn('Failed to connect', r.stderr)
        self.assertIn('services skipped', r.stdout)
        self.assertEqual(self.calls().splitlines(), ['systemctl --user show-environment'])
        self.assertNotIn('.config/systemd', ' '.join(self.files()))
        steps = [l.strip() for l in r.stdout.splitlines() if 'HUB_WEB_PORT=8791' in l or 'who --due' in l]
        self.assertEqual(len(steps), 4, r.stdout)              # site, quota, scheduler, and setup
        self.assertIn(' doctor --port 8791', r.stdout)
        self.assertIn(' open --port 8791 ', r.stdout.splitlines()[-1])
        out = subprocess.run(['sh', '-c', steps[0].replace('HUB_WEB_PORT=8791 ', 'printf "%s\\n" ')], capture_output=True, text=True).stdout
        self.assertEqual(out.splitlines(), [d + '/venv/bin/python3', d + '/core/hub-web/server.py'])     # paths stay complete in a pasted command

    def test_option_without_value_is_one_plain_line(self):
        for args in (['--port'], ['--dir'], ['--port', '--dry-run'], ['--port', '']):
            r = self.run_raw(*args)
            self.assertEqual((r.returncode, r.stdout), (2, ''), args)
            self.assertEqual(r.stderr.splitlines()[0], f'install.sh: {args[0]} needs a value')

    def test_avalon_command_is_linked_only_when_the_folder_is_on_path(self):
        bin_dir, core = os.path.join(self.home, '.local/bin'), os.path.join(self.home, '.local/share/avalon/core')
        out = self.run_raw('--no-services').stdout
        self.assertFalse(os.path.lexists(bin_dir + '/avalon'))
        self.assertIn(f'  {core}/bin/avalon setup', out)
        self.assertNotIn('ln -s', out)
        for want in ('ln -sf', 'avalon command exists'):       # not done again the second time
            out = self.run_raw('--no-services', path=[bin_dir]).stdout
            self.assertIn(want, out)
            self.assertIn('\n  avalon setup', out)
            self.assertEqual(os.readlink(bin_dir + '/avalon'), core + '/bin/avalon')
        os.remove(bin_dir + '/avalon'), _stub(bin_dir, 'avalon', 'echo mine')
        out = self.run_raw('--no-services', path=[bin_dir]).stdout
        self.assertIn('left alone', out)
        self.assertIn(f'  {core}/bin/avalon setup', out)
        self.assertIn('echo mine', open(bin_dir + '/avalon').read())

    def test_diverged_install_folder_is_explained_and_left_alone(self):
        self.run_install('Linux', '--no-services')
        core = os.path.join(self.home, '.local/share/avalon/core')
        env = dict(os.environ, HOME=self.home, **{f'GIT_{w}_{k}': v for w in ('AUTHOR', 'COMMITTER') for k, v in (('NAME', 't'), ('EMAIL', 't@example.invalid'))})
        git = lambda d, *a: subprocess.run(['git', '-C', d, *a], check=True, env=env, capture_output=True, text=True).stdout.strip()  # noqa: E731
        git(core, 'commit', '-q', '--allow-empty', '-m', 'mine')
        self.assertEqual(self.run_raw('--no-services').returncode, 0)       # own commits, nothing new to get: no problem
        git(self.repo(), 'commit', '-q', '--allow-empty', '-m', 'next')
        mine = git(core, 'rev-parse', 'HEAD')
        r = self.run_raw('--no-services')
        self.assertEqual((r.returncode, git(core, 'rev-parse', 'HEAD')), (1, mine))
        self.assertIn('has 1 commit(s) that are not in the public version, and 1 new', r.stderr)
        self.assertNotIn('fatal', r.stdout + r.stderr)
        merge, back = [l.strip() for l in r.stderr.splitlines() if ' merge ' in l or ' reset ' in l]
        for command in (back, merge):                               # both printed commands work, and the next run updates
            git(core, 'reset', '-q', '--hard', mine)
            subprocess.run(['sh', '-c', command], check=True, env=env, capture_output=True)
            self.assertEqual(self.run_raw('--no-services').returncode, 0)
            git(core, 'merge-base', '--is-ancestor', git(self.repo(), 'rev-parse', 'HEAD'), 'HEAD')
            git(core, 'merge-base', '--is-ancestor', mine, 'my-changes' if command == back else 'HEAD')

    def test_wording_matches_setup(self):
        import setup_cli
        out = self.run_raw('--dry-run').stdout
        self.assertNotIn('project folder', out)
        bins = {v[2] for v in setup_cli.VENDORS}
        looked = {l.split(': ')[1].split()[0] for l in out.splitlines() if 'AI CLI: ' in l}
        self.assertEqual(looked, {'claude', 'codex', 'agy'})
        self.assertLessEqual(looked, bins)

    def test_site_loads_without_third_party_crypto(self):
        code = ("import sys; sys.modules['cryptography'] = None; sys.path.insert(0, sys.argv[1]); "
                "import access; print(access.verify('a.b.c')[0])")
        r = subprocess.run(['python3', '-c', code, os.path.join(_util.CORE, 'hub-web')],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), 'None')

    def test_cut_at_any_line_after_first_does_nothing_and_exits_nonzero(self):
        lines = open(SCRIPT).readlines()
        self.assertEqual((lines[0], lines[1], lines[-1]), ('#!/bin/sh\n', '{\n', '}\n'))
        _stub(self.bin, 'uname', 'echo Linux')
        env, repo, cut = {'HOME': self.home, 'PATH': self.bin + os.pathsep + os.environ['PATH'], 'LANG': 'C'}, self.repo(), os.path.join(self.tmp, 'cut.sh')
        for k in range(2, len(lines)):
            open(cut, 'w').writelines(lines[:k])
            self.assertNotEqual(subprocess.run(['sh', cut, '--repo', repo], env=env, capture_output=True, timeout=30).returncode, 0, f'cut at {k}')
        self.assertEqual((self.files(), self.calls()), ([], ''))

    def test_piped_inside_foreign_git_project_ignores_and_leaves_it_untouched(self):
        foreign = os.path.join(self.tmp, 'foreign')
        g_env = dict(os.environ, **{f'GIT_{w}_{k}': v for w in ('AUTHOR', 'COMMITTER') for k, v in (('NAME', 'f'), ('EMAIL', 'f@example.invalid'))})
        git = lambda d, *a: subprocess.run(['git', '-C', d, *a], check=True, env=g_env, capture_output=True, text=True).stdout  # noqa: E731
        subprocess.run(['git', 'init', '-q', '-b', 'main', foreign], check=True)
        open(os.path.join(foreign, 'install.sh'), 'w').write('#!/bin/sh\necho foreign\n')
        git(foreign, 'add', 'install.sh'), git(foreign, 'commit', '-q', '-m', 'foreign')
        git(foreign, 'remote', 'add', 'origin', 'https://example.invalid/foreign.git')
        before, body = git(foreign, 'rev-parse', 'HEAD'), open(SCRIPT).read()
        _stub(self.bin, 'uname', 'echo Linux')
        env = {'HOME': self.home, 'PATH': self.bin + os.pathsep + os.environ['PATH'], 'LANG': 'C'}
        sh_in = lambda *a: subprocess.run(['sh', *a], input=body, cwd=foreign, env=env, capture_output=True, text=True, timeout=120)  # noqa: E731
        r = sh_in()
        self.assertTrue(r.returncode != 0 and 'no repository URL' in r.stderr and not self.files())
        dry = sh_in('-s', '--', '--dry-run')
        self.assertTrue(dry.returncode == 0 and 'git clone <repository-url>' in dry.stdout and 'foreign.git' not in dry.stdout)
        self.assertEqual(sh_in('-s', '--', '--repo', self.repo(), '--no-services').returncode, 0)
        self.assertEqual((git(foreign, 'status', '--porcelain'), git(foreign, 'rev-parse', 'HEAD')), ('', before))
        own = os.path.join(self.tmp, 'own')
        subprocess.run(['git', 'clone', '-q', self.repo(), own], check=True)
        shutil.copy(SCRIPT, os.path.join(own, 'install.sh'))
        direct = subprocess.run(['sh', 'install.sh', '--dry-run', '--dir', os.path.join(self.home, 'direct')],
                                cwd=own, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(direct.returncode, 0, direct.stderr)
        self.assertIn(f'git clone {self.repo()}', direct.stdout)

    def test_installs_newest_release_tag_or_edge_and_prints_version(self):
        src = os.path.join(self.tmp, 'tagged')
        g_env = dict(os.environ, **{f'GIT_{w}_{k}': v for w in ('AUTHOR', 'COMMITTER') for k, v in (('NAME', 't'), ('EMAIL', 't@example.invalid'))})
        git = lambda d, *a: subprocess.run(['git', '-C', d, *a], check=True, env=g_env, capture_output=True, text=True).stdout.strip()  # noqa: E731
        subprocess.run(['git', 'init', '-q', '-b', 'main', src], check=True)
        commits = {}
        for name in ('v0.1.0', 'v0.2.0', 'v0.10.0', 'v0.11.0-rc1', 'edge-only'):
            open(os.path.join(src, 'VER'), 'w').write(name)
            git(src, 'add', 'VER'), git(src, 'commit', '-q', '-m', name)
            commits[name] = git(src, 'rev-parse', 'HEAD')
            if name != 'edge-only':
                git(src, 'tag', name)
        _stub(self.bin, 'uname', 'echo Linux')
        env = {'HOME': self.home, 'PATH': self.bin + os.pathsep + os.environ['PATH'], 'LANG': 'C'}
        run = lambda *a: subprocess.run(['sh', SCRIPT, '--repo', src, '--no-services', *a], env=env, capture_output=True, text=True, timeout=120)  # noqa: E731
        core = os.path.join(self.home, '.local/share/avalon/core')
        r = run()
        self.assertEqual((r.returncode, git(core, 'rev-parse', 'HEAD')), (0, commits['v0.10.0']), r.stderr)
        self.assertIn('(version: v0.10.0)', r.stdout)
        edge_sha = git(src, 'rev-parse', '--short', 'HEAD')
        for extra, d in (([], core), (['--dir', os.path.join(self.home, 'edge-fresh')], os.path.join(self.home, 'edge-fresh/core'))):
            re = run('--edge', *extra)
            self.assertEqual((re.returncode, git(d, 'rev-parse', 'HEAD')), (0, commits['edge-only']), re.stderr)
            self.assertIn(f'(version: main ({edge_sha}))', re.stdout)

    def test_avalon_uninstall_on_both_systems(self):
        src, g_env = os.path.join(self.tmp, 'full-src'), dict(os.environ, **{f'GIT_{w}_{k}': v for w in ('AUTHOR', 'COMMITTER') for k, v in (('NAME', 't'), ('EMAIL', 't@example.invalid'))})
        subprocess.run(['git', 'init', '-q', '-b', 'main', src], check=True), os.makedirs(os.path.join(src, 'bin'))
        shutil.copy2(os.path.join(_util.CORE, 'bin/avalon'), os.path.join(src, 'bin/avalon'))
        shutil.copytree(os.path.join(_util.CORE, 'orchestration'), os.path.join(src, 'orchestration'), ignore=shutil.ignore_patterns('__pycache__'))
        subprocess.run(['git', '-C', src, 'add', '-A'], check=True), subprocess.run(['git', '-C', src, 'commit', '-q', '-m', 'cli'], check=True, env=g_env)
        for system in ('Linux', 'Darwin'):
            with self.subTest(system=system):
                shutil.rmtree(self.home), os.makedirs(self.home), open(self.log, 'w').close(), _stub(self.bin, 'uname', f'echo {system}')
                bin_dir = os.path.join(self.home, '.local/bin')
                env = {'HOME': self.home, 'PATH': os.pathsep.join([bin_dir, self.bin, os.environ['PATH']]), 'LANG': 'C'}
                subprocess.run(['sh', SCRIPT, '--repo', src], env=env, check=True, capture_output=True, timeout=120)
                for extra in ('.local/share/avalon/worktrees/wt-1/f', '.cache/avalon-cpu-slots/slot-0.lock', '.cache/avalon-verify/ok', '.config/avalon/private/settings/projects.json'):
                    p = os.path.join(self.home, extra)
                    os.makedirs(os.path.dirname(p), exist_ok=True), open(p, 'w').write('x')
                open(self.log, 'w').close()
                link = os.path.join(bin_dir, 'avalon')
                no = subprocess.run([link, 'uninstall'], input='n\n', env=env, capture_output=True, text=True, timeout=60)
                self.assertTrue(no.returncode == 0 and '[y/N]' in no.stdout and 'nothing changed' in no.stdout and not self.calls())
                yes = subprocess.run([link, 'uninstall'], input='y\n', env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(yes.returncode, 0, yes.stderr)
                calls = self.calls()
                if system == 'Linux':
                    self.assertTrue('systemctl --user disable --now avalon-scheduler.timer avalon-usage.timer avalon-quest-events.timer avalon-site.service' in calls and 'systemctl --user daemon-reload' in calls)
                    self.assertIn('systemctl --user stop avalon-scheduler.service avalon-usage.service avalon-quest-events.service', calls)
                    self.assertFalse(os.path.exists(os.path.join(self.home, '.config/systemd/user/avalon-site.service')) or os.path.exists(os.path.join(self.home, '.config/systemd/user/avalon-quest-events.timer')))
                else:
                    self.assertIn(f'launchctl bootout gui/{os.getuid()}/dev.avalon.site', calls)
                    self.assertIn(f'launchctl bootout gui/{os.getuid()}/dev.avalon.quest-events', calls)
                    self.assertFalse(os.path.exists(os.path.join(self.home, 'Library/LaunchAgents/dev.avalon.site.plist')) or os.path.exists(os.path.join(self.home, 'Library/LaunchAgents/dev.avalon.quest-events.plist')) or os.path.exists(os.path.join(self.home, 'Library/Logs/avalon')))
                for gone in ('.local/share/avalon/core', '.local/share/avalon/venv', '.local/share/avalon/worktrees', '.local/bin/avalon', '.cache/avalon-cpu-slots', '.cache/avalon-verify'):
                    self.assertFalse(os.path.lexists(os.path.join(self.home, gone)), gone)
                for stayed in ('.config/avalon/paths.json', '.config/avalon/private/settings/projects.json', '.local/share/avalon/state/local-token'):
                    self.assertTrue(os.path.exists(os.path.join(self.home, stayed)), stayed)
                self.assertTrue(os.path.join(self.home, '.config/avalon') in yes.stdout and os.path.join(self.home, '.local/share/avalon/state') in yes.stdout)


    def test_measuring_job_on_both_install_paths(self):
        import plistlib
        doc = open(os.path.join(_util.CORE, 'docs/install.md'), encoding='utf-8').read()
        self.assertIn('avalon-quest-events.timer', doc)
        self.assertIn('dev.avalon.quest-events', doc)
        sched = open(os.path.join(_util.CORE, 'hub-web/avalon/schedules.py'), encoding='utf-8').read()
        self.assertIn("'avalon-quest-events.timer'", sched)
        root = os.path.join(self.home, '.local/share/avalon')
        py, script = os.path.join(root, 'venv/bin/python3'), os.path.join(root, 'core/orchestration/quest_events.py')
        for system in ('Linux', 'Darwin'):
            with self.subTest(system=system):
                shutil.rmtree(self.home), os.makedirs(self.home), open(self.log, 'w').close()
                self.run_install(system)
                if system == 'Linux':
                    unit = open(os.path.join(self.home, '.config/systemd/user/avalon-quest-events.service')).read().splitlines()
                    timer = open(os.path.join(self.home, '.config/systemd/user/avalon-quest-events.timer')).read()
                    self.assertIn(f'ExecStart="{py}" "{script}" sync', unit)
                    self.assertIn('OnUnitActiveSec=2min', timer)
                    self.assertIn('enable --now avalon-scheduler.timer avalon-usage.timer avalon-quest-events.timer avalon-site.service', self.calls())
                else:
                    with open(os.path.join(self.home, 'Library/LaunchAgents/dev.avalon.quest-events.plist'), 'rb') as f:
                        pl = plistlib.load(f)
                    self.assertEqual(pl['ProgramArguments'], [py, script, 'sync'])
                    self.assertEqual(pl['StartInterval'], 120)
                    self.assertTrue(pl['RunAtLoad'])


if __name__ == '__main__':
    unittest.main()
