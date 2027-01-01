"""The macOS worker sandbox (skills/dispatch/mac_sandbox.py), as far as Linux can tell: the generated profile, read by a model of Seatbelt
(_sbpl.py), odd folder names, the environment and the token file. test_macos_paths.py has the runs with a stand-in for sandbox-exec.
What macOS itself does is checked on a Mac by skills/dispatch/mac_selfcheck.py."""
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
import mac_sandbox as ms
import mac_selfcheck as sc
from _sbpl import Profile, Str, parse

BWRAP = shutil.which('bwrap', path=os.path.expanduser('~/.local/bin') + ':/usr/local/libexec/avalon:/usr/bin')
ODD = 'R&D (old) "a\\b" [x] *é中'
STAND_IN = '''#!PYTHON
# sandbox-exec stand-in, not Seatbelt. The proof is answered by the model (_sbpl.py) from the profile it was given; any other command runs in bwrap,
# which shows only the folders that the profile opens (P* parameters). Each start is noted in LOG.
import json, os, re, sys
sys.path.insert(0, 'TESTS')
from _sbpl import Profile
a, params = sys.argv[1:], []
assert a[0] == '-p'
text, a = a[1], a[2:]
while a[0] == '-D':
    params.append(a[1].split('=', 1)); a = a[2:]
proof = '-S' in a
with open('LOG', 'a') as f: f.write('proof ' if proof else 'job ')
if proof:
    p = Profile(text, params)
    ok = {'read': lambda x: p.decide('file-read-data', path=x), 'list': lambda x: p.decide('file-read-data', path=x),
          'append': lambda x: p.decide('file-write-data', path=x), 'create': lambda x: p.decide('file-write-create', path=x),
          'service': lambda x: p.decide('mach-lookup', name=x)}
    print(json.dumps(['done' if ok[k](x) else 'refused' for k, x in json.loads(a[-1])]))
    sys.exit()
if 'BWRAP' == 'none': os.execvp(a[0], a)      # already inside bwrap (test_macos_paths.py)
write = set(re.findall(r'param "(P[0-9]+)"', ''.join(re.findall(r'\\(allow file-read\\* file-write\\*\\n(?:  .*\\n)+', text + '\\n'))))
cmd = ['BWRAP', '--ro-bind', '/', '/', '--dev', '/dev', '--proc', '/proc', '--tmpfs', 'BASE']
for k, v in sorted(params, key=lambda kv: len(kv[1])):
    if os.path.exists(v) and not os.path.islink(v): cmd += ['--bind' if k in write else '--ro-bind', v, v]
os.execv(cmd[0], cmd + ['--remount-ro', 'BASE', '--chdir', os.getcwd(), '--'] + a)
'''
NOTHING = '#!/bin/sh\nwhile [ "$1" = -p ] || [ "$1" = -D ]; do shift 2; done\nexec "$@"\n'      # runs the command without any sandbox


class Base(unittest.TestCase):
    def setUp(self):
        self.top = os.path.realpath(tempfile.mkdtemp(prefix='ms-'))
        self.addCleanup(shutil.rmtree, self.top, True)
        self.home, self.base = f'{self.top}/home', f'{self.top}/home/.avalon/state/mac-sandbox'
        self.bin = f'{self.home}/.local/bin'
        for d in ('.ssh', '.aws', '.config/avalon', '.local/share/claude/versions', '.claude/projects', 'other-project'):
            os.makedirs(f'{self.home}/{d}')
        os.makedirs(self.bin)
        self.write(f'{self.home}/.local/share/claude/versions/2', '#!/bin/sh\nexit 0\n', 0o755)
        os.symlink(f'{self.home}/.local/share/claude/versions/2', f'{self.bin}/claude')
        self.write(f'{self.home}/.config/avalon/claude-worker-token', 'fake-token-for-the-tests-0001\n', 0o600)
        self.outer = {'PATH': f'{self.bin}:/usr/bin:/bin', 'USER': 'u', 'LOGNAME': 'u'}

    def write(self, path, data='', mode=0o644):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as f:
            f.write(data)
        os.chmod(path, mode)
        return path

    def git(self, d, *a):
        subprocess.run(['git', '-C', d, '-c', 'user.name=t', '-c', 'user.email=t@localhost', *a], check=True, capture_output=True, timeout=60)

    def worktree(self, name='wt'):
        repo, wt = f'{self.home}/repo', f'{self.home}/work trees/{name}'
        os.makedirs(repo)
        self.git(repo, 'init', '-q', '-b', 'main')
        self.write(f'{repo}/a.txt', 'a\n')
        self.git(repo, 'add', '-A')
        self.git(repo, 'commit', '-q', '-m', 'x')
        self.git(repo, 'worktree', 'add', '-q', '-b', 'card', wt)
        return repo, wt

    def job(self, workdir, mode='work', **kw):
        with mock.patch.dict(os.environ, HOME=self.home):
            return ms.prepare(workdir, mode, kw.pop('program', 'claude'), self.home, self.base, kw.pop('outer', self.outer), **kw)


    def stand_in(self, log):
        text = STAND_IN.replace('PYTHON', sys.executable).replace('TESTS', os.path.dirname(os.path.abspath(__file__))).replace('LOG', log)
        return self.write(f'{self.top}/sandbox-exec', text.replace('BWRAP', BWRAP or 'bwrap').replace('BASE', self.home), 0o755)


