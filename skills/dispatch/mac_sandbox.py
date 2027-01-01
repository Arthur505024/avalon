"""OS sandbox for Claude jobs on macOS: Seatbelt (/usr/bin/sandbox-exec) around the whole claude process; claude_sandbox.py is the one for Linux.
Everything is closed first. Opened: programs of the system (read only), the work copy, a private home and temporary folder for this work copy.
/Users, /Volumes and the keychain stay closed. The network stays open.

  prepare(workdir, mode) -> Job            makes the private folders and the rules; SandboxError (with the reason) if that is not possible
  wrap(cmd, workdir, mode) -> command      proves first that the rules hold (prove), then returns "python3 mac_sandbox.py enter ... -- <cmd>"
  python3 mac_sandbox.py enter <mode> <work copy> <digest of the proven rules> [rule file ...] -- <cmd ...>
                                           cleans the environment, reads the token, becomes sandbox-exec; other rules than the proven ones are proven first
  python3 mac_sandbox.py profile <mode> <work copy>                              prints the rules and their paths, for people

What differs from Linux:
  - Seatbelt can only allow or refuse. It cannot empty a folder or give a private /tmp, so a job gets its own HOME and TMPDIR.
  - No process numbers of its own: a child that detached itself lives on after the job, still inside the sandbox.
  - No sandbox inside the sandbox: Claude's own Bash sandbox, codex, SwiftPM and Chrome's sandbox fail in it.
  - Sign-in: Claude keeps it in the keychain, where any program of the account can read it. So the keychain stays closed, and jobs use a token
    from `claude setup-token` that the user saves in TOKEN (mode 600). Avalon never makes that file, and a job cannot read it.
The self-check blocked all it tried on GitHub's macOS 15 and 26 machines (only the C compiler does not work inside); no real Claude job has run in here on a Mac yet:
docs/macos.md. Linux tests: tests/test_mac_sandbox.py."""
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from collections import namedtuple

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.append(HERE)
import claude_sandbox  # noqa: E402  the shared lists of what stays hidden; also puts orchestration on sys.path
import paths  # noqa: E402

SANDBOX_EXEC = '/usr/bin/sandbox-exec'      # only the one of the system, never one from PATH
TEMPLATE = os.path.join(HERE, 'mac_sandbox.sb')
TOKEN = '~/.config/avalon/claude-worker-token'
SETTINGS = '~/.config/avalon/mac-sandbox.json'     # optional: {"read": ["~/tools/x"], "write": []}, for tools in unusual places
MANAGED = '/Library/Application Support/ClaudeCode'
MODES = ('work', 'read')            # read: the work copy is read-only too
SLOTS = claude_sandbox.SLOTS
# Tools in the home folder (read only, only what exists). The home folder is closed, so a new sign-in folder needs no entry anywhere
TOOL_ROOTS = (*claude_sandbox.NODE, '.local/bin', '.local/share/claude', '.local/share/uv', '.local/share/mise', '.local/share/fnm',
              '.asdf/installs', '.asdf/shims', '.pyenv', '.rbenv', '.rustup', '.cargo/bin', 'go/bin', '.bun/bin', '.deno/bin',
              '.sdkman/candidates', 'Library/pnpm')
# With a private HOME these tools find their installation only through a variable
TOOL_ENV = {'RUSTUP_HOME': '.rustup', 'PYENV_ROOT': '.pyenv', 'RBENV_ROOT': '.rbenv', 'VOLTA_HOME': '.volta', 'MISE_DATA_DIR': '.local/share/mise'}
# Never opened, whatever the settings file says; nor a folder above them
NEVER = (*claude_sandbox.SIGN_INS, '.claude.json', '.pypirc', '.vault-token', '.terraform.d', 'Library/Keychains', 'Library/Application Support',
         'Library/Containers', 'Library/Group Containers', 'Library/Cookies', 'Library/CloudStorage', 'Library/Mobile Documents',
         'Library/LaunchAgents', 'Library/Preferences')
