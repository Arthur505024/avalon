"""More review notes: tests set their own flags, a malformed hardcode exception is skipped, and the schema test cleans up its temporary files."""
import _util  # noqa: F401  replaces HOME first
import glob, json, os, subprocess, sys, tempfile, unittest
from unittest import mock

import quest_runner as qr

F = 'orchestration/x.py'
LINE = 'a = "/opt/sample/core"\n'


class Followups(unittest.TestCase):
    def test_flag_set_without_run_sh(self):
        env = {k: v for k, v in os.environ.items() if k != 'AVALON_TESTS_RUNNING'}
        out = subprocess.run([sys.executable, '-c', 'import _util, os; print(os.environ.get("AVALON_TESTS_RUNNING"))'],
                             cwd=os.path.dirname(os.path.abspath(__file__)), env=env, capture_output=True, text=True)
        self.assertEqual(out.stdout.strip(), '1', out.stderr)

    def _check(self, entries):
        guard = {'patterns': ['/opt/sample/core'], 'exclude_lines': entries}
        out = {f'main:{F}': '', f'avalon/w:{F}': LINE + LINE}
        with mock.patch.object(qr, '_git', side_effect=lambda *a: out.get(a[1])), \
             mock.patch.object(qr, '_log_action') as log:
            return qr.hardcode_check({'wt': 'w', 'id': 'q'}, [F], guard), log

    def test_entry_without_colon_ignored_file_still_counted(self):
        why, log = self._check([F])
        self.assertIn('0 → 2', why)
        self.assertEqual(log.call_count, 1)

    def test_uncompilable_regex_ignored(self):
        why, log = self._check([F + ':(unclosed'])
        self.assertIn('0 → 2', why)
        self.assertEqual(log.call_count, 1)

    def test_valid_entry_still_excludes(self):
        why, log = self._check([F + ':sample'])
        self.assertIsNone(why)
        log.assert_not_called()

    def test_schema_test_cleans_tmp(self):
        # Use a private temporary root: /tmp is shared, and a tmp* made by another test process at the same time is not a leftover of this one.
        import test_board_schema
        with tempfile.TemporaryDirectory() as root, mock.patch.object(tempfile, 'tempdir', root):
            test_board_schema.build_board()
            self.assertEqual(glob.glob(os.path.join(root, 'tmp*')), [])

    def test_schema_tmp_check_ignores_other_processes(self):
        # another test process makes a tmp* in the shared temporary area before the check: the check above must not fail
        import test_board_schema
        shared, build = tempfile.gettempdir(), test_board_schema.build_board

        def build_while_another_process_writes():
            build()
            self.addCleanup(os.rmdir, tempfile.mkdtemp(dir=shared))

        with mock.patch.object(test_board_schema, 'build_board', build_while_another_process_writes):
            self.test_schema_test_cleans_tmp()


