"""Drain mode counts only branches that can still merge by themselves; each round writes how many cards each reason stopped."""
import _util  # noqa: F401  replaces HOME first
import json, os, tempfile, unittest
from unittest import mock

import scheduler
from test_scheduler import CFG, DAY, NOW, q, snap

PARKED = ('eeb84c2f', 'e73aff20', 'bd033f66', '5033a988')
ORPHANS = ('6d97838a', '77d8095a', '7e3e2db3', 'c0f2dedf', 'e55f06ba')


def dec_10():
    """1 running + 4 parked (one of them paused by the owner) + 5 old branches without a run record."""
    rows = [('avalon/wt-run00001', NOW - 3600)] + [(f'avalon/wt-p{i}', NOW - 2 * DAY) for i in range(4)]
    rows += [(f'avalon/wt-{w}', NOW - 4 * DAY) for w in ORPHANS]
    records = {'wt-run00001': ('', 'f5352ecc'), **{f'wt-p{i}': ('parked', qid) for i, qid in enumerate(PARKED)}}
    quests = {'f5352ecc': q('f5352ecc', state='running'),
              **{qid: q(qid, state='parked', paused=True, paused_reason='paused by Arthur' if qid == 'eeb84c2f' else 'tests failed')
                 for qid in PARKED}}
    return rows, records, quests


