"""An installed copy has no reference/agents.json: its goal talks still find the site's own account (avalon/roster_accounts.py)."""
import _util  # noqa: F401  moves HOME first
import json
import unittest
from unittest.mock import patch

import server
from avalon import edition, roster_accounts


class FakeProc:
    pid, returncode, args = 999999999, 0, []

    def __init__(self, cmd, **k):
        self.cmd = cmd
        FakeProc.last = cmd

    def communicate(self, *a, **k):
        return json.dumps({'ok': True, 'reply': 'hello', 'tokens': 1}), ''


class InstalledRoster(unittest.TestCase):
    def test_goal_talk_answers_without_a_roster_file(self):
        with patch.object(edition, 'INSTALLED', True), patch.object(roster_accounts, 'read_json', return_value=None), \
                patch.object(server.brain, 'pick', return_value={'agent': 'claude', 'model': None}), patch.object(server.brain, 'record'), \
                patch.object(server.subprocess, 'Popen', FakeProc), patch.object(server, '_quota_now', return_value=None):
            out = server._goal_talk_model('hi', 'g', 'api:owner')
        self.assertEqual(out['reply'], 'hello')
        self.assertNotIn('sudo', FakeProc.last)

    def test_private_host_without_a_roster_still_has_none(self):
        with patch.object(edition, 'INSTALLED', False), patch.object(roster_accounts, 'read_json', return_value=None):
            self.assertEqual(server._roster(), {})

    def test_the_demo_keeps_its_own_roster(self):
        with patch.object(edition, 'INSTALLED', True), patch.object(edition, 'DEMO', True), patch.object(roster_accounts, 'read_json', return_value=None):
            self.assertEqual(server._roster(), {})

    def test_a_roster_file_keeps_the_sites_own_account(self):
        rows = {'agents': [{'agent': 'root', 'account': 'root'}]}       # refused, as before
        with patch.object(edition, 'INSTALLED', True), patch.object(roster_accounts, 'read_json', return_value=rows):
            self.assertEqual(list(server._roster()), ['hub'])


if __name__ == '__main__':
    unittest.main()
