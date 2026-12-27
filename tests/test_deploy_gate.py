"""The deploy gate waits only for the site's own work: dispatch jobs of the scheduler in separate work copies do not stop a restart."""
import _util
import argparse
import io
from pathlib import Path
import unittest
from unittest.mock import patch

deploy_gate = _util.load('deploy_gate_scope', f'{_util.CORE}/hub-web/deploy_gate.py')
SITE = Path(_util.CORE, 'hub-web')
D = '/x/skills/dispatch/dispatch'


class FakeProcs:
    """A fake process table: pid → (parent pid, argv)."""
    def __init__(self, table):
        self.table = table

    def process_args(self, pid):
        if pid not in self.table:
            raise FileNotFoundError(pid)
        return self.table[pid][1]

    def process_parent(self, pid):
        if pid not in self.table:
            raise FileNotFoundError(pid)
        return self.table[pid][0]

    def stale(self, directory, pid):
        return False


def gate(table, state='{"jobs_running":0,"site_jobs_running":0}'):
    procs = FakeProcs(table)
    lines = '\n'.join(f'{pid} hub {" ".join(args)}' for pid, (_, args) in table.items())
    with patch.object(deploy_gate.subprocess, 'run', return_value=argparse.Namespace(stdout=lines)), \
            patch.dict('sys.modules', {'activity': procs}), patch.object(deploy_gate.sys, 'stdin', io.StringIO(state)), \
            patch('builtins.print') as out:
        deploy_gate.main()
    return out.call_args.args[0]


SITE_PROC = {10: (1, ['/usr/bin/python3', str(SITE / 'server.py')])}
SCHED_PROC = {20: (1, ['/usr/bin/python3', '/x/orchestration/scheduler.py'])}


class SiteScope(unittest.TestCase):
    def test_scheduler_worktree_dispatch_does_not_block(self):
        for args in (['python3', D, 'ask', 'claude', '--from', 'scheduler', '--mode', 'work', '--worktree', '--', 'go'],
                     ['python3', D, 'ask', 'claude', '--from=avalon-request', '--', 'go'],
                     ['python3', D, 'ask', 'codex', '--from', 'hub', '--use-worktree', 'wt-12345678', '--', 'go']):
            with self.subTest(args=args):
                self.assertEqual(gate({**SCHED_PROC, 30: (20, args)}), 0)

    def test_independent_dispatch_comes_off_full_state_total(self):
        args = ['python3', D, 'ask', 'claude', '--from', 'scheduler', '--worktree', '--', 'go']
        self.assertEqual(gate({**SCHED_PROC, 30: (20, args)}, '{"jobs_running":1,"site_jobs_running":0}'), 0)

    def test_site_talk_job_blocks(self):
        self.assertEqual(gate(SCHED_PROC, '{"jobs_running":1,"site_jobs_running":1}'), 1)

    def test_dispatch_under_hub_web_blocks(self):
        args = ['python3', D, 'ask', 'claude', '--from', 'scheduler', '--worktree', '--', 'go']
        self.assertEqual(gate({**SITE_PROC, 31: (10, ['bash', '-c', 'x']), 30: (31, args)}), 1)

    def test_dispatch_without_worktree_or_source_blocks(self):
        args = ['python3', D, 'ask', 'claude', '--from', 'codex', '--mode', 'work', '--', 'run --worktree later']
        self.assertEqual(gate({**SCHED_PROC, 30: (20, args)}), 1)

    def test_unreadable_ancestry_blocks(self):
        args = ['python3', D, 'ask', 'claude', '--from', 'scheduler', '--worktree', '--', 'go']
        self.assertEqual(gate({30: (99, args)}), 1)  # the parent cannot be read: block, to be safe


if __name__ == '__main__':
    unittest.main()
