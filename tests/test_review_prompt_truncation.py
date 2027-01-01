"""A diff over the prompt's budget: whole files are kept or left out, and the missing ones are listed and recorded."""
import _util  # noqa: F401
import os, tempfile, unittest
from unittest import mock

import quest_board
import quest_detail
import quest_runner as qr
import rescue
import test_scope_widen as sw
import test_git_integration as tgi
from steps import review as steps_review

ST = {'id': 't1', 'wt': 'wt-1', 'round': 1, 'step': 'test', 'history': []}
TASK = {'id': 't1', 'title': 'x', 'contract': {'done_when': 'd'}}


def fake_git(files):
    """files: {path: diff text}."""
    def g(st, *a):
        a = a[2:] if a[:2] == ('-c', 'core.quotePath=off') else a
        if a[0] == 'diff' and '--numstat' in a:
            return ''.join(f'{t.count(chr(10)) + 1}\t2\t{f}\0' for f, t in files.items())
        if a[0] == 'diff' and '--name-only' in a:
            return ''.join(f + '\0' for f in files)
        if a[0] == 'diff' and '--' in a:
            return files[a[-1].removeprefix(steps_review.literal(''))]
        if a[0] == 'diff':
            return ''.join(files.values())
        return None
    return g


class T(unittest.TestCase):
    def run_diff(self, files, budget):
        with mock.patch.object(qr, '_rgit', fake_git(files)), mock.patch.object(qr, '_changed_names', lambda st, real=False: list(files)):
            return qr._review_diff(ST, budget)

    def test_under_budget_unchanged(self):
        files = {'a': 'A' * 10, 'b': 'B' * 10}
        d, om = self.run_diff(files, 100)
        self.assertEqual((d, om), ('A' * 10 + 'B' * 10, []))
        self.assertEqual(qr.review_prompt(TASK, ST, d, om), qr.review_prompt(TASK, ST, d))
        self.assertNotIn('incomplete', qr.review_prompt(TASK, ST, d, om))

    def test_one_huge_file(self):
        d, om = self.run_diff({'big': 'X' * 500}, 100)
        self.assertEqual(d, '')
        self.assertEqual([o[0] for o in om], ['big'])
        self.assertEqual(om[0][1:], (1, 2))
        self.assertIn('- big (+1 -2)', qr.review_prompt(TASK, ST, d, om))

    def test_many_files_some_left_out(self):
        d, om = self.run_diff({'a': 'A' * 40, 'b': 'B' * 80, 'c': 'C' * 40, 'd': 'D' * 40}, 100)
        self.assertEqual(d, 'A' * 40 + 'C' * 40)
        self.assertEqual([o[0] for o in om], ['b', 'd'])
        p = qr.review_prompt(TASK, ST, d, om)
        self.assertIn('The diff above is incomplete', p)
        self.assertIn('- d (+1 -2)', p)

    def test_second_round_prompt(self):
        st = dict(ST, blockers=['fix it'])
        p = qr.review_prompt(TASK, st, 'DIFF', [('f.py', 3, 4)])
        self.assertIn('- f.py (+3 -4)', p)
        self.assertLess(p.index('- f.py'), p.index(qr.REREVIEW_END))


PNG = b'\x89PNG\r\n\x1a\n\0\0\0\rIHDR'


