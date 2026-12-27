"""The registry of settings: default for a missing value, one commit per valid change; bad values, unknown keys and non-owners are refused."""
import _util  # noqa: F401
import os, shutil, subprocess, tempfile, unittest
from unittest.mock import patch

from rules import registry


def log(root):
    return subprocess.run(['git', '-C', root, 'log', '--format=%s'], capture_output=True, text=True).stdout.split('\n')[:-1]


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, 'private')
        p = patch.dict(os.environ, {'AVALON_PRIVATE': self.root, 'AVALON_STATE': os.path.join(self.tmp, 'state')})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_registry_fields(self):
        for s in registry.REGISTRY.values():
            self.assertEqual(set(s), {'key', 'type', 'choices', 'default', 'description', 'page'})
        self.assertEqual(registry.REGISTRY['approval_mode']['choices'], ['guarded', 'manual', 'model', 'auto'])
        self.assertEqual(registry.REGISTRY['matrix_auto']['page'], 'matrix')

    def test_default_when_missing(self):
        self.assertEqual(registry.get('approval_mode'), 'guarded')
        self.assertIs(registry.get('matrix_auto'), False)

    def test_valid_set_one_commit(self):
        self.assertTrue(registry.set('approval_mode', 'manual', 'arthur', 'be careful', owner=True))
        self.assertEqual(registry.get('approval_mode'), 'manual')
        self.assertEqual(log(self.root), ['arthur: be careful'])

    def test_bad_choice_refused(self):
        with self.assertRaises(ValueError):
            registry.set('approval_mode', 'yolo', 'arthur', 'x', owner=True)
        self.assertEqual(registry.get('approval_mode'), 'guarded')

    def test_non_owner_refused(self):
        with self.assertRaises(PermissionError):
            registry.set('approval_mode', 'auto', 'ai: x', 'x')
        self.assertEqual(registry.get('approval_mode'), 'guarded')

    def test_unknown_key_refused(self):
        with self.assertRaises(KeyError):
            registry.set('nope', 1, 'arthur', 'x', owner=True)
        with self.assertRaises(KeyError):
            registry.get('nope')


if __name__ == '__main__':
    unittest.main()
