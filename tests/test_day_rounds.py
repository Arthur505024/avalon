"""Planned manual resets.
- decide.planned_refill / outlook / pick: a planned reset counts as usable quota only while it can still be used
- resets.advice: with a plan, use its threshold (90%) and give no reminder before not_before
Fake times and temporary files; the live site is not read and no AI tool is called."""
import _util  # noqa: F401  replaces HOME first
import datetime
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import decide
import resets

TPE = datetime.timezone(datetime.timedelta(hours=8))
DAY, HOUR = 86400, 3600
POL = _util.fixture_config('policy.json', load=True)


def tpe(h, mi, day=2, month=12):
    return datetime.datetime(2026, month, day, h, mi, tzinfo=TPE).timestamp()


# The plan: burn after the reset on 12/3 16:00, full reset at about 90% (it expires on 12/11 06:00); next scheduled reset on 12/10 16:00.
NOT_BEFORE = tpe(16, 0, day=3)
NEXT_NATURAL = tpe(16, 0, day=10)
EXPIRES = tpe(6, 0, day=11)


def resets_file(path, used=False, expires='2026-12-11T06:00+08:00', planned=None, kind='full'):
    p = {'press_when_used_pct': 90, 'not_before': '2026-12-03T16:00+08:00'} if planned is None else planned
    r = {'kind': kind, 'expires': expires, 'used': used}
    if p:
        r['planned'] = p
    json.dump({'resets': [r]}, open(path, 'w'))


class PlannedCase(unittest.TestCase):
    def setUp(self):
        _util.use_fixture_policy(self, decide)
        self.state = tempfile.mkdtemp(prefix='planned-test-')
        self.addCleanup(shutil.rmtree, self.state, True)
        for attr, val in (('STATE', self.state), ('LEDGER', f'{self.state}/ledger.jsonl')):
            p = mock.patch.object(decide, attr, val)
            p.start()
            self.addCleanup(p.stop)
        self.rpath = f'{self.state}/claude-resets.json'

    def roster(self, now, used, reset, five_used=10):
        json.dump({'agents': [{'agent': 'claude', 'ready': True, 'quota': {'checked_at': now, 'windows': [
            {'name': 'week', 'used_pct': used, 'resets_at': reset}, {'name': '5h', 'used_pct': five_used, 'resets_at': now + 2 * HOUR}]}}]},
            open(f'{self.state}/roster.json', 'w'))

    def claude(self, now):
        return next(r for r in decide.outlook(now) if r['agent'] == 'claude')

    def base(self, used, now=None, reset=NEXT_NATURAL):
        """Usable amount without a plan: reserve and floor shrink toward the reset (never below floor_min). now=None = the start of the week."""
        f = 1.0 if now is None else max(0.0, min(1.0, (reset - now) / (7 * DAY)))
        return round(100 - used - round(POL['reserve']['claude'] * f, 2) - max(POL.get('floor_min', 1), POL['floor']['week_left'] * f), 1)


class PlannedRefill(PlannedCase):
    def test_before_not_before_no_extra(self):
        """Now (the evening of 12/1, 78% of the week used, scheduled reset on 12/3 16:00, about 41 hours): the plan cannot be used yet, so the
        ordinary rules hold. Reserve and floor are down to about 1/4, so about 16% is usable, about 9% per day (use)."""
        resets_file(self.rpath)
        now = tpe(22, 40, day=1)
        self.roster(now, 78, NOT_BEFORE)
        c = self.claude(now)
        self.assertNotIn('planned_refill', c)
        self.assertEqual(c['usable'], self.base(78, now, NOT_BEFORE))
        self.assertGreater(c['usable'], 15)
        self.assertEqual(c['level'], 'use')

    def test_during_burn_adds_refill(self):
        """12/3 16:05, plan active: reserve 0, floor 100 − 90 = 10; usable 100 − 0 − 10 + 90 = 180, ÷ 7 days ≈ 25.7% per day → waste."""
        resets_file(self.rpath)
        now = NOT_BEFORE + 300
        self.roster(now, 0, NEXT_NATURAL)
        c = self.claude(now)
        self.assertEqual(c['planned_refill'], 90.0)
        self.assertEqual((c['reserve'], c['floor']), (0.0, 10.0))
        self.assertEqual(c['usable'], 180.0)
        self.assertEqual(c['need_per_day'], round((c['usable']) / ((NEXT_NATURAL - now) / DAY), 1))
        self.assertEqual(c['level'], 'waste')
        self.assertEqual(c['planned']['until'], NEXT_NATURAL)       # expires (12/11 06:00) after the next scheduled reset: usable until 12/10 16:00

    def test_mid_week_without_plan_would_be_tight(self):
        """70% used, 5 days left. No plan: (100−70−15×5/7−10×5/7)/5 ≈ 2.4%/day (tight); with it: (100−70−0−10+90)/5 = 22%/day (waste)."""
        now = tpe(16, 0, day=5)
        self.roster(now, 70, NEXT_NATURAL)
        self.assertEqual(self.claude(now)['level'], 'tight')
        resets_file(self.rpath)
        c = self.claude(now)
        self.assertEqual((c['usable'], c['need_per_day'], c['level']), (110.0, 22.0, 'waste'))

    def test_after_press_marked_used(self):
        resets_file(self.rpath, used=True)
        now = tpe(16, 0, day=6)
        self.roster(now, 5, NEXT_NATURAL)
        c = self.claude(now)
        self.assertNotIn('planned_refill', c)
        self.assertEqual(c['usable'], self.base(5, now))

    def test_after_expiry(self):
        resets_file(self.rpath, expires='2026-12-05T06:00+08:00')
        now = tpe(7, 0, day=5)
        self.roster(now, 50, NEXT_NATURAL)
        self.assertNotIn('planned_refill', self.claude(now))
        # it expires before the scheduled reset: usable until it expires
        self.assertEqual(decide.planned_refill('claude', NEXT_NATURAL, tpe(5, 0, day=5), path=self.rpath)['until'], tpe(6, 0, day=5))

    def test_no_plan_fable_kind_or_bad_plan(self):
        now = NOT_BEFORE + 3600
        for kw in ({'planned': {}}, {'kind': 'fable'}, {'planned': {'press_when_used_pct': 'x'}},
                   {'planned': {'press_when_used_pct': 90, 'not_before': 'garbage'}}, {'planned': {'press_when_used_pct': 150}}):
            resets_file(self.rpath, **kw)
            self.assertIsNone(decide.planned_refill('claude', NEXT_NATURAL, now, path=self.rpath), kw)
        resets_file(self.rpath)
        self.assertIsNone(decide.planned_refill('gemini', NEXT_NATURAL, now, path=self.rpath))
        os.remove(self.rpath)
        self.assertIsNone(decide.planned_refill('claude', NEXT_NATURAL, now, path=self.rpath))


