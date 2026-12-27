"""Interface and work language: English for a new install; without a stored setting briefs may stay Traditional Chinese; projects may override."""
import _util  # noqa: F401
import json, os, tempfile, unittest
from unittest import mock

import brief
import projects
import requests
import schema_check

EN = {'what': 'The board shows a plain summary.', 'why': 'People need to read it.', 'steps': ['Read the board.', 'Write the summary.', 'Check the wording.'], 'see': ['A plain summary on the card.'], 'scope': 'Only the summary.'}
ZH = dict(EN, what='任務板加上一段白話說明。', why='主人要看得懂卡片在做什麼。', steps=['先看現況。', '補上說明。', '再讀一次。'], see=['卡片上多一段白話。'], scope='只補說明。')
JA = {'what': 'カードにわかりやすい説明を出す。', 'why': '読む人が内容を理解できるようにする。', 'steps': ['今の状態を見る。', '説明を足す。', 'もう一度読む。'], 'see': ['カードに説明が増える。'], 'scope': '説明だけを足す。'}


class LanguageSettingsTest(unittest.TestCase):
    def test_open_source_defaults_are_english_and_this_host_stays_traditional(self):
        self.assertEqual(projects.language_defaults(), {'interface_language': 'en', 'work_language': 'en'})
        self.assertEqual(projects.interface_language({}), 'zh-TW')
        self.assertEqual(projects.interface_language({'owner_language': 'en'}), 'en')
        self.assertEqual(projects.interface_language({'interface_language': 'zh-TW', 'owner_language': 'en'}), 'zh-TW')
        self.assertEqual(brief.check(ZH), [])
        self.assertTrue(brief.check(dict(ZH, what='Fix the board')))
        # Chinese sentences that quote an English goal name and title, with an English reason, still count as Traditional Chinese.
        quoted = {'what': '目標「Run a marathon」的下一步:Buy shoes', 'why': 'need them',
                  'steps': ['照卡片合約做', '跑合約的驗收', '完成後回報結果'],
                  'see': ['目標「Run a marathon」頁面的里程碑進度'], 'scope': '只改合約允許的範圍'}
        self.assertEqual(brief.check(quoted), [])
        self.assertTrue(brief.check(dict(quoted, what='Buy shoes')))

    def test_brief_follows_the_saved_interface_language(self):
        self.assertEqual(brief.check(EN, lang='en'), [])
        self.assertTrue(any('English' in p for p in brief.check(dict(EN, what='任務板加上白話說明。'), lang='en')))
        # One "AI" in the text is not enough: the brief is still Traditional Chinese and the English check must not pass it.
        mixed = dict(ZH, what='內容語言改成設定;AI 寫給人看的說明照它寫,讀起來要像人寫的句子。', why='Arthur 同意存代碼,但讀起來不能有拼湊感,開卡檢查不該寫死一種語言。')
        self.assertTrue(brief.check(mixed, lang='en'))
        self.assertEqual(brief.check(ZH, lang='zh-tw'), [])
        self.assertEqual(brief.check(JA, lang='ja'), [])
        self.assertTrue(brief.check(dict(EN, what='Show a summary.'), lang='ja'))
        self.assertEqual(brief.check(dict(ZH, what='任务板加上白话说明。'), lang='zh-CN'), [])
        self.assertIn('English', requests.work_line())

    def test_work_language_defaults_to_english_and_a_project_can_override(self):
        data = {'work_language': 'en', 'core': {'test': 'tests/run.sh', 'work_language': 'zh-TW'},
                'pilot': {'test': 'checks/run.sh'}}
        self.assertEqual(projects.work_language(data={}), 'en')
        self.assertEqual(projects.work_language('core', data), 'zh-TW')
        self.assertEqual(projects.work_language('pilot', data), 'en')
        self.assertEqual(schema_check.check('projects.json', {'interface_language': 'zh-TW', 'work_language': 'ja',
                                                               'core': {'test': 't', 'work_language': 'en'}}), [])
        self.assertTrue(schema_check.check('projects.json', {'interface_language': 'fr'}))

    def test_language_keys_beside_projects_are_never_read_as_projects(self):
        # The language keys are strings beside the project objects: code that reads projects must skip them.
        data = {'interface_language': 'zh-TW', 'work_language': 'ja', 'core': {'test': 'tests/run.sh'}}
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'projects.json')
            with open(path, 'w') as f:
                json.dump(data, f)
            loaded = projects.load(path)
        self.assertEqual(list(loaded), ['core'])
        self.assertEqual(loaded['core']['test_runners'], ['local'])
        with mock.patch.object(projects, 'load', return_value=loaded):
            with self.assertRaises(ValueError):
                projects.get('work_language')
        self.assertEqual(projects.work_language('interface_language', data), 'ja')
        import language
        self.assertEqual(language.work_language({'project': 'work_language'}, data), 'ja')

    def test_a_new_install_copies_english_and_a_project_can_ask_for_japanese_work(self):
        import config_store
        import quest_runner
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {'AVALON_PRIVATE': root, 'AVALON_STATE': os.path.join(root, 'state')}):
            config_store._migrated.discard(root)
            self.assertIsNone(projects._saved_projects())
            self.assertEqual(projects.interface_language(), 'en')
            saved = projects._saved_projects()
            self.assertEqual(saved.get('interface_language'), 'en')
            saved['interface_language'] = 'en'
            saved['core']['work_language'] = 'ja'
            with open(os.path.join(root, 'settings', 'projects.json'), 'w') as f:
                json.dump(saved, f)
            self.assertEqual(projects.interface_language(), 'en')
            self.assertEqual(projects.work_language('core'), 'ja')
            task = {'id': 'q1', 'title': 'Health check', 'note': 'Show it.', 'project': 'core',
                    'contract': {'done_when': 'It answers.', 'allowed_paths': ['a.py'], 'verify': 'tests/run.sh'}}
            out = quest_runner.build_prompt(task, {'id': 'q1', 'max_diff': 10, 'round': 1})
            st = {'id': 'q1', 'wt': 'wt-1', 'round': 1}
            review = quest_runner.review_prompt(task, st, 'diff')
            plan = quest_runner.plan_prompt(task, st, {})
            from steps import report
            report_text = report.compute_prompt(task, st)
        self.assertIn('独立した作業コピー', out)
        self.assertIn('英語', out)
        self.assertNotIn('白話繁體中文', out)
        self.assertNotIn('你在一份獨立的工作副本', out)
        self.assertNotIn('繁體中文', review)
        self.assertIn('白話原因', review)
        self.assertNotIn('繁體中文', plan)
        self.assertNotIn('你在專案資料夾裡為 QUEST', report_text)
        self.assertIn('英語', report_text)
        self.assertIn('REPORT_BEGIN', report_text)

    def test_an_english_install_opens_the_goal_plan_card(self):
        import goals_plan as gp
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {'AVALON_PRIVATE': root, 'AVALON_STATE': os.path.join(root, 'state')}):
            os.environ.pop('AVALON_TESTS_RUNNING', None)
            try:
                import config_store
                config_store._migrated.discard(root)
                with mock.patch('goals_plan.goals.read', return_value={'goal': {'name': 'Run a marathon'}}):
                    scaffold = gp._brief('run', {'title': 'Buy shoes', 'why': 'need them'})
                self.assertEqual(brief.check(scaffold, lang='en'), [])
                self.assertIn('Buy shoes', scaffold['what'])
                self.assertIn('Run a marathon', scaffold['what'])
                self.assertNotIn('只改', scaffold['scope'])
                raw = {'what': '目標「Run a marathon」的下一步:Buy shoes', 'why': 'need them',
                       'steps': ['照卡片合約做', '跑合約的驗收', '完成後回報結果'],
                       'see': ['目標「Run a marathon」頁面的里程碑進度'], 'scope': '只改合約允許的範圍'}
                self.assertEqual(brief.check(raw, lang='en'), [])
                backlog = os.path.join(root, 'tasks.json')
                with open(backlog, 'w') as f:
                    json.dump({'tasks': []}, f)
                requests.submit('goalplan-shoes', 'Buy shoes', 'need them', 'goal:run', backlog_path=backlog,
                                state_dir=os.path.join(root, 'requests'), allowed_paths=['docs/demo-mode.md'],
                                done_when='The shoes are bought.', verify='tests/run.sh', brief=scaffold)
                card = json.load(open(backlog))['tasks'][-1]['brief']
            finally:
                os.environ['AVALON_TESTS_RUNNING'] = '1'
        self.assertEqual(brief.check(card, lang='en'), [])
        self.assertIn('Buy shoes', card['what']); self.assertIn('Run a marathon', card['what'])
        self.assertNotIn('目標', card['scope']); self.assertNotIn('只改', card['scope'])


if __name__ == '__main__':
    unittest.main()
