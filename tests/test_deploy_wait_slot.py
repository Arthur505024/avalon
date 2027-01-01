"""A merged card that has to wait before its deploy (for a confirmation, a rejected change, the lock, a clean main checkout) goes back to the queue:
it holds no live slot, says why, and goes on by itself."""
import _util  # noqa: F401  replaces HOME first
import json, os, subprocess, tempfile, unittest
from unittest import mock

import quest_runner as qr
import scheduler
import test_loops
import test_quest_runner as T
from rules import flapping
from test_revert_redo import git, put

NOW = T.NOW


class DeployWait(T.Base):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {'HOME': home}))
        super().setUp()
        self.outside = mock.Mock()
        self.outside.hold.return_value = None
        self.enterContext(mock.patch.object(qr, 'OUTSIDE', self.outside))
        self.enterContext(mock.patch.object(qr, 'ROOM', lambda st: False))       # no slot is free: a merged card needs none
        self.built()
        self.set_state(step='deploy', pid=None, files=['hub-web/x.py'], merge_sha='2226035')
        self.git['rev-list'] = ''

    def waits(self, text, at=NOW):
        for i in range(3):
            a = self.step(now=at + 60 * i)
            self.assertEqual((a['action'], qr.load('t1')['step']), ('wait', 'deploy'))
            self.assertIn(text, a['reason'])
        self.assertEqual(scheduler.live_slots([], {'t1': scheduler.slot_step(qr.load('t1'))}, {}), 0)
        return a['reason']

    def goes_on(self, at=NOW + 300):
        self.assertEqual(self.step(now=at)['action'], 'deploy')
        self.assertNotIn('blocked_by', qr.load('t1'))

    def test_waiting_for_another_cards_confirmation(self):
        qr.save({'id': 't9', 'round': 1, 'history': [], 'step': 'confirm', 'confirm_since': 1})
        self.waits(f'{qr.VISUAL_WAIT} (t9)')
        os.remove(qr._path('t9'))
        self.goes_on()

    def test_waiting_for_a_rejected_change_that_is_still_on_main(self):
        path = os.path.join(qr.state_dir('rejected'), 't9.json')
        put(path, json.dumps({'id': 't9', 'project': 'core', 'repo': qr.MAIN, 'merge_sha': 'bad0bad'}))
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [T.task(), T.task('t9')]}, f)
        self.waits(f'{qr.VISUAL_WAIT} (t9)')
        os.remove(path)
        self.goes_on()

    def test_one_reason_after_the_other_without_a_deploy_in_between(self):
        qr.save({'id': 't9', 'round': 1, 'history': [], 'step': 'confirm', 'confirm_since': 1})
        self.waits(qr.VISUAL_WAIT)
        qr.save({'id': 't9', 'round': 1, 'history': [], 'step': 'deploy', 'pid': _util.NO_PID + 777, 'started': NOW - 10})
        self.waits('deploy lock held by t9', NOW + 300)
        os.remove(qr._path('t9'))
        self.goes_on(NOW + 600)

    def test_undone_while_it_waits_parks_at_once(self):
        qr.save({'id': 't9', 'round': 1, 'history': [], 'step': 'confirm', 'confirm_since': 1})
        self.waits(qr.VISUAL_WAIT)
        self.git['rev-list'] = 'feedbee\n'
        a = self.step(now=NOW + 300)
        self.assertEqual((a['action'], a['rolled_back']), ('park', True))
        with open(qr._path('t1', ('parked',))) as f:
            st = json.load(f)
        self.assertFalse({'blocked_by', 'resume_step'} & set(st))

    def test_many_waits_in_an_hour_do_not_park_a_merged_card(self):
        for i in range(flapping.FLAP_MAX + 1):
            at = NOW + 600 * i
            with mock.patch.object(test_loops, 'checkout_tree', return_value=None):
                self.assertEqual(self.step(now=at)['action'], 'wait')
            self.goes_on(at + 60)
            self.finish('t1', 2)                                   # deploy.sh: a job is running, try again
            self.assertEqual(self.step(now=at + 120)['action'], 'wait')

    # ---- the main checkout, with real git ----
    def main_repo(self):
        repo = self.enterContext(tempfile.TemporaryDirectory())
        for d in ('orchestration', 'backlog'):
            os.makedirs(os.path.join(repo, d))
        git(repo, 'init', '-q', '-b', 'main')
        put(os.path.join(repo, 'orchestration/a.py'), 'a = 1\n')
        put(os.path.join(repo, 'backlog/tasks.json'), '{}\n')
        git(repo, 'add', '.'), git(repo, 'commit', '-qm', 'base')
        self.enterContext(mock.patch.object(qr, 'MAIN', repo))
        self.enterContext(mock.patch.object(qr, 'run', subprocess.run))
        self.set_state(repo=repo, merge_sha=git(repo, 'rev-parse', 'HEAD'))
        return repo

    def test_uncommitted_change_in_the_main_checkout_waits_until_it_is_committed(self):
        repo = self.main_repo()
        put(os.path.join(repo, 'orchestration/a.py'), 'a = 2\n')
        put(os.path.join(repo, 'backlog/tasks.json'), '{"tasks": []}\n')
        reason = self.waits('the main checkout has uncommitted changes: orchestration/a.py;')
        self.assertNotIn('tasks.json', reason)
        git(repo, 'commit', '-qm', 'by hand', 'orchestration/a.py')
        self.goes_on()

    def test_backlog_and_untracked_files_never_hold_a_deploy(self):
        repo = self.main_repo()
        put(os.path.join(repo, 'backlog/tasks.json'), '{"tasks": []}\n')
        put(os.path.join(repo, 'notes.txt'), 'draft\n')
        self.goes_on()

    def test_no_answer_from_git_waits_and_does_not_claim_changes(self):
        self.git['diff --name-only'] = None
        with mock.patch.object(test_loops, 'checkout_tree', return_value=None):
            self.waits('git could not confirm that the main checkout is clean')
        self.goes_on()


if __name__ == '__main__':
    unittest.main()
