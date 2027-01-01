"""Small guards of the scheduler: a paused card is not adopted, one unreadable log line does not end the shadow check, and a second episode of
old quota readings is noted again."""
import _util  # noqa: F401
import datetime, fcntl, json, os, subprocess, sys, tempfile, unittest
from unittest import mock

import paths, quest_runner, scheduler
from rules import shadow

NOW = 1_800_000_000


class PausedCardIsNotAdopted(unittest.TestCase):
    def adopted(self, **kw):
        row = json.dumps({'from': 'avalon-request', 'mode': 'work', 'exit': 0, 'worktree': 'wt-1', 'request': 'q', 'to': 'codex'})
        with mock.patch.object(quest_runner, '_git', return_value='1'), mock.patch.object(quest_runner, 'seen', return_value=False):
            return bool(scheduler.adoptable({'q': {'id': 'q', 'status': 'todo', **kw}}, set(), [row], {}))

    def test_only_cards_that_are_not_paused(self):
        self.assertTrue(self.adopted())
        self.assertTrue(self.adopted(status='running'))
        for paused in ({'status': 'paused', 'paused_reason': 'Paused by the owner'}, {'status': 'paused'}, {'paused': True},
                       {'paused': 'triage hold'}, {'paused_reason': {'owner': 'arthur'}}):
            self.assertFalse(self.adopted(**paused), paused)


class PausedBetweenReadAndAdoption(unittest.TestCase):
    """The old task page writes tasks.json at any moment: here after the tick has listed the branches, before it adopts them."""
    def left(self, now_on_disk):
        path = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), 'tasks.json')
        if now_on_disk is not None:
            with open(path, 'w') as f:
                json.dump({'tasks': now_on_disk}, f)
        tasks = {'q': {'id': 'q', 'status': 'todo'}}
        snap = {'quests': scheduler._quests(tasks.values())}
        with mock.patch.object(scheduler, 'BACKLOG', path):
            got = [t['id'] for t, *_ in scheduler.not_halted([(tasks['q'], 'wt-1', 'codex', None)], tasks, snap)]
        return got, snap['quests'][0]['state']

    def test_the_card_is_read_again_and_not_started_either(self):
        self.assertEqual(self.left([{'id': 'q', 'status': 'todo'}]), (['q'], 'queued'))
        self.assertEqual(self.left([{'id': 'q', 'status': 'paused'}]), ([], 'parked'))
        self.assertEqual(self.left([{'id': 'q', 'status': 'done'}])[0], [])
        self.assertEqual(self.left([]), ([], 'held'))
        self.assertEqual(self.left(None), ([], 'held'))

    def test_the_tick_does_not_adopt_it(self):
        from test_rev_tick_keeps_actions import TickKeepsActions

        def pause(tasks, busy, states=None):
            with open(scheduler.BACKLOG) as f:
                data = json.load(f)
            data['tasks'][0]['status'] = 'paused'
            with open(scheduler.BACKLOG, 'w') as f:
                json.dump(data, f)
            return [(tasks['kid'], 'wt-1', 'codex', None)]
        case = TickKeepsActions()
        self.addCleanup(case.doCleanups)
        with mock.patch.object(quest_runner, 'adopt') as adopt, mock.patch.object(quest_runner, 'start') as start:
            acts, err = case.run_tick(self.enterContext(tempfile.TemporaryDirectory()), adoptable=pause)
        self.assertIsNone(err)
        adopt.assert_not_called()
        start.assert_not_called()


# What the old task page does, in a process of its own: says whether the lock of the work list is free, pauses the card under it, and says whether
# the card had been adopted by then. Arguments: orchestration folder, work list, state file of the card.
PAUSE = """
import fcntl, os, sys
sys.path.insert(0, sys.argv[1])
import nightly
with open(sys.argv[2] + '.lock', 'a') as lk:
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print('free', flush=True)
    except OSError:
        print('busy', flush=True)
def pause(cards):
    cards[0]['status'] = 'paused'
    return os.path.exists(sys.argv[3])
print('adopted' if nightly.backlog_edit(sys.argv[2], pause) else 'not adopted', flush=True)
"""


