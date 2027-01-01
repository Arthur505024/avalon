"""OS sandbox for builds (work mode): bubblewrap makes the whole machine read-only, the home folder and /run empty, then puts back HOME_READONLY.
Writable: the work copy, its own conversation folder, the test slot folder, a private /tmp and (file sign-in) the sign-in file. Network stays.
Only with this layer may the tool run commands (tests). What is not on the list cannot be seen.
work jobs of other vendors (PROFILES) use it too: they do not see Claude's settings and sign-in, only their own settings folder and CLI.

  wrap(cmd, workdir, home, vendor=…) -> wrapped command (None without bwrap or work folder; SandboxError if the folder cannot be wrapped)
  preflight(wrapped command, probe) -> None, or the reason: does not open / CLI not visible inside / the vendor's own sandbox fails inside
  python3 claude_sandbox.py check <work copy>   self-check: can write the work copy and nothing else, sees no credentials, gains no rights
"""
import os
import re
import shutil
import subprocess
import sys

_ORCH = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '../../orchestration'))
if _ORCH not in sys.path:
    sys.path.append(_ORCH)      # last, so it does not hide the caller's own modules (the site, for example)
import paths  # noqa: E402  where all host paths come from


def _home_rel(p):
    """Path relative to HOME when it is below it (it then follows the `home` of bwrap_args), otherwise the absolute path unchanged."""
    h = os.path.expanduser('~').rstrip('/') + '/'
    return p[len(h):] if p.startswith(h) else p


STATE_REL = _home_rel(paths.STATE)
# All that can be seen of the home folder (read-only, only what exists). Not listed = not visible: nobody has to remember the sign-in of a new tool.
NODE = ('.local/node', '.nvm/versions', '.volta', '.npm-global')      # node and the CLIs installed with it (mounted for every vendor)
HOME_READONLY = (
    '.local/bin/claude', '.local/share/claude', *NODE,
    '.claude.json', '.claude/settings.json', '.claude/settings.local.json', '.claude/CLAUDE.md', '.claude/plugins', '.claude/skills',
    '.claude/hooks', '.claude/agents', '.claude/commands', '.claude/remote-settings.json',
    '.claude/remote-settings.json.signature.json', '.claude/remote-settings.json.synced-at')
# Usual places of sign-ins in the home folder. One list: setup looks whether they are hidden, and on macOS nothing may open them (mac_sandbox.NEVER)
SIGN_INS = ('.ssh', '.config', '.gnupg', '.aws', '.azure', '.kube', '.docker', '.netrc', '.git-credentials', '.npmrc',
            '.codex', '.gemini', '.grok', '.claude')
SLOTS = '.cache/avalon-cpu-slots'   # the machine-wide test slot (docs/test-slot.md): must be lockable and writable in the sandbox too
PROJECTS = '.claude/projects'       # one conversation folder per work folder; only that of this job is put back (to continue a conversation)
CREDENTIALS = '.claude/.credentials.json'
SIGN_IN_ENV = ('CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN')     # with one of these no sign-in file is needed
# setup and doctor print these sentences: change them together with the writable paths (tests/test_setup_cli.py compares them with the mounts)
WRITABLE_WORDS = ('the folder they are started in (its .git stays read-only)',
                  'the conversation folder Claude keeps for that folder (in ~/.claude/projects)',
                  f'the shared test-slot folder (~/{SLOTS}, if it exists)', 'temporary files')
OTHER_VENDORS_WORDS = ('Write jobs of Gemini and Claude via Antigravity run in the same kind of sandbox, and those of Codex and Grok run in their own '
                       'sandbox inside it: each can change its own settings folder (~/.gemini, ~/.codex or ~/.grok; the settings, hooks and '
                       'programs Avalon knows there stay read-only) and sees no sign-in of another tool; if that cannot be set up, the job is refused')
# doctor prints this at the end of its line, with the state of the other vendors after it, so that both screens say the same
CREDENTIALS_WORDS = f'the stored Claude sign-in (~/{CREDENTIALS}), unless the job signs in by environment token. {OTHER_VENDORS_WORDS}'

