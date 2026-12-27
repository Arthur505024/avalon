import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from avalon import security


class SecurityTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.watched = self.home / 'watched.txt'
        self.watched.write_bytes(b'watched')
        self.integrity = self.home / 'integrity.json'
        self.enterContext(mock.patch.dict(os.environ, HOME=str(self.home)))
        self.enterContext(mock.patch.multiple(
            security,
            CORE=str(self.home / 'core'),
            INTEGRITY=str(self.integrity),
            WATCH_GLOBS=['~/*.txt', '~/missing', '~/directory'],
            _sec={'t': 0, 'v': None},
        ))
        (self.home / 'directory').mkdir()

    @unittest.skipUnless((Path(__file__).resolve().parents[2] / 'orchestration' / 'fixperms.py').exists(), 'not in this copy: orchestration/fixperms.py')
    def test_perms_imports_fixperms_without_server(self):
        web = Path(__file__).resolve().parents[1]
        code = """
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch
from avalon import config

config.CORE = sys.argv[1]
from avalon import security

assert 'fixperms' not in sys.modules
with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '')):
    security.perms_now()
assert Path(sys.modules['fixperms'].__file__) == Path(config.CORE) / 'orchestration' / 'fixperms.py'
"""
        result = subprocess.run(
            [sys.executable, '-B', '-c', code, str(web.parent)],
            cwd=self.home, env={'HOME': str(self.home), 'PYTHONPATH': str(web)},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_hashes_only_existing_files(self):
        self.assertEqual(security._hashes(), {
            str(self.watched): hashlib.sha256(b'watched').hexdigest()[:16],
        })

    def test_security_returns_changed_watched_and_perms(self):
        with mock.patch.object(security, 'read_json', return_value=None), \
             mock.patch.object(security, 'perms_now', return_value=[]):
            result = security.security()

        self.assertEqual(result['changed'], [])
        self.assertEqual(result['watched'], 1)
        self.assertEqual(result['perms'], [])

    def test_review_writes_integrity_and_invalidates_cache(self):
        security._sec['t'] = 123
        with mock.patch.object(security.time, 'time', return_value=456):
            message, details = security.act_security_reviewed('reviewer', {})

        self.assertEqual(json.loads(self.integrity.read_text()), {
            'reviewed_at': 456,
            'by': 'reviewer',
            'files': security._hashes(),
        })
        self.assertEqual(security._sec['t'], 0)
        self.assertEqual(message, 'Marked 1 watched files as reviewed')
        self.assertEqual(details, {'files': 1})