class FollowupKinds(unittest.TestCase):
    """Only deferred real problems open cards; plain FOLLOWUPs go to the index; a follow-up's own plain findings open nothing."""
    NOW = 1_800_000_000   # pinned; the index date is derived from it

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        env = mock.patch.dict(os.environ, {'AVALON_REQUESTS_DIR': os.path.join(self.tmp, 'requests')})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(lambda: __import__('shutil').rmtree(self.tmp, ignore_errors=True))

    def run_open(self, st, task):
        import requests as rq
        calls, notes = [], []
        submit = lambda rid, title, *a, **k: calls.append((rid, title, k)) or {'backlog_id': 'c-' + rid}  # noqa: E731
        with mock.patch.object(rq, 'submit', side_effect=submit):
            rq.open_followups(st, task, self.NOW, None, lambda *a: notes.append(a), lambda *a: notes.append(a))
        return calls

    def rows(self):
        import requests as rq
        path = rq.followups_index_path()
        self.assertEqual(path.parent, __import__('pathlib').Path(self.tmp))
        return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []

    def test_one_deferred_blocker_two_plain_followups(self):
        import review_findings as rf
        r = rf.parse('BLOCKER: loses rows on restart in orchestration/a.py (could be a follow-up)\n'
                     'FOLLOWUP: reword the help text\nFOLLOWUP: rename the helper in tests/t.py\nVERDICT: REJECT')
        self.assertEqual([f['kind'] for f in r['blockers'] + r['followups']], ['blocker', 'followup', 'followup'])
        # The owner 'merge' path rewrites the BLOCKER prefix to FOLLOWUP: the marker in the text still tells it apart.
        owner = {'text': 'FOLLOWUP: ' + r['blockers'][0]['text'][len('BLOCKER: '):], 'files': r['blockers'][0]['files']}
        st = {'id': 't1', 'merge_sha': 'abc', 'history': [], 'followups': [owner, *r['followups']]}
        task = {'id': 't1', 'contract': {'allowed_paths': ['orchestration/a.py']}}
        calls = self.run_open(st, task)
        self.assertEqual([(c[1], c[2]['followup_of']) for c in calls], [('loses rows on restart in orchestration/a.py', 't1')])
        self.assertEqual(st['followup_cards'], ['c-' + calls[0][0]])
        rows = self.rows()
        self.assertEqual([(x['card'], x['merge_sha'], x['text'], x['files']) for x in rows],
                         [('t1', 'abc', 'reword the help text', []), ('t1', 'abc', 'rename the helper in tests/t.py', ['tests/t.py'])])
        self.assertEqual({x['date'] for x in rows}, {__import__('time').strftime('%Y-%m-%d', __import__('time').localtime(self.NOW))})
        st['followups'][2] = dict(st['followups'][2], text='FOLLOWUP: Rename the  helper in tests/t.py')   # rerun, same finding
        again = self.run_open(st, task)
        self.assertEqual([c[0] for c in again], [calls[0][0]])          # same request id: submit deduplicates the card
        self.assertEqual(st['followup_cards'], ['c-' + calls[0][0]])
        self.assertEqual(len(self.rows()), 2)

    def test_followup_card_plain_findings_open_nothing(self):
        task = {'id': 'f1', 'followup_of': 't0', 'contract': {'allowed_paths': ['tests/t.py']}}
        st = {'id': 'f1', 'merge_sha': 'def', 'history': [], 'followups': [{'text': 'FOLLOWUP: tidy tests/t.py', 'files': ['tests/t.py']}]}
        self.assertEqual(self.run_open(st, task), [])
        self.assertEqual(st['followup_cards'], [])
        self.assertEqual([(x['card'], x.get('followup_of')) for x in self.rows()], [('f1', 't0')])
        st['followups'].append({'text': 'FOLLOWUP: drops data in tests/t.py (could be a follow-up)'})
        self.assertEqual(len(self.run_open(st, task)), 1)                 # a deferred real problem still opens a card
        self.assertEqual(len(self.rows()), 1)

    def test_deferred_blocker_rule(self):
        import review_findings as rf
        self.assertTrue(rf.deferred_blocker({'text': 'BLOCKER: x (could be a follow-up)'}))
        self.assertTrue(rf.deferred_blocker({'text': 'FOLLOWUP: x (could be a follow-up)'}))
        self.assertTrue(rf.deferred_blocker({'text': 'x', 'kind': 'blocker'}))
        self.assertFalse(rf.deferred_blocker({'text': 'FOLLOWUP: wording', 'kind': 'followup'}))
        self.assertFalse(rf.deferred_blocker({'text': 'FOLLOWUP: wording', 'could_be_followup': True}))


if __name__ == '__main__':
    unittest.main()


class FollowupPriority(unittest.TestCase):
    def test_followup_cards_open_at_p2_unless_marked(self):
        import requests as rq
        calls = []
        with mock.patch.object(rq, 'submit', side_effect=lambda *a, **k: calls.append(k['priority']) or {'backlog_id': 'x%d' % len(calls)}):
            st = {'id': 't1', 'merge_sha': 'abc', 'history': [], 'followups': [{'text': 'FOLLOWUP: one (could be a follow-up)'}, {'text': 'BLOCKER: two (could be a follow-up)', 'priority': 'P0'}]}
            rq.open_followups(st, {'id': 't1', 'priority': 'P0', 'contract': {'allowed_paths': ['tests']}}, 0, None, lambda *a: None, lambda *a: None)
        self.assertEqual(calls, ['P2', 'P0'])
