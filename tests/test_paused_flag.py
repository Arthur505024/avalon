"""A card with paused = true never starts, whatever its status; the board shows it; a status that disagrees is logged once a day."""
import _util  # noqa: F401
import json, os, tempfile, time, unittest

import scheduler
import quest_board

CFG = _util.fixture_config('scheduler.json', load=True)
NOW = 1_800_000_000


def card(id, **kw):
    return {'id': id, 'title': id, 'priority': 'P1', 'status': 'todo', 'added': NOW - 86400, 'source': 'arthur', **kw}


def snap_of(tasks):
    return {'quests': scheduler._quests(tasks), 'running': [], 'unmerged_count': 0, 'quota_ok': {'claude': True},
            'quota_waste': False, 'psi_cpu': 1.0, 'psi_mem': 0.0, 'deploy_busy': False, 'now': NOW,
            'data_at': NOW - 60, 'taipei_hm': '14:00', 'ready_to_merge': [], 'ready_to_deploy': []}


class PausedFlag(unittest.TestCase):
    def decide(self, *tasks):
        return scheduler.decide(snap_of(list(tasks)), CFG)

    def test_paused_true_or_text_never_starts(self):
        for v in (True, 'by arthur'):
            self.assertNotEqual(self.decide(card('a', paused=v))['action'], 'start', v)

    def test_paused_does_not_block_next_card(self):
        d = self.decide(card('a', paused=True, priority='P0'), card('b'))
        self.assertEqual((d['action'], d['quest_id']), ('start', 'b'))

    def test_paused_none_or_empty_starts(self):
        for v in (None, '', False):
            self.assertEqual(self.decide(card('a', paused=v))['action'], 'start', v)

    def test_status_paused_with_reason_unchanged(self):
        d = self.decide(card('a', status='paused', paused_reason='x'))
        self.assertNotEqual(d['action'], 'start')

    def test_board_shows_parked_not_queued(self):
        tasks = {'a': card('a', paused=True), 'b': card('b')}
        snap = snap_of(list(tasks.values()))
        self.assertEqual(snap['quests'][0]['state'], 'parked')
        d = tempfile.mkdtemp()
        quest_board.publish(d, tasks, snap, CFG, [], lambda *a, **k: [])
        with open(os.path.join(d, 'quest-board.json')) as f:
            lanes = json.load(f)['lanes']
        self.assertEqual([c['id'] for c in lanes['parked']], ['a'])
        self.assertNotIn('a', [c['id'] for c in lanes['queued']])

    def test_inconsistent_pause_logged_once_per_day(self):
        tasks = {'a': card('a', paused=True), 'b': card('b'), 'c': card('c', status='paused', paused_reason='x')}
        acts = scheduler._inconsistent_pause_acts(tasks, NOW)
        self.assertEqual([(a['id'], a['action']) for a in acts], [('a', 'inconsistent-pause')])
        ts = time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(NOW))
        scheduler._append(scheduler._state('scheduler-actions.jsonl'), {'ts': ts, 'id': 'a', 'action': 'inconsistent-pause'})
        self.assertEqual(scheduler._inconsistent_pause_acts(tasks, NOW), [])
        self.assertEqual(len(scheduler._inconsistent_pause_acts(tasks, NOW + 2 * 86400)), 1)


if __name__ == '__main__':
    unittest.main()
