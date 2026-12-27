import _util  # noqa: F401  (replaces HOME, extends the path)
import unittest

import brief
import heal

GOOD = {'what': '任務板的卡片加上白話說明。', 'why': 'Arthur 看不懂卡片在做什麼。', 'steps': ['讀現況。', '加說明。', '跑測試。'],
        'see': ['卡片上多一段白話。'], 'scope': '只動卡片說明。'}


class BriefTest(unittest.TestCase):
    def test_valid_and_missing_fields(self):
        self.assertEqual(brief.check(GOOD), [])
        for k in brief.FIELDS:
            self.assertIn(f'{k} is missing', brief.check({x: v for x, v in GOOD.items() if x != k}))

    def test_list_sizes(self):
        for k, n in (('steps', 2), ('steps', 6), ('see', 0), ('see', 4)):
            self.assertTrue(brief.check(dict(GOOD, **{k: ['一行'] * n})), (k, n))

    def test_code_words_and_english(self):
        for bad in ('修 server.py 的錯', '改 hub-web/x 頁面', '讓 live_gate() 正常', '不再 exit 3', 'Fix the board'):
            self.assertTrue(brief.check(dict(GOOD, what=bad)), bad)
        for ok in ('12/05 凌晨看示範時發現的。', '做完 1/2 了。'):  # dates and fractions are not paths
            self.assertEqual(brief.check(dict(GOOD, what=ok, why=ok)), [], ok)
        self.assertIsNone(brief.normalize(dict(GOOD, what='Fix the board')))
        self.assertIsNone(brief.normalize('x'))
        self.assertEqual(brief.normalize(dict(GOOD, what=' 加說明。 ', extra=1))['what'], '加說明。')

    def test_gate_and_heal_fallback(self):
        self.assertTrue(brief.ok_for_gate({'brief': GOOD}))
        self.assertFalse(brief.ok_for_gate({'brief': dict(GOOD, see=[])}))
        self.assertFalse(brief.ok_for_gate({}))
        self.assertEqual(brief.check(heal.FALLBACK_BRIEF), [])

    def test_parse_result(self):
        blk = lambda *ls: '\n'.join(('RESULT_BEGIN',) + ls + ('RESULT_END',))
        full = 'log\n' + blk('done: 卡片多了白話說明', 'done: 退回時寫原因', 'check: 打開任務板看卡片')
        self.assertEqual(brief.parse_result(full), {'done': ['卡片多了白話說明', '退回時寫原因'], 'check': '打開任務板看卡片'})
        two = blk('done: 舊的', 'check: 舊') + '\n' + blk('done: 新的', 'check: 新')
        self.assertEqual(brief.parse_result(two), {'done': ['新的'], 'check': '新'})
        self.assertEqual(brief.parse_result(blk(*[f'done: 第{i}件' for i in range(4)], 'check: 看'))['done'],
                         ['第0件', '第1件', '第2件'])
        self.assertEqual(len(brief.parse_result(blk('done: ' + '長' * 200))['done'][0]), 120)
        self.assertIsNone(brief.parse_result('沒有區塊\ndone: x'))
        self.assertIsNone(brief.parse_result(blk('check: 只有檢查')))
        self.assertIsNone(brief.parse_result(None))

    def test_parse_review_plain(self):
        self.assertEqual(brief.parse_review_plain('BLOCKER: x\n白話原因：空白輸入會壞掉\nVERDICT: REJECT'), '空白輸入會壞掉')
        self.assertEqual(brief.parse_review_plain('白話原因:舊\n白話原因: 新的原因\n'), '新的原因')
        self.assertEqual(len(brief.parse_review_plain('白話原因：' + '長' * 300)), 150)
        self.assertIsNone(brief.parse_review_plain('BLOCKER: x\nVERDICT: REJECT'))


if __name__ == '__main__':
    unittest.main()
