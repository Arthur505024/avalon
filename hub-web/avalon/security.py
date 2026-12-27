"""Watches the basic security of the host and keeps the baseline of reviewed files."""
import glob
import os
import subprocess
import sys
import time

from avalon.config import AUDIT, CORE, INTEGRITY, STATE_DIR, TALK
from avalon.util import _write_json_atomic, read_json


# ── Basic security: only detect and show, never restrict, so that automatic development is not stopped ──
WATCH_GLOBS = ['~/.bashrc', '~/.profile', '~/.local/bin/xdg-open', '~/.config/systemd/user/*.service', '~/.config/systemd/user/*.timer',
               '~/.gemini/GEMINI.md', f'{CORE}/.claude/settings.json', f'{CORE}/CLAUDE.md', f'{CORE}/AGENTS.md', f'{CORE}/AGENTS-BASE.md',
               f'{CORE}/policies/*.md', f'{CORE}/skills/dispatch/dispatch', f'{CORE}/skills/dispatch/providers.json',
               f'{CORE}/skills/agent-logins/*', f'{CORE}/skills/screen/open', f'{CORE}/skills/screen/screen.sh',
               f'{CORE}/skills/vault/vault', f'{CORE}/hub-web/server.py', f'{CORE}/hub-web/access.py',
               f'{CORE}/hub-web/avalon/*.py']
_sec = {'t': 0, 'v': None}


def _hashes():
    import hashlib
    out = {}
    for g in WATCH_GLOBS:
        for p in sorted(glob.glob(os.path.expanduser(g))):
            try:
                if os.path.isfile(p):
                    out[p] = hashlib.sha256(open(p, 'rb').read()).hexdigest()[:16]
            except OSError:
                pass
    return out


def security():
    """Every 5 minutes: (1) files that privileged programs run or read, against the last review; (2) changed permissions; (3) use of root."""
    if _sec['v'] and time.time() - _sec['t'] < 300:
        return dict(_sec['v'], perms=perms_now())
    cur, base = _hashes(), read_json(INTEGRITY)
    if base is None:
        base = {'reviewed_at': int(time.time()), 'files': cur}
        _write_json_atomic(INTEGRITY, base)
    b = base.get('files', {})
    # Files in the core folder: a change that is committed to git is explained (one can see who made it), so the baseline is updated by itself
    auto = False
    for p in list(cur):
        if p.startswith(CORE + '/') and cur[p] != b.get(p):
            try:
                rel = os.path.relpath(p, CORE)
                st_ = subprocess.run(['git', '-C', CORE, 'status', '--porcelain', '--', rel], capture_output=True, text=True, timeout=10)
                tracked = subprocess.run(['git', '-C', CORE, 'ls-files', '--error-unmatch', '--', rel], capture_output=True, timeout=10).returncode == 0
                if st_.returncode == 0 and not st_.stdout.strip() and tracked:
                    b[p] = cur[p]
                    auto = True
            except Exception:
                pass
    if auto:
        base['files'] = b
        _write_json_atomic(INTEGRITY, base)
    changed = sorted([p for p in cur if p in b and cur[p] != b[p]] + [p for p in cur if p not in b] + [p for p in b if p not in cur])
    home = os.path.expanduser('~')
    ra = read_json('/var/lib/avalon/root-activity.json') or {}
    _sec.update(t=time.time(), v={'changed': [p.replace(home, '~').replace(CORE, 'core') for p in changed], 'reviewed_at': base.get('reviewed_at'),
                                  'watched': len(cur), 'root': ra})
    return dict(_sec['v'], perms=perms_now())


_perms = {'t': 0.0, 'v': []}


def perms_now():
    """Permissions are not part of the 5-minute cache (one find takes some tens of milliseconds): computed again after at most 30 seconds.
    Group-writable files in the shared folder (the agents' tools create them as 664) are fixed at once if this account owns them, and recorded
    as fixed; only what cannot be fixed turns the light red."""
    if time.time() - _perms['t'] < 30:
        return _perms['v']
    perms = []
    try:
        orchestration = os.path.join(CORE, 'orchestration')
        if orchestration not in sys.path:
            sys.path.insert(0, orchestration)
        import fixperms
        res = fixperms.fix()
        if res['fixed']:
            fixperms.record(len(res['fixed']))
        if res['remaining']:
            whys = sorted({w for _, w in res['remaining']})
            perms.append(f'{len(res["remaining"])} file(s) in the shared folder are writable by other agents and could not be fixed automatically ({"; ".join(whys)[:160]})')
        elif not res['complete']:
            perms.append('Permission scan did not finish')
    except Exception:
        perms.append('Permission scan did not finish')
    home = os.path.expanduser('~')
    for p in [f'{home}/.config/hub/credentials/claude-oauth-token', f'{home}/.gemini/antigravity-cli/antigravity-oauth-token',
              f'{home}/.config/hub/vault.key', f'{home}/.local/share/avalon/vault', f'{STATE_DIR}/vault-access.jsonl', AUDIT, TALK]:
        try:
            if os.stat(p).st_mode & 0o077:
                perms.append(f'{os.path.basename(p)} is readable by other accounts')
        except OSError:
            pass
    _perms.update(t=time.time(), v=perms)
    return perms


def act_security_reviewed(who, b):
    cur = _hashes()
    _write_json_atomic(INTEGRITY, {'reviewed_at': int(time.time()), 'by': who, 'files': cur})
    _sec['t'] = 0
    return f'Marked {len(cur)} watched files as reviewed', {'files': len(cur)}
