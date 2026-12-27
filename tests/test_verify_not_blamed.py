"""Verify fails on main after a merge: failures in the card's own test files revert it. Others run once more; a pass means flaky
(quarantine it, open a card, no revert). If they fail again, they run on the first parent of the merge: failing there too means
broken before (open a card, no revert), a pass there means revert. Quarantined tests still run but do not stop a merge."""
import _util  # noqa: F401  replaces HOME first
import glob, json, os, re, unittest

import quest_runner as qr
import test_quest_runner as T

OTHER = 'FAIL: test_a (test_other.C.test_a)\nTraceback ...\n'


class NotBlamed(T.Base):
    def merged(self, files=('orchestration/foo.py',), output=OTHER):
        self.built()
        self.set_state(step='merge', wt=T.WT, files=list(files))
        self.step()
        self.finish('t1', 1, output)

    def cards(self):
        with open(self.backlog) as f:
            return [t for t in json.load(f)['tasks'] if t.get('test_fix')]

    def test_failure_in_the_cards_own_test_file_reverts_at_once(self):
        self.merged(files=('orchestration/foo.py', 'tests/test_other.py'))
        n = len(self.launches)
        self.assertTrue(self.step()['rolled_back'])
        self.assertEqual(len(self.launches), n)                            # no rerun
        self.assertTrue(any(c[3:] == ['revert', '--no-edit', '-m', '1', '2226035'] for c in self.cmds))

    def test_outside_failure_passing_on_rerun_is_quarantined_not_reverted(self):
        self.merged()
        a = self.step()
        self.assertNotIn('rolled_back', a)
        self.assertIn('-k test_other.C.test_a', self.launches[-1]['sh'])  # only the failing test, on main
        self.finish('t1', 0, 'OK')
        a = self.step()
        self.assertNotIn('rolled_back', a)
        self.assertIn('flaky', a['reason'])
        self.assertEqual(qr.load('t1')['step'], 'done')
        q = qr.quarantined()
        self.assertEqual(list(q), ['test_other.C.test_a'])
        self.assertEqual([c['id'] for c in self.cards()], [q['test_other.C.test_a']['card']])
        self.assertEqual(self.cards()[0]['contract']['allowed_paths'], ['tests/'])

    def test_failing_again_and_on_the_first_parent_is_pre_existing(self):
        self.merged()
        self.step()
        self.finish('t1', 1, OTHER)
        self.step()
        self.assertTrue(any(c[3:5] == ['worktree', 'add'] and c[-1] == '2226035^1' for c in self.cmds))
        self.assertIn('baseline', self.launches[-1]['cwd'])
        self.assertIn('-k test_other.C.test_a', self.launches[-1]['sh'])
        self.finish('t1', 1, OTHER)
        a = self.step()
        self.assertNotIn('rolled_back', a)
        self.assertIn('pre-existing', a['reason'])
        self.assertEqual(len(self.cards()), 1)
        self.assertEqual(qr.quarantined(), {})
        self.assertTrue(any(c[3:5] == ['worktree', 'remove'] for c in self.cmds))

    def test_failing_again_but_passing_without_the_merge_reverts(self):
        self.merged()
        self.step()
        self.finish('t1', 1, OTHER)
        self.step()
        self.finish('t1', 0, 'OK')
        self.assertTrue(self.step()['rolled_back'])
        self.assertEqual(self.cards(), [])

    def test_reverted_baseline_leaves_no_phase_for_the_next_merge(self):
        self.test_failing_again_but_passing_without_the_merge_reverts()
        with open(os.path.join(qr.state_dir('parked'), 't1.json')) as f:
            st = json.load(f)
        self.assertNotIn('verify_phase', st)
        # resumed by a rescue at merge (an old `baseline` does not count); this time the whole suite passes on main, so no revert
        qr.save(dict(st, step='merge', verify_phase='baseline', verify_tests=['test_other.C.test_a']))
        self.step()
        self.finish('t1', 0, 'OK')
        a = self.step()
        self.assertNotIn('rolled_back', a)
        self.assertEqual(qr.load('t1')['step'], 'done')

    def test_unreadable_failure_reverts_as_before(self):
        self.merged(output='Killed\n')
        self.assertTrue(self.step()['rolled_back'])

    def test_quarantined_tests_still_run_but_do_not_block(self):
        qr.quarantine(['test_other.C.test_a'], {'id': 'old'}, 'c1', 'flaky', T.NOW)
        self.merged()
        n = len(self.launches)
        a = self.step()
        self.assertNotIn('rolled_back', a)
        self.assertIn('only quarantined tests failed', a['reason'])
        self.assertEqual(len(self.launches), n)
        self.assertEqual(qr.load('t1')['step'], 'done')

    def test_quarantined_test_does_not_send_the_branch_back(self):
        qr.quarantine(['test_other.C.test_a'], {'id': 'old'}, 'c1', 'flaky', T.NOW)
        self.built()
        self.finish('t1', 1, OTHER)
        self.assertNotEqual(self.step()['action'], 'retry')
        self.finish('t1', 1, OTHER + 'FAIL: test_b (test_x.C.test_b)\n')
        self.set_state(step='test')
        self.assertEqual(self.step()['action'], 'retry')

    def test_parse_failed_tests(self):
        text = ('FAIL: test_a (test_m.C.test_a)\nERROR: setUpClass (test_m.D)\nERROR: test_gone (unittest.loader._FailedTest.test_gone)\n'
                'FAIL: test_c (test_m.E) [sub]\nFAIL: test_a (test_m.C.test_a)\n')
        self.assertEqual(qr.failed_tests(text), ['test_m.C.test_a', 'test_m.D', 'test_gone', 'test_m.E.test_c'])


class BrowserTestsWaitOnState(unittest.TestCase):
    """Browser tests wait for the state of the page and measure no speed by the clock: on a loaded machine that rolls back innocent cards."""
    FIXED = re.compile('wait' + r'(?:_for_t|ForT)imeout\s*\(')
    CLOCK = re.compile(r'Date\.now\(\)\s*-\s*\w+\s*<|time\.(?:time|monotonic)\(\)\s*-\s*\w+\s*<')

    def test_no_fixed_time_waits_or_wall_clock_speed_checks(self):
        bad = []
        for path in sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), '*.py'))):
            with open(path, encoding='utf-8') as f:
                for n, line in enumerate(f, 1):
                    if self.FIXED.search(line) or self.CLOCK.search(line):
                        bad.append(f'{os.path.basename(path)}:{n}')
        self.assertEqual(bad, [])


if __name__ == '__main__':
    unittest.main()