class ContentThatGitTakesForBinary(unittest.TestCase):
    """Programs and text are shown and counted whatever their bytes and the attributes say; everything else is named with its size."""
    def setUp(self):
        self.enterContext(mock.patch.object(qr, '_proj', return_value={'default_branch': 'main'}))

    def diff(self, change, base=None, budget=60000):
        self.st = tgi.branch_repo(self, base or {'keep': ''}, change)
        return qr._review_diff(self.st, budget)

    def test_programs_and_text_are_shown_and_counted(self):
        body = 'echo one\n\0echo two\n'
        for name, x, extra in (('a.py', body, {}), ('b.sh', 'echo one\necho two\n', {'.gitattributes': '*.sh -diff\n'}), ('c.md', body, {'.gitattributes': '* binary\n'}),
                               ('tool', '#!/bin/sh\n' + body, {}), ('run', ('100755', body.encode()), {}), ('é.PY', body, {}), ('Makefile', body, {}),
                               ('page.jsp', body, {}), ('schema.prisma', body, {'.gitattributes': '*.prisma binary\n'}), ('.htaccess', body, {})):
            with self.subTest(name):
                d, om = self.diff({name: x, **extra})
                self.assertEqual(om, [])
                self.assertIn('+echo one\n', d)
                self.assertRegex(d, r'\+␀?echo two\n')
                self.assertNotIn('\0', d)
                n = (x[1].decode() if isinstance(x, tuple) else x).count('\n')
                self.assertEqual(qr.line_counts(self.st)[name][:2], (n, 0))
                self.st['max_diff'] = 1
                self.assertIn('max_diff_lines', qr.scope_check(self.st, ['*'])[0] or '')

    def test_a_lone_carriage_return_does_not_end_the_added_line(self):
        for budget in (60000, 200):                    # the whole change at once, and file by file
            d, _ = self.diff({'a.py': 'x = 1\rimport os\r-y = 2\n', 'b.txt': 'one\r\ntwo\r\n' + 'z' * 90 + '\n'}, budget=budget)
            self.assertIn('+x = 1␍import os␍-y = 2\n', d)
            self.assertNotIn('\r', d)
        self.assertIn('+one\n+two\n', self.diff({'b.txt': 'one\r\ntwo\r\n'})[0])

    def test_a_deleted_and_a_moved_script_are_shown(self):
        script = ''.join(f'echo {i}\n' for i in range(40)) + '\0\n'
        self.assertIn('-echo 7\n', self.diff({'tool': None}, {'tool': '#!/bin/sh\n' + script})[0])
        d, om = self.diff({'tool': None, 'bin/tool': '#!/bin/sh\n' + script.replace('echo 7\n', 'echo seven\n')}, {'tool': '#!/bin/sh\n' + script})
        self.assertIn('-echo 7\n+echo seven\n', d)
        self.assertEqual((om, qr.line_counts(self.st)['bin/tool'][:2]), ([], (1, 1)))

    def test_images_are_named_with_their_size_and_count_no_lines(self):
        for budget in (60000, 10):
            d, om = self.diff({'logo.png': PNG * 400, 'old.png': None, 'b.png': PNG + b'2', 'moved.png': None, 'new.png': b'3' + PNG}, {'old.png': PNG, 'b.png': PNG, 'moved.png': b'3' + PNG}, budget)
            self.assertEqual(sorted(om), [('b.png', None, len(PNG) + 1), ('logo.png', None, len(PNG) * 400), ('moved.png', None, None), ('new.png', None, len(PNG) + 1),
                                          ('old.png', None, None)])
            self.assertNotIn('IHDR', d)
        p = qr.review_prompt(TASK, self.st, d, om)
        self.assertIn(f'- logo.png (binary, {len(PNG) * 400} bytes)', p)
        self.assertIn('- old.png (binary, deleted)', p)
        self.st['max_diff'] = 0
        self.assertIsNone(qr.scope_check(self.st, ['*'])[0])

    def test_no_git_setting_of_the_user_changes_the_text(self):
        self.diff({'a.py': 'x = 1\n', '.gitattributes': '*.py diff=mine\n'})
        home = self.enterContext(tempfile.TemporaryDirectory())
        with open(os.path.join(home, 'config'), 'w') as f:
            f.write('[diff]\n external = false\n noprefix = true\n context = 0\n interHunkContext = 100\n submodule = log\n[core]\n bigFileThreshold = 1\n[color]\n ui = always\n diff = always\n[grep]\n column = true\n[diff "mine"]\n textconv = echo hidden\n command = false\n')
        with mock.patch.dict(os.environ, GIT_CONFIG_GLOBAL=f.name):
            d, om = qr._review_diff(self.st)
            self.assertIn('+++ b/a.py\n@@ -0,0 +1 @@\n+x = 1\n', d)
            self.assertEqual(qr.line_counts(self.st)['a.py'][:2], (1, 0))
            self.assertEqual(self.diff({'tool': '#!/bin/sh\n\0'})[1], [])
            old = [f'line {i}\n' for i in range(60)]
            d, _ = self.diff({'b.py': ''.join('new\n' if i in (10, 50) else x for i, x in enumerate(old))}, {'b.py': ''.join(old)})
            self.assertEqual(qr.line_counts(self.st)['b.py'][:2], (2, 2))      # the lines between the two changes do not count
            self.assertIn(' line 9\n-line 10\n+new\n line 11\n', d)

    def test_a_change_of_bytes_or_line_ends_is_visible(self):
        for old, new, want in ((b'x = "caf\xe9"\n', b'x = "caf\xe8"\n', '-x = "caf\ufffd[E9]"\n+x = "caf\ufffd[E8]"\n'), (b'\xe9\n', b'\\xe9\n', '-\ufffd[E9]\n+\\xe9\n'),
                               (b'\xff\n', '\ufffd[FF]\n'.encode(), '-\ufffd[FF]\n+\ufffd[FFFD][FF]\n'), (b'x\r\n', b'x\n', '-x\u240d\n+x\n'),
                               ('\u2400\n'.encode(), b'\0\n', '-\ufffd[2400]\n+\u2400\n')):
            for budget in (60000, 150):                # with a second file that does not fit
                more = {'z.txt': 'z\n' * 200} if budget == 150 else {}
                self.assertIn(want, self.diff({'a.py': new, **more}, {'a.py': old}, budget)[0])

    def test_names_that_differ_in_one_raw_byte_stay_apart_in_the_list(self):
        _, om = self.diff({'\udcff.md': 'x\n' * 99, '\\xff.md': 'x\n' * 99}, budget=10)
        rows = qr.review_prompt(TASK, self.st, '', om)
        self.assertIn('- \ufffd[FF].md (+99 -0)', rows)
        self.assertIn('- \\\\xff.md (+99 -0)', rows)

    def test_over_the_budget_every_odd_name_is_shown_or_named(self):
        odd = {f: 'x\n' * 200 for f in tgi.RealNames.ODD}
        d, om = self.diff({**odd, 'small é.md': 'here\n', '小\n.png': PNG}, budget=300)
        self.assertIn('+here\n', d)
        self.assertIn('small é.md', d)
        self.assertEqual(sorted(f for f, *_ in om), sorted([*odd, '小\n.png']))
        rows = qr.review_prompt(TASK, self.st, d, om).split('\n- ')
        for want in ('說明.md (+200 -0)', 'a\\nb.md (+200 -0)', '\ufffd[FF].md (+200 -0)', f'小\\n.png (binary, {len(PNG)} bytes)'):
            self.assertTrue(any(r.split('\n')[0] == want for r in rows), want)

    def test_a_file_whose_diff_comes_back_empty_is_named(self):
        files = {'a': 'A' * 80, 'b': '', 'c': 'C' * 40}
        with mock.patch.object(qr, '_rgit', fake_git(files)), mock.patch.object(qr, '_changed_names', lambda st, real=False: list(files)):
            self.assertEqual([f for f, *_ in qr._review_diff(ST, 100)[1]], ['b', 'c'])
        with mock.patch.object(qr, '_rgit', return_value=None), mock.patch.object(qr, '_changed_names', lambda st, real=False: list(files)):
            self.assertEqual([f for f, *_ in qr._review_diff(ST, 100)[1]], ['a', 'b', 'c'])


