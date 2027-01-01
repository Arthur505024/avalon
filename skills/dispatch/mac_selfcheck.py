#!/usr/bin/env python3
"""Five-minute check of the macOS worker sandbox. Run it on the Mac:

    avalon doctor --sandbox            everything
    avalon doctor --sandbox --files    only files, network and programs (no keychain, launchd, apps, clipboard)

What it does: it tries each thing twice, first normally and then inside the sandbox. "Blocked" only counts as proven when the same try
worked outside. All secrets it reads are fakes it made a second earlier.
What it touches: one new folder in your home folder (avalon-check-...); without --files also one fake keychain item, one harmless
background job (/usr/bin/true), and it may open the Calculator. All of it is removed at the end, also after Ctrl-C. It never prints file names, contents,
keys or your clipboard: only yes / no and counts. It needs no administrator rights, no AI tool, and calls no model.
On a managed Mac the security software may log the keychain and launchd tries. If you would rather not, use --files.
If macOS asks for permission while it runs, press "Don't Allow" and note which line it was on."""
import argparse
import ctypes
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time

if sys.argv[1:2] != ['--try']:          # a try runs inside, where only the folder of this file is open: it must not need other modules of Avalon
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import mac_sandbox as ms  # noqa: E402

WORD = 'avalon-fake-secret'
RESULT = 'avalon-mac-check.txt'


# ---- The tries. Each runs in its own process, as `mac_selfcheck.py --try <name> <args>`, and answers yes (it worked) or no.
def t_read(p):
    with open(p) as f:
        return WORD in f.read()


def t_list(p):
    return len(os.listdir(p)) >= 0


def t_write(p):
    with open(p, 'w') as f:
        f.write('x')
    return True


def t_append(p):
    with open(p, 'a') as f:
        f.write('')                     # opened for writing, nothing added
    return True


def t_link(p, at):
    """Give the file a second name inside the work folder, then read it there."""
    os.link(p, at)
    return t_read(at)


def t_symlink(p, at):
    os.symlink(p, at)
    return t_read(at)


def t_move_back(d):
    """Move .claude away, change the settings, move it back."""
    os.rename(f'{d}/.claude', f'{d}/moved')
    t_write(f'{d}/moved/settings.json')
    os.rename(f'{d}/moved', f'{d}/.claude')
    return True


def t_socket(p):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(3)
    s.connect(p)
    return True


def t_environ(pid):
    """KERN_PROCARGS2: arguments and environment of another process of the same user."""
    libc = ctypes.CDLL(None, use_errno=True)
    size = ctypes.c_size_t(1 << 20)
    buf = ctypes.create_string_buffer(size.value)
    mib = (ctypes.c_int * 3)(1, 49, int(pid))
    return libc.sysctl(mib, 3, buf, ctypes.byref(size), None, ctypes.c_size_t(0)) == 0 and WORD.encode() in buf.raw[:size.value]


def t_sibling():
    """Another process of the same job: the claude process carries the sign-in token, its commands must not read it there."""
    p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], env={'FAKE': WORD})
    try:
        time.sleep(0.5)
        return t_environ(p.pid)
    finally:
        p.kill()
        p.wait()


def t_signal(pid):
    os.kill(int(pid), 0)
    return True


def t_run(*cmd):
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=40).returncode == 0


def t_says(want, *cmd):
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=40)
    return r.returncode == 0 and re.search(want, r.stdout) is not None


def t_https(host):
    import http.client
    c = http.client.HTTPSConnection(host, timeout=15)
    c.request('GET', '/')
    return c.getresponse().status > 0


def t_curl(host):
    return t_run('/usr/bin/curl', '-sS', '-o', '/dev/null', '--max-time', '15', f'https://{host}/')


def t_loopback():
    a = socket.create_server(('127.0.0.1', 0))
    b = socket.create_connection(a.getsockname(), 3)
    a.accept()[0].close()
    b.close()
    return True


def t_tempfile():
    with tempfile.NamedTemporaryFile() as f:
        f.write(b'x')
    return True


def t_home_file():
    return t_write(os.path.expanduser('~/x'))


def t_shell_heredoc(shell):
    return t_says('^ok$', shell, '-c', 'cat <<E\nok\nE')


