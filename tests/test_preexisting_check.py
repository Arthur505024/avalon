"""The check "was it broken before the merge?". When a merge breaks a test, the version before the merge must be checked out outside the state
folder: the test guard blocks every file access there, so the comparison would always fail, the break would count as older than the merge, the
card would not be rolled back and main would stay red. The old version is therefore checked out where the work copies are, and only the same
failing test ids there count as broken before (opens a P0 card); otherwise the merge is rolled back."""
import _util  # noqa: F401  replaces HOME first
import json, os, unittest

import paths
import quest_runner as qr
import test_quest_runner as T

TID = 'test_engine_whitelist.EngineWhitelist.test_whitelist_modules_import_only_whitelisted_locals'
AFTER = f'FAIL: test_whitelist_modules_import_only_whitelisted_locals ({TID})\nReleaseError: orchestration/quest_runner.py imports review_cooldown\n'
# output of a blocked old version: the guard of the state folder stops every test file, other ids fail, and the test in question never ran
GUARDED = ('ERROR: test_aistudio (unittest.loader._FailedTest.test_aistudio)\n'
           'RuntimeError: test touched the real state folder (os.listdir): ...\n')


def brief_ok(task):
    import brief
    return brief.ok_for_gate(task)


class PreExistingCheck(T.Base):
    def to_baseline(self):
        """Merge (with a new import) → the suite fails on main → fails again → the same tests run on the version before the merge."""
        self.built()
        self.set_state(step='merge', wt=T.WT, files=['orchestration/quest_runner.py', 'orchestration/review_cooldown.py'])
        self.step()
        self.finish('t1', 1, AFTER)
        self.step()                                          # rerun
        self.finish('t1', 1, AFTER)
        self.step()                                          # baseline
        return self.launches[-1]

    def cards(self):
        with open(self.backlog) as f:
            return [t for t in json.load(f)['tasks'] if t.get('test_fix')]

    def test_baseline_checkout_is_outside_the_state_folder(self):
        cwd = self.to_baseline()['cwd']
        state = os.path.realpath(paths.STATE) + os.sep
        self.assertFalse((os.path.realpath(cwd) + os.sep).startswith(state), cwd)
        self.assertTrue(os.path.realpath(cwd).startswith(os.path.realpath(paths.WORKTREES) + os.sep), cwd)
        self.assertTrue(any(c[3:5] == ['worktree', 'add'] and c[-2] == cwd and c[-1] == '2226035^1' for c in self.cmds))
        self.assertIn(f'-k {TID}', self.launches[-1]['sh'])
        self.assertEqual(qr.load('t1')['baseline_sha'], 'abc1234')       # records the commit that was really tested

    def test_12_11_new_import_fails_only_after_merge_reverts(self):
        self.to_baseline()
        self.finish('t1', 1, GUARDED)                        # exit code not 0, but another test failed: not reproduced
        a = self.step()
        self.assertTrue(a['rolled_back'])
        self.assertTrue(any(c[3:] == ['revert', '--no-edit', '-m', '1', '2226035'] for c in self.cmds))
        self.assertEqual(self.cards(), [])

    def test_passing_on_pre_merge_commit_reverts(self):
        self.to_baseline()
        self.finish('t1', 0, 'OK')
        self.assertTrue(self.step()['rolled_back'])
        self.assertEqual(self.cards(), [])

    def test_genuinely_pre_existing_opens_a_p0_card_and_keeps_the_merge(self):
        self.to_baseline()
        self.finish('t1', 1, AFTER)
        a = self.step()
        self.assertNotIn('rolled_back', a)
        self.assertIn('pre-existing', a['reason'])
        self.assertIn('abc1234', a['reason'])
        [card] = self.cards()
        self.assertEqual(card['priority'], 'P0')
        self.assertEqual(card['test_fix'], TID)
        self.assertNotIn('quarantine', card['contract']['done_when'])
        self.assertEqual(qr.quarantined(), {})
        self.assertNotIn('baseline_sha', qr.load('t1'))

    def test_existing_lower_priority_fix_card_is_raised_to_p0(self):
        with open(self.backlog) as f:
            d = json.load(f)
        d['tasks'].append({'id': 'old1', 'status': 'todo', 'test_fix': TID, 'priority': 'P2'})
        with open(self.backlog, 'w') as f:
            json.dump(d, f)
        self.to_baseline()
        self.finish('t1', 1, AFTER)
        self.assertIn('old1', self.step()['reason'])
        [old] = self.cards()
        self.assertEqual((old['id'], old['priority']), ('old1', 'P0'))
        self.assertTrue(brief_ok(old))

    def test_partly_reproduced_reverts(self):
        two = AFTER + 'FAIL: test_b (test_x.C.test_b)\n'
        self.built()
        self.set_state(step='merge', wt=T.WT, files=['orchestration/quest_runner.py'])
        self.step()
        self.finish('t1', 1, two)
        self.step()
        self.finish('t1', 1, two)
        self.step()
        self.finish('t1', 1, 'FAIL: test_b (test_x.C.test_b)\n')   # only test_b was broken before the merge; this merge broke the allowlist test
        a = self.step()
        self.assertTrue(a['rolled_back'])
        [card] = self.cards()                                # a rollback does not repair test_b (main stays red): a P0 card is still opened
        self.assertEqual((card['test_fix'], card['priority']), ('test_x.C.test_b', 'P0'))
        self.assertIn(card['id'], a['reason'])

    def test_p0_card_can_start(self):
        """The new P0 card must pass the start gates, and its scope must allow changes to the code and the allowlist, not only to tests."""
        import brief, scheduler
        self.to_baseline()
        self.finish('t1', 1, AFTER)
        self.step()
        [card] = self.cards()
        self.assertEqual(brief.check(card['brief']), [])
        self.assertTrue(qr.contract_ok(card))
        self.assertTrue(any('orchestration/engine-files.json'.startswith(p) for p in card['contract']['allowed_paths']))
        cfg = {'brief_required_from': '2000-01-01', 'live_grades': ['simple'], 'live_priorities': ['P0', 'P1', 'P2']}
        self.assertIsNone(scheduler.live_gate(card, cfg, 0))


if __name__ == '__main__':
    unittest.main()
