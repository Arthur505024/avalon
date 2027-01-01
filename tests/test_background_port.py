"""Which copies of the site run the background sweep (avalon/edition.py runs_background)."""
import _util  # noqa: F401  moves HOME first
import unittest
from unittest.mock import patch

import server
from avalon import edition


class BackgroundSweep(unittest.TestCase):
    def runs(self, port, installed=False, demo=False, test=False):
        with patch.object(edition, 'INSTALLED', installed), patch.object(edition, 'DEMO', demo):
            return edition.runs_background(port, test)

    def test_installed_copy_on_another_port(self):
        self.assertTrue(self.runs(9000, installed=True))
        self.assertTrue(self.runs(8790, installed=True))

    def test_second_copy_on_this_host_demo_and_test_site_stay_quiet(self):
        self.assertTrue(self.runs(8790))
        self.assertFalse(self.runs(9000))
        self.assertFalse(self.runs(9000, installed=True, demo=True))
        self.assertFalse(self.runs(9000, installed=True, test=True))

    def test_the_site_asks_this_rule(self):
        with open(server.__file__, encoding='utf-8') as f:
            main = f.read().split("if __name__ == '__main__':")[1]
        self.assertIn('if edition.runs_background(PORT, TEST_MODE):', main)
        self.assertLess(main.index('runs_background'), main.index('target=housekeeper'))


if __name__ == '__main__':
    unittest.main()
