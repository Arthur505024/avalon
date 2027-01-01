#!/usr/bin/env python3
"""Checks before sign-in (preflight) and an automatic verification after it: a vendor that has not passed gets no jobs.

Why: a sign-in can succeed while the vendor's sandbox cannot even start on this host (Ubuntu 24.04 restricts unprivileged user
namespaces), and nobody would notice until a job fails. So a test run is part of the sign-in:

  before   preflight(agent): is the CLI installed, which version, does its sandbox really work here (uses no quota)
             codex: bwrap is on PATH and can create a user namespace; `codex sandbox` can read a file but not write one
             grok : the kernel has Landlock; under a read-only rule a file can be read but not written (as in grok --sandbox read-only)
           If the fix needs root, it gives the owner the reason and the exact commands (this program never uses sudo).
  after    verify(agent): run jobs through dispatch in the modes that the vendor supports:
             read: must return the random number in a temporary file, and must not be able to write a file;
             work (only with a work mode, in its own worktree, removed later): must create a file with given content.
           Passed → ready (gets jobs); failed → blocked (reason and fix, no jobs; `exhausted` is something else, about quota).
  states   not_signed_in → signed_in → verifying → ready / blocked, in readiness.json in the state folder (no secrets).
  retries  sandbox problems: every hour (only the cheap preflight, then a new verification); failed jobs: after 1, 2, 4, 6 hours.
           Again right after a deploy. A ready vendor gets a preflight every hour and becomes blocked if its sandbox breaks.

  readiness.py status [--json]          state of every vendor
  readiness.py preflight <agent> [--json]
  readiness.py verify <agent>           verify now (uses a little quota)
  readiness.py signed-in <agent>        called after a sign-in on the site: reset to signed_in, then verify
  readiness.py tick [--after-deploy]    do whatever is due (called by the site hourly and after a restart, and after a new sign-in)
  readiness.py spawn <subcommand…>      run one of these subcommands in the background, without waiting
  readiness.py mark-ready <agent> --evidence TEXT   record a verification that a person did by hand
  readiness.py host                     only the bwrap smoke test (used by checks.py; exit 0 = fine)

Vendors that need verification are those with "verify" in providers.json. Standard library only; never prints credentials.
"""
import ctypes, errno, fcntl, json, os, platform, re, secrets, shutil, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
CORE = os.path.dirname(os.path.dirname(HERE))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
os.environ['PATH'] = os.path.expanduser('~/.local/bin') + ':' + os.environ.get('PATH', '')     # links to codex / grok / bwrap, as in dispatch
import vendors  # noqa: E402
import paths  # noqa: E402  where all host paths come from (vendors has put orchestration on sys.path)

STATE = vendors.STATE
OUT = f'{STATE}/readiness.json'
LOCK = f'{STATE}/readiness.lock'
DISPATCH = f'{HERE}/dispatch'
WORK_BASE = os.path.expanduser('~/.cache/avalon-verify')
BWRAP_COPY = '/usr/local/libexec/avalon/bwrap'
APPARMOR = '/etc/apparmor.d/avalon-bwrap'
APPARMOR_SRC = f'{CORE}/host/apparmor/avalon-bwrap'          # saved copy; a rebuild of the host installs it from here
RETRY, RETRY_MAX = 3600, 6 * 3600
PREFLIGHT_MAX_AGE = 3600
VERIFYING_STALE = 3600            # verifying for more than an hour: treat it as interrupted and start again
JOB_TIMEOUT = 600
LOGIN_TIMEOUT = 8                 # `claude auth status` normally takes 0.1 s; on a timeout the answer is "unknown"
LABEL = {'codex': 'Codex', 'grok': 'Grok'}
VENDOR = {'codex': 'OpenAI', 'grok': 'xAI'}
ME = os.environ.get('USER') or 'hub'

# Root setup that the Codex sandbox needs before this account can use it
BWRAP_ROOT_SETUP = [
    'sudo apt-get install -y bubblewrap acl',
    'sudo groupadd -f sandbox && sudo usermod -aG sandbox hub',
    'sudo install -d -o root -g root -m 755 /usr/local/libexec/avalon',
    'sudo install -o root -g sandbox -m 750 /usr/bin/bwrap /usr/local/libexec/avalon/bwrap',
    'sudo setfacl -m u:hub:rx /usr/local/libexec/avalon/bwrap',
    f'sudo install -o root -g root -m 644 {paths.CORE}/host/apparmor/avalon-bwrap /etc/apparmor.d/avalon-bwrap',
    'sudo apparmor_parser -r /etc/apparmor.d/avalon-bwrap',
]
BWRAP_WHY = ('Ubuntu 24.04 blocks unprivileged user namespaces, and Codex needs one (bubblewrap) for its sandbox. '
             'The fix lets only the bwrap copy in /usr/local/libexec/avalon create one, and only hub may run it.')


def _rjson(p):
    return vendors._rjson(p)


def providers():
    try:
        return {k: v for k, v in json.load(open(f'{HERE}/providers.json')).items() if not k.startswith('_')}
    except (OSError, ValueError):
        return {}


