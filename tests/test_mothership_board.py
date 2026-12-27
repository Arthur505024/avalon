"""Mother cards on the QUEST board: fleet data, colours, final-check state, QUEUE placement."""
import _util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import quest_board
import scheduler
from test_board_schema import SCHEMA_PATH, validate

NOW = 1796354000


class MothershipBoardTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.path = Path(workspace.name)
        self.cfg = scheduler.load_config(_util.fixture_config('scheduler.json'))
        self.schema = json.loads(Path(SCHEMA_PATH).read_text(encoding='utf-8'))

    def card(self, qid, **extra):
        return {'id': qid, 'title': qid, 'status': 'todo', 'priority': 'P1', 'grade': 'simple',
                'contract': {'done_when': 'done', 'allowed_paths': ['file.py'], 'verify': ['test']}, **extra}

    def run_record(self, qid, step, history=(), bucket='', **extra):
        path = self.path / 'quest-runs' / bucket / f'{qid}.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'id': qid, 'step': step, 'started': NOW - 90, 'round': 1, 'history': list(history), **extra}))

    def board(self, cards):
        tasks = {c['id']: c for c in cards}
        snap = {'now': NOW, 'running': [], 'data_at': NOW, 'taipei_hm': '11:00', 'quota_ok': {'claude': True},
                'unmerged_count': 0, 'psi_cpu': 1, 'psi_mem': 1, 'quests': scheduler._quests(cards)}
        quest_board.publish(self.path, tasks, snap, self.cfg, [], scheduler._board_queue)
        board = json.loads((self.path / 'quest-board.json').read_text())
        self.assertEqual(validate(board, self.schema), [])
        return board

    def fleet_cards(self, mother='m1', kids=('k1', 'k2', 'k3', 'k4'), **mother_extra):
        a, b, c, d = kids
        return [self.card(mother, children=list(kids), **mother_extra),
                self.card(a, parent=mother, chain=f'plan-{mother}'),
                self.card(b, parent=mother, chain=f'plan-{mother}', after=[a]),
                self.card(c, parent=mother, after=['elsewhere'], fix_of=mother),
                self.card(d, parent=mother, status='done')]

    @staticmethod
    def find(board, qid):
        return next(c for lane in board['lanes'].values() for c in lane if c['id'] == qid)

    def test_fleet_counts_waves_fixes_and_queue_lane(self):
        self.run_record('m1', 'children')
        self.run_record('k1', 'build')
        board = self.board(self.fleet_cards())
        mother = self.find(board, 'm1')
        self.assertIn(mother, board['lanes']['queued'])
        self.assertNotIn('m1', [q['id'] for o in board['slots']['occupants'] for q in o['quests']])
        fleet = mother['fleet']
        self.assertEqual((fleet['total'], fleet['done'], fleet['final']), (4, 1, 'waiting'))
        self.assertIn(fleet['color'], quest_board.FLEET_COLORS)
        rows = {r['id']: r for r in fleet['children']}
        self.assertEqual([r['id'] for r in fleet['children']], ['k1', 'k2', 'k3', 'k4'])
        self.assertEqual({k: r['wave'] for k, r in rows.items()}, {'k1': 0, 'k2': 1, 'k3': 0, 'k4': 0})
        self.assertEqual({k: r['fix'] for k, r in rows.items()}, {'k1': False, 'k2': False, 'k3': True, 'k4': False})
        k1 = self.find(board, 'k1')
        self.assertEqual((rows['k1']['state'], rows['k1']['step']), (k1['state'], k1['step']))
        self.assertEqual((k1['parent'], k1['fleet_color'], mother['parent'], mother['fleet_color']),
                         ('m1', fleet['color'], None, None))

    def test_closed_child_off_the_board_is_listed_as_done(self):
        tasks = self.fleet_cards()
        tasks[4]['closed_as'] = 'superseded'
        tasks += [self.card(f'old{i}', status='done', closed_as='superseded', closed_at=NOW) for i in range(31)]
        board = self.board(tasks)
        self.assertNotIn('k4', [c['id'] for lane in board['lanes'].values() for c in lane])
        rows = {r['id']: r for r in self.find(board, 'm1')['fleet']['children']}
        self.assertEqual((rows['k4']['state'], rows['k4']['step']), ('done', None))

    def test_open_mothers_get_distinct_stable_colours(self):
        cards = self.fleet_cards() + self.fleet_cards('m2', ('j1', 'j2', 'j3', 'j4'))
        first = self.board(cards)
        colours = {m: self.find(first, m)['fleet']['color'] for m in ('m1', 'm2')}
        self.assertNotEqual(colours['m1'], colours['m2'])
        # a new mother whose id sorts first must not repaint the open ones
        again = self.board(self.fleet_cards('a0', ('i1', 'i2', 'i3', 'i4')) + cards)
        self.assertEqual({m: self.find(again, m)['fleet']['color'] for m in ('m1', 'm2')}, colours)
        self.assertEqual(len({self.find(again, m)['fleet']['color'] for m in ('a0', 'm1', 'm2')}), 3)

    def test_final_check_states(self):
        cards = self.fleet_cards()
        for c in cards[1:]:
            c['status'] = 'done'
        self.run_record('m1', 'final', final_mode='review')
        board = self.board(cards)
        mother = self.find(board, 'm1')
        self.assertEqual((mother['fleet']['final'], mother['reason']), ('running', 'Running the final check'))
        self.assertIn(mother, board['lanes']['running'])                   # the final check takes a slot: the mothership moves to SLOT
        self.assertIn('m1', [q['id'] for o in board['slots']['occupants'] for q in o['quests']])
        self.assertEqual(board['slots']['model']['used'], 1)
        self.run_record('m1', 'final', final_mode='cmd')                  # a test-mode check uses the test slot, not a model slot
        board = self.board(cards)
        self.assertIn(self.find(board, 'm1'), board['lanes']['running'])
        self.assertEqual((board['slots']['used'], board['slots']['model']['used']), (0, 0))
        self.run_record('m1', 'children', [{'event': 'final-fail', 'ts': NOW - 5}])
        cards.append(self.card('fx', parent='m1', fix_of='m1'))
        board = self.board(cards)
        self.assertEqual(self.find(board, 'm1')['fleet']['final'], 'failed')
        self.assertIn(self.find(board, 'm1'), board['lanes']['queued'])     # failed: back to QUEUE while the fix card runs
        (self.path / 'quest-runs' / 'm1.json').unlink()
        self.run_record('m1', 'done', [{'event': 'final-fail'}, {'event': 'final-ok'}, {'event': 'done', 'ts': NOW}], 'done')
        cards[0]['status'], cards[-1]['status'] = 'done', 'done'
        board = self.board(cards)
        mother = self.find(board, 'm1')
        self.assertEqual((mother['fleet']['final'], mother['fleet']['done'], mother['fleet']['total']), ('passed', 5, 5))
        self.assertIn(mother, board['lanes']['live'])

    def test_no_mothers_only_adds_null_fields(self):
        board = self.board([self.card('solo')])
        solo = board['lanes']['queued'][0]
        self.assertEqual((solo['parent'], solo['fleet_color'], 'fleet' in solo), (None, None, False))
