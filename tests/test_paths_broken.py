"""A typo in ~/.config/avalon/paths.json must stop Avalon, not move it to another, empty state folder."""
import _util
import json, os, shutil, subprocess, sys, tempfile, unittest
from unittest import mock

CORE = _util.CORE
ORCH = os.path.join(CORE, 'orchestration')
sys.path.insert(0, f'{CORE}/skills/dispatch')
import claude_sandbox as cs  # noqa: E402

SHOW = f'import sys; sys.path.insert(0, {ORCH!r}); import paths; print(paths.get(sys.argv[1]))'
BAD = {'{"STATE": "/x",\n "EDITION": "public",}': 'line 2', '': 'line 1', '["a"]': 'line 1', 'null': 'line 1', b'{"STATE": "\xff"}': 'position 11'}


class BrokenPathsFile(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp(prefix='avalon-paths-broken-'))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.conf = os.path.join(self.home, '.config', 'avalon', 'paths.json')
        os.makedirs(os.path.dirname(self.conf))
        self.write(next(iter(BAD)))

    def write(self, text):
        with open(self.conf, 'wb') as f:
            f.write(text if isinstance(text, bytes) else text.encode())

    def run_py(self, *args, **extra):
        env = {'HOME': self.home, 'PATH': '/usr/bin:/bin', 'PYTHONDONTWRITEBYTECODE': '1', **extra}
        return subprocess.run([sys.executable, *args], capture_output=True, text=True, env=env, timeout=60)

    def files(self):
        return sorted(os.path.join(r, n) for r, ds, fs in os.walk(self.home) for n in ds + fs)

    def stops(self, place, *args, **extra):
        was = self.files()
        r = self.run_py(*args, **extra)
        self.assertEqual((r.returncode, r.stderr.count('\n')), (1, 1), r.stdout + r.stderr)
        self.assertIn(self.conf, r.stderr)
        self.assertIn(place, r.stderr)
        self.assertEqual(self.files(), was, 'something was written')

    def test_commands_stop_with_one_line(self):
        for text, place in BAD.items():
            self.write(text)
            for args in (('scheduler.py', 'tick', '--shadow'), ('avalon_cli.py', 'get', 'quests'), ('doctor.py',)):
                with self.subTest(text=text, args=args):
                    self.stops(place, f'{ORCH}/{args[0]}', *args[1:])

    def test_a_variable_for_one_path_does_not_hide_the_broken_file(self):
        for args in (('scheduler.py', 'tick', '--shadow'), ('avalon_cli.py', 'get', 'quests'), ('doctor.py',)):
            with self.subTest(args=args):
                self.stops('line 2', f'{ORCH}/{args[0]}', *args[1:], AVALON_STATE=f'{self.home}/s')

    def test_a_fresh_install_gets_no_file_at_all(self):
        """The install folder is in the home here, without __pycache__, and Python may write one: nothing may appear, also not in the git folder."""
        core = os.path.join(self.home, 'core')
        for d in ('orchestration', 'skills/dispatch', 'bin'):
            shutil.copytree(f'{CORE}/{d}', f'{core}/{d}', ignore=shutil.ignore_patterns('__pycache__'))
        subprocess.run(['git', 'init', '-q', core], check=True, timeout=60)
        for text, place in (('[]', 'line 1'), (next(iter(BAD)), 'line 2')):
            self.write(text)
            for args in (('scheduler.py', 'tick'), ('avalon_cli.py', 'get', 'quests'), ('doctor.py',), ('setup_cli.py', '--yes', '--no-demo'),
                         ('avalon_update.py', '--auto-patch', 'on'), ('avalon_update.py', '--check')):
                with self.subTest(text=text, args=args):
                    self.stops(place, f'{core}/orchestration/{args[0]}', *args[1:], PYTHONDONTWRITEBYTECODE='')
        os.remove(self.conf)            # without the file the command works, and Python keeps its cache as before
        r = self.run_py(f'{core}/orchestration/avalon_update.py', '--auto-patch', 'on', PYTHONDONTWRITEBYTECODE='')
        self.assertEqual((r.returncode, r.stdout), (0, 'automatic patch updates: on\n'), r.stderr)
        self.run_py(f'{core}/orchestration/avalon_cli.py', 'get', 'quests', PYTHONDONTWRITEBYTECODE='')
        self.assertTrue(os.path.isdir(f'{core}/orchestration/__pycache__'))

    def test_setup_and_the_site_stop_too(self):
        self.stops('line 2', f'{ORCH}/setup_cli.py', '--yes', '--no-demo')
        self.stops('line 2', f'{CORE}/hub-web/server.py', HUB_WEB_PORT='1')      # port 1: could not listen anyway

    def test_edition_is_never_private_and_a_variable_wins(self):
        self.stops('line 2', '-c', SHOW, 'EDITION')
        self.assertEqual(self.run_py('-c', SHOW, 'EDITION', AVALON_EDITION='public').stdout, 'public\n')
        self.assertEqual(self.run_py('-c', SHOW, 'EDITION', AVALON_DEMO=f'{self.home}/demo').stdout, 'public\n')

    def test_no_file_or_an_empty_folder_is_fine(self):
        os.remove(self.conf)
        want = os.path.join(self.home, _util.STATE_REL) + '\n'
        self.assertEqual(self.run_py('-c', SHOW, 'STATE').stdout, want)
        shutil.rmtree(os.path.join(self.home, '.config'))
        self.assertEqual(self.run_py('-c', SHOW, 'STATE').stdout, want)

    def test_the_worker_sandbox_hides_the_folder_and_shows_no_empty_file(self):
        self.write(json.dumps({'STATE': f'{self.home}/mine'}))
        wt = os.path.join(self.home, 'wt')
        for d in (wt, f'{self.home}/mine', f'{self.home}/.claude'):
            os.makedirs(d)
        with mock.patch.dict(os.environ, {'HOME': self.home}):
            args = cs.bwrap_args(wt, self.home, 'bwrap')
        self.assertIn(('--tmpfs', self.home), list(zip(args, args[1:])))       # an empty home: the file is missing in there
        self.assertEqual([x for x in args if x.startswith(f'{self.home}/.config')], [], 'something is mounted on the settings folder')


if __name__ == '__main__':
    unittest.main()
