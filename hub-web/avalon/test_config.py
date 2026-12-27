try:
    import _util  # noqa: F401  when run from tests/: HOME is already a temporary folder
except ImportError:
    pass
import os
import unittest

from avalon import config
import paths  # config has put orchestration on sys.path; the defaults come from there


class ConfigTest(unittest.TestCase):
    def test_paths(self):
        self.assertEqual(config.CORE, paths.CORE)
        self.assertEqual(os.path.basename(config.HERE), 'hub-web')
        self.assertEqual(config.STATE_DIR, paths.STATE)
        self.assertEqual(config.AUDIT, config.STATE_DIR + '/audit.jsonl')
        self.assertEqual(config.BACKLOG, paths.CORE + '/backlog/tasks.json')

    def test_test_mode_matches_env(self):
        expected = config.PORT != 8790 and len(os.environ.get('AVALON_TEST_OWNER') or '') >= 24
        self.assertEqual(config.TEST_MODE, expected)

    def test_state_files_under_state_dir(self):
        prefix = config.STATE_DIR + '/'
        names = (
            'SETTINGS_FILE', 'CRED_REGISTRY', 'INTEGRITY', 'HELPERS_FILE',
            'PROPOSALS_FILE', 'PROPOSALS_HISTORY', 'HUB_LOGINS', 'NIGHTLY_DIR',
            'DEVICES_FILE', 'TALK', 'UPLOADS', 'ARCHIVE_FILE',
            'QUEUE_EVENTS', 'SIGNIN_DIR',
        )
        for name in names:
            with self.subTest(name=name):
                self.assertTrue(getattr(config, name).startswith(prefix))


if __name__ == '__main__':
    unittest.main()