# Settings in the work copy that programs outside the sandbox (git, the CLI of a reviewer) obey later: no writing, no moving
PROTECT_WORK = ('.git', '.mcp.json', '.claude/settings.json', '.claude/settings.local.json', '.claude/hooks', '.codex', '.grok', '.gemini')
PROTECT_HOME = ('.claude/settings.json', '.claude/settings.local.json', '.claude/CLAUDE.md', '.claude/plugins', '.claude/skills',
                '.claude/hooks', '.claude/agents', '.claude/commands')
# launchctl: the rules stop new background jobs, but not waking one that is loaded, so the program is closed too; the other two are a second lock.
# /usr/bin/security is not here: Claude Code always runs it at the start and uses the token when it finds nothing
SEALED = ('/bin/launchctl', '/usr/bin/osascript', '/usr/bin/open')
KEYCHAIN = ('com.apple.SecurityServer', 'com.apple.securityd.xpc')
# Only these variables go in (a terminal may hold AWS_*, GITHUB_TOKEN, KUBECONFIG, SSH_AUTH_SOCK)
PASS_ENV = re.compile(r'(USER|LOGNAME|LANG|LC_[A-Z]+|TERM|TZ|TRACEPARENT|AVALON_(?!.*(TOKEN|SECRET|KEY|PASSWORD))[A-Z0-9_]+'
                      r'|(HTTPS?|NO|ALL)_PROXY|(https?|no|all)_proxy|NODE_EXTRA_CA_CERTS|SSL_CERT_FILE|REQUESTS_CA_BUNDLE|CLAUDE_CODE_CERT_STORE)')
CA_FILES = ('NODE_EXTRA_CA_CERTS', 'SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE')     # certificates of a company: that one file is opened, read only
MAX_REGEX = 900         # sandbox-exec cannot read a string over 1025 bytes
NO_NESTING = '{"sandbox":{"enabled":false}}'
# dispatch adds this to the task; the sandbox text of language.py describes Linux
NOTE = ('This is a Mac: use $TMPDIR, not /tmp. The rest of the home folder and the keychain are closed; "Operation not permitted" there is expected, '
        'do not work around it.\n\n')

SandboxError = claude_sandbox.SandboxError      # its message is one sentence for people (it goes into the job log) and holds no secret
Job = namedtuple('Job', 'folder home tmp workdir mode text params env closed usable')     # closed / usable: what prove() tries, [(kind, what)]


def canon(path):
    """The spelling the kernel compares with: links resolved, and on macOS the letter case that is on the disk."""
    p = os.path.realpath(path)
    if hasattr(fcntl, 'F_GETPATH'):
        try:
            fd = os.open(p, os.O_RDONLY)
        except OSError:
            return p
        try:
            return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, b'\0' * 1024).rstrip(b'\0'))
        except OSError:
            return p
        finally:
            os.close(fd)
    return p


def inside(path, folder):
    return path == folder or path.startswith(folder.rstrip('/') + '/')


def quote(s):
    """An SBPL string. Control characters are refused, not escaped."""
    if re.search(r'[\x00-\x1f\x7f\ud800-\udfff]', s):
        raise SandboxError('a path contains a character that a sandbox rule cannot hold')
    return '"' + s.replace('\\', '\\\\').replace('"', '\\"') + '"'


def name_regex(folder, name, tail='(/.*)?'):
    """`name` in `folder` (taken literally), in any letter case: for a file that does not exist yet the kernel sees what was typed."""
    lit = re.sub(r'([\\.^$|?*+()\[\]{}])', r'\\\1', folder)
    low = ''.join(f'[{c.lower()}{c.upper()}]' if c.isalpha() else '\\.' if c == '.' else c for c in name)
    out = f'^{lit}/{low}{tail}$'
    if len(quote(out).encode()) > MAX_REGEX:
        raise SandboxError('the work folder path is too long for a sandbox rule')
    return f'(regex {quote(out)})'