class PausedByAnotherProcess(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(paths, 'STATE', self.tmp))      # the state files of the runner
        self.start = self.enterContext(mock.patch.object(quest_runner, 'start'))
        self.page = None

    def pause(self):
        self.page = subprocess.Popen([sys.executable, '-c', PAUSE, os.path.dirname(scheduler.__file__), scheduler.BACKLOG,
                                      quest_runner._path('kid')], stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.page.stdout.close)
        self.addCleanup(self.page.wait)
        self.addCleanup(self.page.kill)
        return self.page.stdout.readline().strip()

    def tick(self, project=None, **patches):
        from test_rev_tick_keeps_actions import TickKeepsActions

        def found(tasks, busy, states=None):
            if project:
                with open(scheduler.BACKLOG) as f:
                    data = json.load(f)
                data['tasks'][0]['project'] = project
                with open(scheduler.BACKLOG, 'w') as f:
                    json.dump(data, f)
            return [(tasks['kid'], 'wt-1', 'codex', None)]
        case = TickKeepsActions()
        self.addCleanup(case.doCleanups)
        acts, err = case.run_tick(self.tmp, adoptable=found, **patches)
        self.assertIsNone(err)
        return [a['action'] for a in acts]

    def test_an_adopted_and_a_started_card_note_the_card_that_took_over(self):
        def cards(path=None):
            old = {'id': 'a', 'status': 'done', 'closed_as': 'merged_into', 'closed_into': 'n'}
            rows = [old, {'id': 'n', 'status': 'done'}, {'id': 'kid', 'status': 'todo', 'after': ['a']},
                    {'id': 'next', 'status': 'todo', 'priority': 'P1', 'after': ['a']}]
            return {t['id']: t for t in rows}

        def start(task, cfg, now):
            quest_runner.save({'id': task['id'], 'step': 'build'})
            return {'id': task['id'], 'action': 'start', 'step': 'build', 'reason': 'go'}
        self.start.side_effect = start
        did = self.tick(load_tasks=cards, load_quests=lambda: scheduler._quests(cards().values()), live_slots=lambda *a, **kw: 0,
                        live_gate=lambda *a: None, quota_gate=lambda *a: None)
        self.assertEqual([a for a in did if a in ('adopt', 'start')], ['adopt', 'start'])
        for qid in ('kid', 'next'):
            self.assertEqual(quest_runner.load(qid)['built_on'], {'a': 'n'}, qid)

    def test_a_pause_after_the_first_read_stops_the_adoption(self):
        real, said = scheduler.live_slots, []

        def slots(*a, **kw):                              # between the first read of the card and the adoption
            if not said:
                said.extend([self.pause(), self.page.stdout.readline().strip()])
                self.page.wait()
            return real(*a, **kw)
        self.assertNotIn('adopt', self.tick(live_slots=slots))
        self.assertEqual(said, ['free', 'not adopted'])
        self.assertFalse(quest_runner.seen('kid'))
        self.start.assert_not_called()

    def test_a_pause_during_the_adoption_waits_for_the_state_file(self):
        real, said = quest_runner.save, []

        def save(st):                                     # the card has been read, its state file is not there yet
            said.append(self.pause())
            real(st)
        with mock.patch.object(quest_runner, 'save', side_effect=save):
            self.assertIn('adopt', self.tick())
        self.assertEqual(said + [self.page.stdout.readline().strip()], ['busy', 'adopted'])
        self.page.wait()
        self.assertEqual(scheduler.load_tasks(scheduler.BACKLOG)['kid']['status'], 'paused')

    def test_a_card_of_an_unknown_project_is_parked_without_the_lock(self):
        def park(st, why, now):                           # the real one writes the work list under the same lock
            with open(f'{scheduler.BACKLOG}.lock', 'a') as lk:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)      # raises when the tick still holds it
            return {'id': st['id'], 'action': 'park', 'step': 'parked', 'reason': why}
        with mock.patch.object(quest_runner, 'park', side_effect=park) as parked:
            self.tick(project='nope')
        parked.assert_called_once()
        self.assertIn('unknown project nope', parked.call_args[0][1])


