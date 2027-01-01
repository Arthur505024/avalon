"""install.sh after a run that was cut off (full disk, killed git, removed Python, offline, launchd that refuses):
the next run repairs it or says what is wrong; it never calls half an install installed."""
import _util  # noqa: F401
import os, subprocess, unittest

import test_install_script

GIT = '/usr/bin/git' if os.path.exists('/usr/bin/git') else 'git'


class Repair(unittest.TestCase):
    _t = test_install_script.InstallScript
    setUp, run_raw, calls, files = _t.setUp, _t.run_raw, _t.calls, _t.files

    def repo(self):
        src = os.path.join(self.tmp, 'src')
        if not os.path.isdir(src):
            env = dict(os.environ, **{f'GIT_{w}_{k}': v for w in ('AUTHOR', 'COMMITTER') for k, v in (('NAME', 't'), ('EMAIL', 't@example.invalid'))})
            subprocess.run(['git', 'init', '-q', '-b', 'main', src], check=True)
            with open(os.path.join(src, 'code.py'), 'w') as f:
                f.write('# whole file\n' * 9000)
            subprocess.run(['git', '-C', src, 'add', '-A'], check=True)
            subprocess.run(['git', '-C', src, 'commit', '-q', '-m', 'v'], check=True, env=env)
            subprocess.run(['git', '-C', src, 'tag', 'v0.1.0'], check=True)
        return src

    @property
    def core(self):
        return os.path.join(self.home, '.local/share/avalon/core')

    def whole(self):
        with open(os.path.join(self.core, 'code.py')) as a, open(os.path.join(self.repo(), 'code.py')) as b:
            return a.read() == b.read()

    def git_stub(self, on_clone):
        test_install_script._stub(self.bin, 'git', f'case " $* " in *" clone "*) {on_clone};; esac\nexec {GIT} "$@"')

    def test_full_disk_during_the_first_clone(self):
        self.repo()
        # git ignores SIGXFSZ's default here: the file limit makes the write fail like a full disk does
        self.git_stub(f"trap '' XFSZ; ulimit -f 40; exec {GIT} \"$@\"")
        r = self.run_raw('--no-services')
        self.assertNotEqual(r.returncode, 0, r.stdout)
        self.assertIn('nothing was installed', r.stderr)
        self.assertFalse(os.path.exists(self.core))
        os.remove(os.path.join(self.bin, 'git'))
        r = self.run_raw('--no-services')
        self.assertEqual((r.returncode, self.whole()), (0, True), r.stderr)

    def test_half_copies_of_an_earlier_version_of_this_script(self):
        self.assertEqual(self.run_raw('--no-services').returncode, 0)
        with open(os.path.join(self.core, 'code.py'), 'w') as f:
            f.write('# wh')                                               # cut off, and git had no time to write its index
        os.rename(os.path.join(self.core, '.git/index'), os.path.join(self.core, '.git/index.lock'))   # kill -9 leaves the lock
        r = self.run_raw('--no-services')
        self.assertEqual((r.returncode, self.whole()), (0, True), r.stderr)      # was: "= version v0.1.0"
        subprocess.run(['rm', '-rf', self.core], check=True)
        subprocess.run(['git', 'init', '-q', self.core], check=True)      # what a git killed during the download leaves
        r = self.run_raw('--no-services')
        self.assertEqual((r.returncode, self.whole()), (0, True), r.stderr)
        self.assertNotIn('ambiguous argument', r.stderr)

    def test_venv_whose_python_is_gone(self):
        self.assertEqual(self.run_raw('--no-services').returncode, 0)
        py = os.path.join(self.home, '.local/share/avalon/venv/bin/python3')
        os.remove(py), os.symlink(os.path.join(self.tmp, 'removed-python'), py)
        r = self.run_raw('--no-services')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(subprocess.run([py, '-c', '']).returncode, 0)
        self.assertIn('= venv exists', self.run_raw('--no-services').stdout)

    def test_offline_second_run_says_so(self):
        self.assertEqual(self.run_raw('--no-services').returncode, 0)
        self.assertNotIn('could not ask', self.run_raw('--no-services').stdout)
        os.rename(self.repo(), self.repo() + '-away')
        env = {'HOME': self.home, 'PATH': self.bin + os.pathsep + os.environ['PATH'], 'LANG': 'C'}
        r = subprocess.run(['sh', test_install_script.SCRIPT, '--no-services'], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('for a newer version: staying on the one that is here', r.stdout)

    def test_offline_without_a_release_ends_with_0_too(self):
        src = self.repo()
        subprocess.run(['git', '-C', src, 'tag', '-d', 'v0.1.0'], check=True, capture_output=True)
        self.assertEqual(self.run_raw('--no-services').returncode, 0)
        subprocess.run(['git', '-C', self.core, 'remote', 'set-url', 'origin', src + '-away'], check=True)
        r = self.run_raw('--no-services')                                 # on a branch: pull would ask the network again
        self.assertEqual((r.returncode, r.stdout.count('could not ask')), (0, 1), r.stderr)
        self.assertNotIn('fatal', r.stderr)

    def test_offline_after_edge_keeps_the_newer_code(self):
        env = dict(os.environ, **{f'GIT_{w}_{k}': 't@example.invalid' for w in ('AUTHOR', 'COMMITTER') for k in ('NAME', 'EMAIL')})
        commit = lambda d: subprocess.run(['git', '-C', d, 'commit', '-q', '--allow-empty', '-m', 'x'], check=True, env=env)  # noqa: E731
        head = lambda: subprocess.check_output(['git', '-C', self.core, 'rev-parse', 'HEAD'])  # noqa: E731
        commit(self.repo())
        self.assertEqual(self.run_raw('--no-services', '--edge').returncode, 0)
        url = 'https://' + 'me:hidden-word' + '@127.0.0.1:1/x.git'        # a sign-in in the address is never printed
        subprocess.run(['git', '-C', self.core, 'remote', 'set-url', 'origin', url], check=True)
        for own in (False, True):
            if own:                                                       # own commits beside a release that was fetched earlier
                subprocess.run(['git', '-C', self.core, 'reset', '-q', '--hard', 'v0.1.0^{commit}'], check=True)
                subprocess.run(['git', '-C', self.core, 'tag', 'v0.2.0', 'origin/main'], check=True)
                commit(self.core)
            before = head()
            r = self.run_raw()
            self.assertEqual((r.returncode, r.stderr, head()), (0, '', before))
            self.assertNotIn('hidden-word', r.stdout)
        os.remove(os.path.join(self.core, '.git/HEAD'))                   # not complete: cloned again from that address
        r = subprocess.run(['sh', test_install_script.SCRIPT, '--repo', url], capture_output=True, text=True, timeout=120,
                           env={'HOME': self.home, 'PATH': self.bin + os.pathsep + os.environ['PATH'], 'LANG': 'C'})
        self.assertEqual((r.returncode, 'git clone' in r.stdout, 'hidden-word' in r.stdout + r.stderr), (1, True, False))

    def test_two_first_runs_at_once(self):
        flag = os.path.join(self.tmp, 'second-ran')
        script = f'sh {test_install_script.SCRIPT} --no-services --repo {self.repo()}'
        # while the first one clones, a whole second run goes by; then one that is killed in its clone
        self.git_stub(f'[ -e {flag} ] || {{ touch {flag}; {script} >/dev/null || exit 9; }}')
        r = self.run_raw('--no-services')
        self.assertEqual((r.returncode, self.whole()), (1, True), r.stdout)
        self.assertIn('another run', r.stderr)
        self.assertEqual([n for n in os.listdir(self.core) + os.listdir(os.path.dirname(self.core)) if '.new' in n], [])
        subprocess.run(['rm', '-rf', self.core, flag], check=True)
        self.git_stub(f'if [ -e {flag} ]; then for d; do :; done; mkdir -p "$d/.git"; kill -9 $PPID; exit 9; fi; touch {flag}; {script}')
        r = self.run_raw('--no-services')
        self.assertEqual((r.returncode, self.whole()), (0, True), r.stderr)

    def test_macos_over_ssh_goes_on_and_shows_how_to_start_by_hand(self):
        test_install_script._stub(self.bin, 'launchctl', f'echo "launchctl $*" >> "{self.log}"; case "$1" in print) exit 113;; '
                                  'bootstrap) echo "Bootstrap failed: 125" >&2; exit 125;; esac')
        r = self.run_raw(system='Darwin')
        self.assertEqual(r.returncode, 0, r.stderr)
        for name in ('scheduler', 'usage', 'site'):
            self.assertTrue(os.path.exists(os.path.join(self.home, f'Library/LaunchAgents/dev.avalon.{name}.plist')), name)
        self.assertIn('Next steps:', r.stdout)
        self.assertIn('scheduler.py tick; sleep 60', r.stdout)
        test_install_script._stub(self.bin, 'launchctl', '[ "$1" != kickstart ]')      # loaded, but the restart is refused
        r = self.run_raw(system='Darwin')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('did not take dev.avalon.site', r.stdout)


if __name__ == '__main__':
    unittest.main()
