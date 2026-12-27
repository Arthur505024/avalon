"""The wait for the owner before a deploy also looks at the files that were really merged: an old contract without confirm_before_deploy whose
merged diff changes hub-web/quest.html must wait for approval. An explicit false still skips the wait, and the stage record gives the reason."""
import _util  # noqa: F401  replaces HOME first
import json, unittest

import quest_runner as qr
from test_confirm_before_deploy import ConfirmState
from test_quest_runner import Base, CONTRACT, WT, task

OLD = dict({k: v for k, v in CONTRACT.items() if k != 'confirm_before_deploy'},   # a contract older than visual_default: the field is missing
           allowed_paths=['orchestration/quest_runner.py'])                     # the scope alone does not show that the card is visual


class FromDiff(ConfirmState, Base):
    def verified(self, contract, merged):
        """Merged, and the tests on main passed; the diff of the merge commit is `merged`."""
        self.built()
        self.set_state(step='merge', wt=WT, files=list(merged))
        self.step(task(contract=contract))
        self.git['diff --name-only'] = ''.join(f + '\n' for f in merged)
        self.finish('t1', 0, 'OK')
        return self.step(task(contract=contract))

    def notes(self, st_path):
        return [h for h in json.load(open(st_path))['history'] if h['event'] == 'confirm-required']

    def deploys(self):
        return [l for l in self.launches if 'deploy.sh' in l['sh']]

    def test_12_11_old_contract_and_page_in_merged_diff_waits_for_confirm(self):
        a = self.verified(OLD, ['orchestration/quest_runner.py', 'hub-web/quest.html'])
        self.assertEqual((a['action'], a['step']), ('park', 'parked'))
        self.assertIn('awaiting_confirmation', a['reason'])
        self.assertIn(['git', '-C', qr.MAIN, 'diff', '--name-only', '2226035^1', '2226035'], self.cmds)
        n, = self.notes(qr._path('t1', ('parked',)))
        self.assertIn('merged diff touches hub-web pages or styles: hub-web/quest.html', n['detail'])
        self.assertEqual(self.deploys(), [])

    def test_contract_flag_is_named_as_the_reason(self):
        self.verified(dict(OLD, confirm_before_deploy=True), ['hub-web/server.py'])
        n, = self.notes(qr._path('t1', ('parked',)))
        self.assertEqual(n['detail'], 'contract says confirm_before_deploy')

    def test_explicit_false_still_skips(self):
        a = self.verified(dict(OLD, confirm_before_deploy=False), ['hub-web/quest.html'])
        self.assertEqual(a['step'], 'deploy')
        self.assertEqual(self.notes(qr._path('t1')), [])

    def test_non_visual_merged_diff_deploys(self):
        a = self.verified(OLD, ['orchestration/quest_runner.py', 'hub-web/server.py'])
        self.assertEqual(a['step'], 'deploy')

    def test_merged_diff_alone_is_enough(self):
        self.git = {'diff --name-only': 'hub-web/quest.html\n'}
        st = {'id': 't1', 'merge_sha': '2226035', 'files': ['hub-web/server.py'], 'history': [], 'step': 'verify', 'round': 1}
        self.assertEqual(qr._merged_files(st), ['hub-web/quest.html', 'hub-web/server.py'])
        self.assertIn('hub-web/quest.html', qr._confirm_reason(st, task(contract=OLD)))

    def test_scope_files_count_when_git_cannot_read_the_merge(self):
        st = {'id': 't1', 'merge_sha': None, 'files': ['hub-web/app.css'], 'history': [], 'step': 'verify', 'round': 1}
        self.assertEqual(qr._merged_files(st), ['hub-web/app.css'])
        self.assertIn('hub-web/app.css', qr._confirm_reason(st, task(contract=OLD)))


if __name__ == '__main__':
    unittest.main()
