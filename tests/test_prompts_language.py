"""Prompts for dispatch and review follow the work language: the English ones have no Chinese, person or machine; both have the same rules."""
import _util  # replaces HOME first
import contextlib, importlib.machinery, importlib.util, os, re, string, tempfile, types, unittest
from unittest import mock

import language
import quest_runner as qr

CJK = re.compile(r'[\u3000-\u9fff\uff00-\uffef]')
PRIVATE = re.compile(r'(?i)arthur|cloudflare|oracle|\bhub /|avalon 裡')
FIXED = ('「白話原因：」', '## 未完成')          # fixed markers that the code splits on: not translated
TASK = {'id': 'q1', 'title': 'Health', 'project': 'core', 'contract': {'done_when': 'ok'}}
ST = {'id': 'q1', 'wt': 'wt-1', 'round': 1}


def bare(text):
    for f in FIXED:
        text = text.replace(f, '')
    return text


@contextlib.contextmanager
def languages(work, iface):
    with mock.patch.object(language, 'work_language', return_value=work), mock.patch.object(language, 'interface_language', return_value=iface):
        yield


class Table(unittest.TestCase):
    def test_both_columns_have_the_same_keys_fields_and_rule_count(self):
        en, zh = language.PROMPTS['en'], language.PROMPTS['zh-TW']
        self.assertEqual(en.keys(), zh.keys())
        fields = lambda t: sorted(f for _, f, _, _ in string.Formatter().parse(t) if f)
        for k in en:
            with self.subTest(k):
                self.assertEqual(fields(en[k]), fields(zh[k]))
                self.assertEqual(en[k].count('\n'), zh[k].count('\n'))
                self.assertIsNone(CJK.search(bare(en[k])))
                self.assertIsNone(PRIVATE.search(en[k] + zh[k]))

    def test_other_languages_use_the_nearest_column(self):
        self.assertIs(language.prompts('zh-CN'), language.PROMPTS['zh-TW'])
        self.assertIs(language.prompts('ja'), language.PROMPTS['en'])


class Review(unittest.TestCase):
    def prompts(self):
        return qr.review_prompt(TASK, ST, 'DIFF'), qr.review_prompt(TASK, dict(ST, round=2, blockers=['fix it']), 'DIFF')

    def test_english_and_chinese(self):
        with languages('en', 'en'):
            for p in self.prompts():
                self.assertIsNone(CJK.search(bare(p)), p)
                self.assertIsNone(PRIVATE.search(p))
        with languages('zh-TW', 'zh-TW'):
            first, second = self.prompts()
        self.assertIn('預設通過', first)
        self.assertIn('第二輪複審', second)
        self.assertIsNone(PRIVATE.search(first + second))

    def test_verdict_lines_are_the_same_in_every_language(self):
        for lang in ('en', 'zh-TW', 'zh-CN', 'ja'):
            for part in language.review_bundle(lang):
                for k in ('BLOCKER:', 'FOLLOWUP:', '(could be a follow-up)', '`VERDICT: ACCEPT`', '`VERDICT: ACCEPT_WITH_FOLLOWUPS`', '`VERDICT: REJECT`'):
                    self.assertIn(k, part)
                self.assertNotIn('{reason}', part)

    def test_plain_reason_is_asked_in_the_interface_language_and_still_parsed(self):
        with languages('en', 'zh-TW'):
            for p in self.prompts():
                self.assertIn('plain Traditional Chinese', p)
        with languages('zh-TW', 'en'):
            for p in self.prompts():
                self.assertIn('用白話英文說明', p)
        reply = 'BLOCKER: a -> foo.py:3 -> KeyError\n白話原因：An empty form breaks the page\nVERDICT: REJECT\n'
        self.assertEqual(qr._brief().parse_review_plain(reply), 'An empty form breaks the page')


    def test_api_data_and_left_out_files_follow_the_work_language(self):
        task = dict(TASK, source='api', note='n', brief={'what': 'w'})
        with languages('en', 'en'):
            p = qr.review_prompt(task, ST, 'DIFF', [('f.py', 3, 4)])
        self.assertIsNone(CJK.search(bare(p)), p)
        self.assertIn('Flag as a blocker any text', p)
        with languages('zh-TW', 'zh-TW'):
            p = qr.review_prompt(task, ST, 'DIFF', [('f.py', 3, 4)])
        self.assertIn('不完整', p)
        self.assertNotIn('outside caller', p)


    def test_left_out_files_are_called_too_long_or_binary_in_every_language(self):
        for lang, words in (('en', ('not shown', 'too long or binary')), ('ja', ('not shown', 'too long or binary')),
                            ('zh-TW', ('太長或是二進位檔', '沒有附上')), ('zh-CN', ('太長或是二進位檔', '沒有附上'))):
            with languages(lang, lang):
                for st in (ST, dict(ST, round=2, blockers=['fix it'])):
                    p = qr.review_prompt(TASK, st, 'DIFF', [('f.py', 3, 4), ('a.png', None, 7)])
                    for part in (*words, '- f.py (+3 -4)\n- a.png (binary, 7 bytes)\n'):
                        self.assertIn(part, p)


