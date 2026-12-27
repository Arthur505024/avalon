"""Out of quota is not a failure: the build or review waits at its step, uses no fix round, does not climb, never parks, and goes on later."""
import _util  # noqa: F401  replaces HOME first
import json, os, unittest

import paths
import quest_runner as qr
import vendors
from test_quest_runner import Base, NOW, WT, task

H = 3600
PAUSED = '\n\n(quota exhausted: claude is paused until 01/15 20:00 Taipei)\n'


def roster(**agents):
    """Fake roster.json: {vendor: time of the reading}."""
    rows = [{'agent': n, 'quota': {'checked_at': at, 'windows': [{'name': '5h', 'used_pct': 10, 'checked_at': at}]}}
            for n, at in agents.items()]
    os.makedirs(paths.STATE, exist_ok=True)
    with open(os.path.join(paths.STATE, 'roster.json'), 'w') as f:
        json.dump({'agents': rows}, f)


class QuotaNotFailure(Base):
    def test_detection(self):
        for s in (json.dumps({'ok': False, 'err_class': 'quota_exhausted'}), json.dumps({'error': 'quota_exhausted'}),
                  'partial' + PAUSED, 'codex is paused until 01/15 21:00 Taipei'):
            self.assertTrue(qr.is_quota_exhausted(s, 'claude', NOW), s)
        self.assertFalse(qr.is_quota_exhausted('Traceback: ValueError', 'claude', NOW))
        vendors.mark_exhausted('claude', NOW + 2 * H, now=NOW, path=vendors.EXHAUSTED)
        self.assertTrue(qr.is_quota_exhausted('exit 1', 'claude', NOW + 10))
        self.assertFalse(qr.is_quota_exhausted('exit 1', 'codex', NOW + 10))

    def test_build_waits_then_resumes_in_same_worktree(self):
        qr.start(task(), self.cfg, NOW)
        self.finish('t1', 1, f'partial\n\nworktree:{WT}(路徑 /tmp/wtpath,分支 avalon/{WT})' + PAUSED)
        a = self.step(quota={'claude': False}, now=NOW + 60)
        st = qr.load('t1')
        self.assertEqual((a['action'], a['step']), ('wait', 'build'))
        self.assertIn('waiting for claude quota until', a['reason'])
        self.assertEqual((st['step'], st['round'], st.get('climbed', []), st['pid'], st['wt']), ('build', 1, [], None, WT))
        self.assertEqual({k: st['waiting_quota'][k] for k in ('vendor', 'since')}, {'vendor': 'claude', 'since': NOW + 60})
        self.assertIn('until', st['waiting_quota'])
        self.assertFalse(os.path.exists(os.path.join(qr.state_dir('parked'), 't1.json')))
        self.assertEqual([(s['step'], s['outcome'], s['summary']) for s in st['stages']],
                         [('build', 'skipped', 'stopped: vendor out of quota')])
        # still no quota: only `wait`
        self.assertEqual((self.step(quota={'claude': False}, now=NOW + 120)['action'], len(self.launches)), ('wait', 1))
        # quota_ok says yes, but the reading is not newer than since: keep waiting
        roster(claude=NOW + 60)
        self.assertEqual((self.step(quota={'claude': True}, now=NOW + 180)['action'], len(self.launches)), ('wait', 1))
        # the reading is newer than since: start the same step again in the same work copy
        roster(claude=NOW + 200)
        a = self.step(quota={'claude': True}, now=NOW + 300)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['round'], len(self.launches)), ('advance', 'build', 1, 2))
        self.assertNotIn('waiting_quota', st)
        self.assertIn(f'--use-worktree {WT}', self.launches[-1]['sh'])
        # finished after the resume: a new stage record
        self.git = {'diff --name-only': 'orchestration/foo.py\n', 'diff --numstat': '4\t1\torchestration/foo.py\n'}
        self.finish('t1', 0, f'done\n\nworktree:{WT}(路徑 /tmp/wtpath,分支 avalon/{WT})\n')
        self.step(quota={'claude': True}, now=NOW + 350)
        self.assertEqual([(s['step'], s['outcome'], s['seconds']) for s in qr.load('t1')['stages']],
                         [('build', 'skipped', 60), ('build', 'ok', 50)])

    def test_review_waits_then_relaunches(self):
        self.built()
        self.finish('t1', 0, 'OK\n')
        self.step(quota={'codex': True}, now=NOW + 100)
        n = len(self.launches)
        vendors.mark_exhausted('codex', NOW + 3 * H, now=NOW + 130, path=vendors.EXHAUSTED)
        self.finish('t1', 1, 'rate limit reached')
        a = self.step(quota={'codex': False}, now=NOW + 130)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['round'], st['pid'], st['waiting_quota']['vendor']),
                         ('wait', 'review', 1, None, 'codex'))
        self.assertEqual(st['stages'][-1]['outcome'], 'skipped')
        self.assertEqual((self.step(quota={'codex': False}, now=NOW + 190)['action'], len(self.launches)), ('wait', n))
        roster(codex=NOW + 360)
        a = self.step(quota={'codex': True}, now=NOW + 400)
        self.assertEqual((a['action'], qr.load('t1')['step'], len(self.launches)), ('advance', 'review', n + 1))
        self.assertIn('--kind review', self.launches[-1]['sh'])
        self.finish('t1', 0, 'VERDICT: ACCEPT\n')
        self.assertEqual(self.step(quota={'codex': True}, now=NOW + 450)['step'], 'merge')

    def test_program_failures_still_retry(self):
        qr.start(task(), self.cfg, NOW)
        self.finish('t1', 1, 'SyntaxError: invalid syntax\n')
        a = self.step(quota={'claude': True}, now=NOW + 30)
        self.assertEqual((a['action'], qr.load('t1')['round']), ('retry', 2))
        self.assertNotIn('waiting_quota', qr.load('t1'))
        # the test step uses no model quota: even with the marker in its output, it is an ordinary retry
        self.built()
        self.finish('t1', 1, 'FAIL: "quota exhausted: x is paused until"\n')
        self.assertEqual(self.step(quota={'claude': True}, now=NOW + 90)['action'], 'retry')
        self.assertNotIn('waiting_quota', qr.load('t1'))

    def test_waiting_over_26_hours_parks(self):
        # Waiting no longer ends in parking after 26 hours: the card stays in the queue and holds no slot (the test name is older than this rule).
        qr.start(task(), self.cfg, NOW)
        self.finish('t1', 1, PAUSED)
        self.step(quota={'claude': False}, now=NOW + 60)
        since = qr.load('t1')['waiting_quota']['since']
        a = self.step(quota={'claude': False}, now=since + 26 * H + 1)   # not parked: it stays in the queue (see tests/test_blocked_queue.py)
        self.assertEqual((a['action'], qr.load('t1')['blocked_by']['code']), ('wait', 'quota'))
        self.assertNotIn('paused_reason', self.backlog_task())

if __name__ == '__main__':
    unittest.main()
