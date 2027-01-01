"""The one place for settings, orchestration/paths.py: defaults, environment, settings file, HOME; no hardcoded path in the scheduler modules."""
import _util  # noqa: F401  replaces HOME first
import importlib.util, json, os, re, shutil, socket, sys, tempfile, unittest
from unittest import mock

import paths

D = paths.DEFAULTS
ST, WTS = D['STATE'][2:], D['WORKTREES'][2:]   # without the leading ~/


def _clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith('AVALON_') or k == 'AVALON_TESTS_RUNNING'}
    env.update(extra)
    return mock.patch.dict(os.environ, env, clear=True)


class Paths(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix='avalon-paths-home-')
        self.addCleanup(shutil.rmtree, self.home, True)

    def write_config(self, data):
        d = os.path.join(self.home, '.config', 'avalon')
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, 'paths.json'), 'w') as f:
            json.dump(data, f)

    def test_defaults(self):
        with _clean_env(HOME=self.home):
            root = os.path.expanduser(D['ROOT'])
            self.assertEqual(paths.ROOT, root)
            self.assertEqual(paths.CORE, os.path.expanduser(D['CORE']) or os.path.join(root, 'core'))
            self.assertEqual(paths.STATUS, os.path.expanduser(D['STATUS']) or os.path.join(root, 'status'))
            self.assertEqual(paths.STATE, os.path.join(self.home, ST))
            self.assertEqual(paths.WORKTREES, os.path.join(self.home, WTS))
            self.assertEqual(paths.OWNER_HOME, os.path.expanduser(D['OWNER_HOME']))

    def test_env_overrides(self):
        with _clean_env(HOME=self.home, AVALON_STATE='/tmp/x-state', AVALON_CORE='/tmp/x-core'):
            self.assertEqual(paths.STATE, '/tmp/x-state')
            self.assertEqual(paths.CORE, '/tmp/x-core')

    def test_config_file_and_env_wins(self):
        self.write_config({'STATE': '/tmp/cfg-state', 'STATUS': '~/st'})
        with _clean_env(HOME=self.home):
            self.assertEqual(paths.STATE, '/tmp/cfg-state')
            self.assertEqual(paths.STATUS, os.path.join(self.home, 'st'))
        with _clean_env(HOME=self.home, AVALON_STATE='/tmp/env-state'):
            self.assertEqual(paths.STATE, '/tmp/env-state')

    def test_bad_config_stops_with_the_file_name(self):
        os.makedirs(os.path.join(self.home, '.config', 'avalon'))
        with open(os.path.join(self.home, '.config', 'avalon', 'paths.json'), 'w') as f:
            f.write('{not json')
        with _clean_env(HOME=self.home):
            with self.assertRaisesRegex(paths.PathsError, 'paths.json'):
                paths.get('STATE')
        with _clean_env(HOME=self.home, AVALON_STATE='/tmp/env-state'):
            self.assertEqual(paths.STATE, '/tmp/env-state')      # a variable needs no file

    def test_home_change_follows(self):
        other = tempfile.mkdtemp(prefix='avalon-paths-other-')
        self.addCleanup(shutil.rmtree, other, True)
        with _clean_env(HOME=self.home):
            a = paths.STATE
        with _clean_env(HOME=other):
            b = paths.STATE
        self.assertEqual(a, os.path.join(self.home, ST))
        self.assertEqual(b, os.path.join(other, ST))

    def test_core_not_from_file_location(self):
        d = tempfile.mkdtemp(prefix='avalon-paths-copy-')
        self.addCleanup(shutil.rmtree, d, True)
        shutil.copy(paths.__file__, d)
        spec = importlib.util.spec_from_file_location('paths_copy', os.path.join(d, 'paths.py'))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        with _clean_env(HOME=self.home):
            want = os.path.expanduser(D['CORE']) or os.path.join(os.path.expanduser(D['ROOT']), 'core')
            self.assertEqual(m.CORE, want)
            self.assertEqual(paths.CORE, want)

    def test_unknown_name(self):
        with self.assertRaises(AttributeError):
            paths.NOPE

    def test_four_modules_have_no_hardcoded_paths(self):
        with open(os.path.join(_util.CORE, 'orchestration', 'scheduler.json')) as f:
            pats = [re.compile(p) for p in json.load(f)['hardcode_guard']['patterns']]
        for name in ('scheduler', 'quest_runner', 'requests', 'decide'):
            with open(os.path.join(_util.CORE, 'orchestration', f'{name}.py')) as f:
                text = f.read()
            self.assertEqual(sum(len(p.findall(text)) for p in pats), 0, name)


