"""A second review by another vendor after a merge with a same-vendor review (orchestration/recheck.py): fake dispatch, temporary state."""
import _util  # noqa: F401  replaces HOME first
import paths    # defaults for host paths are written only in paths.py
import json, os, shutil, subprocess, tempfile, unittest
from unittest import mock
import brief, language, quest_runner as qr, recheck

CFG = dict(_util.fixture_config('scheduler.json', load=True), wip_live=2)
NOW, SHA = 1_800_000_000, 'abcdef1234567890'
TASK = {'id': 't1', 'title': 'Fix the thing', 'status': 'todo', 'grade': 'simple', 'priority': 'P2',
        'contract': {'done_when': 'x', 'allowed_paths': ['orchestration/foo.py'], 'max_diff_lines': 50, 'verify': 'ok'}}

class Recheck(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(os.path.expanduser(paths.DEFAULTS['STATE']), ignore_errors=True)
        self.launches, self.cmds, self.gate = [], [], {'ok': True}
        self.backlog = os.path.join(d := tempfile.mkdtemp(), 'tasks.json')
        self.addCleanup(shutil.rmtree, d, True)
        json.dump({'tasks': [dict(TASK)]}, open(self.backlog, 'w'))
        popen = lambda args, **kw: self.launches.append(args[2]) or mock.Mock(pid=_util.NO_PID + len(self.launches))
        run = lambda cmd, **kw: self.cmds.append(cmd) or subprocess.CompletedProcess(cmd, 0, '+x\n', '')
        for p in (mock.patch.object(qr, 'Popen', side_effect=popen), mock.patch.object(qr, 'run', side_effect=run),
                  mock.patch.object(qr, '_alive', return_value=True), mock.patch.object(qr, 'BACKLOG', self.backlog),
                  mock.patch.object(qr, '_review_vendors', return_value=['claude', 'codex']),
                  mock.patch('decide.gate', side_effect=lambda *a, **k: self.gate)):
            p.start()
            self.addCleanup(p.stop)

    def queued(self, impl='claude'):
        self.assertTrue(recheck.enqueue({'id': 't1', 'review_fallback': 'same-vendor', 'merge_sha': SHA, 'built_by': [impl, 'sonnet'],
                                         'reviewed_by': impl, 'files': ['orchestration/foo.py'], 'grade': 'dev'}, NOW))   # its grade was raised

    def finish(self, output, rc=0):
        open(log := recheck._load()['running']['log'], 'w').write(output), open(log + '.rc', 'w').write(f'{rc}\n')

    def advance(self, quota=None, busy=(), now=NOW):
        return recheck.advance(CFG, quota or {'codex': True, 'claude': True}, set(busy), now)

    def test_plain_card_same_vendor_review_flags_and_queues(self):
        qr.start(dict(TASK), CFG, NOW)
        st = dict(qr.load('t1'), step='test', wt='wt-1', wt_path='/tmp/wt')
        open(st['log'] + '.rc', 'w').write('0\n')
        a = qr.advance(st, dict(TASK), CFG, {'codex': False, 'claude': True}, NOW)
        st = qr.load('t1')
        self.assertEqual((a['step'], st['reviewed_by'], st['review_fallback']), ('review', 'claude', 'same-vendor'))
        self.assertIn('ask claude', self.launches[-1])
        st.update(merge_sha=SHA, files=['orchestration/foo.py'])
        self.assertTrue(qr.done(st, NOW)['reason'].startswith('same-vendor review'))
        self.assertEqual(recheck._load()['items'][0], {'id': 't1', 'merge_sha': SHA, 'impl': 'claude', 'reviewer': 'claude', 'title': 'Fix the thing',
                                                  'files': ['orchestration/foo.py'], 'grade': 'simple', 'queued_at': NOW})

    def test_codex_impl_reviewed_by_codex_is_same_vendor(self):
        st = {'id': 't1', 'built_by': ['codex', None]}
        self.assertEqual(qr._reviewer(st, {'codex': True, 'claude': False}), ['codex'])   # no same-vendor review while another vendor has quota
        self.assertTrue(recheck.enqueue(dict(st, merge_sha=SHA, reviewed_by='codex'), NOW))
        self.assertEqual(recheck._load()['items'][0]['impl'], 'codex')

    def test_cross_vendor_review_not_queued(self):
        st = {'id': 't1', 'built_by': ['claude', 'sonnet'], 'review_fallback': 'same-vendor'}
        self.assertEqual(qr._reviewer(st, {'codex': True}), ['codex'])
        self.assertEqual((recheck.enqueue(dict(st, merge_sha=SHA), NOW), recheck._load()['items']), (False, []))

    def test_no_dispatch_without_other_vendor_quota_slot_or_daily_room(self):
        self.queued('claude')
        self.assertEqual(self.advance(quota={'codex': False, 'claude': True}), [])     # the other vendor has no quota (the same vendor's is no help)
        self.gate = {'ok': False}
        self.assertEqual(self.advance(), [])                                           # the 5-hour gate is closed
        self.gate['ok'] = True
        self.assertEqual(self.advance(busy={'a', 'b'}), [])                            # slots are full
        recheck._save(dict(recheck._load(), sent={recheck._day(NOW): 3}))
        self.assertEqual((self.advance(), self.launches), ([], []))                    # the daily limit is reached

    def test_dispatch_is_read_only_on_merge_range(self):
        self.queued('claude')
        self.assertEqual(self.advance()[0]['step'], 'start')
        for part in ('ask codex', '--request recheck:t1 ', '--mode read', '--kind review', f'--dir {qr.MAIN}', '--title-stdin'):
            self.assertIn(part, self.launches[0])
        self.assertNotIn('--model', self.launches[0])
        self.assertIn(['git', '-C', qr.MAIN, 'diff', f'{SHA}^1', SHA], self.cmds)
        sent = open(recheck._load()['running']['log'][:-4] + '.in').read()
        self.assertIn(language.review_bundle('en')[0], sent)
        self.assertIn('Recheck QUEST t1: Fix the thing', sent)
        self.assertEqual(self.advance(), [])                                           # at most one at a time

    def test_save_error_after_launch_does_not_redispatch(self):
        self.queued('claude'), (real := recheck._save, calls := [])
        with mock.patch.object(recheck, '_save', side_effect=lambda q: calls.append(1) or (len(calls) == 2 and 1 / 0) or real(q)):
            self.assertEqual([a['step'] for a in self.advance()], ['start', 'error'])
        self.assertEqual((self.advance(now=NOW + 60), len(self.launches), recheck._load()['sent']), ([], 1, {recheck._day(NOW): 1}))
        self.assertEqual(self.advance(now=NOW + 3600)[0]['step'], 'retry')            # back in the queue after a timeout

    def test_project_work_language_and_interface_language_are_used_on_recheck(self):
        repo = os.path.dirname(self.backlog)
        recheck.enqueue({'id': 't1', 'review_fallback': 'same-vendor', 'merge_sha': SHA, 'built_by': ['claude'],
                         'repo': repo, 'project': 'pilot'}, NOW)
        with mock.patch('projects.work_language', side_effect=lambda project, _: 'zh-TW' if project == 'pilot' else 'en'), \
                mock.patch.object(language, 'interface_language', return_value='en'):
            self.assertEqual(self.advance()[0]['step'], 'start')
        self.assertIn(f'--dir {repo} --work-language zh-TW', self.launches[0])
        self.assertIn(['git', '-C', repo, 'diff', f'{SHA}^1', SHA], self.cmds)
        sent = open(recheck._load()['running']['log'][:-4] + '.in').read()
        self.assertIn('補審 QUEST t1:Fix the thing', sent)
        self.assertIn('用白話英文說明', sent)

    def test_reject_with_blockers_opens_one_fix_card(self):
        self.queued('claude'), self.advance()
        self.finish('VERDICT: REJECT\nBLOCKER: a is wrong\nBLOCKER: b is missing\n')
        self.assertEqual([a['step'] for a in self.advance()], ['reject', 'fix_card'])
        orig, card = json.load(open(self.backlog))['tasks']
        c = card['contract']                                                           # the original card stays closed; its grade is kept
        self.assertEqual((orig['status'], card['grade'], card['priority'], c['allowed_paths']), ('todo', 'simple', 'P1', ['orchestration/foo.py']))
        self.assertTrue('BLOCKER: a is wrong' in c['done_when'] and 'BLOCKER: b is missing' in c['done_when'])
        self.assertEqual((c['verify'], brief.check(card['brief']), card.get('after')), ('tests/run.sh passes, and every BLOCKER has a matching test', [], None))
        self.assertEqual((recheck._load()['items'], recheck._load()['running']), ([], None))

    def test_accept_closes_without_card(self):
        self.queued('codex'), self.advance()
        self.assertIn('ask claude --model sonnet', self.launches[0])
        self.finish('fine\nVERDICT: ACCEPT\n')
        self.assertEqual([a['step'] for a in self.advance()], ['accept'])
        self.assertEqual((len(json.load(open(self.backlog))['tasks']), recheck._load()['items']), (1, []))

    def test_no_verdict_retries_next_day_then_gives_up(self):
        self.queued('claude'), self.advance(), self.finish('若沒有問題，我會以 `VERDICT: ACCEPT` 結尾\nconnection lost', rc=1)
        self.assertEqual([a['step'] for a in self.advance()], ['retry'])
        self.assertEqual(len(self.launches), 1)                                        # not sent again on the same day
        self.advance(now=NOW + 86400), self.finish('still nothing')
        self.assertEqual(self.advance(now=NOW + 86400)[0]['step'], 'gave_up')
        self.assertEqual((self.advance(now=NOW + 2 * 86400), len(self.launches), recheck._load()['items']), ([], 2, []))   # no third attempt

    def test_errors_never_raise(self):
        with mock.patch.object(recheck, '_load', side_effect=RuntimeError('boom')):
            self.assertEqual(self.advance()[0]['step'], 'error')

