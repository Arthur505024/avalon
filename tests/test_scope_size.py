"""Size limits: the build prompt names files close to their limit, and the scope step checks the files this card changed before the tests."""
import _util  # noqa: F401  replaces HOME first and adds the orchestration path
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import quest_runner as qr
import size_budget as sb
from steps import build
from test_quest_runner import CFG, NOW, WT, Base, task

BUDGET = {'size_budget': {'max_lines': 1500, 'ceilings_file': 'ceil.json'}}


def repo(files):
    d = tempfile.mkdtemp()
    subprocess.run(['git', 'init', '-q', d], check=True)
    for path, n in files.items():
        full = os.path.join(d, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, 'w') as f:
            f.write('x\n' * n)
        subprocess.run(['git', '-C', d, 'add', path], check=True)
    return d


class Helpers(unittest.TestCase):
    def test_near_counts_files_below_a_folder_and_skips_roomy_ones(self):
        d = repo({'a/big.py': 1400, 'a/small.py': 10, 'b/edge.py': 1350, 'c.py': 1499})
        self.assertEqual(sb.near(d, BUDGET, ['a/', 'b/edge.py']), [('a/big.py', 100)])
        self.assertEqual(sb.near(d, BUDGET, ['a/*', 'c.py']), [('a/big.py', 100), ('c.py', 1)])
        self.assertEqual(sb.near(d, {}, ['a/']), [])

    def test_over_reports_only_changed_files(self):
        d = repo({'mine.py': 1501, 'theirs.py': 1600})
        self.assertEqual(sb.over(d, BUDGET, ['mine.py']), [('mine.py', 1501, 1500, sb.HINT)])
        self.assertEqual(sb.over(d, BUDGET, ['other.py']), [])
        self.assertEqual(sb.over(d, {}, ['mine.py']), [])


class Prompt(unittest.TestCase):
    def prompt(self, lang, files, cfg=BUDGET):
        d = repo(files)
        with mock.patch.object(qr, '_repo', return_value=d), mock.patch.object(qr, '_proj', return_value=cfg), \
                mock.patch('language.work_language', return_value=lang):
            return build.build_prompt(task(contract={'allowed_paths': ['a/'], 'done_when': 'x'}), {'id': 't1', 'max_diff': 50, 'round': 1})

    def test_lists_lines_left_and_module_hint(self):
        p = self.prompt('en', {'a/big.py': 1450, 'a/ok.py': 20})
        self.assertIn('a/big.py has 50 lines left before its limit; put new code in a new module', p)
        self.assertNotIn('a/ok.py has', p)
        self.assertIn('a/big.py 離上限只剩 50 行', self.prompt('zh-TW', {'a/big.py': 1450}))

    def test_no_budget_no_line(self):
        self.assertNotIn('lines left before its limit', self.prompt('en', {'a/big.py': 1450}, cfg={}))


class ScopeStep(Base):
    def at_scope(self, names, numstat, wt_files):
        qr.start(task(), CFG, NOW)
        self.set_state(step='scope', wt=WT, pid=None)
        self.git = {'diff --name-only': names, 'diff --numstat': numstat}
        self.wt = repo(wt_files)

    def run_step(self):
        with mock.patch.object(qr, '_wt_path', return_value=self.wt), \
                mock.patch.object(qr, '_proj', side_effect=lambda st=None, _p=qr._proj: dict(_p(st), **BUDGET)):
            return self.step()

    def test_changed_file_over_limit_goes_back_without_tests(self):
        self.at_scope('orchestration/foo.py\n', '3\t1\torchestration/foo.py\n', {'orchestration/foo.py': 1502})
        a = self.run_step()
        st = qr.load('t1')
        self.assertNotEqual(st['step'], 'test', a)
        self.assertIn('orchestration/foo.py: 1502 lines, limit 1500', st.get('fail') or '')

    def test_untouched_file_over_limit_says_nothing(self):
        self.at_scope('orchestration/foo.py\n', '3\t1\torchestration/foo.py\n',
                      {'orchestration/foo.py': 10, 'orchestration/main_grew.py': 1600})
        a = self.run_step()
        self.assertEqual((a['action'], qr.load('t1')['step']), ('advance', 'test'), a)


del Base

if __name__ == '__main__':
    unittest.main()
