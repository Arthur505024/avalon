"""A Talk or Backlog job whose thread dies before its own cleanup still frees the slot (server.py _job_thread)."""
import _util  # noqa: F401  moves HOME first
import errno
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import server


class FakeProc:
    pid, returncode, args = 999999999, 0, []

    def __init__(self, *a, **k):
        pass

    def communicate(self, *a, **k):
        return json.dumps({'ok': True, 'reply': 'hi', 'tokens': 1}), ''


class JobCleanup(unittest.TestCase):
    def setUp(self):
        self.threads = []
        real = threading.Thread

        def thread(*a, **k):
            self.threads.append(real(*a, **k))
            return self.threads[-1]
        for p in (patch.object(server, '_roster', return_value={'hub': {'agent': 'hub'}}), patch.object(server, '_quota_now', return_value=None),
                  patch.object(server.subprocess, 'Popen', FakeProc), patch.object(server.brain, 'record'), patch.object(server.traceback, 'print_exc'),
                  patch.object(server.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout='', stderr='')),
                  patch.object(threading, 'Thread', thread), patch.object(threading, 'excepthook', lambda a: None)):
            self.enterContext(p)
        self.addCleanup(server._running.clear)

    def start(self, **kw):
        with server._lock:
            tid = server._talk_start('owner@x', 'claude', 'read', 'p', 'p', **kw)
        self.threads[0].join(10)
        return tid

    def test_full_disk_while_saving_the_reply(self):
        def write(row):
            if row['status'] != 'running':
                raise OSError(errno.ENOSPC, 'No space left on device')
        with patch.object(server, '_talk_write', write):
            tid = self.start()
        for d in (server._running, server._procs, server._started, server._task_of, server._progress_file):
            self.assertNotIn(tid, d)
        self.assertNotIn('claude', server._full())

    def test_the_ledger_row_carries_the_error_class_of_the_answer(self):
        import tune
        for answer, want in (({'error': 'rate_limited'}, 'rate_limited'), ({'error': None}, None), ({}, None), ({'error': ['x']}, None)):
            with self.subTest(answer), patch.object(server, '_talk_write'), \
                    patch.object(FakeProc, 'communicate', lambda *a, **k: (json.dumps({'ok': False, 'reply': 'no', **answer}), '')):
                server.brain.record.reset_mock()
                self.threads.clear()
                self.start()
                row = server.brain.record.call_args.kwargs
                self.assertEqual(row.get('error'), want)
                counted = tune.model_stats(rows=[{**{k: row[k] for k in ('to', 'kind', 'seconds', 'ok', *(['error'] if want else []))}, 'model': 'm'}], revs=[])
                self.assertEqual(bool(counted), want is None)       # no quota says nothing about the model

    def test_task_list_that_cannot_be_written_lets_the_next_job_start(self):
        started = []
        with patch.object(server, '_talk_write'), patch.object(server, 'backlog', return_value=[]), \
                patch.object(server, '_backlog_write', side_effect=KeyError('tasks')), patch.object(server, '_start_job', started.append), \
                patch.object(server, '_queue', [{'task': 'b', 'agent': 'claude'}]), patch.object(server, 'audit'):
            tid = self.start(task_id='aaaaaaaa')
        self.assertNotIn(tid, server._running)
        self.assertEqual([j['task'] for j in started], ['b'])

    def test_full_disk_keeps_the_queued_tasks_until_there_is_space(self):
        full = [True]

        def write(*a, **k):
            if full[0]:
                raise OSError(errno.ENOSPC, 'No space left on device')
        queue = [{'task': t, 'agent': a, 'model': None, 'env': 'hub', 'mode': 'read', 'kind': 'chat', 'who': 'owner@x', 'shown': 's', 'prompt': 'p'}
                 for t, a in (('b', 'claude'), ('c', 'codex'))]
        with patch.object(server, '_talk_write', lambda row: write() if row['status'] != 'running' or self.threads else None), \
                patch.object(server, 'audit', write), patch.object(server, '_queue', queue), patch.object(server, 'backlog', return_value=[]), \
                patch.object(server, '_backlog_write'):
            self.start()
            self.assertEqual((server._running, [j['task'] for j in queue]), ({}, ['b', 'c']))
            full[0] = False
            with patch.object(server, 'settings', side_effect=SystemExit), patch.object(server, 'decision_maintenance'), \
                    patch.object(server.time, 'sleep'), self.assertRaises(SystemExit):
                server.housekeeper()            # its next round starts them
            for t in self.threads[1:]:
                t.join(10)
        self.assertEqual((server._running, queue), ({}, []))

    def test_a_queued_task_that_cannot_start_or_be_audited_does_not_hold_the_next(self):
        queue, started = [{'task': 'b', 'agent': 'claude'}, {'task': 'c', 'agent': 'codex'}], []

        def start(job):
            started.append(job['task'])
            raise PermissionError(errno.EACCES, 'Permission denied')
        with patch.object(server, '_talk_write'), patch.object(server, '_start_job', start), patch.object(server, '_queue', queue), \
                patch.object(server, 'audit', side_effect=PermissionError(errno.EACCES, 'Permission denied')):
            self.start()
        self.assertEqual((started, queue), (['b', 'c'], []))

    def test_a_normal_job_is_cleaned_up_once(self):
        with patch.object(server, '_talk_write'), patch.object(server, '_drain_queue') as drain:
            tid = self.start()
        self.assertNotIn(tid, server._running)
        self.assertEqual(drain.call_count, 1)


if __name__ == '__main__':
    unittest.main()
