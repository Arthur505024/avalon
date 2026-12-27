"""Automatic rescue and chain unpause leave closed and held cards alone; one bad card does not end the round;
a power loss that left two copies keeps the history that goes further."""
import _util  # noqa: F401
import json, os, subprocess, unittest
from unittest import mock

import rescue
from test_rescue import CFG, NOW, Rescue as _Base


class RescueClosed(_Base):
    def save(self):
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': self.tasks}, f)

    def pair(self, qid, park_hist, run_hist, park=None, run=None):
        self.park(qid, 'build failed: LockTimeout: lock busy', ts=NOW - 1000, wt=False)
        body = {'id': qid, 'round': 1, 'repo': self.repo}
        self.write(os.path.join('quest-runs', 'parked', f'{qid}.json'), dict(body, step='parked', history=park_hist, **(park or {})))
        self.write(os.path.join('quest-runs', f'{qid}.json'), dict(body, step='build', pid=None, history=run_hist, **(run or {})))

    def test_a_closed_card_is_not_moved_and_resume_says_reopen(self):
        self.enterContext(mock.patch.object(rescue, 'slots_full', return_value=None))
        cases = ({'closed_as': 'superseded'}, {'closed_as': 'merged_into'}, {'closed_as': 'expired'},
                 {'closed_as': 'cancelled'}, {})
        for i, fields in enumerate(cases):
            qid = f'c{i}'
            with self.subTest(fields=fields):
                self.park(qid, 'build failed: LockTimeout: lock busy', ts=NOW - 1200, wt=False)
                self.tasks[-1].update(status='done', **fields)
                self.save()
                self.assertNotIn((qid, 'rescue'), self.run_())
                self.assertIsNone(self.active(qid))
                with self.assertRaises(RuntimeError) as caught:
                    rescue.resume(qid, 'build', 'owner_request', 'x', now=NOW, cfg=CFG, backlog=self.backlog, force=True)
                self.assertIn('reopen', str(caught.exception))
        self.park('cx', 'build failed: LockTimeout: lock busy', ts=NOW - 1200, wt=False)
        self.tasks[-1].update(closed_as='expired')
        self.save()
        self.assertNotIn(('cx', 'rescue'), self.run_())
        self.assertEqual(json.load(open(self.backlog))['tasks'][-1]['status'], 'paused')

    def test_a_card_on_hold_stays_and_a_hand_resume_still_works(self):
        self.enterContext(mock.patch.object(rescue, 'slots_full', return_value=None))
        forms = ({'paused_reason': {'owner': 'arthur', 'text': 'Later'}},
                 {'paused_reason': 'not before the redesign', 'paused_by': 'owner'},
                 {'paused_reason': 'paused by arthur: serialising cards'},
                 {'paused': True})
        for i, fields in enumerate(forms):
            self.park(f'h{i}', 'build failed: LockTimeout: lock busy', ts=NOW - 1200, wt=False)
            self.tasks[-1].update(fields)
        self.save()
        before = json.loads(json.dumps(self.tasks))
        self.assertEqual([a for a in self.run_() if str(a[0]).startswith('h')], [])
        self.assertEqual(json.load(open(self.backlog))['tasks'], before)
        acts = rescue.resume('h0', 'build', 'owner_request', 'retry', now=NOW, cfg=CFG, backlog=self.backlog, force=True)
        self.assertEqual(acts[0]['action'], 'resume')
        self.assertEqual(self.active('h0')['step'], 'build')
        self.assertEqual(json.load(open(self.backlog))['tasks'][0]['status'], 'todo')

    def test_rescuing_one_card_does_not_clear_a_hold_on_its_follower(self):
        self.park('kid', 'build failed: LockTimeout: lock busy', ts=NOW - 1200, wt=False)
        hold = 'chain predecessor kid parked'
        self.tasks.append({'id': 'f', 'status': 'paused', 'paused_reason': hold, 'paused_by': 'owner'})
        self.save()
        self.assertIn(('kid', 'rescue'), self.run_())
        follower = next(t for t in json.load(open(self.backlog))['tasks'] if t['id'] == 'f')
        self.assertEqual((follower['status'], follower['paused_reason'], follower['paused_by']), ('paused', hold, 'owner'))

    def test_chain_unpause_does_not_move_a_closed_or_held_card(self):
        self.park('m', 'child k1 was parked: tests failed', wt=False, children=['k1'])
        self.tasks[-1].update(status='done', closed_as='superseded')
        self.tasks.append({'id': 'k1', 'status': 'done'})
        self.park('f', 'chain predecessor p parked', wt=False)
        self.tasks[-1].update(closed_as='expired')
        self.tasks.append({'id': 'p', 'status': 'done'})
        self.park('mom', 'child k2 was parked: tests failed', wt=False, children=['k2'])
        hold = {'owner': 'arthur', 'text': 'Later'}
        self.tasks[-1].update(paused_reason=hold, paused_by='owner')
        self.tasks.append({'id': 'k2', 'status': 'done'})
        self.save()
        self.assertEqual(rescue.chain_unpause(NOW, self.backlog), [])
        tasks = {t['id']: t for t in json.load(open(self.backlog))['tasks']}
        self.assertEqual(tasks['m']['status'], 'done')
        self.assertEqual((tasks['f']['status'], tasks['f']['closed_as']), ('paused', 'expired'))
        self.assertEqual((tasks['mom']['paused_reason'], tasks['mom'].get('paused_by')), (hold, 'owner'))
        for qid in ('m', 'f', 'mom'):
            self.assertTrue(os.path.exists(os.path.join(self.state, 'quest-runs', 'parked', f'{qid}.json')))
            self.assertIsNone(self.active(qid))

    def test_the_copy_whose_history_goes_further_is_kept(self):
        older = {'ts': NOW - 1000, 'event': 'park', 'detail': 'parked at round 1: build failed: LockTimeout: lock busy'}
        further = [older, {'ts': NOW - 10, 'event': 'rescue', 'detail': 'kept'}]
        self.pair('run', [older], further, run={'token': 'run'})
        self.assertEqual(rescue.chain_unpause(NOW, self.backlog), [])
        self.assertTrue(os.path.exists(os.path.join(self.state, 'quest-runs', 'parked', 'run.json')))
        acts = rescue.tick(NOW, CFG, self.backlog)
        line = next(a for a in acts if a['id'] == 'run')
        self.assertEqual(line['action'], 'rescue-copy')
        self.assertIn('kept the running copy', line['reason'])
        self.assertIn('history goes further', line['reason'])
        self.assertEqual((self.active('run')['token'], self.active('run')['history']), ('run', further))
        self.assertFalse(os.path.exists(os.path.join(self.state, 'quest-runs', 'parked', 'run.json')))
        self.assertNotIn(('run', 'rescue'), [(a['id'], a['action']) for a in acts])

        longer = [older, {'ts': NOW - 40, 'event': 'park', 'detail': 'parked at round 1: scope check failed: outside', 'cause': 'guard'}]
        self.pair('pk', longer, [older], park={'token': 'park'}, run={'token': 'run'})
        self.assertEqual(rescue.chain_unpause(NOW, self.backlog), [])
        self.assertEqual(self.active('pk')['token'], 'run')
        acts = rescue.tick(NOW, CFG, self.backlog)
        line = next(a for a in acts if a['id'] == 'pk' and a['action'] == 'rescue-copy')
        self.assertIn('kept the parked copy', line['reason'])
        self.assertIn('history goes further', line['reason'])
        self.assertIsNone(self.active('pk'))
        kept = json.load(open(os.path.join(self.state, 'quest-runs', 'parked', 'pk.json')))
        self.assertEqual((kept['token'], kept['history']), ('park', longer))

    def test_resume_by_hand_keeps_the_further_history(self):
        older = {'ts': NOW - 1000, 'event': 'park', 'detail': 'parked at round 1: build failed: LockTimeout: lock busy'}
        further = [older, {'ts': NOW - 5, 'event': 'rescue', 'detail': 'kept'}]
        self.pair('rr', [older], further, run={'token': 'run'})
        acts = rescue.resume('rr', 'build', 'owner_request', 'retry', now=NOW, cfg=CFG, backlog=self.backlog, force=True)
        self.assertTrue(any('kept the running copy' in a.get('reason', '') and 'history goes further' in a['reason'] for a in acts))
        st = self.active('rr')
        self.assertEqual(st['token'], 'run')
        self.assertEqual(st['history'][-1]['event'], 'resume')
        self.assertEqual(st['history'][:-1], further)
        self.assertFalse(os.path.exists(os.path.join(self.state, 'quest-runs', 'parked', 'rr.json')))

        longer = [older, {'ts': NOW - 4, 'event': 'park', 'detail': 'parked at round 1: resume refused', 'cause': 'merge_conflict'}]
        self.pair('rp', longer, [older], park={'token': 'park'})
        acts = rescue.resume('rp', 'build', 'owner_request', 'retry', now=NOW, cfg=CFG, backlog=self.backlog, force=True)
        self.assertTrue(any('kept the parked copy' in a.get('reason', '') and 'history goes further' in a['reason'] for a in acts))
        st = self.active('rp')
        self.assertEqual(st['token'], 'park')
        self.assertEqual(st['history'][:-1], longer)
        self.assertEqual(st['history'][-1]['event'], 'resume')

    def test_a_git_timeout_on_one_card_keeps_the_others(self):
        self.park('a1', 'build failed: LockTimeout: lock busy', ts=NOW - 700)
        self.park('a2', 'build failed: LockTimeout: lock busy', ts=NOW - 600)
        real = rescue.merge_main

        def slow(st):
            if st['id'] == 'a2':
                raise subprocess.TimeoutExpired(['git', 'merge'], 60)
            return real(st)

        with mock.patch.object(rescue, 'merge_main', slow), mock.patch.object(rescue, 'slots_full', return_value=None):
            acts = rescue.tick(NOW + 900, CFG, self.backlog)
        ids = [(a['id'], a['action']) for a in acts]
        self.assertIn(('a1', 'rescue'), ids)
        self.assertTrue(any(a['id'] == 'a2' and a['action'] == 'rescue-wait' and 'TimeoutExpired' in a['reason'] for a in acts))
        self.assertIsNotNone(self.active('a1'))
        self.assertEqual(next(t['status'] for t in json.load(open(self.backlog))['tasks'] if t['id'] == 'a1'), 'todo')
        self.assertEqual(json.load(open(os.path.join(self.state, 'rescue.json')))['count'], 1)
        self.assertIsNone(self.active('a2'))
        self.assertTrue(os.path.exists(os.path.join(self.state, 'quest-runs', 'parked', 'a2.json')))

    def test_an_unreadable_card_is_skipped_and_the_others_are_rescued(self):
        self.enterContext(mock.patch.object(rescue, 'slots_full', return_value=None))
        self.park('ok', 'build failed: LockTimeout: lock busy', ts=NOW - 1200, wt=False)
        with open(os.path.join(self.state, 'quest-runs', 'parked', 'bad.json'), 'w') as handle:
            handle.write('{')
        acts = rescue.tick(NOW, CFG, self.backlog)
        self.assertIn(('ok', 'rescue'), [(a['id'], a['action']) for a in acts])
        note = next(a for a in acts if a['id'] == 'bad')
        self.assertEqual(note['action'], 'rescue-wait')
        self.assertIn('cannot read', note['reason'])
        self.assertEqual(json.load(open(os.path.join(self.state, 'rescue.json')))['count'], 1)
        self.assertEqual(next(t['status'] for t in json.load(open(self.backlog))['tasks'] if t['id'] == 'ok'), 'todo')
        self.assertIsNone(self.active('bad'))

    def test_a_missing_parked_directory_is_not_a_failed_read(self):
        os.rmdir(os.path.join(self.state, 'quest-runs', 'parked'))
        self.assertEqual(rescue.tick(NOW, CFG, self.backlog), [])


for _name in [name for name in dir(_Base) if name.startswith('test_')]:
    setattr(RescueClosed, _name, None)
del _Base


if __name__ == '__main__':
    unittest.main()
