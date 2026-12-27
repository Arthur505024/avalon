"""Sentences for events with codes read well in English and Traditional Chinese, and never show a code. Time is fixed at one moment."""
import _util  # noqa: F401
import re, unittest
from datetime import datetime

import messages

TZ, PIN = messages.HOST_TZ, 1_700_000_000  # a fixed moment; other times are offsets from it


def _midnight(ts):
    dt = datetime.fromtimestamp(ts, TZ)
    return ts - (dt.hour * 3600 + dt.minute * 60 + dt.second)


def _code(text, code):
    return re.search(r'(?<![A-Za-z0-9_])' + re.escape(code) + r'(?![A-Za-z0-9_])', text)


class MessagesTest(unittest.TestCase):
    def setUp(self):
        self.since = _midnight(PIN) + 3 * 3600 + 10 * 60
        self.now, self.until = self.since + 50 * 60, self.since + 50 * 60 + 40 * 60
        self.ev = {'cause': 'quota', 'vendor': 'Gemini', 'card': 'Health check', 'step': 'build', 'since': self.since, 'until': self.until}

    def _say(self, ev, lang):
        return messages.sentence(ev, lang, now=self.now, tz=TZ)

    def test_both_languages_name_the_vendor_card_and_step_in_local_time(self):
        clock = datetime.fromtimestamp(self.since, TZ).strftime('%H:%M')
        en, zh = self._say(self.ev, 'en'), self._say(dict(self.ev, card='健康檢查'), 'zh-TW')
        self.assertIn('Gemini', en); self.assertIn('Health check', en); self.assertIn('building', en)
        self.assertIn(f'since {clock}', en); self.assertIn('back in about 40 minutes', en)
        self.assertIn('Gemini', zh); self.assertIn('健康檢查', zh); self.assertIn('建置', zh); self.assertIn(clock, zh); self.assertIn('40', zh)
        for text in (en, zh):
            self.assertIsNone(_code(text, 'quota')); self.assertNotIn('{', text); self.assertNotIn('None', text); self.assertNotIn('  ', text)

    def test_missing_parameters_repeats_and_a_summary(self):
        bare = {'cause': 'quota', 'vendor': '', 'card': None, 'step': ' ', 'until': self.until}
        en = self._say(bare, 'en')
        self.assertIn('back in about 40 minutes', en); self.assertNotIn('Gemini', en); self.assertNotIn('None', en); self.assertIsNone(_code(en, 'quota'))
        batch = [{'cause': 'quota', 'vendor': 'Gemini'}] * 3
        merged, zh = messages.render(batch, 'en', now=self.now, tz=TZ), messages.render(batch, 'zh-TW', now=self.now, tz=TZ)
        self.assertEqual(len(merged), 1); self.assertIn('three times', merged[0]); self.assertIn('today', merged[0]); self.assertIsNone(_code(merged[0], 'quota'))
        self.assertEqual(len(zh), 1); self.assertIn('三次', zh[0]); self.assertIn('今天', zh[0])
        told = messages.render([{'cause': 'quota', 'vendor': 'Gemini', 'summary': 'Gemini is full until this afternoon.'}], 'en', now=self.now, tz=TZ)
        self.assertEqual(told, ['Gemini is full until this afternoon.'])

    def test_reason_and_unknown_codes_stay_hidden(self):
        reason, unknown = {'reason_code': 'awaiting_confirmation', 'card': 'Health check'}, {'cause': 'not_a_real_code', 'card': 'Health check'}
        for lang in ('en', 'zh-TW', 'zh-CN', 'ja'):
            said, hidden = self._say(reason, lang), self._say(unknown, lang)
            self.assertIsNone(_code(said, 'awaiting_confirmation'), said)
            self.assertNotIn('not_a_real_code', hidden); self.assertIn('Health check', said)

    def test_a_full_slot_is_the_system_waiting_and_a_confirm_still_asks_the_person(self):
        slots = self._say({'reason_code': 'slots', 'card': '健康檢查'}, 'zh-TW')
        self.assertIn('名額', slots)
        self.assertNotIn('在等你', slots)
        self.assertIsNone(_code(slots, 'slots'))
        both = {'cause': 'other', 'reason_code': 'awaiting_confirmation', 'card': '健康檢查',
                'summary': 'awaiting_confirmation: visual change merged; waits before deploy'}
        said = self._say(both, 'zh-TW')
        self.assertIn('確認', said)
        self.assertNotIn('再看一次', said)
        self.assertNotIn('awaiting_confirmation', said)

    def test_repeats_on_different_local_days_are_not_counted_as_today(self):
        now = _midnight(PIN) + 10 * 60
        evs = [{'cause': 'quota', 'vendor': 'Gemini', 'card': '健康檢查', 'ts': _midnight(PIN) - 10 * 60},
               {'cause': 'quota', 'vendor': 'Gemini', 'card': '健康檢查', 'ts': _midnight(PIN) + 9 * 60}]
        out = messages.render(evs, 'zh-TW', now=now, tz=TZ)
        self.assertEqual(len(out), 2)
        self.assertFalse(any('兩次' in s or '今天為了' in s for s in out))
        later = _midnight(PIN) + 3 * 3600
        same = messages.render([{'cause': 'quota', 'vendor': 'Gemini', 'ts': later - 3600},
                                {'cause': 'quota', 'vendor': 'Gemini', 'ts': later - 60}], 'zh-TW', now=later, tz=TZ)
        self.assertEqual(len(same), 1)
        self.assertIn('今天', same[0]); self.assertIn('兩次', same[0]); self.assertIn('Gemini', same[0])

    def test_a_busy_host_is_not_described_as_waiting_for_the_owner(self):
        from rules import start
        held = start.cpu({'psi_cpu': 25}, {}, {'psi_cpu_max': 20}, {})
        said = messages.sentence(held, 'zh-TW', now=self.now, tz=TZ)
        self.assertNotIn('在等你', said)
        self.assertIn('25', said); self.assertIn('20', said); self.assertIn('忙', said)
        self.assertIsNone(_code(said, 'cpu'))
        self.assertNotIn('CPU pressure', said)
        lied = dict(held, summary='這張卡在等你', card='健康檢查')
        again = messages.sentence(lied, 'zh-TW', now=self.now, tz=TZ)
        self.assertNotIn('在等你', again)
        self.assertIn('25', again); self.assertIn('20', again); self.assertIn('忙', again)

    def test_scheduler_quota_lines_merge_and_speak_the_interface_language(self):
        import quest_runner as qr
        until = self.now + 40 * 60
        stamp = datetime.fromtimestamp(until, TZ).strftime('%m/%d %H:%M')
        line = f'waiting for Gemini quota until {stamp} Taipei'
        ev = qr._act({'id': 'q1', 'step': 'build'}, 'wait', line, cause='quota')
        out = messages.render([ev, dict(ev), dict(ev)], 'zh-TW', now=self.now, tz=TZ)
        self.assertEqual(len(out), 1, out)
        self.assertIn('Gemini', out[0]); self.assertIn('三次', out[0]); self.assertIn('今天', out[0])
        self.assertIn('40', out[0]); self.assertIn('分鐘', out[0])
        self.assertNotIn('waiting for', out[0]); self.assertNotIn(stamp, out[0])
        self.assertIsNone(_code(out[0], 'quota'))
        loose = qr._act({'id': 'q1', 'step': 'build'}, 'wait', 'waiting for quota: gemini weekly allowance', cause='quota')
        folded = messages.render([loose, dict(loose), dict(loose)], 'zh-TW', now=self.now, tz=TZ)
        self.assertEqual(len(folded), 1, folded)
        self.assertIn('Gemini', folded[0]); self.assertIn('三次', folded[0]); self.assertIn('今天', folded[0])
        self.assertNotIn('waiting for', folded[0])

    def test_live_and_awaiting_confirmation_are_different_sentences(self):
        live = self._say({'state': 'live', 'card': '健康檢查'}, 'zh-TW')
        waiting = self._say({'state': 'awaiting_confirmation', 'card': '健康檢查'}, 'zh-TW')
        self.assertNotEqual(live, waiting)
        self.assertIn('上線', live); self.assertNotIn('確認', live); self.assertNotIn('再看一次', live)
        self.assertIn('確認', waiting); self.assertNotIn('再看一次', waiting)
        self.assertIsNone(_code(live, 'live')); self.assertIsNone(_code(waiting, 'awaiting_confirmation'))
        as_cause = self._say({'cause': 'live', 'card': '健康檢查'}, 'zh-TW')
        as_wait = self._say({'cause': 'awaiting_confirmation', 'card': '健康檢查'}, 'zh-TW')
        self.assertNotEqual(as_cause, as_wait)
        self.assertIn('上線', as_cause); self.assertNotIn('再看一次', as_cause)
        self.assertIn('確認', as_wait); self.assertNotIn('再看一次', as_wait)
        named = self._say({'title': '健康檢查', 'state': 'live'}, 'zh-TW')
        self.assertIn('健康檢查', named); self.assertIn('上線', named); self.assertNotIn('再看一次', named)


if __name__ == '__main__':
    unittest.main()