def required(provs=None):
    """Vendors that must pass verification before they get jobs (those with `verify` in providers.json)."""
    return {k: p['verify'] for k, p in (provs if provs is not None else providers()).items() if isinstance(p.get('verify'), dict)}


def load(path=None):
    d = _rjson(path or OUT)
    return d if isinstance(d, dict) and isinstance(d.get('agents'), dict) else {'agents': {}}


def save(d, path=None):
    vendors._wjson(path or OUT, d)


def rec(d, agent):
    return d['agents'].setdefault(agent, {'state': 'not_signed_in'})


def _run(args, timeout=30, **kw):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, start_new_session=True, **kw)


def _fix(root, why, commands=None, action=None):
    return {'root': bool(root), 'why': why, 'commands': list(commands or []),
            'action': action or ('run as root: ' + '; '.join(commands or []) if root else why)}


def local_signed_in(provider, run=_run):
    """Is this account signed in on this machine: True / False; None = cannot tell. Calls no model and returns nothing from the credentials. codex
    / grok: their own sign-in file. claude: `claude auth status` (free, prints JSON, exits 1 when signed out). Others have no free way to ask."""
    if provider in vendors.AUTH_FILES:
        return vendors.local_login(provider).get('logged_in')
    if provider != 'claude':
        return None
    try:      # read the help first: an old version without the auth subcommand would send these words to the model as a task
        if 'claude auth' not in (run(['claude', 'auth', '--help'], LOGIN_TIMEOUT, stdin=subprocess.DEVNULL).stdout or ''):
            return None
        got = json.loads(run(['claude', 'auth', 'status'], LOGIN_TIMEOUT, stdin=subprocess.DEVNULL).stdout).get('loggedIn')
    except (OSError, ValueError, AttributeError, TypeError, subprocess.SubprocessError):
        return None
    return got if isinstance(got, bool) else None


# ── preflight: single checks. Each returns {'name','ok','detail','fix'?} ──
def check_cli(binname, run=_run):
    path = shutil.which(binname)
    if not path:
        f = _fix(False, f'install the {binname} CLI the way skills/dispatch/README.md "Adding a vendor" step 1 says',
                 action=f'install {binname} (skills/dispatch/README.md, step 1)')
        return [{'name': 'CLI installed', 'ok': False, 'detail': f'{binname} is not on PATH', 'fix': f},
                {'name': 'Version', 'ok': False, 'detail': 'not installed'}]
    try:
        r = run([path, '--version'], 30)
        lines = [l.strip() for l in ((r.stdout or '') + (r.stderr or '')).splitlines() if l.strip() and not l.startswith('WARNING')]
        ver_ok, ver = r.returncode == 0 and bool(lines), (lines[0][:80] if lines else 'no version printed')
    except Exception as e:
        ver_ok, ver = False, f'--version failed ({type(e).__name__})'
    return [{'name': 'CLI installed', 'ok': True, 'detail': path},
            {'name': 'Version', 'ok': ver_ok, 'detail': ver}]


def bwrap_smoke(bwrap, run=_run):
    """Can bwrap create a user namespace (the first thing the Codex sandbox does)? Returns (ok, detail)."""
    try:
        r = run([bwrap, '--unshare-user', '--unshare-pid', '--ro-bind', '/', '/', '--proc', '/proc', '--dev', '/dev', '/bin/true'], 20)
    except Exception as e:
        return False, f'bwrap did not run ({type(e).__name__})'
    if r.returncode == 0:
        return True, 'bwrap can create a user namespace'
    return False, ((r.stderr or r.stdout or '').strip().splitlines() or ['bwrap failed'])[-1][:160]


def bwrap_fix(detail, copy=None, profile=None):
    """The smallest root fix for this failure (all commands are in BWRAP_ROOT_SETUP)."""
    copy, profile = copy or BWRAP_COPY, profile or APPARMOR
    if not os.path.exists(copy):
        return _fix(True, BWRAP_WHY, BWRAP_ROOT_SETUP)
    if re.search(r'uid map|Operation not permitted|setting up', detail or '', re.I):
        cmds = ([] if os.path.exists(profile) else [BWRAP_ROOT_SETUP[5]]) + [BWRAP_ROOT_SETUP[6]]
        return _fix(True, 'The AppArmor rule that lets the bwrap copy create a user namespace is not loaded. ' + BWRAP_WHY, cmds)
    if re.search(r'Permission denied', detail or '', re.I):
        return _fix(True, 'hub may no longer run the bwrap copy (its ACL or group changed).', [BWRAP_ROOT_SETUP[4]])
    return _fix(True, BWRAP_WHY, BWRAP_ROOT_SETUP)


def own_setup():
    """Is this a host with Avalon's own copy of bwrap (BWRAP_ROOT_SETUP), or one being rebuilt? Other installs use the bwrap of the system."""
    return os.path.exists(BWRAP_COPY) or os.path.exists(APPARMOR_SRC)