class HostModule(unittest.TestCase):
    """paths_host.py (values of one machine) is laid over the neutral defaults when it exists; otherwise only the defaults count."""
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix='avalon-paths-host-')
        self.addCleanup(shutil.rmtree, self.home, True)

    def load(self, host):
        """Load a fresh copy of paths: host=None means that paths_host does not exist, otherwise it is its HOST_DEFAULTS."""
        fake = None
        if host is not None:
            fake = type(sys)('paths_host')
            fake.HOST_DEFAULTS = host
        spec = importlib.util.spec_from_file_location('paths_reload', paths.__file__)
        m = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {'paths_host': fake}):
            spec.loader.exec_module(m)
        return m

    def test_present_overlays_host_values(self):
        host = {'ROOT': '/fixture/root', 'STATE': '~/fixture-state', 'ORIGIN': 'https://site.example',
                'TRADING_BOT': 'sample-bot', 'LOCAL_MODEL': 'sample:1b'}
        m = self.load(host)
        self.assertEqual(m.DEFAULTS, {**m.NEUTRAL, **host})
        with _clean_env(HOME=self.home):
            for key, value in host.items():
                self.assertEqual(m.get(key), os.path.expanduser(value), key)

    def test_absent_uses_neutral_defaults(self):
        m = self.load(None)
        self.assertEqual(m.DEFAULTS, m.NEUTRAL)
        with _clean_env(HOME=self.home):
            root = os.path.join(self.home, 'avalon')
            self.assertEqual(m.ROOT, root)
            self.assertEqual(m.CORE, os.path.join(root, 'core'))
            self.assertEqual(m.STATUS, os.path.join(root, 'status'))
            self.assertEqual(m.ENGINE, os.path.join(root, 'engine'))
            self.assertEqual(m.OWNER_HOME, self.home)
            self.assertEqual((m.ORIGIN, m.TRADING_BOT, m.LOCAL_MODEL), ('', '', ''))
            self.assertTrue(m.STATE.startswith(self.home + os.sep))
        with _clean_env(HOME=self.home, AVALON_CORE='/tmp/x-core'):
            self.assertEqual(m.CORE, '/tmp/x-core')

    def test_neutral_defaults_have_no_host_paths(self):
        with open(os.path.join(_util.CORE, 'orchestration', 'scheduler.json')) as f:
            pats = [re.compile(p) for p in json.load(f)['hardcode_guard']['patterns']]
        bad = [(k, v) for k, v in self.load(None).NEUTRAL.items() if any(p.search(str(v)) for p in pats)]
        self.assertEqual(bad, [])

    def load_site_config(self, paths_mod):
        """Load a fresh copy of hub-web/avalon/config.py with the given paths module (the loaded one is not touched)."""
        f = os.path.join(_util.CORE, 'hub-web', 'avalon', 'config.py')
        spec = importlib.util.spec_from_file_location('site_config_reload', f)
        m = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {'paths': paths_mod}):
            spec.loader.exec_module(m)
        return m

    def test_site_origin_falls_back_to_local_port(self):
        neutral = self.load(None)
        with _clean_env(HOME=self.home, HUB_WEB_PORT='8123'):
            self.assertEqual(self.load_site_config(neutral).ORIGIN, 'http://127.0.0.1:8123')
        with _clean_env(HOME=self.home, HUB_WEB_PORT='8123', AVALON_ORIGIN='https://site.example/'):
            self.assertEqual(self.load_site_config(neutral).ORIGIN, 'https://site.example')

    def test_unknown_host_keys_ignored(self):
        m = self.load({'ROOT': '/tmp/r', 'BOGUS': 'x'})
        self.assertNotIn('BOGUS', m.DEFAULTS)
        with _clean_env(HOME=self.home):
            self.assertEqual(m.CORE, '/tmp/r/core')


def _proc_row(addr, port, state, uid):
    return f' 0: {addr}:{port:04X} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000 {uid} 0 1'


