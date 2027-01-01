"""OS sandboxes for builders: one entry for all kinds; returns the wrapped command and whether it really applied. Called by dispatch.

  wrap(kind, cmd, workdir, rules) -> Wrapped(cmd, applied, detail)
    kind 'bwrap': claude_sandbox.wrap (vendor in rules: whose settings folder comes back, default claude). Else applied=False, reason in detail
  applied not True, for any kind (or the landlock post_check fails): dispatch fails the job, drops its result, pauses the vendor for 24 hours
    kind 'seatbelt': the macOS counterpart (mac_sandbox.py). Not written in providers.json: on macOS os_kind turns read and work of Claude into it.
                  It is tried before every job and refused before any quota is spent, so there is no 24-hour pause: repair it and start again
    kind 'none': cmd as it was, applied='n/a'
    kind 'vendor_native': the sandbox of codex / grok itself (--sandbox <mode>; a conductor uses the profile avalon-conductor).
                  rules: vendor, mode (read/work), conductor, home, state, codex_home. An expected flag is missing: applied=False
    kind 'landlock_verified': grok (Landlock), same command as vendor_native; afterwards post_check(stderr) must confirm that it applied,
                  else the guard_* functions pause read / work of the vendor for 24 hours
  work jobs of codex / grok: dispatch wraps their own sandbox once more with kind 'bwrap' (hides keys, state and other sign-ins);
                  if that outer layer does not open, only work of the vendor is paused (work_key of the guard), read goes on
    other kinds: ValueError
  rules now reads home and bwrap (optional, default as in claude_sandbox).
  applied=True for 'bwrap' only means wrapped: dispatch opens it once before the job (claude_sandbox.preflight) and checks the job itself
                  with bwrap_start_error; either one failing pauses the vendor like applied=False
"""
import os
import sys
from collections import namedtuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import claude_sandbox  # noqa: E402
import mac_sandbox  # noqa: E402
import json  # noqa: E402
import time  # noqa: E402
from pathlib import Path  # noqa: E402
import vendors  # noqa: E402  (also puts orchestration on sys.path)
import conductor_ledgers  # noqa: E402

Wrapped = namedtuple('Wrapped', 'cmd applied detail')
NA = 'n/a'


def _bwrap(cmd, workdir, rules):
    bwrap = rules.get('bwrap') or claude_sandbox.find_bwrap()
    out = claude_sandbox.wrap(cmd, workdir, rules.get('home'), bwrap, rules.get('vendor') or 'claude')
    if out is not None:
        return Wrapped(out, True, 'bwrap')
    why = 'bwrap not found' if not bwrap else f'workdir missing: {workdir!r}'
    return Wrapped(list(cmd), False, why)


def _seatbelt(cmd, workdir, rules):
    try:
        out = mac_sandbox.wrap(cmd, workdir, rules.get('mode') or 'work', rules.get('home'), files=rules.get('files') or ())
    except (mac_sandbox.SandboxError, OSError) as e:
        return Wrapped(list(cmd), False, str(e) if isinstance(e, mac_sandbox.SandboxError) else type(e).__name__)
    return Wrapped(out, True, 'seatbelt')


OS_BOXES = ('bwrap', 'seatbelt')        # those that Avalon itself puts around the whole process


def os_kind(kind, claude, system=None):
    """Kind from providers.json -> kind on this machine. On macOS Claude is wrapped for read too: on a personal computer, reading is the risk. The other
    tools that rely on Avalon's bwrap (Gemini, Claude via Antigravity) have no sandbox there: 'none', which refuses their write jobs."""
    if (system or sys.platform) != 'darwin':
        return kind
    return 'seatbelt' if claude else 'none' if kind == 'bwrap' else kind


def _none(cmd, workdir, rules):
    return Wrapped(list(cmd), NA, 'no sandbox')


CONDUCTOR_STATE_DIRS = ('dispatch-active', 'dispatch-runtime', 'nightly', 'usage', 'wt-active')
CONDUCTOR = 'avalon-conductor'
# --sandbox mode of each vendor for read / work (must match `run` in providers.json)
NATIVE_MODES = {'codex': {'read': 'read-only', 'work': 'workspace-write'},
                'grok': {'read': 'read-only', 'work': 'workspace'}}
GUARD_SECONDS = 86400


def codex_conductor_args(home, state, codex_home=None):
    """Named profile for a codex conductor instead of --sandbox: may write some state folders, cannot read credentials, has no network."""
    home = Path(home)
    deny = {home / '.config/hub/credentials', home / '.codex/auth.json', home / '.ssh',
            Path(codex_home or home / '.codex').absolute() / 'auth.json'}
    filesystem = {f'{state}/{name}': 'write' for name in (*CONDUCTOR_STATE_DIRS, conductor_ledgers.LEDGER_DIR)}
    filesystem.update({str(path): 'none' for path in sorted(deny)})
    rules = ', '.join(f'{json.dumps(path)} = {json.dumps(access)}' for path, access in filesystem.items())
    return ['--ask-for-approval', 'never', '-c', f'default_permissions="{CONDUCTOR}"',
            '-c', f'permissions.{CONDUCTOR}.extends=":workspace"',
            '-c', f'permissions.{CONDUCTOR}.filesystem={{ ' + rules + ' }',
            '-c', f'permissions.{CONDUCTOR}.network.enabled=false']


