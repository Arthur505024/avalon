"""A merged card that waits for the owner cannot be closed: nobody could answer it any more and every deploy would wait for it."""
import _util  # noqa: F401
import json, os, shutil, tempfile, unittest
from unittest import mock

import owner_wait, paths, quest_options
import quest_runner as qr
import requests


class Close(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = os.path.join(self.tmp, 'state')
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_STATE': self.state}))
        self.assertEqual(paths.STATE, self.state)
        self.runs = os.path.join(self.state, 'quest-runs')
        os.makedirs(os.path.join(self.runs, 'parked'))
        self.backlog = os.path.join(self.tmp, 'tasks.json')
        self.card = {'id': 'v1', 'status': 'paused', 'paused_reason': 'awaiting_confirm: visual change merged and tested'}
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [self.card, {'id': 'p1', 'status': 'paused'}]}, f)
        self.park('v1', step='parked', needs_owner=True, owner_step='confirm', merge_sha='abc')
        self.park('p1', step='parked')

    def park(self, qid, **st):
        with open(os.path.join(self.runs, 'parked', f'{qid}.json'), 'w') as f:
            json.dump(dict({'id': qid, 'round': 1, 'history': []}, **st), f)

    def close(self, qid):
        return requests.close(qid, 'superseded', 'another card does it', backlog_path=self.backlog, runs_dir=self.runs)

    def test_closing_it_is_refused_and_it_can_still_be_answered(self):
        with self.assertRaisesRegex(ValueError, 'waits for a confirmation; confirm it or send it back'):
            self.close('v1')
        with open(self.backlog) as f:
            task = json.load(f)['tasks'][0]
        self.assertEqual(task, self.card)
        self.assertEqual(quest_options.waiting_for(task, {'needs_owner': True, 'owner_step': 'confirm'}, 'parked')['step'], 'deploy')

    def test_what_a_closed_waiting_card_did_to_the_others(self):
        """Why: the record keeps holding every deploy of the project, whatever the Backlog says."""
        self.assertEqual(qr._unconfirmed({'id': 'other'}), 'v1')
        self.assertIsNone(quest_options.waiting_for({'id': 'v1', 'status': 'done', 'closed_as': 'superseded'},
                                                    {'needs_owner': True, 'owner_step': 'confirm'}, 'parked'))

    def test_an_ordinary_parked_card_still_closes(self):
        self.assertEqual(self.close('p1')['closed_as'], 'superseded')


if __name__ == '__main__':
    unittest.main()
