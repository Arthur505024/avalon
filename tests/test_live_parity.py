"""Tests treat their own checkout as the live folder, so a work copy gives the same result as the live folder after the merge.
Two cases that failed only after a merge: the write guard when AVALON_CORE is the checkout, and work mode with a temporary folder inside it."""
import _util
import argparse, contextlib, io, os, subprocess, sys, tempfile, unittest
from unittest import mock

import paths

d = _util.load('dispatch_live_parity', f'{_util.CORE}/skills/dispatch/dispatch')

GUARD = """
import _util, os, sys
import paths
assert os.path.realpath(paths.CORE) == _util.CORE, paths.CORE
p = os.path.join(_util.CORE, '.parity-probe')
try:
    _util._state_guard('open', (p, 'w', os.O_WRONLY | os.O_CREAT))
    print('ALLOWED')
except RuntimeError:
    print('BLOCKED')
"""


class LiveParity(unittest.TestCase):
    def test_paths_core_is_this_checkout(self):
        self.assertEqual(os.path.realpath(paths.CORE), _util.CORE)
        self.assertEqual(os.environ.get('AVALON_CORE'), _util.CORE)

    def test_outer_core_equal_to_checkout_guard(self):
        # in the live folder the outer AVALON_CORE is the checkout itself, and writing inside it is allowed; a work copy must give the same result
        env = dict(os.environ, AVALON_CORE=_util.CORE, PYTHONPATH=os.pathsep.join(sys.path))
        r = subprocess.run([sys.executable, '-c', GUARD], cwd=os.path.dirname(__file__), env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), 'ALLOWED')

    def test_outer_core_elsewhere_still_blocked(self):
        with tempfile.TemporaryDirectory() as c:
            code = "import _util, os, sys\ntry:\n    _util._state_guard('open', (sys.argv[1] + '/x', 'w', os.O_WRONLY | os.O_CREAT))\n    print('ALLOWED')\nexcept RuntimeError:\n    print('BLOCKED')\n"
            env = dict(os.environ, AVALON_CORE=c, PYTHONPATH=os.pathsep.join(sys.path))
            r = subprocess.run([sys.executable, '-c', code, c], cwd=os.path.dirname(__file__), env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), 'BLOCKED')

    def test_dispatch_work_dir_inside_checkout_rejected(self):
        # a temporary folder inside the checkout counts as live, so work mode is refused; the same in a work copy (only paths are compared)
        a = argparse.Namespace(to='claude', dir=os.path.join(_util.CORE, 'tests', '.parity-tmp'), mode='work', kind='write', task='x',
                               model='model-x', resume=None, worktree=False, use_worktree=None, conductor=False, json=False,
                               timeout=60, verifying=False, public=False, frm='scheduler', allow_self=False)
        err = io.StringIO()
        with mock.patch.object(d, 'wt_lock_release'), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
            d.cmd_ask(a)
        self.assertEqual(cm.exception.code, 2)
        self.assertIn('--worktree', err.getvalue())
        self.assertIn(_util.CORE, err.getvalue())

    @_util.skipUnless('orchestration/paths_host.py')
    def test_default_core_without_override(self):
        # the default is unchanged: without the override it is the default in paths (test_paths checks the text itself)
        with mock.patch.dict(os.environ, {k: v for k, v in os.environ.items() if k != 'AVALON_CORE'}, clear=True):
            self.assertEqual(paths.CORE, paths.DEFAULTS['CORE'])


if __name__ == '__main__':
    unittest.main()
