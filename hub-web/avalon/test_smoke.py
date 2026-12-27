try:
    import _util  # noqa: F401  when run from tests/: HOME is already a temporary folder
except ImportError:
    pass
import os
import unittest
import avalon


class SmokeTest(unittest.TestCase):
    def test_package_location(self):
        pkg_dir = os.path.dirname(os.path.abspath(avalon.__file__))
        self.assertEqual(os.path.basename(pkg_dir), 'avalon')
        self.assertEqual(os.path.basename(os.path.dirname(pkg_dir)), 'hub-web')


if __name__ == '__main__':
    unittest.main()