class Listener(unittest.TestCase):
    """The token is offered only when this account is the one listening on the site port."""

    def test_proc_table_keeps_loopback_listeners_only(self):
        port, me = 2345, os.getuid()
        other = me + 1
        text = 'sl local rem st tx rx tr tm uid timeout inode\n' + '\n'.join((
            _proc_row('0100007F', port, '0A', me),          # 127.0.0.1
            _proc_row('00000000', port, '0A', me),          # 0.0.0.0
            _proc_row('0101A8C0', port, '0A', other),       # another interface does not receive this port's loopback traffic
            _proc_row('0100007F', port, '01', other),       # not LISTEN
            _proc_row('0100007F', port + 1, '0A', other),
        )) + '\n'
        self.assertEqual(paths._proc_uids(text, port, False), {me})
        v6 = 'sl local rem st tx rx tr tm uid timeout inode\n' + '\n'.join((
            _proc_row('0' * 32, port, '0A', me),
            _proc_row('00000000000000000000000001000000', port, '0A', me),
            _proc_row('0000000000000000FFFF00000100007F', port, '0A', me),
            _proc_row('20010DB800000000000000000100007F', port, '0A', other),
        )) + '\n'
        self.assertEqual(paths._proc_uids(v6, port, True), {me})
        self.assertEqual(paths._proc_uids(text, port, False) | {other}, {me, other})

    def test_ss_and_lsof_parse_the_listening_account(self):
        sample = '\n'.join((
            'LISTEN 0 5 127.0.0.1:2345 0.0.0.0:* uid:1003 ino:1',
            'LISTEN 0 5 10.0.0.5:2345 0.0.0.0:* uid:4 ino:2',
            'LISTEN 0 5 [::1]:2345 [::]:* uid:1003 ino:3',
            'LISTEN 0 5 [::ffff:127.0.0.1]:2345 [::]:* uid:1003 ino:5',
            'LISTEN 0 5 *:22 0.0.0.0:* uid:0 ino:4',
        )) + '\n'
        with mock.patch.object(paths.subprocess, 'run', return_value=mock.Mock(stdout=sample, returncode=0)):
            self.assertEqual(paths._ss_uids(2345), {1003})
        missing = 'LISTEN 0 5 0.0.0.0:2345 0.0.0.0:* ino:1\n'
        with mock.patch.object(paths.subprocess, 'run', return_value=mock.Mock(stdout=missing, returncode=0)):
            self.assertEqual(paths._ss_uids(2345), {-1})
        me = os.getuid()
        with mock.patch.object(paths.subprocess, 'run', return_value=mock.Mock(stdout=f'p1\nu{me}\n', returncode=0)):
            self.assertEqual(paths._lsof_uids(2345), {me})
        with mock.patch.object(paths.subprocess, 'run', return_value=mock.Mock(stdout=f'p1\nu{me + 1}\n', returncode=0)):
            self.assertEqual(paths._lsof_uids(2345), {me + 1})
        with mock.patch.object(paths.subprocess, 'run', return_value=mock.Mock(stdout='p1\nunot-a-uid\n', returncode=0)):
            self.assertEqual(paths._lsof_uids(2345), {-1})

    def test_unreadable_proc_uses_ss_and_darwin_uses_lsof(self):
        with mock.patch.object(paths.os, 'uname', return_value=mock.Mock(sysname='Linux')):
            with mock.patch('builtins.open', side_effect=OSError):
                with mock.patch.object(paths, '_ss_uids', return_value={7}) as ss:
                    self.assertEqual(paths._listen_uids(9), {7})
                    ss.assert_called_once_with(9)
        with mock.patch.object(paths.os, 'uname', return_value=mock.Mock(sysname='Darwin')):
            with mock.patch.object(paths, '_lsof_uids', return_value={1}) as lsof:
                self.assertEqual(paths._listen_uids(9), {1})
                lsof.assert_called_once_with(9)

    def test_live_loopback_listener_is_ours_and_a_closed_port_is_down(self):
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        sock.listen(1)
        self.addCleanup(sock.close)
        self.assertEqual(paths.listener_state(sock.getsockname()[1]), 'ours')
        closed = socket.socket()
        closed.bind(('127.0.0.1', 0))
        port = closed.getsockname()[1]
        closed.close()
        self.assertEqual(paths.listener_state(port), 'down')
        self.assertEqual(paths.listener_state('nope'), 'down')
        self.assertEqual(paths.listener_state(0), 'down')
        try:
            v6 = socket.socket(socket.AF_INET6)
            v6.bind(('::1', 0))
            v6.listen(1)
        except OSError:
            v6 = None
        if v6 is not None:
            self.addCleanup(v6.close)
            self.assertEqual(paths.listener_state(v6.getsockname()[1]), 'ours')


if __name__ == '__main__':
    unittest.main()