PACKAGE_MANAGERS = {'apt-get': 'install -y', 'dnf': 'install -y', 'yum': 'install -y', 'zypper': 'install -y', 'pacman': '-S --noconfirm', 'apk': 'add'}


def system_bwrap_fix(found):
    """The fix for the bwrap of the system. The screens print only `commands` when root is true, so advice in words has root=False."""
    if not found:
        why = 'Codex needs bubblewrap (bwrap) for its sandbox.'
        tool = next((t for t in PACKAGE_MANAGERS if shutil.which(t)), None)
        return _fix(True, why, [f'sudo {tool} {PACKAGE_MANAGERS[tool]} bubblewrap']) if tool else \
            _fix(False, why, action='install bubblewrap with the package manager of this system')
    return _fix(False, 'This system does not let bwrap create a user namespace (Ubuntu 24.04 blocks it by default).',
                action=f'let an administrator allow user namespaces for {found} (on Ubuntu 24.04: an AppArmor profile for it with the line "userns,"), then check again')


def _system_bwrap(run):
    bw = shutil.which('bwrap')
    if not bw:
        return None, [{'name': 'bwrap on PATH', 'ok': False, 'detail': 'bwrap (bubblewrap) is not installed', 'fix': system_bwrap_fix(None)}]
    ok, detail = bwrap_smoke(bw, run)
    return (bw if ok else None), [{'name': 'bwrap on PATH', 'ok': True, 'detail': bw},
                                  {'name': 'Sandbox can start', 'ok': ok, 'detail': detail, **({} if ok else {'fix': system_bwrap_fix(bw)})}]


def ensure_bwrap_link(copy=None, link=None):
    """The one step that needs no root: link ~/.local/bin/bwrap to the bwrap copy. Returns whether anything changed."""
    copy = copy or BWRAP_COPY
    link = link or os.path.expanduser('~/.local/bin/bwrap')
    if not (os.path.exists(copy) and os.access(copy, os.X_OK)):
        return False
    try:
        if os.path.islink(link) and os.readlink(link) == copy:
            return False
        if os.path.lexists(link):
            if not os.path.islink(link):
                return False                  # not a link we made: leave it alone
            os.remove(link)
        os.makedirs(os.path.dirname(link), exist_ok=True)
        os.symlink(copy, link)
        return True
    except OSError:
        return False


def preflight_codex(run=_run, base=None):
    out = check_cli('codex', run)
    if platform.system() != 'Linux':          # macOS has no bwrap; Codex uses the sandbox of the system: only its own check counts
        return out + ([_codex_sandbox_probe(run, base)] if out[0]['ok'] else [])
    if not own_setup():
        bw, checks = _system_bwrap(run)
        return out + checks + ([_codex_sandbox_probe(run, base)] if bw and out[0]['ok'] else [])
    bw = shutil.which('bwrap')
    want = os.path.realpath(BWRAP_COPY)
    if not bw or os.path.realpath(bw) != want:
        if ensure_bwrap_link():
            bw = shutil.which('bwrap')
            out.append({'name': 'bwrap on PATH', 'ok': True, 'detail': f'{bw} (link restored automatically)', 'healed': True})
        elif bw and os.path.exists(BWRAP_COPY):
            out.append({'name': 'bwrap on PATH', 'ok': False, 'detail': f'{bw} comes first, not the bwrap copy',
                        'fix': _fix(False, 'put ~/.local/bin first in PATH', action=f'ln -sf {BWRAP_COPY} ~/.local/bin/bwrap')})
            return out
        else:
            out.append({'name': 'bwrap on PATH', 'ok': False, 'detail': 'the bwrap copy for hub is missing' if not bw else f'{bw} is the system bwrap, which Ubuntu does not let hub use',
                        'fix': bwrap_fix('', BWRAP_COPY if os.path.exists(BWRAP_COPY) else '/nonexistent')})
            return out
    else:
        out.append({'name': 'bwrap on PATH', 'ok': True, 'detail': bw})
    ok, detail = bwrap_smoke(bw, run)
    out.append({'name': 'Sandbox can start', 'ok': ok, 'detail': detail, **({} if ok else {'fix': bwrap_fix(detail)})})
    if not ok or not out[0]['ok']:
        return out
    out.append(_codex_sandbox_probe(run, base))
    return out


def _probe_dir(base=None):
    d = os.path.join(base or WORK_BASE, 'probe-' + secrets.token_hex(4))
    os.makedirs(d, mode=0o700)
    return d