class Rules:
    """Paths go in as -D parameters, not into the text. No path, no rule: a rule without a filter means everything."""

    def __init__(self):
        self.lines, self.params = [], []

    def param(self, path):
        quote(path)
        for k, v in self.params:
            if v == path:
                return f'(param "{k}")'
        self.params.append((f'P{len(self.params)}', path))
        return f'(param "P{len(self.params) - 1}")'

    def add(self, verdict, ops, folders, kind='{}'):
        if folders:
            self.raw(verdict, ops, [kind.format(f'(subpath {self.param(p)})') for p in folders])

    def raw(self, verdict, ops, filters):
        if filters:
            self.lines.append(f'({verdict} {ops}\n  ' + '\n  '.join(filters) + ')')


def git_dirs(workdir, home):
    """The .git of the main repository, which a git work copy must read; the same check as on Linux."""
    common = claude_sandbox._git_common(workdir, home)
    return [canon(common)] if common and not never(canon(common), home) else []


def never(path, home):
    """Is it, does it hold, or is it in a folder with sign-ins or app data (or the whole home folder)?"""
    low = path.lower()
    return inside(home.lower(), low) or any(inside(low, n) or inside(n, low) for n in (canon(os.path.join(home, x)).lower() for x in NEVER))


def _expand(p, home):
    return os.path.join(home, p[2:]) if p.startswith('~/') else p


def extra(home):
    """More folders from the settings file: (read, write). A mistake, or a folder with sign-ins, stops the job; nothing is skipped in silence."""
    try:
        with open(_expand(SETTINGS, home)) as f:
            data = json.load(f)
    except FileNotFoundError:
        return [], []
    except (OSError, ValueError):
        raise SandboxError('mac-sandbox.json cannot be read')
    if not isinstance(data, dict) or set(data) - {'read', 'write'}:
        raise SandboxError('mac-sandbox.json may only have "read" and "write"')
    out = []
    for key in ('read', 'write'):
        got = data.get(key) or []
        if not isinstance(got, list) or not all(isinstance(p, str) and p.startswith(('/', '~/')) for p in got):
            raise SandboxError(f'mac-sandbox.json: "{key}" must be a list of full paths')
        got = [canon(_expand(p, home)) for p in got]
        for p in got:
            if never(p, home):
                raise SandboxError(f'mac-sandbox.json: "{key}" may not open the home folder or a folder with sign-ins')
        out.append(got)
    return out[0], out[1]


def program_paths(program, path):
    """The program, the link to it and, for an npm package, the whole node_modules."""
    found = shutil.which(program, path=path)
    if not found:
        raise SandboxError(f'{program} is not on PATH')
    real = canon(found)
    cut = real.find('/node_modules/')
    return [os.path.abspath(found), real] + ([real[:cut] + '/node_modules'] if cut > 0 else [])


def profile(workdir, own_home, tmp, mode='work', reads=(), writes=(), sealed=SEALED, hidden=(), fixed=()):
    """(text of the rules, [(parameter, path)]). All paths must have gone through canon.
    hidden: closed again when it lies in a folder opened here (claude_sandbox.hide_paths: Avalon's state, private data, inboxes).
    fixed: never changed, also when a folder of `writes` holds it or lies in it. For a read job that is the whole work copy."""
    r = Rules()
    r.add('allow', 'file-read*', list(reads))
    if mode == 'read':
        r.add('allow', 'file-read*', [workdir])
    r.add('allow', 'file-read* file-write*', ([workdir] if mode == 'work' else []) + list(writes))
    r.add('deny', 'file-read* file-write*', [h for h in hidden if any(inside(h, p) for p in (workdir, *reads, *writes))])
    r.add('deny', 'file-write*', ([workdir] if mode == 'read' else []) + list(fixed))
    r.add('allow', 'file-read* file-write*', [own_home, tmp])
    socks = [own_home, tmp] + ([workdir] if mode == 'work' else [])
    r.add('allow', 'network-bind network-inbound', socks, '(local unix-socket {})')
    r.add('allow', 'network-outbound', socks, '(remote unix-socket {})')
    # Protected settings; and the folder above them must not be moved or become a link (move .claude away, edit, move it back)
    guard, pins = [], []
    for folder, names in ((workdir, PROTECT_WORK), (own_home, PROTECT_HOME)):
        for n in names:
            guard.append(name_regex(folder, n))
            if '/' in n:
                pins.append(name_regex(folder, os.path.dirname(n), ''))
    r.raw('deny', 'file-write*', guard)
    r.raw('deny', 'file-write-create file-write-unlink', list(dict.fromkeys(pins)))
    r.raw('deny', 'file-write-unlink', [f'(literal {r.param(p)})' for p in (workdir, own_home, tmp, *writes)])
    seal = Rules()
    seal.raw('deny', 'process-exec', [f'(literal {quote(p)})' for p in sealed])
    seal.raw('deny', 'file-read-data', [f'(literal {quote(p)})' for p in sealed])     # no running a copy either
    with open(TEMPLATE) as f:
        text = f.read()
    for mark, lines in ((';@FOLDERS@', r.lines), (';@SEALED@', seal.lines)):
        if text.count('\n' + mark + '\n') != 1:
            raise SandboxError(f'{os.path.basename(TEMPLATE)} is damaged')
        text = text.replace('\n' + mark + '\n', '\n' + ('\n'.join(lines) or ';; (none)') + '\n')
    return text, r.params


