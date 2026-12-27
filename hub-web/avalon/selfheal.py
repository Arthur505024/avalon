"""State of the timers, the first layer of self-repair, and the summary of events."""
import json
import os
import re
import subprocess
import threading
import time

from avalon.config import AUDIT, STATE_DIR
from avalon.schedules import SCHEDULES, current, plugin_units, retired_units
from avalon.util import _state_cache as _cache
from avalon.util import audit, read_json


_sched = {'t': 0, 'v': None}


def schedules():
    if _sched['v'] is not None and time.time() - _sched['t'] < 60:
        return _sched['v']
    timers = {}
    user_timers = set()
    for args in (['systemctl', '--user'], ['systemctl']):
        try:
            r = subprocess.run(args + ['list-timers', '--all', '--output=json', '--no-pager'], capture_output=True, text=True, timeout=8)
            for t in json.loads(r.stdout or '[]'):
                unit = t.get('unit')
                timers[unit] = t
                if '--user' in args and isinstance(unit, str):
                    user_timers.add(unit)
        except Exception:
            pass
    listed = current()
    registered = {unit for _, unit, _, _, _ in listed}
    undocumented = sorted(unit for unit in user_timers - registered - retired_units()
                          if re.fullmatch(r'avalon-[a-z0-9-]{1,40}\.timer', unit))
    schedules_to_show = listed + [
        ('timer', unit, 'hub', unit[:-6], 'No description yet: add it to SCHEDULES in hub-web/avalon/schedules.py')
        for unit in undocumented
    ]
    # one `systemctl show` per account for all units, because one call per unit is slow
    props = {}
    for owner in ('hub', 'root'):
        units = [u for _, u, o, _, _ in schedules_to_show if o == owner]
        units += [u.replace('.timer', '.service') for u in units if u.endswith('.timer')]
        try:
            args = ['systemctl'] + (['--user'] if owner == 'hub' else []) + ['show', *units, '-p', 'Id', '-p', 'LoadState', '-p', 'ActiveState', '-p', 'Result']
            for block in subprocess.run(args, capture_output=True, text=True, timeout=8).stdout.split('\n\n'):
                st = dict(l.split('=', 1) for l in block.splitlines() if '=' in l)
                if st.get('Id'):
                    props[(owner, st['Id'])] = st
        except Exception:
            pass
    out, optional = [], plugin_units()
    for kind, unit, owner, name, about in schedules_to_show:
        if unit in optional and (props.get((owner, unit)) or {}).get('LoadState') == 'not-found':
            continue                            # the plugin is there, its job was never installed: not a job of this machine
        row = {'kind': kind, 'unit': unit, 'owner': owner, 'name': name, 'about': about}
        if unit not in registered:
            row['undocumented'] = True
        row['active'] = (props.get((owner, unit)) or {}).get('ActiveState')
        if kind == 'timer':
            t = timers.get(unit) or {}
            row['next'] = int(t['next'] / 1e6) if t.get('next') else None
            row['last'] = int(t['last'] / 1e6) if t.get('last') else None
            res = (props.get((owner, unit.replace('.timer', '.service'))) or {}).get('Result')
            row['ok'] = None if res is None else res == 'success'
        else:
            row['ok'] = None if row['active'] is None else row['active'] == 'active'
        out.append(row)
    if props:
        _sched.update(t=time.time(), v=out)
    return out


# -- Self-repair: a harmless error should go away by itself and not stay red --
# A service of this account that is down is restarted: at most 3 times an hour per unit, with growing gaps; only then it goes to Needs you.
# Services of root or of other accounts are not touched, only reported.
# The site's own service (this host's name, install.sh's name) is left out: a site started by hand must not fight it over the port.
HEAL_UNITS = [(u, n) for k, u, o, n, _ in SCHEDULES if k == 'service' and o == 'hub' and u not in ('hub-web.service', 'avalon-site.service')]
HEAL_MAX, HEAL_GAP = 3, (0, 120, 600)          # 1st restart at once, 2nd after 2 minutes, 3rd after 10
_heal = {}                                      # unit → restart times within the last hour
_heal_gaveup = {}                               # unit → name (still down after 3 restarts)
_healed = []                                    # what was fixed lately: [{ts, text}]
_healed_lock = threading.Lock()


def _healed_add(text):
    with _healed_lock:
        _healed.append({'ts': int(time.time()), 'text': text})
        del _healed[:-20]
    _cache['t'] = 0