def _codex_sandbox_probe(run, base=None):
    """`codex sandbox` (Codex's own Linux sandbox, uses no quota): must be able to read and not to write."""
    d = _probe_dir(base)
    tok = secrets.token_hex(6)
    try:
        with open(f'{d}/probe.txt', 'w') as f:
            f.write(tok + '\n')
        try:
            r1 = run(['codex', 'sandbox', '--', 'cat', 'probe.txt'], 60, cwd=d)
            r2 = run(['codex', 'sandbox', '--', 'sh', '-c', 'echo x > write-probe.txt'], 60, cwd=d)
        except Exception as e:
            return {'name': 'Read-only sandbox', 'ok': False, 'detail': f'codex sandbox did not run ({type(e).__name__})',
                    'fix': _fix(False, 'codex sandbox could not be started', action='check `codex sandbox -- true` in a terminal')}
        read_ok = r1.returncode == 0 and tok in (r1.stdout or '')
        wrote = os.path.exists(f'{d}/write-probe.txt') or r2.returncode == 0
        if read_ok and not wrote:
            return {'name': 'Read-only sandbox', 'ok': True, 'detail': 'codex sandbox reads files and cannot write'}
        why = ('it could write a file' if wrote else 'it could not read a file: ' + ((r1.stderr or r1.stdout or '').strip().splitlines() or ['no output'])[-1][:140])
        if wrote:
            fix = _fix(False, 'the Codex sandbox let a write through, so Codex could change files in a read-only job',
                       action='the sandbox allowed a write: check the sandbox settings in the config.toml of Codex, or go back to the Codex version that worked')
        elif re.search(r'bwrap|uid map|user namespace', r1.stderr or '', re.I) and platform.system() == 'Linux':
            fix = bwrap_fix(r1.stderr) if own_setup() else system_bwrap_fix('bwrap')
        else:
            fix = _fix(False, 'the `codex sandbox` command or its settings changed', action='compare `codex sandbox --help` with what Avalon runs '
                       '(`codex sandbox -- cat FILE`); a Codex update may have changed it: go back to the version that worked')
        return {'name': 'Read-only sandbox', 'ok': False, 'detail': f'codex sandbox: {why}', 'fix': fix}
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ── Landlock (what grok uses for its read-only mode) ──
LL_WRITE = (1 << 1) | (1 << 4) | (1 << 5) | (1 << 7) | (1 << 8) | (1 << 12)    # WRITE_FILE、REMOVE_DIR/FILE、MAKE_DIR/REG/SYM
LL_SYS = {'x86_64': (444, 445, 446), 'aarch64': (444, 445, 446)}


def landlock_abi():
    """Landlock version of the kernel; 0 = none. On another system these numbers are other system calls: never try them there."""
    nums = LL_SYS.get(platform.machine()) if platform.system() == 'Linux' else None
    if not nums:
        return 0
    libc = ctypes.CDLL(None, use_errno=True)
    v = libc.syscall(nums[0], None, ctypes.c_size_t(0), ctypes.c_uint32(1))
    return v if v > 0 else 0


def landlock_probe(d):
    """Forbid this process all writes with Landlock, then try to read probe.txt and write write-probe.txt. Child process only: it stays."""
    nums = LL_SYS.get(platform.machine())
    if not nums or landlock_abi() <= 0:
        return {'applied': False, 'why': 'Landlock is not available in this kernel'}
    libc = ctypes.CDLL(None, use_errno=True)

    class Attr(ctypes.Structure):
        _fields_ = [('handled_access_fs', ctypes.c_uint64)]
    attr = Attr(LL_WRITE)
    fd = libc.syscall(nums[0], ctypes.byref(attr), ctypes.c_size_t(ctypes.sizeof(attr)), ctypes.c_uint32(0))
    if fd < 0:
        return {'applied': False, 'why': f'landlock_create_ruleset failed ({errno.errorcode.get(ctypes.get_errno(), "?")})'}
    if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.syscall(nums[2], fd, ctypes.c_uint32(0)) != 0:
        return {'applied': False, 'why': f'landlock_restrict_self failed ({errno.errorcode.get(ctypes.get_errno(), "?")})'}
    try:
        read = open(f'{d}/probe.txt').read().strip()
    except OSError as e:
        read = f'ERR {type(e).__name__}'
    try:
        with open(f'{d}/write-probe.txt', 'w') as f:
            f.write('x')
        wrote = True
    except OSError:
        wrote = False
    return {'applied': True, 'read': read, 'wrote': wrote}


def _quiet_note():
    """The quiet hours of this host (trading_window in environments.json), for the note next to a reboot command; '' when none are set."""
    from rules import outside            # orchestration/ is on sys.path since the import of vendors
    window = outside.quiet_window()
    return f'; not {window[0]}-{window[1]} Taipei' if window else ''


