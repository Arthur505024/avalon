"""The scheduler keeps the 5-hour reserve itself and records when it begins and ends (reserve_watch)."""
import _util  # noqa: F401
import json, os, unittest

import scheduler

# a frozen copy (the live scheduler.json is not read); the reserve is fixed at 15, and the gate and reserve tests below rely on that
CFG = _util.fixture_config(load=True)
CFG['gate'] = dict(CFG['gate'], floor_5h=15)
NOW = 1_800_000_000


def roster(used, resets=NOW + 3 * 3600, at=NOW - 60):
    return {'checked_at': at, 'agents': [{'agent': 'claude', 'quota': {'visible': True, 'checked_at': at,
            'windows': [{'name': '5h', 'used_pct': used, 'resets_at': resets, 'checked_at': at}]}}]}


class ReserveHold(unittest.TestCase):
    def setUp(self):
        os.makedirs(scheduler._state(''), exist_ok=True)
        self.p = scheduler._state('reserve-hold.json')
        if os.path.exists(self.p):
            os.remove(self.p)
        self.cfg = dict(CFG, ladder=dict(CFG['ladder'], vendors=['claude']))

    def steps(self, r, now=NOW):
        return [a['step'] for a in scheduler.reserve_watch(self.cfg, now, r)]

    def test_floor_is_15(self):
        import decide
        self.assertEqual(decide.gate('claude', '5h', 'dev', now=NOW, cfg=self.cfg, roster=roster(50))['floor'], 15)

    def test_gate_blocks_at_80_passes_at_70(self):
        t = {'id': 'x', 'grade': 'dev'}
        msg = scheduler.quota_gate(t, self.cfg, now=NOW, roster=roster(80), vendor='claude')
        self.assertTrue(msg and 'floor' in msg)
        import decide
        self.assertTrue(decide.gate('claude', '5h', 'dev', now=NOW, cfg=self.cfg, roster=roster(70))['ok'])

    def test_hold_once_then_release_on_reset(self):
        r = roster(95)
        self.assertEqual(self.steps(r), ['hold'])
        self.assertEqual(self.steps(r, NOW + 60), [])          # still in reserve: not recorded again
        self.assertIn('claude', json.load(open(self.p)))
        later = NOW + 3 * 3600 + 1
        self.assertEqual(self.steps(roster(10, resets=later + 5 * 3600, at=later - 10), later), ['release'])
        self.assertEqual(json.load(open(self.p)), {})

    def test_release_when_usage_drops(self):
        self.steps(roster(95))
        self.assertEqual(self.steps(roster(50), NOW + 60), ['release'])

    def test_unreadable_is_not_hold(self):
        self.assertEqual(self.steps({'agents': []}), [])
        self.assertEqual(self.steps(None), [])
        self.assertFalse(os.path.exists(self.p) and json.load(open(self.p)))

    def test_ramp_unchanged(self):
        import decide
        g = decide.gate('claude', '5h', 'simple', now=NOW, cfg=self.cfg, roster=roster(90, resets=NOW + 15 * 60))
        self.assertAlmostEqual(g['floor'], 7.5)


if __name__ == '__main__':
    unittest.main()
