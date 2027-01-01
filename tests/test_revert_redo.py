"""A card rolled back after its merge keeps its branch and work copy; a resume at build or scope first merges main, then reverts that revert.
Replayed on a real git repository with a fixed clock: merge → verify fails on main → rollback → resume."""
import _util  # noqa: F401  replaces HOME first
import json, os, subprocess, tempfile, unittest
from unittest import mock

import quest_runner
import rescue

NOW = 1_800_000_000


def git(cwd, *a):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-C', cwd, *a],
                          capture_output=True, text=True, check=True).stdout.strip()


def put(path, text):
    with open(path, 'w') as f:
        f.write(text)


class RevertRedoTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {
            'AVALON_STATE': os.path.join(tmp, 'state'),
            'GIT_AUTHOR_DATE': f'@{NOW} +0000', 'GIT_COMMITTER_DATE': f'@{NOW} +0000',
        }))
        self.repo, self.wt = os.path.join(tmp, 'repo'), os.path.join(tmp, 'wts', 'wt-1234abcd')
        os.makedirs(self.repo)
        git(self.repo, 'init', '-q', '-b', 'main')
        put(os.path.join(self.repo, 'a.txt'), 'one\n')
        git(self.repo, 'add', '.'), git(self.repo, 'commit', '-qm', 'base')
        # the card's branch: changes a.txt, adds b.txt
        git(self.repo, 'worktree', 'add', '-q', '-b', 'avalon/wt-1234abcd', self.wt)
        put(os.path.join(self.wt, 'a.txt'), 'one\ntwo\n')
        put(os.path.join(self.wt, 'b.txt'), 'new\n')
        git(self.wt, 'add', '.'), git(self.wt, 'commit', '-qm', 'card change')
        self.change = git(self.repo, 'diff', 'main', 'avalon/wt-1234abcd')
        # dispatch wt merge: merge with --no-ff, then delete the work copy and the branch
        git(self.repo, 'merge', '--no-ff', '--no-edit', '-m', 'Merge branch avalon/wt-1234abcd', 'avalon/wt-1234abcd')
        git(self.repo, 'worktree', 'remove', '--force', self.wt)
        git(self.repo, 'branch', '-D', 'avalon/wt-1234abcd')
        self.backlog = os.path.join(tmp, 'tasks.json')
        put(self.backlog, json.dumps({'tasks': [{'id': 'q1', 'status': 'paused'}]}))
        log = os.path.join(tmp, 'verify.log')
        put(log, 'size budget exceeded\n')
        self.st = {'id': 'q1', 'kind': 'write', 'step': 'verify', 'round': 1, 'history': [], 'repo': self.repo, 'log': log,
                   'wt': 'wt-1234abcd', 'wt_path': self.wt, 'merge_sha': git(self.repo, 'rev-parse', 'HEAD'), 'pid': None}
        for target in ('quest_runner._finish_task', 'quest_runner.observability.close', 'quest_ledger.record_close', 'quest_k.calibrate'):
            self.enterContext(mock.patch(target, return_value=None))

    def _fail_verify(self):
        with mock.patch.object(quest_runner, 'poll', return_value=1):
            return quest_runner._step_verify(self.st, {'id': 'q1'}, {}, None, NOW)

    def test_revert_keeps_branch_and_worktree(self):
        act = self._fail_verify()
        self.assertTrue(act['rolled_back'])
        self.assertIn('reverted', act['reason'])
        self.assertTrue(self.st.get('branch_kept'))
        self.assertTrue(os.path.isdir(self.wt))
        self.assertEqual(git(self.repo, 'rev-parse', 'avalon/wt-1234abcd'), git(self.repo, 'rev-parse', f'{self.st["merge_sha"]}^2'))
        self.assertEqual(self.st['revert_sha'], git(self.repo, 'rev-parse', 'main'))
        self.assertEqual(git(self.repo, 'diff', f'{self.st["merge_sha"]}^1', 'main'), '')     # main really went back

    def test_resume_at_build_reapplies_the_change(self):
        self._fail_verify()
        # after the rollback, main gets one more unrelated commit
        self._other_commit('c.txt')
        acts = rescue.resume('q1', 'build', 'other', why='retry the reverted change', actor='test', force=True, now=NOW + 1,
                             cfg={'wip_live': 1}, backlog=self.backlog, locked=True)
        self.assertEqual(acts[0]['action'], 'resume')
        self.st = quest_runner.load('q1')
        self.assertEqual(self.st['step'], 'build')
        br = 'avalon/wt-1234abcd'

        def check_at_launch(st, *_):
            self.assertEqual(git(self.repo, 'diff', 'main', br), self.change)
            self.assertEqual(quest_runner.load('q1')['reapply_sha'], st['reapply_sha'])

        self._resume_build(on_launch=check_at_launch)
        self.assertEqual(git(self.repo, 'rev-parse', br), self.st['reapply_sha'])
        self.assertEqual(git(self.repo, 'rev-parse', f'{self.st["reapply_sha"]}^'), self.st['redo_main_sha'])
        self.assertIn(self.st['revert_sha'], git(self.repo, 'log', '-1', '--format=%B', self.st['reapply_sha']))
        self.assertEqual(git(self.repo, 'merge-base', 'main', br), git(self.repo, 'rev-parse', 'main'))
        self.assertIn('reapplied', [h['event'] for h in self.st['history']])
        # entering build again (for example in a fix round) does not do it twice
        self.assertIsNone(quest_runner._redo_reverted(self.st, NOW))
        self.assertEqual(git(self.repo, 'rev-parse', br), self.st['reapply_sha'])

    def test_resume_at_scope_reapplies_the_change(self):
        # the board's default resume: a test_fail starts at scope and build does not run, so scope must first put the changes back on the branch
        self._fail_verify()
        self.st.update(step='scope', pid=None)
        stop = RuntimeError('past redo')
        with mock.patch.object(quest_runner, '_scope_paths', side_effect=stop):
            with self.assertRaises(RuntimeError):
                quest_runner._step_scope(self.st, {'id': 'q1'}, {}, None, NOW)
        br = 'avalon/wt-1234abcd'
        self.assertNotEqual(self.st.get('step'), 'parked')
        self.assertEqual(git(self.repo, 'diff', 'main', br), self.change)
        self.assertEqual(git(self.repo, 'rev-parse', br), self.st['reapply_sha'])
        why, files = quest_runner.scope_check(self.st, ['a.txt', 'b.txt'], lines=False)
        self.assertIsNone(why)
        self.assertEqual(sorted(files), ['a.txt', 'b.txt'])

    def test_rescue_already_reapplied_is_not_redone(self):
        # the rescue with main_moved has already merged main and reverted that revert on the branch: build only records it and does not revert again
        self._fail_verify()
        git(self.wt, 'merge', '--no-edit', 'main')
        git(self.wt, 'revert', '--no-edit', self.st['revert_sha'])
        head = git(self.wt, 'rev-parse', 'HEAD')
        self.st.update(step='build', pid=None)
        launched = []
        with mock.patch.object(quest_runner, '_resume_or_wait_quota', return_value=None), \
                mock.patch.object(quest_runner.test_select, 'prepare'), \
                mock.patch.object(quest_runner, '_launch_build', side_effect=lambda *a, **k: launched.append(1)), \
                mock.patch.object(quest_runner, '_act', side_effect=lambda st, a, r, *x, **k: {'action': a, 'reason': r}):
            act = quest_runner._step_build(self.st, {'id': 'q1'}, {}, None, NOW)
        self.assertEqual(act['action'], 'advance')
        self.assertEqual(launched, [1])
        br = 'avalon/wt-1234abcd'
        self.assertEqual(git(self.repo, 'rev-parse', br), head)
        self.assertEqual(self.st['reapply_sha'], head)
        self.assertEqual(self.st['redo_main_sha'], git(self.repo, 'rev-parse', f'{head}^'))
        self.assertEqual(git(self.repo, 'diff', 'main', br), self.change)

    def test_resume_rebuilds_a_branch_lost_after_revert(self):
        self._fail_verify()
        git(self.repo, 'worktree', 'remove', '--force', self.wt)               # when an older version has already deleted it
        git(self.repo, 'branch', '-D', 'avalon/wt-1234abcd')
        for key in ('reverted_merge', 'revert_sha', 'reapply_sha', 'redo_main_sha', 'branch_kept'):
            self.st.pop(key)
        self.assertIsNone(quest_runner._redo_reverted(self.st, NOW))
        self.assertEqual(git(self.repo, 'diff', 'main', 'avalon/wt-1234abcd'), self.change)

    def _resume_build(self, on_launch=None):
        with mock.patch.object(quest_runner, '_resume_or_wait_quota', return_value=None), \
                mock.patch.object(quest_runner.test_select, 'prepare'), \
                mock.patch.object(quest_runner, '_launch_build', return_value=None, side_effect=on_launch) as launch:
            self.st.update(step='build', pid=None)
            act = quest_runner._step_build(self.st, {'id': 'q1'}, {}, None, NOW + 2)
        launch.assert_called_once()
        self.assertEqual(act['action'], 'advance')

    def _other_commit(self, name):
        put(os.path.join(self.repo, name), 'other\n')
        git(self.repo, 'add', name), git(self.repo, 'commit', '-qm', f'other work {name}')

    def test_revert_found_by_message_not_head(self):
        # Main gets an unrelated commit after the revert commit is written and before it is recorded: record the real revert, not HEAD.
        git(self.repo, 'revert', '--no-edit', '-m', '1', self.st['merge_sha'])
        revert = git(self.repo, 'rev-parse', 'HEAD')
        self._other_commit('c.txt')
        quest_runner._keep_reverted_branch(self.st, NOW)
        self.assertEqual(self.st['revert_sha'], revert)
        self._resume_build()
        br = 'avalon/wt-1234abcd'
        self.assertEqual(git(self.repo, 'diff', 'main', br), self.change)
        self.assertTrue(os.path.exists(os.path.join(self.wt, 'c.txt')))           # the unrelated commit was not undone

    def _deploy_rollback(self, restore_files=False):
        """The deploy script rolls back (exit 4): this card's merge is undone and listed in the rollback record."""
        if restore_files:                          # fallback: one commit that restores files, without a revert message
            git(self.repo, 'checkout', f'{self.st["merge_sha"]}^1', '--', '.')
            git(self.repo, 'rm', '-q', '--cached', 'b.txt'), os.remove(os.path.join(self.repo, 'b.txt'))
            git(self.repo, 'commit', '-qam', 'restore deployed paths to last good')
        else:
            git(self.repo, 'revert', '--no-edit', '-m', '1', self.st['merge_sha'])
        self._other_commit('d.txt')
        guard = mock.Mock(read_reverted=lambda: {'reverted': [self.st['merge_sha']]}, read_last=lambda: None)
        self.st.update(step='deploy', pid=_util.NO_PID + 4242, log=os.devnull)
        with mock.patch.object(quest_runner, 'poll', return_value=4), \
                mock.patch.object(quest_runner, '_guard', return_value=guard), \
                mock.patch.object(quest_runner, 'park_reverted_cards', return_value=[]), \
                mock.patch.object(quest_runner, '_tail', return_value=['rolled back']):
            act = quest_runner._step_deploy(self.st, {'id': 'q1'}, {}, None, NOW)
        self.assertEqual(self.st['step'], 'parked')
        self.assertIn('合併已撤銷', act['reason'])
        self.assertTrue(self.st.get('branch_kept'))
        self.assertTrue(os.path.isdir(self.wt))

    def test_deploy_rollback_keeps_branch_and_redo_works(self):
        self._deploy_rollback()
        self.assertEqual(self.st['revert_sha'], git(self.repo, 'rev-parse', 'main~1'))
        self._resume_build()
        self.assertEqual(git(self.repo, 'diff', 'main', 'avalon/wt-1234abcd'), self.change)

    def test_deploy_restore_fallback_reapplies_by_cherry_pick(self):
        self._deploy_rollback(restore_files=True)
        self.assertIsNone(self.st['revert_sha'])
        self._resume_build()
        br = 'avalon/wt-1234abcd'
        self.assertEqual(git(self.repo, 'diff', 'main', br), self.change)
        self.assertEqual(git(self.repo, 'rev-parse', br), self.st['reapply_sha'])
        self.assertIsNone(quest_runner._redo_reverted(dict(self.st, reapply_sha=None), NOW))   # already done: only record it
        self.assertEqual(git(self.repo, 'rev-parse', br), self.st['reapply_sha'])

    def _conflicting_main(self):
        """After the rollback, main changes the same lines as the card: applying the change again (reverting that revert) must conflict."""
        self._fail_verify()
        put(os.path.join(self.repo, 'a.txt'), 'one\nthree\n')
        git(self.repo, 'commit', '-qam', 'main edits a.txt')

    def _scope_handoff(self):
        launched = []
        with mock.patch.object(quest_runner, '_launch_build', side_effect=lambda st, task, *a, **k: launched.append(
                    quest_runner.build_prompt(dict(task, contract={}), dict(st, max_diff=800)))), \
                mock.patch.object(quest_runner, '_act', side_effect=lambda st, a, r, *x, **k: {'action': a, 'reason': r}):
            act = quest_runner._step_scope(self.st, {'id': 'q1', 'title': 't'}, {}, None, NOW)
        self.assertEqual((act['action'], len(launched)), ('advance', 1))
        self.assertIn('a.txt', act['reason'])
        self.assertNotEqual(self.st['step'], 'parked')
        return launched[0]

    def _assert_brief(self, prompt):
        self.assertIn('BLOCKER', prompt)
        self.assertIn('a.txt', prompt)
        self.assertIn('conflict markers', prompt)
        self.assertIn('Do not run git', prompt)                             # git cannot run in the sandbox: only edit files
        self.assertNotIn('git revert', prompt)

    def test_reapply_conflict_at_scope_goes_back_to_build(self):
        self._conflicting_main()
        self.st.update(step='scope', pid=None)
        self._assert_brief(self._scope_handoff())
        self.assertEqual(self.st['redo_conflict'], ['a.txt'])
        self.assertEqual(git(self.wt, 'status', '--porcelain'), '')          # conflict and markers are committed: the builder gets a clean work copy
        with open(os.path.join(self.wt, 'a.txt')) as f:
            self.assertIn('<<<<<<<', f.read())
        self.assertEqual(self.st['redo_conflict_sha'], git(self.wt, 'rev-parse', 'HEAD'))
        self.assertNotEqual(git(self.repo, 'rev-list', '--count', 'main..avalon/wt-1234abcd'), '0')   # not deleted by dispatch as an empty branch
        self.assertIn('reapply-conflict', [h['event'] for h in self.st['history']])
        self.assertIsNone(quest_runner._redo_reverted(self.st, NOW))          # not applied again automatically, and not parked

    def test_reapply_conflict_at_build_launches_the_builder_every_resume(self):
        self._conflicting_main()
        for _ in range(2):                                # two resumes both hand it to the builder without parking, each time with the explanation
            self.st.update(step='build', pid=None, fail=None)
            prompts = []
            with mock.patch.object(quest_runner, '_resume_or_wait_quota', return_value=None), \
                    mock.patch.object(quest_runner.test_select, 'prepare'), \
                    mock.patch.object(quest_runner, '_launch_build', side_effect=lambda st, task, *a, **k: prompts.append(
                        quest_runner.build_prompt(dict(task, contract={}), dict(st, max_diff=800)))), \
                    mock.patch.object(quest_runner, '_act', side_effect=lambda st, a, r, *x, **k: {'action': a, 'reason': r}):
                act = quest_runner._step_build(self.st, {'id': 'q1', 'title': 't'}, {}, None, NOW)
            self.assertEqual((act['action'], len(prompts)), ('advance', 1))
            self._assert_brief(prompts[0])

    def test_reapply_conflict_survives_pause_and_resume(self):
        # Paused after the hand-over: the resume clears `fail`; from scope or build it must explain the conflict again and not park.
        self._conflicting_main()
        self.st.update(step='scope', pid=None)
        self._scope_handoff()
        quest_runner.save(self.st)
        for step in ('scope', 'build'):
            acts = rescue.resume('q1', step, 'other', why='paused before commit', actor='test', force=True, now=NOW + 1,
                                 cfg={'wip_live': 1}, backlog=self.backlog, locked=True)
            self.assertEqual(acts[0]['action'], 'resume')
            self.st = quest_runner.load('q1')
            self.assertIsNone(self.st.get('fail'))
            if step == 'scope':
                self._assert_brief(self._scope_handoff())
                continue
            prompts = []
            with mock.patch.object(quest_runner, '_resume_or_wait_quota', return_value=None), \
                    mock.patch.object(quest_runner.test_select, 'prepare'), \
                    mock.patch.object(quest_runner, '_launch_build', side_effect=lambda st, task, *a, **k: prompts.append(
                        quest_runner.build_prompt(dict(task, contract={}), dict(st, max_diff=800)))), \
                    mock.patch.object(quest_runner, '_act', side_effect=lambda st, a, r, *x, **k: {'action': a, 'reason': r}):
                act = quest_runner._step_build(self.st, {'id': 'q1', 'title': 't'}, {}, None, NOW + 2)
            self.assertEqual(act['action'], 'advance')
            self._assert_brief(prompts[0])

    def test_builder_commit_resolves_the_reapply_conflict(self):
        self._conflicting_main()
        self.st.update(step='scope', pid=None)
        self._scope_handoff()
        self.assertEqual(quest_runner.redo_resolved(self.st, NOW)[1], False)   # nothing changed, markers still there: a fix round, not the next step
        self.assertIn('conflict markers still in a.txt', quest_runner.redo_resolved(self.st, NOW)[0])
        put(os.path.join(self.wt, 'a.txt'), 'one\nthree\ntwo\n')      # the builder only edits files (no git); dispatch commits for it
        git(self.wt, 'add', '-A'), git(self.wt, 'commit', '-qm', 'Edit a.txt')
        head = git(self.wt, 'rev-parse', 'HEAD')
        self.assertEqual(quest_runner.redo_resolved(self.st, NOW), (None, False))
        self.assertEqual(self.st['reapply_sha'], head)
        self.assertIsNone(quest_runner.redo_pending(self.st))
        self.assertIsNone(quest_runner._redo_reverted(self.st, NOW))
        self.assertIn('b.txt', git(self.repo, 'diff', '--name-only', 'main', 'avalon/wt-1234abcd'))   # this card's changes are back on the branch

    def test_reapply_conflict_redone_when_branch_was_lost(self):
        # The branch is deleted after the hand-over: a resume must not skip the rebuild, it applies the change again and hands it over.
        self._conflicting_main()
        self.st.update(step='scope', pid=None)
        self._scope_handoff()
        git(self.repo, 'worktree', 'remove', '--force', self.wt)
        git(self.repo, 'branch', '-D', 'avalon/wt-1234abcd')
        self.assertIsNone(quest_runner._redo_reverted(self.st, NOW + 1))
        self.assertEqual(self.st['redo_conflict'], ['a.txt'])
        self.assertEqual(git(self.repo, 'rev-parse', 'avalon/wt-1234abcd'), self.st['redo_conflict_sha'])
        self.assertIn('reapply-conflict-lost', [h['event'] for h in self.st['history']])

    def test_rescue_with_conflicting_reapply_hands_the_card_to_the_builder(self):
        # Rolled back after a failed verify, and main changed the same lines: the rescue goes back to scope and the builder gets the conflict.
        self._conflicting_main()
        self.st.pop('revert_sha'), self.st.pop('reverted_merge')
        self.assertIn('tests on main after merge', rescue.last_park(self.st)[1]['detail'])
        with mock.patch.object(rescue.paths, 'WORKTREES', os.path.dirname(self.wt)), mock.patch.dict(os.environ, {'AVALON_CORE': self.repo}):
            self.assertIsNone(rescue.merge_main(self.st))
        self.assertEqual(git(self.wt, 'status', '--porcelain'), '')
        self.assertEqual(self.st['revert_sha'], git(self.repo, 'rev-parse', 'main~1'))
        self.st.update(step='scope', pid=None)
        self._assert_brief(self._scope_handoff())

    def test_main_rerun_process_lost_reruns_then_reverts_as_environment(self):
        self.st.update(verify_phase='rerun', verify_tests=['test_mod.T.test_x'])
        log = self.st['log']
        with mock.patch.object(quest_runner, '_with_cpu', side_effect=lambda st, cfg, now, go: go(None)), \
                mock.patch.object(quest_runner, 'launch', side_effect=lambda st, *a, **k: st.update(log=log)) as launch, \
                mock.patch.object(quest_runner, 'poll', return_value='died'):
            act = quest_runner._step_verify(self.st, {'id': 'q1'}, {}, None, NOW)
            self.assertEqual((act['action'], self.st['verify_phase']), ('verify', 'rerun'))
            self.assertIn('environment', act['reason'])
            self.assertEqual(launch.call_args.kwargs['cwd'], os.path.join(quest_runner.paths.WORKTREES, 'main-q1'))
            self.assertIn('verify-env-retry', [h['event'] for h in self.st['history']])
            act = quest_runner._step_verify(self.st, {'id': 'q1'}, {}, None, NOW + 1)
        self.assertEqual(launch.call_count, 1)
        self.assertTrue(act['rolled_back'])
        self.assertTrue(act['reason'].startswith('environment (host busy or test process lost), not this card'))
        self.assertNotIn('failed twice', act['reason'])
        self.assertEqual(rescue.classify(self.st)[0], 'transient')

    def test_no_revert_no_redo(self):
        st = dict(self.st, revert_sha=None)
        self.assertIsNone(quest_runner._redo_reverted(st, NOW))
        self.assertNotIn('reapply_sha', st)


if __name__ == '__main__':
    unittest.main()
