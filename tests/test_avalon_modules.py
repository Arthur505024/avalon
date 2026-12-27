"""Bring the tests that live next to the modules (hub-web/avalon/test_*.py) into the same discover of tests/run.sh."""
import _util  # noqa: F401  must be first: replaces HOME and puts hub-web/ on sys.path
import glob
import importlib
import os
import subprocess
import sys
import unittest

AVALON_DIR = os.path.join(_util.CORE, 'hub-web', 'avalon')


def load_tests(loader, standard_tests, pattern):
    for path in sorted(glob.glob(os.path.join(AVALON_DIR, 'test_*.py'))):
        name = 'avalon.' + os.path.splitext(os.path.basename(path))[0]
        standard_tests.addTests(loader.loadTestsFromModule(importlib.import_module(name)))
    return standard_tests


class AvalonModuleIsolationTests(unittest.TestCase):
    def test_config_with_test_site_environment(self):
        # Name the file: otherwise run.sh loads every test file selected for the current change, which can take more than 30 seconds.
        result = subprocess.run(
            [os.path.join(_util.CORE, 'tests', 'run.sh'), 'tests/test_avalon_modules.py', '-k', 'ConfigTest'],
            env=_util.safe_env(os.environ['HOME'], HUB_WEB_PORT='8791',
                               AVALON_TEST_OWNER='a' * 32),
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stderr, r'Ran [1-9]\d* tests?')      # a filter that selects no test also returns 0

    def test_loading_avalon_tests_does_not_import_server(self):
        script = """
import sys
import unittest
from test_avalon_modules import load_tests

load_tests(unittest.TestLoader(), unittest.TestSuite(), 'test_*.py')
unexpected = {'server', 'decide', 'readiness'}.intersection(sys.modules)
if unexpected:
    raise SystemExit(f'Unexpected modules: {sorted(unexpected)}')
"""
        result = subprocess.run(
            [sys.executable, '-c', script],
            cwd=os.path.dirname(__file__), env=_util.safe_env(os.environ['HOME']),
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
