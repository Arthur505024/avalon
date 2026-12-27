"""When quota runs out during a review, the reviewer changes at once (another vendor first, else the same one plus a second review later).
A build waits only if the reset is within 30 minutes; otherwise the matrix gives another vendor, in the same work copy."""
import _util  # noqa: F401  replaces HOME first
import unittest

import quest_runner as qr
import vendors
from test_quest_runner import Base, NOW, WT, task

H = 3600


def paused(vendor, ts):
    """The fixed text that dispatch writes, with reset time = ts (Taipei time)."""
    return f'\n\n(quota exhausted: {vendor} is paused until {qr._taipei(ts)[:-7]} Taipei)\n'


class ReviewQuotaRepick(Base):
    def reviewing(self):
        self.built()
        self.finish('t1', 0, 'OK\n')
        self.step(quota={'codex': True}, now=NOW + 100)
        self.assertEqual(qr.load('t1')['reviewed_by'], 'codex')
        return len(self.launches)

    def test_switches_to_other_vendor_with_quota(self):
        n = self.reviewing()
        self.finish('t1', 1, paused('codex', NOW + 3 * H))
        a = self.step(quota={'codex': True, 'gemini': True, 'claude': True}, now=NOW + 130)
        st = qr.load('t1')
        self.assertEqual((a['action'], a.get('cause'), st['step'], len(self.launches)), ('advance', 'quota', 'review', n + 1))
        self.assertEqual(st['reviewed_by'], 'gemini')
        self.assertNotIn('waiting_quota', st)
        self.assertNotIn('review_fallback', st)
        self.assertEqual([(h['event'], h.get('cause')) for h in st['history'] if h['event'] == 'review-switch'], [('review-switch', 'quota')])

    def test_same_vendor_fallback_when_others_exhausted(self):
        n = self.reviewing()
        self.finish('t1', 1, paused('codex', NOW + 3 * H))
        a = self.step(quota={'codex': False, 'gemini': False, 'grok': False, 'claude': True}, now=NOW + 130)
        st = qr.load('t1')
        self.assertEqual((a['action'], a.get('cause'), len(self.launches)), ('advance', 'quota', n + 1))
        self.assertEqual((st['reviewed_by'], st['review_fallback']), ('claude', 'same-vendor'))
        self.assertIn('--kind review', self.launches[-1]['sh'])
        self.assertIn('review-switch', [h['event'] for h in st['history']])

    def test_waits_only_when_nobody_has_quota(self):
        n = self.reviewing()
        self.finish('t1', 1, paused('codex', NOW + 3 * H))
        a = self.step(quota={'codex': False, 'gemini': False, 'grok': False, 'claude': False}, now=NOW + 130)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['waiting_quota']['vendor'], st['pid'], len(self.launches)), ('wait', 'codex', None, n))

    def test_build_waits_when_reset_within_30_minutes(self):
        qr.start(task(), self.cfg, NOW)
        vendors.mark_exhausted('claude', NOW + 25 * 60, now=NOW, path=vendors.EXHAUSTED)
        self.finish('t1', 1, f'partial\n\nworktree:{WT}(路徑 /tmp/wtpath,分支 avalon/{WT})' + paused('claude', NOW + 25 * 60))
        a = self.step(quota={'claude': False, 'codex': True}, now=NOW + 60)
        st = qr.load('t1')
        self.assertEqual((a['action'], len(self.launches), st['waiting_quota']['vendor']), ('wait', 1, 'claude'))
        self.assertNotIn('crew', st)

    def test_build_repicks_vendor_when_reset_is_far_and_keeps_worktree(self):
        self.cfg = dict(self.cfg, ladder={'models': {'claude': ['sonnet'], 'codex': ['gpt-x']}, 'vendors': ['claude', 'codex'],
                                          'max_diff': {'simple': 200}})
        qr.start(task(), self.cfg, NOW)
        vendors.mark_exhausted('claude', NOW + 4 * H, now=NOW, path=vendors.EXHAUSTED)
        self.finish('t1', 1, f'partial\n\nworktree:{WT}(路徑 /tmp/wtpath,分支 avalon/{WT})' + paused('claude', NOW + 4 * H))
        a = self.step(quota={'claude': False, 'codex': True}, now=NOW + 60)
        st = qr.load('t1')
        self.assertEqual((a['action'], len(self.launches), st['step'], st['round']), ('advance', 2, 'build', 1))
        self.assertEqual(st['crew'][0], 'codex')
        self.assertEqual(st.get('climbed', []), [])
        self.assertNotIn('waiting_quota', st)
        self.assertIn(f'--use-worktree {WT}', self.launches[-1]['sh'])
        self.assertIn('codex', self.launches[-1]['sh'])
        self.assertIn(('matrix', 'quota'), [(h['event'], h.get('cause')) for h in st['history']])


if __name__ == '__main__':
    unittest.main()