class Decisions(Base):
    """What the generated profile decides, for a real worktree in a folder with spaces."""

    def setUp(self):
        super().setUp()
        self.repo, self.wt = self.worktree()
        self.j = self.job(self.wt)
        self.p = Profile(self.j.text, self.j.params)

    def yes(self, op, *paths, **q):
        for x in paths or [None]:
            self.assertTrue(self.p.decide(op, **({'path': x} if x else {}), **q), f'{op} {x} {q} should be allowed')

    def no(self, op, *paths, **q):
        for x in paths or [None]:
            self.assertFalse(self.p.decide(op, **({'path': x} if x else {}), **q), f'{op} {x} {q} should be refused')

    def test_nothing_personal_can_be_read_or_written(self):
        h = self.home
        personal = [f'{h}/{x}' for x in ('.ssh/id_ed25519', '.aws/credentials', '.kube/config', '.config/gh/hosts.yml', '.netrc', '.npmrc',
                    '.zsh_history', '.zshrc', '.claude/projects/x.jsonl', '.claude.json', '.codex/auth.json', '.config/avalon/claude-worker-token',
                    'Library/Keychains/login.keychain-db', 'Library/Application Support/Firefox/Profiles/x/cookies.sqlite', 'other-project/src/a.py',
                    'a-credential-folder-nobody-has-heard-of/key', 'repo/a.txt')]
        personal += [self.j.folder + '/canary', '/Volumes/Backup/x', '/Users/someone/x', '/private/tmp/x', '/private/var/folders/ab/cd/T/x',
                     '/Library/Application Support/SomeAgent/config', '/opt/homebrew/var/postgresql@17/PG_VERSION', '/opt/homebrew/etc/redis.conf',
                     '/System/Volumes/Data/Users/u/.ssh/id_ed25519']
        self.no('file-read-data', *personal)
        self.no('file-write-data', *personal)
        self.no('file-write-create', *personal)
        self.no('file-write-unlink', *personal)

    def test_the_job_can_do_its_work(self):
        w = self.wt
        for op in ('file-read-data', 'file-write-data', 'file-write-create', 'file-write-unlink'):
            self.yes(op, f'{w}/a.txt', f'{w}/new folder/b', f'{self.j.tmp}/x', f'{self.j.home}/.claude.json', f'{self.j.home}/.claude/projects/s.jsonl')
        self.yes('file-read-data', '/', '/usr/bin/git', '/bin/sh', '/private/etc/ssl/cert.pem', '/opt/homebrew/bin/node', '/dev/null',
                 f'{self.bin}/claude', f'{self.home}/.local/share/claude/versions/2', f'{self.repo}/.git/config', f'{w}/.git', f'{w}/.claude/settings.json',
                 '/Library/Application Support/ClaudeCode/managed-settings.json', '/opt/homebrew/etc/openssl@3/cert.pem')
        self.no('file-write-data', '/usr/bin/git', f'{self.bin}/claude', f'{self.repo}/.git/config', f'{self.repo}/.git/hooks/pre-commit')
        self.yes('process-exec', '/usr/bin/git')
        self.yes('network-outbound', host='example.com')
        self.yes('network-outbound', '/private/var/run/mDNSResponder', unix=True)
        self.yes('network-inbound', host='localhost')
        self.yes('network-bind', f'{self.j.tmp}/s.sock', unix=True)
        self.yes('mach-lookup', name='com.apple.trustd.agent')

    def test_settings_that_run_outside_the_sandbox_later_cannot_be_planted(self):
        w = self.wt
        for rel in ('.git', '.git/hooks/post-checkout', '.mcp.json', '.MCP.json', '.claude/settings.json', '.Claude/Settings.JSON', '.claude/settings.local.json',
                    '.claude/hooks/x.sh', '.codex/config.toml', '.grok/sandbox.toml', '.gemini/settings.json'):
            for op in ('file-write-data', 'file-write-create', 'file-write-unlink'):
                self.no(op, f'{w}/{rel}')
        self.no('file-write-unlink', f'{w}/.claude', w, self.j.home, self.j.tmp, f'{self.j.home}/.claude')      # move away, edit, move back
        self.no('file-write-create', f'{w}/.claude', f'{w}/.CLAUDE')                                              # or a link in its place
        self.no('file-write-create', f'{self.j.home}/.claude/settings.json', f'{self.j.home}/.claude/skills/x/SKILL.md')
        self.yes('file-write-create', f'{w}/.gitignore', f'{w}/sub/.git', f'{w}/.claude/skills/x/SKILL.md', f'{w}/docs/.mcp.json.md')

    def test_ways_out_of_the_sandbox(self):
        for name in ('com.apple.SecurityServer', 'com.apple.securityd.xpc', 'com.apple.secd', 'com.apple.pasteboard.1', 'com.apple.cfprefsd.agent',
                     'com.apple.coreservices.appleevents', 'com.apple.coreservices.launchservicesd', 'com.apple.lsd.mapdb', 'com.apple.sysmond', 'com.apple.tccd.system', 'com.example.unknown'):
            self.no('mach-lookup', name=name)
        self.no('appleevent-send')
        self.no('job-creation')
        self.no('lsopen')
        self.no('process-exec', *ms.SEALED)
        self.no('file-read-data', *ms.SEALED)
        for s in ('/private/tmp/com.apple.launchd.abc/Listeners', '/private/var/run/com.apple.launchd.abc/Listeners', f'{self.home}/.docker/run/docker.sock',
                  '/private/var/run/docker.sock', '/private/var/run/syslog'):
            self.no('network-outbound', s, unix=True)
        self.no('network-inbound', host='192.0.2.1')
        self.no('signal', target='others')
        self.yes('signal', target='same-sandbox')
        self.no('process-info-pidinfo', target='others')
        self.no('process-info-codesignature', target='others')
        self.no('process-info-pidinfo', target='same-sandbox')          # a command must not read the token out of claude's environment
        self.yes('process-info-pidinfo', target='self')
        self.yes('process-info-codesignature', target='same-sandbox')
        self.no('sysctl-read', name='kern.procargs2')
        self.no('sysctl-read', name='kern.proc.all')
        self.yes('sysctl-read', name='hw.ncpu')
        self.no('file-ioctl', '/dev/ttys001')
        self.no('file-write-data', '/dev/ttys001', '/dev/tty')

    def test_a_read_only_job_changes_nothing_in_the_work_folder(self):
        j = self.job(self.wt, 'read')
        p = Profile(j.text, j.params)
        self.assertTrue(p.decide('file-read-data', path=f'{self.wt}/a.txt'))
        for op in ('file-write-data', 'file-write-create', 'file-write-unlink'):
            self.assertFalse(p.decide(op, path=f'{self.wt}/a.txt'))
        self.assertTrue(p.decide('file-write-create', path=f'{j.tmp}/x'))
        self.assertNotEqual(j.home, self.j.home)         # a builder leaves no notes for the reviewer

    def test_the_settings_file_cannot_open_what_must_stay_unchanged(self):
        sub, cfg = f'{self.wt}/build out', f'{self.home}/.config/avalon/mac-sandbox.json'
        os.makedirs(sub)
        for write in (sub, f'{self.wt}/a.txt', self.wt, f'{self.home}/work trees', f'{self.home}/repo', f'{self.home}/repo/.git'):
            self.write(cfg, json.dumps({'write': [write]}))
            for mode in ms.MODES:
                j = self.job(self.wt, mode)
                p = Profile(j.text, j.params)
                for op in ('file-write-data', 'file-write-create', 'file-write-unlink'):
                    self.assertFalse(p.decide(op, path=f'{self.repo}/.git/config'), (write, mode, op))
                    for f in (f'{sub}/x', f'{self.wt}/a.txt'):
                        self.assertEqual(p.decide(op, path=f), mode == 'work' and (op, f) != ('file-write-unlink', write), (write, mode, op, f))
                self.assertTrue(p.decide('file-write-create', path=f'{j.tmp}/x'))
                self.assertIn(('append', f'{self.repo}/.git/config'), j.closed)
                if mode == 'read' and write in (sub, f'{self.wt}/a.txt'):         # the proof tries it as well, not only the top folder
                    self.assertTrue([t for t in j.closed if t[0] in ('create', 'append') and ms.inside(t[1], write)], write)

    def test_self_check_variant_unseals_programs_but_not_the_services(self):
        j = self.job(self.wt, sealed=('/bin/launchctl',))
        p = Profile(j.text, j.params)
        self.assertTrue(p.decide('process-exec', path='/usr/bin/osascript'))
        self.assertFalse(p.decide('process-exec', path='/bin/launchctl'))
        self.assertFalse(p.decide('mach-lookup', name='com.apple.SecurityServer'))


