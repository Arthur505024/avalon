"""Rules, not a local model, produce the title when the engine commits for the builder; the review prompt carries the safety list."""
import _util  # noqa: F401
import importlib.machinery, importlib.util, os, sys, unittest
from unittest import mock

for sub in ('orchestration', 'skills/dispatch'):
    sys.path.insert(0, f'{_util.CORE}/{sub}')
_l = importlib.machinery.SourceFileLoader('dispatch_mod', f'{_util.CORE}/skills/dispatch/dispatch')
D = importlib.util.module_from_spec(importlib.util.spec_from_loader('dispatch_mod', _l))
_l.exec_module(D)
R = type('R', (), {'__init__': lambda s, o, rc=0: (setattr(s, 'stdout', o), setattr(s, 'returncode', rc)) and None})
BASE = 'avalon/wt-1: uncommitted changes by claude'


def msg(numstat, status='', rc=0, draft=True):
    def fake(d, *a):
        return R(numstat if '--numstat' in a else status, rc)
    with mock.patch.object(D, 'git', fake):
        return D.wt_commit_message('/d', 'wt-1', '/p', 'claude', draft)


class T(unittest.TestCase):
    def test_edit_and_add_remove(self):
        self.assertEqual(msg('50\t3\torchestration/a.py\n4\t0\ttests/b.py\n', 'M\ta\nM\tb'), f'Edit a.py, b.py (+54 -3)\n\n{BASE}')
        self.assertTrue(msg('9\t0\tx/new.py', 'A\tx/new.py').startswith('Add new.py (+9 -0)'))
        self.assertTrue(msg('0\t7\told.py', 'D\told.py').startswith('Remove old.py (+0 -7)'))
        self.assertTrue(msg('0\t7\told.py').startswith('Remove old.py'))

    def test_many_files(self):
        ns = ''.join(f'1\t0\tf{i}.py\n' for i in range(5))
        self.assertTrue(msg(ns).startswith('Edit f0.py, f1.py and 3 more (+5 -0)'))

    def test_same_basename_keeps_parent(self):
        self.assertTrue(msg('1\t1\ta/x.py\n1\t1\tb/x.py').startswith('Edit a/x.py, b/x.py'))

    def test_long_name_within_72(self):
        first = msg('1\t1\t' + 'a' * 120 + '.py').split('\n')[0]
        self.assertLessEqual(len(first), 72)
        self.assertTrue(first.endswith('(+1 -1)'))

    def test_long_names_keep_and_more(self):
        # 7 files, the first two with long names: cutting the title must not drop "and 5 more"
        ns = '400\t5\tsystemd/avalon-scheduler.service\n400\t5\tsystemd/avalon-scheduler.timer\n' + \
             ''.join(f'4\t1\torchestration/module_{i}.py\n' for i in range(5))
        first = msg(ns).split('\n')[0]
        self.assertLessEqual(len(first), 72)
        self.assertTrue(first.endswith(' and 5 more (+820 -15)'), first)
        self.assertTrue(first.startswith('Edit avalon-scheduler.service'), first)

    def test_fallbacks(self):
        self.assertEqual(msg('', rc=1), BASE)
        self.assertEqual(msg('1\t1\ta.py', rc=1), BASE)
        self.assertEqual(msg(''), BASE)
        self.assertEqual(msg('1\t1\ta.py', draft=False), BASE)

    def test_no_local_model(self):
        with open(f'{_util.CORE}/skills/dispatch/dispatch') as f:
            src = f.read()
        a = src.index('def wt_commit_message')
        body = src[a:src.index('def wt_finalize')]
        self.assertNotIn('local_triage', body)

    def test_review_prompt_checklist(self):
        import quest_runner as q
        for k in ('vault', 'token', '.env', '提權', 'shell', 'SQL', '身分', '原子', '測試'):
            self.assertIn(k, q.REVIEW_RULES)


if __name__ == '__main__':
    unittest.main()
