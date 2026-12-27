import _util
import unittest
from unittest.mock import patch


srv = _util.load('avalon_server', f'{_util.CORE}/hub-web/server.py')
NOW = 1_800_000_000


class TestStaleQuotaDisplay(unittest.TestCase):
    def test_expired_window_uses_zero_without_changing_the_reading(self):
        window = {'used_pct': 98, 'resets_at': NOW - 1, 'resets_taipei': '12/03 16:00'}

        self.assertEqual(srv._fresh_quota_window(window, NOW), dict(window, used_pct=0, stale=True))
        self.assertEqual(window['used_pct'], 98)
        self.assertNotIn('stale', window)

    def test_future_exact_and_unknown_reset_leave_readings_as_is(self):
        for window in (None, {}, {'used_pct': 98}, {'used_pct': 98, 'resets_at': 0},
                       {'used_pct': 98, 'resets_at': NOW}, {'used_pct': 98, 'resets_at': NOW + 1}):
            with self.subTest(window=window):
                self.assertIs(srv._fresh_quota_window(window, NOW), window)

    def test_expired_week_does_not_open_burn_window_or_report_pace(self):
        cfg = {'burn_hours_before_reset': 4, 'burn_min_left_pct': 2}
        tasks = [{'status': 'todo'}]
        expired = {'used_pct': 98, 'resets_at': NOW - 1}
        current = dict(expired, resets_at=NOW + 1)

        burn = srv.burn_window({'seven_day': expired}, cfg, tasks, NOW)
        self.assertEqual(burn['left_pct'], 100)
        self.assertEqual(burn['todo'], 1)
        self.assertFalse(burn['open'])  # The homepage only reports a burn issue for an open window.
        self.assertTrue(srv.burn_window({'seven_day': current}, cfg, tasks, NOW)['open'])
        self.assertIsNone(srv._quota_pace(expired, 'week', NOW))
        self.assertEqual(srv._quota_pace(current, 'week', NOW), 0.98)

    def test_roster_quota_keeps_the_current_week_and_zeros_the_expired_five_hours(self):
        windows = [{'name': 'week', 'used_pct': 64, 'resets_at': NOW + 3600},
                   {'name': '5h', 'used_pct': 98, 'resets_at': NOW - 1}]
        roster = {'agents': [{'agent': 'claude', 'quota': {'windows': windows}}]}
        with patch.object(srv, 'read_json', return_value=roster), patch.object(srv.time, 'time', return_value=NOW):
            self.assertEqual(srv._five_h('claude'), (0, NOW - 1))
            self.assertEqual(srv._quota_now('claude'), [64, 0])
