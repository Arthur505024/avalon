"""Every retry, park and wait logs a fixed class and one line of text; the history has no diffstat, and the board shows the latest reason."""
import json, os, sys, unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(os.path.dirname(os.path.dirname(HERE)), 'tests'), os.path.dirname(HERE)]
import _util
import quest_board, quest_runner, rescue, scheduler

NOW = 1796354000
GEMINI_QUOTA = ('build exited 1\nError: [API Error: Individual quota reached for gemini-2.5-pro. '
                'Please wait before retrying.]\n orchestration/x.py | 12 +++---\n 1 file changed, 9 insertions(+)')
REVIEW = 'review rejected\nVERDICT: REJECT\nBLOCKER: the new branch never writes the summary'
TESTS = 'tests failed (exit 1)\nFAIL: test_board (test_x.Board)\nAssertionError: 3 != 4'


class Classifier(unittest.TestCase):
    def test_vendor_quota_message_is_quota(self):
        kind, summary = quest_runner.failure_cause(GEMINI_QUOTA)
        self.assertEqual(kind, 'quota')
        self.assertIn('Individual quota reached', summary)

    def test_review_reject_and_test_fail(self):
        self.assertEqual(quest_runner.failure_cause(REVIEW)[0], 'review_reject')
        self.assertEqual(quest_runner.failure_cause(TESTS),
                         ('test_fail', 'tests failed (exit 1) — FAIL: test_board (test_x.Board)'))

    def test_headline_beats_noise_in_test_output(self):
        why = ('tests failed (1); last 40 lines:\nERROR: test_codex_quota_exhausted_stops_it (t.Q)\nFAILED (failures=1)\n'
               'review complete: 4/4 after images described, verdict REJECT\n0 pools, 0 cost keys\n')
        kind, summary = quest_runner.failure_cause(why)
        self.assertEqual(kind, 'test_fail')
        self.assertTrue(summary.startswith('tests failed (1)'), summary)
        st = _st()
        with patch.object(quest_runner, '_launch_build', return_value=None):
            act = quest_runner._retry(st, {}, {}, why, NOW)
        self.assertEqual((act['cause'], st['history'][-1]['cause']), ('test_fail', 'test_fail'))
        self.assertNotIn('verdict REJECT', st['history'][-1]['detail'])

    def test_dispatch_and_vendor_quota_texts(self):
        for text in ('build exited 1 (no worktree in output)\nclaude 現在不可調度:5h 額度已用 94%。\n',
                     'build exited 1\nerror: quota exceeded for project', 'build exited 1\n{"error": "usage_limit_reached"}'):
            self.assertEqual(quest_runner.failure_cause(text)[0], 'quota', text)
        self.assertIn('額度已用', quest_runner.failure_cause('build exited 1\nclaude 現在不可調度:5h 額度已用 94%。')[1])

    def test_scope_guard_retries_are_guard(self):
        for why in ('寫死數增加:orchestration/improve.py 0 → 1,例:第 75 行 quota_error = 3',
                    'tests removed without contract permission (removes_tests): test_reject_quota_error',
                    '刪頁面要先上線轉址,下一張卡再刪檔:tasks.html'):
            self.assertEqual(quest_runner.failure_cause(why)[0], 'guard', why)
            st = _st()
            with patch.object(quest_runner, '_launch_build', return_value=None):
                act = quest_runner._retry(st, {}, {}, why, NOW, cause='guard')
            self.assertEqual((act['cause'], st['history'][-1]['cause']), ('guard', 'guard'))

    def test_other_categories_and_fixed_list(self):
        cases = {'parked at round 2: scope check: outside allowed paths': 'guard',
                 'merge failed: CONFLICT (content) in a.py': 'merge_conflict',
                 'build timed out\nlast lines': 'timeout',
                 'build exited 1\nTraceback (most recent call last):': 'crash',
                 'something odd': 'other', '': 'other'}
        for text, want in cases.items():
            kind, summary = quest_runner.failure_cause(text)
            self.assertEqual(kind, want, text)
            self.assertIn(kind, quest_runner.CAUSES)
            self.assertLessEqual(len(summary), 160)
            self.assertNotIn('\n', summary)

    def test_summary_skips_diffstat(self):
        kind, summary = quest_runner.failure_cause('build exited 1\n a.py | 3 ++-\n 1 file changed, 2 insertions(+)')
        self.assertEqual((kind, summary), ('crash', 'build exited 1'))

    def test_shares_rescue_patterns(self):
        pats = dict(quest_runner._cause_patterns())
        for p in rescue.QUOTA:
            self.assertIn(p.lower(), pats['quota'])
        for p in rescue.TESTS:
            self.assertIn(p.lower(), pats['test_fail'])
        for p in rescue.TRANSIENT:
            self.assertIn(p.lower(), pats['timeout'])


def _st():
    return {'id': 'q1', 'step': 'build', 'round': 1, 'max_rounds': 3, 'history': [], 'grade': 'simple'}


