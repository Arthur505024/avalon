"""A model's own quota window (fable_week) must pass the start gate too: fake roster, fixture settings, no dispatch, no model call."""
import _util  # noqa: F401  replaces HOME first
import unittest
from unittest import mock

import decide
import quest_runner as qr
import scheduler

dsp = _util.load('avalon_dispatch_model_window', f'{_util.CORE}/skills/dispatch/dispatch')
NOW = 1_800_000_000
H = 3600
CFG = _util.fixture_config('scheduler.json', load=True)
ORDER = ['fable', 'opus', 'sonnet', 'haiku']           # order of roles in model_catalogue.resolve, strongest first


def roster(fable_used=99, fable_in=3 * 86400, fable_age=60, five_used=50):
    ws = [{'name': '5h', 'used_pct': five_used, 'resets_at': NOW + 2 * H, 'checked_at': NOW - 60},
          {'name': 'week', 'used_pct': 30, 'resets_at': NOW + 3 * 86400, 'checked_at': NOW - 60},
          {'name': 'fable_week', 'model': 'fable', 'used_pct': fable_used, 'resets_at': NOW + fable_in, 'checked_at': NOW - fable_age}]
    return {'checked_at': NOW - 60, 'agents': [{'agent': 'claude', 'ready': True, 'quota': {'checked_at': NOW - 60, 'windows': ws}}]}


PINNED = {'id': 't1', 'title': 'x', 'grade': 'dev', 'contract': {'crew': {'build': ['claude', 'fable']}, 'crew_by': {'by': 'test', 'words': 'pinned on purpose'}}}
MATRIX = {'id': 't1', 'title': 'x', 'grade': 'dev'}


class Base(unittest.TestCase):
    def setUp(self):
        for obj, name, val in ((decide, '_estimates', (None, {})), (decide, 'five_hour_share', (15.0, 'assumed')),
                               (decide, '_quest_events', []), (decide, '_quest_grades', {}), (decide, 'rjson', {}),
                               (qr, '_models_desc', ORDER), (qr, '_matrix_crew', ('claude', 'fable', None, None))):
            self.enterContext(mock.patch.object(obj, name, return_value=val))
        qr.GATED.clear()

    def gate(self, task, r):
        return scheduler.quota_gate(task, CFG, NOW, roster=r)


class TestQuotaGate(Base):
    def test_pinned_model_waits_with_resume_time(self):
        why = self.gate(PINNED, roster())
        self.assertIn('等 fable 的週額度', why)
        self.assertIn('台北 恢復', why)
        self.assertEqual(qr.model_quota(PINNED, CFG, ('claude', 'fable'), NOW, roster())[0], ('claude', 'fable'))   # the builder does not change

    def test_matrix_model_steps_down_and_records(self):
        self.assertIsNone(self.gate(MATRIX, roster()))
        st = {'id': 't1', 'step': 'build', 'round': 1, 'history': [], 'grade': 'dev'}
        crew, why = qr.model_quota(MATRIX, CFG, ('claude', 'fable'), NOW, roster(), st)
        self.assertEqual((crew, why), (('claude', 'opus'), None))
        self.assertEqual(st['history'][0]['event'], 'model-quota')
        self.assertIn('fable -> opus', st['history'][0]['detail'])

    def test_whole_vendor_short_waits(self):
        r = roster()
        r['agents'][0]['quota']['windows'].append({'name': 'x_week', 'model': 'o', 'used_pct': 100, 'resets_at': NOW + H, 'checked_at': NOW})
        with mock.patch.object(qr, '_models_desc', return_value=['fable', 'opus', 'sonnet']):
            self.assertIn('等 fable', self.gate(MATRIX, r))        # 'o' matches opus and sonnet: when the whole vendor is short of quota, wait

    def test_stale_reading_rules(self):
        self.assertIn('等 fable', self.gate(PINNED, roster(fable_age=8 * H)))              # 8 hours old, 99% used then, not reset yet: blocked
        self.assertIsNone(self.gate(PINNED, roster(fable_used=40, fable_age=8 * H)))       # old, but 40% used then: allowed
        self.assertIsNone(self.gate(PINNED, roster(fable_in=-60, fable_age=8 * H)))        # resets_at is past: allowed
        self.assertIsNone(self.gate(PINNED, roster(fable_in=-60)))
        self.assertIsNone(self.gate(PINNED, roster(fable_used=40)))

    def test_model_without_window_unchanged(self):
        task = dict(PINNED, contract={'crew': {'build': ['claude', 'sonnet']}, 'crew_by': {'by': 'test', 'words': 'pinned on purpose'}})
        self.assertIsNone(self.gate(task, roster()))
        self.assertTrue(decide.gate('claude', 'other_week', 'dev', now=NOW, cfg=CFG, roster=roster(), pol={})['ok'])

    def test_main_windows_still_checked(self):
        self.assertIn('claude 5h', self.gate(PINNED, roster(fable_used=10, five_used=99)))

    def test_start_refuses_pinned_and_steps_down_matrix(self):
        with mock.patch.object(qr, '_roster', return_value=roster()), mock.patch.object(qr, 'launch') as launch:
            with self.assertRaises(qr.QuotaGateHeld):
                qr.start(PINNED, CFG, NOW)
            launch.assert_not_called()
            with mock.patch.object(qr, 'save'):
                qr.start(MATRIX, CFG, NOW)
            self.assertIn('opus', launch.call_args[0][1])


