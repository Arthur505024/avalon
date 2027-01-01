"""The sandbox for Claude builds (skills/dispatch/claude_sandbox.py): the wrapped command, and the limits seen in one real run inside the sandbox."""
import _util
import json
import os
import shutil
import socket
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

    def test_only_a_linked_cli_or_codex_changes_the_arguments(self):
        real, bin_ = touch(f'{self.home}/app/agy'), f'{self.home}/.local/bin'
        for f in ('app/agy-host', '.local/bin/agy', '.local/bin/agy-host', '.local/bin/codex', '.local/bin/codex-host'):
            touch(f'{self.home}/{f}')
        def seen(vendor, cli):
            with mock.patch.object(cs.shutil, 'which', lambda name: f'{bin_}/{name}'):
                a = cs.bwrap_args(self.wt, self.home, 'b', vendor=vendor, cli=cli)
            return mounts(a, '--ro-bind')[1:], [a[i + 1:i + 3] for i, x in enumerate(a) if x == '--symlink']
        self.assertEqual(seen('gemini', 'agy'), ([f'{bin_}/agy'], []))
        self.assertEqual(seen('codex', 'codex'), ([f'{bin_}/codex', f'{bin_}/codex-host'], []))
        os.remove(f'{bin_}/agy')
        os.symlink(real, f'{bin_}/agy')
        self.assertEqual(seen('gemini', 'agy'), ([real, f'{real}-host'], [[real, f'{bin_}/agy']]))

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

    def services(self):
        """A folder that stands for /run, with a resolver file and another service beside it."""
        run = os.path.realpath(tempfile.mkdtemp(prefix='cs-run-'))
        self.addCleanup(shutil.rmtree, run, True)
        for name, value in (('RUN', run), ('RESOLV', f'{run}-etc/resolv.conf')):
            self.enterContext(mock.patch.object(cs, name, value))
        os.makedirs(f'{run}-etc')
        self.addCleanup(shutil.rmtree, f'{run}-etc', True)
        return run

    def test_run_is_empty_for_every_vendor_and_only_the_resolver_file_comes_back(self):
        run = self.services()
        real = touch(f'{run}/net/resolv.conf')
        cases = {'direct': [real], 'relative': [os.path.relpath(real, f'{run}-etc')], 'two links': [f'{run}/first/resolv.conf', real]}
        for case, chain in cases.items():
            at = cs.RESOLV
            for to in chain:
                os.makedirs(os.path.dirname(at), exist_ok=True)
                if os.path.lexists(at):
                    os.remove(at)
                os.symlink(to, at)
                at = to
            for vendor in ('claude', *cs.PROFILES):
                with self.subTest(case=case, vendor=vendor):
                    a = cs.bwrap_args(self.wt, self.home, 'b', vendor=vendor)
                    self.assertIn(run, mounts(a, '--tmpfs'))
                    back = [a[i + 1:i + 3] for i, x in enumerate(a) if x == '--ro-bind-try']
                    self.assertEqual(back, [[real, p] for p in ([chain[0]] if case == 'two links' else []) + [real]])
                    self.assertLess(a.index(run), a.index(real))
                    self.assertEqual([x for x in a if cs._under(x, run) and x not in (run, real, chain[0])], [])
        os.remove(cs.RESOLV)
        for kind in ('missing', 'a plain file'):                     # nothing of /run is needed then
            with self.subTest(kind):
                self.assertNotIn('--ro-bind-try', cs.bwrap_args(self.wt, self.home, 'b'))
            touch(cs.RESOLV)

    def test_a_work_folder_or_git_folder_in_run_works_or_is_refused_with_the_reason(self):
        run = self.services()
        user = f'{run}/user/{os.getuid()}'
        for d in (run, f'{run}/user', user, f'{run}/bus'):
            os.makedirs(d, exist_ok=True)
            with self.subTest(d), self.assertRaisesRegex(cs.SandboxError, 'services keep their sockets'):
                cs.bwrap_args(d, self.home, 'b')
        os.makedirs(f'{user}/.git')                                  # a checkout, but one that would open all the user's services
        with self.assertRaisesRegex(cs.SandboxError, 'services keep their sockets'):
            cs.bwrap_args(user, self.home, 'b')
        os.makedirs(f'{run}/media/disk/project/.git')                # a project on a removable disk
        a = cs.bwrap_args(f'{run}/media/disk/project', self.home, 'b')
        self.assertLess(a.index(run), a.index(f'{run}/media/disk/project'))
        own = f'{run}/media/disk/project/.git/worktrees/wt'          # its work copy in the home folder: git must work there too
        touch(f'{run}/media/disk/project/.git/HEAD', 'ref: refs/heads/main\n')
        touch(f'{own}/commondir', '../..\n')
        touch(f'{own}/gitdir', f'{self.wt}/.git\n')
        touch(f'{self.wt}/.git', f'gitdir: {own}\n')
        self.assertIn(f'{run}/media/disk/project/.git', mounts(cs.bwrap_args(self.wt, self.home, 'b'), '--ro-bind'))
        touch(f'{self.wt}/.git', f'gitdir: {run}/media/disk/other.git\n')
        with self.assertRaisesRegex(cs.SandboxError, 'the git folder .* is hidden'):
            cs.bwrap_args(self.wt, self.home, 'b')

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

