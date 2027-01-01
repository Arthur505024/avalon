"""dispatch against odd vendor answers: line separators inside JSON, a claude that never answers, a cut-off ledger row, Grok's 402.
Fake outputs only; no agent is called."""
import _util  # first: swaps HOME
import argparse, contextlib, io, json, os, shutil, subprocess, tempfile, unittest
from unittest import mock

import conductor_ledgers

d = _util.load('dispatch_robust', f'{_util.CORE}/skills/dispatch/dispatch')
SEPARATORS = 'a\u2028b\u2029c\x85d'


class OddAnswers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='robust-test-')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for name, val in (('STATE', self.tmp), ('USAGE_DIR', f'{self.tmp}/usage'), ('CLAUDE_STATUS', f'{self.tmp}/none.json')):
            self.enterContext(mock.patch.object(d, name, val))

    def test_line_separators_in_a_reply(self):
        ev = [{'type': 'thread.started', 'thread_id': 't'}, {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': SEPARATORS}},
              {'type': 'turn.completed', 'usage': {'input_tokens': 1, 'output_tokens': 1}}]
        got = d.vendors.parse_codex_jsonl('\n'.join(json.dumps(e, ensure_ascii=False) for e in ev))
        self.assertEqual((got['ok'], got['reply']), (True, SEPARATORS))

    def test_line_separators_in_a_claude_reply(self):
        os.makedirs(f'{self.tmp}/bin')
        with open(f'{self.tmp}/out', 'w') as f:
            f.write(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': SEPARATORS, 'session_id': 's'}, ensure_ascii=False) + '\n')
        with open(f'{self.tmp}/bin/claude', 'w') as f:
            f.write(f'#!/bin/sh\ncat > /dev/null\ncat {self.tmp}/out\n')
        os.chmod(f'{self.tmp}/bin/claude', 0o755)
        a = argparse.Namespace(to='claude', dir=self.tmp, mode='read', kind='chore', task='x', model=None, resume=None, worktree=False, use_worktree=None,
                               conductor=False, json=True, timeout=60, verifying=False, public=False, frm='test', allow_self=False)
        out = io.StringIO()
        with mock.patch.object(d, 'who', return_value={'agents': [{'agent': 'claude', 'ready': True, 'quota': None}]}), \
                mock.patch.dict(os.environ, {'PATH': f'{self.tmp}/bin:/usr/bin:/bin', 'AVALON_DISPATCH_DEPTH': '0'}), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
            d.cmd_ask(a)
        self.assertEqual((e.exception.code, json.loads(out.getvalue())['reply']), (0, SEPARATORS))

    def test_claude_that_never_answers_does_not_stop_who(self):
        with mock.patch.object(d.subprocess, 'run', side_effect=subprocess.TimeoutExpired('claude-usage.sh', 200)):
            self.assertIsNone(d.quota_claude(True))

    def test_a_fable_read_without_an_answer_counts_as_failed(self):
        """Two reads that time out must lead to the paid probe, and neither may raise."""
        os.makedirs(f'{self.tmp}/usage')
        cat, asked = mock.Mock(role_tiers=lambda: {'claude': ['fable']}), []

        def run(cmd, **k):
            asked.append('--model' in cmd)
            raise subprocess.TimeoutExpired(cmd, k['timeout'])
        with mock.patch.object(d.subprocess, 'run', side_effect=run), mock.patch.object(d.shutil, 'which', return_value='/x'), \
                mock.patch.object(d, '_orchestration', return_value=cat), mock.patch.object(d._cu(), 'in_quiet', return_value=False), \
                mock.patch.object(d._cu(), 'fable_probe_due', return_value=(True, 'fable')):
            for want in (1, 2):
                d.fable_probe()
                with open(f'{self.tmp}/usage/usage-command-fails.json') as f:
                    self.assertEqual(json.load(f)['fails'], want)
        self.assertEqual(asked, [False, False, True])

    def test_log_skips_a_cut_off_row(self):
        path = f'{self.tmp}/{conductor_ledgers.DISPATCH_LOG}'
        conductor_ledgers.append(path, {'ts': 1, 'from': 'codex', 'to': 'claude', 'mode': 'read', 'seconds': 1, 'exit': 0, 'task': 'whole row'})
        with open(path, 'a') as f:
            f.write('{"ts": 2, "from": "co')
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            d.cmd_log(argparse.Namespace(n=20, json=False))
        self.assertIn('whole row', out.getvalue())

    def test_a_row_cut_off_inside_a_character_costs_only_that_row(self):
        path = f'{self.tmp}/{conductor_ledgers.DISPATCH_LOG}'
        row = {'ts': 1, 'from': 'codex', 'to': 'claude', 'mode': 'read', 'seconds': 1, 'exit': 0}
        conductor_ledgers.append(path, {**row, 'task': 'row before'})
        with open(path, 'ab') as f:
            f.write('{"ts": 2, "task": "派'.encode()[:-1])
        for after in ((), ('row after',), ('row after', 'one more')):
            if after:
                conductor_ledgers.append(path, {**row, 'task': after[-1]})
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                d.cmd_log(argparse.Namespace(n=20, json=True))
            self.assertEqual([r['task'] for r in json.loads(out.getvalue())], ['row before', *after])
        self.assertEqual(len(conductor_ledgers.read_lines(self.tmp)), 4)           # no empty lines in between

    def test_grok_402_is_a_used_up_quota(self):
        said = 'Internal error: {"message": "API error (status 402 Payment Required): Grok Build usage balance exhausted", "http_status": 402}'      # 2026-12-07
        self.assertEqual(d.vendors.classify(said, d.providers()['grok']['errors']), 'quota_exhausted')


if __name__ == '__main__':
    unittest.main()
