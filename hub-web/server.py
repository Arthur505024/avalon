#!/usr/bin/env python3
"""The site: shows the state of Avalon and takes the owner's actions.

Listens only on 127.0.0.1. From outside it is reached through a Cloudflare Tunnel with Access, for the owner only.
Runs as the account that Avalon is installed under and reads the shared state files.
  GET /            the page
  GET /api/state   the whole state (JSON)
"""
import base64
import ctypes
import datetime
import errno
import fcntl
import grp
import hashlib
import hmac
import http.client
import json
import os
import re
import threading
import shutil
import signal
import socket
import subprocess
import time
import urllib.request
import glob
import sys
import traceback
from http.server import BaseHTTPRequestHandler

from avalon.config import CORE

# Code comes from this work copy; data at run time still comes from the paths in config.
SOURCE_ROOT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
_source_paths = [os.path.join(SOURCE_ROOT, 'orchestration'), os.path.join(SOURCE_ROOT, 'skills', 'dispatch')]
sys.path[:] = _source_paths + [path for path in sys.path if path not in _source_paths]
_runtime_orchestration = os.path.join(CORE, 'orchestration')
if _runtime_orchestration not in sys.path:
    # If this path is missing, older versions of heal / improve put it first.
    sys.path.append(_runtime_orchestration)

import access
import activity
import paths as host_paths  # noqa: E402  where all host paths come from (state paths are looked up when used)
import conductor_ledgers
import goals_talk
import language
import decide as brain
import quest_detail
import model_matrix
import owner_wait
import quest_options
import quest_requests
import quota_view
from projects import DEFAULT as DEFAULT_PROJECT
from avalon import api_tokens, api_v1, decisions, design_preview, edition, local_session, page_cache, perf, request_limits, rule_proposals, rules_matrix, selfimprove, ui_routes
import i18n as web_i18n
from i18n import switch as lang_switch
from avalon.config import (  # noqa: E402  paths and constants
    HOST, PORT, ROOT, HERE, TZ, SETTINGS_FILE, SCREEN_PROFILE, VNC_SOCK, CRED_REGISTRY,
    HELPERS_FILE, VAULT, PROPOSALS_FILE, HUB_LOGINS, NIGHTLY_DIR, ORIGIN,
    TEST_MODE, STATE_DIR, AUDIT, BACKLOG, MEM_DIR, TALK, DISPATCH, UPLOADS, ARCHIVE_FILE,
    QUEUE_EVENTS, SIGNIN_DIR, HUB_LOGINS_CMD, TOOLS_BIN)
SITE_HOST = ORIGIN.split('://', 1)[-1].rstrip('/').lower()     # host name (with port) of the real site; the address is only in avalon/config.py
from avalon.devices import (
    _dev_lock, _dev_seen, _read_devices, device_key, devices_public, note_device, parse_ua,
)
from avalon.edition import host_stats
from avalon.metrics import metrics_text as _metrics_text_raw
from avalon.schedules import SCHEDULES
from avalon.security import act_security_reviewed, security
from avalon.selfheal import (
    HEALING_LABEL, HEAL_GAP, HEAL_MAX, HEAL_UNITS, _heal, _heal_gaveup, _healed,
    _healed_add, _healed_lock, _sched, _unit_active, healed_recent, healing_now,
    incidents_state, schedules, self_heal,
)
from avalon.selfimprove import (
    _improve_cache, _improve_mod, _improve_proc, _proposal_log, _proposal_set,
    act_checks_run, act_improve_dismiss,
)
from avalon.signin_kinds import SIGNIN_KINDS
from avalon import guided_signin, preload, signin_auto
from avalon.util import _state_cache as _cache
from avalon.util import (
    Bad, _ps_rows, _rotate_jsonl, _text, _write_json_atomic, audit, parse_status_board, parse_time, read_json,
)
vault_status, act_vault_put, act_vault_rollback, act_vault_meta, act_vault_remove = edition.vault_api()     # stubs when the tree has no vault

IMPROVE = os.path.join(SOURCE_ROOT, 'orchestration', 'improve.py')
selfimprove.IMPROVE = IMPROVE

PWA_FILES = {   # files for "add to home screen": no sign-in needed, may be cached
    '/manifest.webmanifest': ('manifest.webmanifest', 'application/manifest+json'),
    '/icon.svg': ('icon.svg', 'image/svg+xml'),
    '/icon-192.png': ('icon-192.png', 'image/png'),
    '/icon-512.png': ('icon-512.png', 'image/png'),
}

HOST_LIST = 'orchestration/schedules_host.json'     # this host's own list (private): "services" = [[name, "unit" | "http", unit or address], ...]


def host_services():
    """Services outside Avalon that this site watches; none without the private file. What install.sh creates is in the schedule list (avalon/schedules.py)."""
    own = read_json(os.path.join(SOURCE_ROOT, HOST_LIST)) if edition.served_source(HOST_LIST) else None
    rows = own.get('services') if isinstance(own, dict) else None
    return [r for r in rows if isinstance(r, list) and len(r) == 3 and r[1] in ('unit', 'http')] if isinstance(rows, list) else []


def antigravity_daemon_accounts():
    """Accounts that run the remote service of Antigravity."""
    return {u for u, _, args in _ps_rows() if 'agy remote-control serve' in args}


def gemini_busy_accounts():
    """Accounts where Gemini (agy) is working now: the process list has an agy that is not the permanent remote service."""
    return {u for u, comm, args in _ps_rows() if comm == 'agy' and 'remote-control' not in args and ' models' not in args}


def remote_control_accounts():
    """Accounts with a connected claude remote-control (really connected only if a child process has --sdk-url)."""
    return {u for u, _, args in _ps_rows() if '--sdk-url' in args}


def busy(agent):
    """State that the agent reports in status/<agent>.state (busy / idle); None if there is no file."""
    p = f'{host_paths.STATUS}/{agent}.state'
    try:
        return open(p).read().strip() == 'busy' and time.time() - os.path.getmtime(p) < 1800
    except OSError:
        return None


def check_service(kind, target):
    if kind == 'unit':
        try:
            r = subprocess.run(['systemctl', 'is-active', target], capture_output=True, text=True, timeout=5)
            state = r.stdout.strip()
        except Exception:
            state = 'unknown'
        return {'ok': state == 'active', 'detail': {'active': 'Running', 'inactive': 'Stopped', 'failed': 'Failed'}.get(state, state)}
    try:
        with urllib.request.urlopen(target, timeout=4) as r:
            return {'ok': r.status < 500, 'detail': f'HTTP {r.status}'}
    except Exception as e:
        return {'ok': False, 'detail': type(e).__name__}


def local_llm():
    try:
        with urllib.request.urlopen('http://127.0.0.1:11434/api/ps', timeout=3) as r:
            models = json.load(r).get('models', [])
        return [m.get('name') for m in models]
    except Exception:
        return None


_llm_models_cache = {'t': 0.0, 'v': None}


def llm_models():
    now = time.time()
    if _llm_models_cache['v'] is not None and now - _llm_models_cache['t'] < 300:
        return _llm_models_cache['v']
    try:
        with urllib.request.urlopen('http://127.0.0.1:11434/api/tags', timeout=3) as r:
            res = [{'name': m.get('name'), 'gb': round(m.get('size', 0) / 1e9, 1)} for m in json.load(r).get('models', [])]
        _llm_models_cache.update(t=now, v=res)
        return res
    except Exception:
        return None


SETTINGS_DEFAULT = {'alert_week_pct': 80, 'alert_5h_pct': 90, 'burn_hours_before_reset': 12, 'burn_min_left_pct': 15, 'burn_auto': False, 'screen_idle_close_min': 30, 'improve_enabled': True}
SETTINGS_RANGE = {'alert_week_pct': (50, 100), 'alert_5h_pct': (50, 100), 'burn_hours_before_reset': (1, 72), 'burn_min_left_pct': (1, 90), 'screen_idle_close_min': (5, 240)}


def settings():
    return {**SETTINGS_DEFAULT, **{k: v for k, v in (read_json(SETTINGS_FILE) or {}).items() if k in SETTINGS_DEFAULT}}


def screen_browser_pids():
    """Main process of the browser on the virtual screen. Compared as text, because Chrome rewrites its command line into one string with spaces."""
    out = []
    try:
        entries = os.listdir('/proc')
    except FileNotFoundError:
        return out
    for pid in entries:
        if pid.isdigit():
            try:
                if os.stat(f'/proc/{pid}').st_uid != os.getuid():
                    continue
                cmd = open(f'/proc/{pid}/cmdline', 'rb').read().replace(b'\0', b' ').decode('utf-8', 'replace')
                exe = cmd.split(' ', 1)[0]
                if exe.endswith('/chrome') and f'--user-data-dir={SCREEN_PROFILE}' in cmd and ' --type=' not in cmd:
                    out.append(int(pid))
            except OSError:
                pass
    return out


def _fresh_quota_window(window, now):
    """If the reset time has passed and there is no newer reading, count the window as 0% used."""
    reset = window.get('resets_at') if window else None
    if isinstance(reset, (int, float)) and 0 < reset < now:
        return dict(window, used_pct=0, stale=True)
    return window


def _quota_pace(window, name, now):
    window = _fresh_quota_window(window, now) or {}
    if window.get('stale'):
        return None
    return brain.pace(window.get('used_pct', 0), window.get('resets_at'), name, now=now)


def burn_window(usage, cfg, tasks, now):
    """The weekly quota resets soon, some is left and cards are waiting: a good time to use it up. This only tells; it starts nothing."""
    sd = _fresh_quota_window((usage or {}).get('seven_day'), now) or {}
    if not sd.get('resets_at'):
        return None
    left = 100 - sd.get('used_pct', 0)
    opens_at = sd['resets_at'] - cfg['burn_hours_before_reset'] * 3600
    todo = len([t for t in tasks if t.get('status') == 'todo'])
    return {'opens_at': opens_at, 'resets_at': sd['resets_at'], 'left_pct': left, 'todo': todo,
            'open': not sd.get('stale') and now >= opens_at and left >= cfg['burn_min_left_pct']}


def gemini_usage():
    """Quota of Antigravity (read and saved by skills/dispatch), in the same format as Claude's."""
    j = read_json(f'{host_paths.STATE}/usage/antigravity.json')
    if not j:
        return None
    out = {'checked_at': j.get('checked_at')}
    for w in j.get('windows', []):
        if w.get('group') == 'gemini':
            ts = w.get('resets_at')
            out['five_hour' if w['name'].startswith('5h') else 'seven_day'] = {
                'used_pct': w.get('used_pct'), 'resets_at': ts,
                'resets_taipei': datetime.datetime.fromtimestamp(ts, TZ).strftime('%m/%d %H:%M') if ts else None}
    return out


def _plan_labels():
    """{vendor: {account, plan}}: account is the key in plans.json (a short alias, never an address or sign-in name), plan the declared plan."""
    try:
        import plans
        return {k: {'account': k, 'plan': (v.get('plan') or None)} for k, v in plans.table().items()}
    except Exception:
        traceback.print_exc()
        return {}


def credentials(agents, usage_all, now):
    """When each sign-in expires, without any credential content. From: the sign-in check of each environment (logins.json); the register of
    long-lived tokens (issued, expires, where used); the last time it worked."""
    out = []
    for a in agents:
        for p in a['providers']:
            prov = p['provider']
            verified = None
            if prov in ('codex', 'grok'):
                verified = p.get('verified_at')
            elif prov == 'antigravity' and p.get('logged_in'):
                verified = (usage_all.get('gemini') or {}).get('checked_at')
            elif prov == 'claude' and p.get('logged_in'):
                verified = (usage_all.get('claude') or {}).get('checked_at') if a['account'] in ('ubuntu',) else None
            exp = p.get('expires_ts')
            kind = ('Sign-in · renews on use · can be copied to other environments' if prov == 'antigravity'
                    else 'Full sign-in · needed for Remote Control' if prov == 'claude'
                    else 'Sign-in · renews itself when used · this environment only' if prov in ('codex', 'grok') else 'Sign-in')
            out.append({'provider': prov, 'environment': a['account'], 'agent': a['label'], 'kind': kind, 'account': p.get('account'),
                        'long_lived': prov == 'antigravity', 'logged_in': p.get('logged_in'),
                        'issued_at': None, 'expires_at': exp,
                        'days_left': None if not exp else round((exp - now) / 86400, 1), 'verified_at': verified})
    # Codex / Grok that never signed in get a row "Not signed in yet", so that Sign-ins has a button for them
    me = os.environ.get('USER', 'hub')
    for hp in hub_login_rows():
        if not any(c_['provider'] == hp['provider'] and c_['environment'] == me for c_ in out):
            out.append({'provider': hp['provider'], 'environment': me, 'agent': 'avalon', 'kind': 'Not signed in yet', 'account': None,
                        'long_lived': False, 'logged_in': None, 'pending': True, 'issued_at': None, 'expires_at': None, 'days_left': None, 'verified_at': None})
    # Long-lived tokens (from the register): one token used in several environments is one row
    for r in (read_json(CRED_REGISTRY) or {}).get('credentials', []):
        exp = r.get('expires_at')
        acct_ = next((c_['account'] for c_ in out if c_['provider'] == r.get('provider') and c_.get('account')), None)   # same account as sign-in
        out.append({'provider': r.get('provider'), 'environment': ', '.join(r.get('distributed_to') or [r.get('environment', '?')]),
                    'envs': r.get('distributed_to') or [], 'account': acct_, 'agent': None, 'kind': r.get('kind', 'Long-lived token'), 'long_lived': True, 'logged_in': True,
                    'issued_at': r.get('issued_at'), 'expires_at': exp,
                    'days_left': None if not exp else round((exp - now) / 86400, 1), 'verified_at': r.get('verified_at')})
    return out


def vendor_accounts(agents, usage_all):
    """A vendor can have several accounts (two Claude subscriptions, two Google accounts). Grouped by the short account name from the sign-in
    check: environments, plan and quota of each account. There is only one quota reading per vendor, shown at its first account; several
    accounts would need a reading each."""
    groups = {}
    for a in agents:
        for p in a['providers']:
            if not p.get('logged_in'):
                continue
            key = (p['provider'], p.get('account') or 'unknown')
            g = groups.setdefault(key, {'vendor': p['provider'], 'account': p.get('account') or 'unknown', 'org': p.get('org'),
                                        'plan': p.get('plan'), 'environments': [], 'quota': None})
            g['environments'].append(a['account'])
    seen = set()
    for g in groups.values():
        qk = {'claude': 'claude', 'antigravity': 'gemini'}.get(g['vendor'])
        if qk and qk not in seen:
            g['quota'] = usage_all.get(qk)
            seen.add(qk)
    return list(groups.values())


def act_claude_reset_used(who, b):
    """The owner used the manual reset on claude.ai and marks it here as used, so that there are no more reminders."""
    import resets
    kind = b.get('kind')
    try:
        r = resets.mark_used(kind, who)
    except ValueError as e:
        raise Bad(str(e))
    return f'Marked the {resets.LABEL[kind]} as used', {'kind': kind, 'expires': r.get('expires')}


_head_memo = {'t': 0.0, 'v': None}
_wt_diff_cache = {}   # (wid, head, main_head) -> (files_, summary_)


def _main_head():
    """Full sha of the local branch main (not of the HEAD that is checked out). Cached for 5 seconds; None, not cached, on failure."""
    now = time.time()
    if _head_memo['v'] and 0 <= now - _head_memo['t'] < 5:
        return _head_memo['v']
    try:
        r = subprocess.run(['git', '-C', CORE, 'rev-parse', 'refs/heads/main'], capture_output=True, text=True, timeout=10)
        v = r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        v = None
    _head_memo.update(t=now, v=v or None)
    return v or None


