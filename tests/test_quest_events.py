import _util  # noqa: F401  replaces HOME first
import json, os, tempfile, unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import quest_events as qe

TZ = timezone(timedelta(hours=8))
T0 = datetime(2026, 12, 3, 9, 0, tzinfo=TZ)


class QuestEventsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='quest-events-')
        self.state = os.path.join(self.dir, 'state')
        self.backlog = os.path.join(self.dir, 'tasks.json')

    def write(self, *cards):
        with open(self.backlog, 'w') as f:
            json.dump({'_note': 'x', 'tasks': [dict(c, note='secret-ish note') for c in cards]}, f)

    def sync(self, now=T0):
        return qe.sync(self.backlog, self.state, now)

    def events(self):
        path = os.path.join(self.state, qe.EVENTS)
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(l) for l in f]

    def test_first_run_only_snapshots(self):
        self.write({'id': 'a', 'title': 'A', 'status': 'todo'})
        self.assertEqual(self.sync(), [])
        self.assertEqual(self.events(), [])
        self.assertTrue(os.path.exists(os.path.join(self.state, qe.SNAPSHOT)))

    def test_status_change_one_event(self):
        self.write({'id': 'a', 'title': 'A', 'status': 'todo', 'priority': 'P2'})
        self.sync()
        self.write({'id': 'a', 'title': 'A', 'status': 'running', 'priority': 'P2'})
        self.sync(T0 + timedelta(minutes=2))
        self.assertEqual(self.events(), [{'ts': '2026-12-03T09:02:00+08:00', 'id': 'a', 'field': 'status',
                                          'from': 'todo', 'to': 'running', 'by': 'observed', 'title': 'A'}])
        self.assertEqual(self.sync(T0 + timedelta(minutes=4)), [])   # no change, no new record
        self.assertNotIn('note', open(os.path.join(self.state, qe.EVENTS)).read())

    def test_priority_and_grade_changes(self):
        self.write({'id': 'a', 'title': 'A', 'status': 'todo', 'priority': 'P2', 'grade': 'B'})
        self.sync()
        self.write({'id': 'a', 'title': 'A', 'status': 'todo', 'priority': 'P1', 'grade': 'A'})
        self.sync()
        self.assertEqual({(e['field'], e['from'], e['to']) for e in self.events()},
                         {('priority', 'P2', 'P1'), ('grade', 'B', 'A')})

    def test_new_and_removed_cards(self):
        self.write({'id': 'a', 'title': 'A', 'status': 'todo'})
        self.sync()
        self.write({'id': 'b', 'title': 'B', 'status': 'todo'})
        self.sync()
        got = {(e['id'], e['field'], e['from'], e['to'], e['title']) for e in self.events()}
        self.assertEqual(got, {('a', 'status', 'todo', None, 'A'), ('b', 'status', None, 'todo', 'B')})

    def test_stats_daily_counts_and_median(self):
        self.write({'id': 'x', 'title': 'X', 'status': 'done'})
        self.sync(T0 - timedelta(days=5))                       # first time: only makes the snapshot
        self.write({'id': 'x', 'title': 'X', 'status': 'done'}, {'id': 'a', 'title': 'A', 'status': 'todo'},
                   {'id': 'b', 'title': 'B', 'status': 'todo'})
        self.sync(T0 - timedelta(days=1))                       # day 2: 2 new cards
        self.write({'id': 'x', 'title': 'X', 'status': 'done'}, {'id': 'a', 'title': 'A', 'status': 'done'},
                   {'id': 'b', 'title': 'B', 'status': 'running'})
        self.sync(T0 - timedelta(hours=22))                     # day 2, 11:00: a is done after 2 hours
        self.write({'id': 'x', 'title': 'X', 'status': 'done'}, {'id': 'a', 'title': 'A', 'status': 'done'},
                   {'id': 'b', 'title': 'B', 'status': 'done'})
        self.sync(T0 + timedelta(hours=1))                      # day 3, 10:00: b is done after 25 hours
        s = qe.stats(7, self.state, T0 + timedelta(hours=2))
        self.assertEqual(s['opened_per_day']['2026-12-02'], 2)
        self.assertEqual(s['done_per_day']['2026-12-02'], 1)
        self.assertEqual(s['done_per_day']['2026-12-03'], 1)
        self.assertEqual(sum(s['opened_per_day'].values()), 2)
        self.assertEqual(len(s['opened_per_day']), 7)
        self.assertEqual(s['by_status'], {'done': 3})
        self.assertEqual(s['median_hours_to_done'], 13.5)

    def test_snapshot_write_is_atomic(self):
        self.write({'id': 'a', 'title': 'A', 'status': 'todo'})
        self.sync()
        snap = os.path.join(self.state, qe.SNAPSHOT)
        before = open(snap).read()
        self.write({'id': 'a', 'title': 'A', 'status': 'done'})
        with patch.object(qe.json, 'dump', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.sync()
        self.assertEqual(open(snap).read(), before)
        self.assertEqual([f for f in os.listdir(self.state) if f.endswith('.tmp')], [])

    def test_stats_todo_age_buckets(self):
        self.write({'id': 'z', 'title': 'Z', 'status': 'done'})
        self.sync(T0 - timedelta(days=30))                      # first time: only makes the snapshot (z has no events)
        cards = [{'id': 'z', 'title': 'Z', 'status': 'todo'}]
        for cid, ago in (('old', timedelta(days=10)), ('mid', timedelta(days=5)), ('two', timedelta(days=2)), ('new', timedelta(hours=3))):
            cards.append({'id': cid, 'title': cid, 'status': 'todo'})
            self.write(*cards)
            self.sync(T0 - ago)
        cards.append({'id': 'fin', 'title': 'F', 'status': 'done'})   # not todo: does not count
        self.write(*cards)
        self.sync(T0 - timedelta(hours=1))
        s = qe.stats(7, self.state, T0, run=lambda a: '')
        # z's first event is 10 days old (done → todo): counted with `old` as >7d
        self.assertEqual(s['todo_age'], {'<1d': 1, '1-3d': 1, '3-7d': 1, '>7d': 2, 'unknown': 0})

    def test_stats_unmerged_branches(self):
        now = T0
        ts = lambda h: int((now - timedelta(hours=h)).timestamp())
        out = f'avalon/wt-aaa {ts(2)}\navalon/wt-bbb {ts(50)}\n'
        calls = []
        s = qe.stats(7, self.state, now, run=lambda a: calls.append(a) or out)
        self.assertEqual(s['unmerged_branches'], {'count': 2, 'oldest_hours': 50.0})
        self.assertIn('--no-merged', calls[0])
        self.assertEqual(qe.stats(7, self.state, now, run=lambda a: '')['unmerged_branches'], {'count': 0, 'oldest_hours': None})

    def test_stats_git_failure_is_null(self):
        def boom(a):
            raise OSError('no git')
        s = qe.stats(7, self.state, T0, run=boom)
        self.assertIsNone(s['unmerged_branches'])
        self.assertIsNone(s['todo_age'])                          # no snapshot: cannot be read → null

    def test_blocker9_unreadable_snapshot_keeps_other_fields(self):
        """quest-snapshot.json is broken or not readable: those fields are None, and the number of unmerged branches is still counted."""
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, qe.SNAPSHOT), 'w') as f:
            f.write('{broken')
        s = qe.stats(7, self.state, T0, run=lambda a: '')
        self.assertEqual((s['by_status'], s['todo_age']), (None, None))
        self.assertEqual(s['unmerged_branches'], {'count': 0, 'oldest_hours': None})
        with patch.object(qe, '_events', side_effect=PermissionError):
            s = qe.stats(7, self.state, T0, run=lambda a: '')
        self.assertIsNone(s['opened_per_day'])
        self.assertEqual(s['unmerged_branches']['count'], 0)

    def test_r2_blocker6_events_unreadable_todo_age_is_null(self):
        """Events file not readable, one waiting card: todo_age is null (not unknown: 1), and status and branch counts still work."""
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, qe.SNAPSHOT), 'w') as f:
            json.dump({'cards': {'x': {'status': 'todo'}}}, f)
        with patch.object(qe, '_events', side_effect=PermissionError):
            s = qe.stats(7, self.state, T0, run=lambda a: '')
        self.assertIsNone(s['todo_age'])
        self.assertEqual((s['by_status'], s['unmerged_branches']['count']), ({'todo': 1}, 0))

    def test_sync_command_keeps_output_when_measuring_fails(self):
        import io
        import measure
        order = []
        with patch.object(qe, 'sync', side_effect=lambda *a, **k: order.append('sync') or [0, 0]), \
             patch('quest_survival.run_daily', side_effect=lambda *a, **k: order.append('survival')), \
             patch('nightly.conservation', side_effect=lambda *a, **k: order.append('conservation')), \
             patch.object(measure, 'run', side_effect=lambda *a, **k: order.append('measure') or (_ for _ in ()).throw(RuntimeError('collector'))):
            buf = io.StringIO()
            with patch('sys.stdout', buf):
                rc = qe.main(['sync'])
        self.assertEqual((rc, buf.getvalue(), order), (0, '{"events": 2}\n', ['sync', 'survival', 'conservation', 'measure']))


if __name__ == '__main__':
    unittest.main()

class HalfWrittenBacklog(unittest.TestCase):
    def test_truncated_backlog_is_skipped(self):
        import tempfile, os, json
        with tempfile.TemporaryDirectory() as d:
            bl = os.path.join(d, 'tasks.json'); sd = os.path.join(d, 'state')
            json.dump({'tasks': [{'id': 'a', 'title': 'A', 'status': 'review'}]}, open(bl, 'w'))
            qe.sync(backlog_path=bl, state_dir=sd)
            snap = open(os.path.join(sd, qe.SNAPSHOT)).read()
            for half in ('', '{"tasks": [{"id": "a", "sta'):
                open(bl, 'w').write(half)
                self.assertEqual(qe.sync(backlog_path=bl, state_dir=sd), [])
                self.assertEqual(open(os.path.join(sd, qe.SNAPSHOT)).read(), snap)
            json.dump({'tasks': [{'id': 'a', 'title': 'A', 'status': 'todo'}]}, open(bl, 'w'))
            ev = qe.sync(backlog_path=bl, state_dir=sd)
            self.assertEqual([(e['from'], e['to']) for e in ev], [('review', 'todo')])

