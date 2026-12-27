import _util  # noqa: F401  (makes HOME a temporary folder)
import json, os, sys, tempfile, unittest

sys.path.insert(0, os.path.join(_util.CORE, 'orchestration', 'sim'))
import parked_causes as pc

NOW = 1_000_000_000                         # a fixed "now"; every time is relative to it
H, D = 3600, 86400
# Real wording: the retry summary has unittest's FAIL line (Python 3.12: full id in brackets); the park text has the dotted id.
RETRY_SHARED = 'tests failed (1) — FAIL: test_shared (test_x.T.test_shared)'


def ev(t, event, step='build', **kw):
    return dict(ts=NOW + t, event=event, step=step, round=1, **kw)


RUNS = {
    # a1 and b2 fail the same test one after the other, and the test_fix card fx for it is open on main: another card (sure)
    ('done', 'a1'): [ev(-5 * D, 'launch'), ev(-4 * D - H, 'retry', cause='test_fail', detail=RETRY_SHARED),
                     ev(-4 * D, 'park', cause='test_fail', detail='parked at round 3: ladder exhausted (model): tests failed (1); last 40 lines:'),
                     ev(-4 * D + 10 * H, 'resume'), ev(-3 * D, 'merged', 'merge'), ev(-3 * D + 60, 'done', 'done')],
    ('done', 'b2'): [ev(-5 * D, 'launch'),
                     ev(-4 * D + H, 'park', cause='test_fail', detail='parked at round 1: refresh failed, caused by this card: test_x.T.test_shared (synced main version unknown)'),
                     ev(-2 * D, 'resume'), ev(-2 * D + H, 'done', 'done')],
    ('done', 'c3'): [ev(-30 * D, 'launch'), ev(-29 * D, 'park', cause='review_reject', detail='parked at round 2: second review still REJECT: x'),
                     ev(-29 * D + 4 * H, 'resume'), ev(-28 * D, 'done', 'done')],
    # an old record without `cause`: use the scheduler's own sorting; 'waiting on quota' must not count as another card
    ('done', 'd4'): [ev(-3 * D, 'launch'), ev(-3 * D + H, 'park', detail='parked at round 1: quota exhausted; waiting on quota'),
                     ev(-3 * D + 7 * H, 'rescue'), ev(-2 * D, 'owner-wait', 'confirm', detail='confirm'),
                     ev(-D, 'owner-answered'), ev(-D + H, 'done', 'done')],
    # its own test (no other card failed it) and the deploy lock
    ('done', 'e5'): [ev(-2 * D, 'launch'), ev(-2 * D + H, 'park', cause='test_fail', detail='refresh failed, caused by this card: test_y.T.test_own'),
                     ev(-2 * D + 3 * H, 'resume'), ev(-D, 'park', detail='deploy lock held by f6'), ev(-D + 2 * H, 'resume'),
                     ev(-D + 3 * H, 'done', 'done')],
    ('parked', 'f6'): [ev(-D, 'launch'), ev(-10 * H, 'park', cause='other', detail='something odd happened')],
    # a mothership parked because its child parked: another card (sure); a merge conflict: another card (maybe, nobody can say which)
    ('done', 'm0'): [ev(-6 * D, 'launch'), ev(-5 * D, 'park', detail='parked at round 1: child k1 was parked: review REJECT'),
                     ev(-5 * D + 2 * H, 'resume'), ev(-D, 'done', 'done')],
    ('done', 'g7'): [ev(-D, 'launch'), ev(-D + H, 'park', cause='merge_conflict', detail='merge failed: syncing main into the branch conflicts in a.py'),
                     ev(-D + 4 * H, 'resume'), ev(-D + 5 * H, 'done', 'done')],
    # a review_reject after tests-ok must not inherit the earlier shared test failure; a failed worktree attach is not a merge_conflict
    ('done', 'r8'): [ev(-4 * D, 'launch'), ev(-4 * D + H, 'retry', cause='test_fail', detail=RETRY_SHARED),
                     ev(-4 * D + 2 * H, 'tests-ok'), ev(-4 * D + 3 * H, 'park', cause='review_reject', detail='second review still REJECT'),
                     ev(-4 * D + 5 * H, 'resume'), ev(-3 * D, 'done', 'done')],
    ('done', 'w9'): [ev(-2 * D, 'launch'),
                     ev(-2 * D + H, 'park', cause='merge_conflict', detail='resume (main_moved) refused: could not attach worktree: fatal: invalid reference: avalon/wt-1'),
                     ev(-2 * D + 4 * H, 'resume'), ev(-2 * D + 5 * H, 'deploy-busy'), ev(-2 * D + 6 * H, 'done', 'done')],
    # awaiting-confirmation is the owner's; without detail use parked_reason; an unmerged `after` counts as another card
    ('done', 'v1'): [ev(-2 * D, 'launch'), ev(-2 * D + H, 'awaiting-confirmation', detail='visual change merged; waiting for Arthur before deploy'),
                     ev(-2 * D + 2 * H, 'confirmed'), ev(-2 * D + 3 * H, 'done', 'done')],
    ('done', 'u2'): [ev(-3 * D, 'launch'), ev(-3 * D + H, 'park', cause='test_fail', detail='own fail'),
                     ev(-3 * D + 2 * H, 'resume'), ev(-2 * D, 'done', 'done')],
    ('done', 's3'): [ev(-2 * D, 'launch'), ev(-2 * D + H, 'park', cause='other', detail='paused by avalon: serialising until a1b2c3d4 and e5f60718 merge'),
                     ev(-2 * D + 3 * H, 'resume'), ev(-D, 'done', 'done')],
    ('active', 'a9'): [ev(-3 * H, 'launch'), ev(-2 * H, 'park', detail='')],
}
RUN_EXTRA = {('active', 'a9'): {'parked_reason': 'deploy lock held by other'}}
TASKS = [
    {'id': 'fx', 'test_fix': 'test_x.T.test_shared', 'added': NOW - 4 * D - 2 * H, 'status': 'done', 'closed_at': NOW - 2 * D},
    # u2 depends on dep1, which closes only at -D, so u2's failure at -3D+H counts as blocked by an unmerged dependency
    {'id': 'dep1', 'status': 'done', 'closed_at': NOW - D},
    {'id': 'u2', 'status': 'done', 'after': ['dep1']},
    # a card with no run record: parked periods come from the stages in the work list; it was built again 5 hours after a rejected review
    {'id': 'h8', 'status': 'done', 'stages': [{'step': 'review', 'outcome': 'reject', 'started': NOW - 3 * D, 'ended': NOW - 3 * D + 60, 'summary': 'VERDICT: REJECT'},
                                              {'step': 'build', 'outcome': 'ok', 'started': NOW - 3 * D + 5 * H, 'ended': NOW - 3 * D + 6 * H, 'summary': ''}]},
    # paused in a group pause (triage hold): counted up to now, owner
    {'id': 'p9', 'status': 'paused', 'triage_hold': True, 'paused_reason': 'scope check failed',
     'stages': [{'step': 'scope', 'outcome': 'fail', 'started': NOW - 2 * H, 'ended': NOW - 2 * H, 'summary': 'scope check failed'}]},
    # Child card k1 has no `after`: ready when added, starts 10h later (chain 4h, start_denied 2h, quiet 1h, unblocked 3h), closes at -5D+2h.
    {'id': 'k1', 'parent': 'm0', 'added': NOW - 6 * D, 'status': 'done', 'closed_at': NOW - 5 * D + 2 * H,
     'blocked_seconds': {'chain_unmerged': 4 * H, 'start_denied': 2 * H, 'quiet_window': H},
     'stages': [{'step': 'build', 'outcome': 'ok', 'started': NOW - 6 * D + 10 * H, 'ended': NOW - 5 * D + 2 * H, 'summary': ''}]},
    # k2 has after=['k1'], added at -6D; k1 closes at -5D+2h: dep_wait 26h, then ready to start 4h, so its 8h of blocking are scaled to 4h.
    {'id': 'k2', 'parent': 'm0', 'added': NOW - 6 * D, 'after': ['k1'], 'blocked_seconds': {'chain_parked': 8 * H},
     'stages': [{'step': 'build', 'outcome': 'ok', 'started': NOW - 5 * D + 6 * H, 'ended': NOW - 5 * D + 7 * H, 'summary': ''}]},
    {'id': 'k3', 'parent': 'm0', 'added': NOW - H, 'status': 'todo'},
]