class Text(Base):
    def test_no_rule_without_a_filter_opens_files_network_or_services(self):
        """`(allow file-read*)` with nothing after it means every file; an empty folder list must never become one."""
        for reads, writes, mode in (((), (), 'work'), ((), (), 'read'), (('/a',), ('/b',), 'work')):
            text, params = ms.profile('/w', '/h', '/t', mode, reads, writes)
            for verdict, *rest in parse(text)[1:]:
                filters = [x for x in rest if isinstance(x, list)]
                if verdict == 'allow' and not filters:
                    self.assertFalse([op for op in rest if op.startswith(('file-read*', 'file-read-data', 'file-write', 'network', 'mach'))], rest)
            Profile(text, params)

    def test_odd_names_stay_names(self):
        for name in (ODD, 'a") (allow default) ("b', "it's; $(x) `y`", '#"raw"', 'P0'):
            wt = f'/Users/x y/{name}/wt'
            text, params = ms.profile(wt, '/h', '/t', reads=[f'/Users/x y/{name}/tools'])
            self.assertNotIn(['allow', 'default'], parse(text))
            p = Profile(text, params)
            self.assertTrue(p.decide('file-write-data', path=f'{wt}/f'))
            self.assertFalse(p.decide('file-write-data', path=f'{wt}/.git/config'))
            self.assertFalse(p.decide('file-read-data', path=f'/Users/x y/{name}/other'))
            self.assertTrue(p.decide('file-read-data', path=f'/Users/x y/{name}/tools/t'))
            self.assertFalse(p.decide('file-write-data', path=f'/Users/x y/{name}/tools/t'))

    def test_dots_in_a_path_match_only_dots(self):
        text, params = ms.profile('/a.b/wt', '/h', '/t')
        self.assertTrue(Profile(text, params).decide('file-write-data', path='/a.b/wt/xgit/config'))

    def test_control_characters_and_too_long_paths_are_refused(self):
        for bad in ('/a\nb', '/a\0b', '/a\x7fb', '/a\udce9b', '/' + 'x' * 900):
            with self.assertRaises(ms.SandboxError):
                ms.profile(bad, '/h', '/t')

    def test_every_string_fits_what_sandbox_exec_can_read(self):
        def walk(x):
            if isinstance(x, Str):
                self.assertLess(len(x.encode()), 1025)
            elif isinstance(x, list):
                [walk(y) for y in x]
        walk(parse(ms.profile('/' + 'a' * 600, '/h', '/t')[0]))

    def test_a_damaged_template_is_refused(self):
        bad = self.write(f'{self.top}/t.sb', '(version 1)\n(allow default)\n')
        with mock.patch.object(ms, 'TEMPLATE', bad), self.assertRaisesRegex(ms.SandboxError, 'damaged'):
            ms.profile('/w', '/h', '/t')

    def test_command_line(self):
        j = self.job(self.worktree()[1])
        line = ms.argv(j, ['claude', '-p', 'x y'])
        self.assertEqual(line[:3], ['/usr/bin/sandbox-exec', '-p', j.text])
        self.assertEqual(line[-3:], ['claude', '-p', 'x y'])
        self.assertEqual(line[3::2][:len(j.params)], ['-D'] * len(j.params))
        self.assertIn(f'P0={dict(j.params)["P0"]}', line)
        self.assertNotIn(self.top, j.text.split(';@')[0].replace(j.workdir, '').replace(j.home, ''))    # paths only as parameters, or in the name rules


