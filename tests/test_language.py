"""Work language and reply instructions: pure functions, no clock."""
import _util  # noqa: F401
import unittest
from unittest import mock

import language
import quest_runner


class LanguageTest(unittest.TestCase):
    def test_project_override_wins_and_the_default_is_english(self):
        data = {'work_language': 'en', 'core': {'work_language': 'ja', 'test': 't'}}
        self.assertEqual(language.work_language({'project': 'core'}, data), 'ja')
        self.assertEqual(language.work_language({'project': 'pilot'}, data), 'en')
        self.assertEqual(language.work_language(None, {}), 'en')

    def test_words_pick_the_column_and_default_to_the_interface_language(self):
        table = {'en': 'yes', 'zh-TW': '是'}
        self.assertEqual([language.words(table, x) for x in ('en', 'ja', 'xx', '', 'zh-TW', 'zh-CN')], ['yes'] * 4 + ['是'] * 2)
        for iface, want in (('en', 'yes'), ('ja', 'yes'), ('zh-CN', '是')):
            with mock.patch.object(language, 'interface_language', return_value=iface):
                self.assertEqual(language.words(table), want)
        self.assertIs(language.prompts(None), language.PROMPTS['en'])

    def test_reply_review_child_and_report_follow_the_work_language(self):
        ja, en = language.reply_instruction('ja'), language.reply_instruction('en')
        self.assertNotEqual(ja, en)
        self.assertIn('白話原因', ja)
        self.assertNotIn('繁體中文', ja)
        mark = language.reply_instruction('zh-TW')
        self.assertTrue(all(mark in part for part in language.review_bundle('zh-TW')))
        rules, end = language.review_bundle('ja')
        self.assertNotIn('繁體中文', rules)
        self.assertNotIn('繁體中文', end)
        self.assertIn('白話原因', rules)
        self.assertNotIn('繁體中文', language.child_brief_line('ja', 'en'))
        ja_report = language.report_prompt('ja', 'en', 'q1', 'Health', 'note', 'done')
        en_report = language.report_prompt('en', 'zh-TW', 'q1', 'Health', 'note', 'done')
        self.assertNotEqual(ja_report, en_report)
        self.assertIn('REPORT_BEGIN', ja_report)
        self.assertIn('英語', ja_report)
        self.assertIn('Traditional Chinese', en_report)
        self.assertNotIn('繁體中文', ja_report)

    def test_english_work_keeps_the_review_wording_the_runner_already_uses(self):
        task = {'id': 'q1', 'title': 'Health', 'project': 'core', 'contract': {'done_when': 'ok'}}
        second = quest_runner.review_prompt(task, {'id': 'q1', 'wt': 'wt-1', 'round': 2, 'blockers': ['fix it']}, 'diff')
        self.assertIn(quest_runner.REREVIEW_END, second)
        self.assertIn('白話原因', second)
        plan = quest_runner.plan_prompt(task, {'id': 'q1', 'round': 1}, {})
        self.assertIn('brief', plan)
        self.assertIn('PLAN_BEGIN', plan)

    def test_second_review_holds_the_contract_as_it_is_now(self):
        task = {'id': 'q1', 'title': 'Health', 'contract': {'done_when': 'saves {all}. Accepted: a save in the same instant'}}
        st = {'id': 'q1', 'wt': 'wt-1', 'round': 2, 'blockers': ['BLOCKER: loses a save']}
        for lang, rule in (('en', 'judged as fixed'), ('ja', 'judged as fixed'), ('zh-TW', '就判「已修」'), ('zh-CN', '就判「已修」')):
            with self.subTest(lang), mock.patch.object(language, 'work_language', return_value=lang):
                done = task['contract']['done_when']
                text = quest_runner.review_prompt(task, st, 'DIFF')
                self.assertIn(rule, text)
                self.assertLess(text.index('BLOCKER: loses a save'), text.index(done))
                self.assertLess(text.index(done), text.index('DIFF'))
                changed = quest_runner.review_prompt(dict(task, contract={'done_when': 'NEW TEXT'}), st, 'DIFF')
                self.assertIn('NEW TEXT', changed)
                self.assertNotIn(done, changed)
                t = language.prompts(lang)
                self.assertNotIn(rule, quest_runner.review_prompt(dict(task, contract={}), st, 'DIFF'))
                api = quest_runner.review_prompt(dict(task, source='api', contract={'done_when': 'a\nb'}), st, 'DIFF')
                self.assertIn(t['api_data'], api)                     # text from outside stays quoted data
                self.assertIn('"a\\nb"', api)

    def test_build_prompt_follows_the_project_work_language_and_names_the_interface(self):
        data = {'work_language': 'en', 'interface_language': 'zh-TW', 'core': {'work_language': 'ja'}}
        task = {'id': 'q1', 'title': 't', 'contract': {'done_when': 'd', 'allowed_paths': ['x'], 'verify': 'v'}}
        st = {'max_diff': 10, 'wt': 'w', 'id': 'q1'}
        with mock.patch('projects._data', side_effect=lambda d=None: data if d is None else d), \
                mock.patch('projects.interface_language', return_value='zh-TW'):
            ja = quest_runner.build_prompt({**task, 'project': 'core'}, st)
            en = quest_runner.build_prompt({**task, 'project': 'pilot'}, st)
        self.assertIn('独立した作業コピー', ja)
        self.assertIn('繁体字中国語', ja)
        self.assertIn('in its own work copy', en)
        self.assertIn('Traditional Chinese', en)
        self.assertNotIn('獨立的工作副本', en)


if __name__ == '__main__':
    unittest.main()