def _native_check(vendor, mode, conductor, cmd):
    """→ None if the expected flags are there, otherwise what is missing."""
    if vendor == 'codex' and conductor:
        if '--sandbox' in cmd:
            return 'codex conductor must not carry --sandbox'
        return None if f'default_permissions="{CONDUCTOR}"' in cmd else f'{CONDUCTOR} profile missing'
    want = CONDUCTOR if conductor else NATIVE_MODES[vendor][mode]
    if '--sandbox' not in cmd or cmd.index('--sandbox') + 1 >= len(cmd):
        return '--sandbox missing'
    got = cmd[cmd.index('--sandbox') + 1]
    return None if got == want else f'--sandbox {got!r}, expected {want!r}'


def _vendor_native(cmd, workdir, rules):
    vendor, mode, conductor = rules.get('vendor'), rules.get('mode'), bool(rules.get('conductor'))
    if vendor not in NATIVE_MODES or mode not in NATIVE_MODES[vendor]:
        raise ValueError(f'vendor_native: unknown vendor/mode {vendor!r}/{mode!r}')
    out = list(cmd)
    if conductor and '--sandbox' in out:
        i = out.index('--sandbox')
        if vendor == 'codex':       # a named profile: with --sandbox, codex would pick another policy
            del out[i:i + 2]
            out[1:1] = codex_conductor_args(rules.get('home') or Path.home(), rules['state'], rules.get('codex_home'))
        elif i + 1 < len(out):
            out[i + 1] = CONDUCTOR
    why = _native_check(vendor, mode, conductor, out)
    return Wrapped(out, why is None, why or f'{vendor} --sandbox')


def _landlock_verified(cmd, workdir, rules):
    got = _vendor_native(cmd, workdir, {'vendor': 'grok', **rules})
    return got._replace(detail=got.detail if not got.applied else 'landlock (verify with post_check)')


def post_check(stderr):
    """After a landlock_verified run: stderr says that the sandbox was not applied → (False, reason); otherwise (True, 'landlock')."""
    m = vendors.SANDBOX_NOT_APPLIED.search(stderr or '')
    return (False, f'sandbox not applied: {m.group(0)}') if m else (True, 'landlock')


def bwrap_start_error(code, stdout, stderr):
    """After a run inside bwrap: the reason if bwrap itself did not start (exit 1, no output, nothing but its own messages), otherwise None."""
    lines = [x.strip() for x in (stderr or '').splitlines() if x.strip()]
    if code != 1 or (stdout or '').strip() or not lines or not all(x.startswith('bwrap: ') for x in lines):
        return None
    return lines[-1][:300]


def guard_blocked(guard, agent, now=None, verifying=False):
    """The 24-hour pause of read_guard: no jobs for a day after a sandbox was not applied (the verification itself may retry)."""
    failed = ((guard or {}).get(agent) or {}).get('failed_at') or 0
    return not verifying and (now or time.time()) - failed < GUARD_SECONDS


def work_key(agent):
    """Name of the pause when the outer sandbox does not open: it stops only work of this vendor, not read."""
    return f'{agent}:work'


def guard_fail(guard, agent, now=None):
    """A sandbox was not applied: note the time for this vendor (guard_blocked then pauses it for 24 hours) and return the new dict."""
    return {**(guard or {}), agent: {'failed_at': int(now or time.time())}}


def guard_lift(guard, agent, started=None):
    """The sandbox was applied: end the pause and return the new dict. A pause noted since `started` (start of this job) is newer news and stays."""
    g = dict(guard or {})
    if started is None or ((g.get(agent) or {}).get('failed_at') or 0) < int(started):
        g.pop(agent, None)
    return g


def guard_update(guard, agent, stderr, now=None, started=None):
    """Update read_guard from post_check. Returns (new dict, applied)."""
    ok = post_check(stderr)[0]
    if not ok:
        return guard_fail(guard, agent, now), ok
    return guard_lift(guard, agent, started), ok


KINDS = {'bwrap': _bwrap, 'seatbelt': _seatbelt, 'none': _none, 'vendor_native': _vendor_native, 'landlock_verified': _landlock_verified}


def wrap(kind, cmd, workdir, rules=None):
    if kind not in KINDS:
        raise ValueError(f'unknown sandbox kind: {kind!r} (known: {", ".join(sorted(KINDS))})')
    return KINDS[kind](cmd, workdir, dict(rules or {}))
