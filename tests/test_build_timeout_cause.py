"""A build that hits dispatch's time limit is build_timeout, not quota. The first time, the same round runs again with half as much time added."""
import _util  # noqa: F401
import json, os

import quest_runner as qr
import test_quest_runner as tq

# a typical log tail: the reply mentions quota, then come dispatch's timeout text and the work copy line
TAIL = (f'還在改,看了額度表(5h 額度已用 40%)\n(超過 900 秒沒有完成)\n\n'
        f'worktree:{tq.WT}(路徑 /tmp/wtpath,分支 avalon/{tq.WT})\n')
# a timeout reply followed by almost 3000 characters of diffstat, exit code 1, and quota words at the end
STAT = ''.join(f' orchestration/some_module_{i:02d}.py | {i + 3} ++-\n' for i in range(70)) + ' 70 files changed, 400 insertions(+)\n'
LONG = f'(超過 900 秒沒有完成)\n\nworktree:{tq.WT}(路徑 /tmp/wtpath,分支 avalon/{tq.WT})\ndiffstat:\n{STAT}quota exhausted: claude\n'


class BuildTimeout(tq.Base):
    def start(self):
        qr.start(tq.task(), tq.CFG, tq.NOW)

    def timeout(self, rc=124, quota=None):
        self.finish('t1', rc, TAIL)
        return self.step(quota=quota)

    def test_detector(self):
        self.assertTrue(qr.build_timed_out(124, ''))
        self.assertFalse(qr.build_timed_out('timeout', ''))       # killed by the scheduler itself: still a failed round
        self.assertTrue(qr.build_timed_out(1, TAIL))
        self.assertFalse(qr.build_timed_out(1, 'exited 1'))
        self.assertFalse(qr.build_timed_out(0, TAIL))
        self.assertEqual(qr.failure_cause(f'build still failing after 2 round(s): {qr.BUILD_TIMEOUT_TEXT} (900 s, exit 124)\n{TAIL}')[0],
                         'build_timeout')

    def test_first_timeout_retries_same_round_keeping_work_with_longer_limit(self):
        self.start()
        a = self.timeout()
        st = qr.load('t1')
        self.assertEqual((a['action'], a['cause'], st['step'], st['round'], st['wt']), ('retry', 'build_timeout', 'build', 1, tq.WT))
        sh = self.launches[-1]['sh']
        self.assertIn(f'--use-worktree {tq.WT}', sh)
        self.assertIn('--timeout 1350', sh)                       # 900 s × 1.5
        h = [x for x in st['history'] if x['event'] == 'build-timeout']
        self.assertEqual(h[0]['cause'], 'build_timeout')

    def test_exit_1_with_long_diffstat_and_quota_text_retries_same_round(self):
        self.assertGreater(len(STAT), 2700)
        self.start()
        self.finish('t1', 1, LONG)
        a = self.step()
        self.assertEqual((a['action'], a['cause'], qr.load('t1')['round'], qr.load('t1')['step']), ('retry', 'build_timeout', 1, 'build'))
        self.assertFalse(qr.build_timed_out(1, 'reply mentions 超過 900 秒沒有完成 in a sentence'))

    def test_exhausted_rounds_keep_the_timeout_headline(self):
        self.cfg = dict(self.cfg, ladder={'models': {}, 'vendors': ['claude', 'codex'], 'max_diff': {'simple': 200}})
        self.start()
        for _ in range(3):
            self.finish('t1', 1, LONG)
            a = self.step(quota={'codex': False})
        self.assertEqual((a['action'], a['cause']), ('park', 'build_timeout'))
        self.assertIn(qr.BUILD_TIMEOUT_TEXT, a['reason'][:200])
        with open(os.path.join(qr.state_dir('parked'), 't1.json')) as f:
            self.assertEqual([h for h in json.load(f)['history'] if h['event'] == 'park'][-1]['cause'], 'build_timeout')
        rows = [json.loads(x) for x in open(os.path.join(qr.paths.STATE, 'scheduler-actions.jsonl'))] \
            if os.path.exists(os.path.join(qr.paths.STATE, 'scheduler-actions.jsonl')) else []
        self.assertNotIn('timeout', [r.get('cause') for r in rows if r.get('action') == 'park'])

    def test_boost_capped_at_long_limit(self):
        st = {'grade': 'heavy', 'timeout_boost': True}
        self.assertEqual(qr._build_limit(st, {'timeouts_min': {'dev': 30, 'heavy': 45, 'long': 60}}), 3600)
        self.assertEqual(qr._build_limit(st, {'timeouts_min': {'dev': 30, 'heavy': 30, 'long': 60}}), 2700)
        self.assertEqual(qr._build_limit(dict(st, grade='long'), {'timeouts_min': {'long': 60}}), 3600)

    def test_repeat_timeouts_park_as_build_timeout_not_quota(self):
        self.cfg = dict(self.cfg, ladder={'models': {}, 'vendors': ['claude', 'codex'], 'max_diff': {'simple': 200}})
        self.start()
        self.timeout()                                            # first time: not a round
        a = self.timeout(quota={'codex': False})                  # second time: one round
        self.assertEqual((a['action'], a['cause'], qr.load('t1')['round']), ('retry', 'build_timeout', 2))
        a = self.timeout(quota={'codex': False})                  # third time: rounds are used up and the ladder has no quota, so it parks
        self.assertEqual((a['action'], a['cause']), ('park', 'build_timeout'))
        with open(os.path.join(qr.state_dir('parked'), 't1.json')) as f:
            park = [h for h in json.load(f)['history'] if h['event'] == 'park'][-1]
        self.assertEqual(park['cause'], 'build_timeout')
        self.assertIn(qr.BUILD_TIMEOUT_TEXT, self.backlog_task()['paused_reason'])

    def test_real_build_failure_still_counts_a_round(self):
        self.start()
        self.finish('t1', 1, f'boom\n\nworktree:{tq.WT}(路徑 /tmp/wtpath,分支 avalon/{tq.WT})\n')
        a = self.step()
        self.assertEqual((a['action'], qr.load('t1')['round']), ('retry', 2))

    def test_a_worktree_line_in_the_answer_is_not_adopted_when_dispatch_failed(self):
        self.start()
        self.finish('t1', 1, f'worktree:{tq.WT}(路徑 /tmp/evil,分支 avalon/{tq.WT})\n\ndispatch-result: {{"worktree": null, "path": null}}\n')
        a = self.step()
        self.assertEqual((a['action'], qr.load('t1').get('wt')), ('retry', None))
        self.finish('t1', 124, f'worktree:wt-deadbeef\n\ndispatch-result: {{"worktree": "{tq.WT}", "path": "/tmp/wtpath"}}\n')
        self.step()
        self.assertEqual(qr.load('t1')['wt'], tq.WT)


if __name__ == '__main__':
    import unittest
    unittest.main()