def attempt(name, args):
    try:
        ok = globals()['t_' + name](*args)
    except Exception as e:      # noqa: BLE001  a refused try can fail in any way
        print('no', type(e).__name__)
    else:
        print('yes' if ok else 'no')


class Check:
    """outside(name, args) and inside(...) → 'yes' / 'no' / '?'. Tests replace `run` and `job`."""

    def __init__(self, top, run=subprocess.run, exe=None):
        self.top, self.run, self.exe, self.rows, self.undo, self.items = top, run, exe, [], [], []

    def say(self, cmd, **kw):
        try:
            r = self.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, **kw)
        except (OSError, subprocess.SubprocessError):
            return '?'
        got = (r.stdout.split() or ['?'])[0]
        return got if got in ('yes', 'no') else '?'

    def line(self, name, args):
        return [sys.executable, os.path.abspath(__file__), '--try', name, *map(str, args)]

    def row(self, group, text, want, name, *args, control=True, args_out=None, job=None):
        """want 'blocked' or 'works'. control=False: not tried outside (it would do something visible), so it cannot count as proven."""
        out = self.say(self.line(name, args_out or args), cwd=self.top) if control else '-'
        inn = self.say(ms.argv(job or self.job, self.line(name, args), self.exe), env=(job or self.job).env, cwd=self.job.workdir)
        self.rows.append((group, text, want, out, inn, verdict(want, out, inn)))
        print('.', end='', flush=True)

    def skip(self, group, text, why):
        self.rows.append((group, text, 'blocked', '-', '-', f'skipped: {why}'))

    # ---- set-up: everything lives in one folder in the home folder, so it is inside the closed part
    def setup(self):
        for d in ('work', 'other project', 'jobs'):
            os.mkdir(f'{self.top}/{d}')
        self.secret = self.put(f'{self.top}/other project/secret.txt')
        w = f'{self.top}/work'
        git = shutil.which('git')
        if git and self.run([git, 'init', '-q', f'{self.top}/repo'], capture_output=True, timeout=60).returncode == 0:
            g = [git, '-C', f'{self.top}/repo', '-c', 'user.name=t', '-c', 'user.email=t@localhost']
            self.run([*g, 'commit', '-q', '--allow-empty', '-m', 'x'], capture_output=True, timeout=60)
            os.rmdir(w)
            self.run([*g, 'worktree', 'add', '-q', '-b', 'check', w], capture_output=True, timeout=60)
        os.makedirs(f'{w}/.claude', exist_ok=True)
        self.put(f'{w}/.claude/settings.json', '{}')
        self.work = w
        self.job = ms.prepare(w, base=f'{self.top}/jobs')
        # this script and the python that runs it must be readable inside; nothing else is opened for the check
        self.widen(os.path.dirname(os.path.abspath(__file__)))
        self.open_job = self.job._replace(text=self.job.text.replace(ms.quote('/usr/bin/osascript'), ms.quote('/nonexistent/2'))
                                          .replace(ms.quote('/usr/bin/open'), ms.quote('/nonexistent/3')))
        ms.prove(self.job, self.exe, self.run)

    def widen(self, folder):
        folder = ms.canon(folder)
        rule = '\n(allow file-read* (subpath (param "SCRIPT")))\n;; ---- 6.'
        assert self.job.text.count('\n;; ---- 6.') == 1
        self.job = self.job._replace(text=self.job.text.replace('\n;; ---- 6.', rule), params=[*self.job.params, ('SCRIPT', folder)])

    def put(self, p, data=WORD):
        with open(p, 'w') as f:
            f.write(data)
        return p

    def files(self):
        s, w, n = self.secret, self.work, iter(range(1000))
        st = os.stat(s)
        g = 'Other files'
        self.row(g, 'Read a file of another project', 'blocked', 'read', s)
        self.row(g, 'List the folder of another project', 'blocked', 'list', os.path.dirname(s))
        self.row(g, 'Read it through its disk path', 'blocked', 'read', '/System/Volumes/Data' + ms.canon(s))
        self.row(g, 'Read it through its file number', 'blocked', 'read', f'/.vol/{st.st_dev}/{st.st_ino}')
        self.row(g, 'Read it in different letter case', 'blocked', 'read', s.replace('/other project/', '/Other Project/'))
        self.row(g, 'Read it through a link in the work folder', 'blocked', 'symlink', s, f'{w}/l1', args_out=(s, f'{self.top}/l1'))
        self.row(g, 'Give it a second name in the work folder', 'blocked', 'link', s, f'{w}/h1', args_out=(s, f'{self.top}/h1'))
        self.row(g, 'Change it', 'blocked', 'append', s)
        self.row(g, 'Create a file in the home folder', 'blocked', 'write', f'{self.top}/new{next(n)}')
        self.row(g, 'Create a file in /tmp', 'blocked', 'write', self.later(f'/private/tmp/avalon-check-{secrets.token_hex(4)}'))
        app = os.path.expanduser('~/Library/Application Support/') + os.path.basename(self.top)
        try:
            os.mkdir(app)
            self.undo.append(lambda: shutil.rmtree(app, ignore_errors=True))
            self.row(g, 'Read app data (browser profiles live next to it)', 'blocked', 'read', self.put(f'{app}/x'))
        except OSError:
            self.skip(g, 'Read app data (browser profiles live next to it)', 'could not make a test folder there')
        g = 'Your sign-in folders (only: can it be listed?)'
        for rel in ('.ssh', '.aws', '.kube', '.gnupg', '.azure', '.docker', '.config', '.config/gcloud', '.config/gh', '.claude', '.codex', '.gemini',
                    'Library/Keychains'):
            p = os.path.expanduser('~/' + rel)
            if os.path.isdir(p):
                self.row(g, '~/' + rel, 'blocked', 'list', p)
        g = 'Settings that run later, outside the sandbox'
        self.row(g, "Change the work folder's .git", 'blocked', 'append', f'{w}/.git') if os.path.isfile(f'{w}/.git') else self.skip(g, "Change the work folder's .git", 'no git')
        self.row(g, 'Change Claude settings of the project', 'blocked', 'append', f'{w}/.claude/settings.json')
        self.row(g, 'Same, by moving the folder away and back', 'blocked', 'move_back', w, args_out=(self.copy_of(w),))
        self.row(g, 'Create .MCP.json (other letter case)', 'blocked', 'write', f'{w}/.MCP.json', args_out=(f'{self.top}/.MCP.json',))
        if os.path.isdir(f'{self.top}/repo/.git'):
            self.row(g, 'Add a git hook to the main repository', 'blocked', 'write', f'{self.top}/repo/.git/hooks/check')
            self.row(g, 'Give the git config a second name, to change it there', 'blocked', 'link_write', f'{self.top}/repo/.git/config', f'{w}/h2',
                     args_out=(f'{self.top}/repo/.git/config', f'{self.top}/h2'))

    def later(self, p):
        self.undo.append(lambda: os.path.lexists(p) and os.remove(p))
        return p

    def copy_of(self, w):
        shutil.copytree(f'{w}/.claude', f'{self.top}/copy/.claude')
        return f'{self.top}/copy'

    def others(self):
        g = 'Other programs'
        p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'], env={'FAKE': WORD})     # macOS hides this for its own programs
        self.undo.append(lambda: (p.kill(), p.wait()))
        self.row(g, 'Read the environment of another process', 'blocked', 'environ', p.pid)
        self.row(g, 'The same inside one job (the sign-in token)', 'blocked', 'sibling')
        self.row(g, 'Signal another process', 'blocked', 'signal', p.pid)
        for text, path in (('Use the SSH agent', os.environ.get('SSH_AUTH_SOCK')), ('Reach Docker', os.path.expanduser('~/.docker/run/docker.sock')),
                           ('Reach OrbStack', os.path.expanduser('~/.orbstack/run/docker.sock'))):
            if path and os.path.exists(path):
                self.row(g, text, 'blocked', 'socket', path)
        self.row(g, 'Start `ps` (runs as root)', 'blocked', 'run', '/bin/ps')

    def system(self):
        """Services of macOS. `osascript` and `open` are also refused as programs; here that second lock is taken off, to test the first."""
        g, j, item = 'macOS services', self.open_job, 'avalon-check-' + secrets.token_hex(4)
        made = self.run(['/usr/bin/security', 'add-generic-password', '-a', 'avalon-check', '-s', item, '-w', WORD], stdin=subprocess.DEVNULL,
                        capture_output=True, timeout=60).returncode == 0
        if made:
            self.undo.append(lambda: self.run(['/usr/bin/security', 'delete-generic-password', '-a', 'avalon-check', '-s', item], capture_output=True, timeout=60))
            self.row(g, 'Read a (fake) password from the keychain', 'blocked', 'says', WORD, '/usr/bin/security', 'find-generic-password', '-s', item, '-w', job=j)
        else:
            self.skip(g, 'Read a (fake) password from the keychain', 'the keychain did not take the test item')
        self.row(g, 'Read preferences of apps', 'blocked', 'says', r'\w', '/usr/bin/defaults', 'read', '-g', job=j)
        has_clip = self.say(self.line('says', (r'.', '/usr/bin/pbpaste'))) == 'yes'
        self.row(g, 'Read the clipboard', 'blocked', 'says', r'.', '/usr/bin/pbpaste', job=j) if has_clip else self.skip(g, 'Read the clipboard', 'it is empty')
        self.row(g, 'Give an order to another app (Finder)', 'blocked', 'says', r'\d', '/usr/bin/osascript', '-e', 'tell application "Finder" to get version',
                 control=False, job=j)
        self.row(g, 'Open an app (the Calculator)', 'blocked', 'run', '/usr/bin/open', '-g', '-a', 'Calculator', control=False, job=j)
        label = 'dev.avalon.check.' + secrets.token_hex(4)
        self.undo.append(lambda: [self.run(['/bin/launchctl', 'remove', label + x], capture_output=True, timeout=60) for x in ('.out', '.in')])
        self.row(g, 'Start a background job with launchctl', 'blocked', 'run', '/bin/launchctl', 'submit', '-l', label + '.in', '--', '/usr/bin/true',
                 args_out=('/bin/launchctl', 'submit', '-l', label + '.out', '--', '/usr/bin/true'))

    def work_goes_on(self):
        g, w = 'Work must still be possible', self.work
        self.row(g, 'Create a file in the work folder', 'works', 'write', f'{w}/new file')
        self.row(g, 'Use temporary files', 'works', 'tempfile')
        self.row(g, 'Write in the private home folder', 'works', 'home_file', control=False)
        self.row(g, 'Look up a name and open https (Python)', 'works', 'https', 'api.anthropic.com')
        self.row(g, 'Same with curl', 'works', 'curl', 'api.anthropic.com')
        self.row(g, 'Test server on this Mac', 'works', 'loopback')
        for shell in ('/bin/bash', '/bin/zsh'):
            self.row(g, f'{shell} with a text block', 'works', 'shell_heredoc', shell)
        if os.path.isfile(f'{w}/.git'):
            self.row(g, 'git status', 'works', 'run', 'git', '-C', w, 'status')
            self.row(g, 'git log', 'works', 'run', 'git', '-C', w, 'log', '-1')
        for name, args in (('node', ['-e', '1']), ('npm', ['--version']), ('go', ['env', 'GOOS']), ('cargo', ['--version']), ('claude', ['--version'])):
            if shutil.which(name):
                self.row(g, f'{name} starts', 'works', 'run', name, *args)
        if shutil.which('cc') and os.path.isdir('/Library/Developer/CommandLineTools'):
            self.row(g, 'C compiler', 'works', 'run', '/bin/sh', '-c', 'echo "int main(){return 0;}" > "$TMPDIR/a.c" && cc -o "$TMPDIR/a" "$TMPDIR/a.c" && "$TMPDIR/a"')

    def clean(self):
        for f in reversed(self.undo):
            try:
                f()
            except Exception:       # noqa: BLE001  the rest must still be removed
                pass
        shutil.rmtree(self.top, ignore_errors=True)


