"""A second review by another vendor after a merge with a same-vendor review (orchestration/recheck.py): fake dispatch, temporary state."""
import _util  # noqa: F401  replaces HOME first
import paths    # defaults for host paths are written only in paths.py
import json, os, shutil, subprocess, tempfile, unittest
from unittest import mock
import brief, goals, language, quest_runner as qr, recheck
import test_git_integration as tgi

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

    def reads(self, repo):
        """The compared commits are the one before the merge and the merge, from this repository; nothing is written there."""
        clone = next(c for c in self.cmds if 'clone' in c)
        self.assertEqual(clone[-2], repo)
        self.assertEqual([c[2:] for c in self.cmds if 'update-ref' in c],
                         [[clone[-1], 'update-ref', f'refs/heads/{b}', rev] for b, rev in (('main', f'{SHA}^1'), ('avalon/recheck', SHA))])
        self.assertFalse(os.path.exists(clone[-1]))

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
        self.reads(qr.MAIN)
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
        self.reads(repo)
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
        self.assertEqual((c['verify'], brief.check(card['brief']), card.get('after')), ("the project's test command passes, and every BLOCKER has a matching test", [], None))
        self.assertEqual((recheck._load()['items'], recheck._load()['running']), ([], None))

    def test_the_fix_card_goes_into_the_goal_that_the_merged_card_has_now(self):
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(os.path.dirname(self.backlog), 'private')}))
        first, second = (goals.create(name, 'arthur')['id'] for name in ('Run a marathon', 'Learn to sail'))
        goals.add_milestone(second, {'name': 'Base', 'short': 'base', 'state': 'now', 'needs': []}, 'arthur', 'setup')

        def write(text):
            with open(self.backlog, 'w') as f:
                f.write(text)
        write(json.dumps({'tasks': [dict(TASK, goal=first)]}))
        self.queued('claude'), self.advance()
        self.assertNotIn('goal', recheck._load()['running'])                           # a queue written before cards passed on their goal looks the same
        self.finish('VERDICT: REJECT\nBLOCKER: a is wrong\n')
        write('{"tasks": [')                                                           # cut off: no card without its goal, tried again later
        self.assertEqual([a['step'] for a in self.advance()], ['reject', 'fix_card_wait'])
        write(json.dumps({'tasks': [dict(TASK, goal=second, milestone=0)]}))
        self.assertEqual([a['step'] for a in self.advance(now=NOW + 3600)], ['fix_card'])
        card = json.load(open(self.backlog))['tasks'][1]
        self.assertEqual((card['goal'], card['milestone']), (second, 0))
        goals.set_switch(second, False, 'arthur', 'stop')
        self.assertEqual(goals.hold(card)[1]['goal'], second)

    def test_the_fix_card_keeps_its_milestone_when_the_order_changes_before_the_lock(self):
        import requests
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(os.path.dirname(self.backlog), 'private')}))
        g = goals.create('Run a marathon', 'arthur')['id']
        for name in ('Base', 'Race'):
            goals.add_milestone(g, {'name': name, 'short': name.lower(), 'state': 'next', 'needs': []}, 'arthur', 'setup')
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': [dict(TASK, goal=g, milestone=1)]}, f)
        real = requests._backlog

        def swapped(*a, **k):                                                          # the last moment before the lock of the work list
            goals.reorder_milestones(g, [1, 0], 'arthur', 'race first')
            return real(*a, **k)
        self.queued('claude'), self.advance()
        self.finish('VERDICT: REJECT\nBLOCKER: a is wrong\n')
        with mock.patch.object(requests, '_backlog', swapped), mock.patch('nightly.BACKLOG', self.backlog):
            self.assertEqual([a['step'] for a in self.advance()], ['reject', 'fix_card'])
        with open(self.backlog) as f:
            self.assertEqual([(t['goal'], t['milestone']) for t in json.load(f)['tasks']], [(g, 0)] * 2)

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

    def merged(self, change, base=None):
        """A queued card whose branch is merged in a real repository, with a later commit on main. -> git in that repository"""
        self.enterContext(mock.patch.object(qr, 'run', subprocess.run))
        repo = tgi.branch_repo(self, base or {'keep.txt': 'x\n'}, change)['repo']
        git = lambda *a: subprocess.run(['git', '-C', repo, *a], check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
        merge = git('commit-tree', '-m', 'merge', '-p', 'main', '-p', 'avalon/wt-0000000b', 'avalon/wt-0000000b^{tree}')
        self.merge = merge
        later = git('commit-tree', '-m', 'later', '-p', merge, 'main^{tree}')
        git('update-ref', 'refs/heads/main', later), git('update-ref', '-d', 'refs/heads/avalon/wt-0000000b')
        self.assertTrue(recheck.enqueue({'id': 't1', 'review_fallback': 'same-vendor', 'merge_sha': merge, 'built_by': ['claude'], 'repo': repo,
                                         'project': 'pilot', 'files': ['a.py', 'big.py']}, NOW))      # a project other than core
        return git

    def sent(self):
        self.assertEqual([a['step'] for a in self.advance()], ['start'])
        with open(recheck._load()['running']['log'][:-4] + '.in', encoding='utf-8') as f:
            return f.read()

    def test_whole_files_are_shown_and_the_others_named_with_their_size(self):
        big, png = 'x = 1\n' * 15000, b'\x89PNG\0' * 100
        git = self.merged({'a.py': 'a = 1\n', 'big.py': big, 'logo.png': png, 'old.png': None, 'z.py': 'z = 1\n\0', '說明.md': 'text\n'}, {'keep.txt': 'x\n', 'old.png': png})
        refs = git('for-each-ref')
        text = self.sent()
        for part in ('+a = 1\n', '+z = 1\n', '+++ b/說明.md\n', '- big.py (+15000 -0)\n', f'- logo.png (binary, {len(png)} bytes)\n', '- old.png (binary, deleted)\n',
                     f'git show "{self.merge}:<file>"', f'git diff "{self.merge}^1" {self.merge} -- <file>'):
            self.assertIn(part, text)
        self.assertNotIn(language.PROMPTS['en']['omitted'].split('{rows}')[1], text)   # not the current folder: main has moved on
        self.assertEqual(git('show', f'{self.merge}:big.py'), big.strip())
        self.assertNotIn('big.py', git('ls-tree', '--name-only', 'main'))
        self.assertNotIn('x = 1\n', text)                                              # no part of a file
        self.assertLess(text.index('+z = 1'), text.index('- big.py'))
        self.assertEqual(git('for-each-ref'), refs)                                    # nothing is written to the repository

    def test_a_small_merge_is_shown_whole_with_nothing_left_out(self):
        self.merged({'a.py': 'a = 1\n'})
        text = self.sent()
        self.assertTrue(text.endswith('+++ b/a.py\n@@ -0,0 +1 @@\n+a = 1\n\n'), text[-200:])

    def test_without_a_diff_the_files_of_the_card_are_named(self):
        for broken in ({'side_effect': OSError(28, 'No space left on device')}, {'side_effect': subprocess.TimeoutExpired('git', 60)},
                       {'return_value': subprocess.CompletedProcess([], 128, '', 'fatal')}):
            with self.subTest(broken), mock.patch.object(qr, 'run', **broken):
                self.assertEqual(recheck._diff({'merge_sha': SHA, 'files': ['a.py', 'b.py']}), ('', None))
        for lang in ('en', 'zh-TW'):
            note = recheck._left_out({'merge_sha': SHA, 'files': ['a.py', 'b.py']}, None, language.prompts(lang))
            for part in ('- a.py\n- b.py\n', f'git diff "{SHA}^1" {SHA}', f'git show "{SHA}:<'):
                self.assertIn(part, note)
            self.assertNotIn('+0', note)
        recheck._left_out({'merge_sha': SHA}, None, language.prompts('en'))             # an old item without files

    def test_errors_never_raise(self):
        with mock.patch.object(recheck, '_load', side_effect=RuntimeError('boom')):
            self.assertEqual(self.advance()[0]['step'], 'error')

