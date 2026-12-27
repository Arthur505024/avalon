import _util
import paths    # defaults for host paths are written only in paths.py

from contextlib import redirect_stdout
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

nightly = _util.load('c3_nightly', f'{_util.CORE}/orchestration/nightly.py')
requests = _util.load('c3_requests', f'{_util.CORE}/orchestration/requests.py')


class RequestTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(requests, 'nightly', nightly))
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.state = Path(tmp) / 'requests'
        self.backlog = Path(tmp) / 'tasks.json'
        self.launch = Mock()
        self.gate = dict(now=self.at(13, 0), ps_args=[], verified_fn=lambda _: True, policy={},
                         outlook=[dict(agent=a, week_left=80, level='tight' if a == 'claude' else 'waste')
                                  for a in ('claude', 'agclaude', 'gemini', 'codex', 'grok')],
                         pick_result={'scores': [dict(agent=a, score=s) for a, s in
                                                 [('claude', 100), ('codex', 80), ('grok', 90)]]})

    def at(self, h, m):
        return datetime(2026, 12, 2, h, m, tzinfo=nightly.TZ).timestamp()

    def submit(self, request_id='abcd', **gate):
        return requests.submit(request_id, '標題', '修正 orchestration/scheduler.py 的排序', 'Claude Code', state_dir=self.state,
                               backlog_path=self.backlog, launcher=self.launch, **(self.gate | gate))

    def test_submit_removes_tests_in_contract(self):
        r = requests.submit('rt01', '標題', '修正 orchestration/scheduler.py', 'Claude Code', state_dir=self.state,
                            backlog_path=self.backlog, launcher=self.launch, removes_tests=['test_x'], **self.gate)
        task = json.loads(self.backlog.read_text())['tasks'][-1]
        self.assertEqual(task['contract']['removes_tests'], ['test_x'])

    def test_submit_validates_post_merge_and_live_checks(self):
        lc = [{'path': '/tasks', 'status': 302, 'location': '/quests'}]
        requests.submit('pm01', '標題', '修正 orchestration/scheduler.py', 'Claude Code', state_dir=self.state,
                        backlog_path=self.backlog, live_checks=lc, **self.gate)
        self.assertEqual(json.loads(self.backlog.read_text())['tasks'][-1]['contract']['live_checks'], lc)
        with self.assertRaisesRegex(ValueError, 'post-merge'):
            requests.submit('pm02', '標題', '修正 orchestration/scheduler.py', 'Claude Code', state_dir=self.state,
                            backlog_path=self.backlog, post_merge=[{'action': 'run_once', 'argv': ['env', 'x']}], **self.gate)

    def test_authorized_request_is_queued_even_with_eligible_conductors(self):
        result = self.submit()
        self.assertEqual((result['status'], result['attempts']), ('queued', 0))
        self.assertEqual(requests._read(self.backlog)['tasks'][0]['id'], result['backlog_id'])
        self.launch.assert_not_called()
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        self.assertTrue(all(p.stat().st_mode & 0o777 == 0o600 for p in self.state.iterdir()))

    def test_concurrent_deduplication_and_id(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.submit(), range(20)))
        self.assertEqual(sum(r.get('deduplicated', False) for r in results), 19)
        self.assertEqual(len(requests._read(self.backlog)['tasks']), 1)
        self.launch.assert_not_called()
        with self.assertRaises(ValueError):
            self.submit('../invalid')
        (self.state / 'link.lock').symlink_to(self.backlog)
        with self.assertRaises(ValueError):
            self.submit('link')

    def test_backlog_modes_and_lock_name(self):
        self.backlog.write_text('{"tasks": []}')
        self.backlog.chmod(0o640)
        lock = self.backlog.with_name('tasks.json.lock')
        self.submit()
        self.assertEqual(self.backlog.stat().st_mode & 0o777, 0o640)
        self.assertEqual(lock.stat().st_mode & 0o777, 0o640)
        self.assertFalse(self.backlog.with_suffix('.lock').exists())
        lock.chmod(0o600)
        self.submit('another')
        self.assertEqual(lock.stat().st_mode & 0o777, 0o600)

    def test_retry_of_legacy_deferred_request_only_queues_it(self):
        legacy = dict(self.submit(), status='deferred', retryable=True, defer_reason='quota')
        requests._write(self.state / 'abcd.json', legacy)
        result = requests.retry('abcd', state_dir=self.state, launcher=self.launch, **self.gate)
        self.assertEqual((result['status'], result['retryable'], result['attempts']), ('queued', False, 0))
        self.assertNotIn('defer_reason', result)
        self.launch.assert_not_called()

    def test_brief_is_validated_and_copied_to_the_card(self):
        good = {'what': '加白話說明。', 'why': '看得懂。', 'steps': ['一', '二', '三'], 'see': ['卡片有說明。'], 'scope': '卡片。'}
        with self.assertRaisesRegex(ValueError, 'steps'):
            self.submit('bad', brief=dict(good, steps=['一']))
        self.assertFalse(self.backlog.exists() or (self.state / 'bad.json').exists())
        result = self.submit(brief=good)
        self.assertEqual((result['brief'], requests._read(self.backlog)['tasks'][0]['brief']), (good, good))
        self.assertNotIn('brief', self.submit('plain'))
        cli = subprocess.run(['python3', requests.__file__, 'submit', 'cli', '--title', 't', '--note', 'n', '--origin', 'o',
                              '--brief', '{broken'], capture_output=True, text=True)
        self.assertEqual(cli.returncode, 1)
        self.assertIn('error', json.loads(cli.stdout))

    def test_no_round_launcher_is_left(self):
        for name in ('nightly.sh', 'claude-turns.sh', 'request-prompt.md'):
            self.assertFalse((Path(_util.CORE) / 'orchestration' / name).exists(), name)
        self.assertFalse(hasattr(nightly, 'run_turns'))

    def test_close_writes_fields_and_refuses_running_card(self):
        self.backlog.write_text(json.dumps({'tasks': [{'id': 'a1', 'status': 'todo'}, {'id': 'b2', 'status': 'paused'}]}))
        runs = self.backlog.parent / paths.DEFAULTS['STATE'][2:] / 'quest-runs'
        runs.mkdir(parents=True)
        with patch.object(nightly, 'BACKLOG', self.backlog), patch.object(requests.Path, 'home', return_value=self.backlog.parent), \
             patch.object(requests.time, 'time', return_value=100), patch.object(sys, 'argv', [
                 'requests.py', 'close', 'a1', '--as', 'superseded', '--reason', '新卡做同一件事', '--into', 'b2',
             ]), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(requests.main(), 0)
            card = json.loads(out.getvalue())
        self.assertEqual({k: card[k] for k in ('status', 'closed_as', 'closed_reason', 'closed_into', 'closed_at')},
                         dict(status='done', closed_as='superseded', closed_reason='新卡做同一件事', closed_into='b2', closed_at=100))
        self.assertEqual(requests._read(self.backlog)['tasks'][0], card)
        (runs / 'b2.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'is running'):
            requests.close('b2', 'cancelled', 'no', backlog_path=self.backlog, runs_dir=runs)
        with self.assertRaises(ValueError):
            requests.close('a1', 'expired', 'no', backlog_path=self.backlog, runs_dir=runs)
        with self.assertRaisesRegex(ValueError, 'one-line'):
            requests.close('b2', 'cancelled', 'first\nsecond', backlog_path=self.backlog, runs_dir=runs)
        self.assertEqual(requests._read(self.backlog)['tasks'][1]['status'], 'paused')

    def test_never_list_paths_still_get_the_directory_check(self):
        # api_never names are refused later (the API answers 403). That must not skip the directory checks.
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        subprocess.run(['git', '-C', root, 'init', '-q'], check=True)
        schemas = root / 'orchestration' / 'schemas'
        schemas.mkdir(parents=True)
        for i in range(12):
            (schemas / f's{i}.json').write_text('{}\n')
        (root / 'orchestration' / 'secretscan.py').write_text('# marker\n')
        subprocess.run(['git', '-C', root, 'add', '.'], check=True)
        wide = requests.problems(allowed_paths=['orchestration/schemas/'], root=str(root))
        self.assertTrue(any('whole directory' in p['message'] for p in wide), wide)
        missing = requests.problems(allowed_paths=['no-such/credentials.json'], root=str(root))
        self.assertTrue(any('does not exist' in p['message'] for p in missing), missing)
        self.assertEqual(requests.problems(allowed_paths=['orchestration/secretscan.py'], root=str(root)), [])