class Build(unittest.TestCase):
    """Build prompts of the first round and of a fix round (rescue instructions, the last reason, a conflict from applying again)."""
    def prompt(self, work, iface='en'):
        task = dict(TASK, source='api', note='n', brief='b', origin_words=['shorter title'], contract={'done_when': 'ok', 'allowed_paths': ['a.py'], 'verify': 'v'})
        st = dict(ST, max_diff=10, round=2, fail='tests failed', rescuer_why='do X', review_blockers='BLOCKER: b')
        with languages(work, iface), mock.patch.object(qr, 'redo_pending', return_value='conflict in a.py'):
            return qr.build_prompt(task, st)

    def test_english_has_no_chinese_and_names_nobody(self):
        p = self.prompt('en')
        self.assertIsNone(CJK.search(p), p)
        self.assertIsNone(PRIVATE.search(p), p)
        for part in ('the owner can see it', 'build it at run time', 'never read the real clock', 'NEEDS_SCOPE: <path>', 'do X', 'conflict in a.py'):
            self.assertIn(part, p)
        self.assertIn('plain Traditional Chinese', self.prompt('en', 'zh-TW'))    # the result block is for people: it uses the interface language

    def test_chinese_carries_the_same_rules(self):
        p = self.prompt('zh-TW', 'zh-TW')
        self.assertIsNone(PRIVATE.search(p), p)
        for part in ('不是主人親自交辦', '主人可以去哪裡看到什麼', '執行時拼出', '測試不讀真實時鐘', 'NEEDS_SCOPE: <路徑>', 'RESULT_BEGIN', '外部呼叫者'):
            self.assertIn(part, p)
        self.assertNotIn('real clock', p)

    def test_every_language_pack_has_the_same_parts_and_no_name(self):
        from steps import build
        self.assertEqual({len(p) for p in build._PACK.values()}, {13})
        for p in build._PACK.values():
            self.assertIsNone(PRIVATE.search(' '.join(p)))


class OtherPrompts(unittest.TestCase):
    """Prompts for the check of a whole mothership and for the small local model."""
    def test_overall_check_follows_the_work_language(self):
        kids = [{'id': 'k1', 'title': 'Child', 'summary': 'merged'}]
        with languages('en', 'zh-TW'):
            p = qr.final_prompt(TASK, kids)
        self.assertIsNone(CJK.search(p), p)
        self.assertIn('- k1 Child: merged\n', p)
        with languages('zh-TW', 'zh-TW'):
            zh = qr.final_prompt(TASK, kids)
        self.assertIn('整體驗收者', zh)
        for text in (p, zh):
            self.assertIn('`VERDICT: ACCEPT`', text)
            self.assertIn('`BLOCKER:`', text)

    def test_local_model_is_told_the_interface_language(self):
        for work, iface, want in (('en', 'zh-TW', 'Traditional Chinese'), ('ja', 'en', 'English'), ('zh-TW', 'en', '英文'), ('zh-CN', 'zh-TW', '繁體中文')):
            with self.subTest(work=work, iface=iface), languages(work, iface):
                self.assertIn(want, language.prompts(work)['local'].format(lang=language.reply_language(work)))


