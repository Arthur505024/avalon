"""A cooldown for reviewers across cards: after grok gave no verdict on two cards, the third skips it; the cooldown expires, or a verdict ends it.
In cooldown it may still be the same-vendor fallback. A log that has not grown for 8 minutes changes the reviewer and kills its processes."""
import _util  # noqa: F401
import os, signal, subprocess, sys, time
import unittest
from unittest import mock

import quest_runner as qr
import review_cooldown as rc
import test_quest_runner as tq
from test_quest_runner import Base, NOW

Q = {'grok': True, 'codex': True}


class Cooldown(Base):
    def setUp(self):
        super().setUp()
        self.cfg = dict(self.cfg, review_vendors=['grok', 'codex', 'gemini', 'claude'])
        self.clock = NOW + 6 * 7200                                      # for the calls that get no time from the caller
        p = mock.patch.object(rc, 'time', mock.Mock(wraps=time, time=lambda: self.clock))
        p.start()
        self.addCleanup(p.stop)

    def at_review(self, now):
        """Open a new card (again under the name t1) and go on until the review has started."""
        os.path.exists(qr._path('t1')) and os.remove(qr._path('t1'))
        self.built()
        self.finish('t1', 0, 'OK')
        a = self.step(quota=Q, now=now)
        self.assertEqual(qr.load('t1')['step'], 'review')
        return a

    def grok_fails(self, now):
        self.at_review(now)
        self.assertEqual(qr.load('t1')['reviewed_by'], 'grok')
        self.finish('t1', 1, '')
        a = self.step(quota=Q, now=now + 60)
        self.assertEqual((a['action'], qr.load('t1')['reviewed_by']), ('advance', 'codex'))

    def test_1210_two_no_verdicts_then_third_card_skips_grok(self):
        self.grok_fails(NOW)
        self.assertEqual(rc.cooling(NOW + 120), {})                       # once is not enough for a cooldown
        self.grok_fails(NOW + 600)
        why = rc.cooling(NOW + 700)['grok']
        self.assertRegex(why, r'^cooldown: 2 no-verdicts since \d\d:\d\d$')
        a = self.at_review(NOW + 1200)
        st = qr.load('t1')
        self.assertEqual(st['reviewed_by'], 'codex')
        self.assertIn(f'skipped grok ({why})', a['reason'])
        rec = [h['detail'] for h in st['history'] if h['event'] == 'reviewer'][-1]
        self.assertIn(f'grok ({why})', rec)
        self.finish('t1', 0, 'VERDICT: ACCEPT\n')
        self.step(quota=Q, now=NOW + 1300)
        review = [s for s in qr.load('t1')['stages'] if s['step'] == 'review'][-1]
        self.assertIn(why, review['summary'])                             # the board's text for the review

    def test_cooldown_expires(self):
        rc.record_no_verdict('grok', self.cfg, NOW)
        rc.record_no_verdict('grok', self.cfg, NOW + 60)
        self.assertIn('grok', rc.cooling(NOW + 60 + 3599))
        self.assertEqual(rc.cooling(NOW + 60 + 3600), {})
        self.at_review(NOW + 60 + 3600)
        self.assertEqual(qr.load('t1')['reviewed_by'], 'grok')

    def test_old_no_verdict_outside_window_does_not_count(self):
        rc.record_no_verdict('grok', self.cfg, NOW)
        rc.record_no_verdict('grok', self.cfg, NOW + 3600)
        self.assertEqual(rc.cooling(NOW + 3601), {})

    def test_verdict_on_running_review_ends_cooldown_early(self):
        rc.record_no_verdict('grok', self.cfg, NOW)
        self.at_review(NOW + 60)                                          # only once: grok still gets work
        self.assertEqual(qr.load('t1')['reviewed_by'], 'grok')
        rc.record_no_verdict('grok', self.cfg, NOW + 120)                 # a second time on another card: cooldown
        self.assertIn('grok', rc.cooling(NOW + 180))
        self.finish('t1', 0, 'BLOCKER: x\nVERDICT: REJECT\n')
        self.step(quota=Q, now=NOW + 240)
        self.assertEqual(rc.cooling(NOW + 300), {})

    def test_cooling_vendor_still_same_vendor_fallback(self):
        rc.record_no_verdict('claude', self.cfg, NOW)
        rc.record_no_verdict('claude', self.cfg, NOW + 60)
        st = {'agent': 'claude', 'model': 'sonnet', 'history': []}
        who = qr._reviewer(st, {'claude': True}, {}, self.cfg, NOW + 120)
        self.assertEqual((who[0], st.get('review_fallback')), ('claude', 'same-vendor'))

    def test_silent_first_review_cut_at_8_min(self):
        self.at_review(NOW)                                               # the log stays empty (grok had no earlier failure)
        self.assertIsNone(self.step(quota=Q, now=NOW + 7 * 60))         # 7 minutes: still waiting
        a = self.step(quota=Q, now=NOW + 8 * 60)
        st = qr.load('t1')
        self.assertEqual((a['action'], a['cause'], st['reviewed_by']), ('advance', 'reviewer_failure', 'codex'))
        self.assertTrue(self.kill.called)
        self.assertEqual(rc.cooling(NOW + 8 * 60), {})                    # once is not enough for a cooldown

    def test_second_silent_review_starts_cooldown(self):
        rc.record_no_verdict('grok', self.cfg, NOW)
        self.at_review(NOW + 60)
        self.assertIsNone(self.step(quota=Q, now=NOW + 60 + 7 * 60))
        self.assertEqual(self.step(quota=Q, now=NOW + 60 + 8 * 60)['cause'], 'reviewer_failure')
        self.assertIn('grok', rc.cooling(NOW + 60 + 8 * 60))

    def test_log_growth_resets_silence(self):
        self.at_review(NOW)
        self.assertIsNone(self.step(quota=Q, now=NOW + 5 * 60))
        with open(qr.load('t1')['log'], 'w') as f:
            f.write('partial\n')
        self.assertIsNone(self.step(quota=Q, now=NOW + 6 * 60))
        self.assertIsNone(self.step(quota=Q, now=NOW + 13 * 60))        # only 7 minutes, counted from minute 6
        self.assertEqual(self.step(quota=Q, now=NOW + 14 * 60)['cause'], 'reviewer_failure')

    def test_verdict_between_failures_does_not_reset_count(self):
        self.grok_fails(NOW)                                              # blank
        self.at_review(NOW + 300)
        self.finish('t1', 0, 'VERDICT: ACCEPT\n')                         # ACCEPT
        self.step(quota=Q, now=NOW + 360)
        self.grok_fails(NOW + 1200)                                       # blank (within 20 minutes)
        self.assertRegex(rc.cooling(NOW + 1260)['grok'], r'^cooldown: 2 no-verdicts')
        self.at_review(NOW + 1300)
        self.assertEqual(qr.load('t1')['reviewed_by'], 'codex')

    def test_skip_reason_survives_reject_with_blockers(self):
        rc.record_no_verdict('grok', self.cfg, NOW)
        rc.record_no_verdict('grok', self.cfg, NOW + 60)
        why = rc.cooling(NOW + 120)['grok']
        self.at_review(NOW + 120)
        self.finish('t1', 0, 'BLOCKER: a\nBLOCKER: b\n白話原因:壞了\nVERDICT: REJECT\n')
        self.step(quota=Q, now=NOW + 180)
        review = [s for s in qr.load('t1')['stages'] if s['step'] == 'review'][-1]
        self.assertIn(why, review['summary'])
        self.assertTrue(review['summary'].startswith('VERDICT: REJECT'))
        self.assertLessEqual(len(review['summary'].splitlines()), 3)

    def test_params_bounds(self):
        self.assertEqual(rc.params({}), {'window_min': 60, 'cooldown_min': 60, 'silent_min': 8})
        p = rc.params({'review_cooldown': {'window_min': 1, 'cooldown_min': 9999, 'silent_min': 'x'}})
        self.assertEqual(p, {'window_min': 5, 'cooldown_min': 720, 'silent_min': 8})
        self.assertEqual(rc.params(_util.fixture_config('scheduler.json', load=True))['silent_min'], 8)
        self.assertEqual(rc.params({'review_cooldown': {'silent_min': {'grok': {'full': 13}}}})['silent_min'], 8)

    def note(self):
        return next(h['detail'] for h in reversed(qr.load('t1')['history']) if h['event'] == 'review-switch')

    def list_review(self, now):
        os.path.exists(qr._path('t1')) and os.remove(qr._path('t1'))
        self.built()
        st = qr.load('t1')
        st['blockers'] = ['BLOCKER: x']
        qr.save(st)
        self.finish('t1', 0, 'OK')
        return self.step(quota=Q, now=now)

    def test_silent_minutes_by_vendor_and_pass(self):
        shipped = {'review_cooldown': {'silent_min': {'grok': {'full': 13}, 'gemini': {'full': 13}}}}   # same form as the shipped value
        pairs = (('grok', 'full'), ('gemini', 'full'), ('grok', 'list'), ('gemini', 'list'), ('codex', 'full'), ('claude', 'list'))
        bad = {'review_cooldown': {'silent_min': {'grok': {'full': 'no'}, 'gemini': 13}}}
        self.assertEqual([rc.silent_for(shipped, v, k) for v, k in pairs], [13, 13, 8, 8, 8, 8])
        self.assertEqual((rc.silent_for({}, 'grok', 'full'), rc.silent_for({'review_cooldown': {'silent_min': 'x'}}, 'a', 'full'),
                          rc.silent_for(bad, 'grok', 'full'), rc.silent_for(bad, 'gemini', 'list'),
                          rc.silent_for({'review_cooldown': {'silent_min': 1}}, 'codex', 'list')), (8, 8, 8, 8, 2))
        self.cfg = dict(self.cfg, **shipped)
        self.at_review(NOW)
        self.assertIsNone(self.step(quota=Q, now=NOW + 12 * 60))
        self.assertEqual(self.step(quota=Q, now=NOW + 13 * 60)['cause'], 'reviewer_failure')
        self.assertIn('no output for 13 min', self.note())
        self.assertEqual(rc.load()['grok']['full'], [0])                 # full review without a verdict: noted only at its end
        self.cfg = dict(self.cfg, review_vendors=['codex', 'grok', 'gemini', 'claude'])
        self.at_review(NOW + 7200)
        self.assertEqual(qr.load('t1')['reviewed_by'], 'codex')
        self.assertIsNone(self.step(quota=Q, now=NOW + 7200 + 7 * 60))
        self.assertEqual(self.step(quota=Q, now=NOW + 7200 + 8 * 60)['cause'], 'reviewer_failure')
        self.assertIn('no output for 8 min', self.note())
        self.cfg = dict(self.cfg, review_vendors=['grok', 'codex', 'gemini', 'claude'])
        a = self.list_review(NOW + 14400)
        self.assertEqual((qr.load('t1')['reviewed_by'], 'second pass' in a['reason']), ('grok', True))
        self.assertIsNone(self.step(quota=Q, now=NOW + 14400 + 7 * 60))
        self.step(quota=Q, now=NOW + 14400 + 8 * 60)
        self.assertIn('no output for 8 min', self.note())
        self.assertEqual(rc.load()['grok']['full'], [0])                 # the list pass adds nothing
        self.at_review(NOW + 20000)
        self.finish('t1', 0, 'VERDICT: ACCEPT\n')
        self.step(quota=Q, now=NOW + 20100)
        self.assertEqual(rc.load()['grok']['full'], [0, 1])              # full review with a verdict: added at its end

    def test_often_no_verdict_goes_behind_on_full_review_only(self):
        early = {'agent': 'claude', 'model': 'sonnet', 'history': [], 'step': 'review'}
        for i in range(4):
            rc.record_no_verdict('grok', self.cfg, NOW + i * 7200, full=True)
        self.assertEqual(qr._reviewer(dict(early), Q, {}, self.cfg, NOW + 4 * 7200)[0], 'grok')
        rc.record_no_verdict('grok', self.cfg, NOW + 4 * 7200, full=True)
        a = self.at_review(NOW + 5 * 7200)
        self.assertEqual(qr.load('t1')['reviewed_by'], 'codex')
        self.assertIn('skipped grok (behind: 5 of last 5 full reviews gave no verdict)', a['reason'])
        listed = dict(early, blockers=['BLOCKER: x'])
        self.assertEqual(qr._reviewer(listed, Q, {}, self.cfg, NOW + 5 * 7200)[0], 'grok')
        self.assertNotIn('behind', listed.get('review_skip') or '')
        self.assertEqual(qr._reviewer(dict(early), {'grok': True}, {}, self.cfg, NOW + 5 * 7200)[0], 'grok')
        own = dict(early, agent='grok', model='grok-4')                  # the builder can never review its own work: not noted as skipped
        qr._reviewer(own, Q, {}, self.cfg, NOW + 5 * 7200)
        self.assertNotIn('behind', own.get('review_skip') or '')
        for _ in range(6):
            rc.record_verdict('grok', full=True)
        self.assertEqual(rc.load()['grok']['full'], [0, 0, 0, 0, 1, 1, 1, 1, 1, 1])
        self.assertEqual(qr._reviewer(dict(early), Q, {}, self.cfg, NOW + 6 * 7200)[0], 'grok')

    def test_results_older_than_seven_days_are_forgotten(self):
        for i in range(5):
            rc.record_no_verdict('grok', self.cfg, NOW + i, full=True)
        week = 7 * 86400
        self.assertIn('grok', rc.behind_reasons(['grok'], NOW + week))
        self.assertEqual(rc.behind_reasons(['grok'], NOW + week + 1), {})
        self.clock = NOW + week + 5
        rc.record_verdict('grok', full=True)
        self.assertEqual((rc.load()['grok']['full'], rc.load()['grok']['full_at']), ([1], [self.clock]))
        rc._save({'grok': {'fails': [], 'until': 0, 'full': [0] * 10}})    # the file from before times were stored
        self.assertEqual(rc.behind_reasons(['grok'], NOW), {})
        early = {'agent': 'claude', 'model': 'sonnet', 'history': [], 'step': 'review'}
        self.assertEqual(qr._reviewer(early, Q, {}, self.cfg, NOW)[0], 'grok')
        rc.record_no_verdict('grok', self.cfg, NOW, full=True)
        self.assertEqual(rc.load()['grok']['full'], [0])


