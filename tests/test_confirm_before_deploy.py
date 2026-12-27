"""Visual changes wait for the owner before the deploy: the default of confirm_before_deploy in the contract, the two answers in the confirm step,
deploys of the same project held back while one waits, no effect on other cards, and the board API. Popen and git are fake, no real state."""
import _util  # noqa: F401  replaces HOME first
import io, json, os, tempfile, unittest
from pathlib import Path
from unittest import mock

import nightly
import paths
import quest_requests
import quest_runner as qr
import requests
from test_quest_runner import Base, CONTRACT, WT, task

server = _util.load('confirm_deploy_server', f'{_util.CORE}/hub-web/server.py')
VISUAL = dict(CONTRACT, confirm_before_deploy=True, done_when='brighter text; see https://example.test/shot-1.png')


class Default(unittest.TestCase):
    def submit(self, rid, paths, **kw):
        d = tempfile.mkdtemp()
        return requests.submit(rid, 'title', 'note', 'test', state_dir=d, backlog_path=os.path.join(d, 'tasks.json'),
                               allowed_paths=paths, **kw)['contract']['confirm_before_deploy']

    def test_default_on_for_hub_web_pages_and_styles_only(self):
        self.assertTrue(self.submit('v1', ['hub-web/quest.html']))
        self.assertTrue(self.submit('v2', ['orchestration/x.py', 'hub-web/app.css']))
        self.assertTrue(self.submit('v3', ['hub-web/'], wide_scope_why='restyle every page'))
        self.assertFalse(self.submit('v4', ['hub-web/server.py']))
        self.assertFalse(self.submit('v5', ['orchestration/x.py', 'docs/'], wide_scope_why='rename a term in every doc'))

    def test_settable_either_way(self):
        self.assertFalse(self.submit('s1', ['hub-web/quest.html'], confirm_before_deploy=False))
        self.assertTrue(self.submit('s2', ['orchestration/x.py'], confirm_before_deploy='true'))


class ConfirmState:
    def setUp(self):
        # run.sh shares one HOME between files. Confirm and send back both change run state, so each case gets a folder of its own.
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {'HOME': home}))
        super().setUp()


class Confirm(ConfirmState, Base):
    def verified(self, contract=VISUAL):
        """Merged, and the tests on main passed."""
        self.built()
        self.set_state(step='merge', wt=WT, files=['hub-web/index.src.html'])
        self.step(task(contract=contract))
        self.finish('t1', 0, 'OK')
        return self.step(task(contract=contract))

    def deploys(self):
        return [l for l in self.launches if 'deploy.sh' in l['sh']]

    def test_visual_card_parks_in_the_verify_tick(self):
        qr.answer_confirm('t1', 'confirm')                             # an old answer is cleared when a new wait begins
        a = self.verified()
        st = json.load(open(qr._path('t1', ('parked',))))
        self.assertEqual((a['action'], a['step'], st['owner_step']), ('park', 'parked', 'confirm'))
        self.assertIn('awaiting_confirmation', a['reason'])
        self.assertEqual(st['confirm_links'], ['https://example.test/shot-1.png'])
        self.assertIsNone(qr.load('t1'))
        self.assertFalse(os.path.exists(qr.confirm_file('t1')))
        self.assertEqual(self.deploys(), [])

    def test_confirm_deploys_through_normal_step(self):
        self.verified()
        self.assertTrue(quest_requests.answer_visual(paths.STATE, 't1', 'confirm', ''))
        a, = qr.advance_all({'t1': task(contract=VISUAL)}, self.cfg)
        self.assertEqual((a['action'], qr.load('t1')['step']), ('advance', 'deploy'))
        self.assertEqual(self.step(task(contract=VISUAL))['action'], 'deploy')
        self.assertEqual(len(self.deploys()), 1)

    def test_reject_reverts_merge_and_parks_with_reason(self):
        self.verified()
        self.assertTrue(quest_requests.answer_visual(paths.STATE, 't1', 'reject', 'text is too big'))
        a, = qr.advance_all({'t1': task(contract=VISUAL)}, self.cfg)
        self.assertEqual(a['action'], 'park')
        self.assertIn(['git', '-C', qr.MAIN, 'revert', '--no-edit', '-m', '1', '2226035'], self.cmds)
        self.assertIn('text is too big', a['reason'])
        self.assertEqual(self.backlog_task()['status'], 'paused')
        self.assertEqual(self.deploys(), [])
        with self.assertRaises(ValueError):
            qr.answer_confirm('t1', 'maybe')

    def test_legacy_confirm_run_keeps_the_answer_already_given(self):
        self.built()
        self.set_state(step='confirm', merge_sha='2226035', wt=WT, files=['hub-web/quest.html'])
        qr.answer_confirm('t1', 'reject', 'text is too big')
        a = self.step(task(contract=VISUAL))
        self.assertEqual(a['action'], 'park')
        self.assertIn('text is too big', a['reason'])
        self.assertIn(['git', '-C', qr.MAIN, 'revert', '--no-edit', '-m', '1', '2226035'], self.cmds)
        self.assertEqual(self.deploys(), [])

    def test_non_visual_card_deploys_without_waiting(self):
        self.assertEqual(self.verified(dict(CONTRACT, confirm_before_deploy=False))['step'], 'deploy')
        self.assertEqual(self.step()['action'], 'deploy')

    def test_other_deploys_wait_while_a_visual_change_is_unconfirmed(self):
        self.built()
        qr.save({'id': 't9', 'round': 1, 'history': [], 'step': 'confirm', 'confirm_since': 1})
        self.set_state(step='deploy', pid=None, files=['hub-web/x.py'])
        a = self.step()
        self.assertEqual((a['action'], qr.load('t1')['step']), ('wait', 'deploy'))
        self.assertIn(qr.VISUAL_WAIT, a['reason'])
        self.assertEqual(self.deploys(), [])
        self.assertIsNone(qr._verifying_other({'id': 't8'}))          # other steps go on: `confirm` does not hold back the merge of another card
        os.remove(qr._path('t9'))
        self.assertEqual(self.step()['action'], 'deploy')


