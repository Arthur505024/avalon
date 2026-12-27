"""Files that guard Avalon are refused to every API token, in any letter case (orchestration/requests.py API_NEVER; docs/api/README.md)."""
import _util  # noqa: F401  temporary HOME first
import os
import unittest

import requests as quest_submit     # orchestration/requests.py
from avalon import api_tokens

GUARDS = ['hub-web/access.py', 'hub-web/server.py', 'hub-web/avalon/edition.py', 'orchestration/paths.py', 'orchestration/paths_host.py',
          'orchestration/scheduler.py', 'orchestration/goals_files.py', 'skills/dispatch/claude_sandbox.py', 'skills/dispatch/sandboxes.py',
          'tests/run.sh', 'install.sh', 'orchestration/policy.json', 'orchestration/requests.py', 'orchestration/steps/scope.py']


def refusal(path):
    return api_tokens.refusal({'contract': {'allowed_paths': [path]}}, None)


class NeverList(unittest.TestCase):
    def test_each_guard_is_refused_in_any_letter_case(self):
        for f in GUARDS:
            head, name = os.path.split(f)
            for p in (f, f.upper(), os.path.join(head, name.capitalize()), f + '/'):
                with self.subTest(p):
                    self.assertIn('the API never allows', refusal(p) or '')

    def test_a_folder_that_holds_a_guard_is_refused_too(self):
        for p in ('hub-web', 'hub-web/avalon', 'orchestration', 'Orchestration/', 'skills/dispatch'):
            self.assertIn('the API never allows', refusal(p) or '', p)

    def test_ordinary_work_stays_open(self):
        for p in ('tests', 'tests/test_paths.py', 'docs', 'hub-web/quest.html', 'src/install.sh.md', 'app/paths.py', 'app/server.py'):
            self.assertIsNone(refusal(p), p)


if __name__ == '__main__':
    unittest.main()