def make_fixture(root):
    for (sub, qid), hist in RUNS.items():
        d = os.path.join(root, 'runs') if sub == 'active' else os.path.join(root, 'runs', sub)
        os.makedirs(d, exist_ok=True)
        rec = {'id': qid, 'history': hist, **RUN_EXTRA.get((sub, qid), {})}
        with open(os.path.join(d, f'{qid}.json'), 'w') as f:
            json.dump(rec, f)
    with open(os.path.join(root, 'tasks.json'), 'w') as f:
        json.dump({'tasks': TASKS}, f)
    return os.path.join(root, 'runs'), os.path.join(root, 'tasks.json')


class ParkedCauses(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        runs, bl = make_fixture(self.tmp)
        self.res = pc.analyse(pc.load_runs(runs), pc.load_backlog(bl), NOW)
        self.by = self.res['all']['by_cause']

    def test_test_ids_normalised(self):
        self.assertEqual(pc.test_ids(RETRY_SHARED), {'test_x.T.test_shared'})
        self.assertEqual(pc.test_ids('FAIL: test_a (test_m.C)\nrefresh failed: test_n.D.test_b'), {'test_m.C.test_a', 'test_n.D.test_b'})
        self.assertEqual(pc.test_ids('tests failed (1), ids unreadable; see tests/run.sh and test_foo.py'), set())

    def test_shared_failing_test_after_and_serial_are_another_card(self):
        r = self.by['other_card']
        self.assertEqual(r['count'], 6)                       # a1 and b2 (shared test), m0 (child card), g7 (conflict), u2 (after), s3 (serialised)
        self.assertEqual(r['hours'], 10 + 47 + 2 + 3 + 1 + 2)
        self.assertEqual(r['examples'][:2], ['b2', 'a1'])
        rules = self.res['all']['other_card_rules']
        self.assertEqual(rules['shared failing test (main test-fix card open)'], 57)
        self.assertEqual(rules['mothership child parked'], 2)
        self.assertEqual(rules['merge conflict with a card merged first'], 3)
        self.assertEqual(rules['dependency in Backlog after not merged yet'], 1)
        self.assertEqual(rules['serialised waiting for another card to merge'], 2)
        self.assertAlmostEqual(sum(rules.values()), r['hours'], places=1)

    def test_own_test_quota_owner_review_lock_recorded_unknown(self):
        self.assertEqual((self.by['own_test']['count'], self.by['own_test']['hours']), (1, 2))
        self.assertEqual(self.by['quota_vendor']['examples'], ['d4'])     # 'waiting on quota' is not another card
        self.assertEqual((self.by['owner']['count'], self.by['owner']['hours']), (3, 27))   # d4 24h + p9 2h + v1 1h
        self.assertEqual(self.by['review_reject']['examples'], ['h8', 'c3', 'r8'])          # r8 does not inherit the old test failure
        self.assertEqual((self.by['deploy_lock']['count'], self.by['deploy_lock']['hours']), (2, 4))  # e5 2h + a9(parked_reason) 2h
        self.assertEqual((self.by['other_recorded']['count'], self.by['other_recorded']['hours']), (1, 3))  # w9's worktree error is not a conflict
        self.assertEqual((self.by['unknown']['count'], self.by['unknown']['hours']), (1, 10))   # f6 is still parked: counted up to now
        self.assertEqual(self.res['deploy_busy_all'], {'count': 1, 'hours': 1.0})

    def test_backlog_stages_fill_cards_without_runs(self):
        self.assertEqual(self.res['all']['from_backlog'], 2)
        self.assertIn('h8', self.by['review_reject']['examples'])
        self.assertEqual(self.by['review_reject']['hours'], round(4 + 2 + (5 * H - 60) / H, 1))

    def test_graph_range(self):
        # sure: a1 (10), b2 (47), m0 (2), u2 (1), s3 (2) = 62h; maybe: g7, conflict, 3h
        self.assertEqual(self.res['all']['graph_avoidable_h'], [62, 65])
        self.assertEqual(self.by['other_card']['graph_avoidable_h'], [62, 65])

    def test_last14_and_unknown_share(self):
        self.assertNotIn('c3', self.res['last14']['by_cause']['review_reject']['examples'])
        self.assertLess(self.res['all']['unknown_share'], 0.2)

    def test_children_ready_to_start_split(self):
        c = self.res['children_all']
        self.assertEqual((c['count'], c['still_queued']), (2, 1))
        self.assertEqual((c['dep_wait_h'], c['ready_wait_h']), (26, 14))    # k2 waits 26h for k1, then 4h when ready; k1 waits 10h when ready
        self.assertEqual(c['chain_h'], 4 + 4)                 # k1 4h; k2's 8h scaled down to its ready wait of 4h
        self.assertEqual((c['start_denied_h'], c['other_blocked_h'], c['unblocked_h']), (2, 1, 3))
        self.assertEqual(c['examples'][0], 'k1')

    def test_report_written_with_numbers(self):
        out = os.path.join(self.tmp, 'r.md')
        runs, bl = os.path.join(self.tmp, 'runs'), os.path.join(self.tmp, 'tasks.json')
        pc.main(['--runs', runs, '--backlog', bl, '--now', str(NOW), '--out', out])
        text = open(out).read()
        self.assertNotIn('SAMPLE', text)
        for want in ('## Last 14 days', '## All history', '| graph-avoidable h |', '**62.0–65.0 h**',
                     'becoming ready → started', 'chain rule', 'What is unknown', 'b2, a1'):
            self.assertIn(want, text)


if __name__ == '__main__':
    unittest.main()
