"""Automatic planning of goals: batch (the last batch is finished), schedule (once every `every`), safety limits; fake clock and planner."""
import _util  # noqa: F401
import json, os, pathlib, shutil, tempfile, unittest
from unittest.mock import patch

import config_store as cs
import fcntl
import goals
import goals_plan as gp

NOW = 1_000_000_000                                     # a fixed "now"; every other time is relative to it
DAY = 86400


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class TriggerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.enterContext(patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(self.tmp, 'private')}))
        self.backlog = os.path.join(self.tmp, 'tasks.json')
        pathlib.Path(self.backlog).write_text(json.dumps({'tasks': []}))
        self.enterContext(patch('nightly.BACKLOG', self.backlog))
        self.g = goals.create('Run a marathon', 'arthur')['id']
        self.started = []

    def fake(self, gid, trigger, who, now=None, backlog=None):
        self.started.append((gid, trigger, now))
        return f'plan{len(self.started)}'

    def due(self, tasks, now=NOW):
        self.started = []
        return gp.due_triggers(tasks, now, start=self.fake)

    def auto(self, **v):
        goals.patch_settings(self.g, {'automation': v}, 'arthur', 'automation')

    def opened(self, *cids):
        doc = gp._doc(self.g)
        goals._write_all(self.g, {gp.FILE: {**doc, '_opened': {f'w{i}': c for i, c in enumerate(cids)}}}, 'test', 'opened')

    def plan(self, status='done', added=NOW - DAY):
        return {'id': 'P', 'kind': gp.KIND, 'goal': self.g, 'status': status, 'added': added}

    def card(self, cid, status='done'):
        return {'id': cid, 'goal': self.g, 'status': status}

    def test_batch_fires_when_every_card_of_the_last_batch_is_finished(self):
        self.opened('A', 'B')
        self.assertEqual(self.due([self.plan(), self.card('A'), {**self.card('B', 'todo'), 'closed_as': 'dropped'}]),
                         [(self.g, 'batch_done', 'plan1')])
        self.assertEqual(self.started, [(self.g, 'batch_done', NOW)])

    def test_batch_waits_for_an_unfinished_card(self):
        self.opened('A', 'B')
        self.assertEqual(self.due([self.plan(), self.card('A'), self.card('B', 'todo')]), [])

    def test_no_loop_a_plan_that_opened_nothing_does_not_start_another(self):
        self.assertEqual(self.due([self.plan()]), [])
        self.opened('Q')                                # a card the plan opened that is itself a planning card
        self.assertEqual(self.due([self.plan(), {**self.card('Q'), 'kind': gp.KIND, 'goal': 'other'}]), [])

    def test_only_cards_after_the_last_plan_count(self):
        self.opened('A')                                # A belongs to an older batch, then a newer plan ran
        self.assertEqual(self.due([self.plan(), self.card('A'), {**self.plan(), 'id': 'P2'}]), [])

    def test_nothing_while_a_planning_run_is_open(self):
        self.opened('A')
        self.auto(sched=True, every='day')
        self.assertEqual(self.due([self.card('A'), self.plan('todo', NOW - 9 * DAY)]), [])

    def test_batch_off(self):
        self.opened('A')
        self.auto(batch=False)
        self.assertEqual(self.due([self.plan(), self.card('A')]), [])

    def test_schedule_runs_every_interval(self):
        self.auto(batch=False, sched=True, every='week')
        self.assertEqual(self.due([self.plan(added=NOW - 6 * DAY)]), [])
        self.assertEqual(self.due([self.plan(added=NOW - 7 * DAY)]), [(self.g, 'schedule', 'plan1')])
        self.assertEqual(self.due([]), [(self.g, 'schedule', 'plan1')])     # never planned → plan now
        self.auto(every='day')
        self.assertEqual(self.due([self.plan(added=NOW - DAY)]), [(self.g, 'schedule', 'plan1')])

    def test_schedule_is_off_by_default(self):
        self.assertEqual(goals.read(self.g)['goal']['automation'], {'batch': True, 'sched': False, 'every': 'week'})
        self.assertEqual(self.due([self.plan(added=NOW - 90 * DAY)]), [])

    def test_schedule_waits_for_an_unfinished_batch(self):
        self.auto(batch=False, sched=True, every='day')
        self.opened('A')
        self.assertEqual(self.due([self.plan(added=NOW - 9 * DAY), self.card('A', 'doing')]), [])

    def test_goal_or_global_switch_off(self):
        self.auto(sched=True, every='day')
        self.opened('A')
        tasks = [self.plan(added=NOW - 9 * DAY), self.card('A')]
        goals.set_switch(self.g, False, 'arthur', 'pause')
        self.assertEqual(self.due(tasks), [])
        goals.set_switch(self.g, True, 'arthur', 'resume')
        goals.set_all(False, 'arthur', 'all off')
        self.assertEqual(self.due(tasks), [])
        goals.set_all(True, 'arthur', 'all on')
        self.assertEqual(self.due(tasks), [(self.g, 'batch_done', 'plan1')])

    def test_the_run_records_its_trigger_and_a_failing_start_is_skipped(self):
        self.opened('A')
        tasks = [self.plan(), self.card('A')]
        [(_, trig, cid)] = gp.due_triggers(tasks, NOW, backlog=self.backlog)
        card = next(t for t in json.loads(pathlib.Path(self.backlog).read_text())['tasks'] if t['id'] == cid)
        self.assertEqual((trig, card['trigger'], card['kind'], card['added']), ('batch_done', 'batch_done', gp.KIND, NOW))
        self.assertEqual(gp.due_triggers(tasks, NOW, backlog=self.backlog), [])   # that card is open now: Busy, skipped

    def test_an_older_batch_card_still_open_blocks_both_triggers(self):
        self.auto(sched=True, every='day')
        self.opened('A')                                # run 1 opened A; run 2 (manual) opened nothing
        older = [self.plan(added=NOW - 9 * DAY), self.card('A', 'todo'), {**self.plan(added=NOW - 3 * DAY), 'id': 'P2'}]
        self.assertEqual(self.due(older), [])           # schedule is due, but A is unfinished
        self.opened('A', 'B')                           # run 1's draft B approved later, after run 2, and done
        self.assertEqual(self.due(older + [self.card('B')]), [])
        self.assertEqual(self.due([*older[:1], self.card('A'), *older[2:], self.card('B')]), [(self.g, 'batch_done', 'plan1')])

    def test_start_rechecks_the_fresh_backlog_under_the_lock(self):
        self.opened('A')                                # the tick saw A done; meanwhile draft B was approved into the Backlog
        b = {**self.card('B', 'todo'), 'added_by': 'counter:' + 'goal:' + self.g}
        pathlib.Path(self.backlog).write_text(json.dumps({'tasks': [self.plan(), self.card('A'), b]}))
        self.assertEqual(gp.due_triggers([self.plan(), self.card('A')], NOW, backlog=self.backlog), [])
        self.assertEqual([t['id'] for t in json.loads(pathlib.Path(self.backlog).read_text())['tasks']], ['P', 'A', 'B'])
        cid = gp.start_run(self.g, 'manual', 'arthur', now=NOW, backlog=self.backlog)   # the owner may still plan by hand
        self.assertIn(cid, [t['id'] for t in json.loads(pathlib.Path(self.backlog).read_text())['tasks']])

    def test_a_switch_turned_off_while_waiting_for_the_lock_stops_the_write(self):
        self.opened('A')
        pathlib.Path(self.backlog).write_text(json.dumps({'tasks': [self.plan(), self.card('A')]}))
        seen = iter([None, ('all goals are switched off', {})])
        with patch('goals.hold', side_effect=lambda card: next(seen)):
            with self.assertRaises(ValueError):
                gp.start_run(self.g, 'batch_done', 'scheduler', now=NOW, backlog=self.backlog)
        self.assertEqual(len(json.loads(pathlib.Path(self.backlog).read_text())['tasks']), 2)

    def test_a_manual_plan_in_the_middle_does_not_swallow_the_batch(self):
        self.opened('A1', 'A2')                         # run A opened A1, A2; manual run B (questions only) while A2 was open
        tasks = [{**self.plan(), 'seen': []}, self.card('A1'), self.card('A2', 'todo')]
        pathlib.Path(self.backlog).write_text(json.dumps({'tasks': tasks}))
        b = gp.start_run(self.g, 'manual', 'arthur', now=NOW, backlog=self.backlog)
        tasks = json.loads(pathlib.Path(self.backlog).read_text())['tasks']
        self.assertEqual(tasks[-1]['seen'], ['A1'])
        tasks[-1]['status'] = tasks[2]['status'] = 'done'          # B recorded its questions, then A2 finished
        self.assertEqual(self.due(tasks), [(self.g, 'batch_done', 'plan1')])
        pathlib.Path(self.backlog).write_text(json.dumps({'tasks': tasks}))
        c = gp.start_run(self.g, 'batch_done', 'scheduler', now=NOW, backlog=self.backlog)
        tasks = json.loads(pathlib.Path(self.backlog).read_text())['tasks']
        self.assertEqual(([t['id'] for t in tasks][3:], tasks[-1]['seen']), ([b, c], ['A2']))
        tasks[-1]['status'] = 'done'                    # C opened nothing: A2 was already counted, no loop
        self.assertEqual(self.due(tasks), [])

    def test_a_plan_cannot_open_a_planning_card(self):
        d = {'title': 'Plan again', 'kind': gp.KIND, 'why': 'loop', 'what': 'plan', 'estimate': 'small', 'after': [],
             'contract': {'done_when': 'planned', 'allowed_paths': ['notes/'], 'verify': 'tests/run.sh'}}
        kept, dropped = gp.parse({'drafts': [d, {**d, 'title': 'Real work', 'kind': 'write'}]})
        gp.check_plan(kept, dropped, now=NOW)
        self.assertEqual([x['title'] for x in kept['drafts'].values()], ['Real work'])
        self.assertEqual([x['index'] for x in dropped], [0])
        doc = gp._doc(self.g)                           # an older waiting draft of that kind is refused when opened
        goals._write_all(self.g, {gp.FILE: {**doc, 'waiting': [{'id': '0000000a', 'type': 'draft', 'state': 'waiting',
                                                                  'run': '0000000b', 'added': goals._stamp(NOW), 'item': d}]}}, 'test', 'old draft')
        with self.assertRaises(ValueError):
            gp.open_draft(self.g, '0000000a', 'scheduler', 'auto', backlog=self.backlog)
        self.assertEqual(json.loads(pathlib.Path(self.backlog).read_text())['tasks'], [])

    def test_the_last_switch_check_and_the_write_hold_the_switch_lock(self):
        self.opened('A')
        pathlib.Path(self.backlog).write_text(json.dumps({'tasks': [self.plan(), self.card('A')]}))
        held = []
        import nightly
        real = nightly.wjson

        def probe(path, d):                             # a switch write (set_all / set_switch) would block here
            lk = os.path.join(os.environ['AVALON_PRIVATE'], '.git', 'settings.lock')
            with open(os.open(lk, os.O_WRONLY | os.O_CREAT, 0o600)) as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held.append(False)
                except BlockingIOError:
                    held.append(True)
            return real(path, d)
        self.assertTrue(os.path.isdir(os.path.join(os.environ['AVALON_PRIVATE'], '.git')))
        with patch('nightly.wjson', side_effect=probe):
            gp.start_run(self.g, 'batch_done', 'scheduler', now=NOW, backlog=self.backlog)
        self.assertEqual(held, [True])
        with cs._lock():                                # the lock is released after the write
            pass

    def test_tick_runs_triggers_even_when_the_budget_check_fails(self):
        calls = []
        with patch('goals.check_budgets', side_effect=RuntimeError('boom')), \
                patch.object(gp, 'due_triggers', side_effect=lambda t, n, backlog=None: calls.append((list(t), n, backlog))):
            gp.tick(iter([self.plan()]), NOW, backlog=self.backlog)
        self.assertEqual(calls, [([self.plan()], NOW, self.backlog)])
        with patch.object(gp, 'due_triggers', side_effect=RuntimeError('boom')):
            gp.tick([], NOW)                            # a failing trigger never raises into the scheduler tick


if __name__ == '__main__':
    unittest.main()
