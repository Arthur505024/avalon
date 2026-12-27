"""The start gate stops a vendor that dispatch would refuse (not ready, paused, not signed in), in fix rounds too; other floors do not stop those."""
import _util  # noqa: F401
import os, unittest
from unittest import mock

import decide
import model_matrix
import quest_runner
import scheduler

CFG = _util.fixture_config(load=True)
NOW = 1_800_000_000
PAUSED = dict(ready=False, why_not='quota exhausted until the window resets')


def vendor(name, five_used=10, week_used=20, at=NOW - 60, **kw):
    return {'agent': name, 'ready': True, 'installed': True, 'logged_in': True, 'modes': ['read', 'work'],
            'quota': {'visible': True, 'checked_at': at, 'windows': [
                {'name': '5h', 'used_pct': five_used, 'resets_at': NOW + 2 * 3600, 'checked_at': at},
                {'name': 'week', 'used_pct': week_used, 'resets_at': NOW + 5 * 86400, 'checked_at': at}]}, **kw}


class GateNotReady(unittest.TestCase):
    def setUp(self):
        os.makedirs(scheduler._state(''), exist_ok=True)
        scheduler.FALLBACK.clear()
        self.cfg = dict(CFG, ladder=dict(CFG.get('ladder') or {}, vendors=['claude', 'codex', 'gemini']))
        for obj, name, kw in ((quest_runner, '_crew', {'return_value': ('claude', 'opus')}),
                              (quest_runner, '_ranked', {'side_effect': lambda v, cfg: [(0, f'{v}-top')]}),
                              (quest_runner, '_can_work', {'return_value': True}),
                              (model_matrix, 'matrix', {'side_effect': ValueError('matrix not under test')}),
                              (quest_runner, 'GATED', {})):
            self.enterContext(mock.patch.object(obj, name, **kw) if name != 'GATED' else mock.patch.dict(obj.GATED, clear=True))
        self.task = {'id': 'q', 'grade': 'dev', 'priority': 'P1'}

    def gate(self, *agents):
        why = scheduler.quota_gate(self.task, self.cfg, NOW, roster={'checked_at': NOW - 60, 'agents': list(agents)}, refresh=lambda v, n: None)
        return why, scheduler.FALLBACK.get('q', (None,))[0]

    def test_window_gate_refuses_a_vendor_dispatch_has_paused(self):
        for w in ('5h', 'week'):
            r = decide.gate('codex', w, 'dev', now=NOW, cfg=self.cfg, roster={'agents': [vendor('codex', **PAUSED)]})
            self.assertFalse(r['ok'], r)
            self.assertIn('codex is not dispatchable now: quota exhausted until the window resets', r['reason'])
            self.assertIsNone(r['short'])

    def test_primary_vendor_paused_falls_back(self):
        why, fb = self.gate(vendor('claude', **PAUSED), vendor('codex'))
        self.assertIsNone(why)
        self.assertEqual(fb, 'codex')

    def test_fallback_skips_a_paused_vendor(self):
        self.assertEqual(self.gate(vendor('claude', week_used=99), vendor('codex', **PAUSED), vendor('gemini'))[1], 'gemini')

    def test_nobody_dispatchable_waits_with_the_reason(self):
        why, fb = self.gate(vendor('claude', week_used=99), vendor('codex', ready=False, why_not='sign-in check failed'))
        self.assertIsNone(fb)
        self.assertIn('claude week', why)

    def test_pause_file_counts_before_the_roster_catches_up(self):
        with mock.patch.object(quest_runner, '_exhausted_until', side_effect=lambda v, now=None: NOW + 3600 if v == 'codex' else None):
            self.assertEqual(self.gate(vendor('claude', week_used=99), vendor('codex'), vendor('gemini'))[1], 'gemini')
            ok = quest_runner._GateOk({'grade': 'dev'}, self.task, self.cfg, NOW)
            with mock.patch.object(quest_runner, '_roster', return_value={'agents': [vendor('codex'), vendor('gemini')]}):
                self.assertFalse(ok.get('codex'))
                self.assertTrue(ok.get('gemini'))

    def test_ready_or_unknown_is_unchanged(self):
        x = vendor('codex')
        self.assertTrue(decide.gate('codex', '5h', 'dev', now=NOW, cfg=self.cfg, roster={'agents': [x]})['ok'])
        del x['ready']
        self.assertTrue(decide.gate('codex', '5h', 'dev', now=NOW, cfg=self.cfg, roster={'agents': [x]})['ok'])


