"""What a project of your own gets to see from Avalon: commits that say what was done, and one clear set of instructions for the builder."""
import _util
import contextlib, io, json, os, re, shutil, subprocess, tempfile, types, unittest
from unittest import mock

import activity
import language
import nightly
import projects
import quest_runner as qr
import requests
from steps import merge_verify

D = _util.load('dispatch_messages', f'{_util.CORE}/skills/dispatch/dispatch')
CARD, CODE = '8a9a1515dc0cbe14', 'wt-1234abcd'
TITLE = "Empty cart: don't crash, show 0.00"
KEY = 'AKIA' + 'Q' * 16
NOW = 1_800_000_000
ID = ('-c', 'user.name=t', '-c', 'user.email=t@localhost')
COMMIT_ORDER = re.compile(r'\bcommit(?:s|ted)?\b|提交|コミット', re.I)


class Title(unittest.TestCase):
    def test_what_passes_and_what_does_not(self):
        self.assertEqual(activity.commit_title(TITLE), TITLE)
        self.assertEqual(activity.commit_title('  two\n lines\x07 '), 'two lines')
        cut = activity.commit_title('word ' * 30)
        self.assertLessEqual(len(cut), 72)
        self.assertTrue(cut.endswith('word...'))
        self.assertLessEqual(len(activity.commit_title('修' * 100)), 72)
        for start in ('[clock-shift] test_confirm_slot.Parks.test_', '先修 '):                # one long word: not only '[clock-shift]...'
            cut = activity.commit_title(start + 'queued_answer_' * 9 if start.isascii() else start + '購物車' * 30)
            self.assertTrue(cut.startswith(start) and len(cut) > 60 and len(cut) <= 72, cut)
        for bad in (None, '', ' \n', 'Rotate the token', f'Use {KEY}', 'x ' * 40 + KEY, 'Call 0912345678', 'my sk-live-1'):       # also when the cut would hide it
            self.assertIsNone(activity.commit_title(bad), bad)
        import config_store
        with mock.patch.object(config_store, 'read', return_value={'words': ['Zorblat']}):
            self.assertIsNone(activity.commit_title('Tune the zorblat page'))

    def test_public_titles_are_checked_as_before(self):
        self.assertEqual(activity.public_title('Fix the cart', 'body'), 'Fix the cart')
        for bad in ("Don't", 'my token', '1234567', 'sk-abc', 'body'):
            self.assertIsNone(activity.public_title(bad, 'the body'), bad)