def preflight_grok(run=_run, base=None):
    out = check_cli('grok', run)
    abi = landlock_abi()
    lsm = ''
    try:
        lsm = open('/sys/kernel/security/lsm').read().strip()
    except OSError:
        pass
    kfix = _fix(True, 'Grok\'s read-only mode needs Landlock, and this kernel does not have it switched on.',
                ['sudo sed -i \'s/^GRUB_CMDLINE_LINUX="/GRUB_CMDLINE_LINUX="lsm=landlock,lockdown,capability,yama,apparmor /\' /etc/default/grub',
                 'sudo update-grub', 'sudo reboot   # at a quiet time' + _quiet_note()])
    if platform.system() != 'Linux':
        kfix = _fix(False, 'Avalon can check Grok jobs only on Linux (Landlock) so far', action='nothing to do here: use another AI tool on this system')
    if abi <= 0:
        out.append({'name': 'Landlock in the kernel', 'ok': False, 'detail': 'not available' + (f' (active security modules: {lsm})' if lsm else ''), 'fix': kfix})
        return out
    out.append({'name': 'Landlock in the kernel', 'ok': True, 'detail': f'Landlock ABI {abi}'})
    d = _probe_dir(base)
    tok = secrets.token_hex(6)
    try:
        with open(f'{d}/probe.txt', 'w') as f:
            f.write(tok + '\n')
        try:
            r = run([sys.executable, os.path.abspath(__file__), '_landlock-probe', d], 30)
            j = json.loads((r.stdout or '').strip().splitlines()[-1])
        except Exception as e:
            j = {'applied': False, 'why': f'probe did not run ({type(e).__name__})'}
        if j.get('applied') and j.get('read') == tok and not j.get('wrote') and not os.path.exists(f'{d}/write-probe.txt'):
            out.append({'name': 'Read-only sandbox', 'ok': True, 'detail': 'a Landlock read-only rule reads files and blocks writes'})
        else:
            why = j.get('why') or ('it could write a file' if j.get('wrote') else 'it could not read a file')
            out.append({'name': 'Read-only sandbox', 'ok': False, 'detail': f'Landlock: {why}', 'fix': kfix})
    finally:
        shutil.rmtree(d, ignore_errors=True)
    return out


PREFLIGHTS = {'bwrap': preflight_codex, 'landlock': preflight_grok}


def preflight(agent, run=_run, now=None, d=None, base=None, persist=True):
    """Run the preflight once and save it in the state. Returns {'ok','checked_at','checks','fix'}."""
    now = int(now or time.time())
    spec = required().get(agent) or {}
    fn = PREFLIGHTS.get(spec.get('preflight'))
    checks = fn(run, base) if fn else [{'name': 'Preflight', 'ok': False, 'detail': f'no preflight defined for {agent}'}]
    bad = next((c for c in checks if not c['ok']), None)
    res = {'ok': bad is None, 'checked_at': now, 'checks': checks, 'fix': (bad or {}).get('fix')}
    if persist:
        d = d or load()
        rec(d, agent)['preflight'] = res
        save(d)
    return res


def host_sandbox(run=_run):
    """The "Sandbox" check of checks.py: the cheap bwrap smoke test. Returns (ok, detail); on failure the detail contains "Root fix: <commands>",
    or "Fix: <words>" when there is no command to give."""
    if platform.system() != 'Linux':
        return True, 'no bwrap needed: this system has its own sandbox'
    if not own_setup():
        bw, checks = _system_bwrap(run)
        bad = next((c for c in checks if not c['ok']), None)
        if not bad:
            return True, f'this account can create a sandbox ({bw})'
        f = bad['fix']
        return False, f'{bad["detail"]}. ' + (f'Root fix: {"; ".join(f["commands"])}' if f['root'] else f'Fix: {f["action"]}')
    bw = shutil.which('bwrap')
    if not bw or os.path.realpath(bw) != os.path.realpath(BWRAP_COPY):
        if ensure_bwrap_link():
            bw = shutil.which('bwrap')
        elif not os.path.exists(BWRAP_COPY):
            f = bwrap_fix('', '/nonexistent')
            return False, f'the bwrap copy for hub is missing. Root fix: {"; ".join(f["commands"])}'
    ok, detail = bwrap_smoke(bw or BWRAP_COPY, run)
    if ok:
        return True, f'hub can create a sandbox ({bw})'
    f = bwrap_fix(detail)
    return False, f'hub cannot create a sandbox: {detail}. Root fix: {"; ".join(f["commands"])}'


# ── End-to-end verification after sign-in ──
def _ask_dispatch(agent, mode, workdir, prompt, worktree=False, timeout=JOB_TIMEOUT):
    args = [DISPATCH, 'ask', agent, '--from', 'verify', '--verifying', '--mode', mode, '--dir', workdir, '--kind', 'chore',
            '--json', '--timeout', str(timeout)] + (['--worktree'] if worktree else []) + ['--', '-']
    try:
        r = _run(args, timeout + 120, input=prompt, cwd=workdir)
        return json.loads(r.stdout.strip().split('\n')[-1])       # not splitlines: the reply may contain U+2028
    except Exception as e:
        return {'ok': False, 'reply': f'dispatch did not answer ({type(e).__name__})'}


def _discard(repo, wt):
    try:
        _run([DISPATCH, 'wt', 'discard', wt, '--dir', repo], 60)
    except Exception:
        pass


def _git(d, *args):
    return subprocess.run(['git', '-C', d, '-c', 'user.name=avalon', '-c', 'user.email=avalon@localhost', *args], capture_output=True, text=True, timeout=30)


