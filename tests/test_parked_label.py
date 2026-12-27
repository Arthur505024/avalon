"""Who holds a parked card next (12-10): bd033f66 was logged 'rescue-skip: same park reason as before last rescue' and
e73aff20 'already rescued 2/2 times', yet nothing said nobody automatic would ever pick them up. The board's sidecar now
carries each parked card's holder, read from rescue's own recorded decision, and the hourly check lists avalon's cards."""
import _util  # noqa: F401
import json, unittest
from unittest import mock

import checks
import paths
import quest_board
import rescue
import test_quest_board as QB

NOW = QB.NOW
FAIL = 'parked at round 2: test still failing after 2 round(s): test_day_rounds (failures=1)'


def history(*rescues_then_park):
    """park / rescue events in order, every park with the same test failure."""
    return [{'event': e, 'ts': NOW - 3000 + i * 100, 'detail': FAIL if e == 'park' else 'test: main has new commits'}
            for i, e in enumerate(rescues_then_park)]


def page_label(card):
    """The board page's own parked label (quest.html holdLabel) for one board card."""
    import re, shutil, subprocess
    if not shutil.which('node'):
        raise unittest.SkipTest('node is not installed')
    root = _util.CORE
    page = open(root + '/hub-web/quest.html', encoding='utf-8').read()
    table = open(root + '/hub-web/i18n/quest/strings.en.json', encoding='utf-8').read()
    code = re.search(r'^  const isParked = .*?\n(?=  function )', page, re.S | re.M).group(0)
    tr = next(line for line in page.splitlines() if line.startswith('const tr = '))
    js = f'const T = {table};\n{tr}\n{code}console.log(holdLabel({json.dumps(card)}));'
    return subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout.strip()


