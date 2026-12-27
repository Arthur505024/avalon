"""config_store: place of the settings repository, reading order, refusal of secrets, commit messages, paths.json; no change, no commit."""
import _util  # noqa: F401
import json, os, shutil, subprocess, tempfile, threading, unittest
from unittest.mock import patch

import config_store as cs
import paths


def log(root):
    return subprocess.run(['git', '-C', root, 'log', '--format=%s'], capture_output=True, text=True).stdout.split('\n')[:-1]


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class ConfigStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, 'private')
        p = patch.dict(os.environ, {'AVALON_PRIVATE': self.root})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.default = os.path.join(self.tmp, 'engine-default.json')
        with open(self.default, 'w') as f:
            json.dump({'v': 'engine'}, f)

    def test_default_location_and_paths_json(self):
        with patch.dict(os.environ):
            del os.environ['AVALON_PRIVATE']
            self.assertEqual(paths.get('PRIVATE'), os.path.expanduser('~/.config/avalon/private'))
            cfg = os.path.expanduser(paths.CONFIG)
            os.makedirs(os.path.dirname(cfg), exist_ok=True)
            with open(cfg, 'w') as f:
                json.dump({'PRIVATE': self.root + '-cfg'}, f)
            try:
                self.assertEqual(paths.get('PRIVATE'), self.root + '-cfg')
                self.assertEqual(cs.settings_dir(), os.path.join(self.root + '-cfg', 'settings'))
            finally:
                os.remove(cfg)
        self.assertEqual(paths.get('PRIVATE'), self.root)

    def test_settings_dir_is_git_repo_with_identity(self):
        d = cs.settings_dir()
        self.assertEqual(d, os.path.join(self.root, 'settings'))
        self.assertTrue(os.path.isdir(os.path.join(self.root, '.git')))
        name = subprocess.run(['git', '-C', self.root, 'config', '--local', 'user.name'], capture_output=True, text=True)
        self.assertEqual(name.stdout.strip(), cs.IDENTITY[0])

    def test_clone_without_identity_commits_and_failed_commit_rolls_back(self):
        cs.write('m.json', {'a': 1}, 'arthur', 'seed')
        home = os.path.join(self.tmp, 'home')
        os.makedirs(home)
        clone = os.path.join(home, 'private')
        env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
        env.update(HOME=home, XDG_CONFIG_HOME=home, GIT_CONFIG_NOSYSTEM='1')
        subprocess.run(['git', 'clone', '-q', self.root, clone], check=True, env=env)
        with patch.dict(os.environ, {'AVALON_PRIVATE': clone, 'HOME': home, 'XDG_CONFIG_HOME': home, 'GIT_CONFIG_NOSYSTEM': '1'}):
            self.assertTrue(cs.write('m.json', {'a': 2}, 'tune', 'after restore'))
            self.assertEqual(log(clone)[0], 'tune: after restore')
            with patch.object(cs, '_git', side_effect=lambda r, *a: (_ for _ in ()).throw(
                    subprocess.CalledProcessError(1, 'git')) if 'commit' in a else subprocess.run(
                    ['git', '-C', r, *a], capture_output=True, text=True, check=True, env=env)):
                with self.assertRaises(subprocess.CalledProcessError):
                    cs.write('m.json', {'a': 3}, 'tune', 'will fail')
            with open(os.path.join(clone, 'settings', 'm.json')) as f:
                self.assertEqual(json.load(f), {'a': 2})

    def test_precedence(self):
        self.assertEqual(cs.read('m.json', self.default), {'v': 'engine'})
        self.assertTrue(cs.write('m.json', {'v': 'mine'}, 'arthur', 'try it'))
        self.assertEqual(cs.read('m.json', self.default), {'v': 'mine'})
        self.assertEqual(cs.read('missing.json', os.path.join(self.tmp, 'nope.json'), {}), {})

    def test_commit_message_mode_and_only_that_file(self):
        stray = os.path.join(cs.settings_dir(), 'stray.json')
        with open(stray, 'w') as f:
            f.write('{}')
        cs.write('m.json', {'a': 1}, 'tune', 'hourly adjust')
        self.assertEqual(log(self.root), ['tune: hourly adjust'])
        self.assertEqual(os.stat(cs.path('m.json')).st_mode & 0o777, 0o600)
        files = subprocess.run(['git', '-C', self.root, 'ls-files'], capture_output=True, text=True).stdout.split()
        self.assertEqual(files, ['settings/m.json'])

    def test_identical_write_makes_no_commit(self):
        cs.write('m.json', {'a': 1}, 'web', 'first')
        self.assertFalse(cs.write('m.json', {'a': 1}, 'web', 'again'))
        cs.write('m.json', {'a': 2}, 'web', 'second')
        self.assertEqual(log(self.root), ['web: second', 'web: first'])

    def test_tune_style_commit_message(self):
        cs.write('model-tuning.json', {'adjustments': []}, 'ai: tune', 'added weak claude/write sonnet->opus (too weak)')
        self.assertEqual(log(self.root), ['ai: tune: added weak claude/write sonnet->opus (too weak)'])

    def test_secret_refused_without_writing(self):
        fake = 'AK' + 'IA' + 'Q' * 16          # put together at run time, so the source never holds the full text
        with self.assertRaises(ValueError):
            cs.write('m.json', {'k': fake}, 'web', 'oops')
        self.assertFalse(os.path.exists(cs.path('m.json')))
        self.assertEqual(log(self.root), [])

    def test_without_git_still_writes(self):
        with patch.object(cs.shutil, 'which', return_value=None):
            self.assertTrue(cs.write('m.json', {'a': 1}, 'web', 'no git'))
        self.assertFalse(os.path.isdir(os.path.join(self.root, '.git')))
        self.assertEqual(cs.read('m.json', self.default), {'a': 1})

    def test_engine_keys_added_later_reach_read_engine(self):
        eng = os.path.realpath(os.path.join(self.tmp, 'engine'))
        os.makedirs(eng)
        ep = os.path.join(eng, 'projects.json')

        def put(obj):
            with open(ep, 'w') as f:
                json.dump(obj, f)
        put({'core': {'test': 'run.sh', 'test_timeout_s': 900, 'default_allowed': ['a'], 'build': 'make'}, '_doc': 'x'})
        with patch.multiple(cs, ENGINE=eng, ENGINE_FILES=('projects.json',)), \
                patch.dict(os.environ, {'AVALON_STATE': os.path.join(self.tmp, 'state')}):
            self.assertEqual(cs.read_engine('projects.json', ep)['core']['test_timeout_s'], 900)   # first read: copied into settings
            cs.write('projects.json', {'core': {'test': 'mine.sh', 'test_timeout_s': 900, 'default_allowed': []}}, 'arthur', 'own')
            put({'core': {'test': 'run.sh', 'test_timeout_s': 'auto', 'default_allowed': ['a', 'b'], 'build': 'make',
                          'size_budget': {'max_lines': 1500}}, 'other': {'test': 't.sh'}, '_note': 'y'})
            with self.assertLogs('avalon.settings', 'WARNING') as logs:
                got = cs.read_engine('projects.json', ep)
            self.assertEqual(got, {'core': {'test': 'mine.sh', 'test_timeout_s': 900, 'default_allowed': [],   # the owner's value stays as it is
                                            'build': 'make', 'size_budget': {'max_lines': 1500}}, 'other': {'test': 't.sh'}})
            self.assertIn('core.size_budget', logs.output[0])
            self.assertIn('other', logs.output[0])
            with self.assertNoLogs('avalon.settings', 'WARNING'):          # logged once per key
                self.assertEqual(cs.read_engine('projects.json', ep), got)
            with open(cs.path('projects.json')) as f:                       # the copy itself is not rewritten
                self.assertNotIn('size_budget', json.load(f)['core'])

    def test_owner_save_without_new_key_still_gets_engine_default(self):
        eng = os.path.realpath(os.path.join(self.tmp, 'engine'))
        os.makedirs(eng)
        ep = os.path.join(eng, 'projects.json')
        with open(ep, 'w') as f:
            json.dump({'core': {'test': 'run.sh'}}, f)
        with patch.multiple(cs, ENGINE=eng, ENGINE_FILES=('projects.json',)), \
                patch.dict(os.environ, {'AVALON_STATE': os.path.join(self.tmp, 'state')}):
            cs.read_engine('projects.json', ep)                             # an old copy without test_timeout_s
            with open(ep, 'w') as f:
                json.dump({'core': {'test': 'run.sh', 'test_timeout_s': 'auto'}}, f)
            self.assertEqual(cs.read_engine('projects.json', ep)['core']['test_timeout_s'], 'auto')
            cs.write('projects.json', {'core': {'test': 'mine.sh'}}, 'arthur', 'only changed the test command')
            got = cs.read_engine('projects.json', ep)['core']
        self.assertEqual(got, {'test': 'mine.sh', 'test_timeout_s': 'auto'})   # still auto after saving, not back to 900 seconds

    def test_concurrent_reads_warn_once_per_key(self):
        n = 8
        gate = threading.Barrier(n)

        def go():
            gate.wait()
            cs.fill_missing('projects.json', {'core': {}}, {'core': {'test_timeout_s': 'auto'}})
        with patch.dict(os.environ, {'AVALON_STATE': os.path.join(self.tmp, 'state')}), \
                self.assertLogs('avalon.settings', 'WARNING') as logs:
            ts = [threading.Thread(target=go) for _ in range(n)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual(len([o for o in logs.output if 'core.test_timeout_s' in o]), 1)

    def test_fill_missing_merges_nested_dicts_only(self):
        with patch.dict(os.environ, {'AVALON_STATE': os.path.join(self.tmp, 'state')}):
            got = cs.fill_missing('n.json', {'a': {'b': 1}, 'l': [1], 's': None},
                                  {'a': {'b': 2, 'c': {'d': 3}}, 'l': [1, 2], 's': 5, 'n': 0})
        self.assertEqual(got, {'a': {'b': 1, 'c': {'d': 3}}, 'l': [1], 's': None, 'n': 0})
        self.assertEqual(cs.fill_missing('n.json', [1], {'a': 1}), [1])

    def test_bad_name(self):
        with self.assertRaises(ValueError):
            cs.write('../x.json', {}, 'web', 'escape')


if __name__ == '__main__':
    unittest.main()