class KillTree(unittest.TestCase):
    def test_kills_vendor_in_its_own_session(self):
        """The outer process (like dispatch) starts the vendor in a new session; killing the outer one must kill the vendor too."""
        inner = 'import subprocess,sys,time; p=subprocess.Popen(["sleep","60"],start_new_session=True); print(p.pid,flush=True); time.sleep(60)'
        outer = subprocess.Popen([sys.executable, '-c', inner], stdout=subprocess.PIPE, text=True, start_new_session=True)
        vendor = int(outer.stdout.readline())
        self.addCleanup(lambda: [os.kill(p, signal.SIGKILL) for p in (vendor, outer.pid) if os.path.exists(f'/proc/{p}')])
        qr._kill_tree(outer.pid)
        outer.wait(5)
        for _ in range(50):
            if not os.path.exists(f'/proc/{vendor}'):
                break
            time.sleep(0.1)
        self.assertFalse(os.path.exists(f'/proc/{vendor}'))


class FinalReview(Base):
    planned, close_kids = tq.Heavy.planned, tq.Heavy.close_kids     # do not inherit the tests of Heavy

    def setUp(self):
        super().setUp()
        self.cfg, self.h = tq.CFG, tq.task(grade='heavy', priority='P1')
        with open(self.backlog, 'w') as f:
            tq.json.dump({'tasks': [self.h]}, f)

    def final_review(self, out, now):
        """The read-only check of a mothership, reviewed by grok; returns the result."""
        os.path.exists(qr._path('t1')) and os.remove(qr._path('t1'))
        self.planned(2)
        self.close_kids()
        self.step(self.h, now=now)
        with mock.patch.object(qr, '_final_cmd', return_value=None):
            self.step(self.h, quota={'grok': True}, now=now)
            self.assertEqual(qr.load('t1')['reviewed_by'], 'grok')
            if out is None:
                return self.step(self.h, quota={'grok': True}, now=now + 8 * 60)   # the log has not grown for 8 minutes
            self.finish('t1', 1, out)
            return self.step(self.h, quota={'grok': True}, now=now + 60)

    def test_final_no_verdicts_count_toward_cooldown(self):
        self.final_review('', NOW)
        self.assertEqual(rc.cooling(NOW + 120), {})
        a = self.final_review(None, NOW + 600)
        self.assertIn('no verdict', a['reason'])
        self.assertIn('grok', rc.cooling(NOW + 1200))


if __name__ == '__main__':
    unittest.main()