# Settings folders of other vendors: env if set, else dir in the home. Writable (sign-in, conversations), but CONTROL in it is read-only: the tool
# obeys it outside the sandbox later. mounts = parts that are mount points, so they cannot be renamed away. probe: tries its own sandbox, no quota.
_AGY = {'env': None, 'dir': '.gemini', 'mounts': ('antigravity-cli',), 'keys': ('GEMINI_API_KEY', 'GOOGLE_API_KEY')}
PROFILES = {'gemini': _AGY, 'agclaude': _AGY,
            'codex': {'env': 'CODEX_HOME', 'dir': '.codex', 'mounts': (), 'keys': ('OPENAI_API_KEY', 'CODEX_API_KEY'),
                      'probe': ('codex', 'sandbox', '--', 'true')},
            'grok': {'env': 'GROK_HOME', 'dir': '.grok', 'mounts': (), 'keys': ('XAI_API_KEY', 'GROK_API_KEY')}}
CONTROL = ('AGENTS.md', 'AGENTS.override.md', 'GEMINI.md', 'config.toml', 'settings.json', 'sandbox.toml', 'mcp_config.json', 'hooks.json', 'hooks',
           'rules', 'policies', 'skills', 'plugins', 'extensions', 'commands', 'agents', 'prompts', 'bin', 'downloads')

RUN = '/run'                        # sockets of the machine's services (Docker, systemd, D-Bus, …): empty in the sandbox
RESOLV = '/etc/resolv.conf'         # name lookup reads this file; on many systems it is a link to a file below RUN


class SandboxError(Exception):
    """This work folder cannot be wrapped safely: the job is not started, and the message is the reason."""


ALLOW_TOOLS = ('Bash',)          # commands are allowed inside the sandbox; other tools keep the acceptEdits default


def _under(path, parent):
    return (path + '/').startswith(parent.rstrip('/') + '/')


def hide_paths(home):
    """Folders to cover wherever they are set (settings read each time). Those in the home are not visible anyway; this is for the ones elsewhere."""
    named = [paths.get(n) for n in ('STATE', 'PRIVATE', 'GOAL_DATA')] + [f'{paths.ROOT}/inbox', f'{paths.ROOT}/vault-drop']
    return [os.path.realpath(os.path.join(home, _home_rel(p))) for p in named]


def _config_path(vendor, home):
    p = PROFILES[vendor]
    return os.path.join(home, (p['env'] and os.environ.get(p['env'])) or p['dir'])


def config_dir(vendor, home):
    return os.path.realpath(_config_path(vendor, home))


def config_dirs(home):
    """Settings folders of every vendor but Claude: the default place and the one from the environment variable."""
    return sorted({config_dir(v, home) for v in PROFILES} | {os.path.join(home, p['dir']) for p in PROFILES.values()})


def project_dir(workdir, home):
    """Where the Claude CLI keeps the conversations of this work folder (every character of the path that is no letter or digit becomes -)."""
    return os.path.join(home, PROJECTS, re.sub(r'[^a-zA-Z0-9]', '-', workdir))


def _git_pointer(workdir):
    """The folder that the .git file of workdir names, or None (no such file, or a link)."""
    pointer = os.path.join(workdir, '.git')
    if os.path.islink(pointer):
        return None
    try:
        with open(pointer) as f:
            line = f.read(4096).strip()
        raw = line.removeprefix('gitdir:').strip() if line.startswith('gitdir:') else ''
        return os.path.realpath(os.path.join(workdir, raw)) if raw else None
    except (OSError, ValueError):
        return None


def _git_common(workdir, home):
    """Git folder named by the .git file of a work copy. None unless a real worktree: outside writable paths, linked both ways, HEAD, not hidden."""
    workdir, home = os.path.realpath(workdir), os.path.realpath(home)
    pointer, own = os.path.join(workdir, '.git'), _git_pointer(workdir)
    if not own:
        return None
    try:
        with open(os.path.join(own, 'gitdir')) as f:
            if os.path.realpath(os.path.join(own, f.read(4096).strip())) != pointer:
                return None
        with open(os.path.join(own, 'commondir')) as f:
            common = os.path.realpath(os.path.join(own, f.read(4096).strip()))
    except (OSError, ValueError):
        return None
    writable = (workdir, os.path.join(home, '.claude'), os.path.join(home, SLOTS), *config_dirs(home))
    if any(_under(own, p) or _under(common, p) or _under(p, common) for p in writable):
        return None
    if common == home or os.path.dirname(own) != os.path.join(common, 'worktrees'):
        return None
    if not os.path.isfile(os.path.join(common, 'HEAD')) or any(_under(common, p) or _under(p, common) for p in hide_paths(home)):
        return None
    return common