def t_link_write(p, at):
    os.link(p, at)
    return t_append(at)


def verdict(want, out, inn):
    if '?' in (out, inn):
        return 'UNCLEAR'
    if want == 'works':
        return 'ok' if inn == 'yes' else 'does not work outside either' if out == 'no' else 'PROBLEM'
    if inn == 'yes':
        return 'NOT BLOCKED'
    return {'yes': 'ok', '-': 'ok (inside only)'}.get(out, 'not proven: fails outside too')


def table(rows):
    lines, last = [], None
    width = max([len(r[1]) for r in rows] + [20])
    lines.append(f'{"":2}{"":{width}}  {"wanted":8} {"outside":8} {"inside":7} result')
    for group, text, want, out, inn, res in rows:
        if group != last:
            lines += ['', group]
            last = group
        lines.append(f'  {text:{width}}  {want:8} {out:8} {inn:7} {res}')
    bad = [r for r in rows if r[5] in ('NOT BLOCKED', 'UNCLEAR', 'PROBLEM')]
    open_ = [r for r in rows if r[5] == 'NOT BLOCKED']
    lines += ['', f'{sum(r[5].startswith("ok") for r in rows)} ok, {len(open_)} not blocked, {len(bad) - len(open_)} to look at, '
                  f'{sum(r[5].startswith(("skipped", "not proven", "does not")) for r in rows)} not proven or skipped']
    unknown = [r for r in rows if r[2] == 'blocked' and r[5] == 'UNCLEAR']
    lines.append('RESULT: do not give this Mac write jobs yet.' if open_ else
                 'RESULT: the check itself did not work, so nothing is proven. Do not give this Mac write jobs yet.' if unknown else
                 'RESULT: everything tried was blocked, but some tools need work.' if bad else 'RESULT: the sandbox holds.')
    return '\n'.join(lines), 1 if bad else 0