def worktrees():
    """Work copies that wait to be merged or discarded (avalon/wt-* branches made by dispatch --worktree)."""
    out = []
    main_head = _main_head()
    live = set()
    try:
        r = subprocess.run(['git', '-C', CORE, 'for-each-ref', '--format=%(refname:short)\t%(committerdate:unix)\t%(subject)\t%(objectname)', 'refs/heads/avalon/'],
                           capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return []
    except Exception:
        return []
    for line in r.stdout.splitlines():
        ref, ts, subj, head = (line.split('\t') + ['', '', ''])[:4]
        wid = ref.split('/')[-1]
        if not re.fullmatch(r'wt-[0-9a-f]{8}', wid):
            continue
        key = (wid, head, main_head)
        live.add(key)
        # dispatch still uses this copy (it holds the lock on the marker file): hide it, so that nobody presses Discard or Merge
        if _wt_active(wid):
            continue
        if main_head and key in _wt_diff_cache:
            files_, summary_ = _wt_diff_cache[key]
            out.append({'id': wid, 'head': head, 'ts': int(ts or 0), 'subject': subj[:160], 'files': list(files_), 'summary': summary_})
            continue
        ok = False
        try:
            dr = subprocess.run(['git', '-C', CORE, 'diff', '--stat', f'{main_head}...{head}' if main_head else f'HEAD...{ref}'], capture_output=True, text=True, timeout=10)
            if dr.returncode != 0:
                raise RuntimeError('git diff failed')
            st_ = dr.stdout.strip().splitlines()
            files_ = [l.split('|')[0].strip() for l in st_[:-1]][:12]
            summary_ = st_[-1].strip() if st_ else 'no changes'
            ok = True
        except Exception:
            files_, summary_ = [], 'diff unavailable'
        if ok and main_head:
            _wt_diff_cache[key] = (list(files_), summary_)
        out.append({'id': wid, 'head': head, 'ts': int(ts or 0), 'subject': subj[:160], 'files': files_, 'summary': summary_})
    for k in [k for k in _wt_diff_cache if k not in live]:
        _wt_diff_cache.pop(k, None)
    return out


_git_lock = threading.Lock()


def dispatch_activity(lines, directory, include_pid=False):
    out = []
    for line in lines:
        parts = line.split(None, 3)
        if len(parts) < 4 or not all(p.isdigit() for p in parts[:2]):
            continue
        pid, seconds, account, args = parts
        match = re.search(r'^(?:(?:\S*/)?python3(?:\.\d+)?\s+)?(?:\S*/)?dispatch ask ([\w.-]+)(?=\s|$)', args)
        if not match:
            continue
        job = activity.read(directory, int(pid)) if account == 'hub' else None
        if job is None:
            if activity.stale(directory, int(pid)):
                continue  # ended since ps ran, or the pid was used again
            # Jobs of an older version or another account show only in ps. Read only the short fields we know.
            job = {'what': 'job', 'agent': match[1], 'env': account, 'region': account}
            opt = re.match(r'(.*?)\s--(?:\s|$)', args[match.end():])
            if opt:
                for flag, key in (('from', 'frm'), ('kind', 'kind'), ('mode', 'mode'), ('request', 'request')):
                    value = re.search(rf'(?:^|\s)--{flag} ([\w.:-]+)(?=\s|$)', opt[1])
                    if value:
                        job[key] = value[1]
        if include_pid:
            job['pid'] = int(pid)
        out.append(dict(job, title=dispatch_title(job), seconds=int(seconds)))
    return out


def dispatch_title(job):
    who = {'avalon-night': 'night maintenance', 'avalon-day': 'a daytime round',
           'arthur': 'the console'}.get(job.get('frm'), job.get('frm'))
    return job.get('title') or f'{job.get("kind") or "chore"} via dispatch' + (f', started by {who}' if who else '')


def working_now():
    """Jobs from dispatch, timers and helpers that registered themselves. Shows only short fields of a job."""
    out = []
    try:
        r = subprocess.run(['ps', '-ww', '-eo', 'pid=,etimes=,user:32=,args='], capture_output=True, text=True, timeout=5)
        out = dispatch_activity(r.stdout.splitlines(), f'{STATE_DIR}/dispatch-active')
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        r = subprocess.run(['systemctl', '--user', 'list-units', '--state=activating', '--no-legend', '--plain', 'avalon-*.service'],
                           capture_output=True, text=True, timeout=5)
        for line in r.stdout.splitlines():
            unit = line.split()[0] if line.split() else ''
            name = next((n for _, u, _, n, _ in SCHEDULES if u == unit.replace('.service', '.timer')), unit)
            if unit:
                out.append({'what': 'schedule', 'agent': 'avalon', 'kind': name, 'env': 'hub', 'seconds': None})
    except Exception:
        pass
    now_ = time.time()
    for h in (read_json(HELPERS_FILE) or {}).get('helpers', []):
        if h.get('status') == 'running' and now_ - (h.get('started') or 0) < 6 * 3600:
            out.append({'what': 'helper', 'agent': 'avalon', 'kind': str(h.get('task', ''))[:60], 'env': 'hub', 'seconds': int(now_ - h['started']),
                        'provider': h.get('provider'), 'round': h.get('round')})
    return out


def local_working(working):
    return [{key: row[key] for key in ('what', 'agent', 'mode', 'seconds') if key in row}
            for row in working]


def count_running(working, running, queued):
    # Jobs from Talk are in `working` too, but _running has counted them already.
    external = sum(w.get('what') == 'job' and w.get('frm') != 'arthur' for w in working)
    return running + queued + external


# target of a dispatch → which vendor light of the agent on the map (gemini and agclaude both use Antigravity)
JOB_DOT = {'claude': 'claude', 'gemini': 'antigravity', 'agclaude': 'antigravity', 'codex': 'codex', 'grok': 'grok'}


def map_activity(working, account, now=None, site_jobs=()):
    """For the map on the home page: what really runs in this environment (account), from the result of working_now() (the same ps).
    Returns (busy: {vendor: True}, jobs: [{provider, title, since}]). Only visible facts: the target, --kind, --from and the running time,
    never the task. Jobs that the site started (--from arthur) are matched with site_jobs and then only turn the light on.
    Helpers with a provider (night maintenance led by claude) count too."""
    now = now or time.time()
    busy, jobs = {}, []
    site_counts = {}
    for job in site_jobs:
        key = (job['provider'], job.get('task_id'))
        site_counts[key] = site_counts.get(key, 0) + 1
    for w in working or []:
        if w.get('env') != account:
            continue
        if w.get('what') == 'job':
            ag = w.get('agent')
            dot = JOB_DOT.get(ag)
            if not dot and ag not in ('aistudio', 'local'):
                continue
            if dot:
                busy[dot] = True
            key = (ag, w.get('request'))
            if site_counts.get(key) and (w.get('request') or w.get('frm') == 'arthur'):
                site_counts[key] -= 1
                continue
            job = {'provider': ag, 'title': dispatch_title(w),
                   'since': int(now - (w.get('seconds') or 0))}
            if w.get('id'):
                job['dispatch_id'] = w['id']
            if w.get('request'):
                job['task_id'] = w['request']
            if w.get('progress'):
                job['progress'] = w['progress']
            jobs.append(job)
        elif w.get('what') == 'helper' and w.get('provider') in (*JOB_DOT, 'aistudio', 'local'):
            if w['provider'] in JOB_DOT:
                busy[JOB_DOT[w['provider']]] = True
            jobs.append({'provider': w['provider'], 'title': w.get('kind') or 'helper', 'since': int(now - (w.get('seconds') or 0))})
    return busy, jobs


def _wt_active(wid):
    """Is a job using this work copy? While dispatch runs it holds a flock on <host_paths.STATE>/wt-active/<wid>, which the kernel releases
    however it ends. Never delete old files here: at the wrong moment, a running job would lose its protection."""
    import fcntl
    p = f'{host_paths.STATE}/wt-active/{wid}'
    try:
        fd = os.open(p, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)

def act_wt(who, b):
    wid, op = b.get('id'), b.get('op')
    if not isinstance(wid, str) or not re.fullmatch(r'wt-[0-9a-f]{8}', wid) or op not in ('merge', 'discard'):
        raise Bad('Unknown change set')
    if _wt_active(wid):
        raise Bad('An agent is still working in this copy. Wait for it to finish')
    if op == 'merge':       # merge only what the user has seen: if the branch moved, look again
        seen = b.get('head')
        cur = subprocess.run(['git', '-C', CORE, 'rev-parse', '--verify', '--quiet', f'refs/heads/avalon/{wid}'], capture_output=True, text=True, timeout=10).stdout.strip()
        if not isinstance(seen, str) or not cur or seen != cur:
            raise Bad('These changes moved since you last looked. Reload and review them again before merging.')
    with _git_lock:                        # only one action of the site at a time touches git in core (wt.apply does not take the global lock)
        r = subprocess.run([DISPATCH, 'wt', op, wid, '--dir', CORE] + (['--head', b['head']] if op == 'merge' else []),
                           capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise Bad((r.stdout.strip() or r.stderr.strip() or 'git refused')[-300:])
    return ('Merged ' if op == 'merge' else 'Discarded ') + wid, {'id': wid, 'op': op}


_direct_code_cache = {'t': 0.0, 'v': None, 'set': False, 'head': None}


_direct_code_lock = threading.Lock()   # held for check, count and store, so that a slow old count cannot replace a new one


def direct_code_summary():
    """Lines of code written through dispatch and directly in the last 7 days. None if it cannot be read; the home page then leaves the line out."""
    with _direct_code_lock:
        return _direct_code_summary_locked()


def _direct_code_summary_locked():
    now = time.time()
    if _direct_code_cache['set']:
        age = now - _direct_code_cache['t']
        if 0 <= age < 300:
            return _direct_code_cache['v']
        # Reuse only a good result while main has not moved (at most 900 s, since the 7 days move on); after a failure try again in 300 s
        if 0 <= age < 900 and _direct_code_cache['v'] is not None:
            head = _main_head()
            if head and head == _direct_code_cache['head']:
                return _direct_code_cache['v']
    head = _main_head()
    v = None
    try:
        import importlib.util
        path = os.path.join(SOURCE_ROOT, 'orchestration', 'direct_guard.py')
        spec = importlib.util.spec_from_file_location('direct_guard_web', path)
        if spec is None or spec.loader is None:
            raise ImportError(path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        s = mod.stats(days=7)
        if not s.get('error'):
            v = {'dispatched': int(s['dispatched_lines']), 'direct': int(s['direct_lines']), 'tagged': int(s['tagged_lines'])}
    except Exception:
        v = None
    _direct_code_cache.update(t=now, v=v, set=True, head=head)
    return v


def improve_state():
    P = read_json(PROPOSALS_FILE) or {}
    try:
        m = _improve_mod()
        bud, acc = m.budget(), m.acceptance()
    except Exception as e:
        bud, acc = {'stage': 'unknown', 'note': str(e)[:120]}, {}
    p = _improve_proc['p']
    running = bool(p and p.poll() is None)
    try:                                   # the site cannot see the process of a round that the timer started, so it looks at the lock
        m_ = _improve_mod()
        lk_ = m_._lock(m_.RUN_LOCK, block=False)
        if lk_:
            lk_.close()
        else:
            running = True
    except Exception:
        pass
    try:
        from pathlib import Path
        from context_budget import evaluate
        _, _, context = evaluate(Path(CORE))
    except (ImportError, OSError, ValueError, KeyError, TypeError):
        context = None
    return {'enabled': settings().get('improve_enabled', True), 'running': running,
            'proposals': [x for x in P.get('items', []) if x.get('status') == 'new'],
            'last_run': P.get('last_run'), 'runs': (P.get('runs') or [])[-7:], 'budget': bud, 'acceptance': acc,
            'checks': read_json(f'{STATE_DIR}/checks.json'), 'context_budget': context, 'direct_code': direct_code_summary()}


def act_improve_accept(who, b, delegate=False, automatic=False):
    from quest_runner import contract_ok, read_proposal
    checker = _improve_mod().touches_forbidden

    def enqueue(x):
        bad = checker(x)
        if bad or (automatic and decisions.proposal_need(x, checker)):
            raise Bad('This proposal requires an owner decision' + (': ' + ', '.join(bad) if bad else ''))
        note = (x.get('notes') or '') + '\n\n為什麼:' + (x.get('why') or '') + '\n根據:' + (x.get('evidence') or '')
        task = {'id': os.urandom(4).hex(), 'title': x['title'][:200], 'note': note[:2000], 'agent': None, 'status': 'todo',
                'run_as': None, 'kind': x.get('task_kind') if x.get('task_kind') in ('review', 'research', 'chore', 'write') else 'research',
                'added': int(time.time()), 'added_by': who, 'source': 'improve', 'proposal': x['id']}
        if x.get('contract') or read_proposal(task):
            task.update(priority='P2', grade=x.get('grade') or ('simple' if x.get('size') == 'small' else 'dev'))
        if x.get('contract'):
            task['contract'] = x['contract']
        if x.get('brief'):
            task['brief'] = x['brief']
        if delegate:
            task.update(owner='system', decision_queued=True)

        def add_once(tasks):
            previous = next((t for t in tasks if t.get('proposal') == x['id']), None)
            if previous is not None:
                return previous
            if automatic:                   # P2 cards of the system itself are limited per day and in total; admit has kept a refused one as an idea
                sys.path.insert(0, os.path.join(SOURCE_ROOT, 'orchestration'))
                import scheduler as sch
                if not read_proposal(task) and not contract_ok(task):
                    raise Bad('The proposal needs a complete write contract')
                r = sch.admit({'source': 'improve', 'priority': 'P2', 'title': task['title']}, tasks, sch.load_config())
                if not r['admit']:
                    raise Bad(r['reason'])
            tasks.append(task)
            return task

        accepted.update(_backlog_write(add_once))

    accepted = {}
    x = _proposal_set(b.get('id'), 'accepted', before=enqueue)
    _proposal_log(x, 'accepted')
    gate = x.get('gate') or {}
    held = ''
    if not automatic and isinstance(gate, dict) and not gate.get('auto') and gate.get('reason'):
        held = f' (accepted by you; the automatic check had held it: {gate["reason"]})'
    return f'Added to Backlog: "{accepted["title"]}"' + held, {'id': accepted['id']}


def act_improve_run(who, b):
    if improve_state()['running']:
        raise Bad('The planner is already running')
    if not settings().get('improve_enabled', True):
        raise Bad('Self-improvement is turned off')
    _improve_proc['p'] = subprocess.Popen(['python3', IMPROVE], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL, start_new_session=True, cwd=CORE)
    return 'Planner started. Proposals appear here in a few minutes', {}


_free_pools_cache = {'t': 0.0, 'v': None}


def free_pools_today(now=None, state_dir=None):
    """How often the two free pools were used today ("Who is available"); None if it cannot be read, never a guess. Cached for 60 seconds.
    aistudio: its aistudio-usage.jsonl (day in Pacific time, without refused ones); local: job log lines with to = local (day in UTC+8)."""
    now = now or time.time()
    if state_dir is None and _free_pools_cache['v'] is not None and now - _free_pools_cache['t'] < 60:
        return _free_pools_cache['v']
    sd = state_dir or STATE_DIR
    out = {'aistudio': None, 'local': None}
    try:
        import importlib.machinery, importlib.util
        mod = sys.modules.get('aistudio_client_web')
        if mod is None:
            path = os.path.join(SOURCE_ROOT, 'skills', 'aistudio', 'aistudio')
            ld = importlib.machinery.SourceFileLoader('aistudio_client_web', path)
            mod = importlib.util.module_from_spec(importlib.util.spec_from_loader('aistudio_client_web', ld))
            ld.exec_module(mod)
            sys.modules['aistudio_client_web'] = mod
        day, n = mod.pt_now(now).strftime('%Y-%m-%d'), 0
        try:
            with open(f'{sd}/aistudio-usage.jsonl') as f:
                for l in f:
                    try:
                        r = json.loads(l)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and r.get('outcome') != 'refused' and (r.get('pt_day') or mod.pt_now(r.get('ts') or 0).strftime('%Y-%m-%d')) == day:
                        n += 1
        except FileNotFoundError:
            pass
        out['aistudio'] = n
    except Exception:
        pass
    try:
        start = datetime.datetime.fromtimestamp(now, TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        n = 0
        try:
            with conductor_ledgers.read(f'{sd}/{conductor_ledgers.DISPATCH_LOG}') as f:
                for l in f:
                    if '"local"' not in l:
                        continue
                    try:
                        r = json.loads(l)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and r.get('to') == 'local' and (r.get('ts') or 0) >= start:
                        n += 1
        except FileNotFoundError:
            pass
        out['local'] = n
    except Exception:
        pass
    if state_dir is None:
        _free_pools_cache.update(t=now, v=out)
    return out


def dispatch_log(n=12):
    try:
        with conductor_ledgers.read(f'{STATE_DIR}/{conductor_ledgers.DISPATCH_LOG}') as f:
            rows = f.read().splitlines()[-n:]
    except OSError:
        return []
    out = []
    for l in reversed(rows):
        try:
            r = json.loads(l)
            out.append({k: r.get(k) for k in ('ts', 'from', 'to', 'mode', 'seconds', 'exit')} | {'task': (r.get('task') or '')[:160]})
        except ValueError:
            pass
    return out


def clean_usage(j):
    """Another account writes the quota file: force every field to its type and drop what does not fit, so a bad value cannot break the site."""
    if not isinstance(j, dict):
        return None
    out = {'checked_at': j.get('checked_at') if isinstance(j.get('checked_at'), (int, float)) else None,
           'overage': j.get('overage') if j.get('overage') in ('rejected', 'allowed', 'accepted', None) else None}
    for k in ('five_hour', 'seven_day', 'fable_week'):        # fable_week: Fable's own weekly quota, only there when Fable is used
        w = j.get(k)
        try:
            used = float(w['used_pct'])
            # After a reset, a window that nobody has used yet has no next reset time.
            ts = None if used == 0 and w['resets_at'] is None else int(w['resets_at'])
            pct = max(0, min(100, int(used)))
            rt = w.get('resets_taipei')
            ca = w.get('checked_at')
            out[k] = {'used_pct': pct, 'resets_at': ts, 'status': None,
                      'resets_taipei': rt if isinstance(rt, str) and re.fullmatch(r'\d\d/\d\d \d\d:\d\d', rt) else None,
                      'checked_at': int(ca) if isinstance(ca, (int, float)) else out['checked_at']}
        except (TypeError, KeyError, ValueError):
            pass
    return out


def claude_usage_merged():
    """Merge our own readings (probes and Claude jobs) with the file another program may write: the newest reading of each window."""
    a, b = read_json(f'{host_paths.STATE}/usage/claude.json'), read_json(f'{host_paths.STATUS}/claude-usage.json')
    try:
        usage_dir = os.path.join(SOURCE_ROOT, 'skills', 'claude-usage')
        if usage_dir not in sys.path:
            sys.path.insert(0, usage_dir)
        import claude_usage
        return clean_usage(claude_usage.merge(a, b))
    except Exception:
        traceback.print_exc()
        cands = [clean_usage(a), clean_usage(b)]
        return max([c for c in cands if c and c.get('checked_at')], key=lambda c: c['checked_at'], default=None)


PROVIDER_LABEL = {'claude': 'Claude', 'codex': 'OpenAI (Codex)', 'grok': 'xAI (Grok)', 'gemini': 'Gemini', 'antigravity': 'Gemini (Antigravity)'}


def hub_login_rows():
    return [p for p in (read_json(HUB_LOGINS) or {}).get('providers', []) if isinstance(p, dict) and p.get('provider') in ('codex', 'grok')]


def merge_hub_logins(account, provs):
    """Codex / Grok sign-ins that this account sees itself, without the root sign-in check. If the root check has a clear answer, that one counts.
    A vendor that never signed in is not listed (it is not "signed out", no red light); Sign-ins only offers "Sign in"."""
    if account != os.environ.get('USER', 'hub'):
        return provs
    out = list(provs)
    for hp in hub_login_rows():
        i = next((k for k, p in enumerate(out) if p.get('provider') == hp['provider']), None)
        if i is not None and out[i].get('logged_in') is not None:
            continue
        if not hp.get('logged_in') and not hp.get('first_signed_in'):
            if i is not None:
                out.pop(i)
            continue
        row = {'provider': hp['provider'], 'logged_in': hp.get('logged_in'), 'expires_at': None, 'plan': hp.get('plan'), 'account': hp.get('account'),
               'org': None, 'error': hp.get('error'), 'verified_at': hp.get('verified_at'), 'warn': hp.get('warn'), 'source': 'hub'}
        if i is None:
            out.append(row)
        else:
            out[i] = row
    return out


def _issue_owner_default(issues, rule):
    for issue in issues:
        if 'owner' not in issue:
            issue['owner'] = rule(issue)
    return issues


def _reboot_issue_owner(issue):
    return 'arthur' if issue['level'] == 'bad' else 'system'


# Status light of each vendor on the map. The keys are sign-in names (login in providers.json, provider in logins.json).
# For a vendor that is not here, provider_light always gives yellow, "No status rule for this vendor": never green, never without a reason.
# Keep it a literal: check-vendors reads it with ast.
LIGHT_RULES = {
    'claude': {'good': 'Reachable · Claude app', 'warn': 'Remote link down'},
    'antigravity': {'good': 'Reachable · antigravity.google.com', 'warn': 'Remote link down'},
    'codex': {'good': 'Verified on this host'},
    'grok': {'good': 'Verified on this host'},
}


def provider_light(provider_entry, remote_map, busy_map):
    """Light of one vendor: {level: good|warn|bad, why: str}.

    Not signed in is red (Signed out). Signed in, but remote_map has a false value for it: claude / antigravity say
    "Remote link down"; codex / grok say what readiness.why_not says, or
    "Sign-in check not passed". Otherwise green. A vendor that is not in LIGHT_RULES is yellow with
    "No status rule for this vendor". busy_map does not change the light (the page shows Working now separately).
    """
    del busy_map
    name = provider_entry.get('provider') if isinstance(provider_entry, dict) else None
    rule = LIGHT_RULES.get(name)
    if rule is None:
        return {'level': 'warn', 'why': 'No status rule for this vendor'}
    if not provider_entry.get('logged_in'):
        return {'level': 'bad', 'why': 'Signed out'}
    if not (remote_map or {}).get(name):
        why = rule.get('warn')
        if not why:
            try:
                why = readiness.why_not(name)
            except Exception:
                why = None
            if not isinstance(why, str) or not why.strip():
                why = 'Sign-in check not passed'
        return {'level': 'warn', 'why': why}
    return {'level': 'good', 'why': rule['good']}


def check_issue(c, handled=False):
    """A row of checks.json as a line of the home page, or None. A run without a result is unknown, never "failing"."""
    if not c.get('ok') and not c.get('no_result'):
        return None if handled else {'owner': 'system', 'level': 'warn', 'text': f'Check failing: {c["name"]}: {c["detail"]}'}
    if not c.get('ok') or c.get('info') and c.get('level') == 'warn':     # only information (cut off, plans differ): no red light, no message
        return {'owner': 'system', 'level': 'info', 'text': f'{c["name"]}: {c["detail"]}'}
    return None


def build_state(issues_only=False, dry_run=False):
    now = int(time.time())
    issues = []

    roster = edition.roster((read_json(f'{CORE}/reference/agents.json') or {}).get('agents', []))
    logins = read_json(f'{host_paths.STATUS}/logins.json') or {}
    login_by_agent = {a['agent']: a for a in logins.get('agents', [])}
    rc = remote_control_accounts()
    agyd = antigravity_daemon_accounts()
    gbusy = gemini_busy_accounts()

    if not logins:
        issues.append({'owner': 'system', 'level': 'warn', 'text': 'No login check data yet'})
    elif now - logins.get('checked_at', 0) > 3600:
        hrs = (now - logins['checked_at']) // 3600
        issues.append({'owner': 'system', 'level': 'warn', 'text': f'Login check is {hrs} hr stale'})

    running_rows = [r_ for r_ in talk_tail(200) if r_.get('status') == 'running' and r_['id'] in _running] if _running else []
    working = working_now()          # one ps for both Working now and the lights on the map
    agents = []
    for a in roster:
        name = a['agent']
        board = parse_status_board(f'{host_paths.STATUS}/{name}.md')
        li = login_by_agent.get(name, {})
        provs = []
        for p in merge_hub_logins(a['account'], li.get('providers', [])):
            exp = parse_time(p['expires_at']) if p.get('expires_at') else None
            p = dict(p, expires_ts=exp)
            provs.append(p)
            label = PROVIDER_LABEL.get(p['provider'], p['provider'])
            if p.get('warn'):
                issues.append({'owner': 'system', 'level': 'warn', 'text': f'{a.get("label", name)}: {label} {p["warn"]}'})
            if p.get('logged_in') is False:
                issues.append({'owner': 'system', 'level': 'bad', 'text': f'{name} is signed out of {label}'})
            elif p.get('logged_in') is None:
                issues.append({'owner': 'system', 'level': 'warn', 'text': f'{name}: {label} sign-in status unknown'})
            elif exp and exp - now < 7 * 86400:
                issues.append({'owner': 'system', 'level': 'bad' if exp - now < 2 * 86400 else 'warn', 'text': f'{name}: {label} sign-in expires in {max(0, int((exp - now) // 86400))} day(s)'})
        connected = a['account'] in rc
        if not connected:
            issues.append({'owner': 'system', 'level': 'bad', 'text': f'{name} is offline and unreachable from your phone'})
        site = [{'provider': r_.get('provider'), 'title': activity.task_title(r_.get('prompt')) or 'Console job', 'since': r_.get('ts'),
                 'run_id': r_['id'], 'task_id': r_.get('task_id') or _task_of.get(r_['id'])}
                for r_ in running_rows if (r_.get('env') or 'hub') == a['account']]
        d_busy, d_jobs = map_activity(working, a['account'], now, site_jobs=site)
        bz = {'claude': busy(name), 'antigravity': a['account'] in gbusy}
        for k_ in d_busy:
            bz[k_] = True
        # (codex / grok have no remote link: use the check after sign-in)
        remote = {'claude': connected, 'antigravity': a['account'] in agyd, **{k_: readiness.routable(k_) for k_ in ('codex', 'grok')}}
        for p in provs:
            p['light'] = provider_light(p, remote, bz)
        agents.append({
            'agent': name, 'label': a.get('label', name), 'account': a['account'], 'project': a.get('project'), 'connected': connected,
            'remote': remote,
            'active': bool(busy(name)) or a['account'] in gbusy or bool(d_busy),
            'busy': bz,
            'jobs': site + d_jobs,
            'providers': provs, 'inbox': li.get('inbox'),
            'board': board,
        })

    try:
        import xagent
        for finding in xagent.findings():
            item = {'owner': 'system', 'level': finding['level'], 'text': finding['text']}
            if finding.get('kind') == 'quest-parked' and finding['level'] == 'bad':     # parked for 24 hours and not solved → Needs you + Discord
                item = decisions.owner_issue(item, 'risk', '這張卡擱置超過 24 小時,系統沒有自己解開;要你決定續跑或放棄。')
            issues.append(item)
    except ImportError:
        pass

    # Claude quota: our own half-hourly reading (<host_paths.STATE>/usage/claude.json) or another program's file, whichever is newer
    usage = claude_usage_merged()
    cfg = settings()
    tasks = backlog()
    burn = burn_window(usage, cfg, tasks, now)
    if burn and burn['open'] and burn['todo']:
        issues.append({'owner': 'system', 'level': 'warn', 'text': f'Burn window open: {burn["left_pct"]}% of the weekly quota left, {burn["todo"]} task(s) queued'})
    if usage:
        sd, fh = usage.get('seven_day') or {}, usage.get('five_hour') or {}
        # High use is not for "Needs you": quota is there to be used, the floor is kept automatically, and there is nothing for the owner to do
        if now - usage.get('checked_at', 0) > 3 * 3600:
            issues.append({'owner': 'system', 'level': 'warn', 'text': 'Quota reading is over 3 hr stale'})
    try:                                    # Claude's manual reset: when it pays most, and expiring unused (orchestration/resets.py)
        import resets
        # When to use a full reset is the owner's choice, so it does not go into "Needs you". The Claude card still shows resets that are left.
        claude_resets = resets.public(now)
    except Exception:
        traceback.print_exc()
        claude_resets = []

    for r in (read_json(CRED_REGISTRY) or {}).get('credentials', []):
        if r.get('last_check_ok') is False:
            issues.append(decisions.owner_issue(
                {'level': 'bad', 'text': f'The long-lived {r.get("provider", "").capitalize()} token failed its daily check'},
                'access', '只有你可以授權更換這組長效登入憑證。'))
    sec = {'perms': []} if issues_only else edition.security(security())
    for p_ in sec['perms']:
        issues.append({'owner': 'system', 'level': 'bad', 'text': p_})
    services = []
    for label, kind, target in host_services():
        r = check_service(kind, target)
        services.append({'name': label, **r})
        if not r['ok']:
            issues.append({'owner': 'system', 'level': 'bad', 'text': f'{label}: {r["detail"]}'})
    # Vault status can purge expired versions. Its rotation issues already carry owner metadata.
    vault_keys = [] if dry_run else vault_status(access=False).get('keys') or []
    for k_ in vault_keys:
        if k_.get('days_to_due') is not None and k_['days_to_due'] <= 7:
            issues.append(decisions.owner_issue(
                {'level': 'bad' if k_['days_to_due'] < 0 else 'warn',
                 'text': f'Vault key {k_["name"]} ' + ('is overdue for rotation' if k_['days_to_due'] < 0 else f'should be rotated within {int(k_["days_to_due"]) + 1} days')},
                'access', '只有你能核准更新這組保管中的憑證。'))
    bk_ = read_json(f'{STATE_DIR}/backup.json') or {}
    if edition.present('orchestration/backup.sh') and (not bk_.get('ok') or time.time() - (bk_.get('ts') or 0) > 2 * 86400):
        issues.append({'owner': 'system', 'level': 'warn', 'text': 'Off-host backup: ' + (bk_.get('detail') or 'has not run') + (' (over 2 days ago)' if bk_.get('ts') and time.time() - bk_['ts'] > 2 * 86400 else '')})
    ck_ = read_json(f'{STATE_DIR}/checks.json') or {}
    incidents_ = incidents_state()
    healing_ = healing_now(incidents_)
    # A failed job of the last 24 hours that a later success has proved fixed: still in the 24-hour window, but there is nothing for the owner to do
    work_fixed_ = any(i_.get('kind') in ('run', 'jobs') and i_.get('status') == 'verified_fixed' and now - (i_.get('ts') or 0) < 86400
                      for i_ in incidents_)
    for c_ in ck_.get('checks', []):
        if i_ := check_issue(c_, c_.get('key') == 'work' and (healing_ or work_fixed_)):     # already being repaired: gray line, no red light
            issues.append(i_)
    try:                                    # not ready for a sign-in (root commands are listed), or signed in but not verified (blocked) → Needs you
        readiness_ = readiness.public()
        issues.extend(readiness.issues())
    except Exception:
        traceback.print_exc()
        readiness_ = {}
    try:                                    # free Google AI Studio API (skills/aistudio): no key, or a pause that the owner must solve → Needs you
        if edition.HAS_VAULT and not any(k_.get('name') == 'aistudio' for k_ in vault_keys):
            issues.append({'owner': 'system', 'level': 'warn', 'text': 'Google AI Studio: create a free API key at aistudio.google.com/apikey (default project, no billing) and save it in Vault as "aistudio"'})
        else:
            ap_ = read_json(f'{STATE_DIR}/aistudio-pause.json') or {}
            ap_ = ap_.get('all') or (ap_ if 'until' in ap_ else {})      # only when all of it is paused, not when one model is used up
            if ap_ and ap_.get('until') == 0:
                issues.append({'owner': 'system', 'level': 'warn', 'text': f'Google AI Studio is paused: {ap_.get("reason") or "needs you"}. After fixing it, run skills/aistudio/aistudio resume (or tell avalon)'})
    except Exception:
        traceback.print_exc()
    if signin_auto.error():
        issues.append({'owner': 'system', 'level': 'warn', 'text': f'Sign-in plugin: {signin_auto.error()}; only guided sign-in is offered'})
    for v_ in signin_failures():
        issues.append({'owner': 'system', 'level': 'bad', 'text': f'Sign-in failed: {v_["label"]}' + (f' ({v_["env"]})' if v_.get('env') else '') + f'. {v_.get("message") or ""}'.rstrip()})
    for u_, n_ in list(_heal_gaveup.items()):
        issues.append({'owner': 'system', 'level': 'bad', 'text': f'{n_} is down; {HEAL_MAX} automatic restarts did not bring it back'})
    for a_ in (_roster_models(detail=True).get('alerts') or []):
        issues.append({'owner': 'system', 'level': a_.get('level') or 'warn', 'text': f'Model roster: {a_.get("text")}'})
    sched = schedules()
    if any(sc_.get('active') is None for sc_ in sched):
        issues.append({'owner': 'system', 'level': 'warn', 'text': 'Could not read the schedule status from systemd'})
    for sc_ in sched:
        if sc_['kind'] == 'timer' and sc_.get('active') is not None and sc_.get('active') != 'active' and sc_.get('name') != 'Host reboots':
            # "Host reboots" is left out: that timer stays off until the owner allows it, and the reboot entry says so already
            issues.append({'owner': 'system', 'level': 'warn', 'text': f'Scheduled job is off: {sc_["name"]}'})
        elif sc_['kind'] == 'timer' and sc_.get('ok') is False and sc_.get('last'):
            issues.append({'owner': 'system', 'level': 'warn', 'text': f'Scheduled job failed last time: {sc_["name"]}'})
    llm = local_llm()
    issues += preload.issues()
    host = host_stats()
    if host['disk_used'] / host['disk_total'] > 0.85:
        issues.append({'owner': 'system', 'level': 'warn', 'text': 'Disk usage above 85%'})
    if host['mem_avail'] is not None and host['mem_avail'] < 1 << 30:
        issues.append({'owner': 'system', 'level': 'warn', 'text': 'Less than 1 GB of free memory'})

    jev_ = jev_state()          # Jev: broken data boundary, payment errors, credit left and expiry, advice of the weekly check
    rv_ = jev_.get('review') or {}
    if rv_.get('violations'):
        issues.append({'owner': 'system', 'level': 'bad', 'text': f'Jev data boundary: the weekly self-review found {rv_["violations"]} logged decision(s) that break the boundary. See {rv_.get("report") or "hub-web/reviews/"}'})
    bt_ = (jev_.get('week') or {}).get('billing_error_ts')
    if bt_ and now - bt_ < 86400:
        issues.append(decisions.owner_issue(
            {'level': 'bad', 'text': 'Jev returned a billing or credit error; its checks fell back to the rules.'},
            'money', '只有你能決定是否再為 Jev 支付費用。'))
    for t_ in ((jev_.get('credit') or {}).get('notices') or []):
        issues.append(decisions.owner_issue({'level': 'info', 'text': t_}, 'money', '只有你能決定是否為 Jev 儲值。'))
    for t_ in (rv_.get('for_arthur') or [])[:3]:
        issues.append({'owner': 'system', 'level': 'info', 'text': 'Jev self-review: ' + str(t_)[:220]})
    reboot_ = None
    try:                                    # reboot.py: grey = state and the model's reason, red = a protected service is not back
        reboot_mod = edition.reboot_module()
        reboot_ = reboot_mod and reboot_mod.public()
        for issue in reboot_mod.issues(now, reboot_) if reboot_mod else ():
            issues.append(decisions.owner_issue(issue, 'risk', '受保護的服務在重開機後沒有回來，只有你能決定要不要冒險手動啟動。')
                          if issue['level'] == 'bad' else dict(issue, owner='system'))
    except Exception:
        traceback.print_exc()
    if issues_only:
        return issues
    for issue in issues:
        issue['owner'] = 'arthur' if decisions.needs_arthur(issue) else 'system'
    decision_data = _decision_data()
    improvement = improve_state()
    stats_ = brain.stats()
    return {
        'decisions': decisions.build(issues, tasks, improvement['proposals'], decision_deferrals(), now,
                                     edition.touches_forbidden(_improve_mod), decision_data.get('issues')),
        'now': now,
        'now_taipei': datetime.datetime.now(TZ).strftime('%m/%d %H:%M'),
        'issues': issues,
        'agents': agents,
        'site_host': SITE_HOST,            # for "sign in on the real site" on the talk page (from the settings, not in the page)
        'core_dir': CORE,                  # work folder of the hub environment on the talk page (host paths are never in the page)
        'logins_checked_at': logins.get('checked_at'),
        'usage': (usage_all := {k: v for k, v in (('claude', usage), ('gemini', gemini_usage())) if v}),
        'quota_usage': dict(usage_all, **{k: dict(v, checked_at=max(w.get('checked_at') or 0 for w in v.values())) for k, v in vendors.metric_quotas().items()}),
        'plan_labels': _plan_labels(),
        'quota_view': _quota_view(),
        'credentials': credentials(agents, usage_all, now),
        'readiness': readiness_,
        'accounts': vendor_accounts(agents, usage_all),
        'jobs_running': count_running(working, len(_running), len(_queue)),
        'jobs_now': count_running(working, len(_running), 0),
        'site_jobs_running': len(_running) + len(_queue),
        'working': working,
        'console_job_titles': {r['id']: activity.task_title(r.get('prompt')) or 'Console job' for r in running_rows},
        'pacing': {k_: {w_: _quota_pace(v_.get(n_), w_, now) for w_, n_ in (('week', 'seven_day'), ('5h', 'five_hour'))} for k_, v_ in usage_all.items()},
        'worktrees': worktrees(),
        'schedules': sched,
        'improve': improvement,
        'outlook': brain.outlook(),
        'unscheduled_resets': _unscheduled_resets(now),
        'claude_resets': claude_resets,
        'dispatch': dispatch_log(),
        'brain': {'rates': brain.rates(), 'stats': stats_, 'policy': read_json(f'{CORE}/orchestration/policy.json'), 'preview': {k_: {kk: vv for kk, vv in brain.pick(k_, log=False).items() if kk in ('agent', 'model', 'review_by', 'autonomy')} for k_ in ('review', 'research', 'chore', 'write')}, 'tuning': _model_tuning(), 'models': _roster_models(detail=True), 'estimates': _quota_estimates(), 'jev': jev_},
        'security': sec,
        'roster': read_json(f'{host_paths.STATE}/roster.json'),
        'free_pools': free_pools_today(now),
        'talk': talk_tail(),
        'services': services,
        'llm_loaded': llm,
        'docs': docs_index(),
        'backlog': [dict(t, running=(rt := next((tid for tid in list(_running) if _task_of.get(tid) == t['id']), None)),
                         running_since=_started.get(rt), running_agent=_running.get(rt),
                         queued_for=next((q['agent'] for q in _queue if q['task'] == t['id']), None)) for t in tasks],
        'typical_seconds': {f'{r_["agent"]}:{r_["kind"]}': r_['avg_seconds'] for r_ in stats_},
        'settings': cfg,
        'healed': healed_recent(),
        'reboot': reboot_,
        'healing': healing_,
        'incidents': incidents_,
        'burn': burn,
        'screen': {'up': os.path.exists(VNC_SOCK), 'browser': bool(screen_browser_pids())},
        'llm_models': llm_models(),
        'host': host,
    }


DOC_SECTIONS = [('Memory', 'memory', '*.md'), ('Policies', 'policies', '*.md'), ('Reference', 'reference', '*.md'),
                ('Skills', 'skills', '*/README.md'), ('Plans', 'hub-web', 'PLAN.md'), ('Plans', 'orchestration', 'README.md'), ('Reviews', 'hub-web/reviews', '*.md'), ('Handoff', '.', 'HANDOFF.md'),
                ('Plans', 'hub-web', 'REFACTOR.md')]
_docs_cache = {'t': 0.0, 'v': None}


def docs_index():
    """Shared documents that can be read on the site: only .md files in folders of an allow list. By rule, no secrets are ever written there."""
    now = time.time()
    if _docs_cache['v'] is not None and now - _docs_cache['t'] < 60:
        return _docs_cache['v']
    out = []
    for section, sub, pat in DOC_SECTIONS:
        for path in sorted(glob.glob(os.path.join(CORE, sub, pat))):
            rel = os.path.relpath(path, CORE)
            name, desc = os.path.basename(path)[:-3], ''
            if os.path.basename(path) in ('README.md', 'PLAN.md', 'REFACTOR.md'):
                name = os.path.basename(os.path.dirname(path)) + {'README.md': '', 'PLAN.md': ' plan', 'REFACTOR.md': ' refactor plan'}[os.path.basename(path)]
            try:
                head = open(path).read(1500)
            except OSError:
                continue
            m = re.search(r'^description:\s*(.+)$', head, re.M)
            if m:
                desc = m.group(1).strip()
            else:
                m = re.search(r'^#\s+(.+)$', head, re.M)
                desc = m.group(1).strip() if m else ''
            out.append({'section': section, 'id': rel, 'name': name, 'desc': desc, 'mtime': int(os.path.getmtime(path))})
    # Morning summaries of the nightly maintenance: the last 7 (outside core, so the id is nightly/<date>.md; rehearsals are left out)
    for path in sorted(glob.glob(os.path.join(NIGHTLY_DIR, '20[0-9][0-9]-[01][0-9]-[0-3][0-9].md')))[-7:][::-1]:
        try:
            head = open(path).read(600)
        except OSError:
            continue
        line = next((l.replace('**', '').strip('# ').strip() for l in head.splitlines()[1:] if l.strip()), '')
        out.append({'section': 'Night maintenance', 'id': 'nightly/' + os.path.basename(path), 'name': os.path.basename(path)[:-3],
                    'desc': line[:160], 'mtime': int(os.path.getmtime(path))})
    out = [d for d in out if edition.doc_ok(d['id'])]
    _docs_cache.update(t=now, v=out)
    return out


def doc_text(doc_id):
    if doc_id not in {d['id'] for d in docs_index()}:
        return None
    if doc_id.startswith('nightly/'):
        return open(os.path.join(NIGHTLY_DIR, os.path.basename(doc_id))).read()
    return open(os.path.join(CORE, doc_id)).read()


def doc_version(text):
    """Names exactly this text. A file time cannot: two writes can fall into the same second or clock tick."""
    return hashlib.sha256(text.encode()).hexdigest()


def blocked_owner(blocked_on, task=None):
    if isinstance(blocked_on, dict):
        owner = blocked_on.get('owner')
        return owner if owner in ('arthur', 'system') else 'system'
    if not blocked_on:
        return None
    if not isinstance(blocked_on, str):
        return 'system'
    if re.search(r'cross-vendor|跨家|quota|額度|resets|重置|hardware|到貨|micro host', blocked_on, re.I):
        return 'system'
    if isinstance(task, dict) and task.get('source') == 'heal':
        return 'arthur'
    # Automatic handoff messages put "Press Run" after the explanation.
    if re.search(
        r'(?:^|[.!?])\s*press run\b|arthur|\b(?:you|your)\b|approve|decide|confirm|sign in|answer|你|同意|決定|確認|登入'
        r'|\breview\b|\bmerge\b|\broot\b|look at|\bcheck\b|webhook|vault|by hand|手動|合併|看過|root 權限',
        blocked_on, re.I,
    ):
        return 'arthur'
    return 'system'


def backlog():
    out = []
    for t in (read_json(f'{CORE}/backlog/tasks.json') or {}).get('tasks', []):     # others may have changed the file: take only valid entries
        if (isinstance(t, dict) and isinstance(t.get('id'), str) and re.fullmatch(r'[0-9a-f]{6,32}', t['id'])
                and t.get('status') in ('todo', 'paused', 'done', 'review') and isinstance(t.get('title'), str)):
            blocked = t.get('blocked_on')
            blocked_text = blocked.get('text') if isinstance(blocked, dict) else blocked
            task = dict(t, blocked_owner=t.get('blocked_owner') or blocked_owner(blocked, t),
                        blocked_text=blocked_text if isinstance(blocked_text, str) else '')
            if isinstance(blocked, dict):
                task['blocked_on'] = task['blocked_text']
            out.append(task)
    return out


# ── Actions ──
# Always: a valid Access identity (local is not enough), one line in the audit log per action, and every input is checked.
def _origins():
    """The real site accepts only ORIGIN (avalon/config.py). Test mode (another port than 8790 and a random token of 24+ characters) also accepts
    its own local origin, for tests in a browser; there every request needs that token anyway."""
    if TEST_MODE:
        return {ORIGIN, f'http://127.0.0.1:{PORT}'}
    return {ORIGIN, f'http://127.0.0.1:{PORT}', f'http://localhost:{PORT}'} if local_session.enabled() else {ORIGIN}


def _matrix_auto_path():
    """File of the Auto switch; a test site writes to its own quest-test/, never to the real one."""
    return os.path.join(STATE_DIR, 'quest-test', 'model-matrix.auto.json') if TEST_MODE else None


def _quest_runs(qid):
    """A running card's runner state (quest-runs/<id>.json); None when it is not running."""
    run = read_json(os.path.join(_quest_request_dir(), 'quest-runs', f'{qid}.json'))
    return run if isinstance(run, dict) else None


def _confirm_marks(board):
    """Explain when an owner wait blocks another deploy in the same project."""
    cards = [c for lane in board['lanes'].values() if isinstance(lane, list) for c in lane
             if isinstance(c, dict) and (c.get('step') in ('confirm', 'deploy') or c.get('needs_owner'))]
    waiting = {r.get('project') or DEFAULT_PROJECT for c in cards if (r := owner_wait.visual_run(_quest_request_dir(), c['id']))}
    for c in cards:
        if c.get('step') == 'deploy' and ((_quest_runs(c['id']) or {}).get('project') or DEFAULT_PROJECT) in waiting:
            c['reason'] = 'an unconfirmed visual change is on main'


def _quest_request_dir():
    """The test site must never drop a request the real scheduler would pick up."""
    return os.path.join(STATE_DIR, 'quest-test') if TEST_MODE else STATE_DIR


def _ui_site():
    return ui_routes.Site(STATE_DIR, BACKLOG, _quest_request_dir(), audit)


_lock = __import__('threading').Lock()


def settings_changes(n=20):
    """Changes on the rules page: the last n commits of the settings repository below settings/, [{at, who, why}] (message format "<who>: <why>").
    An empty list if there is no repository or no git, or on an error. Only reads; unlike config_store.settings_dir it creates no repository."""
    root = host_paths.get('PRIVATE')
    if not os.path.isdir(os.path.join(root, '.git')):
        return []
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    try:
        out = subprocess.run(['git', '-C', root, 'log', f'-{int(n)}', '--format=%ct%x1f%s', '--', 'settings'],
                             capture_output=True, text=True, timeout=5, env=env).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.splitlines():
        at, _, subject = line.partition('\x1f')
        who, sep, why = subject.partition(': ')
        if at.isdigit():
            rows.append({'at': int(at), 'who': who if sep else None, 'why': why if sep else subject})
    return rows


def audit_tail(n=40):
    try:
        lines = open(AUDIT).read().splitlines()[-n:]
    except OSError:
        return []
    out = []
    for l in reversed(lines):
        try:
            out.append(json.loads(l))
        except ValueError:
            continue
    return out


def _agent(v, allow_empty=False):
    names = {a['agent'] for a in edition.roster((read_json(f'{CORE}/reference/agents.json') or {}).get('agents', []))}
    if allow_empty and not v:
        return ''
    if v not in names:
        raise Bad('unknown agent')
    return v


def _backlog_write(fn):
    import nightly
    with open(f'{BACKLOG}.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        data = nightly.backlog_read(BACKLOG)   # a broken file raises and is not written back; only a missing one starts empty
        out = fn(data['tasks'])
        nightly.wjson(BACKLOG, data)
        return out


def act_backlog_add(who, b):
    task = {'id': os.urandom(4).hex(), 'title': _text(b.get('title'), 'Title', 200),
            'note': _text(b.get('note'), 'Note', 2000, required=False),
            'agent': _agent(b.get('agent'), allow_empty=True), 'status': 'todo',
            'run_as': b.get('run_as') if b.get('run_as') in WEB_AGENTS else None,
            'kind': b.get('kind') if b.get('kind') in ('review', 'research', 'chore', 'write') else 'chore',
            'added': int(time.time()), 'added_by': who}
    need = decisions.needs_arthur(b)
    if need:
        task.update(owner='arthur', needs_arthur=need, blocked_on={'owner': 'arthur', 'text': need['because']})
    rep, hr = _repeat_fields(b.get('repeat'), b.get('repeat_hour'))
    if rep:
        task['repeat'], task['repeat_hour'] = rep, hr
    _backlog_write(lambda ts: ts.append(task))
    return f'Added "{task["title"]}"', {'id': task['id'], 'title': task['title']}


def _repeat_fields(rep, hour):
    """Check the repeat settings: an unknown repeat means none; the hour must be an integer from 0 to 23, otherwise 4."""
    if rep not in ('daily', 'weekly'):
        return None, None
    ok = isinstance(hour, int) and not isinstance(hour, bool) and 0 <= hour <= 23
    return rep, hour if ok else 4


def act_backlog_repeat(who, b):
    tid, rep = b.get('id'), b.get('repeat')
    if rep not in ('daily', 'weekly', 'none'):
        raise Bad('repeat must be daily, weekly or none')
    hour = b.get('repeat_hour', 4)
    if rep != 'none' and not (isinstance(hour, int) and not isinstance(hour, bool) and 0 <= hour <= 23):
        raise Bad('repeat_hour must be a whole number from 0 to 23')

    def fn(ts):
        for t in ts:
            if t['id'] == tid:
                if rep == 'none':
                    t.pop('repeat', None)
                    t.pop('repeat_hour', None)
                else:
                    t['repeat'], t['repeat_hour'] = rep, hour
                return t['title']
        raise Bad('task not found')
    _backlog_write(fn)      # the caller (do_POST) already holds _lock
    msg = 'Repeat stopped' if rep == 'none' else f'Repeats {rep} at {hour:02d}:00'
    return msg, {'id': tid, 'repeat': None if rep == 'none' else rep, 'repeat_hour': None if rep == 'none' else hour}


def act_backlog_set(who, b):
    tid, status = b.get('id'), b.get('status')
    if status not in ('todo', 'paused', 'done', 'review'):
        raise Bad('bad status')

    def fn(ts):
        for t in ts:
            if t['id'] == tid:
                t['status'] = status
                if status == 'done':
                    t.pop('resume_after', None)
                    t.pop('handoff', None)
                return t['title']
        raise Bad('task not found')
    title = _backlog_write(fn)
    return f'"{title}" marked {status}', {'id': tid, 'status': status}


def act_backlog_remove(who, b):
    tid = b.get('id')

    def fn(ts):
        for i, t in enumerate(ts):
            if t['id'] == tid:
                return ts.pop(i)['title']
        raise Bad('task not found')
    title = _backlog_write(fn)
    return f'Removed "{title}"', {'id': tid, 'title': title}


def act_inbox_send(who, b):
    agent = _agent(b.get('agent'))
    if agent == 'hub':
        raise Bad('that is this console itself')
    subject, body = _text(b.get('subject'), 'Subject', 120).replace('\n', ' '), _text(b.get('body'), 'Message', 4000)
    now = datetime.datetime.now(TZ)
    name = f'{now.strftime("%Y%m%d-%H%M")}-hub-console-request-{os.urandom(4).hex()}.md'
    text = language.prompts(language.work_language())['site_mail'].format(at=now.isoformat(sep=' ', timespec='minutes'),
                                                                          subject=subject, who=who, body=body)
    path = f'{ROOT}/inbox/{agent}/{name}'
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
    with os.fdopen(fd, 'w') as f:
        try:
            os.fchown(fd, -1, grp.getgrnam('agents').gr_gid)
            os.fchmod(fd, 0o640)
        except (KeyError, OSError) as exc:
            os.unlink(path)
            raise Bad('Could not set inbox permissions') from exc
        f.write(text)
    return f'Request delivered to {agent}', {'agent': agent, 'subject': subject, 'file': name}


def act_quota_refresh(who, b):
    r = subprocess.run([DISPATCH, 'who', '--refresh'], capture_output=True, text=True, timeout=200)
    if r.returncode != 0:
        raise Bad('Could not read the quotas')
    return 'Quotas read again', {}


def act_logins_check(who, b):
    r = subprocess.run(['sudo', '-n', 'systemctl', 'start', 'agent-logins.service'], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise Bad('login check failed to run')
    return 'Login check finished', {}


def _git_commit(paths, message):
    """The caller must hold _git_lock."""
    subprocess.run(['git', '-C', CORE, 'add', '--'] + paths, check=True, capture_output=True, timeout=20)
    subprocess.run(['git', '-C', CORE, 'commit', '-q', '-m', message, '--'] + paths, check=True, capture_output=True, timeout=20)


def _mem_body(b):
    text = b.get('text')
    if not isinstance(text, str) or not text.strip():
        raise Bad('The file cannot be empty')
    if len(text.encode()) > 40000:
        raise Bad('The file is too large (max 40 KB)')
    return text.replace('\r\n', '\n').rstrip('\n') + '\n'


def _swap_files(a, b):
    """Exchange two files in one step (Linux renameat2 with RENAME_EXCHANGE): neither name is ever missing."""
    if ctypes.CDLL(None, use_errno=True).renameat2(-100, os.fsencode(a), -100, os.fsencode(b), ctypes.c_uint(2)):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), a)


def _open_for_writing(path):
    """Whether some process still has the file open to write: the system then refuses a read lease on it."""
    with open(path, 'rb') as f:
        try:
            fcntl.fcntl(f, fcntl.F_SETSIG, signal.SIGURG)       # the default signal for a broken lease would end this process
            fcntl.fcntl(f, fcntl.F_SETLEASE, fcntl.F_RDLCK)
            fcntl.fcntl(f, fcntl.F_SETLEASE, fcntl.F_UNLCK)
        except OSError as e:
            return e.errno == errno.EAGAIN
    return False


def _read_doc(path):
    with open(path, errors='replace') as f:
        return f.read()


def _replace_version(path, text, version):
    """Write text over the file only if it still has this version; False if not. The caller holds _git_lock, as every writer inside the site does.
    The other agents take no lock of ours and can write even between the last check and the swap, so what each swap took out is checked too:
    if it is not what we knew to be there, it is newer and goes back, until a swap takes out nothing new. Only a known text is ever deleted."""
    tmp = f'{path}.{os.urandom(4).hex()}.tmp'
    known = False                                   # is the text in tmp ours, or one that a newer text has replaced?
    try:
        with open(tmp, 'x') as f:
            known = True
            f.write(text)
        if doc_version(_read_doc(path)) != version:
            return False
        inside, outside = doc_version(text), version        # what we last saw in tmp, and in the file
        for turn in range(1000):                    # an even number: if it never settles, the file is again the one that was there
            _swap_files(tmp, path)
            known = False
            busy = _open_for_writing(tmp)           # asked before the read: once nobody has it open, nobody can change it any more
            came_out = doc_version(_read_doc(tmp))
            if came_out == outside and not busy:
                known = True
                return turn == 0
            inside, outside = came_out, inside
        return False
    finally:
        if known:
            os.unlink(tmp)


def act_memory_save(who, b):
    doc_id = b.get('id')
    if not isinstance(doc_id, str) or not re.fullmatch(r'memory/[a-z0-9][a-z0-9-]*\.md|memory/INDEX\.md', doc_id):
        raise Bad('Only files under memory/ can be edited here')
    path = os.path.join(CORE, doc_id)
    with _git_lock:
        if not os.path.isfile(path):
            raise Bad('File not found')
        text = _mem_body(b)
        if not _replace_version(path, text, b.get('version')):
            raise Bad('This file changed since you opened it. Reopen it and try again.')
        _git_commit([doc_id], f'memory: edit {os.path.basename(doc_id)} from the console ({who})')
    _docs_cache['t'] = 0.0
    return f'Saved {os.path.basename(doc_id)}', {'id': doc_id, 'bytes': len(text.encode()), 'version': doc_version(text)}


def act_memory_create(who, b):
    name = b.get('name') if isinstance(b.get('name'), str) else ''
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{2,60}', name):
        raise Bad('Name must be lowercase letters, digits and hyphens (3-60 characters)')
    desc = _text(b.get('description'), 'Summary', 200).replace('\n', ' ')
    kind = b.get('type') if b.get('type') in ('user', 'preference', 'project', 'reference') else 'project'
    body = _mem_body({'text': b.get('text')})
    path = f'{MEM_DIR}/{name}.md'
    today = datetime.datetime.now(TZ).strftime('%Y-%m-%d')
    with _git_lock:
        if os.path.exists(path):
            raise Bad('A memory with that name already exists')
        with open(path, 'x') as f:
            f.write(f'---\nname: {name}\ndescription: {desc}\ntype: {kind}\nupdated: {today}\nsource: owner, added on the Avalon site\n---\n\n{body}')
        with open(f'{MEM_DIR}/INDEX.md', 'a') as f:
            f.write(f'- [{name}]({name}.md) — {desc}\n')
        _git_commit([f'memory/{name}.md', 'memory/INDEX.md'], f'memory: add {name} from the console ({who})')
    _docs_cache['t'] = 0.0
    return f'Created {name}', {'id': f'memory/{name}.md'}


def act_api_switch(who, b):
    """Owner only (signed in on the site): the API master switch or one endpoint switch; a commit in the settings repo."""
    try:
        api_tokens.set_switch(b.get('name'), b.get('on'), who, [e['name'] for e in api_v1.ENDPOINTS])
    except ValueError as e:
        raise Bad(str(e))
    return f'API switch {b.get("name")} {"on" if b["on"] else "off"}', api_tokens.switches()


def saves_language(user):
    return lang_switch.saves(user, TEST_MODE)


def act_language_set(who, b):
    return lang_switch.save(who, b, TEST_MODE)


def act_settings_set(who, b):
    cur = settings()
    for k, (lo, hi) in SETTINGS_RANGE.items():
        if k in b:
            v = b[k]
            if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
                raise Bad(f'{k} must be a whole number from {lo} to {hi}')
            cur[k] = v
    for k in ('burn_auto', 'improve_enabled'):
        if k in b:
            if not isinstance(b[k], bool):
                raise Bad(f'{k} must be true or false')
            cur[k] = b[k]
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    with open(SETTINGS_FILE + '.tmp', 'w') as f:
        json.dump(cur, f, indent=1)
    os.replace(SETTINGS_FILE + '.tmp', SETTINGS_FILE)
    return 'Quota rules saved', cur


def act_screen_open(who, b):
    url = b.get('url') if isinstance(b.get('url'), str) else ''
    url = url.strip() or 'about:blank'
    if url != 'about:blank':
        if not re.match(r'https?://', url):
            url = 'https://' + url
        if len(url) > 2000 or not re.fullmatch(r'https?://[^\s<>"\']+', url):
            raise Bad('That does not look like a web address')
    if not os.path.exists(VNC_SOCK):
        raise Bad('The virtual screen is not running')
    subprocess.Popen([f'{CORE}/skills/screen/open', url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    import urllib.parse
    u = urllib.parse.urlsplit(url)
    shown = f'{u.scheme}://{u.hostname or ""}{u.path}'[:200] if u.hostname else url[:40]
    return f'Opening {shown[:80]}', {'url': shown}


def act_screen_close(who, b):
    pids = screen_browser_pids()
    for pid in pids:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    return ('Browser closed' if pids else 'The browser was not running'), {'count': len(pids)}


# ── Talk / jobs: give a text to an agent in the hub environment, run it in the background; the page asks for the result ──
# The kernel keeps every child process of such a job from gaining rights (sudo / setuid do nothing), so we do not rely on the prompt alone
NO_PRIV = ['setpriv', '--no-new-privs', '--'] if shutil.which('setpriv') else []
_running = {}
_job_died = {}       # message id → why its thread died before the result was saved (the row in TALK still says running)
_procs = {}


IMG_MAGIC = [(b'\x89PNG\r\n\x1a\n', 'png'), (b'\xff\xd8\xff', 'jpg'), (b'GIF87a', 'gif'), (b'GIF89a', 'gif')]
IMG_TYPES = {'png': 'image/png', 'jpg': 'image/jpeg', 'gif': 'image/gif', 'webp': 'image/webp'}


def _clean_uploads(max_bytes=500 * 1024 * 1024):
    """Remove attachments older than 14 days; if the rest is over the limit, delete the oldest first (by mtime)."""
    try:
        names = os.listdir(UPLOADS)
    except OSError:
        return
    now = time.time()
    kept = []
    total = 0
    for f in names:
        fp = os.path.join(UPLOADS, f)
        try:
            st = os.stat(fp)
            if not os.path.isfile(fp):
                continue
            if now - st.st_mtime > 14 * 86400:
                os.remove(fp)
            else:
                kept.append((st.st_mtime, st.st_size, fp))
                total += st.st_size
        except OSError:
            pass
    if total > max_bytes:
        kept.sort()
        for _, sz, fp in kept:
            if total <= max_bytes:
                break
            try:
                os.remove(fp)
                total -= sz
            except OSError:
                pass


def save_upload(data):
    """Accept only pictures; the type comes from the file header, never from the name or Content-Type. Returns the id of the attachment."""
    ext = next((e for m_, e in IMG_MAGIC if data.startswith(m_)), None)
    if not ext and data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        ext = 'webp'
    if not ext:
        raise Bad('Only PNG, JPEG, GIF or WebP images can be attached')
    os.makedirs(UPLOADS, mode=0o700, exist_ok=True)
    name = f'{os.urandom(8).hex()}.{ext}'
    fd = os.open(os.path.join(UPLOADS, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as f:
        f.write(data)
    return name


def upload_path(name):
    if not isinstance(name, str) or not re.fullmatch(r'[0-9a-f]{16}\.(png|jpg|gif|webp)', name):
        return None
    p = os.path.join(UPLOADS, name)
    return p if os.path.isfile(p) else None


def talk_tail(n=30, *, for_archive=False):
    rows = {}
    try:
        lines = open(TALK, errors='replace').read().splitlines()
        for l in lines if n is None else lines[-max(400, n * 3):]:
            try:
                r = json.loads(l)
                rows[r['id']] = {**rows.get(r['id'], {}), **r}
            except (ValueError, KeyError):
                pass
    except OSError:
        pass
    out = sorted(rows.values(), key=lambda r: r.get('ts', 0))
    if n is not None:
        out = out[-n:]
    for r in out:
        if not for_archive:
            r.pop('frm', None)
        if r.get('status') == 'running' and r['id'] not in _running:
            r['status'], r['reply'] = 'failed', _job_died.get(r['id'], '(The console restarted before this finished.)')
    return out


from avalon.job_rows import _append_row, _clip_reply, _ledger_usage, _talk_done_row      # noqa: E402


def _talk_write(row):
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    _append_row(TALK, row)
    os.chmod(TALK, 0o600)


def _continue_text(ho, use_wt=None, task=None):
    """Text added to a task that goes on from an earlier job (automatic or after Run), in the work language of the task."""
    says = language.prompts(language.work_language(task))
    return says['continue'].format(frm=ho.get('from_provider'), todo=ho.get('unfinished')) + (says['continue_wt'].format(wt=use_wt) if use_wt else '')


def _extract_unfinished(reply):
    """The last separate "unfinished" section of a reply (headings: see the pattern), at most 3000 characters; None if it is empty or says "none"."""
    cleaned = re.sub(r'```.*?(?:```|\Z)', '', reply or '', flags=re.S)
    ms = list(re.finditer(r'(?m)^#{2,3}[ \t]*未完成[ \t]*[：:]?[ \t]*$', cleaned))
    if not ms:
        return None
    rest = cleaned[ms[-1].end():]
    nxt = re.search(r'(?m)^#{1,2}[ \t]', rest)
    body = (rest[:nxt.start()] if nxt else rest).strip()
    if not body or re.fullmatch(r'(?:[-*][ \t]*)?(?:無|沒有|全部完成|none)[。.]?', body, re.I):
        return None
    return body[:3000]


def _five_h(agent):
    """(used %, resets_at) of an agent's 5-hour window from the cached roster; None for what is missing."""
    for x in (read_json(f'{host_paths.STATE}/roster.json') or {}).get('agents', []):
        if x.get('agent') == agent:
            for w_ in ((x.get('quota') or {}).get('windows') or []):
                if w_.get('name') == '5h' and w_.get('group', 'gemini') != 'other':
                    window = _fresh_quota_window(w_, time.time())
                    return window.get('used_pct'), window.get('resets_at')
    return None, None


def _wt_branch_exists(code):
    """Does the branch avalon/<code> still exist? (It is gone after a merge or discard.)"""
    if not re.fullmatch(r'wt-[0-9a-f]{8}', code or ''):
        return False
    try:
        return subprocess.run(['git', '-C', CORE, 'show-ref', '--verify', '--quiet', f'refs/heads/avalon/{code}'], timeout=10).returncode == 0
    except Exception:
        return False


# Agents that the site can give work to (all through dispatch). Not aistudio: cards and talks are private and must not be sent there.
WEB_AGENTS = ('claude', 'gemini', 'agclaude', 'codex', 'grok')


def _talk_start(who, provider, mode, prompt, shown, task_id=None, conv=None, files=None, env='hub', model=None, thread=None, kind='chat', review_of=None, retry_of=None, use_worktree=None, frm=None, clip=20000, work_language=None):
    import threading
    if use_worktree is not None and not re.fullmatch(r'wt-[0-9a-f]{8}', use_worktree):
        raise Bad('Bad working copy reference')
    if provider not in WEB_AGENTS + ('local',):
        raise Bad('Unknown agent')
    if provider == 'local' and (mode != 'read' or conv or files):
        raise Bad('The local model can only answer one text message at a time')
    if mode not in ('read', 'work'):
        raise Bad('Unknown mode')
    ros = _roster()
    if env not in ros:
        raise Bad('Unknown environment')
    if model is not None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', model):
        raise Bad('Unknown model')
    if model is not None:
        known = next((x.get('models') or [] for x in ((read_json(f'{host_paths.STATE}/roster.json') or {}).get('agents') or []) if x.get('agent') == provider), [])
        if model not in [m_.get('id') for m_ in known] and model not in _roster_models().get(provider, []):
            raise Bad('That model is not available for this agent')
    if env != 'hub' and (files or provider == 'local'):
        raise Bad('Images and the local model are only available in the Avalon environment for now')
    project = ros[env].get('project') or CORE
    if conv is not None and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', conv):
        raise Bad('Bad conversation reference')
    if provider in _full():
        raise Bad(f'{provider.capitalize()} is already running as many jobs as it is allowed at once')
    tid = os.urandom(5).hex()
    t0 = int(time.time())
    thread = thread or tid
    frm_ = 'test' if (TEST_MODE or who.startswith('test-owner') or who.startswith('self-test')) else who if who.startswith('avalon') else frm or 'arthur'   # frm: a caller that is not the owner at the console (goal talks by token)
    _talk_write({'id': tid, 'thread': thread, 'ts': t0, 'who': who, 'frm': frm_, 'provider': provider, 'mode': mode, 'prompt': shown[:4000], 'status': 'running', 'task_id': task_id, 'conv': conv, 'files': files or [],
                 'env': env, 'env_name': ros[env].get('label') or ros[env]['agent'], 'dir': project, 'model': model})
    q0 = _quota_now(provider)
    _running[tid] = provider
    if task_id:
        _task_of[tid] = task_id

    def run():
        nonlocal_tokens, job_id = [None], [None]
        ledger_usage, job_error = [None], [None]
        pf = None
        near_limit = False
        res_wt, res_head = None, None       # work copy and latest commit of its branch, as dispatch reports them
        try:
            if env == 'hub':
                os.makedirs(f'{STATE_DIR}/progress', mode=0o700, exist_ok=True)
                pf = f'{STATE_DIR}/progress/{tid}.jsonl'
            else:       # another account cannot write to our folder: create an empty file first (only for short labels).
                # The job runs as that account, so it must be able to write: group agents, mode 0660, no access for anyone else.
                # If the group cannot be changed, leave it 0600: the labels are missing, but the job runs on
                pf = f'/tmp/avalon-progress-{tid}.jsonl'
                fd = os.open(pf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                try:
                    os.fchown(fd, -1, grp.getgrnam('agents').gr_gid)
                    os.fchmod(fd, 0o660)
                except (OSError, KeyError):
                    print(f'[hub-web] progress file {pf}: cannot hand to group agents; labels from {env} will be missing', file=sys.stderr, flush=True)
                finally:
                    os.close(fd)
            _progress_file[tid] = pf
            # A card that changes files in core works in its own copy (merge or discard it in Pending changes). Not Talk, which must be able to go on
            use_wt = bool(task_id) and mode == 'work' and env == 'hub' and not review_of
            ask = [DISPATCH, 'ask', provider, '--from', frm or 'arthur', '--mode', mode, '--timeout', '900', '--json', '--dir', project] \
                + (['--model', model] if model else []) + ((['--use-worktree', use_worktree] if use_worktree else ['--worktree']) if use_wt else []) + (['--resume', conv] if conv else []) \
                + ['--kind', 'review' if review_of else kind] \
                + (['--work-language', work_language] if work_language else []) \
                + (['--request', task_id] if task_id else []) + ['--', '-']
            if env == 'hub':
                pr = subprocess.Popen(NO_PRIV + ask, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=CORE,
                                      env=dict(os.environ, AVALON_FROM_CONSOLE='1', AVALON_PROGRESS_FILE=pf), start_new_session=True)
            else:
                # In another environment: root switches to that account, in its project folder; dispatch itself keeps the job from gaining rights
                home = os.path.expanduser('~' + env)
                pr = subprocess.Popen(['sudo', '-n', 'runuser', '-u', env, '--', 'env', '-i', f'HOME={home}', f'USER={env}', f'LOGNAME={env}', 'AVALON_FROM_CONSOLE=1', f'AVALON_PROGRESS_FILE={pf}',
                                       'LANG=C.UTF-8', f'PATH={home}/.local/bin:{TOOLS_BIN}:/usr/local/bin:/usr/bin:/bin'] + ask,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd='/', start_new_session=True)
            _procs[tid] = (pr, env)
            try:
                out_, err_ = pr.communicate(prompt, timeout=960)
            except subprocess.TimeoutExpired:
                _kill_job(pr, env)
                raise
            r = subprocess.CompletedProcess(pr.args, pr.returncode, out_, err_)
            if tid in _stopped:
                raise InterruptedError()
            new_conv = conv
            try:
                j = json.loads(r.stdout)
                nonlocal_tokens[0] = j.get('tokens') if isinstance(j.get('tokens'), int) else None
                ledger_usage[0], job_error[0] = _ledger_usage(j), j.get('error') if isinstance(j.get('error'), str) else None
                job_id[0] = j.get('job_id') if isinstance(j.get('job_id'), str) else None
                ok, reply, new_conv = bool(j.get('ok')), (j.get('reply') or '(no reply)'), (j.get('conversation') or conv)
                near_limit = bool(j.get('near_limit'))
                res_wt = j.get('worktree') if isinstance(j.get('worktree'), str) and re.fullmatch(r'wt-[0-9a-f]{8}', j['worktree']) else None
                res_head = j.get('wt_head') if isinstance(j.get('wt_head'), str) else None
            except ValueError:
                ok, reply = False, (r.stdout.strip() or r.stderr.strip() or '(no reply)')
        except InterruptedError:
            ok, reply, new_conv = False, '(Stopped by you.)', conv
        except Exception as e:
            ok, reply, new_conv = False, f'({type(e).__name__})', conv
        _progress_file.pop(tid, None)
        if pf:
            try:
                os.remove(pf)
            except OSError:
                pass
        elapsed = int(time.time()) - t0
        _talk_write(dict(_talk_done_row(tid, nonlocal_tokens[0], ledger_usage[0], ok, reply, elapsed, new_conv, clip), **({'job_id': job_id[0]} if job_id[0] else {})))
        # Taken out of _running / _procs under the same lock as the retry, the handover and the review,
        # so that nothing can start the same task twice in between. This thread does not hold _lock yet, and _talk_start needs it.
        unfinished = None
        handoff_new, resume_at, blocked_msg = None, None, None
        retry_agent = None
        retry_err, review_err = None, None
        # Ask Jev if the reply is complete before taking the global lock: a network call must not hold it. Only agent replies (skills/jev/gate.py)
        jev_unf = None
        try:
            if task_id and not review_of and ok and tid not in _stopped and not TEST_MODE and (
                    near_limit or next((x for x in backlog() if x['id'] == task_id and isinstance(x.get('handoff'), dict)), None)):
                jev_unf = _jev_gate().classify('unfinished', reply[:20000], 'agent_reply', ref={'talk': tid, 'task': task_id})
        except Exception:
            traceback.print_exc()
            jev_unf = None
        jev_owner = None
        try:
            if task_id and not review_of and ok and mode == 'read' and tid not in _stopped and not TEST_MODE \
                    and (reply or '').strip() not in ('', '(no reply)'):        # never close an empty reply by itself (Jev may call it no_action)
                jev_owner = _jev_gate().classify('needs_owner', reply[:20000], 'agent_reply', ref={'talk': tid, 'task': task_id})
        except Exception:
            traceback.print_exc()
        with _lock:
            # A task that failed (and was not stopped) is tried once more with another vendor; the result goes to the same task
            try:
                if task_id and not ok and tid not in _stopped and not review_of and not retry_of:
                    d_ = brain.pick(kind, env, exclude=[provider], busy=_full())
                    if d_.get('agent'):
                        _talk_start('avalon (retry)', d_['agent'], mode, prompt, f'Retry with {d_["agent"]} after {provider} did not finish: ' + shown[:160],
                                    task_id=task_id, env=env, model=d_.get('model'), kind=kind, retry_of=tid, use_worktree=use_worktree)
                        retry_agent = d_['agent']
            except Exception as e:
                traceback.print_exc()
                retry_err = e
            # Near the 5-hour limit and the reply lists unfinished work: a handover, not the end (no review, not in READY FOR YOU)
            try:
                continuing = bool(task_id and next((x for x in backlog() if x['id'] == task_id and isinstance(x.get('handoff'), dict)), None))
                if task_id and not review_of and ok and tid not in _stopped and (near_limit or continuing):
                    unfinished = _extract_unfinished(reply)
                    try:        # only Jev ≥ threshold changes the answer of the rule
                        unfinished = _jev_gate().decide_unfinished(unfinished, jev_unf, reply)[0]
                    except Exception:
                        traceback.print_exc()
            except Exception:
                traceback.print_exc()
                unfinished = None
            if unfinished:
                try:
                    import hashlib
                    now_ = int(time.time())
                    prev_h = next((x.get('handoff') for x in backlog() if x['id'] == task_id), None) or {}
                    uh = hashlib.sha256(unfinished.encode()).hexdigest()[:12]
                    handoff_new = {'count': int(prev_h.get('count') or 0), 'started_at': prev_h.get('started_at') or now_, 'unfinished': unfinished,
                                   'unfinished_hash': uh, 'from_provider': provider, 'thread': thread, 'mode': mode}
                    if mode == 'work':
                        handoff_new.update({'worktree': res_wt, 'wt_head': res_head})
                        # no progress: the branch is still at the commit where the last job left it
                        no_progress = bool(prev_h.get('wt_head')) and prev_h.get('wt_head') == res_head
                    else:
                        no_progress = prev_h.get('unfinished_hash') == uh
                    n_ = handoff_new['count']
                    if mode == 'work' and not res_wt:
                        blocked_msg = 'Stopped near the 5-hour limit with work left. Press Run to continue from its list of what is unfinished.'
                    elif n_ >= 2 or no_progress:
                        blocked_msg = f'Auto-continue paused after {n_} handoffs; still unfinished. Press Run to continue from where it stopped.'
                    else:
                        resume_at = now_
                        run_as_ = next((x.get('run_as') for x in backlog() if x['id'] == task_id), None)
                        handoff_new['avoid'] = provider
                        try:
                            if run_as_:         # a fixed vendor: wait until its window resets
                                raise LookupError()
                            d_ = brain.pick(kind, env, exclude=[provider])
                            left_ = None
                            if d_.get('agent'):
                                u_ = _five_h(d_['agent'])[0]
                                left_ = None if u_ is None else 100 - u_
                            if not (d_.get('agent') and left_ is not None and left_ >= 30):
                                raise LookupError()
                        except Exception:
                            handoff_new.pop('avoid', None)      # after the reset anyone may take it
                            ra_ = _five_h(run_as_ or provider)[1]
                            resume_at = (int(ra_) + 180) if ra_ and int(ra_) > now_ else now_ + 5 * 3600
                except Exception as e:
                    traceback.print_exc()
                    handoff_new, resume_at = None, None
                    blocked_msg = f'Handoff failed ({type(e).__name__}); check the console log before continuing. Press Run to continue.'
            # After work that changed files, another vendor reviews it (review_by_other in policy.json)
            try:
                kinds = (read_json(f'{CORE}/orchestration/policy.json') or {}).get('kinds', {})
                if (ok and mode == 'work' and (kinds.get(kind) or {}).get('review_by_other') and not review_of
                        and (kinds.get('review') or {}).get('autonomy') == 'auto' and tid not in _stopped and not unfinished):
                    d_ = brain.pick('review', env, exclude=[provider], busy=_full())
                    if d_.get('agent'):
                        where_ = (f'它的改動在分支 avalon/{res_wt}(還沒合併):用 git log HEAD..avalon/{res_wt} 與 git diff HEAD...avalon/{res_wt} 看'
                                  if res_wt else '用 git status 與 git diff 看它實際的改動')
                        rp = (f'另一個 agent({provider})剛完成一件會改檔案的工作。請審查:{where_},'
                              f'指出錯誤、遺漏與風險,並說明是否可以接受。不要改任何檔案。\n\n原本的任務:\n{shown[:3000]}\n\n它的回報:\n{reply[:6000]}')
                        _talk_start('avalon (review)', d_['agent'], 'read', rp, f'Review of {provider}\'s work: ' + shown[:120], task_id=task_id, env=env,
                                    model=d_.get('model'), kind='review', review_of=tid)
            except Exception as e:
                traceback.print_exc()
                review_err = e
        if retry_agent:
            try:
                audit('avalon', 'backlog.run', {'task': task_id, 'agent': retry_agent, 'retry_of': tid}, True,
                      f'{provider.capitalize()} did not finish; retrying once with {retry_agent.capitalize()}')
            except Exception:
                pass
        if retry_err is not None:
            try:
                audit('avalon', 'backlog.run', {'task': task_id}, False,
                      f'Automatic retry could not start: {retry_err if isinstance(retry_err, Bad) else type(retry_err).__name__}')
            except Exception:
                traceback.print_exc()
        if review_err is not None:
            try:
                audit('avalon', 'backlog.run', {'task': task_id}, False,
                      f'Cross-vendor review could not start: {review_err if isinstance(review_err, Bad) else type(review_err).__name__}')
            except Exception:
                traceback.print_exc()
        if task_id:
            def fn(ts):
                for t in ts:
                    if t['id'] == task_id and review_of:
                        t['last_review'] = {'ts': int(time.time()), 'provider': provider, 'ok': ok, 'talk_id': tid, 'thread': thread,
                                            'summary': (reply or '').strip()[:400]}
                        if t.get('decision_review'):
                            t.pop('decision_review', None)
                            t.pop('decision_queued', None)
                            if tid not in _stopped:
                                if ok and re.match(r'^ACCEPT\b', (reply or '').strip()):
                                    t['status'] = 'done'
                                else:
                                    t.update(decision_queued=True, owner='system')
                                    if not ok:
                                        t['decision_review'] = True
                        continue
                    if t['id'] == task_id:
                        if not ok and tid not in _stopped and isinstance(t.get('handoff'), dict) and not retry_agent and not t.get('blocked_on'):
                            t['blocked_on'] = 'The continued run did not finish. Press Run to continue from where it stopped.'
                        t['last_run'] = {'ts': int(time.time()), 'provider': provider, 'model': model, 'ok': ok, 'talk_id': tid, 'thread': thread,
                                         'seconds': elapsed, 'summary': (reply or '').strip()[:400],
                                         'stopped': tid in _stopped}
                        if unfinished:
                            t['last_run']['unfinished'] = True
                            if handoff_new is not None:
                                t['handoff'] = handoff_new
                            if blocked_msg:
                                t['blocked_on'] = blocked_msg
                                t.pop('resume_after', None)
                            elif resume_at:
                                t['resume_after'] = resume_at
                        elif ok and t.get('status') == 'todo' and not decisions.needs_arthur(t):
                            auto_done = False
                            try:
                                auto_done = tid not in _stopped and _jev_gate().decide_owner(jev_owner)
                            except Exception:
                                traceback.print_exc()
                            if auto_done:
                                t['status'] = 'done'
                                t['auto_done'] = {'ts': int(time.time()), 'confidence': jev_owner.get('confidence'), 'by': 'jev'}
                            else:
                                t['status'] = 'review'
                            t.pop('resume_after', None)
                            t.pop('handoff', None)
            with _lock:
                _backlog_write(fn)
        _cache['t'] = 0
        with _lock:
            # The job is really over (the card is saved): only now remove it from the running ones, so that it cannot be started twice
            was_stopped = tid in _stopped
            _running.pop(tid, None)
            _procs.pop(tid, None)
            _task_of.pop(tid, None)
            _started.pop(tid, None)
            _stopped.discard(tid)
            _drain_queue()
        # Book-keeping comes after the end of the job and the queue, because reading the quota may take long
        if provider in ('gemini', 'agclaude'):
            try:
                subprocess.run([DISPATCH, 'who', '--refresh-only', 'antigravity'], capture_output=True, timeout=120)
            except Exception:
                pass
        judged = {}
        if ok and (task_id or frm_.startswith('avalon')) and not review_of and not was_stopped and frm_ != 'test':
            try:        # a second opinion on quality (does not change ok): for cards and jobs of the system, never for the owner's own talks
                jg_ = _jev_gate()
                judged = jg_.decide_job(jg_.classify('job_success', reply[:20000], 'job_result', ref={'talk': tid, 'task': task_id} if task_id else {'talk': tid}))
            except Exception:
                traceback.print_exc()
                judged = {}
        try:        # a caller other than the console (frm) is recorded by dispatch itself; recording here too would count it twice
            frm or brain.record(to=provider, kind=kind, model=model, env=env, mode=mode, frm=frm_,
                         seconds=elapsed, tokens=nonlocal_tokens[0], ok=ok, q0=q0, q1=_quota_now(provider), task=task_id, stopped=was_stopped,
                         prompt_chars=len(prompt or ''), **({'error': job_error[0]} if job_error[0] else {}), **({'usage': ledger_usage[0]} if ledger_usage[0] else {}), **judged)     # only the length
        except Exception:
            traceback.print_exc()
        _cache['t'] = 0

    _started[tid] = t0
    threading.Thread(target=_job_thread, args=(tid, run), daemon=True).start()
    return tid


def _job_thread(tid, run):
    """Run one job. A job that dies on the way (a full disk while saving the reply, an unreadable task list) still gives its slot
    back: otherwise the vendor counts as busy, every deploy waits for it and a goal talk hangs until the site restarts."""
    try:
        run()
    except Exception as e:
        _job_died[tid] = f'(The result could not be saved: {getattr(e, "strerror", None) or type(e).__name__})'
        traceback.print_exc()
    with _lock:
        if _running.pop(tid, None):         # run() did not get to its own cleanup
            for d in (_procs, _task_of, _started, _progress_file):
                d.pop(tid, None)
            _stopped.discard(tid)
            _drain_queue()


GOAL_TALK_CLIP = 200000      # a finish answers with the whole rewritten background as JSON: cut it and the tidy-up fails


def _goal_talk_model(prompt, gid, who):
    """Goal talk messages (api_v1.TALK_MODEL): decide.py pick's agent and model, run through _talk_start until finished -> {reply,
    tokens_in, tokens_out, cost, agent, model}. The signed-in owner is the console ("arthur"); a token is api-<token id>, never the owner."""
    import estimate
    frm = None if who == 'api:owner' else re.sub(r'[^A-Za-z0-9_-]', '-', who)[:40]
    d = brain.pick('chat', 'hub', busy=_full(), goal=gid)
    if not d.get('agent'):
        raise goals_talk.NotStarted('no agent is free for talks right now')
    try:
        with _lock:
            tid = _talk_start(f'goal talk {gid}', d['agent'], 'read', prompt, f'Goal talk ({gid})', model=d.get('model'), kind='chat', frm=frm,
                              clip=GOAL_TALK_CLIP)
    except Bad as e:            # e.g. the picked agent filled up between the pick and the start
        raise goals_talk.NotStarted(str(e)) from e
    while tid in _running:
        time.sleep(1)
    row = next((r for r in reversed(talk_tail(None)) if r.get('id') == tid), {})
    if row.get('status') != 'done':
        raise RuntimeError(str(row.get('reply') or 'the run failed')[:200])
    model = d.get('model') or _dispatched_model(row.get('job_id'))       # no model passed: the one the CLI reported
    u = row.get('usage') or {}
    cost, _why = estimate.equiv_usd({'to': d['agent'], 'model': model, 'usage': u}) if u else (None, 'no-usage')
    return {'reply': row.get('reply') or '', 'agent': d['agent'], 'model': model, 'cost': cost,
            'tokens_in': sum(int(u.get(k) or 0) for k in ('input', 'cache_write', 'cache_read')),
            'tokens_out': sum(int(u.get(k) or 0) for k in ('output', 'thinking'))}


def _dispatched_model(job_id):
    """The model dispatch logged for one job (what the CLI reported), or None."""
    try:
        with conductor_ledgers.read(f'{STATE_DIR}/{conductor_ledgers.DISPATCH_LOG}') as f:
            r = next((json.loads(l) for l in reversed(f.read().splitlines()[-2000:]) if job_id and job_id in l), {})
    except (OSError, ValueError):
        return None
    return r['model'] if isinstance(r, dict) and r.get('job_id') == job_id and isinstance(r.get('model'), str) else None


api_v1.TALK_MODEL = _goal_talk_model


_stopped = set()
_task_of = {}
_queue = []          # tasks that wait for a vendor to be free: [{task, agent, model, env, mode, kind, who, shown, prompt, reason, ts}]
_started = {}        # message id → start time


def _kill_job(pr, env):
    """End the whole process group of a job and reap it: TERM, wait 5 seconds, then KILL."""
    for sig in (15, 9):
        try:
            if env == 'hub':
                os.killpg(pr.pid, sig)
            else:
                subprocess.run(['sudo', '-n', 'kill', f'-{sig}', '--', f'-{pr.pid}'], capture_output=True, timeout=10)
        except OSError:
            pass
        try:
            pr.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            continue


def act_talk_stop(who, b):
    tid = b.get('id')
    item = _procs.get(tid)                 # get: the job may end at this very moment
    if not item:
        raise Bad('That job is not running')
    pr, env = item
    _stopped.add(tid)
    try:
        if env == 'hub':
            os.killpg(pr.pid, 15)
        else:               # started through root under another account, so only root can stop it
            subprocess.run(['sudo', '-n', 'kill', '-TERM', '--', f'-{pr.pid}'], capture_output=True, timeout=10)
    except OSError:
        pass
    return 'Stopping the job', {'talk_id': tid}


_archive_lock = __import__('threading').Lock()


def talk_archived():
    t = (read_json(ARCHIVE_FILE) or {}).get('threads')
    return t if isinstance(t, dict) else {}


def _save_archived(threads, *, restored=None):
    state = read_json(ARCHIVE_FILE) or {}
    state['threads'] = threads
    if restored is not None:
        state['auto_archive_skip'] = sorted(set(state.get('auto_archive_skip', [])) | {restored})
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    fd = os.open(ARCHIVE_FILE + '.tmp', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(state, f)
    os.replace(ARCHIVE_FILE + '.tmp', ARCHIVE_FILE)


def _talk_thread_key(row):
    return row.get('thread') or row.get('conv') or row['id']


def talk_sessions():
    groups = {}
    for r in talk_tail(2000):
        if not r.get('prompt') and not r.get('ts'):   # an end line whose start line was cut off
            continue
        k = _talk_thread_key(r)
        if k not in groups:      # who started it: the owner, a card, or an agent / timer
            w_ = r.get('who') or ''
            origin = 'task' if (r.get('task_id') or (r.get('prompt') or '').startswith(('Backlog task', 'Review of'))) else \
                     'you' if ('@' in w_ and not w_.endswith('@local')) else 'agent'
        g = groups.setdefault(k, {'origin': origin, 'thread': k, 'env': r.get('env') or 'hub', 'env_name': r.get('env_name') or 'avalon', 'provider': r.get('provider'),
                                  'model': r.get('model'), 'title': (r.get('prompt') or '')[:80], 'started': r.get('ts'), 'n': 0})
        if r.get('task_id'):
            g['task_id'] = r['task_id']
        g['n'] += 1
        g['ts'] = r.get('ts')
        g['status'] = r.get('status')
        g['mode'] = r.get('mode')
        g['can_continue'] = bool(r.get('conv')) and r.get('status') != 'running'
    arch = talk_archived()
    for g in groups.values():
        g['archived'] = g['thread'] in arch
    return sorted(groups.values(), key=lambda g: -(g.get('ts') or 0))


def act_talk_archive(who, b):
    th, on = b.get('thread'), b.get('archived')
    if not isinstance(on, bool):
        raise Bad('archived must be true or false')
    if not isinstance(th, str) or not any(th in (r.get('thread'), r.get('conv'), r.get('id')) for r in talk_tail(2000)):
        raise Bad('Unknown conversation')
    with _archive_lock:
        cur = talk_archived()
        if on:
            cur[th] = int(time.time())
        else:
            cur.pop(th, None)
        _save_archived(cur, restored=None if on else th)
    return ('Conversation archived' if on else 'Conversation restored'), {'thread': th, 'archived': on}


def act_talk_archive_old(who, b):
    d = b.get('days')
    if not isinstance(d, int) or isinstance(d, bool) or not 1 <= d <= 90:
        raise Bad('days must be a whole number from 1 to 90')
    cutoff = time.time() - d * 86400
    with _archive_lock:
        cur = talk_archived()
        n = 0
        for g in talk_sessions():
            if g['origin'] != 'you' and g.get('status') != 'running' and (g.get('ts') or 0) < cutoff and g['thread'] not in cur:
                cur[g['thread']] = int(time.time())
                n += 1
        if n:
            _save_archived(cur)
    return f'Archived {n} older conversation' + ('' if n == 1 else 's'), {'archived': n, 'days': d}


def talk_auto_archive_candidates(rows, archived, now, days=7, *, skip=()):
    cutoff = now - days * 86400
    candidates = set()
    excluded = set(archived).union(skip)
    for row in rows:
        thread = _talk_thread_key(row)
        frm = row.get('frm')
        started = row.get('ts')
        # An end line has the running time; together with its start line that gives the end time.
        if (not frm or frm == 'arthur' or row.get('status') == 'running'
                or not started or max(started, started + (row.get('seconds') or 0)) >= cutoff):
            excluded.add(thread)
        else:
            candidates.add(thread)
    return candidates - excluded


def talk_auto_archive(now=None):
    # Same _lock as _talk_start, so that a thread cannot start to work after we have read the log.
    with _lock, _archive_lock:
        now = time.time() if now is None else now
        archived = talk_archived()
        skip = (read_json(ARCHIVE_FILE) or {}).get('auto_archive_skip', [])
        candidates = talk_auto_archive_candidates(talk_tail(None, for_archive=True), archived, now, skip=skip)
        if candidates:
            archived.update(dict.fromkeys(candidates, int(now)))
            _save_archived(archived)
    n = len(candidates)
    if n:
        msg = f'Archived {n} idle agent conversation' + ('' if n == 1 else 's')
        audit('avalon-housekeeper', 'talk.auto_archive', {'count': n}, True, msg=msg)
    return n


_progress_file = {}  # message id → progress file


def _talk_progress(tid):
    out = []
    try:
        with open(_progress_file[tid], 'rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            pos = max(0, size - 65536)
            f.seek(pos)
            data = f.read().decode('utf-8', 'replace')
    except (OSError, KeyError):
        return out
    lines = data.splitlines()
    if pos and lines:
        lines = lines[1:]
    for l in lines[-40:]:
        try:
            o = json.loads(l)
        except ValueError:
            continue
        if isinstance(o, dict):
            out.append(o)
    return out


def talk_thread(thread):
    rows = [r for r in talk_tail(2000) if thread in (r.get('thread'), r.get('conv'), r.get('id'))]
    for r in rows:
        if r.get('status') == 'running':
            r['progress'] = _talk_progress(r.get('id'))
    return rows


_jev_gate_mod = {'m': None}


def _jev_gate():
    """skills/jev/gate.py, the only way to call Jev: data boundary, filter for secrets and personal data, decision log and fallback are all there."""
    if _jev_gate_mod['m'] is None:
        import importlib.util
        path = os.path.join(SOURCE_ROOT, 'skills', 'jev', 'gate.py')
        spec = importlib.util.spec_from_file_location('avalon_jev_gate', path)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _jev_gate_mod['m'] = m
    return _jev_gate_mod['m']


def jev_state():
    """The Jev line in "How Avalon decides": decisions, used / fell back, cost, credit left, last check. Empty if it cannot be read."""
    try:
        g = _jev_gate()
        rv = read_json(f'{STATE_DIR}/jev-review.json') or {}
        return {'week': g.week_summary(), 'credit': g.credit(), 'thresholds': {t: g.threshold(t) for t in g.TASKS},
                'review': {k: rv.get(k) for k in ('ts', 'ok', 'summary', 'report', 'violations', 'for_arthur', 'findings')} if rv else None}
    except Exception:
        traceback.print_exc()
        return {}


def _quota_estimates():
    """Quota estimates of estimate.py ("How Avalon decides"): rate ± error, implied limit, the owner's use at this hour. May be empty."""
    try:
        import estimate
        return estimate.panel()
    except Exception:
        return {}


def _unscheduled_resets(now=None):
    """Unplanned quota resets of the last 72 hours, only information: {agent: [{at, window, used_before, used_after, cause, ...}]}, or empty."""
    try:
        import quota_watch
        out = {}
        for e in quota_watch.recent_resets(now or time.time()):
            r = {k: e.get(k) for k in ('window', 'ts', 'used_before', 'used_after', 'old_resets_at', 'new_resets_at', 'cause')}
            r['at'] = quota_watch._fmt_t(e.get('ts'))
            out.setdefault(e.get('agent') or str(e.get('pool', '')).split('@')[0], []).append(r)
        return out
    except Exception:
        return {}


def _roster_models(detail=False):
    """{agent: [strongest … weakest]} of model_catalogue.role_tiers; with detail, all that the home page needs (from model_roster)."""
    try:
        import model_catalogue, model_roster
        src = {}
        t = model_catalogue.role_tiers(sources=src)
        if not detail:
            return t
        r = model_roster.load() or {}
        return {'tiers': t, 'source': src, 'evaluating': [], 'candidates': 0, 'scores': {}, 'discovery': r.get('discovery') or {},
                'alerts': [{k: al.get(k) for k in ('level', 'text')} for al in r.get('alerts') or []],
                'changes': [{k: h.get(k) for k in ('ts', 'agent', 'model', 'change', 'reason', 'score')} for h in r.get('history') or []
                            if h.get('change') in ('promoted', 'retired', 'added')][-8:][::-1]}
    except Exception:
        return {}


def _model_tuning():
    """Model changes that tune.py derives from the ledger ("How Avalon decides"); empty if it cannot be read."""
    try:
        import tune
        return tune.summary()
    except Exception:
        return []


def _full():
    """Vendors that are full (as many jobs as max_parallel in policy.json allows)."""
    cap = (read_json(f'{CORE}/orchestration/policy.json') or {}).get('max_parallel', {})
    n = {}
    for v in list(_running.values()):
        n[v] = n.get(v, 0) + 1
    return {a for a, c in n.items() if c >= int(cap.get(a, 1))}


def _quota_view():
    """The quota view (orchestration/quota_view.py, the same numbers as the CLI, /api/quota and /metrics); None if it cannot be read."""
    try:
        return quota_view.cached()
    except Exception:
        traceback.print_exc()
        return None


def _quota_now(agent):
    """Quota of an agent that is used now, [week, 5 hours] in percent, from the cached roster."""
    now = time.time()
    for x in (read_json(f'{host_paths.STATE}/roster.json') or {}).get('agents', []):
        if x.get('agent') == agent:
            q = {w_['name']: _fresh_quota_window(w_, now).get('used_pct')
                 for w_ in ((x.get('quota') or {}).get('windows') or []) if w_.get('group', 'gemini') != 'other'}
            if 'week' in q and '5h' in q:
                return [q['week'], q['5h']]
    return None


def act_backlog_run(who, b):
    task = next((t for t in backlog() if t['id'] == b.get('id')), None)
    if not task:
        raise Bad('task not found')
    env = next((acct for acct, a in _roster().items() if a['agent'] == task.get('agent')), 'hub')
    reason, model, kind = None, None, task.get('kind') or 'chore'
    pol = (read_json(f'{CORE}/orchestration/policy.json') or {}).get('kinds', {}).get(kind) or {}
    mode = pol.get('mode') or b.get('mode', 'read')
    if any(_task_of.get(t_) == task['id'] for t_ in _running) or any(q['task'] == task['id'] for q in _queue):
        raise Bad('That task is already running or queued')
    blocked = task.get('blocked_on')
    busy = _full()
    agent = b.get('agent')
    if agent == 'auto':
        d_ = brain.pick(kind, env, busy=busy)                 # first somebody who is free now
        if not d_.get('agent'):
            d_ = brain.pick(kind, env)                         # all busy: take the best one and wait for it
        if not d_.get('agent'):
            raise Bad(d_['reason'])
        agent, model, reason = d_['agent'], d_.get('model'), d_['reason']
    elif agent not in WEB_AGENTS:
        raise Bad('Unknown agent')
    extra = b.get('extra') if isinstance(b.get('extra'), str) else ''
    extra = _text(extra, 'Extra instructions', 4000, required=False)
    work = language.work_language(task)
    says = language.prompts(work)
    prompt = says['site_task'].format(title=task['title']) + (says['site_note'].format(note=task['note']) if task.get('note') else '') + \
        (says['site_blocked'].format(why=blocked) if blocked else '') + (says['site_extra'].format(extra=extra) if extra else '')
    ho = task.get('handoff') if isinstance(task.get('handoff'), dict) else None
    use_wt_ = None
    if ho and ho.get('mode') == 'work' and ho.get('worktree'):
        if _wt_branch_exists(ho['worktree']):
            use_wt_ = ho['worktree']
        else:
            ho = None                          # the work copy was merged or discarded: start over
    if ho:
        prompt += '\n\n' + _continue_text(ho, use_wt_, task)
        mode = ho.get('mode') if ho.get('mode') in ('read', 'work') else mode
    if blocked or task.get('resume_after') or task.get('handoff'):
        def _unblock(ts):
            for t in ts:
                if t['id'] == task['id']:
                    t.pop('blocked_on', None)
                    t.pop('resume_after', None)
                    if ho and isinstance(t.get('handoff'), dict):
                        t['handoff']['count'] = 0          # the owner takes over: count automatic runs from 0
                        t['handoff'].pop('avoid', None)
                    else:
                        t.pop('handoff', None)
    else:
        _unblock = None
    job = {'task': task['id'], 'agent': agent, 'model': model, 'env': env, 'mode': mode, 'kind': kind, 'who': who,
           'shown': 'Backlog task: ' + task['title'] + (' (continuing)' if ho else '') + ('\n\nAlso: ' + extra if extra else ''), 'prompt': prompt, 'reason': reason,
           'ts': int(time.time()), 'use_worktree': use_wt_, 'work_language': work}
    if agent in busy:
        _queue.append(job)
        _note_queued(agent, kind, busy)
        if _unblock:
            _backlog_write(_unblock)          # only once it is really in the queue
        _cache['t'] = 0
        return f'Queued "{task["title"]}" for {agent.capitalize()}; it starts when the current job finishes', {'task': task['id'], 'agent': agent, 'queued': True}
    tid = _start_job(job)
    if _unblock:
        _backlog_write(_unblock)              # only once it has really started
    return (reason or f'"{task["title"]}" handed to {agent.capitalize()}'), {'talk_id': tid, 'task': task['id'], 'agent': agent, 'model': model, 'auto': bool(reason), 'reason': reason}


def _start_job(job):
    return _talk_start(job['who'], job['agent'], job['mode'], job['prompt'], job['shown'], task_id=job['task'], env=job['env'], model=job['model'], kind=job['kind'],
                       use_worktree=job.get('use_worktree'), work_language=job.get('work_language'))


def _note_queued(agent, kind, busy):
    """When a task has to wait, note which other vendors are idle with quota left (for efficiency_health in improve.py). Only ids, never the task."""
    try:
        lv = {r['agent']: r['level'] for r in brain.outlook()}
        idle = [a for a, l in lv.items() if a != agent and a not in busy and l != 'tight']
        if TEST_MODE:
            return
        with open(QUEUE_EVENTS, 'a') as f:
            f.write(json.dumps({'ts': int(time.time()), 'agent': agent, 'kind': kind, 'idle': idle}) + '\n')
        os.chmod(QUEUE_EVENTS, 0o600)
    except Exception:
        pass


def _drain_queue():
    """Start queued tasks whose vendor is free now. Called with _lock after a job, and every minute for those that met a full disk."""
    for job in list(_queue):
        if job['agent'] in _full():
            continue
        try:
            _start_job(job)
        except Exception as e:      # do not hide it: Activity must show it
            if getattr(e, 'errno', None) in (errno.ENOSPC, errno.EDQUOT):
                print(f'[hub-web] queued task {job["task"]} waits: {e.strerror}', file=sys.stderr, flush=True)
                continue            # still queued: the housekeeper tries again
            try:
                audit('avalon', 'backlog.run', {'task': job['task'], 'agent': job['agent']}, False,
                      f'A queued task could not start: {e if isinstance(e, Bad) else type(e).__name__}')
            except Exception:       # it must not keep the tasks behind it waiting
                traceback.print_exc()
        _queue.remove(job)
        if job.get('ts') and not TEST_MODE:
            perf.record('@queue_wait', (time.time() - job['ts']) * 1000)     # how long it waited (perf.py)


def act_backlog_unqueue(who, b):
    n = len(_queue)
    _queue[:] = [q for q in _queue if q['task'] != b.get('id')]
    if len(_queue) == n:
        raise Bad('That task is not queued')
    return 'Removed from the queue', {'task': b.get('id')}


def act_talk_ask(who, b):
    msg = _text(b.get('message'), 'Message', 8000)
    conv, agent, thread = None, b.get('agent'), None
    if b.get('continue'):
        rows = [r for r in talk_tail(2000) if b['continue'] in (r.get('thread'), r.get('conv'))]
        prev = next((r for r in reversed(rows) if r.get('conv')), None)
        if not prev:
            raise Bad('That conversation cannot be continued yet (wait for the first reply)')
        conv, agent, thread = prev['conv'], prev['provider'], prev.get('thread') or prev['id']
    env, model = b.get('env') or 'hub', b.get('model') or None
    if agent == 'auto' and not conv:          # choose by the rules (orchestration/); the answer says who and why
        d_ = brain.pick('chat', env, busy=_full())
        if not d_.get('agent'):
            raise Bad(d_['reason'])
        agent, model = d_['agent'], d_.get('model')
        b = dict(b, agent=agent, _auto_reason=d_['reason'])
    if conv:
        env, model = prev.get('env') or 'hub', prev.get('model')
    files = b.get('attachments') or []
    if not isinstance(files, list) or len(files) > 4:
        raise Bad('Attach at most 4 images')
    paths = [upload_path(f) for f in files]
    if not all(paths):
        raise Bad('An attachment is missing; attach it again')
    full = msg + ('\n\n附件(圖片檔,請用讀檔工具實際打開來看):\n' + '\n'.join(f'- {p}' for p in paths) if paths else '')
    tid = _talk_start(who, agent, b.get('mode', 'read'), full, msg, conv=conv, files=files, env=env, model=model, thread=thread)
    b = dict(b, agent=agent)
    return (b.get('_auto_reason') or f'Sent to {b.get("agent").capitalize()}'), {'talk_id': tid, 'thread': thread or tid, 'agent': b.get('agent'), 'mode': b.get('mode', 'read')}


# State of a sign-in in progress. The device code step only checks that the sign-in file exists; pasting a code and cancelling are handled here.
DEVICE_KINDS = {'codex': ('.codex', 'OpenAI'), 'grok': ('.grok', 'xAI')}
import vendors      # noqa: E402  finds URL and code, checks the sign-in file (metadata only)
import readiness    # noqa: E402  sandbox check before a sign-in, verification after it; no jobs until it passes
READINESS_CMD = f'{CORE}/skills/dispatch/readiness.py'
_signin = {}


from avalon.roster_accounts import _roster      # noqa: E402


def _tmux(*args):
    return subprocess.run(['tmux', *args], capture_output=True, text=True, timeout=10)


def _signin_plan_note(prov, acct, cfg=None):
    """A warning if the plan of a new sign-in (quota level in its folder, else logins.json) is not the one in plans.json. Never blocks."""
    try:
        import plans
        a_ = next((a for a in (read_json(f'{host_paths.STATUS}/logins.json') or {}).get('agents', []) if a.get('account') == acct), {})
        got = (plans.claude_account(cfg).get('userRateLimitTier') if cfg else None) or next((p_.get('plan') for p_ in a_.get('providers', []) if p_.get('provider') == prov), None)
        if plans.matches(prov, got) is False:
            return f' Warning: this sign-in is on the {got} plan, not the declared {plans.declared(prov)}.'
    except Exception:
        traceback.print_exc()
    return ''


def _device_step(s_, pane):
    """One step of a device code sign-in: starting → need_auth (URL + code) → done (the CLI exits 0 and has written its file) → 'finish'. If the
    CLI fails: code expired or refused → nothing changed (abandoned); anything else → failed (with one line of reason, without the code)."""
    work, kind = s_['work'], s_['kind']
    if s_['state'] == 'starting':
        url, code = vendors.parse_device_auth(pane)
        if url and code:
            s_.update(state='need_auth', url=url, user_code=code)
    auth = f'{work}/home/{DEVICE_KINDS[kind][0]}/auth.json'
    if 'AVALON_EXIT_0' in pane and os.path.exists(auth):
        s_['state'] = 'installing'
        return 'finish'
    if re.search(r'AVALON_EXIT_[1-9]', pane):
        text = vendors.ANSI.sub('', pane.split('AVALON_EXIT_')[0])
        if s_.get('user_code'):
            text = text.replace(s_['user_code'], '…')
        lines = [l_.strip() for l_ in text.splitlines() if l_.strip() and 'http' not in l_]
        why = (lines[-1] if lines else 'the sign-in command stopped')[:200]
        if re.search(r'expired|timed out|time ?out|denied|cancel', why, re.I):
            _signin_abandon(s_, 'the code expired or was declined')
        else:
            hint = ' If it says device code sign-in is off, turn it on in ChatGPT under Settings, Security, then start again.' if kind == 'codex' else ''
            s_.update(state='failed', ended=time.time(), message=f'{DEVICE_KINDS[kind][1]} sign-in did not finish: {why}.{hint}')
            audit(s_['who'], 'signin.' + kind, {'env': s_.get('env')}, False, s_['message'])
        _tmux('kill-session', '-t', s_['tmux'])
        shutil.rmtree(work, ignore_errors=True)
    return None



def _signin_abandon(s_, why):
    """A sign-in that was not finished and changed no credential: end it neutrally, with a line in Activity and in what was handled automatically."""
    s_.update(state='abandoned', ended=time.time(), message='Not finished · nothing changed')
    where = f' ({s_["env"]})' if s_.get('env') else ''
    audit('avalon', 'signin.' + s_['kind'], {'env': s_.get('env'), 'outcome': 'abandoned'}, True,
          f'{s_["label"]}{where} was not finished ({why}); nothing changed, cleared automatically')
    _healed_add(f'Unfinished sign-in cleared: {s_["label"]}{where}; nothing changed')


def act_signin_code(who, b):
    s_ = _signin.get(b.get('id'))
    code = b.get('code') if isinstance(b.get('code'), str) else ''
    code = code.strip()
    if not s_ or s_['state'] != 'need_auth' or s_.get('kind') in DEVICE_KINDS:
        raise Bad('That sign-in is not waiting for a code')
    if not re.fullmatch(r'[\x21-\x7e]{6,2000}', code):
        raise Bad('That does not look like an authorization code')
    _tmux('send-keys', '-t', s_['tmux'], '-l', code)
    time.sleep(0.4)
    _tmux('send-keys', '-t', s_['tmux'], 'Enter')
    s_['state'], s_['code_sent'] = 'verifying', True
    return 'Code submitted; checking it', {'id': s_['id']}


def act_signin_cancel(who, b):
    s_ = _signin.get(b.get('id'))
    if not s_ or s_['state'] in ('done', 'failed', 'abandoned', 'installing'):
        raise Bad('Nothing to cancel')
    s_.update(state='abandoned', ended=time.time(), message='Cancelled · nothing changed')
    _tmux('kill-session', '-t', s_['tmux'])
    shutil.rmtree(s_['work'], ignore_errors=True)
    return 'Sign-in cancelled', {'id': s_['id']}


PREFLIGHT_FRESH = 900      # seconds for which a preflight result counts as fresh

signin_auto.install(globals())


def act_readiness_check(who, b):
    """"Check again" in Sign-ins: run the preflight now; if signed in and not being verified, verify again in the background."""
    agent = b.get('agent')
    if agent not in readiness.required():
        raise Bad('Unknown agent')
    pf = readiness.preflight(agent)
    st = (readiness.load()['agents'].get(agent) or {}).get('state')
    signed = bool(vendors.local_login(agent).get('logged_in')) if agent in vendors.AUTH_FILES else False
    again = signed and st != 'verifying' and (st != 'ready' or not pf['ok'])
    if again:
        subprocess.Popen([READINESS_CMD, 'verify', agent], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, cwd=os.path.expanduser('~'))
    _cache['t'] = 0
    bad = next((c for c in pf['checks'] if not c['ok']), None)
    return (f'{readiness.LABEL.get(agent, agent)}: preflight ' + ('passed' if pf['ok'] else f'failed ({bad["name"]})')
            + ('; verifying again in the background' if again else '')), {'agent': agent, 'ok': pf['ok']}


SIGNIN_SHOW = {'done': 45, 'abandoned': 120, 'failed': 86400}     # seconds on the panel after the end; a real failure stays a day


def signin_public():
    now = time.time()
    return [{k: v.get(k) for k in ('id', 'kind', 'label', 'env', 'state', 'url', 'user_code', 'message', 'started')} for v in list(_signin.values())
            if not (v['state'] in SIGNIN_SHOW and now - (v.get('ended') or now) > SIGNIN_SHOW[v['state']])]


def signin_failures():
    """Sign-ins of the last day that failed after a code was entered or while the credential was installed: only these go into "Needs you"."""
    now = time.time()
    return [v for v in list(_signin.values()) if v['state'] == 'failed' and now - (v.get('ended') or now) <= SIGNIN_SHOW['failed']]


def decision_deferrals():
    return read_json(f'{STATE_DIR}/decision-deferrals.json') or {}


def _decision_data():
    return read_json(f'{STATE_DIR}/decision-items.json') or {}


def auto_accept_proposals():
    """Small proposals that pass improve.auto_eligible (protected areas + Jev) become cards. Nothing else accepts proposals by itself."""
    mod = _improve_mod()
    with _lock:
        for p in [x for x in (read_json(PROPOSALS_FILE) or {}).get('items', []) if x.get('status') == 'new']:
            if mod.auto_eligible(p):
                try:
                    act_improve_accept('avalon-housekeeper', {'id': p['id']}, delegate=True, automatic=True)
                except Bad:
                    pass            # the owner must decide, or admit refused a P2 card over the limit


def decision_maintenance(dry_run=False, *, takeover=True):
    """Take over routine work, then write any missing owner cards outside the request lock."""
    issues = build_state(issues_only=True, dry_run=dry_run)
    data = _decision_data()
    taken = data.setdefault('taken_issues', {})
    issue_cards = data.setdefault('issues', {})
    checker = edition.touches_forbidden(_improve_mod)

    def proposals():
        return [item for item in (read_json(PROPOSALS_FILE) or {}).get('items', []) if item.get('status') == 'new']

    def apply(source, ident, title, action):
        if source == 'task':
            if ident in (_task_of.get(run) for run in _running) or any(q['task'] == ident for q in _queue):
                return False

            def take(tasks):
                task = next((item for item in tasks if item.get('id') == ident), None)
                if task is None or not decisions.task_needs_takeover(dict(task, blocked_owner=(
                        task.get('blocked_owner') or blocked_owner(task.get('blocked_on'), task)))):
                    return False
                if task['status'] == 'review':
                    task['decision_review'] = True
                for field in ('blocked_on', 'blocked_owner', 'decision', 'decision_src_hash'):
                    task.pop(field, None)
                task.update(owner='system', status='todo', decision_queued=True, run_as=None)
                return True

            if not _backlog_write(take):
                return False
        elif source == 'proposal':
            try:
                act_improve_accept('avalon-housekeeper', {'id': ident}, delegate=True, automatic=True)
            except Bad:         # Already accepted elsewhere, or the P2 intake limit (scheduler.admit) said no.
                return False
        else:
            taken[ident] = True
            _write_json_atomic(f'{STATE_DIR}/decision-items.json', data)
        audit('avalon-housekeeper', 'decision.takeover', {'id': ident, 'source': source}, True,
              f'Avalon took over: {title} (not a decision for the owner)')
        return True

    if dry_run:
        return decisions.triage(issues, backlog(), proposals(), checker, taken)

    with _lock:
        changes = decisions.triage(issues, backlog(), proposals(), checker, taken, apply) if takeover else []
        pending = list(decisions.candidates(issues, backlog(), proposals(), checker))
        if changes:
            _cache['t'] = 0

    deferrals = decision_deferrals()
    for key, item, inputs in pending:
        defer = deferrals.get(key)
        if defer and (defer.get('until') is None or defer['until'] > time.time()):
            continue
        source, ident = key.split('-', 1)
        cached = issue_cards.get(key, {}) if source == 'issue' else item
        entry = decisions.card_writer.write(inputs, cached, decisions.fallback(inputs))
        if entry is None:
            continue
        with _lock:
            if source == 'issue':
                issue_cards[key] = entry
                _write_json_atomic(f'{STATE_DIR}/decision-items.json', data)
            elif source == 'task':
                def store(tasks):
                    current = next((t for t in tasks if t.get('id') == ident), None)
                    if current and current.get('status') != 'done' and decisions.needs_arthur(current):
                        current.update(entry)

                _backlog_write(store)
            else:
                mod = _improve_mod()
                with mod._lock(mod.FILE_LOCK):
                    current = read_json(PROPOSALS_FILE) or {}
                    waiting = next((p for p in current.get('items', []) if p.get('id') == ident and p.get('status') == 'new'), None)
                    if waiting is not None:
                        waiting.update(entry)
                        mod.wjson(PROPOSALS_FILE, current)
            _cache['t'] = 0
    return changes


def act_decision(who, body):
    key, index = body.get('id'), body.get('option')
    if not isinstance(key, str) or type(index) is not int or not 0 <= index < 4:
        raise Bad('Choose an option on the decision card')
    snapshot = state()
    now = int(time.time())
    proposals = snapshot['improve']['proposals']
    deferrals = decision_deferrals()
    cards = decisions.build(snapshot['issues'], backlog(), proposals, deferrals, now,
                            edition.touches_forbidden(_improve_mod), _decision_data().get('issues'))
    card = next((item for item in cards if item['id'] == key), None)
    if not card or index >= len(card['options']):
        raise Bad('This decision is no longer waiting')
    if body.get('version') != card['version']:
        raise Bad('This decision option has changed')
    option = card['options'][index]
    action = option['act']
    if body['action'] != (action if action in (decisions.HAND, decisions.DISMISS, decisions.SNOOZE) else 'decision.choose'):
        raise Bad('This decision option has changed')
    source, ident = key.split('-', 1)
    detail = {'id': key, 'option': index, 'choice': action}

    if action == decisions.SNOOZE:
        deferrals[key] = {'until': now + 86400}
        _write_json_atomic(f'{STATE_DIR}/decision-deferrals.json', deferrals)
        return 'Reminder set for tomorrow', detail

    if source == 'proposal':
        payload = dict(option.get('payload', {}), id=ident)
        if action in ('improve.accept', decisions.HAND):
            msg, _ = act_improve_accept(who, payload, delegate=action == decisions.HAND)
        elif action in ('improve.dismiss', decisions.DISMISS):
            msg, _ = act_improve_dismiss(who, payload)
        else:
            raise Bad('This option does not apply to a proposal')
        return msg, detail

    if source == 'task':
        if any(_task_of.get(run) == ident for run in _running) or any(q['task'] == ident for q in _queue):
            raise Bad('Wait for the task to finish before choosing this option')
        if action == 'backlog.set' and option.get('payload', {}).get('status') != 'done':
            raise Bad('This option must close the task')
        if action not in (decisions.HAND, decisions.DISMISS, 'backlog.set'):
            raise Bad('This option does not apply to a task')

        def update(tasks):
            task = next((t for t in tasks if t.get('id') == ident), None)
            if not task or task['status'] == 'done':
                raise Bad('This task is already closed')
            for field in ('blocked_on', 'blocked_owner', 'handoff', 'resume_after', 'decision', 'decision_src_hash', 'decision_queued', 'needs_arthur'):
                task.pop(field, None)
            if action == decisions.HAND:
                task.update(status='todo', owner='system', decision_queued=True, run_as=None)
                if option.get('payload', {}).get('mode') == 'read':
                    task['kind'] = 'research'
            else:
                task.update(status='done')
                task.pop('repeat', None)
                task.pop('repeat_hour', None)

        _backlog_write(update)
        return ('Queued for Avalon' if action == decisions.HAND else 'Task closed'), detail

    msg = 'Alert closed'
    if action in decisions.ISSUE_ACTIONS:
        msg, _ = ACTIONS[action](who, option.get('payload', {}))
    elif action == decisions.HAND:
        def enqueue(tasks):
            if any(t.get('decision_source') == key for t in tasks):
                return
            tasks.append({'id': os.urandom(4).hex(), 'title': card['title'], 'note': card['details'][:2000],
                          'kind': 'research', 'status': 'todo', 'added': now, 'added_by': who,
                          'owner': 'system', 'decision_queued': True, 'decision_source': key})

        _backlog_write(enqueue)
        msg = 'Queued for Avalon'
    elif action != decisions.DISMISS:
        raise Bad('This option does not apply to an alert')
    deferrals[key] = {'until': None}
    _write_json_atomic(f'{STATE_DIR}/decision-deferrals.json', deferrals)
    return msg, detail


_auto_actions = {} if not signin_auto.loaded() else {'signin.start': act_signin_start, 'signin.code': act_signin_code, 'signin.cancel': act_signin_cancel}
# these run commands that may take long, so they do not take the global lock
SLOW_ACTIONS = {'signin.guided.check', 'readiness.check', 'quota.refresh', 'logins.check', 'wt.apply', 'checks.run', 'memory.save', 'memory.create', 'talk.archive', 'talk.archive_old'}
ACTIONS = {'vault.put': act_vault_put, 'vault.rollback': act_vault_rollback, 'vault.meta': act_vault_meta, 'vault.remove': act_vault_remove, 'improve.accept': act_improve_accept, 'improve.dismiss': act_improve_dismiss, 'improve.run': act_improve_run, 'checks.run': act_checks_run, 'quota.refresh': act_quota_refresh, 'wt.apply': act_wt, 'backlog.unqueue': act_backlog_unqueue, 'talk.stop': act_talk_stop, **_auto_actions, 'signin.guided.start': guided_signin.act_start, 'signin.guided.check': guided_signin.act_check, 'readiness.check': act_readiness_check, 'security.reviewed': act_security_reviewed, 'claude.reset_used': act_claude_reset_used, 'talk.ask': act_talk_ask, 'backlog.run': act_backlog_run, 'settings.set': act_settings_set, 'language.set': act_language_set, 'api.switch': act_api_switch, 'screen.open': act_screen_open, 'screen.close': act_screen_close, 'memory.save': act_memory_save, 'memory.create': act_memory_create, 'backlog.add': act_backlog_add, 'backlog.set': act_backlog_set, 'backlog.remove': act_backlog_remove, 'backlog.repeat': act_backlog_repeat,
           'inbox.send': act_inbox_send, 'logins.check': act_logins_check,
           'talk.archive': act_talk_archive, 'talk.archive_old': act_talk_archive_old,
           'decision.choose': act_decision, 'hand_to_system': act_decision, 'dismiss': act_decision, 'snooze': act_decision}


_state_lock = __import__('threading').Lock()


def state():
    with _state_lock:               # many requests at once compute it only once
        if time.time() - _cache['t'] > 8:
            with perf.timed('@build_state'):
                _cache['v'] = build_state()
            _cache['t'] = time.time()
        return _cache['v']


_ws_clients = {'n': 0, 'last_seen': 0.0, 'set': set()}
_ws_lock = __import__('threading').Lock()
WS_MAX = 3


_maint = {'day': None, 'hour': None}

def _clean_signins(now=None):
    """Leftovers of sign-ins: forget records that ended a day ago; delete folders in SIGNIN_DIR older than a day that no running sign-in uses."""
    now = now or time.time()
    for sid, v in list(_signin.items()):
        if v['state'] in SIGNIN_SHOW and now - (v.get('ended') or now) > 86400:
            _signin.pop(sid, None)
    live = {v['work'] for v in list(_signin.values()) if v['state'] not in SIGNIN_SHOW}
    try:
        names = os.listdir(SIGNIN_DIR)
    except OSError:
        return
    for n in names:
        p = os.path.join(SIGNIN_DIR, n)
        try:
            if p not in live and re.fullmatch(r'[0-9a-f]{10}', n) and now - os.lstat(p).st_mtime > 86400:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def _clean_progress():
    """Remove progress files older than 6 hours that no running job uses (only files of this account)."""
    now, uid = time.time(), os.getuid()
    active = set(_progress_file.copy().values())
    paths = []
    prog_dir = f'{STATE_DIR}/progress'
    try:
        paths.extend(os.path.join(prog_dir, f) for f in os.listdir(prog_dir))
    except OSError:
        pass
    paths.extend(glob.glob('/tmp/avalon-progress-*.jsonl'))
    active_dir = f'{STATE_DIR}/dispatch-active'
    for p in glob.glob(f'{active_dir}/*.json') + glob.glob(f'{active_dir}/*.tmp'):
        pid = os.path.basename(p).split('.')[0]
        if not pid.isdigit() or activity.read(active_dir, int(pid)) is None:
            paths.append(p)
    for p in paths:
        if p in active:
            continue
        try:
            st = os.lstat(p)
            if st.st_uid == uid and now - st.st_mtime > 6 * 3600:
                os.remove(p)
        except OSError:
            pass


def fresh_claude_usage():
    """The newer of the two Claude quota readings; none if it is older than 3 hours."""
    cands = [clean_usage(read_json(f'{host_paths.STATE}/usage/claude.json')), clean_usage(read_json(f'{host_paths.STATUS}/claude-usage.json'))]
    u = max([c for c in cands if c and c.get('checked_at')], key=lambda c: c['checked_at'], default=None)
    return u if u and time.time() - u['checked_at'] < 3 * 3600 else None


_notify = {}


def _notify_mod():
    if 'm' not in _notify:
        import importlib.machinery, importlib.util
        path = os.path.join(SOURCE_ROOT, 'skills', 'notify', 'notify')
        ld = importlib.machinery.SourceFileLoader('avalon_notify', path)
        sp = importlib.util.spec_from_loader('avalon_notify', ld)
        m = importlib.util.module_from_spec(sp)
        ld.exec_module(m)
        _notify['m'] = m
    return _notify['m']


_goal_idle = {'thread': None}


def goal_idle_sweep(now, model=None):
    """Goal talks idle past limits.talk_idle_minutes finish themselves (goals_talk.finish_idle). Runs on its own thread so a slow
    tidy-up never holds the housekeeper; while one sweep still runs the next minute's is skipped. Returns the thread (None if skipped)."""
    t = _goal_idle['thread']
    if t is not None and t.is_alive():
        return None

    def run():
        try:
            for gid_, sid_, res_ in goals_talk.finish_idle(model or _goal_talk_model, now):
                print(f'goal talk {gid_}/{sid_} idle finish: {res_}')
        except Exception:
            traceback.print_exc()
    t = _goal_idle['thread'] = threading.Thread(target=run, name='goal-idle-sweep', daemon=True)
    t.start()
    return t


def housekeeper():
    """Background work, once a minute."""
    browser_since = None
    hk_t0 = None
    try:
        decision_maintenance(takeover=False)
    except Exception:
        traceback.print_exc()
    _maint['decision_hour'] = int(time.time() // 3600)
    while True:
        if hk_t0 is not None:          # how long the last round took (perf.py; `continue` comes here too)
            perf.record('@housekeeper', (time.monotonic() - hk_t0) * 1000)
        time.sleep(60)
        hk_t0 = time.monotonic()
        try:
            with _lock:
                _drain_queue()      # first: on a full disk the steps below may fail
            cfg, now = settings(), time.time()
            cur_hr = int(now // 3600)
            today_ = datetime.datetime.now(TZ).strftime('%Y-%m-%d')
            if _maint['day'] != today_:
                _maint['day'] = today_
                _rotate_jsonl(f'{STATE_DIR}/{conductor_ledgers.DISPATCH_LOG}', 4 * 1024 * 1024, 2000)
                _rotate_jsonl(TALK, 16 * 1024 * 1024, 8000)
                _rotate_jsonl(AUDIT, 2 * 1024 * 1024, 2000)
                _rotate_jsonl(QUEUE_EVENTS, 512 * 1024, 2000)
                _rotate_jsonl(f'{STATE_DIR}/vault-access.jsonl', 1 * 1024 * 1024, 2000)
                _rotate_jsonl(brain.LEDGER, 2 * 1024 * 1024, 1000, keep_days=120)
                _clean_uploads()
            try:                        # red lights go to Discord (skills/notify; without a key in the vault they are only recorded)
                issues = state().get('issues') or []
                if edition.HAS_NOTIFY:
                    _notify_mod().tick([issue for issue in issues if issue.get('owner') != 'system'], now)
            except Exception:
                traceback.print_exc()
            if _maint['decision_hour'] != cur_hr:
                _maint['decision_hour'] = cur_hr
                try:
                    decision_maintenance(takeover=False)
                    if edition.present('orchestration/improve.py'):
                        auto_accept_proposals()
                except Exception:
                    traceback.print_exc()
            if _maint['hour'] != cur_hr:
                _maint['hour'] = cur_hr
                try:
                    talk_auto_archive(now)
                except Exception:
                    traceback.print_exc()
                _clean_progress()
                _clean_signins()
                # Preflight and verification of sign-ins (readiness.py), hourly; --after-deploy after a restart: blocked ones are checked at once
                readiness.spawn('tick', *(['--after-deploy'] if not _maint.get('readiness_ran') else []))
                _maint['readiness_ran'] = True
            goal_idle_sweep(time.time())        # every minute, in its own thread: a slow model reply must not delay the self-repair. Not `now`: the steps above can take minutes
            self_heal()
            # 1. The browser on the virtual screen: close it if nobody watches and it is open longer than the set minutes (it stays signed in)
            pids = screen_browser_pids()
            if not pids:
                browser_since = None
            else:
                browser_since = browser_since or now
                idle_from = max(browser_since, _ws_clients['last_seen'])
                if _ws_clients['n'] == 0 and now - idle_from > cfg['screen_idle_close_min'] * 60:
                    for pid in pids:
                        try:
                            os.kill(pid, 15)
                        except OSError:
                            pass
                    audit('avalon', 'screen.close', {'reason': 'idle'}, True, f'Browser closed after {cfg["screen_idle_close_min"]} idle minutes')
                    browser_since = None
        except Exception:
            traceback.print_exc()


NEED_LOCAL_TOKEN = object()     # who(): direct local access without the right token (401; every other refusal is 403)


def _deny(handler, user):
    """Local without the right token → 401; anything else (not signed in at Cloudflare, wrong Host) → 403. Gives no reason."""
    if user is NEED_LOCAL_TOKEN:
        if local_session.wants_page(handler):       # a browser at a local install: say how to sign in
            return local_session.page(handler)
        return handler._send(401, b'unauthorized', 'text/plain')
    if user == access.NOT_SET_UP:
        return handler._send(403, user.encode(), 'text/plain')
    return handler._send(403, b'forbidden', 'text/plain')


def metrics_text(st):
    """Body of /metrics: one HELP/TYPE per metric, and all samples of a name together (Prometheus refuses repeated headers)."""
    head, rows, order = {}, {}, []
    for line in _metrics_text_raw(st).splitlines():
        if line.startswith('# HELP ') or line.startswith('# TYPE '):
            kind, name = line.split(' ', 3)[1:3]
            if name not in rows:
                rows[name] = []
                order.append(name)
            head.setdefault((name, kind), line)
        elif line:
            name = line.split('{', 1)[0].split(' ', 1)[0]
            if name not in rows:
                rows[name] = []
                order.append(name)
            rows[name].append(line)
    out = []
    for name in order:
        out += [head[k] for k in ((name, 'HELP'), (name, 'TYPE')) if k in head] + rows[name]
    return '\n'.join(out) + '\n'


def grafana_socket():
    """Grafana listens only on a unix socket in our home (mode 0600, folder 700, no TCP port), so other local accounts cannot connect."""
    return os.environ.get('AVALON_GRAFANA_SOCKET') or f'{host_paths.STATE}/observability/grafana.sock'


class _GrafanaConn(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(grafana_socket())


GRAFANA_USER_HEADER = 'X-Avalon-Grafana-User'     # the identity that Grafana's auth.proxy trusts: set only here
_HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te', 'trailer', 'transfer-encoding', 'upgrade',
        'content-length', 'date', 'server'}
# Never passed on to Grafana: identity headers (dropped if they come from outside, then set here), the Cloudflare token, the local token
_GRAFANA_DROP = _HOP | {GRAFANA_USER_HEADER.lower(), 'cf-access-jwt-assertion', 'x-avalon-local', 'x-avalon-test'}


def _is_grafana(path):
    p = path.partition('?')[0]
    return p == '/grafana' or p.startswith('/grafana/')


def grafana_proxy(handler, user):
    """/grafana/ goes to the local Grafana (sub-path), only for the signed-in owner; the identity is in Grafana's auth.proxy header."""
    if edition.DEMO:                # nothing on this machine is asked (docs/demo-mode.md)
        return handler._send(404, b'not found', 'text/plain')
    if user == 'local' or not isinstance(user, str) or not user:
        return handler._send(403, f'Sign in through {SITE_HOST} to use Grafana.'.encode(), 'text/plain')
    if handler.command not in ('GET', 'HEAD') and handler.headers.get('Origin') not in _origins():
        return handler._send(403, b'Blocked: unexpected origin.', 'text/plain')
    if handler.path.partition('?')[0] == '/grafana':
        handler.send_response(302)
        handler.send_header('Location', '/grafana/')
        handler.send_header('Content-Length', '0')
        handler.end_headers()
        return
    try:
        n = int(handler.headers.get('Content-Length') or 0)
    except ValueError:
        n = -1
    if not 0 <= n <= 16 * 1024 * 1024:
        return handler._send(400, b'bad request size', 'text/plain')
    body = handler.rfile.read(n) if n else None
    fwd = {}
    for k, v in handler.headers.items():
        if k.lower() in _GRAFANA_DROP:
            continue
        if k.lower() == 'cookie':        # Grafana never gets a sign-in cookie
            v = '; '.join(c for c in v.split(';') if c.strip() and not c.strip().startswith(('CF_Authorization=', local_session.COOKIE)))
            if not v:
                continue
        fwd[k] = v
    fwd[GRAFANA_USER_HEADER] = user
    conn = _GrafanaConn('localhost', timeout=30)
    try:
        conn.request(handler.command, handler.path, body, fwd)
        r = conn.getresponse()
        data = r.read()
    except (OSError, http.client.HTTPException):
        return handler._send(502, b'Grafana is not reachable right now.', 'text/plain')
    finally:
        conn.close()
    handler.send_response(r.status)
    for k, v in r.getheaders():
        if k.lower() not in _HOP:
            handler.send_header(k, v)
    handler.send_header('Content-Length', str(len(data)))
    try:
        handler.end_headers()
        if handler.command != 'HEAD':
            handler.wfile.write(data)
    except ConnectionError:
        handler.close_connection = True


class Handler(BaseHTTPRequestHandler):
    timeout = 30            # drop a connection after 30 idle seconds

    def version_string(self):
        return 'Avalon'     # the Server header: not which Python runs here

    def handle_one_request(self):
        # How long each request takes (only path and milliseconds, see perf.py); not on a test site, to keep its numbers out
        t0 = time.monotonic()
        try:
            super().handle_one_request()
        finally:
            if not TEST_MODE and getattr(self, 'command', None) and getattr(self, 'path', None):
                perf.record(perf.route_key(self.path), (time.monotonic() - t0) * 1000)

    def _page(self, filename, body=None):
        nonce = base64.b64encode(os.urandom(16)).decode()
        try:
            body = page_cache.read(self, filename, HERE) if body is None else edition.page(body)
            html = body.replace(b'<script>', f'<script nonce="{nonce}">'.encode()).replace(b'<script type="module">', f'<script type="module" nonce="{nonce}">'.encode())
        except FileNotFoundError:
            print(f'[hub-web] page file missing: {filename}', file=sys.stderr, flush=True)
            return self._send(404, b'Not found', 'text/plain; charset=utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Security-Policy',
                         f"default-src 'self'; script-src 'self' 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; "
                         f"font-src 'self'; connect-src 'self' wss://{SITE_HOST} ws://127.0.0.1:* ws://localhost:*; "
                         "object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(html)

    def _send(self, code, body, ctype, headers=()):
        body = edition.demo_body(body) if edition.DEMO else body
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        for name, value in headers:
            self.send_header(name, value)
        try:
            self.end_headers()
            self.wfile.write(body)
        except ConnectionError:
            # The client is gone, so this connection cannot carry another answer.
            self.close_connection = True

    def who(self):
        """Returns (identity, allowed). Through Cloudflare, a valid Access identity is required.
        Direct from this machine (no Cloudflare header), the right X-Avalon-Local token makes it `local`, which may only read."""
        if self.headers.get('Cf-Access-Jwt-Assertion') and not (access.TEAM and access.AUD):
            return (access.NOT_SET_UP, False)       # says why on the page; nothing is asked outside, nobody gets in
        host = (self.headers.get('Host') or '').lower()
        if host not in (SITE_HOST, f'127.0.0.1:{PORT}', f'localhost:{PORT}'):
            return (None, False)
        token = self.headers.get('Cf-Access-Jwt-Assertion')
        via_cf = any(self.headers.get(h) for h in ('Cf-Ray', 'Cf-Connecting-Ip', 'Cdn-Loop', 'X-Forwarded-For'))
        if token:
            email, err = access.verify(token)
            return (email, True) if email else (None, False)
        if via_cf:
            return (None, False)
        # Only for a second process in tests (another port and this variable set on purpose): treats local as signed in, to see pages for the owner
        tok = os.environ.get('AVALON_TEST_OWNER') or ''
        if len(tok) >= 24 and PORT != 8790 and self.headers.get('X-Avalon-Test') == tok:
            return ('test-owner@local', True)
        if edition.DEMO and PORT != 8790:      # demo mode (docs/demo-mode.md): local visitors see made-up data, read-only (do_POST / _other)
            return ('demo@local', True)
        if local_session.signed_in(self):      # a local install: the browser that `avalon open` signed in is the owner
            return (local_session.USER, True)
        # Local access needs a token that only this account can read: other accounts reach the port, but must not read handovers and memory
        got = self.headers.get(host_paths.LOCAL_TOKEN_HEADER) or ''
        try:
            want = host_paths.local_token(check=False)   # compares the token that came in, never sends it out
        except (OSError, ValueError):
            want = ''
        if want and hmac.compare_digest(got.encode(), want.encode()):
            return ('local', True)
        return (NEED_LOCAL_TOKEN, False)

    def screen_ws(self):
        import base64, hashlib, socket, struct, threading
        key = self.headers.get('Sec-WebSocket-Key')
        if not key or self.headers.get('Upgrade', '').lower() != 'websocket':
            return self._send(400, b'websocket only', 'text/plain')
        if len(_ws_clients['set']) >= WS_MAX:
            return self._send(503, b'too many screen viewers', 'text/plain')
        try:
            vnc = socket.socket(socket.AF_UNIX)
            vnc.connect(VNC_SOCK)
        except OSError:
            return self._send(503, b'screen not running', 'text/plain')
        accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
        head = f'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n'
        if 'binary' in self.headers.get('Sec-WebSocket-Protocol', ''):
            head += 'Sec-WebSocket-Protocol: binary\r\n'
        conn = self.connection
        conn.sendall((head + '\r\n').encode())
        self.close_connection = True
        wlock = threading.Lock()

        def frame(op, data):
            n = len(data)
            h = bytes([0x80 | op]) + (bytes([n]) if n < 126 else b'\x7e' + struct.pack('>H', n) if n < 65536 else b'\x7f' + struct.pack('>Q', n))
            with wlock:
                conn.sendall(h + data)

        def down():
            try:
                while True:
                    d = vnc.recv(65536)
                    if not d:
                        break
                    frame(2, d)
            except OSError:
                pass
            finally:
                for s_ in (conn, vnc):
                    try:
                        s_.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        me = object()
        with _ws_lock:
            _ws_clients['set'].add(me)
            _ws_clients['n'] = len(_ws_clients['set'])
        conn.settimeout(90)                 # no frame at all (pong included) for 90 seconds = disconnected
        alive = {'ok': True}

        def pinger():
            while alive['ok']:
                time.sleep(25)
                try:
                    frame(9, b'')
                except OSError:
                    break

        threading.Thread(target=down, daemon=True).start()
        threading.Thread(target=pinger, daemon=True).start()
        rd = self.rfile
        try:
            while True:
                h = rd.read(2)
                if len(h) < 2:
                    break
                op, n = h[0] & 0x0f, h[1] & 0x7f
                if n == 126:
                    n = struct.unpack('>H', rd.read(2))[0]
                elif n == 127:
                    n = struct.unpack('>Q', rd.read(8))[0]
                if n > 1 << 20 or not h[1] & 0x80:
                    break
                if op >= 8 and n > 125:
                    break
                mask = rd.read(4)
                if len(mask) < 4:
                    break
                data = rd.read(n)
                if len(data) < n:
                    break
                data = bytes(c ^ mask[i & 3] for i, c in enumerate(data)) if n < 64 else (int.from_bytes(data, 'big') ^ int.from_bytes((mask * (n // 4 + 1))[:n], 'big')).to_bytes(n, 'big')
                if op == 8:
                    break
                if op == 9:
                    frame(10, data)
                elif op in (0, 1, 2):
                    vnc.sendall(data)
        except (OSError, struct.error):
            pass
        finally:
            alive['ok'] = False
            with _ws_lock:
                _ws_clients['set'].discard(me)
                _ws_clients['n'] = len(_ws_clients['set'])
                _ws_clients['last_seen'] = time.time()
            for s_ in (conn, vnc):
                try:
                    s_.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            vnc.close()

    def _api_v1(self, method):
        """/api/v1 (docs/api/): its own switches and credentials, see avalon/api_v1.py; the switches come first."""
        via_cf = any(self.headers.get(h) for h in ('Cf-Ray', 'Cf-Connecting-Ip', 'Cdn-Loop', 'X-Forwarded-For', 'Cf-Access-Jwt-Assertion'))
        loopback = self.client_address[0] in ('127.0.0.1', '::1') and not via_cf
        session = lambda: (lambda u, ok: ok and u not in ('local', NEED_LOCAL_TOKEN) and (method == 'GET' or (     # noqa: E731  owner; writes need the site's origin
            self.headers.get('Origin') in _origins() and self.headers.get('X-Avalon') == '1')))(*self.who())
        n = max(0, int(self.headers.get('Content-Length') or 0)) if method in api_v1.BODY_METHODS else 0
        raw = self.rfile.read(n) if n <= 65536 else b'too large'      # oversize answers malformed_json, after the switches
        code, out = api_v1.handle(method, self.path, self.headers, raw, loopback, session)
        return self._send(code, json.dumps(out, ensure_ascii=False).encode(), 'application/json; charset=utf-8')

    def do_POST(self):
        if edition.DEMO:
            return self._send(403, b'{"ok":false,"error":"demo is read-only"}', 'application/json')
        if self.path.startswith('/api/v1/'):
            return self._api_v1('POST')
        user, ok = self.who()
        j = lambda code, obj: self._send(code, json.dumps(obj, ensure_ascii=False).encode(), 'application/json; charset=utf-8')
        if not ok:
            return _deny(self, user)
        if _is_grafana(self.path):
            return grafana_proxy(self, user)
        if self.path == '/api/upload':
            if user == 'local':
                return j(403, {'ok': False, 'msg': f'Sign in through {SITE_HOST} to attach files.'})
            if self.headers.get('Origin') not in _origins() or self.headers.get('X-Avalon') != '1':
                return j(403, {'ok': False, 'msg': 'Blocked: unexpected origin.'})
            try:
                n = int(self.headers.get('Content-Length') or 0)
                if not 0 < n <= 8 * 1024 * 1024:
                    raise Bad('Images can be up to 8 MB each')
                name = save_upload(self.rfile.read(n))
                audit(user, 'talk.attach', {'file': name, 'bytes': n}, True, 'Image attached')
                return j(200, {'ok': True, 'id': name})
            except Bad as e:
                return j(400, {'ok': False, 'msg': str(e)})
        if self.path == '/api/quest-request':       # the owner's board move → request file; the scheduler decides and answers
            if user == 'local':
                return j(403, {'ok': False, 'msg': f'Sign in through {SITE_HOST} to make changes.'})
            if self.headers.get('Origin') not in _origins() or self.headers.get('X-Avalon') != '1':
                return j(403, {'ok': False, 'msg': 'Blocked: unexpected origin.'})
            try:
                n = int(self.headers.get('Content-Length') or 0)
                if not 0 < n <= 4096:
                    raise ValueError
                body = json.loads(self.rfile.read(n))
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return j(400, {'ok': False, 'msg': 'bad request'})
            words = body.get('words')
            sent, value = quest_requests.submit(_quest_request_dir(), body.get('action'), body.get('quest'), body.get('target'),
                                                body.get('where'), words=words, who=user, option=body.get('option'),
                                                children=body.get('children'))
            logged = {k: body.get(k) for k in ('action', 'quest', 'target', 'where', 'children')}
            logged['words_len'] = len(words.strip()) if isinstance(words, str) else 0      # never the words themselves
            audit(user, 'quest.request', logged if sent else {}, sent,
                  'Move sent to the scheduler' if sent else str(value))
            return j(202, {'ok': True, 'id': value}) if sent else j(400, {'ok': False, 'msg': value})
        if self.path == '/api/quest-confirm':       # the owner's answer to a visual card waiting before deploy: confirm deploys, reject reverts the merge
            if user == 'local':
                return j(403, {'ok': False, 'msg': f'Sign in through {SITE_HOST} to make changes.'})
            if self.headers.get('Origin') not in _origins() or self.headers.get('X-Avalon') != '1':
                return j(403, {'ok': False, 'msg': 'Blocked: unexpected origin.'})
            try:
                n = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(n)) if 0 < n <= 4096 else None
                qid, answer = body.get('quest'), body.get('answer')
                if not (isinstance(qid, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', qid) and answer in ('confirm', 'reject')):
                    raise ValueError
            except (ValueError, AttributeError):
                return j(400, {'ok': False, 'msg': 'bad request: quest and answer (confirm or reject) are required'})
            state_dir = _quest_request_dir()
            ok = bool(owner_wait.visual_run(state_dir, qid))
            if ok:
                import scheduler
                words = body['reason'].strip() if isinstance(body.get('reason'), str) else ''
                if words and (problem := quest_requests.words_problem(words)):
                    return j(400, {'ok': False, 'msg': problem})
                try:
                    with open(os.path.join(state_dir, 'scheduler.lock'), 'a') as lk:
                        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        ok = quest_requests.answer_visual(state_dir, qid, answer, words)
                except BlockingIOError:
                    return j(409, {'ok': False, 'msg': 'The scheduler is updating this card. Try again.'})
                if ok:
                    scheduler._append(os.path.join(state_dir, 'scheduler-actions.jsonl'),
                                      {'id': qid, 'action': answer, 'step': 'confirm', 'actor': user,
                                       'why': words or answer, 'reason': 'visual confirmation answered',
                                       'ts': time.strftime('%Y-%m-%dT%H:%M:%S%z')})
            audit(user, 'quest.confirm', {'quest': qid, 'answer': answer}, ok, 'Answer sent to the scheduler' if ok else 'Card is not waiting for confirmation')
            return j(202, {'ok': True}) if ok else j(409, {'ok': False, 'msg': 'This card is not waiting for your confirmation.'})
        if self.path == '/api/quest-owner':         # the owner's answer when the second review still rejects: merge (blockers → follow-ups) / one more round / park
            if user == 'local':
                return j(403, {'ok': False, 'msg': f'Sign in through {SITE_HOST} to make changes.'})
            if self.headers.get('Origin') not in _origins() or self.headers.get('X-Avalon') != '1':
                return j(403, {'ok': False, 'msg': 'Blocked: unexpected origin.'})
            import quest_runner
            try:
                n = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(n)) if 0 < n <= 4096 else None
                qid, choice = body.get('quest'), body.get('choice')
                if not (isinstance(qid, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', qid) and choice in quest_runner.OWNER_CHOICES):
                    raise ValueError
            except (ValueError, AttributeError):
                return j(400, {'ok': False, 'msg': 'bad request: quest and choice (merge, round or park) are required'})
            words = body['reason'].strip() if isinstance(body.get('reason'), str) else ''
            if words and (problem := quest_requests.words_problem(words)):
                return j(400, {'ok': False, 'msg': problem})
            state_dir = _quest_request_dir()
            try:                                    # same lock as the confirm route: the scheduler cannot take the timeout default in between
                with open(os.path.join(state_dir, 'scheduler.lock'), 'a') as lk:
                    fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    ok = quest_runner.answer_owner(qid, choice, 'owner', words, base=state_dir)
            except BlockingIOError:
                return j(409, {'ok': False, 'msg': 'The scheduler is updating this card. Try again.'})
            audit(user, 'quest.owner', {'quest': qid, 'choice': choice}, ok, 'Answer sent to the scheduler' if ok else 'Card is not waiting for this answer')
            return j(202, {'ok': True}) if ok else j(409, {'ok': False, 'msg': 'This card is not waiting for your answer.'})
        if self.path == '/api/rule-proposals':      # rule proposals, owner only (avalon/rule_proposals.py); errors are {ok:false, error:code}
            if user in ('local', NEED_LOCAL_TOKEN) or self.headers.get('Authorization'):
                return j(403, {'ok': False, 'error': 'owner_only'})
            if self.headers.get('Origin') not in _origins() or self.headers.get('X-Avalon') != '1':
                return j(403, {'ok': False, 'error': 'bad_origin'})
            try:
                n = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(n)) if 0 < n <= 4096 else None
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return j(400, {'ok': False, 'error': 'bad_request'})
            try:
                with _lock:
                    out = rule_proposals.act(user, body)
            except rule_proposals.Refused as e:
                out, code = {'ok': False, 'error': e.code}, e.status
            else:
                code = 200
            if not TEST_MODE:
                audit(user, 'rule_proposals', {k: body.get(k) for k in ('action', 'id', 'value')}, out['ok'], out.get('error') or 'ok')
            return j(code, out)
        if self.path in ('/api/quest-matrix/cell', '/api/quest-matrix/reset', '/api/quest-matrix/auto'):     # rule matrix: set a cell / reset / Auto
            if user == 'local':
                return j(403, {'ok': False, 'msg': f'Sign in through {SITE_HOST} to make changes.'})
            if self.headers.get('Origin') not in _origins() or self.headers.get('X-Avalon') != '1':
                return j(403, {'ok': False, 'msg': 'Blocked: unexpected origin.'})
            try:
                n = int(self.headers.get('Content-Length') or 0)
                if not 0 <= n <= 4096:
                    raise ValueError('bad request size')
                body = json.loads(self.rfile.read(n) or b'{}')
                if self.path.endswith('/auto'):
                    if not isinstance(body, dict) or not body.keys() & {'auto', 'goal'} or body.keys() - {'auto', 'goal'}:
                        raise ValueError('Expected auto and/or goal')
                    out = {'ok': True, **model_matrix.set_auto(body.get('auto'), body.get('goal'), _matrix_auto_path())}
                elif self.path.endswith('/reset'):
                    out = {'ok': True, 'cleared': rules_matrix.reset(STATE_DIR, TEST_MODE)}
                else:
                    out = {'ok': True, 'cell': rules_matrix.set_square(STATE_DIR, body, TEST_MODE)}
            except ValueError as e:
                return j(400, {'ok': False, 'msg': str(e) or 'bad request'})
            if not TEST_MODE:     # a test site does not write to the real audit log
                audit(user, 'quest.matrix', body if isinstance(body, dict) else {}, True, self.path.rsplit('/', 1)[1])
            return j(200, out)
        new = self.path.startswith('/api/ui/')
        if self.path != '/api/action' and not (new and edition.served(self.path)):     # hidden in this edition: 404 before any other answer
            return self._send(404, b'not found', 'text/plain')
        # Only the signed-in owner may write, never `local` (direct from this machine); requests from other sites are refused too
        if user == 'local':
            return j(403, {'ok': False, 'msg': f'Sign in through {SITE_HOST} to make changes.'})
        if self.headers.get('Origin') not in _origins() or self.headers.get('X-Avalon') != '1':
            return j(403, {'ok': False, 'msg': 'Blocked: unexpected origin.'})
        if new:
            return ui_routes.post(self, user, self.path, _ui_site())
        try:
            n = int(self.headers.get('Content-Length') or 0)
            if not 0 < n <= 65536:
                raise Bad('bad request size')
            body = json.loads(self.rfile.read(n))
            action = body.get('action')
            if not edition.HAS_VAULT and action in ACTIONS and action.startswith('vault.'):
                return self._send(404, b'not available in this edition', 'text/plain')
            if action not in ACTIONS or not edition.action_ok(action):
                raise Bad('unknown action')
        except (Bad, ValueError) as e:
            return j(400, {'ok': False, 'msg': str(e) if isinstance(e, Bad) else 'bad request'})
        try:
            if action in SLOW_ACTIONS:
                msg, detail = ACTIONS[action](user, body)
            else:
                with _lock:
                    msg, detail = ACTIONS[action](user, body)
            audit(user, action, detail, True, msg)
            _cache['t'] = 0
            return j(200, {'ok': True, 'msg': msg, 'detail': detail if action.startswith('talk.') or action == 'memory.save' else None})
        except Bad as e:
            audit(user, action, {}, False, str(e))
            return j(400, {'ok': False, 'msg': str(e)})
        except Exception as e:
            traceback.print_exc()
            audit(user, action, {}, False, type(e).__name__)
            return j(500, {'ok': False, 'msg': 'Something went wrong on the server.'})

    def _grafana_only(self):
        user, ok = self.who()
        if not ok:
            return _deny(self, user)
        if not _is_grafana(self.path):
            return self._send(404, b'not found', 'text/plain')
        return grafana_proxy(self, user)

    def _other(self, method):
        if edition.DEMO:
            return self._send(403, b'{"ok":false,"error":"demo is read-only"}', 'application/json')
        return self._api_v1(method) if self.path.startswith('/api/v1/') else self._grafana_only()

    def do_PUT(self):
        return self._other('PUT')

    def do_PATCH(self):
        return self._other('PATCH')

    def do_DELETE(self):
        return self._other('DELETE')

    def do_GET(self):
        if self.path.startswith('/api/v1/'):
            return self._api_v1('GET')
        path, _, query = self.path.partition('?')
        if path == '/open' and local_session.enabled():
            return local_session.open_link(self, query)
        user, ok = self.who()
        if not ok:
            return _deny(self, user)
        if not page_cache.served(self, path):        # public edition: private pages and their API are not there at all
            return self._send(404, b'not found', 'text/plain')
        if _is_grafana(path):
            return grafana_proxy(self, user)
        if path.startswith('/screen'):
            # Seeing the screen means being able to use that browser: only the signed-in owner, never direct local access
            if user == 'local' and not os.environ.get('AVALON_TEST_LOCAL_SCREEN'):
                return self._send(403, f'Sign in through {SITE_HOST} to use the screen.'.encode(), 'text/plain')
            if path == '/screen/ws':
                if self.headers.get('Origin') != (f'http://127.0.0.1:{PORT}' if user == 'local' else ORIGIN):
                    return self._send(403, b'forbidden', 'text/plain')
                return self.screen_ws()
            if path in ('/screen', '/screen/'):
                return self._page('screen.html')
            base = '/usr/share/novnc'
            full = os.path.realpath(os.path.join(base, path[len('/screen/'):]))
            if not full.startswith(base + '/core/') and not full.startswith(base + '/vendor/') or not full.endswith('.js') or not os.path.isfile(full):
                return self._send(404, b'not found', 'text/plain')
            with open(full, 'rb') as f:
                return self._send(200, f.read(), 'text/javascript; charset=utf-8')
        if path.startswith('/api/upload/'):
            fp = None if user == 'local' else upload_path(path[len('/api/upload/'):])
            if not fp:
                return self._send(404, b'not found', 'text/plain')
            with open(fp, 'rb') as f:
                return self._send(200, f.read(), IMG_TYPES[fp.rsplit('.', 1)[1]])
        if path == '/api/talk':
            if user == 'local':
                return self._send(403, f'Sign in through {SITE_HOST} to see conversations.'.encode(), 'text/plain')
            import urllib.parse
            th = urllib.parse.parse_qs(query).get('thread', [''])[0]
            body = {'messages': talk_thread(th)} if th else {'sessions': talk_sessions()}
            return self._send(200, json.dumps(body, ensure_ascii=False).encode(), 'application/json; charset=utf-8')
        if path == '/api/wt/diff':
            if user == 'local':
                return self._send(403, f'Sign in through {SITE_HOST} to see changes.'.encode(), 'text/plain')
            import urllib.parse
            wid = urllib.parse.parse_qs(query).get('id', [''])[0]
            if not re.fullmatch(r'wt-[0-9a-f]{8}', wid) or edition.DEMO:
                return self._send(404, b'not found', 'text/plain')
            try:
                r = subprocess.run(['git', '-C', CORE, 'diff', f'HEAD...avalon/{wid}'], capture_output=True, text=True, errors='replace', timeout=10)
            except (subprocess.TimeoutExpired, OSError):
                return self._send(504, b'git diff timed out', 'text/plain')
            if r.returncode != 0:
                return self._send(404, b'not found', 'text/plain')
            d = r.stdout
            if len(d) > 200000:
                d = d[:200000] + '\n... (diff truncated at 200000 characters)\n'
            try:
                head = subprocess.run(['git', '-C', CORE, 'rev-parse', '--verify', '--quiet', f'refs/heads/avalon/{wid}'], capture_output=True, text=True, timeout=10).stdout.strip()
            except (subprocess.TimeoutExpired, OSError):
                head = ''
            return self._send(200, json.dumps({'diff': d, 'head': head}, ensure_ascii=False).encode(), 'application/json; charset=utf-8')
        if path in ('/talk', '/talk/'):
            return self._page('talk.html')
        if path in ('/grail', '/grail/'):
            return self._page('goals.html')
        no_home = path in ('/', '/index.html') and not page_cache.has_home(self)     # public repository: the board is the first page
        if path in ('/tasks', '/tasks/') or no_home:     # the old Tasks page is gone; the quest board has replaced it
            self.send_response(302)
            self.send_header('Location', '/quests/' if no_home else '/quests')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if path in ('/quests', '/quests/'):
            return self._page('quest.html')
        if path == '/design' or path.startswith('/design/'):    # read-only preview of design drafts, for the signed-in owner
            if user == 'local':
                return self._send(403, f'Sign in through {SITE_HOST} to see design prototypes.'.encode(), 'text/plain')
            if path in ('/design', '/design/'):
                return design_preview.deliver(self, design_preview.index())
            import urllib.parse
            fp = design_preview.resolve(urllib.parse.unquote(path[len('/design/'):]))
            return design_preview.deliver(self, design_preview.page(fp)) if fp else self._send(404, b'not found', 'text/plain')
        if path == '/api/quest-board':
            if edition.board_hidden(user):
                return self._send(403, b'{"error":"sign in"}', 'application/json')
            snapshot = f'{STATE_DIR}/quest-board.json'
            board = read_json(snapshot)
            if edition.INSTALLED and board is None and not os.path.exists(snapshot):
                cfg = read_json(os.path.join(SOURCE_ROOT, 'orchestration', 'scheduler.json')) or {}
                board = edition.empty_board(backlog(), cfg, time.time())
            if not isinstance(board, dict) or not isinstance(board.get('lanes'), dict):
                return self._send(503, b'{"error":"scheduler snapshot unavailable"}', 'application/json')
            _confirm_marks(board)
            quest_options.annotate(board, STATE_DIR, BACKLOG)
            return self._send(200, json.dumps(board, ensure_ascii=False).encode(), 'application/json; charset=utf-8')
        if path == '/api/quest-rules':      # rules page (read-only): rules in force + results of the last 7 days
            if user == 'local':
                return self._send(403, b'{"error":"sign in"}', 'application/json')
            import quest_rules
            body = quest_rules.load(STATE_DIR)
            return self._send(200, json.dumps(body, ensure_ascii=False).encode(), 'application/json; charset=utf-8')
        if path == '/api/quest-matrix/auto':     # the Auto switch and its aim (default: off, balanced)
            if user == 'local':
                return self._send(403, b'{"error":"sign in"}', 'application/json')
            body = model_matrix.auto_settings(_matrix_auto_path())
            return self._send(200, json.dumps(body).encode(), 'application/json; charset=utf-8')
        if path == '/api/quest-matrix':     # rule matrix (vendor × grade), all from model_matrix / model_catalogue
            if user == 'local':
                return self._send(403, b'{"error":"sign in"}', 'application/json')
            body = rules_matrix.read(STATE_DIR, TEST_MODE)
            return self._send(200, json.dumps(body, ensure_ascii=False).encode(), 'application/json; charset=utf-8')
        if path == '/api/rule-proposals':     # rule proposals: candidates, groups, approval mode (owner only, no /api/v1 token)
            if user in ('local', NEED_LOCAL_TOKEN) or self.headers.get('Authorization'):
                return self._send(403, b'{"ok":false,"error":"owner_only"}', 'application/json')
            body = rule_proposals.listing()
            return self._send(200, json.dumps(body, ensure_ascii=False).encode(), 'application/json; charset=utf-8')
        if path == '/api/rule-engine':     # rules page (read-only): start rules in order, with layer, value, origin, and cards stopped in 24 hours
            if user == 'local':
                return self._send(403, b'{"error":"sign in"}', 'application/json')
            from rules import readout
            cfg = read_json(os.path.join(SOURCE_ROOT, 'orchestration', 'scheduler.json'))
            body = readout.build(STATE_DIR, cfg if isinstance(cfg, dict) else {}, time.time())
            body['changes'] = settings_changes()
            return self._send(200, json.dumps(body, ensure_ascii=False).encode(), 'application/json; charset=utf-8')
        if path == '/api/quest-sky' or path.startswith(('/next/', '/api/ui/')):     # the new pages and their data (docs/new-pages.md)
            return ui_routes.get(self, user, path, _ui_site())
        if path.startswith('/api/quest-request/'):
            if user == 'local':
                return self._send(403, b'{"error":"sign in"}', 'application/json')
            answer = quest_requests.status(_quest_request_dir(), path[len('/api/quest-request/'):])
            if answer is None:
                return self._send(404, b'{"error":"unknown request"}', 'application/json')
            return self._send(200, json.dumps(answer, ensure_ascii=False).encode(), 'application/json; charset=utf-8')
        if path.startswith('/api/quest/'):
            if edition.board_hidden(user):
                return self._send(403, b'{"error":"sign in"}', 'application/json')
            card = quest_detail.detail(path[len('/api/quest/'):], STATE_DIR, BACKLOG)
            if card is None:
                return self._send(404, b'{"error":"unknown quest"}', 'application/json')
            if run := owner_wait.visual_run(_quest_request_dir(), card['id']):
                card['confirm'] = {'since': run.get('confirm_since'), 'links': run.get('confirm_links') or []}
            return self._send(200, json.dumps(card, ensure_ascii=False).encode(), 'application/json; charset=utf-8')
        if path in ('/vault', '/vault/'):
            return self._page('vault.html')
        if path == '/api/vault':          # only names, state and use, never a value; and only for the signed-in owner
            if user == 'local':
                return self._send(403, b'{"error":"sign in"}', 'application/json')
            return self._send(200, json.dumps(vault_status(), ensure_ascii=False).encode(), 'application/json; charset=utf-8')
        if path == '/api/me':
            return self._send(200, json.dumps({'user': user, 'can_write': user != 'local', 'saves_language': saves_language(user), 'languages': [{'id': k, 'name': v, 'beta': k in web_i18n.BETA} for k, v in web_i18n.LANGUAGE_NAMES.items()], 'api': api_tokens.switches(), 'audit': [] if user == 'local' else audit_tail(), 'signin': [] if user == 'local' else signin_public(), 'signin_auto': signin_auto.loaded(), 'guided_signins': [] if user == 'local' else guided_signin.public()}, ensure_ascii=False).encode(), 'application/json; charset=utf-8')
        if path in ('/', '/index.html'):
            self._page('index.html')
        elif path == '/api/state':
            try:
                if user == 'local' and self.headers.get('X-Avalon-Deploy') == '1':
                    with _lock:
                        count = len(_running) + len(_queue)
                    return self._send(200, json.dumps({'jobs_running': count, 'site_jobs_running': count}).encode(),
                                      'application/json; charset=utf-8')
                st = state()
                if user != 'local':     # devices are recorded for, and shown to, the signed-in owner only
                    hint = self.headers.get('X-Avalon-Client')
                    if hint:            # only from the home page: others do not send the touch flag and would record an iPad as a Mac
                        note_device(self.headers.get('User-Agent') or '', hint)
                    progress = {}
                    for tid in list(_running):
                        label = next((item['label'] for item in reversed(_talk_progress(tid))
                                      if item.get('kind') == 'tool' and isinstance(item.get('label'), str) and item['label']), '')
                        if label:
                            progress[tid] = label[:160]
                    st = dict(st, devices=devices_public(), task_progress=progress)
                else:
                    st = dict(st, devices=[])
                if user == 'local':     # private content is only for the signed-in owner
                    issues_ = st.get('issues') or []
                    v_iss = [i for i in issues_ if (i.get('text') or '').startswith('Vault key ')]
                    if v_iss:
                        lv = max(v_iss, key=lambda i: {'bad': 2, 'warn': 1}.get(i.get('level'), 0)).get('level') or 'warn'
                        issues_ = [i for i in issues_ if not (i.get('text') or '').startswith('Vault key ')] + [
                            decisions.owner_issue({'level': lv, 'text': 'A vault key needs rotation (sign in to see which)'},
                                                  'access', '只有你能核准更新這組保管中的憑證。')]
                    improve_ = st.get('improve') if isinstance(st.get('improve'), dict) else {}
                    st = dict(st, issues=issues_, decisions=[], console_job_titles={}, talk=[], working=local_working(st.get('working', [])),
                              dispatch=[dict(r, task='') for r in st.get('dispatch', [])], private_hidden=True,
                              backlog=[], docs=[], improve=dict(improve_, proposals=[]),
                              healed=[{k: v for k, v in h.items() if k != 'info'} for h in st.get('healed') or []],
                              incidents=[{k: i.get(k) for k in ('id', 'kind', 'status', 'title', 'ts', 'count', 'attempts')} for i in st.get('incidents') or []],
                              security=dict(st.get('security') or {}, root={}, changed=[len((st.get('security') or {}).get('changed', []))]),
                              brain=dict(st.get('brain') or {}, models={k: v for k, v in ((st.get('brain') or {}).get('models') or {}).items() if k in ('tiers', 'source', 'evaluating', 'candidates')}))
                body = json.dumps(edition.state(st), ensure_ascii=False).encode()
                self._send(200, body, 'application/json; charset=utf-8')
            except Exception as e:
                traceback.print_exc()
                self._send(500, json.dumps({'error': type(e).__name__}).encode(), 'application/json')
        elif path.startswith('/fonts/') and re.fullmatch(r'/fonts/barlow-latin-[4567]00-normal\.woff2', path):
            with open(os.path.join(HERE, path[1:]), 'rb') as f:
                data = f.read()
            self.send_response(200)
            self.send_header('Content-Type', 'font/woff2')
            self.send_header('Cache-Control', 'public, max-age=31536000, immutable')
            self.end_headers()
            self.wfile.write(data)
        elif path in PWA_FILES:
            fn, ctype = PWA_FILES[path]
            try:
                with open(os.path.join(HERE, fn), 'rb') as f:
                    data = f.read()
            except OSError:
                self._send(404, b'not found', 'text/plain')
                return
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'public, max-age=86400')
            self.end_headers()
            self.wfile.write(data)
        elif path == '/metrics':
            self._send(200, metrics_text(edition.state(state())).encode(), 'text/plain; version=0.0.4; charset=utf-8')
        elif path == '/api/quota':
            self._send(200, json.dumps(edition.state({'quota_view': _quota_view()})['quota_view'], ensure_ascii=False).encode(), 'application/json; charset=utf-8')
        elif path == '/api/doc':
            if user == 'local':     # like anyone who is not the owner: shared documents are only for the signed-in owner
                return self._send(403, f'Sign in through {SITE_HOST} to read shared documents.'.encode(), 'text/plain')
            import urllib.parse
            text = doc_text(urllib.parse.parse_qs(query).get('id', [''])[0])
            if text is None:
                self._send(404, b'not found', 'text/plain')
            else:
                self._send(200, text.encode(), 'text/plain; charset=utf-8', [('X-Doc-Version', doc_version(text))])
        else:
            self._send(404, b'not found', 'text/plain')

    def log_message(self, fmt, *args):
        pass


request_limits.install(Handler)
if edition.DEMO:                     # every reader of this machine answers a fixed sample (docs/demo-mode.md)
    globals().update(edition.demo_host(time.time))

if __name__ == '__main__':
    if edition.DEMO:
        edition.demo_guard()
    if not (access.TEAM and access.AUD) and not ORIGIN.startswith('http://127.0.0.1'):
        print(f'[hub-web] {access.NOT_SET_UP}: nobody can sign in at {ORIGIN}', file=sys.stderr, flush=True)
    try:
        host_paths.local_token(create=True)      # without it, do not start: every local check would get a 401 and nobody would know why
    except PermissionError:
        if not TEST_MODE:                        # the rehearsal may not write in the state folder and signs in with its own test token
            raise
    if edition.runs_background(PORT, TEST_MODE):
        try:
            conductor_ledgers.prepare(STATE_DIR)
        except OSError:
            traceback.print_exc()
        __import__('threading').Thread(target=housekeeper, daemon=True).start()
    page_cache.serve(request_limits.Server((HOST, PORT), Handler), HERE, TEST_MODE)