class Prepare(Base):
    def test_git_folder_is_opened_only_when_both_sides_agree(self):
        repo, wt = self.worktree()
        self.assertEqual(ms.git_dirs(wt, self.home), [f'{repo}/.git'])
        self.assertEqual(ms.git_dirs(repo, self.home), [])
        fake = f'{self.home}/fake'
        self.write(f'{fake}/.git', f'gitdir: {self.home}/.ssh/worktrees/x\n')
        self.write(f'{self.home}/.ssh/worktrees/x/commondir', '../..\n')
        self.assertEqual(ms.git_dirs(fake, self.home), [])                                          # .ssh does not point back
        self.write(f'{fake}/.git', f'gitdir: {repo}/.git/worktrees/wt\n')
        self.assertEqual(ms.git_dirs(fake, self.home), [])                                          # someone else's worktree

    def test_folders_that_are_never_a_work_folder(self):
        for d in (self.home, self.top, '/', f'{self.home}/.ssh', f'{self.home}/.config/avalon', f'{self.home}/missing', '', f'{self.home}/.avalon'):
            with self.assertRaises(ms.SandboxError, msg=d):
                self.job(d)

    def test_avalons_own_data_stays_closed_inside_an_opened_folder(self):
        wt = self.worktree()[1]
        own = {'STATE': f'{self.home}/share/avalon/state', 'PRIVATE': f'{wt}/private'}
        with mock.patch.dict(os.environ, {'AVALON_' + k: v for k, v in own.items()}):
            self.assertLessEqual(set(own.values()), set(cs.hide_paths(self.home)))          # the list Linux uses
            self.write(f'{self.home}/.config/avalon/mac-sandbox.json', json.dumps({'write': ['~/share']}))
            j = self.job(wt)
        p = Profile(j.text, j.params)
        self.assertTrue(p.decide('file-write-data', path=f'{self.home}/share/x'))
        for d in own.values():
            for op in ('file-read-data', 'file-write-data', 'file-write-create'):
                self.assertFalse(p.decide(op, path=f'{d}/x'), (op, d))
        self.assertLess(set(cs.SIGN_INS), set(ms.NEVER))

    def test_extra_folders_from_the_settings_file(self):
        wt = self.worktree()[1]
        os.makedirs(f'{self.home}/tools/sdk')
        cfg = f'{self.home}/.config/avalon/mac-sandbox.json'
        self.write(cfg, json.dumps({'read': ['~/tools/sdk']}))
        j = self.job(wt)
        self.assertTrue(Profile(j.text, j.params).decide('file-read-data', path=f'{self.home}/tools/sdk/x'))
        self.assertFalse(Profile(j.text, j.params).decide('file-write-data', path=f'{self.home}/tools/sdk/x'))
        os.symlink(f'{self.home}/.ssh', f'{self.home}/tools/link')
        for bad in ({'read': ['~/.ssh']}, {'read': ['~/.SSH/x']}, {'read': ['~/']}, {'write': ['/']}, {'read': ['~/Library']}, {'read': ['~/tools/link']},
                    {'read': ['relative']}, {'read': '~/tools'}, {'reads': []}, [], {'read': ['~/.config/gh']}):
            self.write(cfg, json.dumps(bad))
            with self.assertRaises(ms.SandboxError, msg=bad):
                self.job(wt)
        self.write(cfg, 'not json')
        with self.assertRaises(ms.SandboxError):
            self.job(wt)

    def test_environment_is_an_allow_list(self):
        secrets = {'AWS_SECRET_ACCESS_KEY': 's', 'GITHUB_TOKEN': 's', 'KUBECONFIG': '/x', 'SSH_AUTH_SOCK': '/x', 'ANTHROPIC_API_KEY': 's', 'DYLD_INSERT_LIBRARIES': 's',
                   'CLAUDE_CODE_OAUTH_TOKEN': 's', 'BASH_ENV': 's', 'AVALON_API_TOKEN': 's', 'AVALON_LOCAL_TOKEN': 's'}
        ca = self.write(f'{self.home}/ca/corp.pem', 'x')
        outer = {**self.outer, **secrets, 'HTTPS_PROXY': 'http://p:1', 'LC_ALL': 'C', 'AVALON_JOB_ID': 'j', 'NODE_EXTRA_CA_CERTS': ca,
                 'PATH': f'{self.home}/private-bin:relative:{self.bin}:/usr/bin:/bin'}
        with mock.patch.object(ms, 'developer_bin', return_value=None):
            j = self.job(self.worktree()[1], outer=outer)
        self.assertFalse(set(secrets) & set(j.env))
        self.assertNotIn('s', j.env.values())
        self.assertEqual((j.env['HTTPS_PROXY'], j.env['LC_ALL'], j.env['AVALON_JOB_ID'], j.env['USER']), ('http://p:1', 'C', 'j', 'u'))
        self.assertEqual((j.env['HOME'], j.env['TMPDIR'], j.env['CLAUDE_CODE_TMPDIR']), (j.home, j.tmp, j.tmp))
        self.assertEqual(j.env['PATH'], f'{self.bin}:/usr/bin:/bin')
        self.assertEqual(j.env['GIT_CONFIG_NOSYSTEM'], '1')           # Homebrew's own git stops when it may not read its settings
        p = Profile(j.text, j.params)
        self.assertTrue(p.decide('file-read-data', path=ca))
        self.assertFalse(p.decide('file-read-data', path=f'{self.home}/ca/corp.key'))

    def test_developer_tools_come_before_the_shims(self):
        self.write(f'{self.top}/clt/usr/bin/git', '')
        with mock.patch.object(ms, 'developer_bin', return_value=f'{self.top}/clt/usr/bin'):
            j = self.job(self.worktree()[1])
        self.assertEqual(j.env['PATH'], f'{self.bin}:{self.top}/clt/usr/bin:/usr/bin:/bin')
        self.assertEqual(ms.developer_bin(f'{self.top}/none', f'{self.top}/clt'), f'{self.top}/clt/usr/bin')
        self.assertIsNone(ms.developer_bin(f'{self.top}/none', f'{self.top}/none'))

    def test_job_folder_is_kept_for_the_card_and_removed_with_the_work_folder(self):
        repo, wt = self.worktree()
        j = self.job(wt)
        self.write(f'{j.home}/.claude/projects/s.jsonl', 'x')
        os.rmdir(f'{j.home}/.cache')
        os.symlink(f'{self.home}/other-project', f'{j.home}/.cache')         # planted from inside: the host must not write through it
        self.assertEqual(self.job(wt).folder, j.folder)
        self.assertTrue(os.path.exists(f'{j.home}/.claude/projects/s.jsonl'))
        self.assertEqual(os.listdir(f'{self.home}/other-project'), [])
        self.assertEqual(os.stat(j.folder).st_mode & 0o777, 0o700)
        shutil.rmtree(wt)
        self.job(f'{self.home}/other-project')
        self.assertFalse(os.path.exists(j.folder))
        self.assertTrue(os.path.isdir(f'{self.home}/other-project'))

    def test_a_replaced_job_folder_is_refused(self):
        wt = self.worktree()[1]
        j = self.job(wt)
        shutil.rmtree(j.tmp)
        os.symlink(f'{self.home}/.ssh', j.tmp)
        with self.assertRaisesRegex(ms.SandboxError, 'tampered'):
            self.job(wt)

    def test_npm_install_opens_the_whole_package_tree(self):
        lib = f'{self.home}/.npm-global/lib/node_modules'
        self.write(f'{lib}/@anthropic-ai/claude-code/cli.js', 'x', 0o755)
        os.makedirs(f'{self.home}/.npm-global/bin')
        os.symlink(f'{lib}/@anthropic-ai/claude-code/cli.js', f'{self.home}/.npm-global/bin/claude')
        got = ms.program_paths('claude', f'{self.home}/.npm-global/bin')
        self.assertEqual(got, [f'{self.home}/.npm-global/bin/claude', f'{lib}/@anthropic-ai/claude-code/cli.js', lib])
        with self.assertRaisesRegex(ms.SandboxError, 'not on PATH'):
            ms.program_paths('claude', '/nonexistent')


