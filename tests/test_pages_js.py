"""The inline script of every page must pass the syntax check, with the same function as the check after a deploy (checks.c_js).
Two cards can each add the same name to one page and pass their own tests, and the page breaks only after both are merged."""
import _util
import shutil
import sys
import unittest
from unittest import mock

sys.path.insert(0, f'{_util.CORE}/orchestration')
import checks


@unittest.skipUnless(shutil.which(checks.NODE) or shutil.which('node'), 'node is not installed')
class PagesParse(unittest.TestCase):
    def test_every_page_script_parses(self):
        with mock.patch.object(checks, 'CORE', _util.CORE):      # check the pages of this work copy, not of the main folder
            ok, detail = checks.c_js()
        self.assertTrue(ok, detail)


if __name__ == '__main__':
    unittest.main()
