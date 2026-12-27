"""A diff over the prompt's budget: whole files are kept or left out, and the missing ones are listed and recorded."""
import _util  # noqa: F401
import os, unittest
from unittest import mock

import quest_runner as qr
import test_scope_widen as sw
from steps import review as steps_review

ST = {'id': 't1', 'wt': 'wt-1', 'round': 1, 'step': 'test', 'history': []}
TASK = {'id': 't1', 'title': 'x', 'contract': {'done_when': 'd'}}


def fake_git(files):
    """files: {path: diff text}."""
    def g(st, *a):
        if a[0] == 'diff' and '--numstat' in a:
            return ''.join(f'{t.count(chr(10)) + 1}\t2\t{f}\n' for f, t in files.items())
        if a[0] == 'diff' and '--name-only' in a:
            return ''.join(f + '\n' for f in files)
        if a[0] == 'diff' and '--' in a:
            return files[a[-1]]
        if a[0] == 'diff':
            return ''.join(files.values())
        return None
    return g


class T(unittest.TestCase):
    def run_diff(self, files, budget):
        with mock.patch.object(qr, '_rgit', fake_git(files)), mock.patch.object(qr, '_changed_names', lambda st: list(files)):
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
        self.assertEqual(om[0][1:], ('1', '2'))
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