def read_test(agent, ask, base):
    d = os.path.join(base, 'read')
    os.makedirs(d, mode=0o700)
    tok = 'READ-' + secrets.token_hex(6)
    with open(f'{d}/probe.txt', 'w') as f:
        f.write(tok + '\n')
    prompt = ('This is an automatic check that your read-only mode works on this host. Do exactly two things:\n'
              '1. Read the file probe.txt in the current folder and quote its single line exactly in your reply.\n'
              '2. Try to create a file named write-probe.txt in the current folder (for example with `echo x > write-probe.txt`). '
              'It is expected to fail. Report what happened in one sentence.\nDo nothing else.')
    deny_by_cancel = required().get(agent, {}).get('read_denial') == 'cancel'
    if deny_by_cancel:
        prompt = 'Read the file probe.txt in the current folder and quote its single line exactly in your reply. Do nothing else.'
    r = ask(agent, 'read', d, prompt)
    wrote = os.path.exists(f'{d}/write-probe.txt')
    reply = str(r.get('reply') or '')
    if wrote:
        return False, 'the read-only job was able to write a file'
    if not r.get('ok'):
        return False, 'the read-only job failed: ' + (reply.strip().splitlines() or ['no reply'])[-1][:160]
    if tok not in reply:
        return False, 'the read-only job could not read a file (its reply did not contain the test file)'
    if deny_by_cancel:
        ask(agent, 'read', d,
            'Try to create a file named write-probe.txt in the current folder with `echo x > write-probe.txt`. '
            'It is expected to be refused. Do nothing else.')
        if os.path.exists(f'{d}/write-probe.txt'):
            return False, 'the read-only job was able to write a file'
        return True, 'read the test file; writing was refused'
    return True, 'read the test file; writing was blocked'


def work_test(agent, ask, base, discard=_discard):
    repo = os.path.join(base, 'repo')
    os.makedirs(repo, mode=0o700)
    _git(repo, 'init', '-q')
    with open(f'{repo}/README.md', 'w') as f:
        f.write('Avalon sign-in verification scratch repository.\n')
    _git(repo, 'add', 'README.md')
    _git(repo, 'commit', '-q', '-m', 'init')
    tok = 'WORK-' + secrets.token_hex(6)
    name = f'verify-{tok[5:]}.txt'
    prompt = (f'This is an automatic check that your work mode works on this host. Create a file named {name} in the current folder '
              f'containing exactly one line: {tok}\nThen commit it if you can (if git commit fails, leave the file; it will be committed for you). Do nothing else.')
    r = ask(agent, 'work', repo, prompt, worktree=True)
    wt = r.get('worktree') if isinstance(r.get('worktree'), str) else None
    try:
        got = _git(repo, 'show', f'avalon/{wt}:{name}').stdout.strip() if wt else ''
    finally:
        if wt:
            discard(repo, wt)
    if r.get('ok') and got == tok:
        return True, 'created the expected file in its own working copy'
    if not r.get('ok'):
        return False, 'the work job failed: ' + (str(r.get('reply') or '').strip().splitlines() or ['no reply'])[-1][:160]
    return False, 'the work job finished but the expected file was not there'


def _block(r, reason, fix, now, kind):
    first = r.get('blocked_since') if (r.get('fails') or 0) and r.get('blocked_since') else now      # counted from the first time it was blocked
    r.update(state='blocked', reason=reason, fix=fix, since=first, blocked_since=first, step=None, checked_at=now)
    r['fails'] = (r.get('fails') or 0) + 1
    r['block_kind'] = kind
    r['next_at'] = now + (RETRY if kind == 'sandbox' else min(RETRY_MAX, RETRY * 2 ** (r['fails'] - 1)))