# The second reviews of 12-29 (17e52325, 82e90322) in short form, without host paths: (first-round list, the one item left open, plain reason)
R_17E5 = (['同鏈的原卡由另一條鏈的卡接手 → 接手卡回滾時後續卡不會停', '後續卡改等接手卡後原卡重開 → 等待紀錄已覆寫原卡', '卡片已有交接分支,採用分支前被暫停 → 仍會採用分支',
           '額度過期已通知,恢復後又過期 → 不再通知', '因前置卡擱置的後續卡,原卡被接手 → 自動恢復等錯對象', '替後續卡新增依賴 → 接手卡覆蓋原本的依賴', '從母卡移除已取消的子卡 → 寫回原始依賴'],
          2, '使用者已按下暫停,排程還是會把交接分支記成已接手。')
R_82E9 = (['節點收到指定新版的工作單 → 載入測試步驟時缺少模組', '只用新版匯出內容執行例行派工檢查 → 匯出目錄沒有 Git 歷史,找不到 `main`', '節點執行派工指令 → 匯出清單缺少用量來源模組'],
          1, '只有新版引擎的節點仍無法完成派工檢查,因為它需要讀取中樞的提交歷史。')


class TurnedFinding(unittest.TestCase):
    """The finding, not the placeholder or the fixed items, reaches the board, the card, the stop reason, the rescue and the next build."""
    setUp, git, commit, reviewed, review = sw.ScopeWiden.setUp, sw.ScopeWiden.git, sw.ScopeWiden.commit, sw.ScopeWiden.reviewed, sw.ScopeWiden.review

    def card(self):
        return quest_detail.detail('sw1', qr.paths.STATE, self.backlog)['review']['blockers']

    def test_replay(self):
        for (items, left, plain), bullet in ((R_17E5, '- '), (R_82E9, '')):
            old, want = [f'BLOCKER: {x}' for x in items], f'BLOCKER: Not fixed: {items[left]}'
            text = '\n'.join([f'{bullet}{"Not fixed" if i == left else "Fixed"}: {x}' for i, x in enumerate(old)] + [f'白話原因:{plain}', 'VERDICT: REJECT\n'])
            with self.subTest(want):
                st = self.reviewed(text)
                self.assertEqual(self.review(st)['action'], 'retry')
                self.assertEqual(st['blockers'], [want])
                self.assertIn(want, st['fail'])                                    # the next build reads this
                row = next(s for s in st['stages'] if s['step'] == 'review')
                self.assertIn(want, row['summary'])                                # the board: the plain reason, else the finding
                self.assertNotIn('Fixed: BLOCKER', row['summary'])
                for summary, shown in ((row['summary'], plain), (row['summary'].split('\n白話原因')[0], want.removeprefix('BLOCKER: '))):
                    self.assertEqual(quest_board._stage_row(dict(row, summary=summary))['blockers'], [shown])
                st = self.reviewed(text, blockers=old, rnd=2, owner_asked=True)
                self.assertEqual(self.card(), old)                                 # the second review has not ended yet
                self.review(st)
                self.assertEqual(st['step'], 'parked')
                self.assertEqual(self.card(), [want])                              # not the items that are fixed
                self.assertEqual(rescue._last_review_blockers(st), (rescue.SECOND_TAG + want, old))   # the rescue still knows what to drop

    def test_card_shows_what_is_open_while_the_owner_is_asked_and_a_newer_list_wins(self):
        st = self.reviewed('Fixed: BLOCKER: a\nNot fixed: BLOCKER: b (could be a follow-up)\nVERDICT: REJECT\n', blockers=['BLOCKER: a', 'BLOCKER: b'], rnd=2)
        self.review(st)
        self.assertEqual((st['owner_step'], self.card()), ('owner', ['BLOCKER: Not fixed: b (could be a follow-up)']))
        for newer, shown in ((['BLOCKER: c'], ['BLOCKER: c']), (None, [])):
            qr.save(dict(st, blockers=newer))
            self.assertEqual(self.card(), shown)


