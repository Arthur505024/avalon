"""A half-written Backlog is never written back as empty: each writer raises and leaves it alone (review 12-24)."""
import _util  # noqa: F401  replaces HOME first
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import heal
import nightly
import rescue

SERVER = f'{_util.CORE}/hub-web/server.py'
TIDY = f'{_util.CORE}/orchestration/weekly-tidy.sh'
os.environ.pop('HUB_WEB_PORT', None)
srv = _util.load('avalon_server_wipe', SERVER)

FULL = {'tasks': [{'id': f't{i}', 'title': f'card {i}', 'status': 'paused' if i == 0 else 'todo'} for i in range(500)]}
INC = {'id': 'inc1', 'title': 'broken thing', 'status': 'open', 'kind': 'job'}


class TestBacklogWipe(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = os.path.join(self.tmp, 'tasks.json')
        self.enterContext(mock.patch.object(srv, 'BACKLOG', self.path))
        self.enterContext(mock.patch.object(heal, 'BACKLOG', self.path))

    def writers(self):
        return {
            'web': lambda: srv._backlog_write(lambda ts: ts.append({'id': 'new'})),
            'rescue': lambda: rescue._unpause(self.path, ['t0']),
            'heal.open_fix_card': lambda: heal.open_fix_card(dict(INC), {'cause': 'c', 'fix': 'f', 'files': []}, now=1000),
            'heal.backlog_add': lambda: heal.backlog_add(dict(INC), 'look at it', 'note'),
        }

    def test_truncated_file_raises_and_is_left_untouched(self):
        text = json.dumps(FULL, indent=1)
        for bad in (text[:len(text) // 2], '', '{}', '[]', '{"tasks": {}}'):
            for name, write in self.writers().items():
                with self.subTest(writer=name, content=bad[:12]):
                    with open(self.path, 'w') as f:
                        f.write(bad)
                    with self.assertRaises(ValueError):
                        write()
                    with open(self.path) as f:
                        self.assertEqual(f.read(), bad)

    def test_missing_file_starts_an_empty_backlog(self):
        for name, write in self.writers().items():
            with self.subTest(writer=name):
                if os.path.exists(self.path):
                    os.remove(self.path)
                with mock.patch.object(heal, '_admit', return_value={'admit': True}):
                    write()
                self.assertIsInstance(nightly.rjson(self.path)['tasks'], list)

    def test_good_file_keeps_every_card(self):
        nightly.wjson(self.path, FULL)
        self.assertEqual(rescue._unpause(self.path, ['t0']), ['t0'])
        srv._backlog_write(lambda ts: ts.append({'id': 'new'}))
        tasks = nightly.rjson(self.path)['tasks']
        self.assertEqual((len(tasks), tasks[0]['status'], tasks[-1]['id']), (501, 'todo', 'new'))

    def tidy(self, *args, env=None):
        return subprocess.run(['bash', TIDY, 'update', self.path, *args], capture_output=True, text=True,
                              env=dict(os.environ, **(env or {})), timeout=60)

    @_util.skipUnless('orchestration/weekly-tidy.sh')
    def test_weekly_tidy_update_on_a_temporary_file(self):
        cards = [dict(t) for t in FULL['tasks']]
        cards[7].update(title='Weekly tidy-up', status='done')
        nightly.wjson(self.path, {'tasks': cards})
        r = self.tidy('t7')
        self.assertEqual(r.returncode, 0, r.stderr)
        tasks = nightly.rjson(self.path)['tasks']
        self.assertEqual((len(tasks), tasks[7]['status']), (500, 'todo'))
        r = self.tidy('t7', '0', env={'AVALON_TIDY_OUT': json.dumps({'ok': True, 'reply': 'tidy list'})})
        self.assertEqual(r.returncode, 0, r.stderr)
        t7 = nightly.rjson(self.path)['tasks'][7]
        self.assertEqual((t7['status'], t7['last_run']['summary'], t7['last_run']['weekly']), ('review', 'tidy list', True))
        self.assertEqual([n for n in os.listdir(self.tmp) if n.endswith('.tmp')], [])

    def test_weekly_tidy_update_leaves_a_truncated_file_alone(self):
        half = json.dumps(FULL)[:1000]
        with open(self.path, 'w') as f:
            f.write(half)
        r = self.tidy('t7')
        self.assertNotEqual(r.returncode, 0)
        with open(self.path) as f:
            self.assertEqual(f.read(), half)


if __name__ == '__main__':
    unittest.main()