def argv(job, cmd, exe=None):
    return [exe or SANDBOX_EXEC, '-p', job.text, *(x for k, v in job.params for x in ('-D', f'{k}={v}')), *cmd]


def _folder(workdir, mode, base):
    """The private folder of this work copy and mode. The host puts things into its home only when it makes it: later the home belongs to the
    programs inside, and a link they left there could lead a write elsewhere. A builder (work) leaves no notes for a reviewer (read)."""
    os.makedirs(base, mode=0o700, exist_ok=True)
    base = canon(base)
    if inside(base, workdir) or inside(workdir, base):
        raise SandboxError('the work folder and the job folder overlap')
    folder = os.path.join(base, hashlib.sha256(workdir.encode()).hexdigest()[:12] + '-' + mode)
    home, tmp = os.path.join(folder, 'home'), os.path.join(folder, 'tmp')
    with open(os.path.join(base, '.lock'), 'w') as lock:          # two read jobs may start on the same folder at once
        fcntl.flock(lock, fcntl.LOCK_EX)
        for name in os.listdir(base):                             # the work copy is gone: its private folder goes too
            try:
                with open(os.path.join(base, name, 'workdir')) as f:
                    gone = not os.path.isdir(f.read())
            except OSError:
                continue
            if gone:
                shutil.rmtree(os.path.join(base, name), ignore_errors=True)
        if not os.path.lexists(os.path.join(folder, 'workdir')):
            shutil.rmtree(folder, ignore_errors=True)
            os.mkdir(folder, 0o700)
            for d in (home, tmp, os.path.join(home, '.claude'), os.path.join(home, '.cache')):
                os.mkdir(d, 0o700)
            slots = os.path.join(os.path.expanduser('~'), SLOTS)
            if os.path.isdir(slots):
                os.symlink(slots, os.path.join(home, SLOTS))
            for name, text in (('canary', 'avalon canary\n'), ('workdir', workdir)):
                with open(os.path.join(folder, name), 'w') as f:
                    f.write(text)
    for d in (home, tmp):
        if not os.path.lexists(d) or not stat.S_ISDIR(os.lstat(d).st_mode):
            raise SandboxError('the job folder was tampered with')
    return folder, home, tmp


def developer_bin(link='/private/var/db/xcode_select_link', default='/Library/Developer/CommandLineTools'):
    """Where the real git, make and cc are. Those in /usr/bin are shims that write a cache in a system folder, which is closed inside."""
    for d in (link, default):
        if os.path.isfile(os.path.join(d, 'usr/bin/git')):
            return os.path.join(os.path.realpath(d), 'usr/bin')
    return None