class Route(unittest.TestCase):
    def post(self, body, user='owner'):
        raw = json.dumps(body).encode()
        h = mock.Mock(path='/api/quest-confirm', rfile=io.BytesIO(raw),
                      headers={'Origin': server.ORIGIN, 'X-Avalon': '1', 'Content-Length': str(len(raw))})
        h.who.return_value = (user, True)
        server.Handler.do_POST(h)
        return h._send.call_args.args[0]

    def test_owner_only_and_only_for_waiting_cards(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(server, 'STATE_DIR', temp), mock.patch.object(server, 'TEST_MODE', False):
            runs = Path(temp, 'quest-runs')
            runs.mkdir()
            (runs / 'q1.json').write_text(json.dumps({'id': 'q1', 'step': 'confirm', 'confirm_links': ['/design/a.html']}))
            (runs / 'q2.json').write_text(json.dumps({'id': 'q2', 'step': 'deploy'}))
            self.assertEqual(self.post({'quest': 'q1', 'answer': 'confirm'}, user='local'), 403)
            self.assertEqual(self.post({'quest': 'q1', 'answer': 'ship'}), 400)
            self.assertEqual(self.post({'quest': 'q2', 'answer': 'confirm'}), 409)
            self.assertEqual(self.post({'quest': 'q1', 'answer': 'reject', 'reason': 'no'}), 202)
            self.assertEqual(json.loads((runs / 'confirm' / 'q1.json').read_text())['answer'], 'reject')
            board = {'lanes': {'running': [{'id': 'q1', 'step': 'confirm'}], 'deploy': [{'id': 'q2', 'step': 'deploy'}]}}
            server._confirm_marks(board)
            self.assertEqual(board['lanes']['deploy'][0]['reason'], 'an unconfirmed visual change is on main')
            self.assertNotIn('reason', board['lanes']['running'][0])
            h = mock.Mock(path='/api/quest/q1')
            h.who.return_value = ('owner', True)
            with mock.patch.object(server.quest_detail, 'detail', return_value={'id': 'q1', 'run': {'step': 'confirm'}}):
                server.Handler.do_GET(h)
            self.assertEqual(json.loads(h._send.call_args.args[1])['confirm']['links'], ['/design/a.html'])

    def test_parked_visual_confirmation_keeps_actions_links_and_deploy_hold(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.object(server, 'STATE_DIR', temp), mock.patch.object(server, 'TEST_MODE', False):
            runs = Path(temp, 'quest-runs')
            (runs / 'parked').mkdir(parents=True)
            (runs / 'parked' / 'q1.json').write_text(json.dumps({'id': 'q1', 'step': 'parked', 'owner_step': 'confirm',
                                                               'needs_owner': True, 'reason_code': 'awaiting_confirmation',
                                                               'confirm_links': ['/design/a.html']}))
            (runs / 'q2.json').write_text(json.dumps({'id': 'q2', 'step': 'deploy'}))
            board = {'lanes': {'parked': [{'id': 'q1', 'step': 'parked', 'needs_owner': True}],
                               'running': [{'id': 'q2', 'step': 'deploy'}]}}
            server._confirm_marks(board)
            self.assertEqual(board['lanes']['running'][0]['reason'], qr.VISUAL_WAIT)
            h = mock.Mock(path='/api/quest/q1')
            h.who.return_value = ('owner', True)
            with mock.patch.object(server.quest_detail, 'detail', return_value={'id': 'q1', 'run': {'step': 'parked'}}):
                server.Handler.do_GET(h)
            self.assertEqual(json.loads(h._send.call_args.args[1])['confirm']['links'], ['/design/a.html'])
            self.assertEqual(self.post({'quest': 'q1', 'answer': 'confirm'}, user='local'), 403)
            self.assertEqual(self.post({'quest': 'q1', 'answer': 'confirm'}), 202)
            self.assertEqual(self.post({'quest': 'q1', 'answer': 'reject'}), 409)


if __name__ == '__main__':
    unittest.main()
