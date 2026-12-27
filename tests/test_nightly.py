"""The helpers left in orchestration/nightly.py: Taipei time, the register of helpers, reading and writing the work list (update_task / queue).
quest_runner, requests and models still use its file tools, so the name stays. Fake times and temporary files; the live site and real state are
not touched."""
import _util  # noqa: F401  replaces HOME first (tests never touch real state)
import datetime
import json
import os
import shutil
import subprocess
import tempfile
import unittest

nightly = _util.load('nightly_under_test', f'{_util.CORE}/orchestration/nightly.py')


class Removed(unittest.TestCase):
    def test_round_logic_is_gone(self):
        for name in ('gate', 'day_gate', 'day_mark', 'run_turns', 'next_turn', 'choose_orchestrator', 'quota_gate', 'window',
                     'evening_window', 'summary_restore', 'DONE_MARKER'):
            self.assertFalse(hasattr(nightly, name), name)

    def test_round_files_are_gone(self):
        for name in ('nightly.sh', 'claude-turns.sh', 'day-prompt.md', 'nightly-prompt.md', 'request-prompt.md'):
            self.assertFalse(os.path.exists(os.path.join(_util.CORE, 'orchestration', name)), name)
        for name in ('avalon-day.timer', 'avalon-day.service', 'avalon-nightly.timer', 'avalon-nightly.service'):
            self.assertFalse(os.path.exists(os.path.join(_util.CORE, 'host', 'systemd-user', name)), name)

    def test_shared_names_still_import(self):
        for name in ('taipei', 'rjson', 'wjson', 'helper', 'update_task', 'queue', 'BACKLOG', 'HELPERS', 'STATE', 'TZ', 'GRADES', 'PRIORITY_RANK'):
            self.assertTrue(hasattr(nightly, name), name)


class Time(unittest.TestCase):
    def test_taipei_is_utc_plus_8(self):
        t = nightly.taipei(datetime.datetime(2026, 12, 2, 16, 0, tzinfo=datetime.timezone.utc).timestamp())
        self.assertEqual((t.day, t.hour), (3, 0))


class Files(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix='avalon_nightly_')
        self.addCleanup(shutil.rmtree, self.d, True)

    def test_helper_registry_running_then_done(self):
        p = os.path.join(self.d, 'h.json')
        nightly.wjson(p, {'_note': 'keep me', 'helpers': [{'task': 'other', 'started': 1, 'status': 'running'}]})
        st = nightly.helper('start', 'Night maintenance', path=p, now=1000)
        d = json.load(open(p))
        self.assertEqual(d['_note'], 'keep me')
        self.assertEqual(d['helpers'][-1], {'task': 'Night maintenance', 'started': 1000, 'status': 'running'})
        nightly.helper('done', 'Night maintenance', st, path=p, now=2000)
        d = json.load(open(p))
        self.assertEqual(d['helpers'][-1]['status'], 'done')
        self.assertEqual(d['helpers'][0]['status'], 'running')     # entries of others are left alone

    def test_update_task_and_queue(self):
        p = os.path.join(self.d, 't.json')
        nightly.wjson(p, {'tasks': [{'id': 'a1', 'title': 'A', 'status': 'todo', 'source': 'other'},
                                    {'id': 'b2', 'title': 'B', 'status': 'todo', 'source': 'anti-whip', 'kind': 'research'},
                                    {'id': 'c3', 'title': 'C', 'status': 'todo', 'blocked_on': 'you'},
                                    {'id': 'd4', 'title': 'D', 'status': 'done'}]})
        self.assertEqual([t['id'] for t in nightly.queue(p)], ['b2', 'a1'])
        self.assertTrue(nightly.update_task('b2', status='review', ok=True, summary='found it', path=p, now=5))
        t = json.load(open(p))['tasks'][1]
        self.assertEqual((t['status'], t['last_run']['ok'], t['last_run']['summary'], t['last_run']['provider']), ('review', True, 'found it', 'nightly'))
        self.assertTrue(nightly.update_task('a1', blocked='look at branch', path=p))
        self.assertEqual([t['id'] for t in nightly.queue(p)], [])
        self.assertFalse(nightly.update_task('zz', status='done', path=p))
        with self.assertRaises(ValueError):
            nightly.update_task('a1', status='weird', path=p)

    def test_cli_queue_and_task(self):
        p = os.path.join(self.d, 't.json')
        nightly.wjson(p, {'tasks': [{'id': 'a1', 'title': 'A', 'status': 'todo'}]})
        home = tempfile.mkdtemp(prefix='avalon_nightly_cli_')
        self.addCleanup(shutil.rmtree, home, True)
        r = subprocess.run(['python3', nightly.__file__, 'queue'], capture_output=True, text=True, env=_util.safe_env(home), timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertIsInstance(json.loads(r.stdout), list)
        r = subprocess.run(['python3', nightly.__file__, 'bogus'], capture_output=True, text=True, env=_util.safe_env(home), timeout=30)
        self.assertEqual(r.returncode, 2)


if __name__ == '__main__':
    unittest.main()