RUN_PROBE = r"""
import json, os, socket, sys
run, reached = sys.argv[1], []
for p in sys.argv[2:]:
    with socket.socket(socket.AF_UNIX) as s:
        try:
            s.connect(p)
            reached.append(p)
        except OSError:
            pass
user = f'{run}/user/{os.getuid()}'
print(json.dumps({'mode': oct(os.stat(user).st_mode & 0o777) if os.path.isdir(user) else None, 'seen': sorted(os.path.join(d, x) for d, ds, fs in os.walk(run) for x in ds + fs), 'reached': reached}))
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

    def need_sandbox(self, why):
        if 'namespace' in why:
            self.skipTest('this account cannot create a sandbox here')

    def run_job(self, write=(), see=(), vendor='claude', cli='claude', **env):
        touch(f'{self.wt}/ask.json', json.dumps({'write': write, 'see': see}))
        with mock.patch.dict(os.environ, {**self.env, 'AVALON_STATE': f'{self.home}/state', 'AVALON_PRIVATE': f'{self.home}/private',
                                          'AVALON_GOAL_DATA': f'{self.home}/.local/share/avalon/goal-files', **env}, clear=True):
            cmd = cs.wrap([cli], self.wt, self.home, REAL_BWRAP, vendor)
            why = cs.preflight(cmd)
            self.need_sandbox(why or '')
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

    def test_codex_finds_its_helper_and_nothing_else_of_the_home_appears(self):
        outside = os.path.realpath(tempfile.mkdtemp(prefix='cs-tools-'))
        self.addCleanup(shutil.rmtree, outside, True)
        script = ("#!%s\nimport json, os\nh, me = os.path.expanduser('~'), os.path.realpath(__file__)\n"
                  "print(json.dumps({'me': me, 'helper': os.path.isfile(me + '-host'), 'home': sorted(os.path.relpath(os.path.join(d, f), h)"
                  " for d, ds, fs in os.walk(h) for f in fs + [x for x in ds if os.path.islink(os.path.join(d, x))])}))\n" % sys.executable)
        link, work = f'{self.home}/.local/bin/codex', [os.path.relpath(f'{self.wt}/{f}', self.home) for f in ('.git', 'ask.json')]
        app = ['app/bin/codex', 'app/bin/codex-host']
        for case, folder, chain, extra in (('outside', outside, [], []), ('twice', outside, [f'{self.home}/hop/codex'], []),
                                           ('in home', f'{self.home}/app/bin', [], app), ('in home, twice', f'{self.home}/app/bin', [f'{self.home}/hop/codex'], app)):
            for f in ('codex-host', 'other', 'codexrc'):
                touch(f'{folder}/{f}')
            os.chmod(touch(f'{folder}/codex', script), 0o755)
            if not os.path.lexists(f'{folder}/codex-key'):
                os.symlink(f'{self.home}/.ssh/id', f'{folder}/codex-key')
            to = f'{folder}/codex'
            for at in [*chain, link]:
                os.makedirs(os.path.dirname(at), exist_ok=True)
                if os.path.lexists(at):
                    os.remove(at)
                os.symlink(os.path.relpath(to, os.path.dirname(at)), at)
                to = at
            wrap = cs.wrap      # /tmp is empty inside: show the outside folder as a folder elsewhere on the host would be
            with self.subTest(case), mock.patch.object(cs, 'wrap', lambda *a: cs.show_file(wrap(*a), outside)):
                got = self.run_job(vendor='codex', cli='codex')
                self.assertEqual(got, {'me': f'{folder}/codex', 'helper': True, 'home': sorted(['.local/bin/codex', *work, *extra])})

    def inside(self, code, *args, wt=None, vendor='claude', cli=None):
        """Run a Python program in the real sandbox; it prints JSON."""
        with mock.patch.dict(os.environ, self.env, clear=True):
            a = cs.bwrap_args(wt or self.wt, self.home, REAL_BWRAP, vendor=vendor, cli=cli)
            r = subprocess.run([*a, sys.executable, '-c', code, *args], capture_output=True, text=True, timeout=30)
        self.need_sandbox(r.stderr if r.returncode else '')
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def listen(self, path):
        s = socket.socket(socket.AF_UNIX)
        self.addCleanup(s.close)
        s.bind(path)
        s.listen()
        with socket.socket(socket.AF_UNIX) as c:                     # outside it answers
            c.connect(path)
        return path

    def test_nothing_of_run_but_the_resolver_file_is_visible_and_its_sockets_are_closed(self):
        user, real = f'/run/user/{os.getuid()}', os.path.realpath('/etc/resolv.conf')
        sockets = ['/run/docker.sock', '/run/dbus/system_bus_socket', '/run/systemd/private']
        for base in ('/run/lock', user):
            if os.access(base, os.W_OK):                             # not in the sandbox of the tests: there the test with a stand-in folder does it
                folder = tempfile.mkdtemp(prefix='cs-run-', dir=base)
                self.addCleanup(shutil.rmtree, folder, True)
                sockets.append(self.listen(f'{folder}/s'))
        want = {user} if os.path.isdir(user) else set()              # an empty folder of its own, see bwrap_args
        want |= {real} if cs._under(real, '/run') and os.path.isfile(real) else set()
        parents = {os.path.dirname(p) for p in want} | {os.path.dirname(os.path.dirname(p)) for p in want}
        for vendor in ('claude', *cs.PROFILES):
            with self.subTest(vendor):
                got = self.inside(RUN_PROBE, '/run', *sockets, vendor=vendor)
                self.assertEqual(set(got['seen']), {p for p in want | parents if cs._under(p, '/run') and p != '/run'})
                self.assertEqual(got['reached'], [])
                self.assertEqual(got['mode'], '0o700' if os.path.isdir(user) else None)      # nobody else may look into it

    def test_name_lookup_works_inside(self):
        ask = ("import json, os, socket\ntry:\n    ok = bool(socket.getaddrinfo('avalon-test.localhost', 80))\nexcept OSError:\n    ok = False\n"
               "p = '/etc/resolv.conf'\nprint(json.dumps([ok, open(p).read() if os.path.isfile(p) else None]))")
        outside = json.loads(subprocess.run([sys.executable, '-c', ask], capture_output=True, text=True, timeout=30).stdout)
        self.assertEqual(self.inside(ask), outside)                  # systemd-resolved answers *.localhost itself: no question leaves the machine

    def test_a_stand_in_for_run_with_its_own_services(self):
        spot = '/var/tmp' if os.access('/var/tmp', os.W_OK) else f'/run/user/{os.getuid()}'     # /tmp is replaced inside; a build sees the second one
        base = os.path.realpath(tempfile.mkdtemp(prefix='cs-run-', dir=spot))
        self.addCleanup(shutil.rmtree, base, True)
        run, etc = f'{base}/run', f'{base}/resolv.conf'
        real, project = touch(f'{run}/net/resolv.conf', 'nameserver 192.0.2.1'), f'{run}/media/disk/project'
        os.symlink(real, etc)
        os.makedirs(f'{project}/.git')
        tool = touch(f'{run}/media/disk/bin/codex', '#!/bin/sh\necho tool\n')
        os.chmod(tool, 0o755)
        os.symlink(tool, f'{self.home}/.local/bin/codex')
        sockets = [self.listen(f'{run}/docker.sock'), self.listen(f'{run}/net/private')]     # the second one beside the resolver file
        os.makedirs(f'{base}/other')
        with mock.patch.object(cs, 'RUN', f'{base}/other'):
            self.assertEqual(self.inside(RUN_PROBE, run, *sockets)['reached'], sockets)      # open as long as it is not the folder to hide
        with mock.patch.object(cs, 'RUN', run), mock.patch.object(cs, 'RESOLV', etc):
            for vendor in ('claude', *cs.PROFILES):
                with self.subTest(vendor):
                    got = self.inside(RUN_PROBE, run, *sockets, vendor=vendor)
                    self.assertEqual(got, {'mode': None, 'seen': [f'{run}/net', real], 'reached': []})
            self.assertEqual(self.inside('import json; print(json.dumps(open(%r).read()))' % etc), 'nameserver 192.0.2.1')
            got = self.inside("import json, os; open('made', 'w').close(); print(json.dumps([os.path.isdir('.git'), os.listdir(%r)]))" % f'{run}/media/disk', wt=project)
            self.assertEqual(got, [True, ['project']])                                       # a project there works, its neighbours stay hidden
            self.assertTrue(os.path.exists(f'{project}/made'))
            self.assertEqual(self.inside("import json, subprocess; print(json.dumps(subprocess.check_output(['codex'], text=True)))",
                                         vendor='codex', cli='codex'), 'tool\n')              # and so does a program there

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
