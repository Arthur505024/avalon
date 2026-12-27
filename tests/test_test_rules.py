"""The rules for writing tests exist in English and in Chinese and follow the work language."""
import _util  # noqa: F401
import re
import unittest

import test_rules


class TestRulesLanguage(unittest.TestCase):
    def test_language_picks_the_column(self):
        self.assertEqual([test_rules.rules(x) for x in ('en', 'ja', 'zh-TW', 'zh-CN')],
                         [test_rules.RULES, test_rules.RULES, test_rules.RULES_ZH, test_rules.RULES_ZH])

    def test_both_columns_have_the_same_three_rules(self):
        for text in (test_rules.RULES, test_rules.RULES_ZH):
            self.assertEqual(re.findall(r'\((\d)\)', text), ['1', '2', '3'])
        self.assertIsNone(re.search(r'[\u3000-\u9fff\uff00-\uffef]', test_rules.RULES))


if __name__ == '__main__':
    unittest.main()
