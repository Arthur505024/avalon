"""Once the predecessor is merged, cards paused because of it go back to todo and the mothership to `children` (rescue.chain_unpause). Offline."""
import _util  # noqa: F401  replaces HOME first
import json, os, tempfile, unittest
from unittest import mock

import quest_runner, rescue, scheduler

CFG = _util.fixture_config('scheduler.json', load=True)

NOW = 1796536800


def _read(path):
    with open(path) as f:
        return json.load(f)


class ChainUnpause(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.state = os.path.join(self.tmp, 'state')
        self.backlog = os.path.join(self.tmp, 'tasks.json')
        for sub in ('parked', 'done'):
            os.makedirs(os.path.join(self.state, 'quest-runs', sub))
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_STATE': self.state}))
        self.tasks = {}

    def task(self, qid, status='todo', reason=None, **extra):
        self.tasks[qid] = dict({'id': qid, 'status': status}, **({'paused_reason': reason} if reason else {}), **extra)
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': list(self.tasks.values())}, f)

    def run_file(self, qid, sub=(), **st):
        with open(os.path.join(self.state, 'quest-runs', *sub, f'{qid}.json'), 'w') as f:
            json.dump(dict({'id': qid, 'round': 1}, **st), f)

    def park_file(self, qid, detail, **st):
        self.run_file(qid, ('parked',), step='parked', wt=None, history=[{'ts': NOW - 60, 'event': 'park',
                                                                         'detail': f'parked at round 1: {detail}'}], **st)

    def card(self, qid):
        return {t['id']: t for t in _read(self.backlog)['tasks']}[qid]

    def run_(self):
        return [(a['id'], a['action'], a['step']) for a in rescue.chain_unpause(NOW, self.backlog)]

    def follower(self, pred='p', qid='f'):
        self.task(qid, 'paused', f'chain predecessor {pred} parked', chain='c', after=pred)

    def test_predecessor_closed_without_a_merge_follows_the_card_that_took_over(self):
        for closed in ('superseded', 'merged_into', 'expired', 'cancelled'):      # nobody took it over: it never merges
            self.task('p', 'done', closed_as=closed)
            self.follower()
            self.park_file('f', 'chain predecessor p parked')
            self.assertEqual(self.run_(), [], closed)
        self.task('p', 'done', closed_as='superseded', closed_into='n')
        self.task('n')
        self.assertEqual(self.run_(), [])
        self.assertEqual(self.card('f')['status'], 'paused')
        self.task('n', 'done')
        self.assertEqual(self.run_(), [('f', 'chain-unpause', 'todo')])
        self.assertEqual(self.card('f')['status'], 'todo')

    def test_a_follower_that_took_over_its_predecessor_goes_back_to_todo(self):
        self.task('p', 'done', closed_as='superseded', closed_into='f')
        self.follower()
        self.assertEqual(self.run_(), [('f', 'chain-unpause', 'todo')])

    def test_predecessor_merged_via_rescue_then_deploying(self):
        self.task('p', 'todo', chain='c')                       # the rescue set it back to todo; now it is merged and in deploy
        self.run_file('p', step='deploy', merge_sha='abc')
        self.follower()
        self.assertEqual(self.run_(), [('f', 'chain-unpause', 'todo')])
        self.assertEqual(self.card('f')['status'], 'todo')
        self.assertNotIn('paused_reason', self.card('f'))

    def test_predecessor_merged_via_manual_resume(self):
        self.task('p', 'todo', chain='c')
        self.run_file('p', ('done',), step='done')
        self.follower()
        self.assertEqual(self.run_(), [('f', 'chain-unpause', 'todo')])

    def test_predecessor_merged_in_a_second_round(self):
        self.task('p', 'done', chain='c')
        self.follower()
        self.assertEqual(self.run_(), [('f', 'chain-unpause', 'todo')])
        self.assertEqual(self.run_(), [])

    def test_predecessor_still_parked_failed_or_running_leaves_it_paused(self):
        self.task('p', 'paused', 'tests failed', chain='c')
        self.park_file('p', 'tests failed')
        self.task('q', 'failed', chain='c')
        self.task('r', 'todo', chain='c')
        self.run_file('r', step='verify', merge_sha='abc')    # merged but not verified yet: it may be rolled back, so it does not count
        for pred, qid in (('p', 'f'), ('q', 'g'), ('r', 'h')):
            self.follower(pred, qid)
        self.assertEqual(self.run_(), [])
        self.assertEqual([self.card(i)['status'] for i in 'fgh'], ['paused'] * 3)

    def test_owner_paused_and_other_reasons_untouched(self):
        self.task('p', 'done', chain='c')
        self.task('f', 'paused', 'chain predecessor p parked', chain='c', paused=True)
        self.task('g', 'paused', 'paused by arthur', chain='c', after='p')
        self.task('h', 'paused', 'tests failed after chain predecessor p parked', chain='c')
        self.assertEqual(self.run_(), [])
        self.assertEqual([self.card(i)['status'] for i in 'fgh'], ['paused'] * 3)

    def test_rolled_back_follower_that_had_started_resumes(self):
        self.task('p', 'done', chain='c')
        why = 'chain predecessor p was rolled back after landing (live checks failed); stopped at test so it does not build on a reverted change'
        self.task('f', 'paused', why, chain='c', after='p')
        self.park_file('f', why)
        self.assertEqual(self.run_(), [('f', 'chain-unpause', 'todo')])
        st = _read(os.path.join(self.state, 'quest-runs', 'f.json'))
        self.assertEqual((st['step'], st['history'][-1]['event']), ('build', 'rescue'))
        self.assertFalse(os.path.exists(os.path.join(self.state, 'quest-runs', 'parked', 'f.json')))

    def test_mothership_back_to_children_once(self):
        self.task('p', 'done', chain='c')
        for k in ('k1', 'k2'):
            self.follower('p', k)
        self.task('m', 'paused', 'child k1 was parked: chain predecessor p parked', grade='heavy')
        self.park_file('m', 'child k1 was parked: chain predecessor p parked', children=['p', 'k1', 'k2'])
        self.assertEqual(sorted(self.run_()), [('k1', 'chain-unpause', 'todo'), ('k2', 'chain-unpause', 'todo'),
                                               ('m', 'chain-unpause', 'children')])
        st = _read(os.path.join(self.state, 'quest-runs', 'm.json'))
        self.assertEqual(st['step'], 'children')
        self.assertEqual([self.card(i)['status'] for i in ('k1', 'k2', 'm')], ['todo'] * 3)
        self.assertEqual(self.run_(), [])                       # nothing more in the next round

    def test_mothership_stays_parked_while_another_child_is_paused_for_another_reason(self):
        self.task('p', 'done', chain='c')
        self.follower('p', 'k1')
        self.task('k2', 'paused', 'tests failed')
        self.task('m', 'paused', 'child k1 was parked: chain predecessor p parked', grade='heavy')
        self.park_file('m', 'child k1 was parked: chain predecessor p parked', children=['p', 'k1', 'k2'])
        self.assertEqual(self.run_(), [('k1', 'chain-unpause', 'todo')])
        self.assertTrue(os.path.exists(os.path.join(self.state, 'quest-runs', 'parked', 'm.json')))
        self.assertEqual(self.card('m')['status'], 'paused')

    def parked_mothership(self, kid='k1', why='tests failed'):
        self.task('m', 'paused', f'child {kid} was parked: {why}', grade='heavy')
        self.park_file('m', f'child {kid} was parked: {why}', children=['k0', 'k1', 'k2'])

    def test_mothership_back_to_children_after_parked_child_merged(self):
        self.task('k0', 'done')
        self.task('k1', 'done')                                 # merged after it was redone by hand
        self.task('k2', 'todo')
        self.parked_mothership()
        acts = rescue.chain_unpause(NOW, self.backlog)
        self.assertEqual([(a['id'], a['action'], a['step']) for a in acts], [('m', 'chain-unpause', 'children')])
        self.assertIn('k1', acts[0]['reason'])
        st = _read(os.path.join(self.state, 'quest-runs', 'm.json'))
        self.assertEqual((st['step'], st['history'][-1]['event']), ('children', 'rescue'))
        self.assertFalse(os.path.exists(os.path.join(self.state, 'quest-runs', 'parked', 'm.json')))
        self.assertEqual(self.card('m')['status'], 'todo')
        self.assertEqual(self.run_(), [])

    def test_mothership_back_when_parked_child_is_deploying(self):
        self.task('k1', 'todo')
        self.run_file('k1', step='deploy', merge_sha='abc')
        self.parked_mothership()
        self.assertEqual(self.run_(), [('m', 'chain-unpause', 'children')])

    def test_mothership_stays_parked_when_child_dropped_or_not_done(self):
        for closed in ('cancelled', 'superseded', 'merged_into'):
            with self.subTest(closed=closed):
                self.task('k1', 'done', closed_as=closed)
                self.parked_mothership()
                self.assertEqual(self.run_(), [])
                self.assertTrue(os.path.exists(os.path.join(self.state, 'quest-runs', 'parked', 'm.json')))
                self.assertEqual(self.card('m')['status'], 'paused')
        self.task('k1', 'paused', 'tests failed')
        self.assertEqual(self.run_(), [])
        self.task('k1', 'todo')                                 # rescued but not merged yet
        self.run_file('k1', step='verify', merge_sha='abc')
        self.assertEqual(self.run_(), [])

    def test_mothership_back_and_reparks_on_another_paused_child(self):
        self.task('k1', 'done')
        self.task('k2', 'paused', 'paused by arthur')
        self.parked_mothership()
        acts = rescue.chain_unpause(NOW, self.backlog)
        self.assertEqual([(a['id'], a['step']) for a in acts], [('m', 'children')])
        self.assertIn('child k1 merged', acts[0]['reason'])
        self.assertIn('k2 still paused', acts[0]['reason'])
        st = _read(os.path.join(self.state, 'quest-runs', 'm.json'))
        self.assertEqual((st['step'], st['history'][-1].get('with_child')), ('children', 'k1'))
        self.assertEqual(self.card('k2')['status'], 'paused')       # a paused child card stays as it is
        self.assertEqual(rescue._reparked([st], NOW + 60, 0), 0)    # does not count toward the circuit breaker

    def test_child_paused_without_reason_then_merged(self):
        self.task('k1', 'done')
        self.task('m', 'paused', 'child k1 was parked: ', grade='heavy')
        self.park_file('m', 'child k1 was parked: ', children=['k0', 'k1'])
        self.assertEqual(self.run_(), [('m', 'chain-unpause', 'children')])

    def chain_parked_mothership(self):
        self.task('p', 'todo', chain='c')
        self.task('m', 'paused', 'child k1 was parked: chain predecessor p parked', grade='heavy')
        self.park_file('m', 'child k1 was parked: chain predecessor p parked', children=['p', 'k1'])

    def test_chain_parked_child_dropped_keeps_mothership_parked(self):
        for closed in ('cancelled', 'superseded'):
            with self.subTest(closed=closed):
                self.task('k1', 'done', closed_as=closed)
                self.chain_parked_mothership()
                self.assertEqual(self.run_(), [])
                self.assertTrue(os.path.exists(os.path.join(self.state, 'quest-runs', 'parked', 'm.json')))
                self.assertEqual(self.card('m')['status'], 'paused')

    def test_chain_parked_child_merged_by_hand_is_named(self):
        self.task('k1', 'done')
        self.chain_parked_mothership()
        acts = rescue.chain_unpause(NOW, self.backlog)
        self.assertEqual([(a['id'], a['step']) for a in acts], [('m', 'children')])
        self.assertIn('child k1 merged', acts[0]['reason'])

    def test_owner_paused_mothership_untouched(self):
        self.task('k1', 'done')
        self.parked_mothership()
        self.task('m', 'paused', 'child k1 was parked: tests failed', grade='heavy', paused=True)
        self.assertEqual(self.run_(), [])

    def test_scheduler_tick_runs_the_pass_and_logs_the_reason(self):
        self.task('p', 'done', chain='c')
        self.follower()
        with mock.patch.object(scheduler, 'BACKLOG', self.backlog), mock.patch.object(scheduler, 'load_config', return_value=CFG), \
             mock.patch.object(scheduler, 'build_snapshot', return_value={'now': NOW, 'quests': [], 'running': [], 'quota_ok': {}}), \
             mock.patch.object(scheduler, 'decide', return_value={'action': 'idle', 'quest_id': None, 'reason': 'test'}), \
             mock.patch.object(scheduler, '_shadow'), mock.patch.object(quest_runner, 'advance_all', return_value=[]), \
             mock.patch.object(rescue, 'tick', return_value=[]):
            scheduler.tick(NOW)
        with open(os.path.join(self.state, 'scheduler-actions.jsonl')) as f:
            rows = [json.loads(line) for line in f]
        self.assertIn(('f', 'chain-unpause', 'chain predecessor p merged; back to todo'),
                      [(r.get('id'), r.get('action'), r.get('reason')) for r in rows])
        self.assertEqual(self.card('f')['status'], 'todo')


if __name__ == '__main__':
    unittest.main()