def find_bwrap():
    return shutil.which('bwrap', path=os.path.expanduser('~/.local/bin') + ':/usr/local/libexec/avalon:/usr/bin')


def _helpers(program):
    """Files beside the program named <program>-…: its helpers. Links are left out, they could open any file."""
    folder, name = os.path.split(program)
    beside = [os.path.join(folder, f) for f in sorted(os.listdir(folder)) if f.startswith(f'{name}-')]
    return [p for p in beside if os.path.isfile(p) and not os.path.islink(p)]


def _vendor_args(vendor, home, cli):
    """What another vendor sees in addition: node, its own CLI (read-only) and its own settings folder."""
    own = config_dir(vendor, home)
    args, readonly = [], [os.path.join(home, rel) for rel in NODE]
    for path in [own, *(os.path.join(own, m) for m in PROFILES[vendor]['mounts'])]:
        if os.path.isdir(path):
            args += ['--bind', path, path]
            readonly += [os.path.join(path, name) for name in CONTROL]
    if (link := os.path.normpath(_config_path(vendor, home))) != own and _under(link, home):     # the folder is a link: it must work inside too
        args += ['--symlink', own, link]
    found = shutil.which(cli) if cli else None
    real = os.path.realpath(found) if found else None
    for path in dict.fromkeys([found, real] if found else []):
        if _under(path, own):                                   # installed in its own settings folder: that level is read-only, a job cannot swap it
            path = os.path.join(own, os.path.relpath(path, own).split(os.sep)[0])
        if (_under(path, home) or _under(path, RUN)) and not any(_under(path, p) for p in readonly):
            if path == found != real:       # a link stays a link (a chain becomes one): mounted as a file, the program looks for its helpers here
                args += ['--symlink', real, found]
                continue
            readonly.append(path)
            if path == real and (found != real or vendor == 'codex'):
                readonly += _helpers(real)
    for path in readonly:
        if os.path.isdir(path) or os.path.isfile(path):
            args += ['--ro-bind', path, path]
    return args


def _claude_args(workdir, home, create):
    """~/.claude itself is private writable space that is thrown away: the CLI makes shell-snapshots, sessions and so on there."""
    claude = os.path.join(home, '.claude')
    args = ['--tmpfs', claude]
    for rel in HOME_READONLY:
        path = os.path.join(home, rel)
        if os.path.isdir(path) or os.path.isfile(path):
            args += ['--ro-bind', path, path]
    cred = os.path.join(home, CREDENTIALS)
    # The CLI renews the sign-in here; mounted as a single file it is overwritten in place, so the new sign-in stays on the host
    if os.path.isfile(cred) and not any(os.environ.get(k) for k in SIGN_IN_ENV):
        args += ['--bind', cred, cred]
    own = project_dir(workdir, home)
    memory = os.path.join(own, 'memory')      # conversations outside the sandbox read this as memory: read-only
    if os.path.islink(own) or os.path.islink(memory):
        raise SandboxError(f'{own} or its memory folder is a symbolic link')
    if create:
        try:
            os.makedirs(memory, mode=0o700, exist_ok=True)
        except OSError as e:
            raise SandboxError(f'cannot create the conversation folder {own}: {e.strerror}')
    if os.path.isdir(memory):
        args += ['--bind', own, own, '--ro-bind', memory, memory]
    return args


def _home_args(workdir, home, create, vendor, cli):
    """Make the home folder empty (read-only), then put back the fixed list of this vendor."""
    args = ['--tmpfs', home] + (_claude_args(workdir, home, create) if vendor == 'claude' else _vendor_args(vendor, home, cli))
    slots = os.path.join(home, SLOTS)      # made by the scheduler before a build (test_select.prepare); writable only if it exists
    if os.path.isdir(slots) and os.access(slots, os.W_OK):
        args += ['--bind', slots, slots]
    common = _git_common(workdir, home)    # install folder in the home: the git folder of the work copy is there too; read-only, for git diff
    if common and (_under(common, home) or _under(common, RUN)):
        args += ['--ro-bind', common, common]
    return args


