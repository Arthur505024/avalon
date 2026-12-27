import _util  # noqa: F401
import unittest
from unittest.mock import patch, MagicMock

srv = _util.load('avalon_server_cache', f'{_util.CORE}/hub-web/server.py')


def cp(out='', rc=0):
    return MagicMock(returncode=rc, stdout=out, stderr='')


def isolate(tc):
    """Reset the module-level caches before and after every test, so the order of tests does not matter."""
    for d in (srv._head_memo, srv._wt_diff_cache, srv._direct_code_cache):
        saved = dict(d)
        tc.addCleanup(lambda d=d, s=saved: (d.clear(), d.update(s)))
    srv._head_memo.clear()
    srv._head_memo.update(t=0.0, v=None)
    srv._wt_diff_cache.clear()
    srv._direct_code_cache.clear()
    srv._direct_code_cache.update(t=0.0, v=None, set=False, head=None)


class TestWorktreeCache(unittest.TestCase):
    def setUp(self):
        isolate(self)
        self.heads = {'wt-aaaaaaaa': 'h1', 'wt-bbbbbbbb': 'h2', 'wt-cccccccc': 'h3'}
        self.main = 'm1'
        self.diffs = []
        self.fail = set()
        self.diffargs = []

    def run_cmd(self, cmd, **kw):
        if 'for-each-ref' in cmd:
            return cp(''.join(f'avalon/{w}\t1\tsubj\t{h}\n' for w, h in self.heads.items()))
        if 'rev-parse' in cmd:
            return cp(self.main + '\n')
        if 'diff' in cmd:
            base, head = cmd[-1].split('...')
            ref = next((f'avalon/{w}' for w, h in self.heads.items() if h == head), head)
            self.diffargs.append(cmd[-1])
            self.diffs.append(ref)
            if ref.split('/')[-1] in self.fail:
                return cp('', 1)
            return cp(' a.py | 2 +-\n 1 file changed, 1 insertion(+)\n')
        raise AssertionError(cmd)

    def call(self):
        srv._head_memo.update(t=0.0, v=None)
        self.diffs.clear()
        self.diffargs.clear()
        with patch.object(srv.subprocess, 'run', side_effect=self.run_cmd), patch.object(srv, '_wt_active', return_value=False):
            return srv.worktrees()

    def test_second_call_no_diff(self):
        a = self.call()
        self.assertEqual(len(self.diffs), 3)
        b = self.call()
        self.assertEqual(self.diffs, [])
        self.assertEqual(a, b)
        self.assertEqual(b[0]['files'], ['a.py'])

    def test_diff_uses_both_shas(self):
        self.call()
        self.assertEqual(sorted(self.diffargs), ['m1...h1', 'm1...h2', 'm1...h3'])

    def test_one_branch_changed(self):
        self.call()
        self.heads['wt-bbbbbbbb'] = 'h2b'
        self.call()
        self.assertEqual(self.diffs, ['avalon/wt-bbbbbbbb'])

    def test_main_changed_reruns_all(self):
        self.call()
        self.main = 'm2'
        self.call()
        self.assertEqual(len(self.diffs), 3)

    def test_vanished_branch_pruned(self):
        self.call()
        del self.heads['wt-cccccccc']
        self.call()
        self.assertFalse([k for k in srv._wt_diff_cache if k[0] == 'wt-cccccccc'])
        self.assertEqual(len(srv._wt_diff_cache), 2)

    def test_failed_diff_not_cached(self):
        self.fail = {'wt-aaaaaaaa'}
        r = self.call()
        self.assertEqual(r[0]['summary'], 'diff unavailable')
        self.assertEqual(len(srv._wt_diff_cache), 2)
        self.fail = set()
        self.call()
        self.assertEqual(self.diffs, ['avalon/wt-aaaaaaaa'])

    def test_no_main_head_no_cache(self):
        self.main = ''
        self.call()
        self.assertEqual(len(self.diffs), 3)
        self.assertEqual(srv._wt_diff_cache, {})
        self.call()   # call() clears self.diffs each time, so check every call: the second one still runs 3 diffs again
        self.assertEqual(len(self.diffs), 3)
        self.assertEqual(srv._wt_diff_cache, {})


class TestDirectCodeCache(unittest.TestCase):
    def setUp(self):
        isolate(self)
        srv._direct_code_cache.update(t=1000.0, v={'dispatched': 1, 'direct': 2, 'tagged': 3}, set=True, head='m1')
        self.head = 'm1'
        self.calls = 0

    def go(self, now):
        srv._head_memo.update(t=0.0, v=None)

        def run(cmd, **kw):
            return cp(self.head + '\n')

        def spec(*a, **k):
            self.calls += 1
            return None   # causes an ImportError → v=None; only used to count how often it is computed

        with patch.object(srv.time, 'time', return_value=now), patch.object(srv.subprocess, 'run', side_effect=run), \
                patch('importlib.util.spec_from_file_location', side_effect=spec):
            return srv.direct_code_summary()

    def test_within_300(self):
        self.assertEqual(self.go(1100.0)['direct'], 2)
        self.assertEqual(self.calls, 0)

    def test_same_head_after_300(self):
        self.assertEqual(self.go(1000.0 + 800)['direct'], 2)
        self.assertEqual(self.calls, 0)

    def test_head_changed_recomputes(self):
        self.head = 'm2'
        self.assertIsNone(self.go(1000.0 + 800))
        self.assertEqual(self.calls, 1)

    def test_failed_result_retried_after_300(self):
        srv._direct_code_cache.update(v=None)
        self.assertIsNone(self.go(1000.0 + 301))
        self.assertEqual(self.calls, 1)

    def test_over_900_recomputes(self):
        self.assertIsNone(self.go(1000.0 + 1000))
        self.assertEqual(self.calls, 1)


if __name__ == '__main__':
    unittest.main()