class DrainMode(unittest.TestCase):
    def test_dec_10_drain_is_off_and_names_what_was_not_counted(self):
        n, why = scheduler.drain_branches(*dec_10(), NOW)
        self.assertEqual(n, 1)
        self.assertEqual(why, {'paused by the owner': 1, 'parked': 3, 'no run record, older than 48h': 5})
        self.assertEqual(scheduler.drain_note(why), 'not counted: 3 parked, 1 paused by the owner, 5 orphan older than 48 h')
        text = '1 counted (running or queued); not counted: 3 parked, 1 paused by the owner, 5 orphan older than 48 h'
        self.assertEqual(scheduler.drain_text({'unmerged_count': n, 'unmerged_excluded': why}), text)
        d = scheduler.decide(snap([q('p2', 'P2')], unmerged_count=n), CFG)
        self.assertEqual((d['action'], d['quest_id']), ('start', 'p2'))

    def test_handed_over_young_orphan_and_queued_or_running_card_branches_count(self):
        rows = [('avalon/wt-new', NOW - 3600), ('avalon/wt-q', NOW - 9 * DAY), ('avalon/wt-old', None), ('avalon/wt-d', NOW)]
        records = {'wt-q': ('', 'qq'), 'wt-d': ('done', 'dd')}
        n, why = scheduler.drain_branches(rows, records, {'qq': q('qq')}, NOW, adopt={'wt-new'})
        self.assertEqual((n, why), (2, {'no run record, older than 48h': 1, 'closed': 1}))

    def test_young_timed_out_conductor_branches_do_not_count(self):
        """1 running + 2 branches that timed out within the hour (the scheduler will not adopt them): the count is 1 and drain mode is off."""
        rows = [('avalon/wt-run00001', NOW - 3600), ('avalon/wt-to1', NOW - 1800), ('avalon/wt-to2', NOW - 600)]
        n, why = scheduler.drain_branches(rows, {'wt-run00001': ('', 'r')}, {'r': q('r', state='running')}, NOW)
        self.assertEqual((n, why), (1, {'no run record, not handed over': 2}))
        self.assertEqual(scheduler.decide(snap([q('p2', 'P2')], unmerged_count=n), CFG)['quest_id'], 'p2')

    def test_recount_after_cards_park_in_the_same_tick(self):
        """3 branches run when the round begins; 2 of them park while the cards move on: the new count is 1."""
        rows = [(f'avalon/wt-r{i}', NOW - 600) for i in range(3)]
        tasks = {f'r{i}': {'id': f'r{i}', 'status': 'running', 'priority': 'P1'} for i in range(3)}
        before = {f'wt-r{i}': ('', f'r{i}') for i in range(3)}
        s = {'now': NOW, 'unmerged_rows': rows}
        with mock.patch.object(scheduler, 'run_records', return_value=before), mock.patch.object(scheduler, 'adoptable', return_value=[]):
            self.assertEqual(scheduler.drain_recount(s, tasks)['unmerged_count'], 3)
        for i in (1, 2):
            tasks[f'r{i}'] |= {'status': 'todo', 'paused': True, 'paused_reason': 'tests failed'}
        after = dict(before, **{f'wt-r{i}': ('parked', f'r{i}') for i in (1, 2)})
        with mock.patch.object(scheduler, 'run_records', return_value=after), mock.patch.object(scheduler, 'adoptable', return_value=[]):
            scheduler.drain_recount(s, tasks)
        self.assertEqual((s['unmerged_count'], s['unmerged_excluded']), (1, {'parked': 2}))

    def test_three_live_branches_still_turn_drain_on(self):
        rows, records, quests = dec_10()
        rows += [(f'avalon/wt-n{i}', NOW - 60) for i in range(2)]
        n, _ = scheduler.drain_branches(rows, records, quests, NOW, adopt={'wt-n0', 'wt-n1'})
        d = scheduler.decide(snap([q('p2', 'P2')], unmerged_count=n), CFG)
        self.assertIn('drain mode: 3 unmerged branches', d['skipped']['p2'])
        d = scheduler.decide(snap([q('p2', 'P2')], unmerged_count=n, unmerged_excluded={'parked': 4}), CFG)
        self.assertIn('P2/P3 wait (3 counted (running or queued); not counted: 4 parked)', d['skipped']['p2'])

    def test_shadow_row_names_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = snap([], psi_cpu=1, unmerged_excluded={'parked': 4})
            row = scheduler._shadow(s, {'action': 'noop', 'quest_id': None, 'reason': 'x', 'skipped': {}}, os.path.join(tmp, 'l'))
        self.assertEqual(row['drain'], '0 counted (running or queued); not counted: 4 parked')

    def test_one_running_four_parked_five_orphans_in_gate_and_shadow(self):
        """1 running + 4 parked + 5 orphans older than 48 hours: gate and shadow record both say how many count and why the others do not."""
        rows, records, quests = dec_10()
        quests['eeb84c2f']['paused_reason'] = 'tests failed'
        n, why = scheduler.drain_branches(rows, records, quests, NOW)
        self.assertEqual((n, why), (1, {'parked': 4, 'no run record, older than 48h': 5}))
        text = '1 counted (running or queued); not counted: 4 parked, 5 orphan older than 48 h'
        s = snap([q('p2', 'P2')], unmerged_count=n, unmerged_excluded=why)
        self.assertEqual(scheduler.drain_text(s), text)
        with tempfile.TemporaryDirectory() as tmp:
            row = scheduler._shadow(s, scheduler.decide(s, CFG), os.path.join(tmp, 'l'))
        self.assertEqual(row['drain'], text)
        self.assertIn(f'P2/P3 wait ({text})', scheduler._gate(q('p2', 'P2'), None, s, {**CFG, 'drain_at': 1}, {}, 0, set(), set()))


class BlockedMetrics(unittest.TestCase):
    def test_one_compact_line_per_reason_group(self):
        verdicts = {'a': 'overlaps running f on docs/x.md', 'b': 'overlaps running f on y', 'c': 'drain mode: 10 unmerged branches >= 3; P2/P3 wait',
                    'd': 'chain c1: drain mode: 10 unmerged', 'e': 'live WIP full: 2/2 running', 'f': 'something new'}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'blocked.jsonl')
            scheduler.log_blocked(verdicts, NOW, path)
            scheduler.log_blocked({}, NOW + 30, path)
            lines = open(path).read().splitlines()
        self.assertEqual([json.loads(x) for x in lines], [{'ts': NOW, 'code': c, 'n': n} for c, n in
                                                         (('drain', 2), ('live_wip', 1), ('other', 1), ('overlap', 2))])
        self.assertNotIn(' ', lines[0])


if __name__ == '__main__':
    unittest.main()