class RunnerRecords(unittest.TestCase):
    def test_retry_stores_cause_summary_not_diffstat(self):
        st = _st()
        with patch.object(quest_runner, '_launch_build', return_value=None):
            act = quest_runner._retry(st, {}, {}, GEMINI_QUOTA, NOW)
        self.assertEqual((act['action'], act['reason'], st['round']), ('retry', 'round 2: build exited 1', 2))
        self.assertEqual(act['cause'], 'quota')
        ev = st['history'][-1]
        self.assertEqual((ev['event'], ev['cause']), ('retry', 'quota'))
        self.assertIn('Individual quota reached', ev['detail'])
        self.assertNotIn('file changed', ev['detail'])
        self.assertTrue(st['fail'].endswith('insertions(+)'))       # the fix round still gets the full text

    def test_park_and_wait_actions_carry_cause(self):
        st = _st()
        self.assertEqual(quest_runner._act(st, 'wait', 'waiting for gemini quota until 12/08 00:00 Taipei')['cause'], 'quota')
        self.assertEqual(quest_runner._act(st, 'park', 'review still failing: VERDICT: REJECT')['cause'], 'review_reject')
        self.assertNotIn('cause', quest_runner._act(st, 'advance', 'build relaunched'))


class BoardCauses(unittest.TestCase):
    def test_board_sidecar_has_latest_cause_per_card(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            (root / 'quest-runs' / 'parked').mkdir(parents=True)
            hist = [{'event': 'retry', 'ts': NOW - 50, 'detail': 'tests failed (exit 1)', 'cause': 'test_fail'},
                    {'event': 'park', 'ts': NOW - 10, 'detail': 'parked at round 3: merge failed: conflict in a.py'}]
            (root / 'quest-runs' / 'parked' / 'p1.json').write_text(json.dumps(
                {'id': 'p1', 'step': 'parked', 'round': 3, 'history': hist, 'started': NOW - 90}))
            cards = [{'id': i, 'title': i, 'status': 'paused' if i == 'p1' else 'todo', 'priority': 'P1', 'grade': 'simple',
                      'contract': {'done_when': 'x', 'allowed_paths': ['a'], 'verify': ['t']}} for i in ('p1', 'p2')]
            snap = {'now': NOW, 'running': [], 'data_at': NOW, 'taipei_hm': '11:00', 'quota_ok': {'claude': True},
                    'unmerged_count': 0, 'psi_cpu': 1, 'psi_mem': 1, 'quests': scheduler._quests(cards)}
            cfg = scheduler.load_config(_util.fixture_config('scheduler.json'))
            acts = [{'id': 'p2', 'action': 'wait', 'cause': 'quota', 'summary': 'waiting for codex quota'}]
            quest_board.publish(root, {c['id']: c for c in cards}, snap, cfg, acts, scheduler._board_queue)
            side = json.loads((root / 'quest-board-causes.json').read_text())
            self.assertEqual(side['cards']['p1']['category'], 'merge_conflict')
            self.assertEqual(side['cards']['p2'], {'category': 'quota', 'summary': 'waiting for codex quota', 'ts': NOW})
            self.assertNotIn('cause', json.loads((root / 'quest-board.json').read_text())['lanes']['parked'][0])

    def test_causes_survive_later_ticks_and_cover_chain_and_plan(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            (root / 'quest-runs' / 'parked').mkdir(parents=True)
            cards = [{'id': i, 'title': i, 'status': s, 'priority': 'P1', 'grade': g,
                      'contract': {'done_when': 'x', 'allowed_paths': ['a'], 'verify': ['t']}}
                     for i, s, g in (('c2', 'paused', 'simple'), ('hp', 'todo', 'heavy'), ('c3', 'paused', 'simple'))]
            cards[0]['paused_reason'] = 'chain predecessor c1 parked'
            cards[2]['paused_reason'] = 'scope check failed: files in a locked area: x.py'
            hist = [{'event': 'plan-fail', 'ts': NOW - 5, 'detail': 'plan has no cards',
                     'cause': quest_runner.failure_cause('plan has no cards', 'guard')[0]}]
            (root / 'quest-runs' / 'hp.json').write_text(json.dumps(
                {'id': 'hp', 'step': 'plan', 'round': 2, 'history': hist, 'started': NOW - 90}))
            tasks = {c['id']: c for c in cards}
            cfg = scheduler.load_config(_util.fixture_config('scheduler.json'))

            def tick(now, acts):
                snap = {'now': now, 'running': [], 'data_at': now, 'taipei_hm': '11:00', 'quota_ok': {'claude': True},
                        'unmerged_count': 0, 'psi_cpu': 1, 'psi_mem': 1, 'quests': scheduler._quests(cards)}
                quest_board.publish(root, tasks, snap, cfg, acts, scheduler._board_queue)
                return json.loads((root / 'quest-board-causes.json').read_text())['cards']

            first = tick(NOW, [{'id': 'c2', 'action': 'park', 'cause': 'other', 'summary': 'chain predecessor c1 parked'},
                               {'id': 'hp', 'action': 'retry', 'cause': 'guard', 'summary': 'plan has no cards'}])
            second = tick(NOW + 60, [])
            self.assertEqual(second['c2']['category'], 'other')
            self.assertEqual(second['hp']['category'], 'guard')
            self.assertEqual(second['c3']['category'], 'guard')       # paused_reason only, never in an action
            self.assertEqual(first['c2'], second['c2'])


if __name__ == '__main__':
    unittest.main()