def healed_recent(hours=24):
    """What was fixed lately: by this process (first layer) + permission repairs (self-heal.perms in the audit log)
    + events that the second layer (orchestration/heal.py) fixed or undid, with info (cause and change) that only the signed-in owner sees."""
    cut = time.time() - hours * 3600
    with _healed_lock:
        out = [dict(x) for x in _healed if x['ts'] >= cut]
    n_perm, last_perm = 0, 0
    try:
        with open(AUDIT, 'rb') as f:
            f.seek(max(0, os.path.getsize(AUDIT) - 200_000))
            for l in f.read().decode('utf-8', 'replace').splitlines()[1:]:
                if '"self-heal.perms"' in l:
                    r_ = json.loads(l)
                    if r_.get('ts', 0) >= cut:
                        n_perm += (r_.get('detail') or {}).get('files', 0)
                        last_perm = max(last_perm, r_['ts'])
    except (OSError, ValueError):
        pass
    if n_perm:
        out.append({'ts': last_perm, 'text': f'Removed group write from {n_perm} file(s) in the shared folder (agent tools write them as 664)'})
    for i in (read_json(f'{STATE_DIR}/incidents.json') or {}).get('items', {}).values():
        if i.get('status') in ('fixed', 'rolled_back', 'verified_fixed') and (i.get('status_ts') or 0) >= cut:
            dg, fx = i.get('diagnosis') or {}, i.get('fix') or {}
            text = (f'{i.get("title", "")[:90]}: fixed and deployed' if i['status'] == 'fixed'
                    else f'{i.get("title", "")[:90]}: verified fixed ({((i.get("verified") or {}).get("evidence") or "")[:120]})' if i['status'] == 'verified_fixed'
                    else f'{i.get("title", "")[:90]}: a fix was deployed but failed its checks, so it was rolled back')
            if fx.get('agent') == 'rule':
                text = f'{i.get("title", "")[:90]}: {fx.get("diff_summary")}'
            out.append({'ts': i['status_ts'], 'text': text, 'key': i.get('id'),
                        'info': None if fx.get('agent') == 'rule' else {'cause': dg.get('cause'), 'diff': fx.get('diff_summary'), 'diagnosed_by': dg.get('agent'),
                                                                        'fixed_by': fx.get('agent'), 'reviewed_by': (i.get('review') or {}).get('agent'),
                                                                        'merge': (fx.get('merge') or '')[:10] or None, 'branch': fx.get('branch'), 'status': i['status']}})
    return sorted(out, key=lambda x: -x['ts'])[:8]


HEALING_LABEL = {'open': 'detected, being healed', 'diagnosing': 'being diagnosed', 'fixing': 'fix in progress', 'watching': 'watching',
                 'waiting': 'waiting: another change in progress', 'verifying': 'fix deployed; waiting for a later run to prove it',
                 'rolled_back': 'fix rolled back; trying again'}


def healing_now(incidents):
    """Failed jobs (run / jobs / unit events of heal.py) being repaired without the owner: one gray line on the home page, linked to the log."""
    return [{'id': i['id'], 'text': i['title'][:140], 'ts': i.get('ts'), 'status': i['status'], 'label': HEALING_LABEL[i['status']],
             'note': i.get('note'), 'doc': i.get('doc')}
            for i in incidents if i.get('kind') in ('run', 'jobs', 'unit') and i.get('status') in HEALING_LABEL][:5]


def incidents_state():
    """Events of the second layer (incidents.json, written by orchestration/heal.py)."""
    import sys

    from avalon.config import CORE

    try:
        orchestration = f'{CORE}/orchestration'
        if orchestration not in sys.path:
            sys.path.insert(0, orchestration)
        import heal as healer
        return healer.summary(healer.load())
    except Exception:
        return []


def _unit_active(unit, run=subprocess.run):
    try:
        return run(['systemctl', '--user', 'is-active', unit], capture_output=True, text=True, timeout=10).stdout.strip()
    except Exception:
        return None                             # state unknown: leave it alone


def self_heal(now=None, run=subprocess.run, wait=3.0):
    """Called by the housekeeper once a minute, only on the real site. run / wait can be replaced in tests."""
    now = now or time.time()
    for unit, name in HEAL_UNITS:
        st = _unit_active(unit, run)
        if st is None:
            continue
        tries = [t for t in _heal.get(unit, []) if now - t < 3600]
        _heal[unit] = tries
        if st in ('active', 'activating', 'reloading'):
            _heal_gaveup.pop(unit, None)
            continue
        try:        # do not start a service that somebody disabled on purpose
            if run(['systemctl', '--user', 'is-enabled', unit], capture_output=True, text=True, timeout=10).stdout.strip() != 'enabled':
                continue
        except Exception:
            continue
        if len(tries) >= HEAL_MAX:
            _heal_gaveup[unit] = name
            continue
        if tries and now - tries[-1] < HEAL_GAP[len(tries)]:
            continue
        tries.append(now)
        n = len(tries)
        try:
            r = run(['systemctl', '--user', 'restart', unit], capture_output=True, text=True, timeout=60)
            rc = r.returncode
        except Exception as e:
            rc = type(e).__name__
        if wait:
            time.sleep(wait)
        ok = _unit_active(unit, run) == 'active'
        if ok:
            _heal_gaveup.pop(unit, None)
            _healed_add(f'{name} had stopped; restarted it and it is running again')
            audit('avalon', 'self-heal', {'unit': unit, 'attempt': n}, True, f'{name} was {st}; restarted, running again')
        else:
            if n >= HEAL_MAX:
                _heal_gaveup[unit] = name
            audit('avalon', 'self-heal', {'unit': unit, 'attempt': n}, False,
                  f'{name} was {st}; restart attempt {n} of {HEAL_MAX} did not bring it back' + (f' (exit {rc})' if rc else ''))
