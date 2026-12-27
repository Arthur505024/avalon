"""The site loads its engine modules before it serves, and notices when main replaces them (avalon/preload.py)."""
import _util  # noqa: F401  moves HOME first
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from avalon import page_cache, preload

CHILD = '''
import sys, os
sys.path.insert(0, 'hub-web')
import server
from avalon import preload
preload.run()
assert preload.stale() == [] == preload.issues(), preload.stale()
missing = [m for m in preload.modules() if m not in sys.modules]
assert not missing, missing
with open('orchestration/quest_rules.py', 'w') as f: f.write('raise RuntimeError("new file, old neighbours")')
with open('orchestration/plans.py', 'a') as f: f.write('# main moved on')
os.utime('orchestration/resets.py', (1, 1))
import quest_rules
print(quest_rules.load.__name__, *preload.stale())
assert '2 engine file(s)' in preload.issues()[0]['text']
'''


class SitePreload(unittest.TestCase):
    def tmp(self):
        tmp = tempfile.mkdtemp(prefix='site-preload-')
        self.addCleanup(shutil.rmtree, tmp, True)
        return tmp

    def test_the_list_is_read_from_the_source(self):
        self.assertLessEqual({'scheduler', 'quest_runner', 'steps.review', 'rules.readout', 'claude_usage'}, set(preload.modules()))
        tmp = self.tmp()
        for path, text in {'hub-web/server.py': 'def f():\n    import later, json\n    from pack import part, NAME\n',
                           'hub-web/avalon/a.py': 'def g():\n    return __import__("called").x, importlib.import_module("tool")\n',
                           'hub-web/avalon/test_a.py': 'import only_tests\n', 'skills/dispatch/tool.py': '',
                           **{f'orchestration/{n}.py': '' for n in ('later', 'called', 'pack/part', 'only_tests', 'unused')}}.items():
            os.makedirs(os.path.dirname(f'{tmp}/{path}'), exist_ok=True)
            with open(f'{tmp}/{path}', 'w') as f:
                f.write(text)
        self.assertEqual(preload.modules(tmp), ['called', 'later', 'tool', 'pack.part'])

    def test_a_merge_after_the_start_neither_mixes_versions_nor_goes_unseen(self):
        tmp = self.tmp()
        skip = shutil.ignore_patterns('__pycache__', 'reviews', 'quality')
        for d in ('hub-web', 'orchestration', 'skills'):
            shutil.copytree(f'{_util.CORE}/{d}', f'{tmp}/{d}', ignore=skip)
        env = dict(_util.safe_env(tmp + '/home'), AVALON_CORE=tmp, AVALON_STATE=tmp + '/state', PYTHONDONTWRITEBYTECODE='1')
        r = subprocess.run([sys.executable, '-c', CHILD], cwd=tmp, capture_output=True, text=True, timeout=180, env=env)
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        self.assertEqual(r.stdout.split(), ['load', 'orchestration/plans.py', 'orchestration/quest_rules.py'])
        with open(tmp + '/state/site-loaded.json') as f:
            self.assertIn('orchestration/quest_rules.py', json.load(f)['files'])

    def test_the_site_preloads_before_it_serves(self):
        calls = Mock()
        with patch.object(preload, 'run', calls.run):
            for test_mode in (False, True):     # test sites load as they go
                page_cache.serve(SimpleNamespace(serve_forever=calls.serve), f'{_util.CORE}/hub-web', test_mode)
        self.assertEqual([c[0] for c in calls.mock_calls], ['run', 'serve', 'serve'])


if __name__ == '__main__':
    unittest.main()
