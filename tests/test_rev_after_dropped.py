"""rev-scheduler R3: a card that waits (`after`) on a card closed without merging must not wait for ever.
requests.close(--as superseded|merged_into --into X) and TTL expiry produce such predecessors; nothing re-points the followers."""
import _util  # noqa: F401
import json, os, unittest
from unittest import mock

import quest_runner as qr
import scheduler
import test_quest_runner as T
from rules import queued, start
from steps import chain

CFG = _util.fixture_config('scheduler.json', load=True)
NOW = 1_800_000_000


def card(id, status='todo', **kw):
    return {'id': id, 'status': status, 'priority': 'P1', 'grade': 'dev', 'source': 'request', 'added': NOW - 86400, **kw}


def decide(tasks, running=()):
    snap = {'quests': scheduler._quests(tasks), 'running': [{'id': r, 'chain': None} for r in running], 'unmerged_count': 0,
            'quota_ok': {'claude': True}, 'quota_waste': False, 'psi_cpu': 1.0, 'psi_mem': 0.0, 'deploy_busy': False,
            'now': NOW, 'data_at': NOW - 60, 'taipei_hm': '14:00', 'ready_to_merge': [], 'ready_to_deploy': []}
    return scheduler.decide(snap, CFG)


class AfterDropped(unittest.TestCase):
    def test_follower_of_a_card_merged_into_a_finished_card_starts(self):
        d = decide([card('old', 'done', closed_as='merged_into', closed_into='new'), card('new', 'done'), card('next', after=['old'])])
        self.assertEqual((d['action'], d['quest_id']), ('start', 'next'), d)       # today: noop, "waiting on old to merge (now merged_into)" for ever

    def test_follower_waits_for_the_card_that_took_the_work_over(self):
        d = decide([card('old', 'done', closed_as='superseded', closed_into='new'), card('new', 'paused', paused_reason='test still failing'),
                    card('next', after=['old'])])
        self.assertEqual(d['skipped']['next'], 'waiting on new to merge (now parked)')

    def test_chain_of_takeovers_and_a_loop_do_not_hang(self):
        d = decide([card('a', 'done', closed_as='merged_into', closed_into='b'), card('b', 'done', closed_as='merged_into', closed_into='c'),
                    card('c', 'done'), card('next', after=['a'])])
        self.assertEqual((d['action'], d['quest_id']), ('start', 'next'))
        d = decide([card('a', 'done', closed_as='merged_into', closed_into='b'), card('b', 'done', closed_as='merged_into', closed_into='a'),
                    card('next', after=['a'])])
        self.assertEqual(d['action'], 'noop')

    def test_no_successor_still_waits_and_says_why(self):
        for how in ('cancelled', 'expired', 'superseded'):
            d = decide([card('old', 'done', closed_as=how), card('next', after=['old'])])
            self.assertEqual(d['action'], 'noop')
            self.assertIn(f'waiting on old to merge (now {how})', d['skipped']['next'])
            self.assertIn('will not merge', d['skipped']['next'])

    def test_a_card_that_took_over_its_own_predecessor_does_not_wait_for_itself(self):
        d = decide([card('a', 'done', closed_as='merged_into', closed_into='b'), card('b', after=['a'])])
        self.assertEqual((d['action'], d['quest_id']), ('start', 'b'), d)

    def test_in_one_chain_the_card_that_took_over_starts_before_an_older_follower(self):
        d = decide([card('a', 'done', closed_as='merged_into', closed_into='b', chain='C'), card('f', after=['a'], chain='C', added=NOW - 9 * 86400),
                    card('b', chain='C')])
        self.assertEqual((d['action'], d['quest_id']), ('start', 'b'), d)

    def test_the_start_rule_says_the_same_and_the_block_names_the_new_card(self):
        for tasks, want in (([card('old', 'done', closed_as='superseded', closed_into='new'), card('new', 'paused')], ('chain_parked', 'new')),
                            ([card('old', 'done', closed_as='cancelled')], ('chain_unmerged', 'old'))):
            tasks = [*tasks, card('next', after=['old'])]
            quests, why = scheduler._quests(tasks), decide(tasks)['skipped']['next']
            self.assertEqual(start.after({'quests': quests, 'running': []}, quests[-1], CFG, {}), ('after', why))
            self.assertEqual(queued.queued_block(why), (want[0], {'after': want[1]}))

    def test_handed_over_branch_follows_the_card_that_took_over(self):
        row = json.dumps({'from': 'avalon-request', 'mode': 'work', 'exit': 0, 'worktree': 'wt-1', 'request': 'next', 'to': 'codex'})
        for new, want in (('done', ['next']), ('todo', [])):
            tasks = {t['id']: t for t in [card('old', 'done', closed_as='merged_into', closed_into='new'), card('new', new), card('next', after=['old'])]}
            states = {q['id']: q['state'] for q in scheduler._quests(tasks.values())}
            with mock.patch.object(qr, '_git', return_value='1'), mock.patch.object(qr, 'seen', return_value=False):
                self.assertEqual([t['id'] for t, *_ in scheduler.adoptable(tasks, set(), [row], states)], want)