class ReserveNeverUndercut(PlannedCase):
    def test_floor_still_blocks_past_press_threshold(self):
        """With a plan, reserve 0 and floor = 100 − threshold (90 → 10%): at 95% used (5% of the week left < 10%) pick() gives it no work,
        because the owner uses the reset at 90%; nothing is used past the threshold. (Threshold 100 means floor 0: see test_quota_decisions.)"""
        resets_file(self.rpath)
        now = tpe(16, 0, day=6)
        self.roster(now, 95, NEXT_NATURAL)
        c = self.claude(now)
        self.assertEqual(c['level'], 'tight')                       # used ≥ threshold: time for the owner to use the reset, no more work
        self.assertTrue(c['at_press_threshold'])
        self.assertEqual(c['usable'], 0.0)                          # the refill does not count, and the 5% that is left is below the floor
        with mock.patch.object(decide.time, 'time', lambda: now), mock.patch.object(decide, 'verified_ok', lambda a: True), mock.patch.object(decide, '_estimates', lambda: (None, {})):
            r = decide.pick('review')
        self.assertNotIn('claude', [s['agent'] for s in r['scores']])

    def test_pick_prefers_claude_during_burn(self):
        now = tpe(16, 0, day=5)
        self.roster(now, 40, NEXT_NATURAL)
        with mock.patch.object(decide, 'verified_ok', lambda a: True), mock.patch.object(decide, '_estimates', lambda: (None, {})), \
                mock.patch.object(decide.time, 'time', lambda: now):
            plain = decide.pick('review')['scores'][0]['score']
            resets_file(self.rpath)
            planned = decide.pick('review')['scores'][0]['score']
        self.assertGreater(planned, plain)


class PlannedAdvice(unittest.TestCase):
    def go(self, pct, now, nat=NEXT_NATURAL, **kw):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        resets_file(f'{d}/r.json', **kw)
        return [a for a in resets.advice({'seven_day': {'used_pct': pct, 'resets_at': nat}}, now, resets=resets.load(f'{d}/r.json'),
                                         est={}, hist=[]) if a['reason'] == 'press']

    def test_press_at_planned_threshold(self):
        now = tpe(16, 0, day=6)                                     # 4 days before the scheduled reset
        self.assertEqual(self.go(88, now), [])                     # past the ordinary threshold of 85%, but the plan says 90%
        a = self.go(90, now)
        self.assertEqual(len(a), 1)
        self.assertTrue(a[0]['planned'])
        self.assertIn('your plan: at 90% used', a[0]['text'])
        self.assertEqual(a[0]['value'], 90)                        # 4 days ≥ the 3 days known from experience: all of the refilled 90% can be used
        self.assertIn('about 90% more of the week', a[0]['text'])

    def test_not_before_and_used(self):
        self.assertEqual(self.go(95, tpe(10, 0, day=2), nat=NOT_BEFORE), [])     # 95% used on 12/2, but the plan says not before 12/3 16:00
        self.assertEqual(self.go(95, tpe(16, 0, day=6), used=True), [])

    def test_without_plan_keeps_old_threshold(self):
        self.assertEqual(len(self.go(86, tpe(16, 0, day=6), planned={})), 1)

    def test_public_shows_plan(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        resets_file(f'{d}/r.json')
        p = resets.public(tpe(10, 0), resets=resets.load(f'{d}/r.json'))[0]
        self.assertEqual(p['planned'], {'press_when_used_pct': 90, 'not_before': NOT_BEFORE})


if __name__ == '__main__':
    unittest.main()
