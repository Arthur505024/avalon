"""`avalon uninstall` must refuse where the program itself says the edition is private, also without a paths.json."""
import _util  # noqa: F401  temporary HOME first
import os, tempfile, unittest
from unittest import mock

import avalon_cli
import paths


class PrivateHost(unittest.TestCase):
    def setUp(self):
        self.home, fake = self.enterContext(tempfile.TemporaryDirectory()), self.enterContext(tempfile.TemporaryDirectory())
        self.calls = os.path.join(fake, 'calls')
        for cmd in ('systemctl', 'launchctl'):
            with open(os.path.join(fake, cmd), 'w') as f:
                f.write(f'#!/bin/sh\necho "$*" >> "{self.calls}"\n')
            os.chmod(os.path.join(fake, cmd), 0o755)
        self.enterContext(mock.patch.dict(os.environ, {'HOME': self.home, 'PATH': fake + os.pathsep + os.environ['PATH']}))
        for rel in ('.config/systemd/user/avalon-scheduler.timer', '.config/avalon/private/settings/a.json', '.cache/avalon-cpu-slots/s',
                    '.local/share/avalon/goal-files/ab'):
            os.makedirs(os.path.dirname(os.path.join(self.home, rel)), exist_ok=True)
            with open(os.path.join(self.home, rel), 'w') as f:
                f.write('x')

    def files(self):
        return sorted(os.path.join(d, f) for d, _, fs in os.walk(self.home) for f in fs)

    def test_no_paths_file_and_the_default_edition(self):
        before = self.files()
        self.assertEqual(paths.get('EDITION'), 'private')
        for purge in (False, True):
            with self.subTest(purge=purge), self.assertRaises(avalon_cli.Refused):
                avalon_cli.uninstall(purge=purge, yes=True)
        self.assertEqual(self.files(), before)
        self.assertFalse(os.path.exists(self.calls), 'a service was stopped')


if __name__ == '__main__':
    unittest.main()