class ShadowReadsPastBadLines(unittest.TestCase):
    def test_a_park_after_unreadable_lines_is_still_harm(self):
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_STATE': state}))
        self.enterContext(mock.patch.object(scheduler, 'load_quests', return_value=[]))
        at = lambda s: datetime.datetime.fromtimestamp(NOW + s, datetime.timezone.utc).strftime(shadow.TS_FMT)
        good = json.dumps({'ts': at(60), 'id': 'c', 'action': 'park'}).encode()
        with open(os.path.join(state, 'scheduler-actions.jsonl'), 'wb') as f:
            f.write(b'\n'.join([b'{"ts": "cut', b'\xff\xfe', b'[1]', b'{"id": "c", "action": "park"}', b'{"id": [], "action": "park"}', good]) + b'\n')
        self.assertEqual(shadow._outcomes({'c': at(0)}), ['c'])


class SecondStaleEpisode(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(scheduler, '_state', side_effect=lambda n: os.path.join(tmp, n)))
        self.sent = []

    def blocked(self, start, minutes):
        """Every minute a start is held by an old reading."""
        for t in range(start, start + minutes * 60, 60):
            scheduler._stale_mark('claude', ['5h'], t)
            scheduler.stale_watch(t, lambda text: (self.sent.append(text), (True, 'sent'))[1])

    def test_each_episode_is_noted_once(self):
        self.blocked(NOW, 60)
        self.assertEqual(len(self.sent), 1)
        self.blocked(NOW + 5 * 86400, 10)                 # nothing was queued when the first one ended, so its mark is still there
        self.assertEqual(len(self.sent), 1)               # the 15 minutes count from the new beginning
        self.blocked(NOW + 5 * 86400 + 600, 30)
        self.assertEqual(len(self.sent), 2)
        self.assertIn('for 16 min', self.sent[1])

    def test_a_reading_that_came_back_while_nothing_was_queued_ends_the_episode(self):
        def roster(at):
            with open(scheduler._state('roster.json'), 'w') as f:
                json.dump({'agents': [{'agent': 'claude', 'quota': {'checked_at': at, 'windows': [{'name': '5h'}, {'name': 'week'}]}}]}, f)
        roster(NOW - 7200)
        self.blocked(NOW, 30)
        self.assertEqual(len(self.sent), 1)
        end = NOW + 30 * 60
        roster(end)                                       # read again, but no card asks for the vendor
        scheduler.stale_watch(end + 60, lambda text: self.fail(text))
        self.blocked(end + 32 * 60, 20)                   # too old again 32 minutes later
        self.assertEqual(len(self.sent), 2)
        self.assertIn('for 16 min', self.sent[1])

    def test_a_reading_that_came_and_went_while_the_scheduler_was_off_ends_the_episode(self):
        def roster(at):
            with open(scheduler._state('roster.json'), 'w') as f:
                json.dump({'agents': [{'agent': 'claude', 'quota': {'checked_at': at, 'windows': [{'name': '5h'}]}}]}, f)
        roster(NOW - 7200)
        self.blocked(NOW, 30)
        self.assertEqual(len(self.sent), 1)
        end = NOW + 30 * 60
        roster(end)                                       # read once; no tick runs until this reading is too old as well
        self.blocked(end + 31 * 60, 22)
        self.assertEqual(len(self.sent), 2)
        self.assertIn('for 16 min', self.sent[1])

    def test_an_old_mark_alone_sends_nothing(self):
        self.blocked(NOW, 5)
        scheduler.stale_watch(NOW + 5 * 86400, lambda text: self.sent.append(text) or (True, 'sent'))
        self.assertEqual(self.sent, [])


if __name__ == '__main__':
    unittest.main()