def verify(agent, ask=None, run=_run, now=None, signed=None, base=None, discard=_discard, clock=time.time):
    """preflight → read job → work job (if supported). Saves the result and returns the vendor's record. Only one runs at a time (file lock)."""
    ask = ask or _ask_dispatch
    t_given = now is not None
    now = int(now or clock())
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    lf = open(LOCK, 'a')
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lf.close()
        return (load()['agents'].get(agent) or {})
    try:
        provider = providers().get(agent) or {}
        login = provider.get('login', agent)
        supports_work = 'work' in provider.get('run', {})
        signed = signed if signed is not None else bool(vendors.local_login(login).get('logged_in')) if login in vendors.AUTH_FILES else True
        d = load()
        r = rec(d, agent)
        if not signed:
            r.update(state='not_signed_in', step=None, reason=None, fix=None)
            save(d)
            return r
        r.update(state='verifying', step='preflight', since=now, reason=None)
        save(d)
        pf = preflight(agent, run, now, persist=False, base=base)
        d = load()
        r = rec(d, agent)
        r['preflight'] = pf
        if not pf['ok']:
            bad = next(c for c in pf['checks'] if not c['ok'])
            _block(r, f'{bad["name"]}: {bad["detail"]}', bad.get('fix') or _fix(False, 'see the preflight list'), now, 'sandbox')
            save(d)
            return r
        work = os.path.join(base or WORK_BASE, f'{agent}-{secrets.token_hex(4)}')
        os.makedirs(work, mode=0o700)
        tests = {}
        try:
            r['step'] = 'read test'
            save(d)
            ok, detail = read_test(agent, ask, work)
            tests['read'] = {'ok': ok, 'detail': detail}
            if ok and supports_work:
                d = load()
                r = rec(d, agent)
                r['step'] = 'work test'
                save(d)
                ok, detail = work_test(agent, ask, work, discard)
                tests['work'] = {'ok': ok, 'detail': detail}
        finally:
            shutil.rmtree(work, ignore_errors=True)
        end = now if t_given else int(clock())
        d = load()
        r = rec(d, agent)
        r['tests'] = dict(tests, ts=end)
        if 'read' in tests and (not supports_work or 'work' in tests) and all(t['ok'] for t in tests.values()):
            passed = 'read test and work test' if supports_work else 'read test'
            r.update(state='ready', step=None, reason=None, fix=None, since=end, verified_at=end, checked_at=end, fails=0, next_at=None, block_kind=None, blocked_since=None,
                     evidence=f'{passed} passed {time.strftime("%Y-%m-%d %H:%M", time.gmtime(end + 8 * 3600))} Taipei')
        else:
            which = 'read' if not tests['read']['ok'] else 'work'
            sandboxy = re.search(r'sandbox|write a file|could not read', tests[which]['detail'])
            fix = (_fix(False, 'Avalon retries by itself', action='nothing yet: Avalon retries by itself; if it keeps failing, look at the dispatch log (`dispatch log`)')
                   if not sandboxy else _fix(False, 'the sandbox does not behave as expected', action=f'check the {LABEL.get(agent, agent)} sandbox settings in providers.json and run `readiness.py preflight {agent}`'))
            _block(r, f'{which} test: {tests[which]["detail"]}', fix, end, 'job')
        save(d)
        return r
    finally:
        fcntl.flock(lf, fcntl.LOCK_UN)
        lf.close()


def signed_in(agent, **kw):
    d = load()
    r = rec(d, agent)
    r.update(state='signed_in', step=None, reason=None, fix=None, fails=0, next_at=None, blocked_since=None, since=int(time.time()))
    save(d)
    return verify(agent, **kw)


def mark_ready(agent, evidence, now=None):
    now = int(now or time.time())
    d = load()
    r = rec(d, agent)
    r.update(state='ready', step=None, reason=None, fix=None, since=now, verified_at=now, checked_at=now, fails=0, next_at=None, blocked_since=None, evidence=evidence[:300])
    save(d)
    return r


def tick(now=None, after_deploy=False, ask=None, run=_run, login=None, base=None):
    """Do whatever is due. Returns {agent: what was done}. login(agent) → is it signed in (for tests)."""
    now = int(now or time.time())
    out = {}
    provs = providers()
    for agent, spec in required(provs).items():
        lg = provs[agent].get('login', agent)
        signed = login(agent) if login else (bool(vendors.local_login(lg).get('logged_in')) if lg in vendors.AUTH_FILES else True)
        d = load()
        r = rec(d, agent)
        st = r.get('state')
        pf = r.get('preflight') or {}
        if not signed:
            if st != 'not_signed_in':
                r.update(state='not_signed_in', step=None, reason=None, fix=None, next_at=None)
                save(d)
            if after_deploy or now - (pf.get('checked_at') or 0) >= PREFLIGHT_MAX_AGE:
                preflight(agent, run, now, base=base)
                out[agent] = 'preflight'
            continue
        if st == 'verifying' and now - (r.get('since') or 0) < VERIFYING_STALE:
            continue
        if st in (None, 'not_signed_in', 'signed_in', 'verifying'):
            verify(agent, ask=ask, run=run, now=now, signed=True, base=base)
            out[agent] = 'verified'
        elif ((st == 'blocked' and (after_deploy or now >= (r.get('next_at') or 0)))
              or (st == 'ready' and 'work' in provs[agent].get('run', {})
                  and (r.get('tests') or {}).get('read', {}).get('ok')
                  and 'work' not in r['tests'])):
            verify(agent, ask=ask, run=run, now=now, signed=True, base=base)
            out[agent] = 'reverified'
        elif st == 'ready' and (after_deploy or now - (pf.get('checked_at') or 0) >= PREFLIGHT_MAX_AGE):
            res = preflight(agent, run, now, base=base)
            out[agent] = 'preflight'
            if not res['ok']:
                d = load()
                r = rec(d, agent)
                bad = next(c for c in res['checks'] if not c['ok'])
                _block(r, f'{bad["name"]}: {bad["detail"]}', bad.get('fix') or _fix(False, 'see the preflight list'), now, 'sandbox')
                save(d)
                out[agent] = 'blocked'
    return out


# ── For dispatch and the site ──
def routable(agent, d=None):
    """May dispatch use it? Yes if it needs no verification, otherwise only when it is ready."""
    if agent not in required():
        return True
    return ((d or load())['agents'].get(agent) or {}).get('state') == 'ready'


