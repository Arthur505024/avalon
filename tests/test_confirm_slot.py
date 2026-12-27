"""A card that waits in confirm must not hold a live slot while others queue behind it.
It is parked as waiting for the owner, and rescue leaves it alone; approval resumes at deploy, sending it back undoes the merge."""
import _util  # noqa: F401  replaces HOME first
import json
import os
from unittest import mock

import paths
import quest_board
import quest_requests
import quest_runner as qr
import rescue
import scheduler
from test_confirm_before_deploy import ConfirmState
from test_quest_runner import CONTRACT, NOW, Base, WT, task

VISUAL = dict(CONTRACT, confirm_before_deploy=True, done_when='brighter text; see https://example.test/shot-1.png')
QID = 't1'                      # the card that waits


class ConfirmParks(ConfirmState, Base):
    def waiting(self):
        """Merged and tested on main; the round that enters confirm parks it as waiting for the owner."""
        self.built()
        self.set_state(step='merge', wt=WT, files=['hub-web/quest.html'])
        self.step(task(contract=VISUAL))
        self.finish(QID, 0, 'OK')
        return self.step(task(contract=VISUAL))

    def parked(self):
        return quest_requests._read(qr._path(QID, ('parked',)))

    def scheduler_setup(self):
        cfg = dict(self.cfg, wip=2, wip_live=2)
        for p in (mock.patch.object(scheduler, 'BACKLOG', self.backlog),
                  mock.patch.object(scheduler, 'load_config', return_value=cfg),
                  mock.patch.object(scheduler, 'quota', return_value=({'claude': True}, False, NOW)),
                  mock.patch.object(scheduler, 'quota_gate', return_value=None),
                  mock.patch.object(scheduler, 'taipei_hm', return_value='22:50'),
                  mock.patch.object(scheduler, 'psi', return_value=0),
                  mock.patch.object(scheduler, 'adoptable', return_value=[]),
                  mock.patch.object(scheduler, 'dispatch_running', return_value=[])):
            self.enterContext(p)

    def test_reaching_confirm_parks_as_waiting_for_owner(self):
        a = self.waiting()
        self.assertEqual((a['action'], a['reason_code'], a['needs_owner']), ('park', 'awaiting_confirmation', True))
        self.assertIsNone(qr.load(QID))                                  # not in the folder of running cards
        st = self.parked()
        self.assertEqual((st['step'], st['owner_step'], st['needs_owner'], st['reason_code']), ('parked', 'confirm', True, 'awaiting_confirmation'))
        self.assertEqual((st['merge_sha'], st['wt']), ('2226035', WT))  # the branch and the merge state are kept
        self.assertEqual(st['confirm_links'], ['https://example.test/shot-1.png'])
        self.assertEqual((st['stages'][-1]['step'], st['stages'][-1]['outcome']), ('verify', 'ok'))
        self.assertEqual(self.backlog_task()['status'], 'paused')
        self.assertFalse([l for l in self.launches if 'deploy.sh' in l['sh']])

    def test_holds_no_live_slot_and_two_others_can_run(self):
        visual = task(id='6f34e998', contract=VISUAL, status='running')
        first = task(id='75c55f7d', added=NOW - 10)
        second = task(id='aa000001', added=NOW, contract=dict(CONTRACT, allowed_paths=['other.py']))
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [visual, first, second]}, f)
        qr.save({'id': visual['id'], 'step': 'confirm', 'round': 1, 'history': [], 'merge_sha': '2226035', 'wt': WT})

        self.scheduler_setup()
        first_tick = scheduler.tick(NOW)
        self.assertIn((visual['id'], 'park'), [(a['id'], a['action']) for a in first_tick])
        self.assertIn((first['id'], 'start'), [(a['id'], a['action']) for a in first_tick])
        self.assertIn((second['id'], 'start'), [(a['id'], a['action']) for a in scheduler.tick(NOW + 1)])
        self.assertEqual(qr.active(), [first['id'], second['id']])
        self.assertEqual(quest_requests.parked_wait(paths.STATE, visual['id']), 'awaiting_confirmation')
        board = quest_requests._read(os.path.join(paths.STATE, 'quest-board.json'))
        card, = board['lanes']['parked']
        self.assertEqual((card['id'], card['needs_owner']), (visual['id'], True))

    def test_queued_answer_is_accepted_in_the_tick_that_parks_a_legacy_run(self):
        self.built()
        self.set_state(step='confirm', merge_sha='2226035', wt=WT)
        self.scheduler_setup()
        now = _util.fs_clock()    # request cleanup compares the supplied time with real file modification times
        ok, rid = quest_requests.submit(paths.STATE, 'choose', QID, now=now, option='confirm:deploy')
        self.assertTrue(ok, rid)
        scheduler.tick(now)
        self.assertTrue(quest_requests.status(paths.STATE, rid)['ok'])
        self.assertTrue(self.parked()['needs_owner'])
        scheduler.tick(now + 1)
        self.assertEqual(qr.load(QID)['step'], 'deploy')

    def test_interrupted_park_retries_the_move_without_losing_the_merge(self):
        self.built()
        self.set_state(step='confirm', merge_sha='2226035', wt=WT)
        replace = os.replace

        def fail_park(src, dst):
            if dst == qr._path(QID, ('parked',)):
                raise OSError('cannot move run yet')
            return replace(src, dst)

        with mock.patch.object(os, 'replace', side_effect=fail_park):
            a, = qr.advance_all({QID: task(contract=VISUAL)}, self.cfg, now=NOW)
        self.assertEqual(a['action'], 'wait')
        self.assertTrue(qr.load(QID)['needs_owner'])
        a, = qr.advance_all({QID: task(contract=VISUAL)}, self.cfg, now=NOW + 1)
        self.assertEqual(a['action'], 'park')
        self.assertEqual(self.parked()['merge_sha'], '2226035')
        self.assertEqual([e['event'] for e in self.parked()['history']].count('owner-wait'), 1)

    def test_mothership_keeps_waiting_while_child_needs_confirmation(self):
        self.waiting()
        parent = {'id': 'parent', 'step': 'children', 'round': 1, 'history': [], 'children': [QID]}
        qr.save(parent)
        self.assertIsNone(qr.advance(parent, task('parent'), self.cfg, now=NOW))
        self.assertEqual(qr.load('parent')['step'], 'children')

    def test_board_shows_waiting_for_you_and_rescue_skips(self):
        self.waiting()
        st, t = self.parked(), dict(task(contract=VISUAL), status='paused', paused_reason='awaiting_confirmation: x')
        runs = {QID: ('parked', st)}
        held = quest_board.parked_holders([QID], {QID: t}, runs, {}, NOW)
        self.assertEqual((held[QID]['who'], held[QID]['reason']), ('owner', 'awaiting_confirmation'))
        self.assertEqual(quest_board._reason_short(quest_board._park_reason(t, st, '')), 'waiting for your confirmation')
        self.assertEqual(rescue.classify(st, t)[0], 'owner')
        with mock.patch.object(rescue, 'evaluate') as evaluate:
            self.assertEqual(rescue._tick(NOW, self.cfg, self.backlog, set()), [])
            evaluate.assert_not_called()
        with self.assertRaises(RuntimeError):
            rescue.resume(QID, 'scope', 'owner_request', backlog=self.backlog, cfg=self.cfg)
        self.assertTrue(os.path.exists(qr._path(QID, ('parked',))))

    def request(self, action, **fields):
        now = _util.fs_clock()    # Request cleanup compares the supplied time with real file modification times.
        ok, rid = quest_requests.submit(paths.STATE, action, QID, now=now, **fields)
        self.assertTrue(ok, rid)
        tasks = {QID: self.backlog_task()}
        snap = {'quests': scheduler._quests(tasks.values()), 'running': []}
        acts = quest_requests.process(paths.STATE, snap, self.cfg, tasks, set(), now, self.backlog)
        return quest_requests.status(paths.STATE, rid), acts

    def test_confirm_resumes_at_deploy(self):
        self.waiting()
        result, (row,) = self.request('choose', option='confirm:deploy')
        self.assertTrue(result['ok'])
        self.assertEqual(row['step'], 'confirm')
        self.assertIsNone(qr.load(QID))
        self.assertFalse(self.request('confirm')[0]['ok'])
        a, = qr.advance_all({QID: task(contract=VISUAL)}, self.cfg, now=NOW)
        self.assertEqual(self.backlog_task()['status'], 'todo')
        self.assertFalse(os.path.exists(qr._path(QID, ('parked',))))
        st = qr.load(QID)
        self.assertEqual((a['action'], st['step'], st['merge_sha'], st.get('needs_owner')), ('advance', 'deploy', '2226035', None))
        self.assertEqual(self.step(task(contract=VISUAL))['action'], 'deploy')
        self.assertFalse(self.request('confirm')[0]['ok'])

    def test_send_back_reverts_and_parks_as_before(self):
        self.waiting()
        self.assertFalse(self.request('choose', option='send_back:deploy')[0]['ok'])
        result, _ = self.request('choose', option='send_back:deploy', words='text is too big')
        self.assertTrue(result['ok'])
        a, = qr.advance_all({QID: task(contract=VISUAL)}, self.cfg, now=NOW)
        self.assertEqual(a['action'], 'park')
        self.assertIn('text is too big', a['reason'])
        self.assertIn(['git', '-C', qr.MAIN, 'revert', '--no-edit', '-m', '1', '2226035'], self.cmds)
        self.assertFalse(self.parked().get('needs_owner'))              # after it is sent back it is an ordinary park, not a wait for the owner
        self.assertFalse([l for l in self.launches if 'deploy.sh' in l['sh']])

    def test_other_deploys_still_wait_for_the_parked_visual_change(self):
        self.waiting()
        qr.save({'id': 't2', 'round': 1, 'history': [], 'step': 'deploy', 'files': ['hub-web/x.py']})
        self.assertEqual(qr._unconfirmed(qr.load('t2')), QID)

    def test_any_declared_owner_wait_parks_before_running_its_handler(self):
        self.built()
        self.set_state(step='approve')
        handler = mock.Mock()
        with mock.patch.dict(qr.pipelines.OWNER_WAITS, {'approve': 'awaiting_approval'}), mock.patch.dict(qr.STEPS, {'approve': handler}):
            act = self.step()
        self.assertEqual((act['action'], act['reason_code']), ('park', 'awaiting_approval'))
        self.assertEqual(self.parked()['owner_step'], 'approve')
        handler.assert_not_called()
