"""The deploy step of a card of another project: its merge is looked up in the repository of that project, not in core."""
import _util  # noqa: F401  replaces HOME first
import os, tempfile, unittest
from unittest import mock

import quest_runner as qr
from test_revert_redo import git, put

NOW = 1_800_000_000


class ProjectDeploy(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_STATE': os.path.join(self.tmp, 'state')}))
        self.core, self.shop = self.repo('core'), self.repo('shop')
        self.enterContext(mock.patch.object(qr, 'MAIN', self.core))
        self.enterContext(mock.patch.object(qr, 'BACKLOG', os.path.join(self.tmp, 'tasks.json')))
        put(qr.BACKLOG, '{"tasks": []}')
        self.enterContext(mock.patch.object(qr, '_proj', return_value={'deploy': 'deploy.sh', 'test': 'true'}))
        self.enterContext(mock.patch.object(qr, '_keep_reverted_branch'))
        self.park = self.enterContext(mock.patch.object(qr, 'park', side_effect=lambda st, why, *a, **kw: {'action': 'park', 'reason': why}))
        self.done = self.enterContext(mock.patch.object(qr, 'done', side_effect=lambda st, *a: {'action': 'close'}))
        self.launched = []
        self.enterContext(mock.patch.object(qr, 'launch', lambda st, cmd, cwd=None, **kw: (self.launched.append((cmd, cwd)), st.update(pid=1))))

    def repo(self, name):
        d = os.path.join(self.tmp, name)
        os.makedirs(d)
        git(d, 'init', '-q', '-b', 'main')
        put(os.path.join(d, 'deploy.sh'), f'# {name}\n')
        git(d, 'add', '.'), git(d, 'commit', '-qm', f'base of {name}')
        return d

    def card(self, qid='s1', project='shop', **kw):
        repo = self.shop if project == 'shop' else self.core
        st = {'id': qid, 'kind': 'change', 'step': 'deploy', 'round': 1, 'history': [], 'project': project, 'repo': repo, 'pid': None,
              'log': None, 'started': NOW, 'files': ['hub-web/a.py'], 'merge_sha': git(repo, 'rev-parse', 'HEAD'),
              'full_verified': git(repo, 'rev-parse', 'HEAD^{tree}'), **kw}
        qr.save(st)
        return st

    def step(self, st, now=NOW):
        return qr._step_deploy(st, {'id': st['id']}, {}, {}, now)

    def test_deploys_from_its_own_repository(self):
        self.assertEqual(self.step(self.card())['action'], 'deploy')
        self.assertEqual(self.launched, [([os.path.join(self.shop, 'deploy.sh')], self.shop)])

    def test_reverted_in_its_own_repository_does_not_deploy(self):
        st = self.card()
        git(self.shop, 'commit', '--allow-empty', '-qm', f'Undo\n\nThis reverts commit {st["merge_sha"]}.')
        self.assertEqual(self.step(st)['action'], 'park')
        self.assertEqual(self.launched, [])

    def test_live_checks_come_only_from_cards_of_the_same_project(self):
        self.card('s2', live_checks=['shop check'], started=NOW + 1)
        self.card('c1', 'core', live_checks=['core check'], started=NOW + 1)
        self.step(self.card())
        self.assertIn('shop check', str(self.launched))
        self.assertNotIn('core check', str(self.launched))

    def test_a_card_that_waits_for_its_own_project_does_not_hold_up_another(self):
        put(os.path.join(self.shop, 'deploy.sh'), 'edited\n')
        shop, core = self.card(), self.card('c1', 'core', started=NOW + 1)
        a = self.step(shop)
        self.assertEqual(a['action'], 'wait')
        self.assertIn('uncommitted changes: deploy.sh;', a['reason'])
        self.assertEqual(self.step(core)['action'], 'deploy')
        qr.save(core)
        git(self.shop, 'commit', '-qam', 'by hand')
        self.assertIn('deploy lock held by c1', self.step(shop)['reason'])       # one deploy at a time, whatever the project

    def test_rollback_of_other_cards_looks_for_this_merge_in_its_own_repository(self):
        guard = mock.Mock()
        guard.read_reverted.return_value = {'reverted': []}
        guard.read_last.return_value = {'commit': git(self.shop, 'rev-parse', 'HEAD')}
        self.enterContext(mock.patch.object(qr, '_guard', return_value=guard))
        self.enterContext(mock.patch.object(qr, 'park_reverted_cards', return_value=['s2']))
        self.enterContext(mock.patch.object(qr, 'poll', return_value=4))
        log = os.path.join(self.tmp, 'deploy.log')
        put(log, 'rolled back\n')
        self.assertEqual(self.step(self.card(pid=1, log=log))['action'], 'close')


if __name__ == '__main__':
    unittest.main()