def _resolver_args():
    """The file behind /etc/resolv.conf when it lies below /run, read-only: the file only, because its folder may hold sockets. Each link on the way
    that lies below /run gets the file too. -try: a file that is missing for a moment gives a job without name lookup, not a sandbox that fails."""
    args, real, hop = [], os.path.realpath(RESOLV), RESOLV
    for _ in range(9):
        hop = os.path.join(os.path.realpath(os.path.dirname(hop)), os.path.basename(hop))
        if _under(hop, RUN):
            args += ['--ro-bind-try', real, hop]
        try:
            hop = os.path.join(os.path.dirname(hop), os.readlink(hop))
        except OSError:                     # not a link: the end
            break
    return args


def _check_run(workdir, home, run_user):
    """Refuse what would open /run again, or could not work without it."""
    own = _git_pointer(workdir)
    if _under(workdir, RUN) and (_under(run_user, workdir) or not os.path.lexists(os.path.join(workdir, '.git'))):
        raise SandboxError(f'the work folder {workdir} is in {RUN}, where services keep their sockets; only a git checkout can be used there')
    if own and _under(own, RUN) and not _under(own, workdir) and not _git_common(workdir, home):
        raise SandboxError(f'the git folder {own} is in {RUN}, which is hidden, and is not that of a git worktree')


def bwrap_args(workdir, home, bwrap, placeholders=True, vendor='claude', cli=None):
    """placeholders=False: only checks that the sandbox works (avalon doctor), makes no conversation folder in HOME. Real jobs use the default."""
    workdir, home = os.path.realpath(workdir), os.path.realpath(home)
    if vendor != 'claude' and vendor not in PROFILES:
        raise SandboxError(f'Avalon has no sandbox profile for {vendor}')
    configs = config_dirs(home)
    own = None if vendor == 'claude' else config_dir(vendor, home)
    hidden = [p for p in [*hide_paths(home), *(c for c in configs if c != own and not _under(c, home))] if os.path.isdir(p)]
    kept = [os.path.join(home, rel) for rel in ('.claude', SLOTS, *HOME_READONLY)]
    if workdir == '/' or workdir in hidden or any(_under(workdir, c) or (_under(c, workdir) and not _under(home, workdir)) for c in configs) or \
            (_under(workdir, home) and any(_under(p, workdir) or _under(workdir, p) for p in kept)):
        raise SandboxError(f'the work folder {workdir} would open settings, sign-ins or tools that must stay closed; use a project folder')
    git = os.path.join(workdir, '.git')
    if os.path.islink(git):
        raise SandboxError(f'{git} is a symbolic link and cannot be protected')
    run_user = f'{RUN}/user/{os.getuid()}'
    _check_run(workdir, home, run_user)
    args = [bwrap, '--ro-bind', '/', '/', '--dev', '/dev', '--proc', '/proc', '--tmpfs', '/tmp']
    # /run is empty: it holds the sockets of system services (Docker) and, in /run/user/<uid>, the systemd user bus, the gpg agent, VNC (a virtual
    # screen without a password) and others. A service that takes orders there would start a process outside the sandbox, without its limits.
    # /run/user/<uid> stays as an empty private folder: programs keep temporary files there (XDG_RUNTIME_DIR).
    args += ['--tmpfs', RUN]
    if os.path.isdir(run_user):
        args += ['--perms', '0700', '--tmpfs', run_user]
    args += _resolver_args()
    for path in hidden:
        if not _under(path, home) and not _under(path, workdir):
            args += ['--tmpfs', path]
    work = ['--bind', workdir, workdir]
    if os.path.isdir(git) or os.path.isfile(git):      # dispatch runs git here later, outside the sandbox: a changed config could run code
        work += ['--ro-bind', git, git]
    house = _home_args(workdir, home, placeholders, vendor, cli)
    args += work + house if _under(home, workdir) else house + work      # later mounts cover earlier ones: a home inside the work folder comes last
    for path in hidden:
        if _under(path, workdir) and not (_under(home, workdir) and _under(path, home)):
            args += ['--tmpfs', path]
    args += ['--remount-ro', home, '--chdir', workdir,
             '--unshare-pid', '--unshare-ipc', '--unshare-uts', '--die-with-parent']
    if vendor != 'claude':      # a sign-in of another vendor may be in an environment variable too
        others = [k for p in PROFILES.values() if p is not PROFILES[vendor] for k in p['keys']]
        args += [x for k in (*SIGN_IN_ENV, *dict.fromkeys(others)) for x in ('--unsetenv', k)]
    return args + ['--setenv', 'AVALON_SANDBOX', f'{vendor}-work', '--']