class RunningFollower(T.Base):
    """b has started and is blocked, because a, the card before it, was undone; then a is closed."""
    def setUp(self):
        super().setUp()
        self.tasks = {'a': T.task(id='a', chain='X'), 'b': T.task(id='b', chain='X', after=['a']), 'n': T.task(id='n', chain='X')}
        with open(qr._path('a', ('parked',)), 'w') as f:
            json.dump({'id': 'a', 'step': 'parked'}, f)                  # the record of a parked card stays when the card is closed
        self.save()
        qr.start(self.tasks['b'], T.CFG, T.NOW)
        with mock.patch.object(qr, 'stop', return_value=True):
            qr.block_running_followers('a', self.tasks, 'deploy failed', T.NOW)

    def save(self, **closed):
        self.tasks['a'].update(closed)
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': list(self.tasks.values())}, f)

    def go(self, after):
        a = qr.advance(qr.load('b'), self.tasks['b'], T.CFG, {}, T.NOW + after)
        return a['action'], a['reason'], qr.load('b').get('blocked_by')

    def test_waits_for_the_card_that_took_over_and_resumes_when_it_is_merged(self):
        self.save(status='done', closed_as='merged_into', closed_into='n')
        action, why, block = self.go(60)
        self.assertEqual((action, why), ('wait', 'waiting on n to merge (now unmerged)'))
        self.assertEqual((block['code'], block['params']), ('chain_unmerged', {'after': 'n'}))
        self.tasks['n']['status'] = 'done'
        self.save()
        action, why, block = self.go(120)
        self.assertEqual((action, block), ('advance', None))
        self.assertIn('chain predecessor n merged', why)

    def test_closed_without_a_successor_says_it_will_never_merge(self):
        self.save(status='done', closed_as='cancelled')
        action, why, block = self.go(60)
        self.assertEqual((action, block['code']), ('wait', 'chain_unmerged'))
        self.assertIn('waiting on a to merge (now cancelled)', why)
        self.assertIn('will not merge', why)

    def test_goes_on_when_it_took_over_its_predecessor_itself(self):
        self.save(status='done', closed_as='superseded', closed_into='b')
        action, why, block = self.go(60)
        self.assertEqual((action, block), ('advance', None))
        self.assertIn('took over its chain predecessor a', why)

    def test_undoing_the_card_that_took_over_stops_the_follower(self):
        self.tasks['c'] = T.task(id='c', chain='X', after=['b'])
        self.tasks['other'] = T.task(id='other', chain='Z', after=['a'])      # never in the chain of a: not touched
        for other in ('X', 'Y', None):                                        # whatever chain the card that took over is in
            self.tasks['n']['chain'] = other
            self.save(status='done', closed_as='merged_into', closed_into='n')
            self.assertEqual(sorted(qr._descendants('n', self.tasks)), ['b', 'c'], other)
            qr.save({k: v for k, v in qr.load('b').items() if k not in ('blocked_by', 'chain_after', 'resume_step')})
            acts = qr.block_running_followers('n', self.tasks, 'deploy failed', T.NOW)
            self.assertEqual([(a['id'], a['action']) for a in acts], [('b', 'block')], other)
            self.assertEqual(qr.load('b')['blocked_by']['params'], {'after': 'n'})

    def test_undoing_it_after_the_first_card_was_reopened_stops_the_follower_too(self):
        self.tasks['c'] = T.task(id='c', chain='X', after=['b'])
        self.tasks['n'].update(chain=None, status='done')
        for started in ('start', 'resume', 'older version'):
            self.save(status='done', closed_as='merged_into', closed_into='n')
            if started == 'resume':                       # b was blocked by the undone n and goes on after it is merged again
                self.assertEqual(self.go(60)[0], 'advance')
            else:
                qr.save({k: v for k, v in qr.load('b').items() if k not in ('blocked_by', 'chain_after', 'resume_step', 'built_on')})
                chain.remember('b', self.tasks) if started == 'start' else qr.chain_after_advance([], self.tasks, T.NOW)
            self.assertEqual(qr.load('b')['built_on'], {'a': 'n'}, started)
            for key in ('closed_as', 'closed_into'):
                self.tasks['a'].pop(key)
            self.save(status='todo')                      # reopened on the old task page
            self.assertEqual(sorted(qr._descendants('n', self.tasks)), ['b', 'c'], started)
            with mock.patch.object(qr, 'stop', return_value=True):
                _, acts = qr.chain_after_advance([{'id': 'n', 'action': 'park', 'rolled_back': True, 'reason': 'deploy failed'}], self.tasks, T.NOW)
            self.assertEqual([(a['id'], a['action']) for a in acts], [('b', 'block')], started)
            self.assertEqual(self.go(60)[1], 'waiting on a to merge (now parked)')     # the reopened card does the work again

    def test_a_card_undone_after_it_was_closed_stops_its_follower(self):
        self.tasks['z'] = T.task(id='z', chain='X')
        self.tasks['a']['after'] = ['z']
        self.save(status='done', closed_as='superseded', closed_into='n')
        self.assertEqual(sorted(qr._descendants('a', self.tasks)), ['b'])
        self.assertNotIn('b', qr._descendants('z', self.tasks))       # what a waited for no longer matters to b

    def reopened_and_done(self):
        """Reopened on the old task page and finished: the closure is gone; the record of the earlier park is still there."""
        for key in ('closed_as', 'closed_into'):
            self.tasks['a'].pop(key)
        self.save(status='done')
        self.assertTrue(os.path.exists(qr._path('a', ('parked',))))
        action, why, block = self.go(120)
        self.assertEqual((action, block), ('advance', None))
        self.assertIn('chain predecessor a merged', why)
        self.assertNotIn('chain_after', qr.load('b'))

    def test_the_first_card_reopened_and_finished_counts_again(self):
        self.save(status='done', closed_as='merged_into', closed_into='n')
        self.assertEqual(self.go(60)[2]['params'], {'after': 'n'})
        self.reopened_and_done()

    def test_the_same_when_the_card_that_took_over_was_the_one_undone(self):
        self.save(status='done', closed_as='merged_into', closed_into='n')
        qr.save({k: v for k, v in qr.load('b').items() if k not in ('blocked_by', 'chain_after', 'resume_step')})
        with mock.patch.object(qr, 'stop', return_value=True):
            qr.block_running_followers('n', self.tasks, 'deploy failed', T.NOW)
        self.assertEqual(self.go(60)[1], 'waiting on n to merge (now unmerged)')
        self.reopened_and_done()


if __name__ == '__main__':
    unittest.main()
