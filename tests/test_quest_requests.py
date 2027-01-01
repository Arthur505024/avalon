import _util
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import quest_requests
import quest_runner
import scheduler

server = _util.load('quest_requests_server', f'{_util.CORE}/hub-web/server.py')
NOW = 1796354000


class Base(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.dir = Path(workspace.name)
        self.backlog = str(self.dir / 'tasks.json')
        self.cfg = dict(scheduler.load_config(_util.fixture_config('scheduler.json')), quota_gate=False)     # test_quest_gate covers the quota gate
        self.busy = set()

    def card(self, qid, **extra):
        return {'id': qid, 'title': qid, 'status': 'todo', 'priority': 'P1', 'grade': 'simple', 'added': NOW - 1000 + len(qid),
                'contract': {'done_when': 'x', 'allowed_paths': ['f.py'], 'verify': 'y'}, **extra}

    def load(self, cards, **snap):
        Path(self.backlog).write_text(json.dumps({'tasks': cards}), encoding='utf-8')
        self.tasks = {c['id']: dict(c) for c in cards}
        self.snap = dict({'now': NOW, 'running': [], 'data_at': NOW, 'taipei_hm': '11:00', 'quota_ok': {'claude': True},
                          'unmerged_count': 0, 'psi_cpu': 1, 'psi_mem': 1, 'quests': scheduler._quests(cards)}, **snap)

    def ask(self, action, quest, **kw):
        ok, rid = quest_requests.submit(str(self.dir), action, quest, now=NOW, **kw)
        self.assertTrue(ok, rid)
        return rid

    def run_all(self):
        return quest_requests.process(str(self.dir), self.snap, self.cfg, self.tasks, self.busy, NOW, self.backlog)

    def answer(self, rid):
        return quest_requests.status(str(self.dir), rid)

    def saved(self):
        return {t['id']: t for t in json.loads(Path(self.backlog).read_text())['tasks']}

    def order(self):
        queued = [q for q in self.snap['quests'] if q['state'] == 'queued']
        return [u[0]['id'] for u in scheduler._units(queued)]


class SubmitTest(Base):
    def test_validation_and_pending_then_answer(self):
        for bad in (('fly', 'a', {}), ('start', '../x', {}), ('start', None, {}), ('reorder', 'a', {'where': 'before'}),
                    ('reorder', 'a', {'target': 'b', 'where': 'sideways'}), ('link', 'a', {})):
            self.assertFalse(quest_requests.submit(str(self.dir), bad[0], bad[1], now=NOW, **bad[2])[0], bad)
        rid = self.ask('start', 'a')
        self.assertEqual(self.answer(rid), {'pending': True})
        self.assertIsNone(self.answer('../etc/passwd'))
        self.assertIsNone(self.answer('r1234567890-deadbeef'))
        self.load([self.card('a')])
        with patch.object(quest_runner, 'start', return_value={'id': 'a', 'action': 'start', 'step': 'build', 'reason': 'ok'}):
            self.run_all()
        self.assertTrue(self.answer(rid)['ok'])
        self.assertFalse((self.dir / 'quest-requests' / f'{rid}.json').exists())
        self.assertTrue((self.dir / 'quest-requests' / 'done' / f'{rid}.json').exists())

    def test_too_many_waiting_requests_are_refused(self):
        for _ in range(quest_requests.MAX_PENDING):
            self.ask('pause', 'a')
        ok, msg = quest_requests.submit(str(self.dir), 'pause', 'a', now=NOW)
        self.assertFalse(ok)
        self.assertIn('Too many', msg)


class StartTest(Base):
    def start(self, quota=None, **snap):
        rid = self.ask('start', 'a')
        with patch.object(quest_runner, 'start', return_value={'id': 'a', 'action': 'start', 'step': 'build', 'reason': 'go'}) as run, \
                patch.object(scheduler, 'quota_gate', return_value=quota):
            acts = self.run_all()
        return self.answer(rid), acts, run

    def test_start_refused_when_the_quota_gate_says_no(self):
        self.load([self.card('a')])
        answer, acts, run = self.start(quota='claude 5h window has 5% left, needs 10%')
        self.assertFalse(answer['ok'])
        self.assertIn('5% left', answer['msg'])
        run.assert_not_called()
        self.assertEqual((acts, self.busy), ([], set()))

    def test_start_uses_the_scheduler_gates_and_takes_the_slot(self):
        self.load([self.card('a')])
        answer, acts, run = self.start()
        self.assertTrue(answer['ok'])
        self.assertEqual(answer['undo_s'], 5)
        run.assert_called_once()
        self.assertEqual([a['action'] for a in acts], ['start'])
        self.assertEqual(self.busy, {'a'})
        self.assertEqual(self.snap['running'], [{'id': 'a', 'chain': None}])
        self.assertEqual(self.snap['quests'][0]['state'], 'running')

    def test_refused_moves_say_why_and_start_nothing(self):
        self.enterContext(patch.object(scheduler, 'quiet_window', return_value=('22:30', '01:15')))
        cases = [({'cards': [self.card('a', grade='heavy')]}, 'not live yet'),      # dev is already live
                 ({'cards': [self.card('a', priority='P3')]}, 'P3 only starts'),
                 ({'cards': [self.card('a', contract={})]}, 'contract incomplete'),
                 ({'cards': [self.card('a')], 'snap': {'taipei_hm': '23:00'}}, 'no new work'),
                 ({'cards': [self.card('a')], 'snap': {'data_at': NOW - scheduler.STALE_S - 5}}, 'stale'),
                 ({'cards': [self.card('a')], 'snap': {'quota_ok': {'claude': False}}}, 'quota'),
                 ({'cards': [self.card('a', after=['b']), self.card('b')]}, 'waiting on b'),
                 ({'cards': [self.card('a', status='paused')]}, 'not waiting')]
        for case, expected in cases:
            self.load(case['cards'], **case.get('snap', {}))
            answer, acts, run = self.start()
            self.assertFalse(answer['ok'], expected)
            self.assertIn(expected, answer['msg'])
            run.assert_not_called()
            self.assertEqual((acts, self.busy), ([], set()))

    def test_live_wip_full_refuses(self):
        self.load([self.card('a'), self.card('other')])
        self.busy.add('other')
        self.snap['running'] = [{'id': 'other', 'chain': None}]
        self.snap['quests'][1]['state'] = 'running'
        answer, _, run = self.start()
        self.assertIn('live WIP full', answer['msg'])
        run.assert_not_called()

    def test_board_start_uses_the_stand_in_and_leaves_the_card(self):
        self.load([self.card('a')])
        self.addCleanup(scheduler.FALLBACK.pop, 'a', None)
        scheduler.FALLBACK['a'] = ('grok', 'stale-model', 'stale')
        rid = self.ask('start', 'a')
        seen = {}

        def gate(*a, **k):
            scheduler.FALLBACK['a'] = ('gemini', 'gemini-4-neon', 'claude below its floor')
            return None

        def run(task, cfg, now=None):
            seen['task'] = task
            return {'id': 'a', 'action': 'start', 'step': 'build', 'reason': 'go'}

        with patch.object(scheduler, 'quota_gate', side_effect=gate), patch.object(quest_runner, 'start', side_effect=run):
            acts = self.run_all()
        self.assertTrue(self.answer(rid)['ok'])
        self.assertEqual(seen['task']['contract']['crew'], ['gemini', 'gemini-4-neon'])
        self.assertEqual(seen['task']['contract']['crew_by']['by'], 'scheduler')
        self.assertNotIn('crew', self.tasks['a'].get('contract') or {})
        self.assertIn('built by gemini because claude below its floor', acts[-1]['reason'])

    def test_a_stale_stand_in_is_not_reused(self):
        self.load([self.card('a')])
        self.addCleanup(scheduler.FALLBACK.pop, 'a', None)
        scheduler.FALLBACK['a'] = ('grok', 'stale-model', 'stale')
        rid = self.ask('start', 'a')
        seen = {}

        def run(task, cfg, now=None):
            seen['crew'] = (task.get('contract') or {}).get('crew')
            return {'id': 'a', 'action': 'start', 'step': 'build', 'reason': 'go'}

        with patch.object(scheduler, 'quota_gate', return_value=None), patch.object(quest_runner, 'start', side_effect=run):
            self.run_all()
        self.assertTrue(self.answer(rid)['ok'])
        self.assertIsNone(seen['crew'])

    def test_a_held_start_answers_with_its_reason(self):
        self.load([self.card('a')])
        rid = self.ask('start', 'a')
        with patch.object(scheduler, 'quota_gate', return_value=None), \
                patch.object(quest_runner, 'start', side_effect=quest_runner.QuotaGateHeld('quota gate: claude week full')):
            self.run_all()
        msg = self.answer(rid)['msg']
        self.assertFalse(self.answer(rid)['ok'])
        self.assertIn('quota gate: claude week full', msg)
        self.assertNotIn('Scheduler error', msg)
        self.assertEqual(self.busy, set())

    def test_deploying_card_holds_a_slot_like_the_scheduler(self):
        self.cfg['wip_live'] = 2
        self.load([self.card('a'), self.card('d'), self.card('b')], steps={'d': 'deploy', 'b': 'build'},
                  running=[{'id': 'b', 'chain': None}])
        self.busy.add('b')
        self.snap['quests'][1]['state'], self.snap['quests'][2]['state'] = 'merged', 'running'
        answer, _, run = self.start()
        self.assertEqual(answer['msg'], 'Cannot start: live WIP full: 2/2 running')
        run.assert_not_called()


class OrderTest(Base):
    def test_reorder_pins_order_and_only_changes_the_dragged_card(self):
        self.load([self.card('a'), self.card('bb'), self.card('ccc')])
        self.assertEqual(self.order(), ['a', 'bb', 'ccc'])
        rid = self.ask('reorder', 'ccc', target='a', where='before')
        self.assertEqual([a['action'] for a in self.run_all()], ['reorder'])
        self.assertTrue(self.answer(rid)['ok'])
        self.assertEqual(self.order(), ['ccc', 'a', 'bb'])
        self.assertEqual((self.saved()['ccc']['order'], self.saved()['ccc']['order_pinned']), (1, True))
        self.assertNotIn('order_pinned', self.saved()['a'])
        self.ask('reorder', 'ccc', target='bb', where='after')
        self.run_all()
        self.assertEqual(self.order(), ['a', 'bb', 'ccc'])

    def test_consecutive_drags_keep_every_pinned_card_on_its_own_position(self):
        self.load([self.card('a'), self.card('bb'), self.card('ccc')])
        self.ask('reorder', 'ccc', target='a', where='before')
        self.run_all()
        self.ask('reorder', 'bb', target='ccc', where='before')
        self.run_all()
        self.assertEqual(self.order(), ['bb', 'ccc', 'a'])
        saved = self.saved()
        self.assertEqual((saved['bb']['order'], saved['ccc']['order']), (1, 2))
        self.ask('reorder', 'a', target='bb', where='before')
        self.run_all()
        self.assertEqual(self.order(), ['a', 'bb', 'ccc'])
        orders = [t['order'] for t in self.saved().values() if t.get('order_pinned')]
        self.assertEqual(len(orders), len(set(orders)))

    def test_p0_stays_on_top_and_cannot_be_moved(self):
        self.load([self.card('p0', priority='P0'), self.card('a'), self.card('bb')])
        rid = self.ask('reorder', 'p0', target='bb', where='after')
        self.run_all()
        self.assertIn('P0 always runs first', self.answer(rid)['msg'])
        self.ask('reorder', 'bb', target='p0', where='before')
        self.run_all()
        self.assertEqual(self.order(), ['p0', 'bb', 'a'])

    def test_a_chain_moves_as_a_whole_and_same_chain_drops_are_refused(self):
        self.load([self.card('a'), self.card('x1', chain='ch'), self.card('x2', chain='ch', after=['x1'])])
        same = self.ask('reorder', 'x2', target='x1', where='before')
        self.run_all()
        self.assertIn('same chain', self.answer(same)['msg'])
        self.ask('reorder', 'x2', target='a', where='before')
        self.run_all()
        self.assertEqual((self.saved()['x1']['order'], self.saved()['x2']['order']), (1, 1))
        self.assertEqual(self.order()[0], 'x1')

    def test_unknown_and_non_queued_targets_are_refused(self):
        self.load([self.card('a'), self.card('b', status='paused')])
        for quest, target in (('a', 'b'), ('a', 'a'), ('b', 'a')):
            rid = self.ask('reorder', quest, target=target, where='before')
            self.run_all()
            self.assertFalse(self.answer(rid)['ok'], (quest, target))


class LinkAndPauseTest(Base):
    def test_link_makes_the_card_wait_for_the_tail_of_the_target_chain(self):
        self.load([self.card('a'), self.card('bb'), self.card('ccc')])
        rid = self.ask('link', 'bb', target='a')
        self.run_all()
        self.assertTrue(self.answer(rid)['ok'])
        saved = self.saved()
        self.assertEqual((saved['bb']['after'], saved['bb']['chain'], saved['a']['chain']), (['a'], 'a', 'a'))
        self.ask('link', 'ccc', target='a')
        self.run_all()
        self.assertEqual(self.saved()['ccc']['after'], ['bb'])
        self.assertEqual(self.order(), ['a'])           # the chain is one unit; only its first card can start

    def test_link_keeps_the_ids_written_on_the_card(self):
        """a was taken over by n: the card waits for n, but a stays on it, so that it counts again when it is reopened."""
        self.load([self.card('a', status='done', closed_as='merged_into', closed_into='n'), self.card('n'), self.card('t'),
                   self.card('f', after=['a'])])
        rid = self.ask('link', 'f', target='t')
        self.run_all()
        self.assertTrue(self.answer(rid)['ok'])
        self.assertEqual(self.saved()['f']['after'], ['a', 't'])
        self.assertEqual(next(q for q in self.snap['quests'] if q['id'] == 'f')['after'], ['n', 't'])

    def linked_to(self, cards, target):
        self.load([*cards, self.card('f')])
        rid = self.ask('link', 'f', target=target)
        self.run_all()
        self.assertTrue(self.answer(rid)['ok'], self.answer(rid))
        return self.saved()['f']['after']

    def test_link_finds_the_end_of_a_chain_with_closed_cards(self):
        gone = dict(status='done', closed_as='merged_into', closed_into='n', chain='a')
        n, b = self.card('n', status='done'), self.card('b', chain='a', after=['a'])
        self.assertEqual(self.linked_to([b, self.card('a', **gone), n], 'b'), ['b'])
        self.assertEqual(self.order(), ['b'])                   # f does not start before b
        # a closed card in the middle or at the end, and a finished one that nothing comes after
        x = self.card('x', chain='a')
        self.assertEqual(self.linked_to([b, self.card('a', after=['x'], **gone), n, x], 'b'), ['b'])
        self.assertEqual(self.linked_to([x, b, self.card('a', after=['x'], **gone), n], 'x'), ['b'])
        self.assertEqual(self.linked_to([x, self.card('a', after=['x'], **gone), n], 'x'), ['x'])
        self.assertEqual(self.linked_to([x, self.card('d', status='done', chain='a')], 'x'), ['x'])

    def test_a_start_from_the_board_notes_the_card_that_took_over(self):
        self.load([self.card('a', status='done', closed_as='merged_into', closed_into='n'), self.card('n', status='done'), self.card('f', after=['a'])])
        move = quest_requests._Move(self.snap, self.cfg, self.tasks, self.busy, NOW, self.backlog, str(self.dir))
        def start(task, cfg, now):
            quest_runner.save({'id': 'f', 'step': 'build'})
            return {'id': 'f', 'action': 'start', 'step': 'build', 'reason': 'go'}
        self.addCleanup(lambda: os.path.exists(p := quest_runner._path('f')) and os.remove(p))
        with patch.object(quest_runner, 'start', side_effect=start):
            self.assertTrue(move.start({'quest': 'f'})[0])
        self.assertEqual(quest_runner.load('f')['built_on'], {'a': 'n'})

    def test_an_edit_keeps_the_card_that_took_over_as_the_predecessor_of_this_tick(self):
        self.load([self.card('a', status='done', closed_as='merged_into', closed_into='n'), self.card('n', status='done'),
                   self.card('x', status='done', closed_as='cancelled'), self.card('f', after=['a', 'x'])])
        move = quest_requests._Move(self.snap, self.cfg, self.tasks, self.busy, NOW, self.backlog, str(self.dir))
        move.apply({'f': {'after': ['a']}})                     # as when a cancelled child is taken out of the plan
        self.assertEqual((self.saved()['f']['after'], move.by_id['f']['after']), (['a'], ['n']))
        with patch.object(quest_runner, 'start', return_value={'id': 'f', 'action': 'start', 'step': 'build', 'reason': 'go'}):
            ok, msg, _ = move.start({'quest': 'f'})
        self.assertTrue(ok, msg)

    def test_link_refuses_loops_self_and_cards_already_in_a_chain(self):
        self.load([self.card('p'), self.card('q', after=['p']), self.card('r', chain='c1'), self.card('s')])
        answers = {}
        for name, quest, target in (('loop', 'p', 'q'), ('self', 's', 's'), ('chained', 'r', 's'), ('gone', 's', 'zzz')):
            answers[name] = self.ask('link', quest, target=target)
        self.run_all()
        self.assertEqual({k: self.answer(v)['ok'] for k, v in answers.items()}, {k: False for k in answers})
        self.assertIn('wait on each other', self.answer(answers['loop'])['msg'])
        self.assertEqual(self.saved()['p'].get('after'), None)

    def test_pause_a_waiting_card_marks_it_paused(self):
        self.load([self.card('a')])
        rid = self.ask('pause', 'a')
        self.assertEqual([a['action'] for a in self.run_all()], ['pause'])
        self.assertTrue(self.answer(rid)['ok'])
        self.assertEqual((self.saved()['a']['status'], self.snap['quests'][0]['state']), ('paused', 'parked'))

    def test_pause_a_running_card_kills_and_parks_its_run(self):
        self.load([self.card('a')])
        self.busy.add('a')
        self.snap['running'] = [{'id': 'a', 'chain': None}]
        self.snap['quests'][0]['state'] = 'running'
        rid = self.ask('pause', 'a')
        with patch.object(quest_runner, 'load', return_value={'id': 'a', 'pid': _util.NO_PID + 4242}), \
                patch.object(quest_runner, 'stop', return_value=True) as kill, \
                patch.object(quest_runner, 'park', return_value={'id': 'a', 'action': 'park', 'step': 'parked', 'reason': 'x'}) as park:
            acts = self.run_all()
        kill.assert_called_once_with(_util.NO_PID + 4242)
        self.assertEqual(park.call_args.args[1], 'paused by the owner')
        self.assertEqual([a['action'] for a in acts], ['park'])
        self.assertTrue(self.answer(rid)['ok'])
        self.assertEqual((self.busy, self.snap['running']), (set(), []))

    def test_pause_frees_its_slot_for_a_start_in_the_same_tick(self):
        self.cfg['wip_live'] = 2
        self.load([self.card('r'), self.card('s'), self.card('q')], steps={'r': 'build', 's': 'build'},
                  running=[{'id': 'r', 'chain': None}, {'id': 's', 'chain': None}])
        self.busy.update({'r', 's'})
        self.snap['quests'][0]['state'], self.snap['quests'][1]['state'] = 'running', 'running'
        pause = quest_requests.submit(str(self.dir), 'pause', 'r', now=NOW)[1]
        start = quest_requests.submit(str(self.dir), 'start', 'q', now=NOW + 1)[1]
        with patch.object(quest_runner, 'load', return_value={'id': 'r', 'pid': _util.NO_PID + 4242, 'step': 'build'}), \
                patch.object(quest_runner, 'stop', return_value=True), \
                patch.object(quest_runner, 'park', return_value={'id': 'r', 'action': 'park', 'step': 'parked', 'reason': 'x'}), \
                patch.object(quest_runner, 'start', return_value={'id': 'q', 'action': 'start', 'step': 'build', 'reason': 'go'}), \
                patch.object(scheduler, 'quota_gate', return_value=None):
            self.run_all()
        self.assertTrue(self.answer(pause)['ok'])
        self.assertEqual(self.answer(start)['msg'], 'Started: the build is running')
        self.assertEqual(scheduler.live_slots(self.snap['running'], self.snap['steps'], self.tasks), 2)

    def test_pause_that_cannot_stop_the_agent_fails_and_keeps_the_slot(self):
        self.load([self.card('a')])
        self.busy.add('a')
        self.snap['running'] = [{'id': 'a', 'chain': None}]
        self.snap['quests'][0]['state'] = 'running'
        rid = self.ask('pause', 'a')
        with patch.object(quest_runner, 'load', return_value={'id': 'a', 'pid': _util.NO_PID + 4242}), \
                patch.object(quest_runner, 'stop', return_value=False), patch.object(quest_runner, 'park') as park:
            self.run_all()
        park.assert_not_called()
        self.assertFalse(self.answer(rid)['ok'])
        self.assertEqual((self.busy, len(self.snap['running']), self.snap['quests'][0]['state']), ({'a'}, 1, 'running'))

    def test_pause_really_ends_a_live_process_group(self):
        import subprocess
        import time
        proc = subprocess.Popen(['bash', '-c', 'sleep 60 & wait'], start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and os.killpg(proc.pid, 9))
        time.sleep(0.2)
        self.load([self.card('a')])
        self.busy.add('a')
        self.snap['running'] = [{'id': 'a', 'chain': None}]
        self.snap['quests'][0]['state'] = 'running'
        rid = self.ask('pause', 'a')
        with patch.object(quest_runner, 'load', return_value={'id': 'a', 'pid': proc.pid}), \
                patch.object(quest_runner, 'park', return_value={'id': 'a', 'action': 'park', 'step': 'parked', 'reason': 'x'}):
            self.run_all()
        self.assertTrue(self.answer(rid)['ok'])
        self.assertFalse(quest_runner._group_alive(proc.pid))

    def test_pause_after_review_is_refused_so_verify_and_revert_still_run(self):
        for step in ('merge', 'verify', 'deploy'):
            self.load([self.card('a')])
            self.busy.add('a')
            self.snap['running'] = [{'id': 'a', 'chain': None}]
            self.snap['quests'][0]['state'] = 'running'
            rid = self.ask('pause', 'a')
            with patch.object(quest_runner, 'load', return_value={'id': 'a', 'pid': _util.NO_PID + 4242, 'step': step}), \
                    patch.object(quest_runner, 'stop') as kill, patch.object(quest_runner, 'park') as park:
                self.run_all()
            self.assertFalse(self.answer(rid)['ok'], step)
            self.assertIn(step, self.answer(rid)['msg'])
            kill.assert_not_called()
            park.assert_not_called()
            self.assertEqual(self.busy, {'a'})

    def test_status_finds_the_answer_when_the_request_is_archived_between_the_two_checks(self):
        rid = self.ask('start', 'a')
        root = self.dir / 'quest-requests'
        real_exists = os.path.exists

        def archived_then_answered(path):                      # the scheduler finishes right after status() looked for the result
            if str(path) == str(root / f'{rid}.json') and real_exists(path):
                quest_requests._write(str(root / 'results' / f'{rid}.json'), {'id': rid, 'ok': True, 'msg': 'Started'})
                (root / 'done').mkdir(exist_ok=True)
                os.replace(path, root / 'done' / f'{rid}.json')
                return False
            return real_exists(path)
        with patch.object(quest_requests.os.path, 'exists', side_effect=archived_then_answered):
            self.assertTrue(self.answer(rid)['ok'])

    def test_pause_without_a_run_record_is_refused(self):
        self.load([self.card('a')])
        self.snap['quests'][0]['state'] = 'running'
        rid = self.ask('pause', 'a')
        with patch.object(quest_runner, 'load', return_value=None), patch.object(quest_runner, 'park') as park:
            self.run_all()
        self.assertFalse(self.answer(rid)['ok'])
        park.assert_not_called()


class SafetyTest(Base):
    def test_expired_unknown_and_corrupt_requests_get_answers_and_change_nothing(self):
        self.load([self.card('a')])
        old = quest_requests.submit(str(self.dir), 'pause', 'a', now=NOW - quest_requests.EXPIRE_S - 5)[1]
        unknown = self.ask('pause', 'ghost')
        root = self.dir / 'quest-requests'
        (root / 'r1796354000999-0badc0de.json').write_text('{not json', encoding='utf-8')
        self.assertEqual(self.run_all(), [])
        self.assertIn('Expired', self.answer(old)['msg'])
        self.assertIn('Unknown QUEST', self.answer(unknown)['msg'])
        self.assertFalse(self.answer('r1796354000999-0badc0de')['ok'])
        self.assertEqual(self.saved()['a']['status'], 'todo')
        self.assertEqual([p.name for p in root.glob('*.json')], [])

    def test_a_request_that_already_has_an_answer_is_not_run_twice(self):
        self.load([self.card('a')])
        rid = self.ask('start', 'a')
        result = self.dir / 'quest-requests' / 'results'
        result.mkdir()
        (result / f'{rid}.json').write_text(json.dumps({'id': rid, 'ok': True, 'msg': 'first'}), encoding='utf-8')
        with patch.object(quest_runner, 'start') as run:
            self.run_all()
        run.assert_not_called()
        self.assertEqual(self.answer(rid)['msg'], 'first')

    def test_one_failing_request_does_not_stop_the_next(self):
        self.load([self.card('a'), self.card('bb')])
        first, second = self.ask('start', 'a'), self.ask('pause', 'bb')
        with patch.object(quest_runner, 'start', side_effect=OSError('boom')):
            self.run_all()
        self.assertEqual((self.answer(first)['ok'], self.answer(second)['ok']), (False, True))
        self.assertIn('Scheduler error', self.answer(first)['msg'])

    def test_old_answers_are_pruned(self):
        self.load([self.card('a')])
        rid = self.ask('pause', 'a')
        self.run_all()
        for path in (self.dir / 'quest-requests').rglob('*.json'):
            os.utime(path, (NOW, NOW))
        quest_requests.process(str(self.dir), self.snap, self.cfg, self.tasks, self.busy, NOW + quest_requests.KEEP_S + 100, self.backlog)
        self.assertIsNone(self.answer(rid))

    def test_scheduler_tick_calls_process_inside_try(self):
        import inspect
        source = inspect.getsource(scheduler.tick)
        before = source.index('import quest_requests')
        self.assertIn('try:', source[before - 250:before])
        self.assertIn('except Exception', source[before:before + 500])


class OwnerTest(Base):
    def live(self, qid='a', **extra):
        self.write_run(qid)
        return self.card(qid, status='done', **extra)

    def write_run(self, qid):
        path = self.dir / 'quest-runs' / 'done' / f'{qid}.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'id': qid, 'round': 2, 'history': []}))

    def can(self, qid):
        where = 'done' if (self.dir / 'quest-runs' / 'done' / f'{qid}.json').exists() else None
        return quest_requests.owner_actions(self.saved()[qid], where)

    def test_confirm_a_live_card_once(self):
        self.load([self.live()])
        self.assertEqual(self.can('a'), {'can_confirm': True, 'can_send_back': True})
        rid = self.ask('confirm', 'a')
        self.run_all()
        self.assertTrue(self.answer(rid)['ok'])
        self.assertEqual((self.saved()['a']['confirmed_at'], self.saved()['a']['status']), (NOW, 'done'))   # closed, not left waiting
        self.assertEqual(self.can('a'), {'can_confirm': False, 'can_send_back': False})
        again = [self.ask('confirm', 'a'), self.ask('send_back', 'a', words='redo')]
        self.run_all()
        self.assertEqual([self.answer(r)['ok'] for r in again], [False, False])
        self.assertIn('already confirmed', self.answer(again[0])['msg'])

    def test_cards_that_are_not_live_are_refused_and_unchanged(self):
        cards = [self.card('q'), self.card('r', status='running'), self.card('p', status='paused'),
                 self.live('x', closed_as='expired'), self.card('n', status='done')]      # n: done but no run record
        for c in cards[:3]:
            self.write_run(c['id'])
        self.load(cards)
        before = Path(self.backlog).read_text()
        rids = [self.ask(action, c['id'], **({'words': 'no'} if action == 'send_back' else {}))
                for c in cards for action in ('confirm', 'send_back')]
        self.run_all()
        for rid in rids:
            self.assertFalse(self.answer(rid)['ok'], rid)
            self.assertIn('Cannot', self.answer(rid)['msg'])
        self.assertEqual(Path(self.backlog).read_text(), before)

    def test_send_back_needs_words(self):
        for words in (None, '', '   ', 'x' * 501):
            ok, msg = quest_requests.submit(str(self.dir), 'send_back', 'a', now=NOW, words=words)
            self.assertFalse(ok, words)
        self.assertTrue(quest_requests.submit(str(self.dir), 'send_back', 'a', now=NOW, words=' ' + 'x' * 500 + ' ')[0])

    def test_send_back_requeues_with_his_words(self):
        import quest_board
        self.load([self.live(origin_words=['first ask'], confirmed_at=None, sent_back=1)])
        rid = self.ask('send_back', 'a', words='  按鈕還是歪的  ')
        self.run_all()
        self.assertTrue(self.answer(rid)['ok'], self.answer(rid))
        card = self.saved()['a']
        self.assertEqual(card['status'], 'todo')
        self.assertNotIn('confirmed_at', card)
        self.assertEqual(card['sent_back'], 2)
        self.assertEqual(card['origin_words'][0], 'first ask')
        self.assertRegex(card['origin_words'][-1], r'^退回 \d{4}-\d{2}-\d{2}：按鈕還是歪的$')
        self.assertFalse((self.dir / 'quest-runs' / 'done' / 'a.json').exists())
        self.assertEqual(len(list((self.dir / 'quest-runs' / 'sent-back').glob('a-*.json'))), 1)
        quest = scheduler._quests([card])[0]
        self.assertEqual(quest['state'], 'queued')
        self.assertNotIn('a', quest_board._runs(self.dir / 'quest-runs'))
        self.assertEqual(quest_board._stage(quest, None, {}, None)[0], 'queued')
        self.assertEqual(self.tasks['a']['status'], 'todo')
        self.assertEqual(next(q for q in self.snap['quests'] if q['id'] == 'a')['state'], 'queued')

    def test_checked_under_the_lock_no_secret_failed_write_keeps_the_run_and_a_parent_replans(self):
        import nightly
        token = 'ghp_' + 'A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8'
        self.assertFalse(quest_requests.submit(str(self.dir), 'send_back', 'a', now=NOW, words=f'use {token}')[0])
        self.load([self.live(), self.live('b'), self.live('h', children=['c1'])])
        Path(self.backlog).write_text(Path(self.backlog).read_text().replace('"done"', '"todo"', 1))   # site reopened a
        rids = [self.ask('confirm', 'a'), self.ask('send_back', 'b', words='redo')]
        before = Path(self.backlog).read_text()
        with patch.object(nightly, 'wjson', side_effect=OSError('disk full')):
            self.run_all()
        self.assertEqual([self.answer(r)['ok'] for r in rids], [False, False])
        self.assertEqual((Path(self.backlog).read_text(), self.can('b')['can_send_back']), (before, True))
        rid = self.ask('send_back', 'h', words='redo')
        self.run_all()
        self.assertTrue(self.answer(rid)['ok'])
        self.assertEqual((self.saved()['h'].get('children'), self.saved()['h']['children_before']), (None, ['c1']))
        self.assertIsNone(scheduler.live_gate(self.saved()['h'], {'live_grades': ['simple']}, 0))


class CancelResumeChooseTest(Base):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {'AVALON_STATE': str(self.dir)}))

    def act(self, action, quest, at=NOW, **kw):
        rid = self.ask(action, quest, who='arthur', **kw)
        with patch.object(quest_requests.time, 'time', return_value=at):
            acts = quest_requests.process(str(self.dir), self.snap, self.cfg, self.tasks, self.busy, at, self.backlog)
        return self.answer(rid), acts

    def test_cancel_records_who_and_undo_restores_within_ten_minutes(self):
        self.load([self.card('a', status='paused', paused_reason='x'), self.card('m', status='done')])
        got, acts = self.act('cancel', 'a', words='not needed')
        a = self.saved()['a']
        self.assertEqual((got['undo_s'], a['status'], scheduler._quests([a])[0]['state'], a['cancelled']['by'], a['cancelled']['reason'],
                          acts[0]['actor'], acts[0]['why']), (600, 'done', 'cancelled', 'arthur', 'not needed', 'arthur', 'not needed'))
        self.assertFalse(self.act('cancel', 'm')[0]['ok'])                                      # merged: refused
        self.assertEqual([self.act('undo_cancel', 'a', at=NOW + t)[0]['ok'] for t in (601, 599)], [False, True])
        self.assertEqual((self.saved()['a']['status'], self.saved()['a']['paused_reason'], self.saved()['a'].get('closed_as')), ('paused', 'x', None))

    def test_cancel_a_running_card_pauses_first_and_a_mothership_needs_a_choice(self):
        self.load([self.card('r'), self.card('p', children=['c1', 'c2']), self.card('c1', parent='p'), self.card('c2')])
        self.snap['quests'][0]['state'] = 'running'
        with patch.object(quest_runner, 'load', return_value={'id': 'r', 'pid': 1, 'step': 'verify'}):
            self.assertIn('Cannot cancel', self.act('cancel', 'r')[0]['msg'])                   # already merged
        run = {'id': 'r', 'pid': 1, 'step': 'merge', 'round': 1, 'history': [{'step': 'build'}]}
        parked = self.dir / 'quest-runs' / 'parked' / 'r.json'
        parked.parent.mkdir(parents=True)

        def park(run, reason, now):
            parked.write_text(json.dumps(dict(run, step='parked', pid=None)))
            return {'id': 'r', 'action': 'park', 'step': 'parked', 'reason': reason}

        with patch.object(quest_runner, 'load', return_value=run), \
                patch.object(quest_runner, 'stop', return_value=True) as stop, \
                patch.object(quest_runner, 'park', side_effect=park):
            self.assertTrue(self.act('cancel', 'r')[0]['ok'])
        stop.assert_called_once()
        self.assertEqual(self.saved()['r']['closed_as'], 'cancelled')
        self.assertTrue(self.act('choose', 'r', option='undo_cancel')[0]['ok'])
        self.assertEqual(json.loads(parked.parent.parent.joinpath('r.json').read_text())['step'], 'build')
        self.assertEqual(self.saved()['r']['status'], 'todo')
        self.assertIn('child cards', self.act('cancel', 'p')[0]['msg'])
        self.assertTrue(self.act('cancel', 'p', children='detach')[0]['ok'])
        self.assertEqual((self.saved()['c1']['status'], self.saved()['c1'].get('parent')), ('todo', None))
        self.assertNotIn('children', self.saved()['p'])
        self.act('undo_cancel', 'p')
        self.assertEqual(self.saved()['c1']['parent'], 'p')
        self.assertEqual(self.saved()['p']['children'], ['c1', 'c2'])
        self.assertNotIn('parent', self.saved()['c2'])
        self.assertTrue(self.act('cancel', 'p', children='cancel')[0]['ok'])
        self.assertEqual({s.get('closed_as') for i, s in self.saved().items() if i != 'r'}, {'cancelled'})
        self.assertFalse(self.act('undo_cancel', 'c1')[0]['ok'])
        self.assertTrue(self.act('undo_cancel', 'p')[0]['ok'])
        self.assertTrue(all(self.saved()[i]['status'] == 'todo' for i in ('p', 'c1', 'c2')))
        with patch.object(quest_runner, 'load', return_value=None):             # one child of a live mothership: it is paused too
            got = self.act('cancel', 'c1')[0]
        self.assertTrue(got['ok'], got)
        self.assertIn('p paused', got['msg'])
        self.assertEqual((self.saved()['p']['status'], self.saved()['p']['paused_reason'], self.saved()['c1']['closed_as']),
                         ('paused', 'child cancelled: c1', 'cancelled'))
        self.assertTrue(self.act('undo_cancel', 'c1')[0]['ok'])
        self.assertEqual((self.saved()['p']['status'], self.saved()['p'].get('paused_reason'), self.saved()['c1']['status']),
                         ('todo', None, 'todo'))

    def test_cancel_one_child_pauses_a_mothership_in_final_and_refuses_in_merge(self):
        self.load([self.card('p', children=['c']), self.card('c', parent='p', status='paused', paused_reason='x')],
                  steps={'p': 'final'})
        folder = self.dir / 'quest-runs'
        (folder / 'parked').mkdir(parents=True)
        run = {'id': 'p', 'step': 'merge', 'pid': _util.NO_PID + 77, 'children': ['c'], 'kind': 'heavy', 'history': [{'step': 'plan'}]}
        with patch.object(quest_runner, 'load', return_value=run):
            self.assertIn('Cannot cancel', self.act('cancel', 'c')[0]['msg'])
        self.assertEqual(self.saved()['c']['status'], 'paused')
        run['step'] = 'final'
        self.snap['quests'][0]['state'] = 'children'             # the scheduler shows a mothership in final as 'children'
        def park(st, reason, now):
            (folder / 'parked' / 'p.json').write_text(json.dumps(dict(st, step='parked', pid=None)))
            return {'id': 'p', 'action': 'park', 'step': 'parked', 'reason': reason}
        real_try, writes = quest_requests._Move._try, []
        def crash(move, edits, ids):                             # dies after the mothership is paused, before the child is cancelled
            writes.append(ids)
            if len(writes) == 2:
                raise KeyboardInterrupt
            return real_try(move, edits, ids)
        rid = self.ask('cancel', 'c', who='arthur')
        with patch.object(quest_runner, 'load', return_value=run), patch.object(quest_runner, 'park', side_effect=park), \
                patch.object(quest_runner, 'stop', return_value=True) as stop, patch.object(quest_requests._Move, '_try', crash), \
                patch.object(quest_requests.time, 'time', return_value=NOW), self.assertRaises(KeyboardInterrupt):
            self.run_all()
        stop.assert_called_once_with(_util.NO_PID + 77)
        self.assertEqual(self.saved()['p']['status'], 'paused')
        self.load(list(self.saved().values()))                   # the retry sees the mothership already paused
        with patch.object(quest_runner, 'load', return_value=None), patch.object(quest_requests.time, 'time', return_value=NOW):
            acts = self.run_all()
        self.assertTrue(self.answer(rid)['ok'], self.answer(rid))
        self.assertEqual([(a['id'], a['action']) for a in acts], [('c', 'cancel'), ('p', 'pause')])
        self.assertEqual(self.saved()['p']['paused_reason'], 'child cancelled: c')
        self.assertNotIn('held_by_cancel', self.saved()['p'])
        with patch.object(scheduler, 'live_slots', return_value=99):                 # its slot was taken meanwhile
            self.assertTrue(self.act('undo_cancel', 'c')[0]['ok'])
        self.assertEqual(json.loads((folder / 'p.json').read_text())['step'], 'final')
        self.assertEqual((self.saved()['c']['paused_reason'], self.saved()['p'].get('paused_reason')), ('x', None))

    def test_resume_a_parked_card_at_the_option_step_and_an_owner_paused_card(self):
        run = {'id': 'a', 'step': 'parked', 'wt': 'work', 'round': 2, 'allowed': ['*'], 'refreshed': True,
               'history': [{'step': 'scope'}, {'event': 'park', 'cause': 'test_fail'}]}
        os.makedirs(self.dir / 'quest-runs' / 'parked')
        (self.dir / 'quest-runs' / 'parked' / 'a.json').write_text(json.dumps(run))
        self.load([self.card('a', status='paused', paused_reason='test still failing'),
                   self.card('b', status='paused', paused_reason='Paused by Arthur')])
        self.assertTrue((got := self.act('resume', 'a'))[0]['ok'], got)
        st = json.loads((self.dir / 'quest-runs' / 'a.json').read_text())
        self.assertEqual((st['step'], st['history'][-1]['cause'], st['history'][-1]['actor']), ('scope', 'flaky_check', 'arthur'))
        self.assertTrue(st['strict_scope'])
        self.assertNotIn('allowed', st)
        self.assertNotIn('refreshed', st)
        runner = Mock()
        runner.active.return_value = ['a']
        runner.load.return_value = st
        runner.scope_check.return_value = ('outside scope', ['other.py'])
        scheduler._check_resumed_scope(runner, self.tasks, NOW)
        runner.scope_check.assert_called_once_with(st, ['f.py'])
        runner.park.assert_called_once()
        runner.scope_check.return_value = (None, ['f.py'])
        runner._locked.return_value = [('f.py', 'protected')]
        scheduler._check_resumed_scope(runner, self.tasks, NOW)
        self.assertIn('locked area', runner.park.call_args.args[1])
        self.assertEqual([(x['action'], x['actor']) for x in got[1]], [('resume', 'arthur'), ('resume-backlog', 'arthur')])
        self.assertEqual((self.act('resume', 'b')[0]['ok'], self.saved()['b']['status']), (True, 'todo'))

    def test_undo_returns_running_mothership_to_its_existing_plan(self):
        self.load([self.card('p', children=['c']), self.card('c', parent='p')], steps={'p': 'children'})
        folder = self.dir / 'quest-runs'
        (folder / 'parked').mkdir(parents=True)
        run = {'id': 'p', 'step': 'children', 'children': ['c'], 'kind': 'heavy', 'history': [{'step': 'plan'}]}
        def park(*args):
            (folder / 'parked' / 'p.json').write_text(json.dumps(dict(run, step='parked')))
            return {'id': 'p', 'action': 'park'}
        with patch.object(quest_runner, 'load', return_value=run), patch.object(quest_runner, 'park', side_effect=park):
            self.assertTrue(self.act('cancel', 'p', children='detach')[0]['ok'])
        self.assertTrue(self.act('undo_cancel', 'p')[0]['ok'])
        restored = json.loads((folder / 'p.json').read_text())
        self.assertEqual((restored['step'], restored['children']), ('children', ['c']))

    def test_choose_applies_only_an_offered_option(self):
        self.load([self.card('a', status='paused', paused_reason='chain predecessor b parked', after=['b']),
                   self.card('b', status='paused', paused_reason='x')])
        self.assertIn('not offered', self.act('choose', 'a', option='resume:scope:other')[0]['msg'])
        got, acts = self.act('choose', 'a', option='edit_contract')
        self.assertEqual((got['ok'], acts[0]['action'], acts[0]['actor']), (True, 'edit_contract', 'arthur'))
        self.act('choose', 'a', option='remove_dependency:b')
        self.assertEqual((self.saved()['a']['after'], self.saved()['a']['status']), ([], 'todo'))
        self.load([self.card('d')])
        (self.dir / 'quest-runs').mkdir(exist_ok=True)
        (self.dir / 'quest-runs' / 'd.json').write_text(json.dumps({'id': 'd', 'step': 'confirm'}))
        got, acts = self.act('choose', 'd', option='send_back:deploy', words='Fix the layout')
        self.assertTrue(got['ok'])
        ans = json.loads(Path(quest_runner.confirm_file('d', str(self.dir))).read_text())
        self.assertEqual((ans['answer'], ans['reason'], acts[0]['actor']), ('reject', 'Fix the layout', 'arthur'))
        self.assertFalse(self.act('choose', 'd', option='confirm:deploy')[0]['ok'])

    def test_ordinary_confirmation_validates_words_and_records_the_actor(self):
        self.load([self.card('a', status='review'), self.card('b', status='review'), self.card('c', status='review')])
        self.assertFalse(self.act('choose', 'a', option='confirm:deploy')[0]['ok'])
        got, acts = self.act('choose', 'a', option='confirm:owner')
        self.assertTrue(got['ok'])
        self.assertEqual((acts[0]['actor'], acts[0]['why']), ('arthur', 'confirm:owner'))
        self.assertEqual(self.saved()['a']['confirmed_at'], NOW)
        self.assertTrue(self.act('choose', 'b', option='reject:owner')[0]['ok'])
        self.assertEqual((self.saved()['b']['status'], self.saved()['b']['paused_reason']), ('paused', 'rejected by the owner'))
        self.assertFalse(self.act('choose', 'c', option='send_back:owner')[0]['ok'])
        self.assertTrue(self.act('choose', 'c', option='send_back:owner', words='Check the brief')[0]['ok'])
        self.assertEqual((self.saved()['c']['status'], self.saved()['c']['origin_words']), ('todo', ['Check the brief']))

    def test_chain_rescue_keeps_cancelled_cards_closed(self):
        import rescue
        self.load([self.card('p', status='done', closed_as='cancelled'),
                   self.card('c', status='paused', paused_reason='chain predecessor p parked'),
                   self.card('f', status='done')])
        state = {'id': 'p', 'children': ['f'], 'history': [
            {'event': 'park', 'detail': 'child f was parked: chain predecessor x parked'}]}
        with patch.object(rescue, '_parked', return_value=[state]), patch.object(rescue, '_move_back') as move:
            self.assertEqual(rescue.chain_unpause(NOW, self.backlog), [])
        move.assert_not_called()
        self.assertEqual((self.saved()['p']['closed_as'], self.saved()['c']['status']), ('cancelled', 'paused'))


