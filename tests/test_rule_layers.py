"""Loading of the rule layers (orchestration/rules/layers.py): core < default < edition < tuned < environment.
Each layer can switch, order and set values; a broken file is an empty layer with a note; core rules stay on; policy_hash follows the result."""
import _util  # noqa: F401  replaces HOME first
import json, os, shutil, tempfile, unittest
from unittest import mock

import environments
from rules import layers, outside


class TestRuleLayers(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)
        os.mkdir(os.path.join(self.d, 'ed'))
        self.write('default.json', {'rules': [{'id': 'a', 'params': {'n': 1}}, {'id': 'b'}, {'id': 'c'}]})

    def write(self, name, data):
        with open(os.path.join(self.d, name), 'w') as f:
            f.write(data if isinstance(data, str) else json.dumps(data))

    def load(self, edition=None):
        return layers.load({'rules': {'edition': edition}} if edition else {},
                           default_path=os.path.join(self.d, 'default.json'), edition_dir=os.path.join(self.d, 'ed'),
                           tuned_path=os.path.join(self.d, 'tuned.json'), env_path=os.path.join(self.d, 'env.json'),
                           core=(('core1', {}),))

    def ids(self, out):
        return [r.id for r in out['rules']]

    def params(self, out, rid):
        return next(r.params for r in out['rules'] if r.id == rid)

    def test_default_only(self):
        out = self.load()
        self.assertEqual(self.ids(out), ['core1', 'a', 'b', 'c'])
        self.assertEqual((out['notes'], out['refused']), ([], []))
        self.assertEqual(self.params(out, 'a'), {'n': 1})

    def test_edition_sets_params(self):
        self.write('ed/personal.json', {'rules': [{'id': 'a', 'params': {'m': 2}}]})
        out = self.load('personal')
        self.assertEqual(self.params(out, 'a'), {'n': 1, 'm': 2})
        self.assertEqual(out['edition'], 'personal')

    def test_tuned_disables_and_reorders(self):
        self.write('tuned.json', {'rules': [{'id': 'b', 'enabled': False}], 'order': ['c']})
        self.assertEqual(self.ids(self.load()), ['c', 'core1', 'a'])

    def test_environment_beats_tuned(self):
        self.write('tuned.json', {'rules': [{'id': 'b', 'enabled': False}, {'id': 'a', 'params': {'n': 5}}]})
        self.write('env.json', {'environments': {}, 'rules': {'rules': [{'id': 'b', 'enabled': True},
                                                                         {'id': 'a', 'params': {'n': 9}},
                                                                         {'id': 'quiet', 'params': {'h': [1, 2]}}]}})
        out = self.load()
        self.assertEqual(self.ids(out), ['core1', 'a', 'b', 'c', 'quiet'])
        self.assertEqual(self.params(out, 'a'), {'n': 9})

    def test_core_cannot_disable(self):
        self.write('ed/x.json', {'rules': [{'id': 'core1', 'enabled': False}]})
        self.write('env.json', {'rules': {'rules': [{'id': 'core1', 'enabled': False}]}})
        out = self.load('x')
        self.assertIn('core1', self.ids(out))
        self.assertEqual([(r['id'], r['layer']) for r in out['refused']], [('core1', 'edition'), ('core1', 'environment')])

    def test_missing_layers(self):
        os.remove(os.path.join(self.d, 'default.json'))
        out = self.load('nope')
        self.assertEqual(self.ids(out), ['core1'])
        self.assertEqual(len(out['notes']), 2)          # default and edition need a note when missing; tuned and environment are simply empty
        self.assertTrue(all('missing' in n for n in out['notes']))

    def test_broken_layers_fall_back(self):
        self.write('tuned.json', '{not json')
        self.write('env.json', {'rules': {'rules': [{'enabled': False}]}})
        self.write('ed/bad.json', ['wrong'])
        out = self.load('bad')
        self.assertEqual(self.ids(out), ['core1', 'a', 'b', 'c'])
        self.assertEqual([n.split(':')[0] for n in out['notes']], ['edition', 'tuned', 'environment'])
        self.assertEqual(self.load('../x')['notes'][0].split(':')[0], 'edition')

    def test_policy_hash_follows_merge(self):
        base = self.load()['policy_hash']
        self.assertEqual(self.load()['policy_hash'], base)
        self.write('env.json', {'rules': {'rules': [{'id': 'a', 'params': {'n': 2}}]}})
        self.assertNotEqual(self.load()['policy_hash'], base)

    def test_environment_layer_reads_the_same_settings_as_the_scheduler(self):
        os.mkdir(os.path.join(self.d, 'settings'))
        self.write('engine.json', {'rules': {'rules': [{'id': 'engine_only'}]}})
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_PRIVATE': self.d}))
        self.enterContext(mock.patch.object(environments, 'DEFAULT_PATH', os.path.join(self.d, 'engine.json')))
        mine = {'environments': {}, 'rules': {'rules': [{'id': 'mine'}]}}
        for own, want in ((None, ['engine_only']), (mine, ['mine']), ({'environments': {}}, ['engine_only']),
                          ({'environments': {}, 'rules': {'rules': []}}, []), ({'environments': {}, 'rules': {}}, []),
                          ('{broken', ['engine_only'])):                     # an explicit empty list: no rules; broken or missing: engine's copy
            if own is not None:
                self.write('settings/environments.json', own)
            specs = layers.load({}, tuned_path=os.path.join(self.d, 'none.json'))['specs']
            self.assertEqual([r['id'] for r in specs if r['layer'] == 'environment'], want, own)
            self.assertEqual([r['id'] for r in outside._env_rules()], want, own)
        self.write('settings/environments.json', {'rules': {'order': ['c']}})      # only an order given: use it, not the engine's copy
        specs = layers.load({}, default_path=os.path.join(self.d, 'default.json'), tuned_path=os.path.join(self.d, 'none.json'))['specs']
        self.assertEqual(specs[0]['id'], 'c')
        self.assertNotIn('engine_only', [r['id'] for r in specs])
        self.assertEqual(outside._env_rules(), [])

    def test_shipped_files_load_clean(self):
        out = layers.load(tuned_path=os.path.join(self.d, 'none.json'))
        self.assertEqual(out['notes'], [])
        self.assertEqual(out['edition'], 'personal')
        self.assertTrue({r for r, _ in layers.CORE_RULES} <= set(self.ids(out)))
        environments.load()                              # a top-level `rules` key does not affect the list of environments


if __name__ == '__main__':
    unittest.main()
