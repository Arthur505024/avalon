import os, subprocess, sys, tempfile, unittest
import _util

CODE = """
import _util, os, sys
from paths import STATE
a = sys.argv[1]
assert os.path.realpath(STATE) != os.path.realpath(a), STATE
assert 'AVALON_STATE' not in os.environ and os.environ['AVALON_CORE'] == _util.CORE  # 外層覆寫被換成這個 checkout
try:
    open(os.path.join(a, 'x'), 'w')
except RuntimeError:
    print('BLOCKED')
"""


class UtilEnv(unittest.TestCase):
    def test_outer_override_cleared_and_guarded(self):
        with tempfile.TemporaryDirectory() as a:
            env = dict(os.environ, AVALON_STATE=a, AVALON_CORE=a, PYTHONPATH=os.pathsep.join(sys.path))
            r = subprocess.run([sys.executable, '-c', CODE, a], cwd=os.path.dirname(__file__), env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn('BLOCKED', r.stdout)
            self.assertFalse(os.path.exists(os.path.join(a, 'x')))

    def test_no_override_unchanged(self):
        self.assertNotIn('AVALON_STATE', os.environ)

    def test_outer_settings_folder_is_not_used(self):
        # git warns about a settings folder it cannot read, and tests compare its output
        env = dict(os.environ, XDG_CONFIG_HOME='/made-up/settings', PYTHONPATH=os.pathsep.join(sys.path))
        r = subprocess.run([sys.executable, '-c', "import _util, os\nprint(os.environ.get('XDG_CONFIG_HOME'))"], cwd=os.path.dirname(__file__), env=env, capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, 'None'), r.stderr)

    def test_outer_core_readable_not_writable(self):
        # the outer AVALON_CORE is a temporary folder unrelated to the checkout, so the result is the same wherever the test runs
        with tempfile.TemporaryDirectory() as c:
            open(os.path.join(c, 'r'), 'w').close()
            code = "import _util, sys\nopen(sys.argv[1] + '/r').close()\ntry:\n    open(sys.argv[1] + '/_x', 'w')\nexcept RuntimeError:\n    print('BLOCKED')\n"
            env = dict(os.environ, AVALON_CORE=c, PYTHONPATH=os.pathsep.join(sys.path))
            r = subprocess.run([sys.executable, '-c', code, c], cwd=os.path.dirname(__file__), env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn('BLOCKED', r.stdout)
            self.assertFalse(os.path.exists(os.path.join(c, '_x')))


    def test_outer_tilde_state_expanded_and_guarded(self):
        # the outer AVALON_STATE starts with ~: paths.py expands the home folder, so the guard must too
        with tempfile.TemporaryDirectory() as h:
            os.makedirs(os.path.join(h, 'xdg-state/avalon-alt'))
            code = "import _util, os\ntry:\n    open(os.path.join(os.environ['HOME'], 'xdg-state/avalon-alt/review-notes.jsonl'), 'a')\nexcept RuntimeError:\n    print('BLOCKED')\n"
            env = dict(os.environ, HOME=h, AVALON_STATE='~/xdg-state/avalon-alt', PYTHONPATH=os.pathsep.join(sys.path))
            r = subprocess.run([sys.executable, '-c', code], cwd=os.path.dirname(__file__), env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn('BLOCKED', r.stdout)
            self.assertFalse(os.path.exists(os.path.join(h, 'xdg-state/avalon-alt/review-notes.jsonl')))

    def test_outer_tilde_state_guards_real_home_even_when_home_swapped(self):
        # run.sh has already replaced HOME: ~ must still register the place under the real home (a relative name; the test writes no file)
        rel = 'xdg-state/avalon-alt-guardtest'
        code = "import _util, os\ntry:\n    open(os.path.join(_util.REAL_HOME, sys_rel, 'review-notes.jsonl'), 'a')\nexcept RuntimeError:\n    print('BLOCKED')\n"
        code = f"sys_rel = {rel!r}\n" + code
        with tempfile.TemporaryDirectory() as h:
            env = dict(os.environ, HOME=h, AVALON_STATE='~/' + rel, PYTHONPATH=os.pathsep.join(sys.path))
            r = subprocess.run([sys.executable, '-c', code], cwd=os.path.dirname(__file__), env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('BLOCKED', r.stdout)