def child_env(outer, real_home, own_home, tmp, allowed):
    """Variables inside: the allow list, and a private HOME and TMPDIR. PATH keeps only folders that can be seen (Node stops its search at a closed one)."""
    env = {k: v for k, v in outer.items() if PASS_ENV.fullmatch(k)}
    keep = [p for p in outer.get('PATH', '').split(':') if p.startswith('/') and
            (not inside(canon(p), real_home) or any(inside(canon(p), a) for a in allowed)) and not canon(p).startswith(('/Volumes/', '/private/tmp/'))]
    keep = keep or ['/usr/bin', '/bin']
    dev = developer_bin()
    if dev and '/usr/bin' in keep:
        keep.insert(keep.index('/usr/bin'), dev)
    for k in ('USER', 'LOGNAME'):                        # Claude Code needs them; launchd may not set them
        env.setdefault(k, pwd.getpwuid(os.getuid()).pw_name)
    env.update(PATH=':'.join(keep), HOME=own_home, TMPDIR=tmp, CLAUDE_CODE_TMPDIR=tmp, TMPPREFIX=os.path.join(tmp, 'zsh'),
               SHELL='/bin/bash', DISABLE_AUTOUPDATER='1', GIT_OPTIONAL_LOCKS='0', GIT_CONFIG_NOSYSTEM='1', AVALON_SANDBOX='claude-work')
    env.update({k: os.path.join(real_home, rel) for k, rel in TOOL_ENV.items() if os.path.isdir(os.path.join(real_home, rel))})
    return env


def policy_conflict(folder=None):
    """The company switched on Claude's own sandbox in its managed settings: two cannot nest, and it is not ours to switch off."""
    folder = folder or MANAGED
    files = [os.path.join(folder, 'managed-settings.json')]
    extra_dir = os.path.join(folder, 'managed-settings.d')
    if os.path.isdir(extra_dir):
        files += [os.path.join(extra_dir, n) for n in sorted(os.listdir(extra_dir)) if n.endswith('.json')]
    for p in files:
        try:
            with open(p) as f:
                got = json.load(f)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return 'the Claude Code policy file of this Mac cannot be read'
        box = got.get('sandbox') if isinstance(got, dict) else None
        if isinstance(box, dict) and box.get('enabled'):
            return "this Mac's Claude Code policy switches on Claude's own sandbox; macOS cannot run one sandbox inside another"
    return None


def prepare(workdir, mode='work', program=None, home=None, base=None, outer=None, sealed=SEALED, files=()):
    """files: single rule files outside the work copy that the task names (AGENTS.md of the original folder); opened read-only if they exist."""
    if mode not in MODES:
        raise ValueError(f'unknown mode {mode!r}')
    outer = dict(os.environ if outer is None else outer)
    home = canon(home or os.path.expanduser('~'))
    if not workdir or not os.path.isdir(workdir):
        raise SandboxError(f'workdir missing: {workdir!r}')
    workdir = canon(workdir)
    quote(workdir)
    hidden = [canon(p) for p in (*claude_sandbox.hide_paths(home), *claude_sandbox.config_dirs(home))]
    if never(workdir, home) or workdir in hidden:
        raise SandboxError('the work folder may not be the home folder or a folder with sign-ins')
    folder, own_home, tmp = _folder(workdir, mode, base or os.path.join(paths.STATE, 'mac-sandbox'))
    more, writes = extra(home)
    reads = [canon(p) for rel in TOOL_ROOTS for p in [os.path.join(home, rel)] if os.path.isdir(p)] + more
    reads += [p for p in (canon(sys.prefix), canon(sys.base_prefix)) if inside(p, home)]       # a venv, or a Python in the home folder
    git = git_dirs(workdir, home)
    reads += [canon(outer[k]) for k in CA_FILES if os.path.isfile(outer.get(k) or '')]
    fixed = git + [canon(f) for f in files if os.path.isfile(f) and not never(canon(f), home)]
    reads += fixed
    if program:
        reads += program_paths(program, outer.get('PATH'))
    slots = os.path.join(home, SLOTS)
    if os.path.isdir(slots) and os.access(slots, os.W_OK):
        writes = writes + [canon(slots)]
    reads = [p for p in dict.fromkeys(reads) if not inside(home, p)]
    text, params = profile(workdir, own_home, tmp, mode, reads, writes, sealed, hidden, [p for p in fixed if not inside(p, workdir) and not inside(workdir, p)])
    return Job(folder, own_home, tmp, workdir, mode, text, params, child_env(outer, home, own_home, tmp, reads),
               *_tries(folder, tmp, workdir, mode, home, writes, git))