class FullReviewAgain(unittest.TestCase):
    """After an escalation the next review reads the whole change again, with the earlier findings and the lines changed since."""
    setUp, git, commit, reviewed, review = sw.ScopeWiden.setUp, sw.ScopeWiden.git, sw.ScopeWiden.commit, sw.ScopeWiden.reviewed, sw.ScopeWiden.review
    A, B, BODY = 'BLOCKER: orchestration/quest_runner.py:2 loses the flag', 'BLOCKER: orchestration/quest_runner.py:9 sends the note twice', ''.join(f'line {i}\n' for i in range(1, 13))
    CFG = {'ladder': {'models': {'claude': ['sonnet', 'opus']}, 'vendors': ['claude', 'codex']}}

    def branch(self, text, rel='orchestration/quest_runner.py'):
        self.git('checkout', '-q', f'avalon/{sw.WT}')
        self.commit(rel, text)
        self.git('checkout', '-q', 'main')
        return self.git('rev-parse', f'avalon/{sw.WT}').strip()

    def rejected_then_escalated(self):
        """Full review rejects, round 2 is built, its tests fail, the card climbs. -> (state, commit the review saw)"""
        head = self.branch(self.BODY)
        st = self.reviewed(f'{self.A}\n{self.B}\nVERDICT: REJECT\n', built_by=['claude', 'sonnet'], grade='dev')
        self.assertEqual((self.review(st)['action'], st['blockers']), ('retry', [self.A, self.B]))
        self.branch(self.BODY.replace('line 2\n', 'line 2b\n').replace('line 12\n', ''))
        self.branch('NEW = 1\n', 'orchestration/new.py')
        self.assertEqual(qr.climb(st, self.task, self.CFG, 'test still failing after 2 round(s)', sw.NOW)['action'], 'escalate')
        return st, head

    def prompt(self, st, lang='en'):
        with mock.patch.object(qr.language, 'work_language', return_value=lang), mock.patch.object(qr.language, 'interface_language', return_value=lang):
            return qr.review_prompt(self.task, st, *qr._review_diff(st))

    def test_escalation_keeps_the_findings_for_the_next_full_review(self):
        st, head = self.rejected_then_escalated()
        self.assertIsNone(st['blockers'])                                          # not the list-only pass
        self.assertEqual(st['full_review'], {'head': head, 'findings': [self.A, self.B]})
        st = qr.load(st['id'])                                                     # survives the tick
        for lang, parts in (('en', ('Check each earlier finding', 'Review the lines changed since that commit fully', 'data loss, a security or privacy leak, spending without permission, work that stops or repeats, or a done_when line that is not met')),
                            ('zh-TW', ('逐項檢查先前的發現', '那個提交之後改過的行', '資料遺失、安全或隱私外洩、未經允許的花費、工作停擺或重複執行、done_when 有一條沒達成'))):
            with self.subTest(lang=lang):
                p = self.prompt(st, lang)
                for part in (*parts, head[:12], f'{self.A}\n{self.B}', '- orchestration/quest_runner.py: 2, 11\n', '- orchestration/new.py: 1\n', '+line 7\n'):
                    self.assertIn(part, p)                                         # the whole diff is still there
                self.assertNotIn(qr.language.PROMPTS[lang]['again'][:30], p)
                self.assertNotIn(qr.language.PROMPTS[lang]['full_first'], p)

    def test_changed_lines_are_read_from_the_headers_only(self):
        head = self.branch('-- keep\n' * 3 + 'x\n' * 60)
        self.branch('-- keep\n' + '++ b/not/a/file\n' + ''.join('y\n' if i % 30 == 0 else 'x\n' for i in range(60)))
        with open(os.path.join(self.repo, 'orchestration/p.png'), 'wb') as f:
            f.write(b'\0\1')
        self.git('checkout', '-q', f'avalon/{sw.WT}'), self.git('add', 'orchestration/p.png'), self.git('commit', '-qm', 'binary')
        got = steps_review._changed_since({'wt': sw.WT, 'repo': self.repo}, head)
        self.assertEqual(got.split('\n'), ['- orchestration/p.png', '- orchestration/quest_runner.py: 2-3, 33'])

    def test_the_last_list_wins_and_the_next_full_review_replaces_it(self):
        st, _ = self.rejected_then_escalated()
        st['blockers'] = [self.B]                                                  # a second pass left only one open
        qr.keep_findings(st)
        self.assertEqual(st['full_review']['findings'], [self.B])
        st.update(blockers=None, step='review', pid=_util.NO_PID + 4321)
        with open(os.path.join(self.tmp, 'review.log'), 'w') as f:
            f.write(f'{self.A}\nVERDICT: REJECT\n')
        st['log'] = f.name
        self.review(st)
        self.assertEqual(st['full_review'], {'head': self.git('rev-parse', f'avalon/{sw.WT}').strip(), 'findings': [self.A]})

    def test_an_accepting_full_review_also_counts_as_the_last_one(self):
        st, old = self.rejected_then_escalated()
        for tail, left in (('VERDICT: ACCEPT\n', []), ('FOLLOWUP: rename x\nVERDICT: ACCEPT_WITH_FOLLOWUPS\n', ['FOLLOWUP: rename x'])):
            with self.subTest(left=left):
                st.update(blockers=None, step='review', pid=_util.NO_PID + 4321, log=os.path.join(self.tmp, 'accept.log'), full_review={'head': old, 'findings': [self.A]})
                with open(st['log'], 'w') as f:
                    f.write(tail)
                self.review(st)
                self.assertEqual(st['full_review'], {'head': self.git('rev-parse', f'avalon/{sw.WT}').strip(), 'findings': left})

    def test_rebuilt_branch_gets_a_normal_full_review(self):
        st, _ = self.rejected_then_escalated()
        first = self.prompt(dict(st, full_review=None))
        self.git('branch', '-f', f'avalon/{sw.WT}', 'main')
        self.branch('other = 1\n')
        p = self.prompt(st)
        self.assertNotIn(self.A, p)
        self.assertIn(qr.language.PROMPTS['en']['full_first'], p)
        self.assertEqual(p.split('diff(')[0], first.split('diff(')[0])

    def test_first_full_review_is_todays_prompt_plus_one_sentence_and_the_list_pass_is_unchanged(self):
        self.branch(self.BODY)
        st = {'id': 'sw1', 'wt': sw.WT, 'round': 1, 'repo': self.repo}
        for lang, sentence in (('en', 'will not reopen old lines for small things, so list everything you find now'), ('zh-TW', '不會再為小事回頭看舊的行,所以這次就把發現的事一次列完')):
            t = qr.language.PROMPTS[lang]
            p = self.prompt(st, lang)
            self.assertIn(sentence, p)
            rules = p.index('VERDICT: ACCEPT_WITH_FOLLOWUPS')
            self.assertLess(rules, p.index(t['full_first']))                       # right before the diff, nothing else moved
            self.assertTrue(p[p.index(t['full_first']) + len(t['full_first']):].startswith('diff('))
            again = self.prompt(dict(st, round=2, blockers=['BLOCKER: x'], full_review={'head': 'x', 'findings': ['BLOCKER: x']}), lang)
            self.assertIn(t['again'] + 'BLOCKER: x\n\n', again)
            for k in ('full_first', 'full_again'):
                self.assertNotIn(t[k][:20], again)


if __name__ == '__main__':
    unittest.main()
