"""Slot work with no card of its own is named by its kind, and a recheck opens the card it checks."""
import _util
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import quest_board
import scheduler

NOW = 1796354000


class SlotDispatchTitleTest(unittest.TestCase):
    def occupants(self, running, cards):
        with TemporaryDirectory() as d:
            cfg = scheduler.load_config(_util.fixture_config('scheduler.json'))
            snap = {'now': NOW, 'running': running, 'data_at': NOW, 'taipei_hm': '11:00', 'quota_ok': {'claude': True},
                    'unmerged_count': 0, 'psi_cpu': 1, 'psi_mem': 1, 'quests': scheduler._quests(cards)}
            quest_board.publish(Path(d), {c['id']: c for c in cards}, snap, cfg, [], scheduler._board_queue)
            board = json.loads((Path(d) / 'quest-board.json').read_text())
        return [q for o in board['slots']['occupants'] for q in o['quests']]

    def card(self, qid, title):
        return {'id': qid, 'title': title, 'status': 'done', 'priority': 'P1', 'grade': 'simple',
                'contract': {'done_when': 'x', 'allowed_paths': ['f.py'], 'verify': ['t']}}

    def test_recheck_is_named_after_its_card(self):
        got = self.occupants([{'id': 'dispatch:recheck:c1', 'chain': None}], [self.card('c1', 'Fix the thing')])
        self.assertEqual(got, [{'id': 'dispatch:recheck:c1', 'title': 'Cross-vendor recheck · Fix the thing'}])

    def test_unknown_kind_shows_generic_text_and_job_id(self):
        got = self.occupants([{'id': 'dispatch:mystery:j9', 'chain': None}], [])
        self.assertEqual(got[0]['title'], 'Other scheduler work · dispatch:mystery:j9')

    def test_page_opens_the_original_card(self):
        page = (Path(_util.CORE) / 'hub-web' / 'quest.html').read_text(encoding='utf-8')
        self.assertTrue(re.search(r'dispatch:recheck:\(\.\+\)', page))
        self.assertIn("x.raw.popId || x.id", page)


if __name__ == '__main__':
    unittest.main()
