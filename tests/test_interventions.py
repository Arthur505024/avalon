"""Sorting of manual resumes (orchestration/metrics.py): by reason × step, share of automatic ones, candidates (two in 14 days), weekly report."""
import _util  # noqa: F401  replaces HOME first
import json, os, shutil, tempfile, unittest
from unittest import mock

import rescue

M = rescue.metrics()
NOW, H = 1796536800, 3600


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class Interventions(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.state, self.core, self.backlog = (os.path.join(self.tmp, n) for n in ('state', 'core', 'tasks.json'))
        os.makedirs(os.path.join(self.state, 'quest-runs', 'done'))
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_STATE': self.state, 'AVALON_CORE': self.core,
                                                       'AVALON_PRIVATE': os.path.join(self.tmp, 'private')}))
        self.cards(tasks=[])

    def cards(self, tasks=None, **runs):
        """runs: card id → [(event, time, step, reason)]; each resume gets a park 2 hours before it."""
        for qid, evs in runs.items():
            hist = [h for ev, ts, step, cause in evs for h in ({'ts': ts - 2 * H, 'event': 'park'},
                    {'ts': ts, 'event': ev, 'step': step, 'cause': cause, 'why': f'w{qid}'})]
            with open(os.path.join(self.state, 'quest-runs', 'done', f'{qid}.json'), 'w') as f:
                json.dump({'id': qid, 'history': hist}, f)
        if tasks is not None:
            with open(self.backlog, 'w') as f:
                json.dump({'tasks': tasks}, f)

    def test_grouping_share_and_report(self):
        self.cards(a=[('resume', NOW - H, 'scope', 'flaky_check'), ('rescue', NOW - 2 * H, 'scope', None)],
                   b=[('resume', NOW - 3 * H, 'scope', 'flaky_check'), ('resume', NOW - 9 * 86400, 'scope', 'main_moved')],
                   c=[('resume', NOW - 5 * H, 'build', None)])
        evs = M.events()
        self.assertEqual(M.share(evs, NOW), {'manual': 3, 'automatic': 1, 'auto_share': 0.25})
        self.assertEqual(M.group(evs, NOW), [('flaky_check', 'scope', 2, 2.0, ['a', 'b']), ('unrecorded', 'build', 1, 2.0, ['c'])])
        out = M.weekly(NOW, write=True)
        self.assertIn('| flaky_check | scope | 2 | 2.0 | a, b |', open(out['path']).read())
        self.assertTrue(out['path'].endswith('interventions-2026-W48.md'))

    def test_two_in_fourteen_days_files_one_candidate_then_no_duplicate(self):
        self.cards(a=[('resume', NOW - 10 * 86400, 'scope', 'sandbox_artifact'), ('resume', NOW - H, 'scope', 'sandbox_artifact')],
                   b=[('resume', NOW - 20 * 86400, 'build', 'main_moved'), ('resume', NOW - H, 'build', 'main_moved')],
                   c=[('resume', NOW - H, 'scope', 'other'), ('resume', NOW - 2 * H, 'scope', 'other')],
                   d=[('resume', NOW - H, 'build', 'other')], e=[('resume', NOW - H, 'build', 'other')])   # different reason texts
        got = M.propose(M.events(), NOW, self.backlog)
        self.assertEqual([(c['cause'], c['step'], c['kind'], len(c['evidence'])) for c in got],
                         [('other: wc', 'scope', 'new_rule', 2), ('sandbox_artifact', 'scope', 'new_rule', 2)])
        self.assertEqual(M.propose(M.events(), NOW, self.backlog), [])          # a candidate already names this code
        from rules import proposals
        self.assertEqual(proposals.load()['proposals'], [])                      # only a candidate: neither a proposal nor a live rule
        self.assertEqual(proposals.promote(got[1]['id'], 't', 'x')['quest_id'], 'a')    # it can still become a proposal in the usual way

    def test_open_card_mentioning_code_blocks_candidate(self):
        self.cards(tasks=[{'id': 'k', 'status': 'todo', 'title': 'fix flaky_check at scope'}],
                   a=[('resume', NOW - H, 'scope', 'flaky_check'), ('resume', NOW - 2 * H, 'scope', 'flaky_check')])
        self.assertEqual(M.propose(M.events(), NOW, self.backlog), [])
        self.cards(tasks=[{'id': 'k', 'status': 'done', 'title': 'fix flaky_check at scope'}])
        self.assertEqual(len(M.propose(M.events(), NOW, self.backlog)), 1)

    def test_chain_unpause_of_unstarted_card_counts_as_automatic(self):
        self.cards(a=[('resume', NOW - 2 * H, 'scope', 'flaky_check'), ('rescue', NOW - H, 'scope', None)])
        with open(os.path.join(self.state, 'scheduler-actions.jsonl'), 'w') as f:
            for qid, ts in (('n', NOW - 3 * H), ('a', NOW - H + 5)):            # a already has a rescue event: not counted again
                f.write(json.dumps({'ts': rescue.time.strftime('%Y-%m-%dT%H:%M:%S%z', rescue.time.localtime(ts)), 'id': qid, 'action': 'chain-unpause', 'step': 'todo'}) + '\n')
        self.assertEqual(M.share(M.events(), NOW), {'manual': 1, 'automatic': 2, 'auto_share': 0.667})

    def test_daily_exports_metric_and_report_once_a_day(self):
        self.cards(a=[('rescue', NOW - H, 'scope', None)])
        self.assertTrue(M.daily(NOW, self.backlog)['report'].endswith('interventions-2026-W48.md'))   # written also when all of them were automatic
        self.assertIsNone(M.daily(NOW + 60, self.backlog))
        self.assertEqual(json.load(open(os.path.join(self.state, 'metrics', 'interventions.json')))['auto_share'], 1.0)
        for t, val in ((NOW, '1.0'), (NOW + 8 * 86400, 'NaN')):                # an empty window keeps no old value
            M.daily(t, self.backlog)
            self.assertIn(f'avalon_rescue_auto_share {val}', open(os.path.join(self.state, 'metrics', 'interventions.prom')).read())


if __name__ == '__main__':
    unittest.main()