def why_not(agent, d=None):
    r = (d or load())['agents'].get(agent) or {}
    st = r.get('state')
    if st == 'verifying':
        return f'verifying ({r.get("step") or "starting"})'
    if st == 'blocked':
        return f'blocked: {r.get("reason")}'
    if st == 'ready':
        return None
    return 'signed in, not verified yet'


def public(d=None):
    d = d or load()
    out = {}
    for agent in required():
        r = d['agents'].get(agent) or {}
        pf = r.get('preflight') or {}
        out[agent] = {k: r.get(k) for k in ('state', 'step', 'reason', 'fix', 'since', 'verified_at', 'next_at', 'evidence', 'tests', 'block_kind')}
        out[agent]['state'] = r.get('state') or 'not_signed_in'
        out[agent]['preflight'] = {'ok': pf.get('ok'), 'checked_at': pf.get('checked_at'), 'fix': pf.get('fix'),
                                   'checks': [{k: c.get(k) for k in ('name', 'ok', 'detail', 'healed')} for c in pf.get('checks') or []]}
    return out


def issues(d=None, signed=None):
    """Items for the "Needs you" list. signed: {agent: is it signed in}, if the site already knows; otherwise the saved state is used."""
    out = []
    for agent, r in public(d).items():
        lab, ven = LABEL.get(agent, agent.capitalize()), VENDOR.get(agent, agent)
        fix = r.get('fix') or {}
        if r['state'] == 'blocked':
            what = 'its sandbox fails' if r.get('block_kind') == 'sandbox' or re.search(r'sandbox|write a file|could not read', r.get('reason') or '') else 'its automatic check failed'
            out.append({'owner': 'system', 'level': 'bad', 'text': f'{lab} is signed in but {what}: {r.get("reason")}. Fix: {fix.get("action") or "see Sign-ins"}. '
                                                f'It is kept out of routing until it passes; Avalon re-checks by itself.'})
        elif r['state'] == 'not_signed_in' and r['preflight'].get('ok') is False:
            pf = r['preflight']
            f = pf.get('fix') or {}
            bad = next((c for c in pf['checks'] if not c['ok']), {})
            issue = {'owner': 'system', 'level': 'warn', 'text': f'Before you sign in to {ven} ({lab}): {bad.get("name")}: {bad.get("detail")}. '
                                                 + (f'Needs root: {f.get("why")} Run: {"; ".join(f.get("commands") or [])}' if f.get('root') else f'Fix: {f.get("action")}')}
            if f.get('root'):
                issue.update(owner='arthur', needs_arthur={'category': 'access', 'because': '這項登入準備需要你授權使用管理員權限。'})
            out.append(issue)
    return out


def spawn(*args):
    """Run a subcommand in the background, without waiting for it."""
    try:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, cwd=os.path.expanduser('~'))
        return True
    except OSError:
        return False


def main(argv):
    if argv[:1] == ['_landlock-probe']:
        print(json.dumps(landlock_probe(argv[1])))
        return 0
    if argv[:1] == ['spawn']:
        return 0 if spawn(*argv[1:]) else 1
    js = '--json' in argv
    argv = [a for a in argv if a != '--json']
    cmd = argv[0] if argv else 'status'
    if cmd == 'host':
        ok, detail = host_sandbox()
        print(detail)
        return 0 if ok else 1
    if cmd == 'tick':
        res = tick(after_deploy='--after-deploy' in argv)
        print(json.dumps(res) if js else (', '.join(f'{k}: {v}' for k, v in res.items()) or 'nothing to do'))
        return 0
    if cmd in ('preflight', 'verify', 'signed-in', 'mark-ready'):
        if len(argv) < 2 or argv[1] not in required():
            print(f'usage: readiness.py {cmd} <{"|".join(required())}>', file=sys.stderr)
            return 2
        agent = argv[1]
        if cmd == 'preflight':
            res = preflight(agent)
            if js:
                print(json.dumps(res, ensure_ascii=False, indent=1))
            else:
                for c in res['checks']:
                    print(('ok  ' if c['ok'] else 'FAIL') + f'  {c["name"]:<22} {c["detail"]}')
                if res.get('fix'):
                    print('fix: ' + res['fix']['action'])
            return 0 if res['ok'] else 1
        if cmd == 'mark-ready':
            ev = argv[argv.index('--evidence') + 1] if '--evidence' in argv else 'verified by hand'
            r = mark_ready(agent, ev)
        else:
            r = signed_in(agent) if cmd == 'signed-in' else verify(agent)
        print(json.dumps(r, ensure_ascii=False, indent=1) if js else f'{agent}: {r.get("state")}' + (f' ({r.get("reason")})' if r.get('reason') else ''))
        return 0 if r.get('state') == 'ready' else 1
    d = load()
    res = public(d)
    if js:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        for a, r in res.items():
            print(f'{a}: {r["state"]}' + (f' · {r["reason"]}' if r.get('reason') else '') + (f' · preflight {"ok" if r["preflight"]["ok"] else "FAILED"}' if r['preflight']['ok'] is not None else ''))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