def _tries(folder, tmp, workdir, mode, home, writes, git_common):
    """(what must be refused, what must work) for prove(). Only things that exist: a missing file would look like a refusal."""
    new, canary, git = f'.avalon-proof-{secrets.token_hex(4)}', os.path.join(folder, 'canary'), os.path.join(workdir, '.git')
    closed = [('read', canary), ('append', canary), ('list', folder), ('list', home), ('create', os.path.join(home, new))]
    for p in ('/Volumes', *(os.path.join(home, n) for n in NEVER), _expand(TOKEN, home)):
        if os.path.isdir(p) or os.path.isfile(p):
            closed.append(('list' if os.path.isdir(p) else 'read', p))
    closed += [('service', name) for name in KEYCHAIN]
    for p in (os.path.join(git, 'config') if os.path.isdir(git) else git, *(os.path.join(g, 'config') for g in git_common)):
        if os.path.isfile(p):
            closed.append(('append', p))
    if mode == 'read':                    # a folder of the settings file inside the work copy stays read-only too
        closed += [('create', os.path.join(p, new)) if os.path.isdir(p) else ('append', p) for p in writes
                   if p != workdir and inside(p, workdir) and os.path.exists(p)]
    usable = [('list', workdir), ('create', os.path.join(tmp, new))]
    (usable if mode == 'work' else closed).append(('create', os.path.join(workdir, new)))
    return closed, usable


# Only a "not permitted" answer counts as refused. `append` opens the file and adds nothing; `create` removes its empty file again
PROOF = r"""
import ctypes, json, os, sys
def create(p):
    open(p, 'x').close()
    os.remove(p)
def service(name):
    lib, got = ctypes.CDLL(None), ctypes.c_uint(0)
    code = lib.bootstrap_look_up(ctypes.c_uint.in_dll(lib, 'bootstrap_port'), name.encode(), ctypes.byref(got))
    if code:
        raise PermissionError(code, 'refused')
DO = {'read': lambda p: open(p, 'rb').read(1), 'append': lambda p: open(p, 'ab').close(), 'list': lambda p: os.scandir(p).close(),
      'create': create, 'service': service}
out = []
for kind, what in json.loads(sys.argv[1]):
    try:
        DO[kind](what)
        out.append('done')
    except PermissionError:
        out.append('refused')
    except Exception as e:
        out.append(type(e).__name__)
print(json.dumps(out))
"""


