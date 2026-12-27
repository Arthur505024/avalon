"""The sandbox for Claude builds (skills/dispatch/claude_sandbox.py): the wrapped command, and the limits seen in one real run inside the sandbox."""
import _util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, f'{_util.CORE}/skills/dispatch')
import claude_sandbox as cs

REAL_BWRAP = shutil.which('bwrap', path='/usr/local/libexec/avalon:/usr/bin')


def touch(path, text='x'):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(text)
    return path


def mounts(args, flag):
    return [args[i + 1] for i, x in enumerate(args) if x == flag]


class Wrap(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp(prefix='cs-home-'))
        self.addCleanup(shutil.rmtree, self.home, True)
        for d in ('.ssh', '.config', _util.STATE_REL, '.claude/shell-snapshots', '.claude/projects/other', 'wt'):
            os.makedirs(os.path.join(self.home, d))
        for f in ('.claude.json', '.claude/settings.json', '.claude/.credentials.json'):
            touch(os.path.join(self.home, f))
        self.wt = os.path.join(self.home, 'wt')
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for k in cs.SIGN_IN_ENV:
            os.environ.pop(k, None)

    def test_layout_read_only_host_writable_worktree_hidden_secrets(self):
        touch(os.path.join(self.wt, '.git'), 'gitdir: /x')
        a = cs.bwrap_args(self.wt, self.home, '/x/bwrap')
        self.assertEqual(a[:4], ['/x/bwrap', '--ro-bind', '/', '/'])
        own = cs.project_dir(self.wt, self.home)
        self.assertEqual(mounts(a, '--bind'), [f'{self.home}/.claude/.credentials.json', own, self.wt])
        self.assertEqual(mounts(a, '--ro-bind')[1:], [f'{self.home}/.claude.json', f'{self.home}/.claude/settings.json', f'{own}/memory', f'{self.wt}/.git'])
        self.assertLess(a.index(self.home), a.index(self.wt))        # first empty the home folder, then put the work copy back
        self.assertIn(self.home, mounts(a, '--tmpfs'))
        for d in ('.ssh', '.config', _util.STATE_REL):               # not put back after the home folder was emptied
            self.assertFalse([x for x in a if x.startswith(f'{self.home}/{d}')], d)
        self.assertEqual(mounts(a, '--remount-ro'), [self.home])
        self.assertIn('--die-with-parent', a)
        self.assertNotIn('--unshare-net', a)                         # it must reach the model's API

    def test_sign_in_by_environment_hides_the_credentials_file(self):
        cred = f'{self.home}/.claude/.credentials.json'
        self.assertIn(cred, cs.bwrap_args(self.wt, self.home, 'b'))
        for name in cs.SIGN_IN_ENV:
            with mock.patch.dict(os.environ, {name: 'fake'}):
                self.assertNotIn(cred, cs.bwrap_args(self.wt, self.home, 'b'), name)

    def test_other_vendors_keep_only_their_own_sign_in(self):
        for d in ('.codex', '.grok', 'elsewhere'):
            os.makedirs(f'{self.home}/{d}')
        out = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out, True)
        with mock.patch.dict(os.environ, {'CODEX_HOME': out}):     # set outside the home folder: its own is writable, other vendors do not see it
            codex, grok = (cs.wrap([v, 'x'], self.wt, self.home, '/x/bwrap', v) for v in ('codex', 'grok'))
        self.assertIn(out, mounts(codex, '--bind'))
        self.assertIn(out, mounts(grok, '--tmpfs'))
        self.assertEqual(grok[-3:], ['--', 'grok', 'x'])           # no arguments that only Claude knows
        gone = set(mounts(grok, '--unsetenv'))
        self.assertLessEqual({*cs.SIGN_IN_ENV, 'OPENAI_API_KEY', 'GEMINI_API_KEY'}, gone)
        self.assertNotIn('XAI_API_KEY', gone)
        for where in ('.codex', '.grok'):
            with self.assertRaises(cs.SandboxError):
                cs.wrap(['grok'], f'{self.home}/{where}', self.home, '/x/bwrap', 'grok')
        with self.assertRaisesRegex(cs.SandboxError, 'no sandbox profile for new'):
            cs.wrap(['new'], self.wt, self.home, '/x/bwrap', 'new')

    def test_a_settings_folder_that_is_a_link_is_found_inside(self):
        os.makedirs(f'{self.home}/disk/codex')
        os.symlink(f'{self.home}/disk/codex', f'{self.home}/.codex')
        a = cs.bwrap_args(self.wt, self.home, 'b', vendor='codex')
        self.assertIn(['--symlink', f'{self.home}/disk/codex', f'{self.home}/.codex'], [a[i:i + 3] for i in range(len(a))])

    def test_a_check_creates_nothing(self):
        cs.bwrap_args(self.wt, self.home, 'b', placeholders=False)
        self.assertEqual(os.listdir(f'{self.home}/.claude/projects'), ['other'])

    def test_folders_that_would_open_the_closed_part_are_refused(self):
        os.makedirs(f'{self.home}/.local/share')
        for d in ('', '.claude', '.claude/projects/other', '.local', _util.STATE_REL):
            with self.subTest(d), self.assertRaises(cs.SandboxError):
                cs.bwrap_args(os.path.join(self.home, d), self.home, 'b')
        with self.assertRaises(cs.SandboxError):
            cs.bwrap_args('/', self.home, 'b')

    def test_symbolic_links_the_job_could_have_left_are_refused(self):
        own = cs.project_dir(self.wt, self.home)
        os.makedirs(own)
        os.symlink(f'{self.home}/.ssh', f'{own}/memory')
        with self.assertRaisesRegex(cs.SandboxError, 'symbolic link'):
            cs.bwrap_args(self.wt, self.home, 'b')
        os.remove(f'{own}/memory')
        os.symlink(f'{self.home}/.ssh', f'{self.wt}/.git')
        with self.assertRaisesRegex(cs.SandboxError, 'symbolic link'):
            cs.bwrap_args(self.wt, self.home, 'b')

    def test_git_folder_in_home_comes_back_read_only_only_when_it_points_back(self):
        common = f'{self.home}/core/.git'
        own = f'{common}/worktrees/wt'
        touch(f'{common}/HEAD', 'ref: refs/heads/main\n')
        touch(f'{own}/commondir', '../..\n')
        touch(f'{own}/gitdir', f'{self.wt}/.git\n')
        touch(f'{self.wt}/.git', f'gitdir: {own}\n')
        self.assertIn(common, mounts(cs.bwrap_args(self.wt, self.home, 'b'), '--ro-bind'))
        os.remove(f'{common}/HEAD')                                # not a valid git folder
        self.assertNotIn(common, cs.bwrap_args(self.wt, self.home, 'b'))
        touch(f'{common}/HEAD', 'ref: refs/heads/main\n')
        touch(f'{own}/gitdir', '/another/copy/.git\n')             # the pointer now names the git folder of somebody else
        self.assertNotIn(common, cs.bwrap_args(self.wt, self.home, 'b'))

    def test_forged_git_pointer_cannot_bind_home_or_writable_gitdir(self):
        for target in (self.home, f'{self.home}/.ssh'):            # a fake evil/{gitdir,commondir} tries to mount the home folder or .ssh
            with self.subTest(target=target):
                touch(f'{self.wt}/.git', 'gitdir: evil\n')
                touch(f'{self.wt}/evil/gitdir', f'{self.wt}/.git\n')
                touch(f'{self.wt}/evil/commondir', f'{target}\n')
                ro = mounts(cs.bwrap_args(self.wt, self.home, 'b'), '--ro-bind')
                self.assertNotIn(target, ro)
        for base in (f'{self.wt}/repo', f'{self.home}/.claude/repo', f'{self.home}/{cs.SLOTS}/repo', self.home, f'{self.home}/{_util.STATE_REL}/repo'):
            with self.subTest(base=base):                          # a fake git folder in a writable path, the home itself or a hidden path: no mount
                own = f'{base}/worktrees/wt'
                touch(f'{base}/HEAD', 'ref: refs/heads/main\n')
                touch(f'{own}/commondir', '../..\n')
                touch(f'{own}/gitdir', f'{self.wt}/.git\n')
                touch(f'{self.wt}/.git', f'gitdir: {own}\n')
                self.assertNotIn(base, mounts(cs.bwrap_args(self.wt, self.home, 'b'), '--ro-bind'))

    def test_configured_paths_outside_home_are_covered_even_around_the_work_copy(self):
        out = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out, True)
        wt = f'{out}/state/wts/wt-1'
        for d in (wt, f'{out}/goals', f'{wt}/private'):
            os.makedirs(d)
        with mock.patch.dict(os.environ, {'AVALON_STATE': f'{out}/state', 'AVALON_GOAL_DATA': f'{out}/goals', 'AVALON_PRIVATE': f'{wt}/private'}):
            a = cs.bwrap_args(wt, self.home, 'b')
        last = {p: max(i for i, x in enumerate(a[:a.index('--chdir')]) if x == p) for p in (f'{out}/state', f'{out}/goals', wt, f'{wt}/private')}
        self.assertLess(last[f'{out}/state'], last[wt])
        self.assertLess(last[wt], last[f'{wt}/private'])
        self.assertLessEqual({f'{out}/state', f'{out}/goals', f'{wt}/private'}, set(mounts(a, '--tmpfs')))

    def test_preflight_gives_the_reason(self):
        fake = touch(f'{self.home}/bwrap', "#!/bin/sh\necho \"bwrap: Can't bind mount /x\" >&2\nexit 1\n")
        os.chmod(fake, 0o755)
        self.assertEqual(cs.preflight([fake, '--', 'claude']), "bwrap: Can't bind mount /x")
        self.assertIn('did not start', cs.preflight([f'{self.home}/none', '--', 'claude']))
        touch(fake, '#!/bin/sh\nshift\nexec "$@"\n')
        self.assertIsNone(cs.preflight([fake, '--', 'sh']))
        self.assertIn('not visible inside', cs.preflight([fake, '--', 'no-such-cli']))

    def test_wrap_allows_bash_once_and_keeps_the_command(self):
        cmd = ['setpriv', '--no-new-privs', '--', 'claude', '-p', 'x', '--permission-mode', 'acceptEdits']
        out = cs.wrap(cmd, self.wt, self.home, '/x/bwrap')
        self.assertEqual(out[-len(cmd) - 2:-2], cmd)
        self.assertEqual(out[-2:], ['--allowedTools', 'Bash'])
        again = cs.wrap(cmd + ['--allowedTools', 'Read'], self.wt, self.home, '/x/bwrap')
        self.assertEqual(again.count('--allowedTools'), 1)           # not added again when the caller already gave it

    def test_a_worktree_under_a_hidden_folder_is_not_hidden_away(self):
        wt = os.path.join(self.home, '.config', 'wt')
        os.makedirs(wt)
        a = cs.bwrap_args(wt, self.home, '/x/bwrap')
        self.assertNotIn(os.path.join(self.home, '.config'), mounts(a, '--tmpfs'))
        self.assertIn(wt, mounts(a, '--bind'))
        self.assertLess(a.index(self.home), a.index(wt))             # the home is emptied first, the work copy comes after it and is not covered

    def test_no_bwrap_or_no_worktree_means_no_sandbox(self):
        self.assertIsNone(cs.wrap(['claude'], os.path.join(self.home, 'missing'), self.home, '/x/bwrap'))
        self.assertIsNone(cs.wrap(['claude'], '', self.home, '/x/bwrap'))