class RouteTest(unittest.TestCase):
    def post(self, body, user='owner', origin=None, test_mode=False, payload=None):
        raw = payload if payload is not None else json.dumps(body).encode()
        handler = Mock(path='/api/quest-request', rfile=io.BytesIO(raw),
                       headers={'Origin': origin or server.ORIGIN, 'X-Avalon': '1', 'Content-Length': str(len(raw))})
        handler.who.return_value = (user, True)
        with patch.object(server, 'TEST_MODE', test_mode):
            server.Handler.do_POST(handler)
        status, payload, _ = handler._send.call_args.args
        return status, json.loads(payload)

    def test_post_writes_a_request_only_for_the_signed_in_owner(self):
        with TemporaryDirectory() as temp, patch.object(server, 'STATE_DIR', temp):
            move = {'action': 'start', 'quest': 'abc12345'}
            self.assertEqual(self.post(move, user='local')[0], 403)
            self.assertEqual(self.post(move, origin='https://evil.example')[0], 403)
            self.assertEqual(self.post(None, payload=b'[1]')[0], 400)
            self.assertEqual(self.post({'action': 'sudo', 'quest': 'abc12345'})[0], 400)
            self.assertEqual(list(Path(temp).glob('quest-requests/*.json')), [])
            status, body = self.post(move)
            self.assertEqual(status, 202)
            self.assertEqual(json.loads(next(Path(temp).glob('quest-requests/*.json')).read_text())['quest'], 'abc12345')
            handler = Mock(path='/api/quest-request/' + body['id'])
            handler.who.return_value = ('owner', True)
            server.Handler.do_GET(handler)
            self.assertEqual(json.loads(handler._send.call_args.args[1]), {'pending': True})
            handler.who.return_value = ('local', True)
            server.Handler.do_GET(handler)
            self.assertEqual(handler._send.call_args.args[0], 403)

    def test_words_reach_the_request_but_not_the_audit_and_x_avalon_is_required(self):
        with TemporaryDirectory() as temp, patch.object(server, 'STATE_DIR', temp), patch.object(server, 'audit') as audit:
            move = {'action': 'send_back', 'quest': 'abc12345', 'words': 'secret-ish sentence'}
            raw = json.dumps(move).encode()
            handler = Mock(path='/api/quest-request', rfile=io.BytesIO(raw),
                           headers={'Origin': server.ORIGIN, 'Content-Length': str(len(raw))})
            handler.who.return_value = ('owner', True)
            server.Handler.do_POST(handler)
            self.assertEqual(handler._send.call_args.args[0], 403)
            self.assertEqual(self.post(dict(move, words='  '))[0], 400)
            self.assertEqual(self.post(move)[0], 202)
            saved = json.loads(next(Path(temp).glob('quest-requests/*.json')).read_text())
            self.assertEqual(saved['words'], 'secret-ish sentence')
            logged = audit.call_args.args[2]
            self.assertEqual((logged['action'], logged['quest'], logged['words_len']), ('send_back', 'abc12345', 19))
            self.assertNotIn('secret-ish', json.dumps(audit.call_args.args))

    def test_the_test_site_never_writes_where_the_real_scheduler_looks(self):
        with TemporaryDirectory() as temp, patch.object(server, 'STATE_DIR', temp):
            self.assertEqual(self.post({'action': 'pause', 'quest': 'abc12345'}, test_mode=True)[0], 202)
            self.assertEqual(list(Path(temp).glob('quest-requests/*')), [])
            self.assertEqual(len(list(Path(temp).glob('quest-test/quest-requests/*.json'))), 1)


if __name__ == '__main__':
    unittest.main()