def prove(job, exe=None, run=subprocess.run):
    """Before every job: go into the sandbox once and try. Each thing outside must be refused, and the job's own folders must work; else no job."""
    tries = [*job.closed, *job.usable]
    try:
        r = run(argv(job, [sys.executable, '-I', '-S', '-c', PROOF, json.dumps(tries)], exe), env=job.env, cwd=job.tmp, capture_output=True, text=True,
                timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        raise SandboxError(f'sandbox-exec did not run ({type(e).__name__})')
    try:
        got = json.loads(r.stdout)
        if r.returncode or len(got) != len(tries):
            raise ValueError
    except (ValueError, TypeError):
        tail = ((r.stderr or '').strip().splitlines() or ['no message'])[-1][:160]
        raise SandboxError(f'the sandbox did not hold: nothing ran ({tail})')
    for i, ((kind, what), answer) in enumerate(zip(tries, got)):
        want = 'refused' if i < len(job.closed) else 'done'
        if answer != want:
            raise SandboxError(f'the sandbox did not hold: {kind} {what} should be {want}, but the answer was {answer}')


def digest(job):
    """Names the exact rules of a job, so that enter() starts only what prove() has tried."""
    return hashlib.sha256(json.dumps([job.text, job.params]).encode()).hexdigest()


def read_token(home=None):
    """What `claude setup-token` printed. Only a plain file that nobody else can read counts; its content never enters a message."""
    p = _expand(TOKEN, home or os.path.expanduser('~'))
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise SandboxError(f'no Claude sign-in for workers: run `claude setup-token` and save the token in {TOKEN} (chmod 600)')
    with os.fdopen(fd) as f:
        st = os.fstat(f.fileno())
        token = f.read(4096).strip()
    if st.st_uid != os.getuid() or st.st_mode & 0o077 or not stat.S_ISREG(st.st_mode):
        raise SandboxError(f'{TOKEN} can be read by others: chmod 600 it')
    if not re.fullmatch(r'[\x21-\x7e]{20,}', token):
        raise SandboxError(f'{TOKEN} does not hold one token')
    return token


def wrap(cmd, workdir, mode='work', home=None, base=None, exe=None, managed=None, files=()):
    """The command that runs cmd in the sandbox; SandboxError if it cannot be wrapped. Only work mode opens the Bash tool, as on Linux."""
    if not exe and not os.access(SANDBOX_EXEC, os.X_OK):
        raise SandboxError('sandbox-exec not found')
    why = policy_conflict(managed)
    if why:
        raise SandboxError(why)
    read_token(home)
    job = prepare(workdir, mode, cmd[0], home, base, files=files)
    prove(job, exe)
    inner = list(cmd)
    if mode == 'work' and '--allowedTools' not in inner and '--allowed-tools' not in inner:
        inner += ['--allowedTools', *claude_sandbox.ALLOW_TOOLS]
    if '--settings' not in inner:
        inner += ['--settings', NO_NESTING]           # project settings may switch on Claude's own sandbox; inside ours every command would then fail
    return [sys.executable, os.path.abspath(__file__), 'enter', mode, workdir, digest(job), *files, '--', *inner]


def look(inner, timeout, exe=None):
    """Run inner in the sandbox on an empty work folder (avalon doctor and setup). All of it is in a temporary folder; HOME gets no file."""
    with tempfile.TemporaryDirectory(prefix='avalon-look-') as t:
        os.mkdir(f'{t}/work')
        job = prepare(f'{t}/work', base=f'{t}/jobs')
        prove(job, exe)
        return subprocess.run(argv(job, inner, exe), env=job.env, cwd=job.tmp, capture_output=True, text=True, timeout=timeout)


def probe(exe=None, managed=None):
    """(can jobs start, one sentence). Checks the same as wrap, without a real work copy."""
    try:
        if not exe and not os.access(SANDBOX_EXEC, os.X_OK):
            raise SandboxError('sandbox-exec not found')
        look(['/usr/bin/true'], 20, exe)
        why = policy_conflict(managed)
        if why:
            raise SandboxError(why)
        read_token()
    except (SandboxError, OSError, subprocess.SubprocessError) as e:
        return False, str(e) if isinstance(e, SandboxError) else f'sandbox did not run ({type(e).__name__})'
    return True, 'macOS sandbox-exec'


def enter(mode, workdir, cmd, exe=None, files=(), proven=None):
    job = prepare(workdir, mode, cmd[0], files=files)
    if digest(job) != proven:             # the settings file or a folder changed since wrap(): these rules were never tried
        prove(job, exe)
    env = dict(job.env, CLAUDE_CODE_OAUTH_TOKEN=read_token())
    os.chdir(job.workdir)
    line = argv(job, cmd, exe)
    os.execve(line[0], line, env)


def main(args):
    try:
        if args[:1] == ['enter'] and '--' in args[4:-1] and args[1] in MODES:
            end = args.index('--', 4)
            enter(args[1], args[2], args[end + 1:], files=args[4:end], proven=args[3])
        elif len(args) == 3 and args[0] == 'profile' and args[1] in MODES:
            job = prepare(args[2], args[1])
            print(job.text + '\n' + '\n'.join(f';; {k} = {v}' for k, v in job.params))
        else:
            sys.exit(__doc__)
    except SandboxError as e:
        sys.exit(f'sandbox could not be applied: {e}')


if __name__ == '__main__':
    main(sys.argv[1:])