FAKE_CLI = r"""#!%s
import glob, json, os
home, out = os.path.expanduser('~'), {}
def can(p):
    try:
        with open(p, 'a') as f:
            f.write('CHANGED')
        return True
    except OSError:
        return False
def see(p):
    return os.path.lexists(p if p.startswith('/') else os.path.join(home, p))
P = json.load(open('ask.json'))
for p in P['write']:
    out['write ' + p] = can(p if p.startswith('/') else os.path.join(home, p))
for p in P['see']:
    out['see ' + p] = see(p)
open('made.txt', 'w').write('done')
print(json.dumps(out))
"""


@unittest.skipUnless(REAL_BWRAP, 'bubblewrap is not installed')
class Live(unittest.TestCase):
    """A fake CLI in ~/.local/bin/claude and the real wrap: opens a real sandbox. HOME may be a temporary folder: it becomes empty, read-only."""
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp(prefix='cs-live-'))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.wt = f'{self.home}/.local/share/avalon/worktrees/wt-1'
        self.env = {**{k: v for k, v in os.environ.items() if k not in cs.SIGN_IN_ENV and not k.startswith('AVALON_')},
                    'HOME': self.home, 'PATH': f'{self.home}/.local/bin:/usr/bin:/bin'}
        self.own = os.path.relpath(cs.project_dir(self.wt, self.home), self.home)
        for f in ('.claude.json', '.claude/settings.json', '.claude/.credentials.json', '.claude/shell-snapshots/s.sh', '.claude/projects/other/talk.jsonl',
                  '.claude/projects/other/memory/MEMORY.md', '.claude/new-folder/f', 'new-folder/f', '.aws/credentials', '.ssh/id',
                  f'{self.own}/talk.jsonl', f'{self.own}/memory/MEMORY.md', 'state/s', 'private/p', '.local/share/avalon/goal-files/g'):
            touch(f'{self.home}/{f}')
        touch(f'{self.wt}/.git', 'gitdir: /x')
        os.chmod(touch(f'{self.home}/.local/bin/claude', FAKE_CLI % sys.executable), 0o755)

    def run_job(self, write=(), see=(), vendor='claude', cli='claude', **env):
        touch(f'{self.wt}/ask.json', json.dumps({'write': write, 'see': see}))
        with mock.patch.dict(os.environ, {**self.env, 'AVALON_STATE': f'{self.home}/state', 'AVALON_PRIVATE': f'{self.home}/private',
                                          'AVALON_GOAL_DATA': f'{self.home}/.local/share/avalon/goal-files', **env}, clear=True):
            cmd = cs.wrap([cli], self.wt, self.home, REAL_BWRAP, vendor)
            why = cs.preflight(cmd)
            if why and 'namespace' in why:
                self.skipTest('this account cannot create a sandbox here')
            self.assertIsNone(why)
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def text(self, rel):
        with open(f'{self.home}/{rel}') as f:
            return f.read()

    def test_a_write_job_works_end_to_end(self):
        got = self.run_job(write=['/tmp/c-cs-live', f'{self.own}/talk.jsonl', f'{self.own}/new.jsonl', '.claude/.credentials.json'])
        self.assertEqual(set(got.values()), {True}, got)
        self.assertEqual(self.text(os.path.relpath(f'{self.wt}/made.txt', self.home)), 'done')
        self.assertEqual(self.text(f'{self.own}/talk.jsonl'), 'xCHANGED')              # the conversation is kept and can be continued
        self.assertEqual(self.text('.claude/.credentials.json'), 'xCHANGED')           # a sign-in that the CLI renewed is kept
        self.assertFalse(os.path.exists('/tmp/c-cs-live'))                             # /tmp of the sandbox is private

    def test_nothing_else_can_be_changed(self):
        files = ['.claude.json', '.claude/settings.json', '.claude/shell-snapshots/s.sh', '.claude/projects/other/talk.jsonl',
                 '.claude/projects/other/memory/MEMORY.md', f'{self.own}/memory/MEMORY.md', '.ssh/id', '.local/bin/claude']
        before = {f: self.text(f) for f in files}
        got = self.run_job(write=[*files, 'b', f'{self.wt}/.git'])
        self.assertEqual({k for k, v in got.items() if v}, set(), got)
        self.assertEqual({f: self.text(f) for f in files}, before)
        self.run_job(write=['.claude/f'])                                              # private space: writable inside, not there outside
        self.assertFalse(os.path.exists(f'{self.home}/.claude/f'))

    def test_other_vendors_see_only_their_own_settings_folder(self):
        dirs = {'gemini': '.gemini/antigravity-cli', 'agclaude': '.gemini/antigravity-cli', 'codex': '.codex', 'grok': '.grok'}
        cli = {'gemini': 'agy', 'agclaude': 'agy', 'codex': 'codex', 'grok': 'grok'}
        for d in dirs.values():
            for f in ('auth', 'config.toml', 'settings.json', 'hooks/h', 'bin/tool'):
                touch(f'{self.home}/{d}/{f}')
        touch(f'{self.home}/.gemini/GEMINI.md')
        fake = f'{self.home}/.grok/bin/grok'                       # Grok is installed in its own settings folder, with a link on the PATH
        os.chmod(touch(fake, FAKE_CLI % sys.executable), 0o755)
        os.symlink(fake, f'{self.home}/.local/bin/grok')
        for name in ('agy', 'codex'):
            shutil.copy(f'{self.home}/.local/bin/claude', f'{self.home}/.local/bin/{name}')
        secret = ['.ssh', '.aws', '.claude', '.claude.json', '.local/bin/claude', 'state', 'private', '.local/share/avalon/goal-files']
        for vendor, own in dirs.items():
            others = [d for d in set(dirs.values()) if d != own]
            control = [f'{own}/{f}' for f in ('config.toml', 'settings.json', 'hooks/h', 'bin/tool')] + [f'.local/bin/{cli[vendor]}']
            control += ['.gemini/GEMINI.md'] if cli[vendor] == 'agy' else ['.grok/bin/grok'] if vendor == 'grok' else []
            with self.subTest(vendor):
                got = self.run_job(write=[f'{own}/auth', f'{own}/new', *control, '.b'], see=[*secret, *others], vendor=vendor, cli=cli[vendor])
                self.assertEqual({k for k, v in got.items() if v}, {f'write {own}/auth', f'write {own}/new'}, got)
                self.assertTrue(self.text(f'{own}/auth').endswith('CHANGED'))

    def test_shell_snapshots_and_other_conversations_and_unlisted_folders_are_not_visible(self):
        got = self.run_job(see=['.claude/shell-snapshots', '.claude/projects/other', '.claude/new-folder', 'new-folder', '.aws', '.ssh'])
        self.assertEqual(set(got.values()), {False}, got)

    def test_goal_files_state_and_private_settings_are_hidden_beside_the_work_copy(self):
        got = self.run_job(see=['.local/share/avalon/goal-files', 'state', 'private'])
        self.assertEqual(set(got.values()), {False}, got)

    def test_sign_in_by_environment_hides_the_file(self):
        self.assertTrue(self.run_job(see=['.claude/.credentials.json'])['see .claude/.credentials.json'])
        self.assertFalse(self.run_job(see=['.claude/.credentials.json'], CLAUDE_CODE_OAUTH_TOKEN='fake')['see .claude/.credentials.json'])

    def test_forged_git_pointer_cannot_expose_home_or_ssh(self):
        for target in (self.home, f'{self.home}/.ssh'):
            with self.subTest(target=target):
                touch(f'{self.wt}/.git', 'gitdir: evil\n')
                touch(f'{self.wt}/evil/gitdir', f'{self.wt}/.git\n')
                touch(f'{self.wt}/evil/commondir', f'{target}\n')
                got = self.run_job(see=['.ssh/id', '.aws/credentials'])
                self.assertEqual(got, {'see .ssh/id': False, 'see .aws/credentials': False})

    def test_inside_only_the_worktree_and_tmp_are_writable_and_secrets_are_empty(self):
        real_home = __import__('pwd').getpwuid(os.getuid()).pw_dir      # other tests have HOME in /tmp; this one checks under the real home too
        base = real_home if os.access(real_home, os.W_OK) else None     # inside a sandbox the home is read-only: use the temporary folder instead
        home = os.path.realpath(tempfile.mkdtemp(prefix='.cs-live-', dir=base))
        self.addCleanup(shutil.rmtree, home, True)
        for d in ('.ssh', _util.STATE_REL, 'wt'):
            os.makedirs(os.path.join(home, d))
        touch(os.path.join(home, '.ssh', 'id'), 'secret')
        probe = ("import os,json;h=%r;w=os.getcwd()\n"
                 "def can(p):\n    try:\n        open(p,'w').close(); return True\n    except OSError:\n        return False\n"
                 "print(json.dumps({'wt': can(w+'/a'), 'home': can(h+'/b'), 'tmp': can('/tmp/c'), 'ssh': os.path.exists(h+'/.ssh')}))" % home)
        r = subprocess.run(cs.bwrap_args(os.path.join(home, 'wt'), home, REAL_BWRAP) + [sys.executable, '-c', probe],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0 and 'namespace' in r.stderr:
            self.skipTest('this account cannot create a sandbox here')
        self.assertEqual(json.loads(r.stdout), {'wt': True, 'home': False, 'tmp': True, 'ssh': False}, r.stderr)
        self.assertFalse(os.path.exists('/tmp/c'))                  # the sandbox has a private /tmp: nothing stays on the host


if __name__ == '__main__':
    unittest.main()
