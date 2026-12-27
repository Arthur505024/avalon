"""Automatic archiving in Talk on the site."""
import _util  # replaces HOME first
import os
import tempfile
import unittest
from unittest.mock import patch

SERVER = f'{_util.CORE}/hub-web/server.py'
os.environ.pop('HUB_WEB_PORT', None)
srv = _util.load('avalon_server_talkarch', SERVER)


class TestTalkAutoArchive(unittest.TestCase):
    now = 20 * 86400

    def row(self, thread, *, age=8, **fields):
        return {'id': thread, 'thread': thread, 'frm': 'avalon (scheduled)',
                'ts': self.now - age * 86400, 'status': 'done', **fields}

    def test_candidates(self):
        missing = self.row('missing')
        del missing['frm']
        rows = [
            self.row('old'), self.row('recent', age=6), self.row('exactly-seven', age=7),
            self.row('recent-finish', seconds=2 * 86400), missing, self.row('empty', frm=''),
            self.row('mixed'), self.row('mixed', age=10, frm='arthur'),
            self.row('running', age=9, status='running'), self.row('running'),
            self.row('archived'), self.row('restored'),
        ]
        self.assertEqual(srv.talk_auto_archive_candidates(rows, {'archived'}, self.now, skip={'restored'}), {'old'})

    def test_archive_and_restore(self):
        with tempfile.TemporaryDirectory() as state, patch.multiple(
            srv, STATE_DIR=state, TALK=f'{state}/talk.jsonl', ARCHIVE_FILE=f'{state}/talk-archive.json'
        ), patch.object(srv, 'audit') as audit:
            srv._talk_write(self.row('old', status='running'))
            srv._talk_write({'id': 'old', 'status': 'done', 'seconds': 30})
            self.assertNotIn('frm', srv.talk_tail()[0])
            self.assertEqual(srv.talk_auto_archive(self.now), 1)
            self.assertEqual(srv.talk_archived(), {'old': self.now})
            self.assertEqual(srv.talk_auto_archive(self.now), 0)
            srv.act_talk_archive('arthur', {'thread': 'old', 'archived': False})
            srv._talk_write(self.row('another'))
            self.assertEqual(srv.talk_auto_archive(self.now), 1)
            self.assertEqual(srv.talk_archived(), {'another': self.now})
            self.assertEqual(srv.talk_auto_archive(self.now), 0)
            self.assertEqual(audit.call_count, 2)
            audit.assert_called_with('avalon-housekeeper', 'talk.auto_archive', {'count': 1}, True,
                                     msg='Archived 1 idle agent conversation')

    def test_archives_running_conversation_interrupted_by_restart(self):
        with tempfile.TemporaryDirectory() as state, patch.multiple(
            srv, STATE_DIR=state, TALK=f'{state}/talk.jsonl', ARCHIVE_FILE=f'{state}/talk-archive.json',
            _running={}
        ), patch.object(srv, 'audit'):
            srv._talk_write(self.row('interrupted', status='running'))
            self.assertEqual(srv.talk_auto_archive(self.now), 1)
            self.assertEqual(srv.talk_archived(), {'interrupted': self.now})

    def test_skips_active_running_conversation(self):
        with tempfile.TemporaryDirectory() as state, patch.multiple(
            srv, STATE_DIR=state, TALK=f'{state}/talk.jsonl', ARCHIVE_FILE=f'{state}/talk-archive.json',
            _running={'active': {}}
        ), patch.object(srv, 'audit') as audit:
            srv._talk_write(self.row('active', status='running'))
            self.assertEqual(srv.talk_auto_archive(self.now), 0)
            self.assertEqual(srv.talk_archived(), {})
            audit.assert_not_called()