class DirLanguage(unittest.TestCase):
    def test_dispatch_overrides_the_directory_default_only_when_needed(self):
        import projects
        with tempfile.TemporaryDirectory() as repo:
            data = {'work_language': 'en', 'pilot': {'repo': repo, 'work_language': 'zh-TW'}}
            card = {'project': 'pilot'}
            with mock.patch.object(projects, '_saved_projects', return_value=data), \
                    mock.patch.object(projects, '_raw', return_value=data):
                self.assertEqual(language.dispatch_language_args(card, repo), [])
                self.assertEqual(language.dispatch_language_args(card, os.path.join(repo, 'copy')),
                                 ['--work-language', 'zh-TW'])
                self.assertEqual(language.dispatch_language_args({}, repo), ['--work-language', 'en'])

    def test_a_project_folder_uses_its_own_work_language(self):
        import projects
        with tempfile.TemporaryDirectory() as d:
            data = {'work_language': 'en', 'core': {'work_language': 'zh-TW'}, 'pilot': {'repo': d, 'work_language': 'zh-TW'}}
            with mock.patch.object(projects, '_saved_projects', return_value=data):
                self.assertEqual(language.dir_language(d), 'zh-TW')
                self.assertEqual(language.dir_language(os.path.join(d, 'other')), 'en')

    def test_reading_it_creates_no_settings(self):
        """Reading the language before a dispatch must not create ~/.config: when it exists, the sandbox masks one folder more."""
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {'HOME': home}, clear=True):
            self.assertEqual(language.dir_language(home), 'en')
            self.assertEqual(os.listdir(home), [])

    def test_the_saved_settings_win(self):
        import projects
        with tempfile.TemporaryDirectory() as d, mock.patch.object(projects, '_saved_projects', return_value={'work_language': 'zh-TW', 'core': {}}):
            self.assertEqual(language.dir_language(d), 'zh-TW')


class Preface(unittest.TestCase):
    """Run the real code of dispatch that builds the prompt and stop there; no CLI starts."""
    def ask(self, work, frm='scheduler', agents=False, override=None):
        ld = importlib.machinery.SourceFileLoader('dispatch_prompt_lang', f'{_util.CORE}/skills/dispatch/dispatch')
        d = importlib.util.module_from_spec(importlib.util.spec_from_loader(ld.name, ld))
        ld.exec_module(d)
        with tempfile.TemporaryDirectory() as core, languages(work, 'en'):
            if agents:
                for f in ('AGENTS-BASE.md', 'AGENTS.md'):
                    open(os.path.join(core, f), 'w').close()
            seen = []
            real = language.dispatch_prompt
            def spy(*a, **k):
                seen.append(real(*a, **k))
                raise KeyboardInterrupt          # stop once the prompt is built; no CLI starts
            a = types.SimpleNamespace(to='claude', mode='read', model='sonnet', dir=core, task='DO IT', resume=None, worktree=False,
                                      use_worktree=None, timeout=5, effort=None, kind=None, json=False, work_language=override)
            with mock.patch.object(language, 'dispatch_prompt', spy), mock.patch.object(d.paths, 'CORE', core), self.assertRaises(KeyboardInterrupt):
                d.run_ask(a, d.providers()['claude'], frm, 0, {'quota': None}, [], {}, self.fail)
        return seen[0], core

    def test_english(self):
        for frm in ('scheduler', 'arthur'):
            text, core = self.ask('en', frm)
            self.assertIsNone(CJK.search(text), text)
            self.assertIsNone(PRIVATE.search(text), text)
            self.assertNotIn('AGENTS', text)          # without a rules file, do not mention one
            self.assertTrue(text.endswith('DO IT'))
        text, core = self.ask('en', agents=True)
        self.assertIn(f'- Follow your rules files first ({core}/AGENTS-BASE.md, AGENTS.md).\n', text)

    def test_chinese(self):
        text, core = self.ask('zh-TW', agents=True)
        self.assertIn(f'- 先依你的規則檔行事({core}/AGENTS-BASE.md, AGENTS.md)。\n', text)
        self.assertIn('不得花錢、對外發送、刪除資料', text)
        self.assertIsNone(PRIVATE.search(text))

    def test_quest_uses_its_work_language_in_a_separate_checkout(self):
        text, _ = self.ask('en', override='zh-TW')
        self.assertIn('委託方:scheduler', text)


if __name__ == '__main__':
    unittest.main()
