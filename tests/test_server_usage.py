import _util  # noqa: F401  replaces HOME first
import unittest
from unittest import mock

import claude_usage
import server


class TestServerUsage(unittest.TestCase):
    def test_fresh_zero_usage_survives_merge(self):
        now = 1_796_119_500
        latest = claude_usage.parse_usage_text('Current session: 0% used', now)
        older = {'checked_at': now - 60, 'five_hour': {'used_pct': 98, 'resets_at': now - 30}}
        with mock.patch.object(server, 'read_json', side_effect=[latest, older]):
            window = server.claude_usage_merged()['five_hour']
        self.assertEqual(window, {'used_pct': 0, 'resets_at': None, 'resets_taipei': None,
                                  'checked_at': now, 'status': None})

    def test_nonzero_usage_still_requires_reset_time(self):
        self.assertNotIn('five_hour', server.clean_usage({'five_hour': {'used_pct': 25, 'resets_at': None}}))
