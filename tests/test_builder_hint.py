"""The build prompt carries the rule "put forbidden words together at run time", and takes it from heal.FORBIDDEN_ADDED."""
import os
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'orchestration'))
import quest_runner  # noqa: E402
import heal  # noqa: E402

TASK = {'id': 'abc12345', 'title': 'x', 'contract': {'done_when': 'd', 'verify': 'v'}}
ST = {'max_diff': 10, 'allowed': ['a.py']}


class BuilderHint(unittest.TestCase):
    def test_prompt_has_rule_from_heal(self):
        text = quest_runner.build_prompt(TASK, ST)
        self.assertIn(quest_runner.guarded_words_rule(), text)
        for _, why in heal.FORBIDDEN_ADDED:
            self.assertIn(why.split()[0], text)      # the first word of the explanation (adds / refers) must be there
        self.assertIn('build it at run time', text)
        self.assertIn('執行時拼出', quest_runner.guarded_words_rule('zh-TW'))

    def test_rule_follows_heal(self):
        with mock.patch.object(heal, 'FORBIDDEN_ADDED', [(re.compile('zzz'), 'adds a new thing')]):
            self.assertIn('adds a new thing', quest_runner.build_prompt(TASK, ST))

    def test_prompt_has_no_guarded_literals(self):
        text = quest_runner.guarded_words_rule() + quest_runner.guarded_words_rule('zh-TW')
        self.assertEqual(heal.forbidden_added({'p.py': {'added': 1, 'deleted': 0, 'lines_added': [text], 'lines_deleted': []}}), [])


if __name__ == '__main__':
    unittest.main()