class TestRunningCard(Base):
    def st(self, crew=None):
        return {'id': 't1', 'step': 'test', 'round': 1, 'max_rounds': 3, 'history': [], 'grade': 'dev', 'wt': 'wt-00000000', 'max_diff': 200,
                **({'crew': crew} if crew else {})}

    def test_repair_round_on_pinned_fable_parks(self):
        # The card does not park; it goes back to the queue at build and waits for quota (the test name is older than this rule).
        with mock.patch.object(qr, '_roster', return_value=roster()), mock.patch.object(qr, 'launch') as launch, \
                mock.patch.object(qr, 'save'), mock.patch.object(qr, 'park') as park:
            st = self.st()
            a = qr._retry(st, PINNED, CFG, 'tests failed', NOW)
        launch.assert_not_called()
        park.assert_not_called()                # not parked: back to the queue at build, waiting for quota
        self.assertEqual((a['action'], st['step'], st['blocked_by']['code']), ('wait', 'build', 'quota'))
        self.assertIn('等 fable', next(h['detail'] for h in st['history'] if h.get('event') == 'wait-quota'))

    def test_ladder_onto_fable_steps_down(self):
        with mock.patch.object(qr, '_roster', return_value=roster()), mock.patch.object(qr, 'launch') as launch, \
                mock.patch.object(qr, 'save'):
            act = qr._retry(self.st(['claude', 'fable']), MATRIX, CFG, 'tests failed', NOW)
        self.assertEqual(act['action'], 'retry')
        self.assertIn('opus', launch.call_args[0][1])


class TestDispatch(unittest.TestCase):
    def entry(self, **kw):
        return roster(**kw)['agents'][0]

    def test_model_flag_refused_when_its_window_is_full(self):
        why = dsp.model_blocked('claude', self.entry(), 'fable', NOW, {})
        self.assertIn('fable_week', why)
        self.assertIsNone(dsp.model_blocked('claude', self.entry(), 'opus', NOW, {}))
        self.assertIsNone(dsp.model_blocked('claude', self.entry(fable_in=-60), 'fable', NOW, {}))
        self.assertIsNone(dsp.model_blocked('claude', self.entry(fable_used=40), 'claude-fable-5-2', NOW, {}))
        self.assertIsNone(dsp.model_blocked('claude', self.entry(), None, NOW, {}))

    def test_cmd_ask_uses_it(self):
        with open(f'{_util.CORE}/skills/dispatch/dispatch') as f:
            self.assertIn('model_blocked(a.to, w, a.model', f.read())


if __name__ == '__main__':
    unittest.main()