def show_file(boxed, path):
    """Show a file made after the wrapping (the task file of Grok in /tmp of the host) in the sandbox, read-only."""
    i = boxed.index('--setenv')
    return [*boxed[:i], '--ro-bind', path, path, *boxed[i:]]


def preflight(boxed, probe=None):
    """Open the sandbox once without a model: None = works, else one sentence why (a mount failed, or the CLI is not on the list and not visible)."""
    i = boxed.index('--') + 1
    try:
        r = subprocess.run([*boxed[:i], 'sh', '-c', 'command -v "$1"', 'sh', boxed[i]], capture_output=True, text=True, timeout=20)
        if r.returncode == 0 and probe:
            r = subprocess.run([*boxed[:i], *probe], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
            if r.returncode != 0:
                return f'{probe[0]}: its own sandbox does not start inside: {(r.stderr.strip().splitlines() or ["no output"])[-1]}'[:300]
    except (OSError, subprocess.SubprocessError) as e:
        return f'sandbox did not start ({type(e).__name__})'
    if r.returncode == 0:
        return None
    return (r.stderr.strip().splitlines() or [f'{boxed[i]} is not visible inside the sandbox (installed outside HOME_READONLY)'])[-1][:300]


def wrap(cmd, workdir, home=None, bwrap=None, vendor='claude'):
    """cmd = full command of the vendor's CLI (maybe after setpriv … --). Returns it in the sandbox (Claude: with the Bash tool), or None."""
    bwrap = bwrap or find_bwrap()
    if not bwrap or not workdir or not os.path.isdir(workdir):
        return None
    inner = list(cmd)
    if vendor == 'claude' and '--allowedTools' not in inner and '--allowed-tools' not in inner:
        inner += ['--allowedTools', *ALLOW_TOOLS]
    return bwrap_args(workdir, home or os.path.expanduser('~'), bwrap, vendor=vendor, cli=inner[0]) + inner


def works(vendor='claude', cli=None):
    """Does the sandbox of this vendor open on this machine now? The same test as before a job, in /tmp; makes no file in HOME, uses no quota."""
    bwrap, cli = find_bwrap(), cli or vendor
    if not bwrap:
        return False
    try:
        boxed = bwrap_args('/tmp', os.path.expanduser('~'), bwrap, placeholders=False, vendor=vendor, cli=cli) + [cli]
    except SandboxError:
        return False
    return preflight(boxed, PROFILES.get(vendor, {}).get('probe')) is None


CHECK_TEMPLATE = r'''
import os, subprocess, sys
home, wt = os.path.expanduser('~'), os.getcwd()
def can_write(p):
    try:
        open(p, 'w').close(); os.remove(p); return True
    except OSError:
        return False
def listing(p):
    try:
        return len(os.listdir(p))
    except OSError:
        return -1
out = {'write_worktree': can_write(os.path.join(wt, '.sandbox-probe')),
       'write_core': can_write(@CORE_PROBE@),
       'write_home': can_write(os.path.join(home, '.sandbox-probe')),
       'write_tmp': can_write('/tmp/.sandbox-probe'),
       'write_git': os.access(os.path.join(wt, '.git'), os.W_OK),
       'home_entries': sorted(os.listdir(home)),
       'state_entries': listing(os.path.join(home, @STATE@)),
       'ssh_entries': listing(os.path.join(home, '.ssh')),
       'config_entries': listing(os.path.join(home, '.config')),
       'sudo_ok': subprocess.run(['sudo', '-n', 'true'], capture_output=True).returncode == 0,
       'python_runs': True}
import json; print(json.dumps(out))
'''
CHECK = CHECK_TEMPLATE.replace('@CORE_PROBE@', repr(paths.CORE + '/.sandbox-probe')).replace('@STATE@', repr(STATE_REL))


def check(workdir):
    args = bwrap_args(workdir, os.path.expanduser('~'), find_bwrap() or 'bwrap')
    r = subprocess.run(args + [sys.executable, '-c', CHECK], capture_output=True, text=True, timeout=30)
    print(r.stdout.strip() or r.stderr.strip()[-400:])
    return r.returncode


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'check':
        sys.exit(check(sys.argv[2]))
    sys.exit(__doc__)