class RepairSkipsNotDispatchable(unittest.TestCase):
    def setUp(self):
        self.qr = quest_runner
        for obj, name, val in ((decide, '_estimates', (None, {})), (decide, 'five_hour_share', (15.0, 'assumed')),
                               (decide, '_quest_events', []), (decide, '_quest_grades', {}), (decide, 'rjson', {}),
                               (quest_runner, 'save', None)):
            self.enterContext(mock.patch.object(obj, name, return_value=val))
        self.enterContext(mock.patch.object(quest_runner, 'model_quota', side_effect=lambda t, cfg, crew, *a, **kw: (crew, None)))
        self.enterContext(mock.patch.object(quest_runner, '_can_work', return_value=True))
        self.enterContext(mock.patch.object(quest_runner, '_matrix_crew', side_effect=lambda g, c, v, m: (v, f'{v}-top', None, None)))
        self.launch = self.enterContext(mock.patch.object(quest_runner, 'launch'))
        self.cfg = dict(CFG, ladder=dict(CFG.get('ladder') or {}, vendors=['claude', 'gemini']))

    def go(self, agents, cfg=None):
        st = {'id': 't1', 'step': 'build', 'round': 1, 'max_rounds': 3, 'history': [], 'grade': 'dev', 'wt': 'wt-00000000',
              'max_diff': 200, 'crew': ['claude', 'opus']}
        with mock.patch.object(self.qr, '_roster', return_value={'checked_at': NOW, 'agents': agents}):
            self.qr._retry(st, {'id': 't1', 'title': 'x', 'grade': 'dev'}, cfg or self.cfg, 'build exited 1', NOW)
        return st

    def test_a_repair_moves_off_a_vendor_dispatch_will_refuse(self):
        held = dict(self.cfg, gate=dict(CFG['gate'], fixed_floor_week={'claude': {'pct': 25, 'until': NOW + 3600}}))
        cases = [(vendor('claude', **PAUSED), 'not dispatchable', self.cfg),
                 (vendor('claude', logged_in=False), 'not signed in', self.cfg),
                 (vendor('claude', week_used=10, **PAUSED), 'not dispatchable', held)]
        for bad, text, cfg in cases:
            self.launch.reset_mock()
            st = self.go([bad, vendor('gemini')], cfg)
            self.assertEqual(self.launch.call_args[0][1][2], 'gemini', text)
            self.assertIn(text, next(h['detail'] for h in st['history'] if h.get('event') == 'not-dispatchable'))

    def test_pause_file_moves_a_repair_before_the_roster_catches_up(self):
        with mock.patch.object(self.qr, '_exhausted_until', side_effect=lambda v, now=None: NOW + 3600 if v == 'claude' else None):
            st = self.go([vendor('claude'), vendor('gemini')])
        self.assertEqual(self.launch.call_args[0][1][2], 'gemini')
        self.assertTrue(any(h.get('event') == 'not-dispatchable' for h in st['history']))

    def test_a_repair_waits_when_every_vendor_is_not_dispatchable(self):
        st = self.go([vendor('claude', logged_in=False), vendor('gemini', logged_in=False)])
        self.launch.assert_not_called()
        self.assertTrue(any('not signed in' in (h.get('detail') or '') for h in st['history']))
        self.assertEqual(st.get('blocked_by', {}).get('code'), 'quota')

    def test_other_floors_do_not_hold_a_repair_and_an_unreadable_roster_does_not_park(self):
        self.assertEqual(self.go([vendor('claude', five_used=99)]) and self.launch.call_args[0][1][2], 'claude')
        cfg = dict(self.cfg, gate=dict(CFG['gate'], fixed_floor_week={'claude': {'pct': 25, 'until': NOW + 3600}}))
        with mock.patch.object(self.qr, '_roster', return_value={}):
            self.assertIsNone(self.qr._fixed_reserve_short('claude', {'grade': 'dev'}, {'grade': 'dev'}, cfg, NOW))

    def test_the_usage_block_in_the_roster_does_not_move_or_hold_a_repair(self):
        busy = dict(ready=False, why_not='5h 額度已用 90%')
        held = dict(self.cfg, gate=dict(CFG['gate'], fixed_floor_week={'claude': {'pct': 25, 'until': NOW + 3600}}))
        for cfg in (self.cfg, held):
            self.launch.reset_mock()
            st = self.go([vendor('claude', five_used=90, **busy), vendor('gemini')], cfg)
            self.assertEqual(self.launch.call_args[0][1][2], 'claude')
            self.assertEqual(st['crew'], ['claude', 'opus'])
            self.assertFalse([h for h in st['history'] if h.get('event') in ('not-dispatchable', 'fixed-reserve')])

    def test_the_fixed_reserve_still_counts_behind_the_usage_block(self):
        held = dict(self.cfg, gate=dict(CFG['gate'], fixed_floor_week={'claude': {'pct': 25, 'until': NOW + 3600}}))
        st = self.go([vendor('claude', five_used=90, week_used=90, ready=False, why_not='5h 額度已用 90%'), vendor('gemini')], held)
        self.assertEqual(self.launch.call_args[0][1][2], 'gemini')
        self.assertTrue(any(h.get('event') == 'fixed-reserve' for h in st['history']))

    def test_dispatch_still_writes_the_usage_block_in_the_known_words(self):
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'skills', 'dispatch', 'dispatch'), encoding='utf-8') as f:
            self.assertIn('''f'{w["name"]} 額度已用 {w["used_pct"]}%\'''', f.read())


if __name__ == '__main__':
    unittest.main()