class Token(Base):
    def test_token_file(self):
        f = f'{self.home}/.config/avalon/claude-worker-token'
        self.assertEqual(ms.read_token(self.home), 'fake-token-for-the-tests-0001')
        os.chmod(f, 0o640)
        with self.assertRaisesRegex(ms.SandboxError, 'chmod 600') as e:
            ms.read_token(self.home)
        self.assertNotIn('fake-token', str(e.exception))
        for bad in ('', 'short', 'two tokens-in-this-file-aaaa bbbb'):
            self.write(f, bad, 0o600)
            with self.assertRaisesRegex(ms.SandboxError, 'does not hold one token'):
                ms.read_token(self.home)
        os.remove(f)
        os.symlink(self.write(f'{self.home}/t', 'x' * 30, 0o600), f)
        with self.assertRaisesRegex(ms.SandboxError, 'claude setup-token'):
            ms.read_token(self.home)


class Wrap(Base):
    def wrap(self, cmd, wt, mode='work', **kw):
        kw = {'exe': '/x/sandbox-exec', 'managed': f'{self.top}/none', **kw}
        with mock.patch.dict(os.environ, {'HOME': self.home, 'PATH': self.outer['PATH']}):
            return ms.wrap(cmd, wt, mode, self.home, self.base, **kw)

    def test_command_and_tools(self):
        wt = self.worktree()[1]
        cmd = ['claude', '-p', '--permission-mode', 'acceptEdits']
        with mock.patch.object(ms, 'prove') as prove:
            out = self.wrap(cmd, wt)
            self.assertEqual(prove.call_count, 1)
            self.assertEqual(out[1:7], [os.path.abspath(ms.__file__), 'enter', 'work', wt, ms.digest(prove.call_args.args[0]), '--'])
            self.assertEqual(out[7:], cmd + ['--allowedTools', 'Bash', '--settings', ms.NO_NESTING])
            self.assertNotIn('fake-token', ' '.join(out))                               # other accounts can see command lines
            self.assertNotIn('--allowedTools', self.wrap(cmd, wt, 'read'))
            self.assertEqual(self.wrap(cmd + ['--allowedTools', 'Read', '--settings', 'x'], wt).count('--allowedTools'), 1)

    def test_reasons_not_to_start(self):
        wt = self.worktree()[1]
        with self.assertRaisesRegex(ms.SandboxError, 'sandbox-exec not found'), mock.patch.object(ms, 'SANDBOX_EXEC', '/nonexistent'):
            self.wrap(['claude'], wt, exe=None)
        self.write(f'{self.top}/policy/managed-settings.d/10.json', '{"sandbox": {"enabled": true}}')
        with self.assertRaisesRegex(ms.SandboxError, 'policy'):
            self.wrap(['claude'], wt, managed=f'{self.top}/policy')
        self.write(f'{self.top}/policy/managed-settings.d/10.json', '{"sandbox": {"enabled": false}}')
        self.assertIsNone(ms.policy_conflict(f'{self.top}/policy'))
        with self.assertRaisesRegex(ms.SandboxError, 'did not run'):
            self.wrap(['claude'], wt)
        os.remove(f'{self.home}/.config/avalon/claude-worker-token')
        with self.assertRaisesRegex(ms.SandboxError, 'setup-token'):
            self.wrap(['claude'], wt)

    def test_proof_refuses_a_sandbox_that_does_nothing(self):
        j = self.job(self.worktree()[1])
        before = sorted(os.listdir(self.home))
        with self.assertRaisesRegex(ms.SandboxError, 'did not hold: read .*canary should be refused, but the answer was done'):
            ms.prove(j, self.write(f'{self.top}/nothing', NOTHING, 0o755))
        self.assertEqual(sorted(os.listdir(self.home)), before)          # what the tries made is gone again
        for code, said in ((65, 'sandbox-exec: Error reading string'), (71, 'sandbox-exec: sandbox_apply: Operation not permitted')):
            broken = self.write(f'{self.top}/broken', f'#!/bin/sh\necho "{said}" >&2\nexit {code}\n', 0o755)
            with self.assertRaisesRegex(ms.SandboxError, f'nothing ran .{said}'):
                ms.prove(j, broken)

    def test_every_single_denial_must_be_seen(self):
        wt = self.worktree()[1]
        for d in ('.ssh', '.aws', 'Library/Keychains'):
            os.makedirs(f'{self.home}/{d}', exist_ok=True)
        for mode in ms.MODES:
            j = self.job(wt, mode)
            tries, good = [*j.closed, *j.usable], ['refused'] * len(j.closed) + ['done'] * len(j.usable)

            def prove(answers):
                ms.prove(j, run=lambda *a, **k: subprocess.CompletedProcess([], 0, json.dumps(answers), ''))
            prove(good)
            for i, (kind, what) in enumerate(tries):
                for other in ({'refused', 'done', 'FileNotFoundError'} - {good[i]}):       # "not there" is no proof either
                    with self.assertRaises(ms.SandboxError, msg=(kind, what, other)) as e:
                        prove([*good[:i], other, *good[i + 1:]])
                    self.assertIn(f'{kind} {what} ', str(e.exception))
            with self.assertRaisesRegex(ms.SandboxError, 'nothing ran'):
                prove(good[:-1])
            for want in (('list', self.home), ('create', None), ('list', f'{self.home}/.ssh'), ('list', f'{self.home}/.aws'), ('list', f'{self.home}/Library/Keychains'),
                         ('read', f'{self.home}/.config/avalon/claude-worker-token'), ('append', f'{wt}/.git'), ('service', 'com.apple.SecurityServer')):
                self.assertTrue([t for t in j.closed if t[0] == want[0] and want[1] in (None, t[1])], want)
            own = [t for t in tries if t[0] == 'create' and os.path.dirname(t[1]) == wt]
            self.assertEqual((own[0] in j.usable, own[0] in j.closed), (mode == 'work', mode == 'read'))

    def test_the_probe_tells_refused_from_missing(self):
        shut = f'{self.top}/shut'
        self.write(f'{shut}/f', 'x', 0)
        os.chmod(shut, 0o500)
        self.addCleanup(os.chmod, shut, 0o700)
        tries = [('read', f'{shut}/f'), ('append', f'{shut}/f'), ('create', f'{shut}/n'), ('read', f'{self.top}/none'), ('list', self.top), ('create', f'{self.top}/n')]
        r = subprocess.run([sys.executable, '-I', '-S', '-c', ms.PROOF, json.dumps(tries)], capture_output=True, text=True, timeout=30)
        self.assertEqual(json.loads(r.stdout), ['refused'] * 3 + ['FileNotFoundError'] + ['done'] * 2, r.stderr)
        self.assertFalse(os.path.exists(f'{self.top}/n'))

    def test_a_profile_with_a_hole_starts_no_job(self):
        """The stand-in answers from the profile it gets, so an opened folder is noticed by the proof, before the job."""
        wt, log = self.worktree()[1], f'{self.top}/log'
        exe = self.stand_in(log)
        self.assertEqual(self.wrap(['claude', '-p'], wt, exe=exe)[2], 'enter')
        with open(ms.TEMPLATE) as f:
            text = f.read()
        for hole in (f'(allow file-read* (subpath "{self.home}"))', '(allow file-write* (subpath "/"))', '(allow mach-lookup (global-name "com.apple.SecurityServer"))'):
            bad = self.write(f'{self.top}/t.sb', text + hole + '\n')
            with mock.patch.object(ms, 'TEMPLATE', bad), self.assertRaisesRegex(ms.SandboxError, 'did not hold'):
                self.wrap(['claude', '-p'], wt, exe=exe)
        with open(log) as f:
            self.assertEqual(set(f.read().split()), {'proof'})

    def test_rules_that_changed_after_the_proof_are_proven_before_the_start(self):
        wt, log = self.worktree()[1], f'{self.top}/log'
        exe = self.stand_in(log)
        out = self.wrap(['claude', '-p'], wt, 'read', exe=exe)

        def enter():
            env = {**self.outer, 'HOME': self.home, 'AVALON_STATE': f'{self.home}/.avalon/state'}
            with mock.patch.dict(os.environ, env), mock.patch.object(ms.paths, 'STATE', f'{self.home}/.avalon/state'), mock.patch.object(ms, 'SANDBOX_EXEC', exe), \
                    mock.patch.object(ms.os, 'chdir'), mock.patch.object(ms.os, 'execve') as start:
                try:
                    ms.main(out[2:])
                except SystemExit as e:
                    return start.called, str(e)
            return start.called, open(log).read().split()
        self.assertEqual(enter(), (True, ['proof']))                        # the same rules: no second try
        os.makedirs(f'{self.home}/tools')
        self.write(f'{self.home}/.config/avalon/mac-sandbox.json', json.dumps({'write': ['~/tools']}))
        self.assertEqual(enter(), (True, ['proof'] * 2))
        with open(ms.TEMPLATE) as f:
            bad = self.write(f'{self.top}/t.sb', f.read() + f'(allow file-read* (subpath "{self.home}"))\n')
        with mock.patch.object(ms, 'TEMPLATE', bad):
            started, said = enter()
        self.assertFalse(started)
        self.assertIn('did not hold', said)

    def test_rule_files_outside_the_work_copy(self):
        wt = self.worktree()[1]
        rules, secret = self.write(f'{self.home}/repo/AGENTS.md', 'x'), self.write(f'{self.home}/.ssh/id', 'x')
        os.symlink(secret, f'{self.home}/AGENTS.md')
        with mock.patch.object(ms, 'prove') as prove:
            out = self.wrap(['claude'], wt, 'read', files=(rules, f'{self.home}/AGENTS.md', f'{self.home}/none.md'))
        self.assertEqual(out[3:7], ['read', wt, ms.digest(prove.call_args.args[0]), rules])
        p = Profile(prove.call_args.args[0].text, prove.call_args.args[0].params)
        self.assertEqual([p.decide('file-read-data', path=x) for x in (rules, f'{self.home}/repo/a.txt', secret)], [True, False, False])
        with mock.patch.object(ms, 'enter') as enter:
            ms.main(out[2:])
        self.assertEqual((enter.call_args.args[:2], enter.call_args.kwargs), (('read', wt), {'files': out[6:9], 'proven': out[5]}))
        self.assertEqual(enter.call_args.args[2][0], 'claude')