class Shop(unittest.TestCase):
    """The real wt functions of dispatch in a real repository. Also used by test_public_edition.py."""
    def setUp(self):
        self.dir = d = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        self.repo, self.wts = os.path.join(d, 'shop'), os.path.join(d, 'wts')
        self.enterContext(mock.patch.dict(os.environ, {
            'GIT_TEST_DATE_NOW': str(NOW), 'GIT_AUTHOR_DATE': f'@{NOW} +0000', 'GIT_COMMITTER_DATE': f'@{NOW} +0000',
        }))
        subprocess.run(['git', 'init', '-q', '-b', 'main', self.repo], check=True)
        self.write('cart.py', 'def total(): return 1 / 0\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'init')
        self.title(TITLE)
        for p in (mock.patch.dict(os.environ, qr._git_env()), mock.patch.object(D, 'WT_BASE', self.wts), mock.patch.object(D, 'WT_ACTIVE_DIR', os.path.join(d, 'active')),
                  mock.patch.object(nightly, 'BACKLOG', os.path.join(d, 'tasks.json'))):
            p.start()
            self.addCleanup(p.stop)

    def title(self, title):
        with open(os.path.join(self.dir, 'tasks.json'), 'w') as f:
            json.dump({'tasks': [{'id': 'other', 'title': 'x'}, {'id': CARD, 'title': title}]}, f)

    def write(self, rel, text, root=None):
        with open(os.path.join(root or self.repo, rel), 'w') as f:
            f.write(text)

    def git(self, *a, cwd=None):
        r = subprocess.run(['git', '-C', cwd or self.repo, *ID, *a], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout.strip()

    def work(self, card, code=CODE, new='A = 1\nB = 2\n'):
        """What a build leaves behind, committed by dispatch; the commit message."""
        _, path = D.wt_create(self.repo, code)
        self.write('cart.py', f'def total(): return 0.0  # {code}\n', path)
        self.write('new.py', new, path)
        self.assertTrue(D.wt_finalize(self.repo, code, path, 'claude', card=D.card_title(card))[1])
        return self.git('log', '-1', '--format=%B', f'avalon/{code}')

    def merge(self, card, code=CODE):
        with contextlib.redirect_stdout(io.StringIO()):
            D.cmd_wt(types.SimpleNamespace(wtcmd='merge', code=code, dir=self.repo, head=None, request=card))
        return self.git('log', '-1', '--format=%B')


class Messages(Shop):
    def test_commit_for_a_card_has_its_title_its_id_and_the_files(self):
        self.assertEqual(self.work(CARD), f'{TITLE}\n\nCard {CARD}, built by claude (avalon/{CODE}).\nChanged files:\n- cart.py (+1 -1)\n- new.py (+2 -0)')
        subject, _, rest = self.merge(CARD).partition('\n')
        self.assertEqual((subject, rest.strip()), (f'Merge {CARD}: {TITLE}'[:72], f"Merge branch 'avalon/{CODE}'"))

    def test_every_changed_file_is_named_however_many(self):
        folder = 'd' * 200
        for code, names in (('wt-1234abc0', [f'f{n:02d}.py' for n in range(42)]),
                            ('wt-1234abc1', [f'{folder}/f{n:03d}.py' for n in range(700)])):       # more text than one program argument may hold (128 KiB)
            with self.subTest(len(names)):
                _, path = D.wt_create(self.repo, code)
                os.makedirs(os.path.join(path, folder), exist_ok=True)
                for name in names:
                    self.write(name, 'A = 1\n', path)
                stat, ok = D.wt_finalize(self.repo, code, path, 'claude', card=D.card_title(CARD))
                self.assertTrue(ok, stat[:300])
                text = self.git('log', '-1', '--format=%B', f'avalon/{code}')
                self.assertEqual(text.split('Changed files:\n')[1].splitlines(), [f'- {name} (+1 -0)' for name in names])

    def test_file_names_are_readable(self):
        _, path = D.wt_create(self.repo, CODE)
        name = '購物車 a\u2028b.py'
        self.write(name, 'A = 1\n', path)
        stat, ok = D.wt_finalize(self.repo, CODE, path, 'claude', draft=False, card=D.card_title(CARD))
        self.assertTrue(ok, stat)
        lines = self.git('log', '-1', '--format=%B', f'avalon/{CODE}').split('\n')
        self.assertEqual(lines[0], TITLE)
        self.assertIn(f'- {name} (+1 -0)', lines)

    def test_merge_by_hand_names_the_card_of_the_branch(self):
        self.work(CARD)
        self.assertEqual(self.merge(None), f"{f'Merge {CARD}: {TITLE}'[:72]}\n\nMerge branch 'avalon/{CODE}'")

    def test_long_title_is_cut_and_a_title_with_a_secret_gives_todays_line(self):
        self.title('Every customer sees the delivery date of an order that is split over several parcels')
        first = self.work(CARD).split('\n')[0]
        self.assertTrue(first.startswith('Every customer sees') and len(first) <= 72, first)
        subject = self.merge(CARD).split('\n')[0]
        self.assertTrue(subject.startswith(f'Merge {CARD}: Every customer') and len(subject) <= 72, subject)
        self.title(f'Use {KEY} for the backup')
        text = self.work(CARD, 'wt-1234abce')
        self.assertTrue(text.startswith(f'Edit cart.py (+1 -1)\n\nCard {CARD}, built by claude'), text)
        self.assertNotIn(KEY, text)
        self.git('reset', '-q', '--hard', 'HEAD~1')                          # the merge above
        self.git('worktree', 'remove', '--force', os.path.join(self.wts, 'wt-1234abce'))
        self.assertEqual(self.merge(CARD, 'wt-1234abce'), f"Merge {CARD}\n\nMerge branch 'avalon/wt-1234abce'")

    def test_without_a_card_both_stay_as_they_were(self):
        for n, card in enumerate((None, 'no-such-card')):
            code = f'wt-1234ab{n:02d}'
            self.assertEqual(self.work(card, code), f'Edit cart.py, new.py (+3 -1)\n\navalon/{code}: uncommitted changes by claude')
            self.assertEqual(self.merge(card, code), f"Merge branch 'avalon/{code}'")
            self.git('reset', '-q', '--hard', 'HEAD~1')

    def test_what_a_previous_agent_left_is_committed_under_the_title_too(self):
        _, path = D.wt_create(self.repo, CODE)
        self.write('new.py', 'A = 1\n', path)
        D.wt_attach(self.repo, CODE, self.fail, card=D.card_title(CARD))
        self.assertEqual(self.git('log', '-1', '--format=%s|%b', f'avalon/{CODE}').split('\n')[0],
                         f'{TITLE}|Card {CARD}, built by the previous agent (avalon/{CODE}).')

    def test_merge_is_found_by_the_code(self):
        base = self.git('rev-parse', 'HEAD')
        self.title(f'Follow up on avalon/{CODE}')
        other = 'wt-1234abce'
        self.work(CARD, other)
        self.merge(CARD, other)
        self.title(TITLE)
        self.work(CARD)
        self.merge(CARD)
        found = merge_verify._merge_done({'repo': self.repo, 'wt': CODE, 'merging': base})
        self.assertEqual(found, self.git('rev-parse', 'HEAD'))
        self.git('revert', '--no-edit', '-m', '1', 'HEAD')                   # an undo names the card as well
        self.assertIn(f'Revert "Merge {CARD}: ', self.git('log', '-1', '--format=%s'))

    def test_the_runner_names_the_card(self):
        seen = []
        st = {'id': CARD, 'wt': CODE, 'round': 1, 'refreshed': 1, 'step': 'merge', 'history': [], 'kind': 'change'}
        with mock.patch.object(qr, 'run', side_effect=lambda cmd, **k: seen.append(cmd) or subprocess.CompletedProcess(cmd, 1, '', 'no')), \
                mock.patch.object(qr, 'park'), mock.patch.object(qr, 'save'):
            qr._merge_with_slot(st, 0, None)
        cmd = next(c for c in seen if c[1:3] == ['wt', 'merge'])
        self.assertEqual(cmd[cmd.index('--request') + 1], CARD)


class Prompt(unittest.TestCase):
    """The whole text the builder gets: the build prompt inside the text dispatch puts around it."""
    def built(self, work, test, vendor='claude', boxed=True, verify=None):
        with tempfile.TemporaryDirectory() as repo:
            known = {'core': projects.get('core'), 'shop': dict(projects.get('core'), repo=repo, test=test)}
            with mock.patch.object(projects, 'load', return_value=known):       # a card that says nothing about checking, as review follow-ups are
                requests.submit('r1', 'Health', 'n', 'test', project='shop', allowed_paths=['a.py'], verify=verify,
                                state_dir=os.path.join(repo, 's'), backlog_path=os.path.join(repo, 'b.json'))
            with open(os.path.join(repo, 'b.json')) as f:
                verify = json.load(f)['tasks'][0]['contract']['verify']
            task = {'id': 'q1', 'title': 'Health', 'project': 'shop', 'contract': {'done_when': 'ok', 'allowed_paths': ['a.py'], 'verify': verify}}
            st = {'id': 'q1', 'wt': 'wt-1', 'round': 1, 'max_diff': 10, 'project': 'shop', 'repo': repo}
            seen, real = [], language.dispatch_prompt

            def stop(*a, **k):
                seen.append(real(*a, **k))
                raise KeyboardInterrupt                                      # composed: no program is started
            a = types.SimpleNamespace(to=vendor, mode='work', model='m', dir=repo, resume=None, worktree=True, use_worktree=None, timeout=5, effort=None,
                                      kind='write', json=False, work_language=work, request='q1')
            env = {'AVALON_CLAUDE_SANDBOX_TEST': '1'} if boxed else {}
            with mock.patch.object(projects, '_raw', return_value=known), mock.patch.object(projects, '_saved_projects', return_value=None), \
                    mock.patch.object(language, 'work_language', return_value=work), mock.patch.object(language, 'interface_language', return_value='en'), \
                    mock.patch.object(language, 'dispatch_prompt', stop), mock.patch.dict(os.environ, env), \
                    mock.patch.multiple(D, wt_create=mock.Mock(return_value=('wt-1', repo)), wt_lock_acquire=mock.Mock(return_value=1)):
                a.task = qr.build_prompt(task, st)
                with self.assertRaises(KeyboardInterrupt):
                    D.run_ask(a, D.providers()[vendor], 'scheduler', 0, {'quota': None}, [], {}, self.fail)
        return seen[0]

    def test_one_instruction_about_commits_whatever_the_sandbox(self):
        for work in ('en', 'zh-TW', 'zh-CN', 'ja'):
            for vendor, boxed in (('claude', True), ('claude', False), ('codex', False), ('gemini', False)):
                with self.subTest(work=work, vendor=vendor, boxed=boxed):
                    text = self.built(work, 'make check', vendor, boxed)
                    said = [s for s in re.split(r'(?<=[.。\n])', text) if COMMIT_ORDER.search(s)]
                    self.assertEqual(len(said), 1, said)
                    self.assertRegex(said[0], 'committed for you|會替你提交')
                    self.assertNotRegex(text, r'git (add|commit)')

    def test_names_the_projects_own_test_command(self):
        for work in ('en', 'zh-TW', 'zh-CN', 'ja'):
            with self.subTest(work):
                own = self.built(work, 'cd app && make check')
                self.assertIn('`cd app && make check`', own)
                self.assertNotIn('tests/run.sh', own)
                self.assertNotIn('test-slot', own)
                script = 'tests/run.sh'
                for command in (script, './' + script):
                    avalon = self.built(work, command)
                    self.assertIn('tests/run.sh', avalon)
                    self.assertIn('docs/test-slot.md', avalon)

    def test_older_default_verify_uses_the_projects_command(self):
        text = self.built('en', 'make check', verify='Run tests/run.sh and verify the requested behavior.')
        self.assertIn('`make check`', text)
        self.assertNotIn('tests/run.sh', text)
        self.assertIn('- verify:Check rounding on an empty cart', self.built('en', 'make check', verify='Check rounding on an empty cart'))

    def test_two_projects_in_one_repository_each_get_their_own_command(self):
        with tempfile.TemporaryDirectory() as repo:
            data = {'web': {'repo': repo, 'test': 'npm test'}, 'api': {'repo': repo, 'test': 'go test ./...'},
                    'other': {'repo': repo + '/elsewhere', 'test': 'tests/run.sh'}}
            with mock.patch.object(projects, '_raw', return_value=data), mock.patch.object(projects, '_saved_projects', return_value=None):
                self.assertIn('`go test ./...`', language.tests_note('en', repo, 'api'))
                self.assertIn('`npm test`', language.tests_note('en', repo))
                self.assertIn('`npm test`', language.tests_note('en', repo, 'other'))
                self.assertNotIn('`', language.tests_note('en', repo + '/unknown', 'gone'))

    def test_forbidden_words_only_in_tests(self):
        for work, words in (('en', ('Only in tests and test data: build it at run time', 'stop and ask, with a NEEDS_SCOPE line or one sentence')),
                            ('zh-TW', ('只有測試與測試資料可以在執行時拼出', '停下來問,寫一行 NEEDS_SCOPE'))):
            text = self.built(work, 'make check')
            for w in words:
                self.assertIn(w, text)


if __name__ == '__main__':
    unittest.main()
