"""A cancelled child (status done + closed_as cancelled) never counts as finished: the mothership parks instead of going to final."""
import _util  # noqa: F401
import json, os, unittest
from unittest import mock

import paths
import quest_requests
import scheduler

import test_quest_runner as tqr
from test_quest_runner import NOW, qr


class CancelledChild(tqr.Heavy):
    def test_cancelled_last_child_parks_the_mothership(self):
        self.planned(3)
        d = json.load(open(self.backlog))
        kids = [t for t in d['tasks'] if t.get('parent') == 't1']
        for t in kids:
            t['status'] = 'done'
        kids[-1]['closed_as'] = 'cancelled'
        json.dump(d, open(self.backlog, 'w'))
        a = self.step(self.h, now=NOW)
        self.assertEqual((a['action'], a['step']), ('park', 'parked'))
        self.assertTrue(a['reason'].startswith('child cancelled: ' + kids[-1]['id']))
        self.assertNotIn('final-start', [h.get('event') for h in (qr.load('t1') or {}).get('history', [])])

    def test_cancel_request_for_the_last_open_child_pauses_the_mothership_in_children(self):
        self.planned(3)
        d = json.load(open(self.backlog))
        kids = [t for t in d['tasks'] if t.get('parent') == 't1']
        for t in kids[:-1]:
            t['status'] = 'done'
        json.dump(d, open(self.backlog, 'w'))
        tasks = {t['id']: t for t in d['tasks']}
        snap = {'now': NOW, 'running': [], 'steps': {}, 'quests': scheduler._quests(d['tasks'])}   # waiting on children: no slot
        next(q for q in snap['quests'] if q['id'] == 't1')['state'] = 'children'              # as the scheduler shows it
        ok, _ = quest_requests.submit(paths.STATE, 'cancel', kids[-1]['id'], now=NOW, who='arthur')
        self.assertTrue(ok)
        with mock.patch.object(quest_requests.time, 'time', return_value=NOW):
            acts = quest_requests.process(paths.STATE, snap, self.cfg, tasks, set(), NOW, self.backlog)
        self.assertEqual([(a['id'], a['action']) for a in acts], [(kids[-1]['id'], 'cancel'), ('t1', 'pause')])
        mom = self.backlog_task()
        self.assertEqual((mom['status'], mom['paused_reason']), ('paused', 'child cancelled: ' + kids[-1]['id']))
        self.assertIsNone(qr.load('t1'))                                           # the run is parked, not waiting
        self.assertTrue(os.path.exists(qr._path('t1', ('parked',))))
        later = qr.advance_all({t['id']: t for t in json.load(open(self.backlog))['tasks']}, self.cfg, {}, NOW + 60)
        self.assertNotIn('t1', [a.get('id') for a in later])
        self.assertIsNone(qr.load('t1'))
        tasks = {t['id']: t for t in json.load(open(self.backlog))['tasks']}
        self.assertTrue(quest_requests.submit(paths.STATE, 'undo_cancel', kids[-1]['id'], now=NOW + 120, who='arthur')[0])
        with mock.patch.object(quest_requests.time, 'time', return_value=NOW + 120):
            acts = quest_requests.process(paths.STATE, dict(snap, quests=scheduler._quests(tasks.values())), self.cfg, tasks, set(),
                                          NOW + 120, self.backlog)
        self.assertIn(('t1', 'resume', 'children'), [(a['id'], a['action'], a['step']) for a in acts])
        self.assertEqual(qr.load('t1')['step'], 'children')                       # back to waiting on its children, plan kept
        self.assertIsNone(self.backlog_task().get('paused_reason'))

    def test_detach_cancelled_child_then_remaining_children_done_starts_final(self):
        import quest_options
        self.planned(3)
        d = json.load(open(self.backlog))
        kids = [t for t in d['tasks'] if t.get('parent') == 't1']
        kids[0]['status'] = 'done'
        json.dump(d, open(self.backlog, 'w'))
        tasks = {t['id']: t for t in d['tasks']}
        snap = {'now': NOW, 'running': [], 'steps': {}, 'quests': scheduler._quests(d['tasks'])}
        next(q for q in snap['quests'] if q['id'] == 't1')['state'] = 'children'
        self.assertTrue(quest_requests.submit(paths.STATE, 'cancel', kids[2]['id'], now=NOW, who='arthur')[0])
        with mock.patch.object(quest_requests.time, 'time', return_value=NOW):
            quest_requests.process(paths.STATE, snap, self.cfg, tasks, set(), NOW, self.backlog)
        tasks = {t['id']: t for t in json.load(open(self.backlog))['tasks']}
        offered = quest_options.for_card('t1', paths.STATE, tasks['t1'], tasks, self.cfg, NOW)['options']
        self.assertEqual([(o['code'], o['default']) for o in offered], [('detach_cancelled', True), ('add_replacement', False),
                                                                   ('cancel', False)])
        self.assertTrue(quest_requests.submit(paths.STATE, 'choose', 't1', now=NOW + 60, who='arthur', option=offered[0]['id'])[0])
        with mock.patch.object(quest_requests.time, 'time', return_value=NOW + 60):
            acts = quest_requests.process(paths.STATE, dict(snap, quests=scheduler._quests(tasks.values())), self.cfg, tasks,
                                          set(), NOW + 60, self.backlog)
        self.assertIn(('t1', 'resume', 'children'), [(a['id'], a['action'], a['step']) for a in acts])
        tasks = {t['id']: t for t in json.load(open(self.backlog))['tasks']}
        self.assertEqual(tasks['t1']['children'], [kids[0]['id'], kids[1]['id']])
        self.assertEqual((tasks[kids[2]['id']].get('parent'), tasks[kids[2]['id']]['detached_from']), (None, 't1'))
        self.assertIsNone(tasks['t1'].get('paused_reason'))
        self.assertEqual(qr.load('t1')['children'], [kids[0]['id'], kids[1]['id']])
        self.assertIsNone(self.step(self.h, now=NOW + 120))                      # still waiting on the open child
        d = json.load(open(self.backlog))
        next(t for t in d['tasks'] if t['id'] == kids[1]['id'])['status'] = 'done'
        json.dump(d, open(self.backlog, 'w'))
        self.step(self.h, now=NOW + 180)
        self.assertIn('final-start', [h.get('event') for h in qr.load('t1')['history']])

    def _cancel(self, cid, now, state='children'):
        d = json.load(open(self.backlog))
        tasks = {t['id']: t for t in d['tasks']}
        snap = {'now': now, 'running': [], 'steps': {}, 'quests': scheduler._quests(d['tasks'])}
        if state:
            next(q for q in snap['quests'] if q['id'] == 't1')['state'] = state
        self.assertTrue(quest_requests.submit(paths.STATE, 'cancel', cid, now=now, who='arthur')[0])
        with mock.patch.object(quest_requests.time, 'time', return_value=now):
            return quest_requests.process(paths.STATE, snap, self.cfg, tasks, set(), now, self.backlog)

    def _choose(self, code, now, words=None, times=1):
        import quest_options
        tasks = {t['id']: t for t in json.load(open(self.backlog))['tasks']}
        offered = quest_options.for_card('t1', paths.STATE, tasks['t1'], tasks, self.cfg, now)['options']
        opt = next((o for o in offered if o['code'] == code), None)
        self.assertIsNotNone(opt, [o['code'] for o in offered])
        for _ in range(times):
            self.assertTrue(quest_requests.submit(paths.STATE, 'choose', 't1', now=now, who='arthur', option=opt['id'], words=words)[0])
        snap = {'now': now, 'running': [], 'steps': {}, 'quests': scheduler._quests(tasks.values())}
        with mock.patch.object(quest_requests.time, 'time', return_value=now):
            return quest_requests.process(paths.STATE, snap, self.cfg, tasks, set(), now, self.backlog)

    def test_detaching_a_middle_child_hands_its_dependency_to_the_next_sibling(self):
        self.planned(3)
        kids = [t['id'] for t in json.load(open(self.backlog))['tasks'] if t.get('parent') == 't1']
        self._cancel(kids[1], NOW)
        self._choose('detach_cancelled', NOW + 60)
        tasks = {t['id']: t for t in json.load(open(self.backlog))['tasks']}
        self.assertEqual(tasks[kids[2]]['after'], [kids[0]])                    # no longer waits on the cancelled child
        self.assertEqual(tasks['t1']['children'], [kids[0], kids[2]])

    def test_a_second_cancelled_child_found_by_the_run_still_offers_detach(self):
        self.planned(3)
        kids = [t['id'] for t in json.load(open(self.backlog))['tasks'] if t.get('parent') == 't1']
        self._cancel(kids[2], NOW)
        self._cancel(kids[1], NOW + 30, state=None)                               # the mothership is already paused
        self._choose('detach_cancelled', NOW + 60)
        a = self.step(self.h, now=NOW + 90)                                       # the run finds the other cancelled child
        self.assertEqual((a['action'], a['reason']), ('park', 'child cancelled: ' + kids[1]))
        self._choose('detach_cancelled', NOW + 120)
        self.assertEqual(self.backlog_task()['children'], [kids[0]])
        d = json.load(open(self.backlog))
        next(t for t in d['tasks'] if t['id'] == kids[0])['status'] = 'done'
        json.dump(d, open(self.backlog, 'w'))
        self.step(self.h, now=NOW + 180)
        self.assertIn('final-start', [h.get('event') for h in qr.load('t1')['history']])

    def test_a_failed_backlog_write_leaves_detach_retryable(self):
        self.planned(3)
        kids = [t['id'] for t in json.load(open(self.backlog))['tasks'] if t.get('parent') == 't1']
        self._cancel(kids[2], NOW)
        with mock.patch.object(quest_requests, '_edit', side_effect=OSError('disk full')):
            self._choose('detach_cancelled', NOW + 60)
        self.assertEqual(json.load(open(qr._path('t1', ('parked',))))['children'], kids)   # run record put back
        self.assertEqual(self.backlog_task()['children'], kids)
        self._choose('detach_cancelled', NOW + 120)                               # still offered: retry works
        self.assertEqual(qr.load('t1')['children'], kids[:2])

    def test_detach_is_not_offered_when_no_other_child_remains(self):
        import quest_options
        mom = {'id': 'm', 'status': 'paused', 'paused_by': 'arthur', 'paused_reason': 'child cancelled: c2', 'children': ['c1', 'c2']}
        tasks = {'m': mom, 'c1': {'id': 'c1', 'status': 'done', 'closed_as': 'cancelled'},
                 'c2': {'id': 'c2', 'status': 'done', 'closed_as': 'cancelled'}}
        self.assertEqual([o['code'] for o in quest_options.options(mom, None, 'queued', {}, tasks)], ['add_replacement', 'cancel'])

    def _replaced(self, words=None, times=1):
        self.planned(3)
        d = json.load(open(self.backlog))
        kids = [t for t in d['tasks'] if t.get('parent') == 't1']
        for t in kids[:2]:
            t['status'] = 'done'
        kids[2].update(grade='prod', contract=dict(kids[2].get('contract') or {}, verify='tests/run.sh', max_diff_lines=77),
                       brief={'what': 'do the thing', 'see': ['the thing shows']})
        json.dump(d, open(self.backlog, 'w'))
        ids = [t['id'] for t in kids]
        self._cancel(ids[2], NOW)
        acts = self._choose('add_replacement', NOW + 60, words=words, times=times)
        tasks = {t['id']: t for t in json.load(open(self.backlog))['tasks']}
        new = [t for t in tasks.values() if t.get('replaces') == ids[2]]
        return ids, kids[2], new, tasks, acts

    def test_add_replacement_writes_a_child_in_place_of_the_cancelled_one_and_the_mothership_waits(self):
        ids, old, new, tasks, acts = self._replaced(words='try a smaller change')
        self.assertEqual(len(new), 1)
        new = new[0]
        self.assertEqual((new['parent'], new['title'], new['grade'], new['status']), ('t1', old['title'], 'prod', 'todo'))
        self.assertEqual(new['contract'], {k: old['contract'][k] for k in ('done_when', 'allowed_paths', 'verify', 'max_diff_lines')
                                           if k in old['contract']})
        self.assertIn('try a smaller change', new['note'])
        self.assertEqual(new['brief'], old['brief'])                             # passes the brief gate like the cancelled one
        self.assertEqual(tasks['t1']['children'], [ids[0], ids[1], new['id']])
        self.assertEqual((tasks[ids[2]].get('parent'), tasks[ids[2]]['detached_from']), (None, 't1'))
        self.assertIn(('t1', 'resume', 'children'), [(a['id'], a['action'], a['step']) for a in acts])
        self.assertEqual(qr.load('t1')['step'], 'children')
        self.assertEqual(qr.load('t1')['children'], [ids[0], ids[1], new['id']])
        self.assertIsNone(self.step(self.h, now=NOW + 120))                      # waits on the replacement

    def test_replacement_done_starts_final(self):
        ids, _, new, _, _ = self._replaced()
        d = json.load(open(self.backlog))
        next(t for t in d['tasks'] if t['id'] == new[0]['id'])['status'] = 'done'
        json.dump(d, open(self.backlog, 'w'))
        self.step(self.h, now=NOW + 180)
        self.assertIn('final-start', [h.get('event') for h in qr.load('t1')['history']])

    def test_double_choose_writes_one_card(self):
        ids, _, new, tasks, _ = self._replaced(times=2)
        self.assertEqual(len(new), 1)
        self.assertEqual(tasks['t1']['children'].count(new[0]['id']), 1)
        added = quest_requests._New(new[0])                                       # writing the same card again adds nothing
        quest_requests._edit(self.backlog, {new[0]['id']: added})
        self.assertEqual(sum(t['id'] == new[0]['id'] for t in json.load(open(self.backlog))['tasks']), 1)

    def test_replace_then_cancel_everything_in_one_tick_cancels_the_replacement_too(self):
        import quest_options
        self.planned(3)
        ids = [t['id'] for t in json.load(open(self.backlog))['tasks'] if t.get('parent') == 't1']
        self._cancel(ids[2], NOW)
        tasks = {t['id']: t for t in json.load(open(self.backlog))['tasks']}
        opt = next(o for o in quest_options.for_card('t1', paths.STATE, tasks['t1'], tasks, self.cfg, NOW)['options']
                   if o['code'] == 'add_replacement')
        self.assertTrue(quest_requests.submit(paths.STATE, 'choose', 't1', now=NOW + 60, who='arthur', option=opt['id'])[0])
        self.assertTrue(quest_requests.submit(paths.STATE, 'cancel', 't1', now=NOW + 61, who='arthur', children='cancel')[0])
        snap = {'now': NOW + 61, 'running': [], 'steps': {}, 'quests': scheduler._quests(tasks.values())}
        with mock.patch.object(quest_requests.time, 'time', return_value=NOW + 61):
            quest_requests.process(paths.STATE, snap, self.cfg, tasks, set(), NOW + 61, self.backlog)
        tasks = {t['id']: t for t in json.load(open(self.backlog))['tasks']}
        new = next(t for t in tasks.values() if t.get('replaces') == ids[2])
        self.assertEqual((tasks['t1'].get('closed_as'), new.get('closed_as')), ('cancelled', 'cancelled'))

    def test_a_failed_resume_after_the_replacement_leaves_it_retryable(self):
        import quest_options
        import rescue
        self.planned(3)
        ids = [t['id'] for t in json.load(open(self.backlog))['tasks'] if t.get('parent') == 't1']
        self._cancel(ids[2], NOW)
        with mock.patch.object(rescue, 'resume', side_effect=RuntimeError('run record write failed')):
            self._choose('add_replacement', NOW + 60)
        tasks = {t['id']: t for t in json.load(open(self.backlog))['tasks']}
        new = [t['id'] for t in tasks.values() if t.get('replaces') == ids[2]]
        self.assertEqual((len(new), tasks['t1']['paused_reason']), (1, 'child cancelled: ' + ids[2]))   # still paused
        offered = quest_options.for_card('t1', paths.STATE, tasks['t1'], tasks, self.cfg, NOW + 90)['options']
        self.assertEqual([(o['code'], o['default']) for o in offered], [('add_replacement', True), ('cancel', False)])
        acts = self._choose('add_replacement', NOW + 120)                         # the retry resumes, no second card
        self.assertIn(('t1', 'resume', 'children'), [(a['id'], a['action'], a['step']) for a in acts])
        tasks = {t['id']: t for t in json.load(open(self.backlog))['tasks']}
        self.assertEqual([t['id'] for t in tasks.values() if t.get('replaces') == ids[2]], new)
        self.assertEqual(tasks['t1']['children'], [ids[0], ids[1], new[0]])
        self.assertEqual((qr.load('t1')['step'], qr.load('t1')['children']), ('children', [ids[0], ids[1], new[0]]))

    def test_replacement_after_a_detach_cut_off_before_its_backlog_write_still_waits(self):
        self.planned(2)
        d = json.load(open(self.backlog))
        kids = [t for t in d['tasks'] if t.get('parent') == 't1']
        kids[0]['status'] = 'done'
        json.dump(d, open(self.backlog, 'w'))
        ids = [t['id'] for t in kids]
        self._cancel(ids[1], NOW)
        path = qr._path('t1', ('parked',))
        st = json.load(open(path))
        json.dump(dict(st, children=ids[:1]), open(path, 'w'))                # detach wrote the run record, then stopped
        self._choose('add_replacement', NOW + 60)
        tasks = {t['id']: t for t in json.load(open(self.backlog))['tasks']}
        new = next(t['id'] for t in tasks.values() if t.get('replaces') == ids[1])
        self.assertEqual(qr.load('t1')['children'], [ids[0], new])
        self.assertEqual(tasks[new]['status'], 'todo')
        self.assertIsNone(self.step(self.h, now=NOW + 120))                       # waits on the replacement, no final
        self.assertNotIn('final-start', [h.get('event') for h in qr.load('t1')['history']])

    def test_detach_after_an_interrupted_replacement_drops_the_unwritten_child(self):
        self.planned(2)
        d = json.load(open(self.backlog))
        kids = [t for t in d['tasks'] if t.get('parent') == 't1']
        kids[0]['status'] = 'done'
        json.dump(d, open(self.backlog, 'w'))
        first, cancelled = [t['id'] for t in kids]
        self._cancel(cancelled, NOW)
        path = qr._path('t1', ('parked',))
        st = json.load(open(path))
        replacement = quest_requests.child_id('t1', 'replace', cancelled)
        json.dump(dict(st, children=[first, replacement]), open(path, 'w'))  # the Backlog write never happened

        self._choose('detach_cancelled', NOW + 60)

        self.assertEqual(self.backlog_task()['children'], [first])
        self.assertEqual(qr.load('t1')['children'], [first])
        self.step(self.h, now=NOW + 120)
        self.assertIn('final-start', [h.get('event') for h in qr.load('t1')['history']])


if __name__ == '__main__':
    unittest.main()
