"""A review without a verdict = a broken reviewer: another one reviews, no blocker, no round; two in a row park. No merge without an ACCEPT."""
import _util  # noqa: F401
import json
import unittest

import quest_runner as qr
from test_quest_runner import Base, NOW


class NoVerdict(Base):
    def at_review(self):
        self.built()
        self.finish('t1', 0, 'OK')
        self.step()                                   # test passed -> review launched
        self.assertEqual(qr.load('t1')['step'], 'review')

    def assert_failure_switched(self, output, quota={'codex': True}, cause='reviewer_failure'):
        self.at_review()
        first = qr.load('t1')['reviewed_by']
        self.finish('t1', 1, output)
        a = self.step(quota=quota)
        st = qr.load('t1')
        self.assertEqual((a['action'], a.get('cause'), st['reviewed_by']), ('advance', cause, 'codex'))
        self.assertEqual((st['round'], st.get('blockers'), st['step']), (1, None, 'review'))
        if cause == 'reviewer_failure':
            self.assertEqual(st['review_failed_by'], [first])
        return first

    def test_grok_402_output(self):       # known quota words: change the vendor because of quota; neither way is a rejection
        self.assert_failure_switched('API error (status 402 Payment Required): Grok Build usage balance exhausted',
                                     cause='quota')

    def test_unrecognised_vendor_error(self):
        self.assert_failure_switched('upstream said: wallet empty, try later (code 4020)')

    def test_empty_output(self):
        self.assert_failure_switched('')

    def test_two_consecutive_failures_park(self):
        self.assert_failure_switched('boom one')
        self.finish('t1', 1, 'first line\nAPI error: boom two')
        a = self.step(quota={'codex': True})
        self.assertEqual((a['action'], a['cause']), ('park', 'reviewer_failure'))
        self.assertEqual(a['reason'], 'reviewer failed twice: API error: boom two')
        self.assertFalse(any(c[1:3] == ['wt', 'merge'] for c in self.cmds))

    def test_same_vendor_fallback_skips_failed_reviewer(self):   # only the same vendor has quota: do not go back to it, wait for another vendor
        self.at_review()
        self.assertEqual(qr.load('t1')['reviewed_by'], 'claude')
        self.finish('t1', 1, 'upstream said: wallet empty, try later')
        a = self.step(quota={'claude': True})
        st = qr.load('t1')
        self.assertEqual((a['action'], st.get('pid'), st['review_failed_by']), ('wait', None, ['claude']))
        self.assertEqual(self.step(quota={'claude': True})['action'], 'wait')    # still not sent to claude
        a = self.step(quota={'claude': True, 'codex': True})                     # codex has quota again: use it
        self.assertEqual((a['action'], qr.load('t1')['reviewed_by']), ('advance', 'codex'))

    def test_real_reject_unchanged(self):
        self.at_review()
        self.finish('t1', 0, 'BLOCKER: a -> foo.py:3 -> KeyError\nVERDICT: REJECT\n')
        a = self.step()
        st = qr.load('t1')
        self.assertEqual(a['action'], 'retry')
        self.assertEqual((st['round'], st['blockers']), (2, ['BLOCKER: a -> foo.py:3 -> KeyError']))
        self.assertNotIn('review_failed_by', st)

    def test_verdict_resets_failure_count(self):
        self.assert_failure_switched('boom')
        self.finish('t1', 0, 'BLOCKER: x\nVERDICT: REJECT\n')
        self.assertEqual(self.step()['action'], 'retry')
        self.assertNotIn('review_failed_by', qr.load('t1'))

    def test_cause_is_fixed_and_rescue_maps_it(self):
        import rescue
        self.assertIn('reviewer_failure', qr.CAUSES)
        self.assertEqual(qr.failure_cause('reviewer failed twice: x')[0], 'reviewer_failure')
        self.assertIn('reviewer_failure', rescue.REC_KIND)


if __name__ == '__main__':
    unittest.main()