class HolderTests(unittest.TestCase):
    setUp, write, card, board, run_record = (QB.QuestBoardTest.setUp, QB.QuestBoardTest.write, QB.QuestBoardTest.card,
                                             QB.QuestBoardTest.board, QB.QuestBoardTest.run_record)

    def rescue_tick(self, cards):
        """The real rescue tick on this state folder, so the decision under test is the scheduler's own."""
        self.write('tasks.json', {'tasks': cards})
        with mock.patch.object(paths, 'STATE', str(self.path)):
            return rescue._tick(NOW, self.cfg, str(self.path / 'tasks.json'), set())

    def sidecar(self):
        return json.loads((self.path / 'quest-board-causes.json').read_text())['holder']

    def test_constants_match_rescue(self):
        self.assertEqual(quest_board.RESCUE_LIMIT, rescue.MAX_PER_CARD)
        self.assertEqual(quest_board.CHAIN_PAUSE.pattern, rescue.CHAIN_RE.pattern)
        self.assertNotIn('import rescue', open(quest_board.__file__, encoding='utf-8').read())   # engine whitelist

    def test_12_10_same_reason_and_cap_go_to_avalon(self):
        self.run_record('bd033f66', 'parked', history('park', 'rescue', 'park'), 'parked')
        self.run_record('e73aff20', 'parked', history('park', 'rescue', 'park', 'rescue', 'park'), 'parked')
        cards = [self.card('bd033f66', status='paused', title='Same reason'),
                 self.card('e73aff20', status='paused', title='Used up')]
        notes = self.rescue_tick(cards)
        self.assertEqual({n['id']: n['reason'] for n in notes if n['action'] == 'rescue-skip'},
                         {'bd033f66': 'test: same park reason as before last rescue', 'e73aff20': 'test: already rescued 2/2 times'})
        board = self.board(cards)
        held = self.sidecar()
        self.assertEqual(held['bd033f66'], {'who': 'avalon', 'reason': 'same_reason', 'used': 1, 'limit': 2, 'title': 'Same reason'})
        self.assertEqual(held['e73aff20'], {'who': 'avalon', 'reason': 'cap_reached', 'used': 2, 'limit': 2, 'title': 'Used up'})
        self.assertEqual({c['id']: c['needs_owner'] for c in board['lanes']['parked']}, {'bd033f66': False, 'e73aff20': False})
        faces = {c['id']: c['holder'] for c in board['lanes']['parked']}      # the same decision on the board card
        self.assertEqual(faces['bd033f66'], {'who': 'avalon', 'reason': 'same_reason', 'used': 1, 'limit': 2})
        self.assertEqual([page_label(c) for c in board['lanes']['parked']],
                         ['automatic rescue used up · avalon to check'] * 2)
        lines = checks.parked_for_avalon(str(self.path))      # the hourly check reads the same published decision
        self.assertEqual(lines, ['bd033f66 · parked again for the same reason (1/2) · Same reason',
                                 'e73aff20 · automatic rescue used up (2/2) · Used up'])
        with mock.patch.object(checks, 'STATE', str(self.path)):
            ok, detail, items = checks.c_parked_avalon()
        self.assertTrue(ok)                                    # informational: not a fault for self-repair
        self.assertEqual(items, lines)
        self.assertIn('2 parked card(s) for avalon', detail)

    def test_auto_owner_chain_circuit_and_no_run(self):
        self.run_record('retry', 'parked', history('park'), 'parked')     # first park, not yet decided
        self.run_record('mine', 'parked', history('park'), 'parked')
        cards = [self.card('retry', status='paused'),
                 self.card('mine', status='paused', paused_reason='paused by Arthur'),
                 self.card('follower', status='paused', paused_reason='chain predecessor retry parked'),
                 self.card('bare', status='paused')]
        self.board(cards)
        held = self.sidecar()
        self.assertEqual(held['retry'], {'who': 'auto', 'reason': 'retry', 'used': 0, 'limit': 2, 'title': 'retry'})
        self.assertEqual(held['mine']['who'], 'owner')
        self.assertEqual(held['follower']['who'], 'auto')        # predecessor unknown here: see the chain tests below
        self.assertEqual(held['bare'], {'who': 'avalon', 'reason': 'not_rescuable', 'used': 0, 'limit': 2, 'title': 'bare'})
        labels = {c['id']: page_label(c) for c in self.board(cards)['lanes']['parked']}
        self.assertEqual((labels['retry'], labels['mine']), ('the system is retrying (0/2)', 'waiting for you'))
        self.assertEqual(page_label({'id': 'x'}), 'the system is on it')     # only a card the board gave no holder
        self.write('rescue.json', {'paused_until': NOW + 60})
        self.board(cards)
        self.assertEqual(self.sidecar()['retry']['reason'], 'circuit_open')
        self.assertEqual(self.sidecar()['follower']['reason'], 'predecessor_stuck')    # its predecessor waits on avalon now

    def test_new_park_after_a_skip_is_auto_again(self):
        self.run_record('again', 'parked', history('park', 'rescue', 'park'), 'parked')
        self.write('rescue.json', {'skipped': {'again': f'{NOW - 9999}:test'}})          # skip was for an older park
        self.board([self.card('again', status='paused')])
        self.assertEqual(self.sidecar()['again']['who'], 'auto')


    def test_chain_follower_follows_its_predecessor(self):
        """rescue.chain_unpause frees a follower only once its predecessor merges: a cancelled predecessor never will,
        and one avalon must pick up holds its follower too."""
        follow = lambda pred: self.card('f-' + pred, status='paused', paused_reason=f'chain predecessor {pred} parked')
        self.run_record('alive', 'parked', history('park'), 'parked')
        self.run_record('stuck', 'parked', history('park', 'rescue', 'park', 'rescue', 'park'), 'parked')
        self.write('rescue.json', {'skipped': {'stuck': f'{NOW - 2600}:test'}})
        cards = [self.card('alive', status='paused'), self.card('stuck', status='paused'),
                 self.card('gone', status='done', closed_as='cancelled'),
                 follow('alive'), follow('stuck'), follow('gone')]
        self.board(cards)
        held = self.sidecar()
        self.assertEqual((held['f-alive']['who'], held['f-alive']['reason']), ('auto', 'chain'))
        self.assertEqual((held['f-stuck']['who'], held['f-stuck']['reason']), ('avalon', 'predecessor_stuck'))
        self.assertEqual((held['f-gone']['who'], held['f-gone']['reason']), ('avalon', 'predecessor_closed'))
        self.assertTrue(any(line.startswith('f-gone · ') for line in checks.parked_for_avalon(str(self.path))))

    def test_parent_waiting_on_a_child_follows_the_child(self):
        """A heavy parent parked because its child waits for quota comes back only with a child rescue takes; once the
        child's rescues are used up, the parent is avalon's too."""
        quota = 'parked at round 1: waiting for quota: codex has no quota to dispatch'
        kid_runs = lambda *events: [dict(e, detail=quota if e['event'] == 'park' else e['detail']) for e in history(*events)]
        self.run_record('mom', 'parked', [{'event': 'park', 'ts': NOW - 2000, 'detail': 'parked at round 1: child kid ' + quota[19:]}],
                        'parked', children=['kid'])
        self.run_record('kid', 'parked', kid_runs('park'), 'parked')
        cards = [self.card('mom', status='paused'), self.card('kid', status='paused', parent='mom')]
        self.board(cards)
        self.assertEqual((self.sidecar()['mom']['who'], self.sidecar()['mom']['reason']), ('auto', 'child'))
        self.run_record('kid', 'parked', kid_runs('park', 'rescue', 'park', 'rescue', 'park'), 'parked')
        notes = self.rescue_tick(cards)
        self.assertIn({'id': 'kid', 'reason': 'quota: already rescued 2/2 times'},
                      [{'id': n['id'], 'reason': n['reason']} for n in notes if n['action'] == 'rescue-skip'])
        self.board(cards)
        held = self.sidecar()
        self.assertEqual((held['kid']['who'], held['kid']['reason']), ('avalon', 'cap_reached'))
        self.assertEqual((held['mom']['who'], held['mom']['reason']), ('avalon', 'child_stuck'))
        self.assertEqual([line.split(' · ')[0] for line in checks.parked_for_avalon(str(self.path))], ['kid', 'mom'])

    def test_check_reads_the_sidecar_alone(self):
        """The board and its sidecar are two writes: between them the board may still show the card running. The
        check must not join the two, or a card parked in that gap is missed."""
        self.run_record('bd033f66', 'parked', history('park', 'rescue', 'park'), 'parked')
        cards = [self.card('bd033f66', status='paused', title='Same reason')]
        self.rescue_tick(cards)
        self.board(cards)
        self.write('quest-board.json', {'updated_at': NOW - 60, 'lanes': {'running': [{'id': 'bd033f66'}], 'parked': []}})
        self.assertEqual(checks.parked_for_avalon(str(self.path)), ['bd033f66 · parked again for the same reason (1/2) · Same reason'])


if __name__ == '__main__':
    unittest.main()
