"""GET /api/v1/quests: the board, paged and grouped by state, behind board:read and its own switch."""
import _util  # noqa: F401
import json, os

from avalon import api_tokens as tk
from test_api_v1_quests import Base


def card(qid, **kw):
    return dict({'id': qid, 'title': f'Card {qid}', 'step': 'build', 'reason': None}, **kw)


class Board(Base):
    def setUp(self):
        super().setUp()
        self.switch()
        lanes = {'queued': [card(f'q{i}', step=None, reason='Waiting for a free slot') for i in range(150)],
                 'running': [card('r1')],
                 'deploy': [card('v1', step='verify', reason='Running', run={'waiting': 'cpu', 'ahead': 0})],
                 'parked': [card('p1', step='test', reason='Tests failed: x', reason_short='tests failed')]}
        with open(os.path.join(self.tmp, 'quest-board.json'), 'w') as f:
            json.dump({'lanes': lanes}, f)
        self.bid, self.board = tk.create('b', ['board:read'], {'core': ['hub-web/']}, path=self.ctx['tokens'])

    def get(self, path, secret=None):
        return self.call('GET', path, secret=secret or self.board)

    def test_default_page_groups_by_state_and_reuses_board_text(self):
        code, out = self.get('/api/v1/quests')
        self.assertEqual((code, len(out['quests']), out['per_page'], out['total']), (200, 20, 20, 153))
        self.assertEqual(out['counts']['queued'], 150)
        self.assertEqual(out['quests'][0], {'id': 'q0', 'title': 'Card q0', 'state': 'queued', 'step': None, 'waiting': 'Waiting for a free slot'})
        out = self.get('/api/v1/quests?state=parked')[1]
        self.assertEqual(out['quests'], [{'id': 'p1', 'title': 'Card p1', 'state': 'parked', 'step': 'test', 'waiting': 'tests failed'}])
        out = self.get('/api/v1/quests?state=deploy')[1]
        self.assertEqual(out['quests'][0]['waiting'], 'Waiting for the test slot')   # the scheduler's test-slot mark, as the site shows it
        states = [c['state'] for c in self.get('/api/v1/quests?page=2&per_page=100')[1]['quests']]
        self.assertEqual(states, ['queued'] * 50 + ['running', 'deploy', 'parked'])

    def test_per_page_capped_and_page_past_end_empty(self):
        out = self.get('/api/v1/quests?per_page=500')[1]
        self.assertEqual((out['per_page'], len(out['quests'])), (100, 100))
        code, out = self.get('/api/v1/quests?page=99')
        self.assertEqual((code, out['quests'], out['total']), (200, [], 153))
        for q in ('state=nope', 'page=0', 'per_page=x'):
            self.assertEqual(self.get(f'/api/v1/quests?{q}')[0], 422)

    def test_scope_and_switch(self):
        code, out = self.get('/api/v1/quests', secret=self.secret)
        self.assertEqual((code, out['error']), (403, 'insufficient_scope'))
        self.switch(quests_list=False)
        code, out = self.get('/api/v1/quests')
        self.assertEqual((code, out['error'], out['endpoint']), (503, 'endpoint_disabled', 'quests.list'))

    def test_board_read_token_reads_any_card_others_only_their_own(self):
        code, out = self.call()
        self.assertEqual(code, 201)
        _, other = tk.create('o', ['quests:read'], {'core': ['hub-web/']}, path=self.ctx['tokens'])
        self.assertEqual(self.get(f'/api/v1/quests/{out["id"]}', secret=other)[0], 404)
        self.assertEqual(self.get(f'/api/v1/quests/{out["id"]}')[0], 200)
        self.assertEqual(self.get(f'/api/v1/quests/{out["id"]}', secret=self.secret)[0], 200)


if __name__ == '__main__':
    import unittest
    unittest.main()
