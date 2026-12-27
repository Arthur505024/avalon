"""A contract scope edited after the card started counts from the next scope check; the run record keeps only the files added by the ladder."""
import _util  # noqa: F401  replaces HOME first and adds the orchestration path
import unittest

import quest_runner as qr
from test_quest_runner import CFG, CONTRACT, NOW, WT, Base, task


class ScopeContractEdit(Base):
    def setUp(self):
        super().setUp()
        self.cfg = dict(CFG, live_grades=['simple', 'dev'])

    def at_scope(self, names, numstat, **state):
        qr.start(task(), CFG, NOW)
        self.set_state(step='scope', wt=WT, pid=None, **state)
        self.git = {'diff --name-only': names, 'diff --numstat': numstat}

    def test_contract_path_added_after_escalation_passes_scope(self):
        # start → out of scope, one grade higher (the ladder adds skills/x/y.py)
        self.at_scope('orchestration/foo.py\nskills/x/y.py\n', '3\t1\torchestration/foo.py\n4\t0\tskills/x/y.py\n')
        self.assertEqual(self.step()['action'], 'escalate')
        st = qr.load('t1')
        self.assertEqual(st['allowed_extra'], ['skills/x/y.py'])
        self.assertNotIn('allowed', st)
        # the contract in the work list gets one more path, which the branch also changed: the scope check passes
        edited = task(contract=dict(CONTRACT, allowed_paths=CONTRACT['allowed_paths'] + ['orchestration/file-owners.json']))
        self.git = {'diff --name-only': 'orchestration/foo.py\nskills/x/y.py\norchestration/file-owners.json\n',
                    'diff --numstat': '3\t1\torchestration/foo.py\n4\t0\tskills/x/y.py\n2\t0\torchestration/file-owners.json\n'}
        a = self.step(t=edited)
        self.assertEqual((a['action'], qr.load('t1')['step']), ('advance', 'test'), a)

    def test_line_limit_raised_in_the_contract_reaches_a_running_card(self):
        # The limit was 50 at the start, and 61 lines are over it. The contract is changed to 80 later: the next scope check uses the new limit.
        self.at_scope('orchestration/foo.py\n', '60\t1\torchestration/foo.py\n')
        self.assertEqual(qr.load('t1')['max_diff'], 50)
        raised = task(contract=dict(CONTRACT, max_diff_lines=80))
        a = self.step(t=raised)
        self.assertEqual((a['action'], qr.load('t1')['step'], qr.load('t1')['max_diff']), ('advance', 'test', 80))

    def test_legacy_record_with_contract_copy_still_sees_new_contract_path(self):
        self.at_scope('orchestration/foo.py\norchestration/file-owners.json\n',
                      '3\t1\torchestration/foo.py\n2\t0\torchestration/file-owners.json\n',
                      grade='dev', climbed=['grade'], max_diff=400, allowed=list(CONTRACT['allowed_paths']))
        edited = task(contract=dict(CONTRACT, allowed_paths=CONTRACT['allowed_paths'] + ['orchestration/file-owners.json']))
        self.assertEqual(self.step(t=edited)['action'], 'advance')


del Base

if __name__ == '__main__':
    unittest.main()
