"""A park reason starts with the real failure, and rescue sorts by the recorded cause, so a test failure is not taken for a quota wait."""
import _util  # noqa: F401
import os, shutil, tempfile, unittest
from unittest import mock

import quest_runner as qr
import rescue

CFG = _util.fixture_config('scheduler.json', load=True)
WHY = 'test still failing after 2 round(s): flaky browser test'


class ParkReason(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(qr.state_dir(), ignore_errors=True)   # clear only the run records; other tests need the local-token in the same state folder
        fd, backlog = tempfile.mkstemp(suffix='.json')
        with os.fdopen(fd, 'w') as f:
            f.write('{"tasks": []}')
        self.addCleanup(os.remove, backlog)
        p = mock.patch.object(qr, 'BACKLOG', backlog)       # never the task list of this checkout
        p.start()
        self.addCleanup(p.stop)

    def park_via_climb(self, why):
        st = {'id': 'p1', 'step': 'test', 'round': 2, 'crew': ['claude', 'opus'], 'climbed': [], 'history': [],
              'max_diff': 50, 'started': 1}
        qr.save(st)
        with mock.patch.object(qr, 'next_rung', return_value=None), mock.patch.object(qr, '_impl', return_value=('claude', 'opus')):
            return qr.climb(st, {'id': 'p1'}, CFG, why, quota_ok={'claude': True, 'codex': False}), st

    def test_real_failure_leads_and_quota_follows(self):
        act, st = self.park_via_climb(WHY)
        self.assertTrue(act['reason'].startswith(WHY))
        self.assertLess(act['reason'].index('test still failing'), act['reason'].index('codex'))
        self.assertEqual(act['cause'], 'test_fail')

    def test_rescue_classifies_by_recorded_cause(self):
        _, st = self.park_via_climb(WHY)
        self.assertEqual(rescue.classify(st)[0], 'test')

    def test_text_fallback_without_cause(self):
        _, st = self.park_via_climb(WHY)
        for h in st['history']:
            h.pop('cause', None)
        self.assertEqual(rescue.classify(st)[0], 'quota')   # only a record without a cause is sorted by its words

    def test_pure_quota_park_stays_quota(self):
        _, st = self.park_via_climb('build output was empty')
        self.assertEqual(rescue.classify(st)[0], 'quota')

    def test_a_tool_that_is_not_installed_is_not_out_of_quota(self):
        gone = {'codex': 'not installed'}
        with mock.patch('model_matrix.connections', return_value=({'claude': {}}, gone)):
            act, st = self.park_via_climb('build output was empty')
        self.assertNotIn('codex', act['reason'])
        self.assertNotEqual(rescue.classify(st)[0], 'quota')   # nothing would ever give it quota: do not wait for it

    def test_a_tool_with_a_damaged_sign_in_is_not_out_of_quota(self):
        for why_not, named in (('not signed in', False), ('沒有登入或還沒檢查到', False), ('codex 額度已用 95%', True)):
            with self.subTest(why_not):
                row = {'agent': 'codex', 'modes': ['read', 'work'], 'installed': True, 'logged_in': None, 'ready': False, 'why_not': why_not}
                path = os.path.join(rescue.paths.STATE, 'roster.json')
                self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
                rescue.nightly.wjson(path, {'agents': [row]})
                act, st = self.park_via_climb('build output was empty')
                self.assertEqual('codex' in act['reason'], named)
                self.assertEqual(rescue.classify(st)[0] == 'quota', named)

    def test_guard_and_crash_with_quota_note_not_rescued_as_quota(self):
        for why, cause in (('scope still failing after 2 round(s): tests removed without contract permission (removes_tests): test_foo', 'guard'),
                           ('build still failing after 2 round(s): build exited 1\nTraceback (most recent call last):', 'crash')):
            st = {'history': [{'event': 'park', 'cause': cause,
                               'detail': f'parked at round 2: {why}; ladder exhausted, and no quota to dispatch: codex'}]}
            self.assertNotIn(rescue.classify(st)[0], ('quota', 'test', 'transient', 'merge'), cause)

    def test_recorded_quota_without_quota_phrase_is_quota(self):
        for d in ('parked at round 2: ladder exhausted (grade, model, vendor): build still failing after 2 round(s): build exited 1\n'
                  'Error: [API Error: Individual quota reached for gemini-2.5-pro. Please wait before retrying.]',
                  'parked at round 1: waited 26 h for quota (claude)'):
            st = {'history': [{'event': 'park', 'cause': 'quota', 'detail': d}]}
            self.assertEqual(rescue.classify(st)[0], 'quota', d)

    def test_lacking_vendors_parsed_from_new_text(self):
        roster = {'agents': [{'agent': 'codex'}, {'agent': 'gemini'}]}
        self.assertEqual(rescue._lacking('x failed; ladder exhausted, and no quota to dispatch: codex, gemini (reset time: see dispatch who)', roster), ['codex', 'gemini'])


if __name__ == '__main__':
    unittest.main()