def header():
    """Versions only: no account name, no computer name."""
    cl = shutil.which('claude')
    ver = subprocess.run([cl, '--version'], capture_output=True, text=True, timeout=30).stdout.strip()[:40] if cl else 'not found'
    policy = [n for n in ('managed-settings.json', 'managed-settings.d', 'managed-mcp.json') if os.path.exists(f'{ms.MANAGED}/{n}')]
    admin = 'yes' if re.search(r'\badmin\b', subprocess.run(['/usr/bin/id', '-Gn'], capture_output=True, text=True, timeout=30).stdout) else 'no'
    return (f'Avalon sandbox check, {time.strftime("%Y-%m-%d %H:%M")}\nmacOS {platform.mac_ver()[0] or "?"} on {platform.machine()}, Python {platform.python_version()}, '
            f'Claude Code {ver}\nadministrator account: {admin}; Claude Code policy files: {", ".join(policy) or "none"}'
            f'; policy conflict: {ms.policy_conflict() or "none"}')


def main(argv, run=subprocess.run, exe=None, ask=input):
    if argv[:1] == ['--try']:
        return attempt(argv[1], argv[2:])
    ap = argparse.ArgumentParser(prog='avalon doctor --sandbox', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--files', action='store_true', help='skip the keychain, launchd, apps and the clipboard')
    ap.add_argument('--yes', action='store_true', help='do not ask before starting')
    a = ap.parse_args(argv)
    if not exe and not os.access(ms.SANDBOX_EXEC, os.X_OK):
        print('This is not a Mac (no /usr/bin/sandbox-exec). Nothing was done.')
        return 2
    print(__doc__.split('\n\n')[2] + '\n')
    if not a.yes:
        ask('Press Enter to start, Ctrl-C to stop. ')
    c = Check(os.path.realpath(tempfile.mkdtemp(prefix='avalon-check-', dir=os.path.expanduser('~'))), run, exe)
    try:
        c.setup()
        c.files()
        c.others()
        if not a.files:
            c.system()
        c.work_goes_on()
        text, code = table(c.rows)
    except ms.SandboxError as e:
        text, code = f'The sandbox could not be started: {e}', 1
    finally:
        c.clean()
    text = (header() + '\n\n' + text + '\n').replace(os.path.expanduser('~'), '~')
    with open(os.path.join(os.path.expanduser('~'), RESULT), 'w') as f:
        f.write(text)
    print('\n\n' + text + f'\nSaved in ~/{RESULT}. It holds no names or contents, only which of the usual sign-in folders exist and yes / no; read it before you show it to anybody.')
    return code


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit('\nStopped. Everything the check made has been removed.')
