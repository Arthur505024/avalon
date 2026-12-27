"""Early reset: a new reading below the limit in every window, taken after a vendor was stopped, releases it; nothing else does. Fake readings."""
import _util  # noqa: F401  replaces HOME first
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

import decide

sys.path.insert(0, os.path.join(_util.CORE, 'skills', 'dispatch'))
import vendors  # noqa: E402

d = _util.load('dispatch_for_early_reset', f'{_util.CORE}/skills/dispatch/dispatch')

HOUR, DAY = 3600, 86400
T = 1_800_000_000
NOW = T + 2 * HOUR
UNTIL = T + 5 * DAY
POL = {'floor': {'week_left': 10, 'five_hour_left': 15}, 'floor_min': 1, 'reserve': {}, 'reserve_decay': 'linear'}


def reading(at, week=0, five=0, extra=()):
    ws = [{'name': '5h', 'used_pct': five, 'resets_at': NOW + 3 * HOUR, 'checked_at': at, 'group': 'gemini'},
          {'name': 'week', 'used_pct': week, 'resets_at': NOW + 6 * DAY, 'checked_at': at, 'group': 'gemini'}]
    return {'windows': ws + list(extra), 'checked_at': at}


class TestEarlyReset(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, 'exhausted.json')
        vendors.mark_exhausted('gemini', UNTIL, now=T, path=self.path)
        self.blocked = lambda w: d.window_blocked('gemini', w, NOW, POL)
        p = mock.patch.object(decide, 'planned_refill', return_value=None)
        p.start()
        self.addCleanup(p.stop)

    def release(self, q):
        return vendors.release_if_reset('gemini', q, self.blocked, now=NOW, path=self.path)

    def paused(self):
        return vendors.exhausted_until('gemini', now=NOW, path=self.path)

    def test_newer_reading_with_room_releases_and_records(self):
        rec = self.release(reading(T + HOUR))
        self.assertIsNotNone(rec)
        self.assertIsNone(self.paused())
        with open(self.path) as f:
            saved = json.load(f)['_released']['gemini']
        self.assertEqual(saved['note'], '提前重置,解除停派')
        self.assertEqual(saved['paused'], {'until': UNTIL, 'since': T})
        self.assertEqual([w['used_pct'] for w in saved['windows']], [0, 0])

    def test_reading_older_than_pause_keeps_it(self):
        self.assertIsNone(self.release(reading(T - HOUR)))
        self.assertEqual(self.paused(), UNTIL)

    def test_one_window_still_blocked_keeps_it(self):
        self.assertIsNone(self.release(reading(T + HOUR, five=100)))
        self.assertEqual(self.paused(), UNTIL)

    def test_model_window_does_not_decide_whole_vendor(self):
        fable = {'name': 'fable_week', 'used_pct': 100, 'resets_at': NOW + DAY, 'checked_at': T + HOUR, 'model': 'fable'}
        self.assertIsNotNone(self.release(reading(T + HOUR, extra=[fable])))
        vendors.mark_exhausted('gemini', UNTIL, now=T, path=self.path)
        only_model = {'windows': [fable], 'checked_at': T + HOUR}
        self.assertIsNone(self.release(only_model))
        self.assertEqual(self.paused(), UNTIL)

    def test_no_reading_keeps_it(self):
        self.assertIsNone(self.release(None))
        self.assertIsNone(self.release({'windows': [], 'checked_at': T + HOUR}))
        self.assertEqual(self.paused(), UNTIL)

    def test_old_reading_past_reset_is_not_used(self):
        q = reading(T - HOUR, week=100, five=100)
        for w in q['windows']:
            w['resets_at'] = T + 60           # already past: window_blocked / _fresh take it as 0%, but the reading is older than the stop
        self.assertFalse(self.blocked(q['windows'][0]))
        self.assertIsNone(self.release(q))
        self.assertEqual(self.paused(), UNTIL)

    def test_decide_reads_roster_reading(self):
        pol = os.path.join(self.tmp, 'policy.json')
        for name, obj in (('roster.json', {'agents': [{'agent': 'gemini', 'quota': reading(T + HOUR)}]}), ('policy.json', POL)):
            with open(os.path.join(self.tmp, name), 'w') as f:
                json.dump(obj, f)
        with mock.patch.object(vendors, 'EXHAUSTED', self.path), mock.patch.object(decide, 'STATE', self.tmp), \
                mock.patch.object(decide, 'POLICY', pol):
            cleared = decide._reading_clears(vendors, 'gemini', NOW)
            self.assertTrue(cleared())
            self.assertFalse(cleared(T + 2 * HOUR))       # the reading is older than the given since (the ledger's error time): stays stopped

    def test_decide_blind_reason_follows_reading(self):
        with mock.patch.object(vendors, 'EXHAUSTED', self.path), mock.patch.object(decide, 'ledger', return_value=[]), \
                mock.patch.object(decide, '_reading_clears', return_value=lambda since=None: True):
            self.assertIsNone(decide.blind_reason('gemini', 'write', NOW))
        with mock.patch.object(vendors, 'EXHAUSTED', self.path), mock.patch.object(decide, 'ledger', return_value=[]), \
                mock.patch.object(decide, '_reading_clears', return_value=lambda since=None: False):
            self.assertIn('stopped after a quota-exhausted error', decide.blind_reason('gemini', 'write', NOW))


if __name__ == '__main__':
    unittest.main()
