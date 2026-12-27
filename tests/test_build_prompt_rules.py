import _util  # noqa: F401
import unittest
from unittest import mock

import quest_runner as qr
import test_rules


class BuildPromptRules(unittest.TestCase):
    def test_prompt_carries_test_writing_rules(self):
        task = {'id': 'q1', 'title': 't', 'note': 'n', 'contract': {'done_when': 'd', 'allowed_paths': ['tests'], 'verify': 'v'}}
        out = qr.build_prompt(task, {'max_diff': 10, 'wt': 'w', 'id': 'q1'})
        self.assertIn(test_rules.RULES, out)
        for key in ('real clock', 'calendar dates', 'not on sleep'):
            self.assertIn(key, test_rules.RULES)

    def prompt(self, contract, **task):
        with mock.patch('language.work_language', return_value='en'), mock.patch('language.interface_language', return_value='en'):
            return qr.build_prompt({'id': 'q1', 'title': 't', 'note': 'n', 'contract': contract, **task},
                                   {'max_diff': 10, 'wt': 'w', 'id': 'q1'})

    def test_prompt_names_editable_tests_beside_the_scope(self):
        out = self.prompt({'done_when': 'd', 'allowed_paths': ['orchestration/foo.py', 'tests/test_in_scope.py'], 'verify': 'v',
                           'related_for': ['orchestration/foo.py', 'tests/test_in_scope.py'],
                           'related_tests': ['tests/test_foo.py', 'tests/test_in_scope.py']})
        line = next(l for l in out.splitlines() if 'not delete' in l)
        self.assertIn('test_foo.py', line)
        self.assertNotIn('test_in_scope.py', line)
        self.assertLess(out.index('allowed_paths'), out.index(line))
        self.assertLess(out.index(line), out.index('max_diff_lines'))
        self.assertIn('NEEDS_SCOPE: <path>', out)
        self.assertIn('every file you need now', out)
        self.assertIn('one line each', out)
        self.assertNotIn('write one line NEEDS_SCOPE', out)

    def test_prompt_recomputes_after_the_scope_changes_and_api_cards_list_none(self):
        changed = {'done_when': 'd', 'allowed_paths': ['orchestration/quest_runner.py'], 'verify': 'v',
                   'related_for': ['orchestration/other.py'], 'related_tests': ['tests/test_stale_name.py']}
        out = self.prompt(changed)
        self.assertIn('test_model_matrix_wiring.py', out)
        self.assertNotIn('test_stale_name.py', out)
        api = self.prompt(dict(changed, related_for=list(changed['allowed_paths'])), source='api')
        self.assertNotIn('test_model_matrix_wiring.py', api)
        self.assertNotIn('test_stale_name.py', api)
        self.assertNotIn('not delete', api)


if __name__ == '__main__':
    unittest.main()
