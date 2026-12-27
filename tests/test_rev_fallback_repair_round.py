"""After the quota gate changed the vendor, a fix round stays with the approved one. If the card names a builder, a stand-in is for one round."""
import _util  # noqa: F401
import unittest
from unittest import mock

import quest_runner as qr
import test_quest_runner as T

NOW = 1_800_000_000


class FallbackRepairRound(T.Base):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(qr, 'model_quota', side_effect=lambda t, cfg, crew, *a, **kw: (crew, None)))
        self.enterContext(mock.patch.object(qr, '_fixed_reserve_short', return_value=None))
        self.enterContext(mock.patch.dict(qr.GATED, clear=True))

    def start_as_tick_does(self, fb):
        t = T.task()
        qr.GATED['t1'] = fb[0]
        qr.start(qr.card_for_start(t, fb), self.cfg, NOW)
        return t

    def test_repair_round_keeps_the_vendor_the_gate_approved(self):
        backlog = self.start_as_tick_does(('gemini', 'gemini-4-neon', 'claude below its floor (claude week)'))
        st = qr.load('t1')
        self.assertEqual(st['built_by'], ['gemini', 'gemini-4-neon'])
        self.assertEqual(qr._impl(st, backlog, self.cfg), ('gemini', 'gemini-4-neon'))

    def test_round_two_build_is_not_dispatched_to_the_refused_vendor(self):
        backlog = self.start_as_tick_does(('gemini', 'gemini-4-neon', 'claude below its floor (claude week)'))
        st = qr.load('t1')
        st.update(step='test', wt='wt-1234abcd')
        qr._retry(st, backlog, self.cfg, 'tests failed (1)', NOW + 600)
        self.assertEqual(qr.load('t1')['built_by'][0], 'gemini')
        self.assertIn(' ask gemini ', self.launches[-1]['sh'])

    def test_owner_named_crew_is_untouched(self):
        t = T.task(contract=dict(T.CONTRACT, crew=['codex', 'gpt-6.2-sol'], crew_by={'by': 'arthur', 'why': 'asked'}))
        qr.start(t, self.cfg, NOW)
        self.assertIsNone(qr.load('t1').get('crew'))

    def test_a_named_builder_returns_on_the_next_round(self):
        t = T.task(contract=dict(T.CONTRACT, crew=['claude', 'opus'], crew_by={'by': 'arthur', 'why': 'asked'}))
        qr.GATED['t1'] = 'gemini'
        qr.start(qr.card_for_start(t, ('gemini', 'gemini-4-neon', 'claude below its floor')), self.cfg, NOW)
        st = qr.load('t1')
        self.assertEqual(st['built_by'][0], 'gemini')
        self.assertIsNone(st.get('crew'))
        self.assertEqual(qr._impl(st, t, self.cfg), ('claude', 'opus'))


if __name__ == '__main__':
    unittest.main()
