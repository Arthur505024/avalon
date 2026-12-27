try:
    import _util  # noqa: F401  when run from tests/: HOME is already a temporary folder
except ImportError:
    pass
import gzip
import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from avalon import util


class UtilTest(unittest.TestCase):
    def test_audit_writes_one_private_json_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / 'state'
            path = state_dir / 'audit.jsonl'
            detail = {'unit': 'avalon-example.service'}
            with (mock.patch.object(util, 'AUDIT', path),
                  mock.patch.object(util, 'STATE_DIR', state_dir),
                  mock.patch.object(util.time, 'time', return_value=1234.5)):
                util.audit('avalon', 'self-heal', detail, True, '已修復')

            lines = path.read_text(encoding='utf-8').splitlines(keepends=True)
            self.assertEqual(len(lines), 1)
            self.assertTrue(lines[0].endswith('\n'))
            self.assertEqual(json.loads(lines[0]), {
                'ts': 1234, 'who': 'avalon', 'action': 'self-heal',
                'detail': detail, 'ok': True, 'msg': '已修復',
            })
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_write_json_atomic(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'nested' / 'state.json'
            util._write_json_atomic(path, {'text': '測試'}, ensure_ascii=False)
            self.assertEqual(path.read_text(), '{"text": "測試"}')
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            with self.assertRaises(TypeError):
                util._write_json_atomic(path, {'value': object()})
            self.assertEqual(util.read_json(path), {'text': '測試'})
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_rotate_jsonl(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'events.jsonl'
            old = b'{"id": 1}\n'
            recent = b'{"id": 2}\n{"id": 3}\n'
            path.write_bytes(old + recent)
            with mock.patch.object(util, 'STATE_DIR', tmp):
                util._rotate_jsonl(path, max_bytes=len(old + recent), keep_lines=2)
                self.assertEqual(path.read_bytes(), old + recent)
                self.assertFalse((Path(tmp) / 'archive').exists())
                util._rotate_jsonl(path, max_bytes=1, keep_lines=2)
            self.assertEqual(path.read_bytes(), recent)
            archive, = (Path(tmp) / 'archive').glob('events-*.jsonl.gz')
            with gzip.open(archive, 'rb') as stream:
                self.assertEqual(stream.read(), old)

    def test_parse_time(self):
        self.assertEqual(util.parse_time('2026-01-01T00:00:00Z'), 1767225600)
        self.assertEqual(util.parse_time('2026-01-01T08:00:00+08:00'), 1767225600)
        self.assertIsNone(util.parse_time('invalid'))

    def test_read_json_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(util.read_json(Path(tmp) / 'missing.json'))


if __name__ == '__main__':
    unittest.main()