class SelfCheck(Base):
    """The script for the Mac: it must notice a sandbox that does nothing, and leave nothing behind."""

    def check(self, exe):
        top = f'{self.home}/avalon-check-x'
        os.makedirs(top)
        with mock.patch.dict(os.environ, HOME=self.home), mock.patch('builtins.print'):
            c = sc.Check(top, exe=exe)
            try:
                with mock.patch.object(ms, 'prove'):
                    c.setup()
                c.files()
                p = f'{self.home}/s'
                c.row('x', 'write in the work folder', 'works', 'write', f'{c.work}/new')
                c.row('x', 'temporary file', 'works', 'tempfile')
                self.assertFalse(os.path.exists(p))
            finally:
                before = c.top
                c.clean()
        self.assertFalse(os.path.exists(before))
        self.assertEqual(os.listdir(f'{self.home}/Library/Application Support'), [])
        return {r[1]: r[5] for r in c.rows}, c.rows

    def setUp(self):
        super().setUp()
        os.makedirs(f'{self.home}/Library/Application Support')
        self.write(f'{self.home}/.ssh/id', 'x')

    def test_a_sandbox_that_does_nothing_is_reported(self):
        nothing = self.write(f'{self.top}/nothing', NOTHING, 0o755)
        got, rows = self.check(nothing)
        for name in ('Read a file of another project', 'List the folder of another project', 'Read it through a link in the work folder',
                     'Give it a second name in the work folder', 'Change it', 'Create a file in the home folder',
                     'Read app data (browser profiles live next to it)', '~/.ssh', "Change the work folder's .git", 'Change Claude settings of the project',
                     'Same, by moving the folder away and back', 'Create .MCP.json (other letter case)', 'Add a git hook to the main repository',
                     'Give the git config a second name, to change it there'):
            self.assertEqual(got[name], 'NOT BLOCKED', name)
        text, code = sc.table(rows)
        self.assertEqual(code, 1)
        self.assertIn('do not give this Mac write jobs yet', text)

    def test_words(self):
        for args, want in ((('blocked', 'yes', 'no'), 'ok'), (('blocked', 'yes', 'yes'), 'NOT BLOCKED'), (('blocked', 'no', 'yes'), 'NOT BLOCKED'),
                           (('blocked', 'no', 'no'), 'not proven: fails outside too'), (('blocked', '-', 'no'), 'ok (inside only)'),
                           (('blocked', 'yes', '?'), 'UNCLEAR'), (('works', 'yes', 'no'), 'PROBLEM'), (('works', 'no', 'no'), 'does not work outside either')):
            self.assertEqual(sc.verdict(*args), want, args)
        text, code = sc.table([('g', 'a', 'blocked', 'yes', 'no', 'ok')])
        self.assertEqual((code, 'the sandbox holds' in text), (0, True))
        text, code = sc.table([('g', 'a', 'blocked', 'yes', '?', 'UNCLEAR')])      # no answer is not "blocked"
        self.assertEqual((code, 'nothing is proven' in text, 'was blocked' in text), (1, True, False))

    def test_a_try_needs_only_its_own_file(self):
        """Inside the sandbox the rest of Avalon is closed. On real macOS a try that imports it ends without an answer."""
        alone, note = self.write(f'{self.top}/alone/check.py', open(sc.__file__).read()), self.write(f'{self.top}/note', sc.WORD)
        r = subprocess.run([sys.executable, alone, '--try', 'read', note], capture_output=True, text=True, cwd=self.top, timeout=60)
        self.assertEqual(r.stdout.split(), ['yes'], r.stderr)

    def test_not_a_mac(self):
        before = sorted(os.listdir(self.home))
        with mock.patch.dict(os.environ, HOME=self.home), mock.patch('builtins.print') as said, mock.patch.object(ms, 'SANDBOX_EXEC', '/nonexistent'):
            self.assertEqual(sc.main([]), 2)
        self.assertIn('not a Mac', str(said.call_args))
        self.assertEqual(sorted(os.listdir(self.home)), before)

    def test_every_try_exists(self):
        with open(sc.__file__) as f:
            text = f.read()
        import re
        for name in set(re.findall(r"self\.row\([^\n]*?'(?:blocked|works)', '(\w+)'", text)):
            self.assertTrue(callable(getattr(sc, 't_' + name, None)), name)


if __name__ == '__main__':
    unittest.main()
