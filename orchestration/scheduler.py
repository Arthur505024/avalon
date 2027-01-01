#!/usr/bin/env python3
"""The scheduler: decides which card starts, and runs once a minute.

decide(snapshot, config) gives the same answer for the same input. It uses no network and no model; the only file it reads is the quiet hours.
`tick`: quest_runner moves the running cards on; then expired cards are closed, and the first card that passes live_gate starts.
`tick --shadow`: only build a snapshot, decide, print the decision and add it to <STATE>/shadow_decisions.jsonl. Nothing starts.
The file <STATE>/scheduler.off stops every tick; a lock (flock) lets only one run at a time.

The snapshot:
  quests          [{id, priority, grade, status, state, order, order_pinned, after, excl, chain, source, added,
                    added_by, needs_arthur, paused_reason, crew, allowed}]  allowed = contract.allowed_paths
  running         [{id, chain, changed?, refresh_fix_card?}]  running cards, also those only dispatch knows; chain may be None;
                  changed = files the branch really changed; refresh_fix_card = the fix for main it waits for (it does not block that card)
  files           output of git ls-files, to expand patterns in allowed; without it only the texts are compared
  unmerged_count  branches that can still merge by themselves (drain_branches); unmerged_excluded {reason: count} = the others
  quota_ok        {vendor: bool} can take a card now (with crew and crew_by in the contract, only those vendors matter)
  quota_waste     quota of some vendor would go to waste; data_at = time of the readings (roster checked_at); missing or too old -> noop
  psi_cpu, psi_mem  some avg10; None = not readable -> nothing starts
  load_per_cpu    only on systems without PSI (macOS): 1-minute load / cores, instead of the two above
  deploy_busy     a deploy runs; now = epoch seconds; taipei_hm = 'HH:MM' in UTC+8
  ready_to_merge, ready_to_deploy  [card id];  unknown = fields that could not be read (named in the reason)
"""
import calendar, contextlib, fcntl, fnmatch, json, os, re, subprocess, sys, time
from pathlib import Path

sys.dont_write_bytecode |= __name__ == '__main__'     # a stop on the next lines writes nothing
import paths
__name__ == '__main__' and paths.stop_if_broken('scheduler')      # before the other imports: they may read the paths too
import pipelines
import owner_wait, sleep_gap
from rules import queued, resume, tick_log
from rules.outside import quiet_window
from rules.start import adopt_locked, after_text, halted, load_wait, no_psi, not_halted, quota_wait, stale_over, still_stale, waits_on
from steps.procs import host_pressure, psi
from projects import DEFAULT as DEFAULT_PROJECT

HERE = os.path.dirname(os.path.realpath(__file__))
CORE = os.path.dirname(HERE)
BACKLOG = f'{CORE}/backlog/tasks.json'
PRI = {'P0': 0, 'P1': 1, 'P2': 2, 'P3': 3}
MERGED = ('merged', 'live', 'closed')   # enough for a follower: it does not wait for the deploy
DROPPED_STATES = ('expired', 'cancelled', 'superseded', 'merged_into')
STALE_S = 900                                    # the roster is written every 10 minutes, so 15 is too old
DAY = 86400
RESCUE = 'rescue'                # the module rescue.py


def _pri(q):
    return PRI.get(q.get('priority'), 2)


def _list(x):
    if isinstance(x, dict):          # contract.crew can be {role: vendor}
        return [a for v in x.values() for a in _list(v)]
    return [] if x is None else list(x) if isinstance(x, (list, tuple, set)) else [x]


def __getattr__(name):           # scheduler.QUIET, for texts in other modules: read each time; ('', '') = none
    if name == 'QUIET':
        return quiet_window() or ('', '')
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def in_quiet(hm, window=None):
    """Is hm in [start, end)? The hours may cross midnight. Without window the settings count; no quiet hours = False."""
    start, end = window or quiet_window() or ('', '')      # ('', '') = no time is inside
    return hm >= start or hm < end if start > end else start <= hm < end


# Cards the owner asked for: marked arthur, or handed in through requests.py (source=request)
ARTHUR_SOURCES = ('arthur', 'request')
QUOTA_STALE_S = 1800                             # older readings do not count (they come every 10 to 25 minutes)


def _overdue(q, snap, cfg):
    """(grade, days waited, limit) of an expired card."""
    if (q.get('status') not in ('todo', 'paused') or q.get('state') not in ('queued', 'parked')
            or not q.get('added') or q.get('order_pinned') or q.get('needs_arthur')):
        return None
    source, added_by = q.get('source'), q.get('added_by')
    # Cards from the old /tasks page have only the owner's email address and no source
    owner_added = not source and isinstance(added_by, str) and (added_by.casefold() == 'arthur' or '@' in added_by)
    if source in ARTHUR_SOURCES or owner_added or _owner_paused(q) or q.get('paused_by'):
        return None
    if str(q.get('paused_reason') or '').partition(':')[0] in pipelines.OWNER_WAITS.values():
        return None
    days, p = (snap['now'] - q['added']) / DAY, q.get('priority')
    ttl = {'P3': cfg.get('ttl_p3_days', 7), 'P2': cfg.get('ttl_p2_days', 14)}.get(p)
    return (p, days, ttl) if ttl is not None and days >= ttl else None


def _owner_paused(q):
    paused = q.get('paused_reason')
    return (paused.get('owner') == 'arthur' if isinstance(paused, dict)
            else isinstance(paused, str) and paused.casefold() in ('paused by the owner', 'paused by arthur'))     # the second: cards paused before 2026-12-25


def _expired(q, snap, cfg):
    overdue = _overdue(q, snap, cfg)
    if overdue:
        priority, days, ttl = overdue
        return f'{priority} from {q.get("source") or "system"} waited {days:.0f} days (>= {ttl}) without starting'
    return None


# ---------- How many cards may come in ----------

def _tpe_day(ts):
    return int((ts + 8 * 3600) // DAY)           # days begin at midnight in UTC+8


def p1_slump(tasks, now, days=3):
    """True when P1 cards are waiting or running, but none was closed for that many days (today included).
    Without any P1 card there is nothing to finish, so that is no slump. Closing time = last_run.ts, written by update_task."""
    tasks = list(tasks)
    if not any(t.get('priority') == 'P1' and t.get('status', 'todo') in ('todo', 'running', 'review') for t in tasks):
        return False
    today = _tpe_day(now)
    for t in tasks:
        ts = (t.get('last_run') or {}).get('ts')
        if t.get('priority') == 'P1' and t.get('status') == 'done' and isinstance(ts, (int, float)) and today - _tpe_day(ts) < days:
            return False
    return True


def admit(card, tasks, cfg, now=None, ideas_path=None):
    """Asked before the system itself adds a card; the owner's cards never pass here. Returns {'admit': bool, 'reason': str}.
    P2: at most p2_per_day per source and day, and fewer than p2_cap in the queue; none while no P1 was closed for three days.
    What is refused is kept as an idea (ideas.jsonl). P0, P1 and P3 have no limit here (P3 expires). The work list is not changed."""
    now = now or time.time()
    if card.get('source') in ARTHUR_SOURCES or _pri(card) != 2:
        return {'admit': True, 'reason': 'not limited'}
    tasks, src = list(tasks), card.get('source') or 'system'
    queued = sum(_pri(t) == 2 and t.get('status', 'todo') == 'todo' for t in tasks)
    today = sum(_pri(t) == 2 and (t.get('source') or 'system') == src and t.get('added') is not None
                and _tpe_day(t['added']) == _tpe_day(now) for t in tasks)
    per_day = 0 if p1_slump(tasks, now) else cfg.get('p2_per_day', 2)
    why = None
    if queued >= cfg.get('p2_cap', 15):
        why = f'P2 queue is full ({queued} >= p2_cap {cfg.get("p2_cap", 15)})'
    elif today >= per_day:
        why = (f'P1 has not gone live for 3 days: P2 quota is 0 for now' if per_day == 0
               else f'{src} already opened {today} P2 card(s) today (p2_per_day {per_day})')
    if why is None:
        return {'admit': True, 'reason': f'P2 ok ({queued} queued, {today} from {src} today)'}
    try:
        ip, title = ideas_path or _state('ideas.jsonl'), str(card.get('title') or '')[:200]
        try:                                      # asked every tick: note the same title once per source and day
            seen = any(r.get('title') == title and r.get('source') == src and _tpe_day(r.get('ts', 0)) == _tpe_day(now)
                       for r in map(json.loads, open(ip).read().splitlines()[-200:]))
        except (OSError, ValueError, AttributeError):
            seen = False
        if not seen:
            _append(ip, {'ts': int(now), 'source': src, 'priority': 'P2', 'title': title, 'reason': why})
    except OSError:
        pass                                      # a failed note must not stop the caller
    return {'admit': False, 'reason': why + '; recorded as an idea'}


def _units(queued):
    """Queued cards as units, single cards or chains: a sorted list of [(card to start, members, grade of the unit, chain)].
    P0 first, the rest by grade, then by age. A unit with order_pinned goes to its place in order (counted from 1).
    A chain is sorted by its highest priority; the gates look at the card that would start."""
    groups = {}
    for q in queued:
        groups.setdefault(('c', q['chain']) if q.get('chain') else ('q', q['id']), []).append(q)
    p0, auto, pinned = [], [], []
    for key, members in groups.items():
        pri = min(_pri(m) for m in members)
        ids = {m['id'] for m in members}
        # the first card of the chain: it waits for no queued card of the same chain
        heads = [m for m in members if not (set(_list(m.get('after'))) & ids)] or members
        head = min(heads, key=lambda m: (m.get('added') or 0, m['id']))
        sort = (pri, min(m.get('added') or 0 for m in members), key[1])
        unit = (sort, head, members, pri, key[1] if key[0] == 'c' else None)
        pins = [m['order'] for m in members if m.get('order_pinned') and isinstance(m.get('order'), int)]
        if pri == 0:
            p0.append(unit)
        elif pins:
            pinned.append((min(pins), unit))
        else:
            auto.append(unit)
    rest = sorted(auto)
    for order, unit in sorted(pinned):
        rest.insert(max(0, min(order - 1, len(rest))), unit)
    return [u[1:] for u in sorted(p0) + rest]


def _glob(p):
    return any(c in p for c in '*?[')


def _hit(f, pats):
    return any(fnmatch.fnmatch(f, g) or f.startswith(g.rstrip('/') + '/') for g in pats)


def overlap(a, b, files=(), ignore=()):
    """Common paths of two scopes, sorted. Both are expanded to real files first. The same pattern on both sides counts too, and
    so does a path that fits a pattern of the other side (a file that does not exist yet). Paths in ignore do not count."""
    a, b = set(_list(a)), set(_list(b))
    hits = {f for f in files if _hit(f, a) and _hit(f, b)} | (a & b)
    hits |= {p for p in a if not _glob(p) and _hit(p, b)} | {p for p in b if not _glob(p) and _hit(p, a)}
    return sorted(h for h in hits if not _hit(h, _list(ignore)))


SOFT_OVERLAP = ('docs/*.md',)     # two cards may edit docs: a conflict shows up when main is merged in


def _soft(p, pats, files):
    """Is p a soft path? It fits pats, or it is a folder or pattern below their root (docs/); its real files are compared one by one."""
    if any(fnmatch.fnmatch(p, g) for g in pats):
        return True
    dirlike = _glob(p) or p.endswith('/') or any(f.startswith(p.rstrip('/') + '/') for f in files)
    return dirlike and any((p.rstrip('/') + '/').startswith(re.split(r'[*?\[]', g)[0]) for g in pats)


PAST_SCOPE_STEPS = ('scope', 'test', 'review', 'merge', 'verify', 'confirm', 'deploy', 'post', 'post-stopped', 'landing')    # after the build


def _overlaps(head, snap, cfg, by_id, running_ids):
    """'overlaps running <id> on <path>' when a running card holds a path of this card, else None. Soft paths (SOFT_OVERLAP, soft_overlap) do not
    count. Until its build is done, a running card holds its whole scope; after that, only the files it changed. Not compared: cards of the
    same chain (it has a gate of its own), a mothership that waits for its child cards, and cards of other projects."""
    if not (mine := _list(head.get('allowed'))):
        return None
    proj, files = head.get('project') or DEFAULT_PROJECT, snap.get('files') or ()
    running = {r['id']: r for r in snap.get('running') or []}
    repair = any(r.get('refresh_fix_card') == head['id'] for r in running.values())
    for rid, rchain in running_ids.items():
        active, r = running.get(rid, {}), by_id.get(rid) or {}
        if (repair and active.get('refresh_fix_card')) or (r.get('project') or DEFAULT_PROJECT) != proj:
            continue
        if (rchain and rchain == head.get('chain')) or {'children', *FINAL_STEPS} & {r.get('state'), (snap.get('steps') or {}).get(rid)}:
            continue
        past = active.get('changed') is not None and (active.get('refresh_fix_card') or (snap.get('steps') or {}).get(rid) in PAST_SCOPE_STEPS)
        hits = [h for h in overlap(mine, ([] if past else _list(r.get('allowed'))) + _list(active.get('changed')), files, cfg.get('overlap_ignore') or ())
                if not _soft(h, _list(cfg.get('soft_overlap', SOFT_OVERLAP)), files)]
        if hits:
            return f'overlaps running {rid} on {", ".join(hits[:3])}' + (f' (project {proj})' if proj != DEFAULT_PROJECT else '')
    return None


def slot_cap(cfg, pri, key='wip'):
    """Number of slots: cfg[key] ('wip' = shadow, 'wip_live' = real), and p0_extra_slots more for a P0 card. pri is a number or 'P0'."""
    p0 = pri == 0 or pri == 'P0'
    return cfg.get(key, 2 if key == 'wip' else 1) + (cfg.get('p0_extra_slots', 1) if p0 else 0)


def _after_state(a, snap, by_id):
    """State of the card before. One that was parked in this tick is no longer in the snapshot: 'parked'."""
    return (by_id.get(a) or {}).get('state') or ('parked' if a in (snap.get('parked_now') or ()) else None)


def _gate(head, chain, snap, cfg, by_id, slots_used, running_ids, running_chains):
    """Why this card may not start, or None. Judged by the card that would start, not by its chain."""
    pri = _pri(head)
    if chain and chain in running_chains:
        return f'chain {chain} is already running in a slot (one card at a time)'
    for a in _list(head.get('after')):             # say first that the predecessor is parked or not merged; "no slot" would hide it
        if (st := _after_state(a, snap, by_id)) not in (None, 'queued', *MERGED) and (a not in running_ids or resume.idle((snap.get('steps') or {}).get(a))):
            return after_text(a, st)
    if pri >= 2 and snap.get('unmerged_count', 0) >= cfg.get('drain_at', 3):
        why = f'drain mode: {snap["unmerged_count"]} unmerged branches >= {cfg.get("drain_at", 3)}; P2/P3 wait'
        return why + (f' ({drain_text(snap)})' if snap.get('unmerged_excluded') else '')     # the same text as in the rule engine
    cap = slot_cap(cfg, pri)
    if slots_used >= cap:
        return f'slots full: {slots_used}/{cap} in use'
    for a in _list(head.get('after')):
        st = _after_state(a, snap, by_id)
        if st not in MERGED:
            return after_text(a, st)
    excl = set(_list(head.get('excl')))
    for rid in running_ids:
        if rid in excl or head['id'] in set(_list((by_id.get(rid) or {}).get('excl'))):
            return f'mutually exclusive with running {rid}'
    if why := _overlaps(head, snap, cfg, by_id, running_ids) or quota_wait(snap, head):
        return why
    if no_psi(snap):
        if why := load_wait(snap, cfg):
            return why
    elif snap.get('psi_cpu') is None or snap.get('psi_mem') is None:
        return 'host pressure unknown'
    elif snap['psi_cpu'] >= cfg.get('psi_cpu_max', 20):
        return f'CPU pressure {snap["psi_cpu"]} >= {cfg.get("psi_cpu_max", 20)}'
    if (snap.get('psi_mem') or 0) >= cfg.get('psi_mem_max', 10):
        return f'memory pressure {snap["psi_mem"]} >= {cfg.get("psi_mem_max", 10)}'
    if pri == 3 and not snap.get('quota_waste'):
        return 'P3 only starts when some provider is at waste level'
    return None


def _running_slots(snap, by_id):
    running = {r['id']: r.get('chain') or (by_id.get(r['id']) or {}).get('chain')
               for r in (snap.get('running') or [])}
    steps = snap.get('steps') or {}
    occupied = [chain for qid, chain in running.items() if not resume.idle(steps.get(qid)) and steps.get(qid) not in KIND_WAITS]
    chains = {chain for chain in occupied if chain}
    return running, chains, len(chains) + sum(not chain for chain in occupied)


def decide(snapshot, config):
    """The decision of one tick: {action, quest_id, reason, skipped}. At most one action."""
    snap, cfg = snapshot, config
    quests = snap.get('quests') or []
    by_id, skipped, unknown = {q['id']: q for q in quests}, {}, _list(snap.get('unknown'))

    def out(action, qid=None, reason=''):
        reason += f' [unreadable, treated as empty: {", ".join(unknown)}]' if unknown else ''
        return {'action': action, 'quest_id': qid, 'reason': reason, 'skipped': skipped}

    # Without fresh data nothing starts: the readings have no time, or are too old
    if snap.get('data_at') is None:
        return out('noop', None, 'quota data time unknown (roster checked_at missing)')
    if snap['now'] - snap['data_at'] > STALE_S:
        return out('noop', None, f'quota data is {int(snap["now"] - snap["data_at"])}s old (> {STALE_S}s); not deciding on stale data')
    # finish first: merge, then deploy, one at a time
    merge, deploy = list(snap.get('ready_to_merge') or []), list(snap.get('ready_to_deploy') or [])
    if merge:
        return out('merge', merge[0], f'finish first: {merge[0]} passed review and waits to merge')
    if deploy and not snap.get('deploy_busy'):
        return out('deploy', deploy[0], f'finish first: {deploy[0]} merged and waits to deploy')
    # queued or parked for too long
    for q in sorted(quests, key=lambda q: (q.get('added') or 0, q['id'])):
        why = _expired(q, snap, cfg)
        if why:
            return out('expire', q['id'], why)
    queued = [q for q in quests if q.get('state') == 'queued' and not q.get('paused')]
    if not queued:
        return out('noop', None, 'nothing queued' + ('; deploy waits (deploy lock busy)' if deploy else ''))

    # nothing starts in quiet hours
    hm = snap.get('taipei_hm') or ''
    if hm and in_quiet(hm, window := quiet_window() or ('', '')):
        for q in queued:
            skipped[q['id']] = f'Taipei {hm} is inside the {window[0]}–{window[1]} trading window'
        return out('noop', None, f'no new work during {window[0]}–{window[1]} Taipei (now {hm})')

    # a new card: the first one from the top that may start now
    running_ids, running_chains, slots_used = _running_slots(snap, by_id)
    for head, members, pri, chain in _units(queued):
        why = _gate(head, chain, snap, cfg, by_id, slots_used, running_ids, running_chains)
        if why is None:
            label = f'P{_pri(head)}' + (f' chain {chain} (ranked P{pri})' if chain else '')
            skipped.update({m['id']: f'waits behind {head["id"]} in chain {chain}' for m in members if m is not head})
            return out('start', head['id'], f'{label}: top of queue and all gates pass ({slots_used} slot(s) in use)')
        for m in members:
            skipped[m['id']] = why if m is head else f'chain {chain}: {why}'
    return out('noop', None, f'{len(queued)} queued, none can start now')


# ---------- Command line: tick --shadow ----------

STATE_MAP = {'todo': 'queued', 'running': 'running', 'review': 'awaiting_confirmation',
             'done': 'closed', 'paused': 'parked', 'failed': 'parked', 'broken': 'parked'}


def is_paused(task):
    """A true 'paused' (True or a text) means paused, whatever the status says."""
    p = task.get('paused')
    return bool(p.strip()) if isinstance(p, str) else bool(p)


def _inconsistent_pause_acts(tasks, now):
    """Status todo, but paused is set: log inconsistent-pause, once per card and day."""
    day, seen = time.strftime('%Y-%m-%d', time.localtime(now)), set()
    try:
        with open(_state('scheduler-actions.jsonl')) as f:
            for line in f:
                if 'inconsistent-pause' in line and json.loads(line).get('ts', '')[:10] == day:
                    seen.add(json.loads(line).get('id'))
    except (OSError, ValueError):
        pass
    return [{'id': i, 'action': 'inconsistent-pause', 'step': 'parked',
             'reason': 'status is todo but paused is set; treated as paused'}
            for i, t in tasks.items() if t.get('status') == 'todo' and is_paused(t) and i not in seen]


def _quest_state(task):
    status, closed = task.get('status'), task.get('closed_as')
    if status == 'todo' and is_paused(task):
        return 'parked'
    if status == 'done' and closed in DROPPED_STATES:
        return closed
    state = task.get('state')
    return 'parked' if state in ('failed', 'broken') else state or STATE_MAP.get(status, status)


def _quests(tasks):
    tasks = list(tasks)
    cards = {t['id']: t for t in tasks if t.get('id')}
    return [{'id': t['id'], 'priority': t.get('priority') or 'P2', 'grade': t.get('grade') or 'dev',
             'state': _quest_state(t),
             'order': t.get('order'), 'order_pinned': bool(t.get('order_pinned')),
             'after': waits_on(t, cards), 'excl': _list(t.get('excl')), 'chain': t.get('chain'),
             'source': t.get('source'), 'added': t.get('added'), 'status': t.get('status'), 'added_by': t.get('added_by'),
             'needs_arthur': bool(t.get('needs_arthur')), 'paused': is_paused(t), 'paused_reason': t.get('paused_reason'),
             'paused_by': t.get('paused_by'),
             'crew': _list((t.get('contract') or {}).get('crew') if (t.get('contract') or {}).get('crew_by') else None),
             'allowed': _list((t.get('contract') or {}).get('allowed_paths')), 'project': t.get('project')} for t in tasks if t.get('id')]


def load_quests(path=None):
    """backlog/tasks.json as a list of cards, read only. todo = queued; no priority = P2, no grade = dev."""
    with open(path or BACKLOG) as f:
        return _quests(json.load(f).get('tasks', []))


def _state(name):
    return os.path.join(paths.STATE, name)


def quota(path=None):
    """Read roster.json only: `dispatch who` would rewrite it and the quota history. Returns ({vendor: may work}, some quota goes to waste,
    checked_at). waste comes from decide.outlook(), which only reads too; when it fails: no waste."""
    ok, waste, at, now = {}, False, None, time.time()
    try:
        sys.dont_write_bytecode = True           # not even __pycache__
        sys.path.insert(0, HERE)
        import decide as dmod
        with open(path or _state('roster.json')) as f:
            roster = json.load(f)
        at = roster.get('checked_at')
        for a in roster.get('agents', []):
            ws = [w for w in ((a.get('quota') or {}).get('windows') or []) if w.get('name') in ('week', '5h')]
            full = any((dmod._fresh(w, now).get('used_pct') or 0) >= 100 for w in ws)      # reset since the reading: 0%
            seen = [t for t in [w.get('checked_at') for w in ws] + [(a.get('quota') or {}).get('checked_at')] if t]
            # Compared with the time of the roster, which is checked for age elsewhere. Vendors without a quota window (local, free) always pass
            fresh = not ws or (at or 0) - (max(seen) if seen else (at or 0)) <= QUOTA_STALE_S
            ok[a.get('agent')] = dmod.ready_now(a, now) and not full and bool(fresh) and not dmod.pause_reason(a.get('agent'), now)
        waste = any(r.get('level') == 'waste' for r in dmod.outlook())
    except Exception:
        pass
    return ok, waste, at


def dispatch_running(by_id, folder=None):
    """dispatch-active/<pid>.json, read only -> [{id, chain}]. A job with a request that names a card gets the id of that card.
    A job started by another job counts with that one. Unreadable records and dead processes are skipped."""
    folder, out = folder or _state('dispatch-active'), []
    try:
        sys.path.insert(0, f'{CORE}/skills/dispatch')
        import activity
        names = os.listdir(folder)
    except (ImportError, OSError):
        return out
    for n in names:
        try:
            job = activity.read(folder, int(n[:-5])) if n.endswith('.json') else None
            if not isinstance(job, dict) or not job.get('id') or (not job.get('request') and job.get('parent')):
                continue
            qid = job.get('request') if job.get('request') in by_id else f'dispatch:{job.get("request") or job["id"]}'
            out.append({'id': qid, 'chain': (by_id.get(qid) or {}).get('chain')})
        except (ValueError, TypeError, AttributeError):
            continue
    return out


ORPHAN_S = 2 * DAY           # a branch without a run record: after two days nobody will merge it


def run_records(base=None):
    """State files of quest-runs (running, done/, parked/): {work copy: (folder '' / 'done' / 'parked', card id)}. Unreadable ones are skipped."""
    base, out = base or _state('quest-runs'), {}
    for sub in ('', 'done', 'parked'):
        try:
            names = os.listdir(os.path.join(base, sub))
        except OSError:
            continue
        for n in names:
            try:
                with open(os.path.join(base, sub, n)) as f:
                    wt = (json.load(f) or {}).get('wt')
                if n.endswith('.json') and isinstance(wt, str) and wt:
                    out[wt] = (sub, n[:-5])
            except (OSError, ValueError, AttributeError):
                continue
    return out


def run_wts(base=None):
    return set(run_records(base))


DRAIN_SINCE = calendar.timegm((2026, 12, 4, 0, 0, 0)) - 8 * 3600     # branches from before 2026-12-04 do not count: they wait for a person


def count_unmerged(rows, wts, since=DRAIN_SINCE):
    """The old count, for old callers: branches with a state file, or made after since. The tick uses drain_branches."""
    return sum(1 for b, ts in rows if b.removeprefix('avalon/') in wts or (isinstance(ts, (int, float)) and ts >= since))


def drain_branches(rows, records, quests, now, adopt=()):
    """rows = [(avalon/wt-xxxx, time of creation or None)]. Counts the branches of running and queued cards: they can still merge by themselves.
    Not counted: parked, paused and closed cards. A branch without a run record counts only for 48 hours, and only if the scheduler will adopt
    it (adopt = work copies handed over with success). Returns (count, {reason: count of the others})."""
    n, out = 0, {}
    for b, ts in rows:
        wt = b.removeprefix('avalon/')
        sub, qid = records.get(wt, (None, None))
        card = quests.get(qid) or {}
        if sub is None:
            young = isinstance(ts, (int, float)) and now - ts <= ORPHAN_S
            why = ('no run record, older than 48h' if not young else
                   None if wt in set(adopt) else 'no run record, not handed over')
        elif _owner_paused(card) and (sub == 'parked' or card.get('paused') or card.get('state') == 'parked'):
            why = 'paused by the owner'
        elif sub == 'parked' or card.get('paused') or card.get('state') == 'parked':
            why = 'parked'
        elif sub == 'done' or card.get('state') in ('closed', *DROPPED_STATES):
            why = 'closed'
        else:
            why = None
        if why:
            out[why] = out.get(why, 0) + 1
        else:
            n += 1
    return n, out


DRAIN_LABELS = {'parked': 'parked', 'paused by the owner': 'paused by the owner', 'paused by Arthur': 'paused by the owner',
                'no run record, older than 48h': 'orphan older than 48 h'}     # reason in drain_branches -> text, in this order


def drain_note(excluded):
    """'not counted: 4 parked, 1 paused by the owner, 5 orphan older than 48 h'; empty when nothing was left out. Other reasons follow by name."""
    keys = [k for k in DRAIN_LABELS if excluded.get(k)] + sorted(k for k in excluded if k not in DRAIN_LABELS and excluded[k])
    return 'not counted: ' + ', '.join(f'{excluded[k]} {DRAIN_LABELS.get(k, k)}' for k in keys) if keys else ''


def drain_text(snap):
    """Text for the state "finish first", used by the gates, the shadow log and the board:
    '1 counted (running or queued); not counted: 4 parked, 5 orphan older than 48 h'."""
    note = drain_note(snap.get('unmerged_excluded') or {})
    return f'{snap.get("unmerged_count", 0)} counted (running or queued)' + (f'; {note}' if note else '')


def unmerged_rows():
    """Branches avalon/wt-* that are not in main: [(name, time of creation or None)]; None when git fails. Deletes nothing."""
    r = subprocess.run(['git', '-C', CORE, 'branch', '--list', 'avalon/wt-*', '--no-merged', 'main',
                            '--format=%(refname)'], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        return None
    log = subprocess.run(['git', '-C', CORE, 'reflog', 'show', '--all', '--date=unix', '--format=%gD',
                          '--grep-reflog=^branch: Created from '], capture_output=True, text=True, timeout=30)
    refs = dict((ref, int(ts)) for ref, ts in re.findall(r'^([^\n]+)@\{(\d+)\}$', log.stdout, re.M)) if log.returncode == 0 else {}
    return [(ref.removeprefix('refs/heads/'), refs.get(ref)) for ref in r.stdout.splitlines()]


def unmerged_count(records=None, quests=None, now=None, excluded=None, adopt=(), rows=None, keep=None):
    """Number of unmerged branches that count (see drain_branches); the reasons for the others go into excluded.
    Without rows it asks git and keeps the answer in keep['unmerged_rows']. Any error gives 0 and does not stop the tick."""
    try:
        rows = unmerged_rows() if rows is None else rows
        if keep is not None:
            keep['unmerged_rows'] = rows
        if rows is None:
            return 0
        n, why = drain_branches(rows, run_records() if records is None else records, quests or {}, now or time.time(), adopt)
        excluded is not None and excluded.update(why)
        return n
    except Exception:
        return 0


def drain_recount(snap, tasks=None):
    """Count the unmerged branches again, after cards were parked or adopted in this tick, and write the result into the snapshot.
    git is asked only the first time (snap['unmerged_rows']). After an error the old values stay."""
    try:
        tasks = load_tasks() if tasks is None else tasks
        adopt = {wt for _, wt, _, _ in adoptable(tasks, set())}
        excluded = {}
        snap['unmerged_count'] = unmerged_count(quests={q['id']: q for q in _quests(tasks.values())}, now=snap['now'],
                                                excluded=excluded, adopt=adopt, rows=snap.get('unmerged_rows'), keep=snap)
        snap['unmerged_excluded'] = excluded
    except Exception as e:
        print(f'drain recount failed: {e}', file=sys.stderr)
    return snap


def git_files():
    """git ls-files, to expand patterns; empty when it fails, and then only the texts are compared."""
    try:
        r = subprocess.run(['git', '-C', CORE, 'ls-files'], capture_output=True, text=True, timeout=30)
        return r.stdout.splitlines() if r.returncode == 0 else []
    except Exception:
        return []


def taipei_hm(now):
    return time.strftime('%H:%M', time.gmtime(now + 8 * 3600))     # Taipei: always UTC+8


def build_snapshot(now=None):
    now = now or time.time()
    quests = load_quests()
    by_id, (ok, waste, at) = {q['id']: q for q in quests}, quota()
    running = {q['id']: {'id': q['id'], 'chain': q.get('chain')} for q in quests if q['state'] == 'running'}
    for r in dispatch_running(by_id):
        running.setdefault(r['id'], r)
    # Shadow run: the deploy lock and finished merges are not read, so these fields are empty and the reason says so
    snap = {'quests': quests, 'running': list(running.values()), 'unmerged_count': 0, 'unmerged_excluded': {},
            'quota_ok': ok, 'connect': __import__('model_matrix').connect_first(), 'quota_waste': waste, 'data_at': at,
            **host_pressure(psi('cpu'), psi('memory')), 'deploy_busy': False, 'now': now, 'taipei_hm': taipei_hm(now), 'files': git_files(),
            'ready_to_merge': [], 'ready_to_deploy': [], 'unknown': ['ready_to_merge', 'ready_to_deploy']}
    return drain_recount(snap)


def load_config(path=None, check=None):
    """Read scheduler.json; what cannot be used comes from the committed file (scheduler_config.read). check (default: yes for the real file) also
    looks at timeouts_min. A new problem is logged once as config-warning; the list is also in LAST_CONFIG_PROBLEMS for the status output."""
    import scheduler_config
    cfg, bad = scheduler_config.read(path or f'{HERE}/scheduler.json')
    if check if check is not None else path is None:
        config_problems(cfg, log=True, bad=bad)
    return cfg if path else __import__('model_matrix').ready_defaults(cfg)     # default vendor not connected: use one that is


LAST_CONFIG_PROBLEMS = []


def order_problems(cfg, base=()):
    """No grade may have less time than a lower one: at run time _grade_minutes would raise it (dev 30, heavy 45, long 40: long really gets 45).
    Grades that base already calls "below dev" are not named again."""
    import quest_runner
    t, out, lo = cfg.get('timeouts_min') or {}, [], []
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
    for g in quest_runner.TIMEOUT_GRADES:
        v = t.get(g)
        if num(v):
            top = max(lo, default=None)
            if top and v < top[0] and not any(p.startswith(f'timeouts_min[{g!r}] = ') for p in base):
                out.append(f'timeouts_min[{g!r}] = {v} is below {top[1]} ({top[0]})')
            lo.append((v, g))
    return out


def _warn_once(mark, probs, now=None):
    """Log config-warning when the text differs from the marker file. All under a lock: tick and site may load the settings together."""
    import quest_runner
    text, mark = '; '.join(probs), os.path.join(paths.STATE, mark)
    def last():
        if not os.path.exists(mark):
            return ''
        with open(mark) as f:
            return f.read()
    if text == last():                           # unchanged: write nothing (a shadow run is read-only)
        return
    os.makedirs(paths.STATE, exist_ok=True)
    with open(os.path.join(paths.STATE, 'config-warning.lock'), 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        if text == last():
            return
        if not text:
            os.remove(mark)
            return
        with open(mark, 'w') as f:
            f.write(text)
        quest_runner._log_action(None, 'config-warning', f'scheduler.json: {text}', now)


def config_problems(cfg, log=False, now=None, bad=()):
    """Problems in timeouts_min (empty = none): missing, not positive, or shorter than dev (all from quest_runner), or shorter than a lower grade.
    log=True logs each problem once, under a lock. The basic check shares its marker file with quest_runner.advance_all, so a text is not
    logged twice; the order and bad (values that scheduler_config.read replaced) have their own, so that they do not overwrite each other."""
    sys.path.insert(0, HERE)
    import quest_runner
    try:
        base = quest_runner.timeout_problems(cfg)
        extra = order_problems(cfg, base)
        probs = [*bad, *base, *extra]
    except Exception as e:                       # a broken check must not stop the settings
        probs, log = [f'config check failed: {type(e).__name__}: {e}'], False
    LAST_CONFIG_PROBLEMS[:] = probs
    if log:
        try:                                     # state folder not writable: return the problems anyway
            for mark, found in (('-values', bad), ('', base), ('-order', extra)):
                _warn_once(f'config-warning{mark}.txt', found, now)
        except OSError:
            pass
    return probs


def _append(path, row):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'a') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')


def _shadow(snap, d, log_path=None, extra=''):
    row = {'timestamp': time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(snap['now'])),
           'cpu_psi_avg10': snap['psi_cpu'], 'unmerged_count': snap['unmerged_count'],
           'drain': drain_text(snap),
           'shadow_action': d['action'], 'quest_id': d['quest_id'], 'reason': d['reason'] + extra, 'skipped': d['skipped']}
    _append(log_path or _state('shadow_decisions.jsonl'), row)
    return row


def tick_shadow(log_path=None):
    snap = build_snapshot()
    cfg = load_config()
    row = _shadow(snap, decide(snap, cfg), log_path)
    if LAST_CONFIG_PROBLEMS:                     # show them in the status output
        row['config_warnings'] = list(LAST_CONFIG_PROBLEMS)
    print(json.dumps(row, ensure_ascii=False, indent=1))
    return row


# ---------- tick: move cards on and start them ----------

LIVE_PRIORITIES = ('P0', 'P1')
MAX_EXPIRE = 5                                   # per tick, so that expiring cards do not hold up a start


BLOCK_CODES = (('overlaps running', 'overlap'), ('drain mode', 'drain'), ('live WIP full', 'live_wip'), ('slots full', 'slots'),
               ('quota', 'quota'), ('waiting on', 'after'), ('already running in a slot', 'chain'), ('Waits behind', 'chain'),
               ('waits behind', 'chain'), ('mutually exclusive', 'excl'), ('pressure', 'pressure'), ('P3 only', 'p3_waste'),
               ('trading window', 'quiet'), ('not live yet', 'not_live'), ('contract', 'contract'), ('brief missing', 'brief'),
               ('already running', 'running'), ('Waiting for the scheduler', 'unselected'))


def block_code(why):
    return next((code for key, code in BLOCK_CODES if key in (why or '')), 'other')


def log_blocked(verdicts, now, path=None):
    """One line {ts, code, n} per reason and tick in blocked-reasons.jsonl, to see later how long each reason blocked cards."""
    groups = {}
    for why in verdicts.values():
        groups[block_code(why)] = groups.get(block_code(why), 0) + 1
    for code, n in sorted(groups.items()):
        with open(path or _state('blocked-reasons.jsonl'), 'a') as f:
            f.write(json.dumps({'ts': int(now), 'code': code, 'n': n}, separators=(',', ':')) + '\n')
    return groups


def load_tasks(path=None):
    """The cards of backlog/tasks.json as they are: {id: card}, contract included."""
    with open(path or BACKLOG) as f:
        return {t['id']: t for t in json.load(f).get('tasks', []) if t.get('id')}


def _brief_cutoff(cfg):
    """cfg['brief_required_from'] (YYYY-MM-DD) at 00:00 UTC+8 as epoch; None when it is missing or unreadable: no check."""
    try:
        return calendar.timegm(time.strptime(cfg['brief_required_from'], '%Y-%m-%d')) - 8 * 3600
    except Exception:
        return None


CPU_FINAL = 'final-cmd'      # the check of a mothership by a command on main uses a test slot, no other slot
FREE_STEPS = pipelines.steps_using('live', held=False)    # steps that hold no slot, from the pipelines
# Steps that only wait for a person hold no slot: approve of a plan, and the owner's choice after a second rejection
KIND_WAITS = {s for k in pipelines.PIPELINES for s in pipelines.steps_using('live', k, held=False)} - set(FREE_STEPS + tuple(pipelines.PIPELINES['change']['steps'])) | {'owner'}
assert CPU_FINAL in FREE_STEPS and CPU_FINAL in pipelines.steps_using('test')
FINAL_STEPS = ('final', CPU_FINAL)


def slot_step(run):
    """The step that counts for slots: BLOCKED_STEP when blocked or waiting for a fix of main or the project's folder, CPU_FINAL for a check by command."""
    run = run or {}
    step = resume.BLOCKED_STEP if run.get('blocked_by') or run.get('refresh_wait') or run.get('folder_wait', 0) == run.get('step') else owner_wait.step(run)
    return CPU_FINAL if step == 'final' and run.get('final_mode') == 'cmd' else step


def live_occupants(running, steps, tasks):
    """Who holds the slots: {slot: [card id]}. running = running cards and jobs of dispatch, steps = {id: step} from the state files. A card holds
    a slot unless its step is in FREE_STEPS (one that deploys still holds it). A chain shares one slot; a waiting mothership holds none."""
    out = {}
    items = [(r['id'], r.get('chain')) for r in running or [] if not resume.idle(s := (steps or {}).get(r['id'])) and s not in KIND_WAITS]
    items += [(qid, None) for qid, step in (steps or {}).items() if step not in FREE_STEPS and step not in KIND_WAITS and not resume.holdless(step)]
    for qid, chain in items:
        ids = out.setdefault(('chain', c) if (c := chain or (tasks.get(qid) or {}).get('chain')) else ('quest', qid), [])
        ids.append(qid) if qid not in ids else None
    return out


def live_slots(running, steps, tasks, joining=None):
    """Slots in use. joining = a card that wants to start: if a card of its chain still deploys, it uses the same slot and needs no other."""
    occ = live_occupants(running, steps, tasks)
    if joining:
        occ.pop(('chain', joining['chain']) if joining.get('chain') else ('quest', joining.get('id')), None)
    return len(occ)


def live_gate(task, cfg, live_running, running_ids=()):
    """decide said start: may the card really start? None = yes, else the reason. live_running = slots in use, from live_slots(..., joining=task);
    a card in running_ids (dispatch works on it) must not start again."""
    import quest_runner
    if task.get('id') in running_ids:
        return f'a dispatch job for {task.get("id")} is already running'
    sys.path.insert(0, HERE)
    import goals
    if held := goals.hold(task):                    # goal or main switch off: wait; running cards go on
        return held[0]
    grade, pri = task.get('grade') or 'dev', task.get('priority') or 'P2'
    if task.get('children'):
        return f'{task.get("id")} was already planned into child cards ({len(task["children"])})'
    if grade not in cfg.get('live_grades', ['simple']):
        return f'grade {grade} is not live yet (live: {", ".join(cfg.get("live_grades", ["simple"]))})'
    live_pri = cfg.get('live_priorities', list(LIVE_PRIORITIES))
    if pri not in live_pri:
        return f'{pri} is not live yet (only {"/".join(live_pri)})'
    if not quest_runner.read_proposal(task) and not quest_runner.contract_ok(task):
        return 'contract incomplete (needs done_when, allowed_paths, verify)'
    c = task.get('contract') or {}
    if 'post_merge' in c or 'live_checks' in c:
        sys.path.insert(0, HERE)
        import post_merge
        if bad := post_merge.validate(c, check_files=False):
            return 'post-merge contract rejected: ' + '; '.join(bad)[:500]
    cutoff = _brief_cutoff(cfg)
    if cutoff is not None and (task.get('added') or 0) >= cutoff:
        sys.path.insert(0, HERE)
        import brief
        if not brief.ok_for_gate(task):
            return 'brief missing (needs what and see)'
    cap = slot_cap(cfg, pri, 'wip_live')
    if live_running >= cap:
        return f'live WIP full: {live_running}/{cap} running'
    return None


REFRESH_EVERY_S = 300                            # ask one vendor again at most every 5 minutes
STALE_NOTE_S = 900                               # old readings block starts this long: tell the owner once
FALLBACK = {}                                    # stand-ins: card id -> (vendor, model, reason), used at the start


def refresh_quota(vendor, now):
    """Read the quota of one vendor now (dispatch who --refresh-only writes the roster), at most once in REFRESH_EVERY_S. New roster or None."""
    path = _state('quota-refresh.json')
    try:
        with open(path) as f:
            seen = json.load(f)
    except (OSError, ValueError):
        seen = {}
    seen = seen if isinstance(seen, dict) else {}
    if os.environ.get('AVALON_TESTS_RUNNING') or now - (seen.get(vendor) or 0) < REFRESH_EVERY_S:     # tests never ask a vendor
        return None
    _write_json(path, dict(seen, **{vendor: now}))
    try:
        with open(f'{CORE}/skills/dispatch/providers.json') as f:
            key = (json.load(f).get(vendor) or {}).get('quota')
        if not key:
            return None
        subprocess.run([f'{CORE}/skills/dispatch/dispatch', 'who', '--refresh-only', key, '--json'], capture_output=True, timeout=200)
        with open(_state('roster.json')) as f:
            return json.load(f)
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print(f'quota refresh {vendor} failed: {e}', file=sys.stderr)
        return None


def _write_json(path, data):
    os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    tmp = f'{path}.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f)
    os.replace(tmp, path)


def _stale_mark(vendor, windows, now):
    """Note which windows of a vendor block starts because their reading is too old (quota-stale.json); remove the note when none does."""
    path = _state('quota-stale.json')
    try:
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    new = {k: v for k, v in d.items() if not k.startswith(f'{vendor} ')}
    new.update({k: {**(v if (v := d.get(k)) and not stale_over(v, now) else {'since': now}), 'seen': now} for k in (f'{vendor} {w}' for w in windows)})
    if new != d:
        _write_json(path, new)


def notify_owner(text):
    """Send the owner a message through skills/notify, as for a red light on the site. In tests it sends nothing. Returns (sent?, text)."""
    try:
        r = subprocess.run([f'{CORE}/skills/notify/notify', 'send', '--topic', 'system', '-'], input=text,
                           capture_output=True, text=True, timeout=60)
        return r.returncode == 0, (r.stdout or r.stderr).strip()[:120]
    except (OSError, subprocess.SubprocessError) as e:
        return False, type(e).__name__


def stale_watch(now, deliver=None):
    """Old readings have blocked starts for more than STALE_NOTE_S: tell the owner once which vendor and window. If it could not be sent
    (for example no key), try again every REFRESH_EVERY_S. Returns the action owner_note."""
    path, acts, deliver = _state('quota-stale.json'), [], deliver or notify_owner
    try:
        with open(path) as f:
            old = json.load(f)
        d = still_stale(old)
        for k, v in d.items():
            if v.get('noted') or stale_over(v, now) or now - v['since'] <= STALE_NOTE_S or now - (v.get('tried') or 0) < REFRESH_EVERY_S:
                continue
            text = (f'Nothing can start on {k}: its quota reading has been too old for {int(now - v["since"]) // 60} min '
                    f'and the on-demand refresh did not fix it. Check the usage reader for this vendor.')
            ok, why = deliver(text)
            v['tried'] = now
            if ok:
                v['noted'] = now
            acts.append({'id': None, 'action': 'owner_note', 'step': 'quota-stale',
                         'reason': f'{text} ({"sent to the owner" if ok else f"not delivered: {why}; retrying"})'})
        (acts or d != old) and _write_json(path, d)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return acts


def quota_gate(task, cfg, now=None, roster=None, vendor=None, refresh=None):
    """The quota gate before a start. Only the vendor that will build counts (chosen as in quest_runner._crew), not the reviewer. None = the
    5-hour and weekly windows and the model's own window (quest_runner.model_quota) have room; else the text says which one lacks how much. Old
    reading: ask that vendor again first (refresh, by default refresh_quota). Still unknown, or below the floor: try the next vendor of the
    ladder and note it in FALLBACK for the tick. A broken roster or any exception blocks the start with a reason and never stops the tick.
    cfg['quota_gate'] = False switches the gate off."""
    try:
        if cfg.get('quota_gate', True) is False:
            return None
        sys.dont_write_bytecode = True
        sys.path.insert(0, HERE)
        import decide as dmod
        now = now or time.time()
        refresh = refresh or (refresh_quota if roster is None else None)     # the caller gave a roster (test, preview): ask nobody
        roster = roster if roster is not None else dmod.rjson(os.path.join(paths.STATE, 'roster.json'))
        if not isinstance(roster, dict) or not isinstance(roster.get('agents'), list):
            return 'quota gate: roster unreadable, not starting'
        import quest_runner
        from rules.start import active_quests, fallback, not_connected, quota_windows, waits_first
        crew = (vendor, None) if vendor else quest_runner._crew(task, cfg)
        v = crew[0]    # only the vendor that will build

        def check(v, roster):
            return quest_runner.dispatch_pause(v, now) or quota_windows(dmod, roster, v, task, cfg, now, lambda: active_quests(quest_runner))
        blocked, stale = check(v, roster)
        if stale and refresh and (new := refresh(v, now)) is not None:
            roster = new                        # judge by the new reading
            blocked, stale = check(v, roster)
        _stale_mark(v, stale, now)
        floor = bool(blocked)                   # below the floor; the window of a model is handled apart
        if not blocked and not vendor:          # model window empty: wait if the contract names it, else the next role
            blocked = [why for why in [quest_runner.model_quota(task, cfg, crew, now, roster)[1]] if why]
        if not blocked:
            if not vendor and task.get('id'):
                quest_runner.GATED[task['id']] = v     # start picks another vendor: judge that one too
            return None
        if (stale or floor) and not vendor and task.get('id') and not waits_first(blocked):    # unknown or below the floor: try the next vendor
            note = ('not connected' if not_connected(roster, v) else 'quota reading unreadable' if stale or any('unreadable' in b for b in blocked)
                    else 'paused' if any('is not dispatchable now' in b for b in blocked) else 'below its floor')
            if fb := fallback(task, cfg, v, quest_runner, lambda a, m: quest_runner.model_quota(task, cfg, (a, m), now, roster),
                              win_ok=lambda a: not check(a, roster)[0]):
                quest_runner.GATED[task['id']] = fb[0]
                FALLBACK[task['id']] = (*fb, f'{v} {note} ({"; ".join(blocked)})')
                return None
        return __import__('model_matrix').connect_first(roster) or 'quota gate: ' + '; '.join(blocked)
    except Exception as e:
        return f'quota gate error, not starting: {type(e).__name__}: {e}'


def _board_queue(snap, cfg, tasks):
    """Board side: every queued QUEST with the reason the scheduler decided this tick (snap['verdicts'], written by tick from
    queue_reasons). No verdicts (tests, demo) → queue_reasons on the given snap. Never a second, different computation."""
    if not isinstance(snap.get('verdicts'), dict):
        yield from queue_reasons(snap, cfg, tasks)
        return
    queued = {q['id'] for q in snap['quests'] if q.get('state') == 'queued'}
    yield from ((qid, why) for qid, why in snap['verdicts'].items() if qid in queued)
    yield from ((qid, 'Waiting for the scheduler to select this QUEST') for qid in sorted(queued - set(snap['verdicts'])))


def queue_reasons(snap, cfg, tasks, held=None):
    """Every queued QUEST in the scheduler's order with its real blocking reason. held = {id: why} the tick's start gates
    (live_gate / quota_gate / start) returned this round; those win over anything computed here."""
    held = held or {}
    by_id = {q['id']: q for q in snap['quests']}
    running, chains, used = _running_slots(snap, by_id)
    decision = decide(snap, cfg)
    stale = snap.get('data_at') is None or snap['now'] - snap['data_at'] > STALE_S
    finishing = decision['action'] in ('merge', 'deploy')
    expiring = decision['quest_id'] if decision['action'] == 'expire' else None
    for head, members, _, chain in _units([q for q in by_id.values() if q['state'] == 'queued']):
        blocked = held.get(head['id']) or (
            _gate(head, chain, snap, cfg, by_id, used, running, chains)
            or live_gate(tasks[head['id']], cfg, live_slots(snap['running'], snap.get('steps'), tasks, joining=tasks[head['id']]), running))
        for quest in [head] + [q for q in members if q is not head]:
            qid = quest['id']
            reason = held.get(qid) or decision['skipped'].get(qid)
            if not reason:
                if stale or finishing or qid == expiring:
                    reason = decision['reason']
                elif quest is not head:
                    reason = f'Waits behind {head["id"]} in this chain'
                else:
                    reason = blocked or (f'Waiting for the scheduler to handle expiry ({expiring})' if expiring
                                         else 'Waiting for the scheduler to select this QUEST')
            yield qid, reason


def adoptable(tasks, busy, rows=None, states=None):
    """Finished branches in dispatch.jsonl to adopt: [(task, wt, to, model)]. Not those done or paused, with a state file, or with nothing new for main."""
    import quest_runner
    if rows is None:
        try:
            sys.path.insert(0, HERE)
            import conductor_ledgers                         # reads old and new places of the log
            rows = conductor_ledgers.read_lines(_state(''), tail=3000)
        except Exception:                               # not readable: adopt nothing in this tick
            return []
    out, seen = [], set()
    for line in rows:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        wt, qid = r.get('worktree'), r.get('request')
        if (r.get('from') != 'avalon-request' or r.get('mode') != 'work' or r.get('exit') != 0 or not wt or qid not in tasks
                or qid in seen or qid in busy or halted(tasks[qid]) or quest_runner.seen(qid)):
            continue
        if states is not None and any(states.get(a) not in MERGED for a in waits_on(tasks[qid], tasks)):
            continue                                # the card before is not merged: wait, as for a start
        ahead = quest_runner._git('rev-list', '--count', f'main..avalon/{wt}')
        if ahead and ahead.strip().isdigit() and int(ahead) > 0:
            seen.add(qid)
            out.append((tasks[qid], wt, r.get('to'), r.get('model')))
    return out


def _expire(qid, cfg, now):
    """Check again under the lock that the card has expired, then write it and return the new card."""
    from requests import _lock, _read, _write
    path = Path(BACKLOG).absolute()
    with _lock(Path(f'{path}.lock'), mode=0o640):
        data = _read(path)
        if data is None:
            raise FileNotFoundError(path)
        task = next((t for t in data['tasks'] if t.get('id') == qid), None)
        overdue = task and _overdue(_quests([task])[0], {'now': now}, cfg)
        if not overdue:
            return None
        priority, days, ttl = overdue
        reason = f'{priority} 排了 {int(days)} 天沒開工(上限 {ttl} 天)'
        task.update(status='done', closed_as='expired', closed_reason=reason, closed_at=int(now))
        _write(path, data, path.stat().st_mode & 0o777)
        return task


def _clear_reopened_closures(tasks):
    """Remove a previous closure after the legacy /tasks status action reopens a card."""
    from requests import _lock, _read, _write

    closed = {qid: task for qid, task in tasks.items() if task.get('closed_as') in DROPPED_STATES}
    if not closed:
        return tasks
    # /tasks only writes status. A Reopen → Done between ticks is visible in its audit trail.
    manual = {}
    try:
        with open(_state('audit.jsonl'), encoding='utf-8') as log:
            for line in log:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get('action') != 'backlog.set' or row.get('ok') is not True:
                    continue
                detail = row.get('detail')
                if not isinstance(detail, dict) or not isinstance(detail.get('id'), str):
                    continue
                qid, ts = detail['id'], row.get('ts')
                at = closed.get(qid, {}).get('closed_at')
                if not isinstance(at, (int, float)) or not isinstance(ts, (int, float)) or ts < at:
                    continue
                status = detail.get('status')
                if status == 'todo' or (status == 'done' and qid in manual):
                    manual[qid] = status
    except FileNotFoundError:
        pass
    reopened = {qid for qid, task in closed.items() if task.get('status') != 'done' or manual.get(qid) == 'done'}
    if not reopened:
        return tasks

    path = Path(BACKLOG).absolute()
    with _lock(Path(f'{path}.lock'), mode=0o640):
        data = _read(path)
        if data is None:
            raise FileNotFoundError(path)
        changed = False
        for task in data['tasks']:
            qid = task.get('id')
            if qid not in reopened or any(task.get(k) != closed[qid].get(k) for k in ('closed_as', 'closed_at')):
                continue
            for field in ('closed_as', 'closed_reason', 'closed_into', 'closed_at'):
                task.pop(field, None)
            if task.get('state') in DROPPED_STATES:
                task.pop('state')
            changed = True
        if changed:
            _write(path, data, path.stat().st_mode & 0o777)
    return {task['id']: task for task in data['tasks'] if task.get('id')}


def reserve_watch(cfg, now, roster=None):
    """Did a 5-hour window reach the line of the floor (decide.gate for simple: a reading exists and is too low)? Returns a 'reserve' action
    only when that begins or ends. State in reserve-hold.json. An unknown reading is not "reached"; errors go to stderr."""
    acts = []
    try:
        sys.dont_write_bytecode = True
        if HERE not in sys.path:
            sys.path.insert(0, HERE)
        import decide as dmod
        path = _state('reserve-hold.json')
        try:
            with open(path) as f:
                hold = json.load(f)
            hold = hold if isinstance(hold, dict) else {}
        except (OSError, ValueError):
            hold = {}
        if roster is None:
            try:
                with open(_state('roster.json')) as f:
                    roster = json.load(f)
            except (OSError, ValueError) as e:
                print(f'reserve watch could not read roster: {e}', file=sys.stderr)
        old = json.dumps(hold, sort_keys=True)
        for v in (cfg.get('ladder') or {}).get('vendors') or []:
            try:
                r = dmod.gate(v, '5h', 'simple', now=now, cfg=cfg, roster=roster)
                if str(r.get('reason') or '').startswith('gate error'):
                    print(f'reserve watch {v}: {r.get("reason")}', file=sys.stderr)
                a = next((x for x in (roster or {}).get('agents', []) if isinstance(x, dict) and x.get('agent') == v), {})
                w = next((x for x in ((a.get('quota') or {}).get('windows') or []) if isinstance(x, dict) and x.get('name') == '5h'), {})
                if v in hold:
                    ra = hold[v].get('resets_at')
                    if r.get('ok') or (isinstance(ra, (int, float)) and ra <= now):
                        why = hold.pop(v).get('reason') or ''
                        acts.append({'id': None, 'action': 'reserve', 'step': 'release', 'reason': f'{v} 5h reserve released (was: {why})'})
                elif not r.get('ok') and (r.get('short') or 0) > 0:
                    hold[v] = {'since': now, 'resets_at': w.get('resets_at'), 'reason': r.get('reason')}
                    acts.append({'id': None, 'action': 'reserve', 'step': 'hold', 'reason': r.get('reason')})
            except Exception as e:
                print(f'reserve watch {v} failed: {e}', file=sys.stderr)
        if json.dumps(hold, sort_keys=True) != old:
            tmp = f'{path}.tmp'
            with open(tmp, 'w') as f:
                json.dump(hold, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
    except Exception as e:
        print(f'reserve watch failed: {e}', file=sys.stderr)
    return acts


CARD_MODEL_S = 330                               # model time of a dev card: build about 300 s, review about 30 s
MODEL_BOUNDS = (1, 4)                            # fewest and most model calls at a time


def suggest_slots(pools, pressure, queue, cfg, cores):
    """Shadow only: suggest how many model calls and test runs could go at the same time, with reasons. A pure function; nothing uses the result.
    pools = [{vendor, ok, left, floor, est, hours, week_ok}]; pressure = {psi_cpu, psi_mem};
    queue = {running, ready, unmerged}: cards in a model step, queued cards that could run beside them, unmerged branches."""
    why_m, quota = [], 0.0
    for p in pools:                              # A. cards that the quota allows before its reset, as cards at a time
        if not p.get('ok') or not p.get('week_ok') or not p.get('est'):
            why_m.append(f'{p["vendor"]}: 0 (no quota to dispatch or week reserve reached)')
            continue
        cards = max(0.0, p['left'] - p['floor']) / p['est']
        hours = max(0.25, p.get('hours') or 5)
        n = cards * CARD_MODEL_S / (hours * 3600)
        quota += n
        why_m.append(f'{p["vendor"]}: 5h {p["left"]:g}% left, reserve {p["floor"]:g}%, ≈{cards:.1f} card(s) before reset in {hours:.1f}h → {n:.2f} concurrent')
    par = queue['running'] + queue['ready']      # C. no more than there are cards to run; merge first if many wait
    if queue['unmerged'] >= cfg.get('drain_at', 3):
        par = queue['running']
        why_m.append(f'drain: {queue["unmerged"]} unmerged >= {cfg.get("drain_at", 3)}, no new cards')
    why_m.append(f'parallel cards: {queue["running"]} running + {queue["ready"]} ready = {par}')
    model = max(MODEL_BOUNDS[0], min(int(quota), par, MODEL_BOUNDS[1]))
    base = max(1, cores - 1)                     # B. cores - 1, and one less under pressure
    why_c, cpu = [f'{cores} core(s) → start at {base}'], base
    for k, cap in (('psi_cpu', cfg.get('psi_cpu_max', 20)), ('psi_mem', cfg.get('psi_mem_max', 10))):
        v = pressure.get(k)
        if v is None or v >= cap:
            cpu -= 1
            why_c.append(f'{k} {"unknown" if v is None else v} >= {cap} → -1')
    return {'model': {'suggested': model, 'reasons': why_m}, 'cpu': {'suggested': max(1, cpu), 'reasons': why_c}}


def _slot_inputs(snap, cfg, roster=None):
    """Input for the shadow count: what each vendor has left, its floor and estimate, the pressure, and the cards that could run."""
    import decide as dmod
    roster = roster if roster is not None else dmod.rjson(_state('roster.json')) or {}
    pools = []
    for v in (cfg.get('ladder') or {}).get('vendors') or []:
        g5, gw = (dmod.gate(v, w, 'dev', now=snap['now'], cfg=cfg, roster=roster) for w in ('5h', 'week'))
        a = next((x for x in roster.get('agents', []) if isinstance(x, dict) and x.get('agent') == v), {})
        w = next((x for x in ((a.get('quota') or {}).get('windows') or []) if isinstance(x, dict) and x.get('name') == '5h'), {})
        ra = w.get('resets_at')
        pools.append({'vendor': v, 'ok': bool((snap.get('quota_ok') or {}).get(v)) and g5.get('left') is not None,
                      'left': g5.get('left') or 0, 'floor': g5.get('floor') or 0, 'est': g5.get('est'), 'week_ok': bool(gw.get('ok')),
                      'hours': (ra - snap['now']) / 3600 if isinstance(ra, (int, float)) and ra > snap['now'] else None})
    by_id = {q['id']: q for q in snap['quests']}
    running, chains, _ = _running_slots(snap, by_id)
    ready = sum(1 for head, _m, _p, chain in _units([q for q in snap['quests'] if q.get('state') == 'queued' and not q.get('paused')])
                if not (chain and chain in chains) and all((by_id.get(a) or {}).get('state') in MERGED for a in _list(head.get('after')))
                and not _overlaps(head, snap, cfg, by_id, running))
    model_steps = ('read', 'plan', 'build', 'review')
    busy = sum(1 for r in running if (snap.get('steps') or {}).get(r, 'build') in model_steps)
    return pools, {'psi_cpu': snap.get('psi_cpu'), 'psi_mem': snap.get('psi_mem')}, {'running': busy, 'ready': ready, 'unmerged': snap.get('unmerged_count', 0)}


def _shadow_snap(snap, tasks, pre, gone, started):
    """The queue as it was before the gates: held cards get their state back, cards started in this tick count as running. snap stays as it is."""
    ids = {i for i, _ in started}
    quests = [dict(q, state='running' if q['id'] in ids else pre.get(q['id'], q['state']) if q['state'] == 'held' and q['id'] not in gone
                   else q['state']) for q in snap['quests']]
    seen = {r['id'] for r in snap.get('running') or []}
    running = list(snap.get('running') or []) + [{'id': i, 'chain': (tasks.get(i) or {}).get('chain')} for i in ids - seen]
    return dict(snap, quests=quests, running=running, steps=dict(snap.get('steps') or {}, **dict(started)))


def slots_shadow(snap, cfg, roster=None, cores=None, log_path=None):
    """Every tick: add the suggestion to <STATE>/slots-shadow.jsonl. It changes nothing."""
    pools, pressure, queue = _slot_inputs(snap, cfg, roster)
    row = dict(suggest_slots(pools, pressure, queue, cfg, cores or os.cpu_count() or 1),
               ts=time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(snap['now'])), wip=cfg.get('wip', 2), queue=queue)
    _append(log_path or _state('slots-shadow.jsonl'), row)
    return row


def _dual(cfg, now):
    """The dual run of the rule engine (rules/dualrun.py). If it cannot be loaded, the tick goes on without it."""
    try:
        from rules import dualrun
        return dualrun.DualRun(cfg, now)
    except Exception:
        return None


def _dual_call(dual, method, *args):
    try:
        dual and getattr(dual, method)(*args)
    except Exception:                               # the dual run must never change a tick
        pass


def _check_resumed_scope(runner, tasks, now):
    """Board resumes must park on scope violations before the runner's escalation can widen scope."""
    acts = []
    for qid in runner.active():
        st = runner.load(qid) or {}
        if st.get('step') != 'scope' or not st.get('strict_scope') or qid not in tasks:
            continue
        if st.get('reverted_merge') and not st.get('reapply_sha'):     # merged, then reverted: put the change back before checking it
            with contextlib.suppress(Exception):
                runner._redo_reverted(st, now)
            runner.save(st)
            if not st.get('reapply_sha'):                              # the scope step parks it or hands the conflict to the builder
                continue
        contract = tasks[qid].get('contract') or {}
        allowed = contract.get('allowed_paths') or []
        if st.get('wt'):
            why, files = runner.scope_check(st, [allowed] if isinstance(allowed, str) else allowed)
        else:
            why, files = 'no worktree to check', []
        if why or runner._locked(files, st, tasks[qid]):
            acts.append(runner.park(st, 'scope check failed: ' + (why or 'files in a locked area'), now, cause='guard'))
    return acts


def tick(now=None):
    """One tick: move the running cards on, then start one card if decide and the gates allow it. Returns the actions; none with scheduler.off."""
    if os.path.exists(_state('scheduler.off')):
        return sleep_gap.paused(now or time.time())
    os.makedirs(_state(''), exist_ok=True)
    with open(_state('scheduler.lock'), 'a') as lk, tick_log.TickLog(_state('scheduler-actions.jsonl'), _append) as log:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return []                               # the last tick still runs
        sys.path.insert(0, HERE)
        import quest_runner
        from steps.chain import remember
        tick_log.load_late()                        # before a merge or revert of this tick changes the files
        try:
            sys.path.insert(0, f'{CORE}/skills/dispatch')
            import activity
            activity.sweep(_state('dispatch-active'))
        except Exception:
            pass
        cfg, tasks = load_config(), load_tasks()
        try:
            tasks = _clear_reopened_closures(tasks)
        except (OSError, ValueError) as e:
            print(f'could not reconcile reopened cards: {e}', file=sys.stderr)
        snap = build_snapshot(now)
        acts = log.begin(sleep_gap.tick(snap['now']) + _check_resumed_scope(quest_runner, tasks, snap['now']), snap['now'])
        with resume.rooms(quest_runner, snap, cfg, tasks):    # blocked cards return only to a free slot
            acts += quest_runner.advance_all(tasks, cfg, snap['quota_ok'], snap['now'])
        acts += __import__('site_restart').tick(quest_runner, cfg, snap['now'])   # before the chain step: a failed restart takes merges back
        # Queued followers are marked by decide(). Followers that have started are stopped when the card before them was undone (steps/chain.py)
        parked_now, more = quest_runner.chain_after_advance(acts, tasks, snap['now'])
        acts += more
        if acts:                                  # park and close have changed the work list: read it again
            try:
                tasks, snap['quests'] = load_tasks(), load_quests()
            except (OSError, ValueError):
                pass
        closed = {a.get('id') for a in acts if a.get('action') in ('park', 'close')}
        try:            # predecessor merged by whatever way: its followers go back to todo. Also with rescue switched off
            if unpaused := __import__(RESCUE).chain_unpause(snap['now'], BACKLOG, exclude=closed):
                acts += unpaused
                tasks, snap['quests'] = load_tasks(), load_quests()
        except Exception as e:
            getattr(e, 'name', None) == RESCUE or print(f'chain unpause failed: {e}', file=sys.stderr)
        try:            # rescue: before new cards start. An error goes to stderr. Not part of the exported engine, where it is skipped
            if rescued := __import__(RESCUE).tick(snap['now'], cfg, BACKLOG, locked=True, exclude=closed):
                acts += rescued
                tasks, snap['quests'] = load_tasks(), load_quests()
        except Exception as e:
            getattr(e, 'name', None) == RESCUE or print(f'rescue failed: {e}', file=sys.stderr)
        owner_parked = {a['id'] for a in acts if a.get('action') == 'park' and a.get('needs_owner')}
        # Keep owner waits in the snapshot so a confirmation already in the request queue can still be applied.
        snap['quests'] = [q for q in snap['quests'] if q['id'] not in closed or q['id'] in owner_parked]
        snap['parked_now'] = parked_now - {a['id'] for a in acts if a.get('action') == 'chain-unpause'}   # their followers are still chain_parked
        snap['running'] = [r for r in snap['running'] if r['id'] not in owner_parked]
        runs = quest_runner.active()
        # A merged card that only has to deploy does not hold up its follower, but it still holds a slot (live_slots).
        # The check of a mothership holds a slot as well; advance_all has taken it already, so it comes before new cards
        snap['steps'] = steps = {r: slot_step(quest_runner.load(r)) for r in runs}
        state_of = {r: quest_runner.chain_step(r, s, resume.BLOCKED_STEP) for r, s in steps.items()}   # waits for the deploy lock: merged, no slot
        runs = [r for r in runs if state_of[r] not in ('deploy', 'done', 'children', *FINAL_STEPS)]
        for q in snap['quests']:
            step = state_of.get(q['id'])
            if step in ('deploy', 'done', 'children', *FINAL_STEPS):
                q['state'] = 'children' if step in ('children', *FINAL_STEPS) else 'merged'
        # for decide, these run too: they hold a slot and cannot start again
        seen = {r['id'] for r in snap['running']}
        snap['running'] += [{'id': r, 'chain': (tasks.get(r) or {}).get('chain')} for r in runs if r not in seen]
        busy = seen | set(runs)
        for r in snap['running']:                   # files really changed, for the overlap check; unknown: only the scope
            st = quest_runner.load(r['id']) if r['id'] in runs else None
            if st and st.get('refresh_wait') and st.get('refresh_fix_card'):
                r['refresh_fix_card'] = st['refresh_fix_card']
            try:
                r['changed'] = quest_runner._changed_names(st) if st and st.get('wt') else []    # None = unknown: use the scope
            except Exception:
                r['changed'] = None
        for q in snap['quests']:
            if q['id'] in busy:
                q['state'] = 'running'
        states = {q['id']: q['state'] for q in _quests(tasks.values())}
        states.update({q['id']: q['state'] for q in snap['quests']})
        for t, wt, to, model in not_halted(adoptable(tasks, busy, states=states), tasks, snap):     # finished branches need a slot too
            if live_slots(snap['running'], steps, tasks, joining=t) >= slot_cap(cfg, t.get('priority') or 'P2', 'wip_live'):
                continue                            # no slot; a later one may share the slot of its chain
            if not (act := adopt_locked((t, wt, to, model), tasks, snap, cfg)):
                continue                            # paused or closed a moment ago
            acts.append(act)
            busy = busy | {t['id']}
            snap['running'].append({'id': t['id'], 'chain': t.get('chain')})
            for q in snap['quests']:
                q['state'] = 'running' if q['id'] == t['id'] else q['state']      # decide must not start it now
        try:                                        # what the owner did on the board; errors must not stop the tick
            import quest_requests
            acts += quest_requests.process(_state(''), snap, cfg, tasks, busy, snap['now'], backlog=BACKLOG)
        except Exception as e:
            print(f'quest requests failed: {e}', file=sys.stderr)
        for q in snap['quests']:
            if q['state'] == 'parked' and (task := tasks.get(q['id'])):
                q.update(status=task.get('status'), paused_reason=task.get('paused_reason'), paused_by=task.get('paused_by'))
        drain_recount(snap, tasks)                  # count again: cards were parked or adopted in this tick
        # The first card in the order of decide that can really start. Those before it that cannot are written to the shadow log
        held, expired, full, verdicts = False, 0, False, {}     # verdicts: why each card waits; the board shows it
        by_id = {q['id']: q for q in snap['quests']}
        pre, gone, started = {q['id']: q['state'] for q in snap['quests']}, set(), []     # the queue before the gates, for the shadow count
        try:                                        # goals: weekly budget and automatic planning; errors must not stop the tick
            import goals_plan
            goals_plan.tick(tasks.values(), snap['now'], backlog=BACKLOG)
        except Exception as e:
            print(f'goal tick failed: {e}', file=sys.stderr)
        log.dual = dual = _dual(cfg, snap['now'])   # only writes down differences
        for _ in range(len(by_id) + 1):   # each pass skips or ends one card, or ends the search
            d = decide(snap, cfg)
            qid = d['quest_id']
            _dual_call(dual, 'decided', snap, d, tasks, busy, steps)
            if d['action'] == 'expire':             # close it and look on; beyond the limit, leave the rest for the next tick
                by_id[qid]['state'] = 'held'
                gone.add(qid)
                if expired < MAX_EXPIRE:
                    expired += 1
                    try:
                        task = _expire(qid, cfg, snap['now'])
                    except (OSError, ValueError) as e:
                        task = None
                        print(f'expire {qid} failed: {e}', file=sys.stderr)
                    if task:
                        tasks[qid] = task
                        by_id[qid].update(state='expired', status='done')
                        acts.append({'id': qid, 'action': 'expire', 'step': 'closed', 'reason': task['closed_reason']})
                continue
            if d['action'] != 'start':
                held or _shadow(snap, d)            # skipped cards are in the shadow log already
                break
            task = tasks.get(d['quest_id']) or {}
            why = live_gate(task, cfg, live_slots(snap['running'], steps, tasks, joining=task), busy)
            if why is None:                         # the quota gate comes last, because it reads files
                FALLBACK.pop(qid, None)
                why = quota_gate(tasks.get(d['quest_id']) or {}, cfg, snap['now'])
            if why is None:                         # start may pick another vendor: that one must pass too
                try:
                    t = tasks[qid]
                    if fb := FALLBACK.pop(qid, None):      # a stand-in for this start only
                        t = quest_runner.card_for_start(t, fb)
                    acts.append(quest_runner.start(t, cfg, snap['now']))
                    remember(qid, tasks)
                    if fb:
                        acts[-1]['reason'] = f'{acts[-1].get("reason") or "started"}; built by {fb[0]} because {fb[2]}'
                    started.append((qid, acts[-1].get('step') or 'build'))
                    _dual_call(dual, 'card', snap, by_id[qid], task, None, busy, steps, tasks)
                    break
                except quest_runner.QuotaGateHeld as e:
                    why = str(e)
            _dual_call(dual, 'card', snap, by_id[qid], task, why, busy, steps, tasks)
            if not (full and why.startswith('live WIP full')):     # "no slot" is logged for the first card only
                _shadow(snap, d, extra=f' [not started live: {why}]')
            full = full or why.startswith('live WIP full')
            verdicts[qid] = why
            held = True
            by_id[qid]['state'] = 'held'
        _dual_call(dual, 'finish')                  # counts and differences of the shadow periods
        try:                                        # why each queued card waits: the same function as for the board
            started_ids = {i for i, _ in started}
            verdicts = dict(queue_reasons(dict(snap, quests=[dict(q, state=pre[q['id']]) for q in snap['quests'] if q['id'] in pre
                                                             and q['id'] not in started_ids | gone]), cfg, tasks, verdicts))
        except Exception as e:
            print(f'queue reasons failed: {e}', file=sys.stderr)
        # blocked_by of the queued cards (docs/blocked-queue.md); cards started by hand are in running too
        active = {i for i, _ in started} | {q['id'] for q in snap['quests'] if q['state'] in ('running', 'merged', 'children')}
        queued.tick_marks(verdicts, active, snap['now'], snap['running'], _state(''))
        try:
            log_blocked(verdicts, snap['now'])
        except OSError as e:
            print(f'blocked reasons log failed: {e}', file=sys.stderr)
        acts += reserve_watch(cfg, snap['now'])
        acts += stale_watch(snap['now'])
        try:                                        # second review by another vendor after a same-vendor one; errors must not stop the tick
            acts += __import__('recheck').advance(cfg, snap['quota_ok'], busy | set(quest_runner.active()), snap['now'])
        except Exception as e:
            print(f'recheck failed: {e}', file=sys.stderr)
        acts += _inconsistent_pause_acts(tasks, snap['now'])
        try:                                        # tracing is on, but its package is missing: warn once
            acts += __import__('observability').warnings(snap['now'])
        except Exception as e:
            print(f'observability check failed: {e}', file=sys.stderr)
        log.write()
        try:                                        # metrics (off by default): written as one file at the end of the tick
            obs = __import__('observability')
            if obs.metrics_enabled():
                obs.record_tick(acts)
                running = snap['running'] + [{'id': i, 'chain': (tasks.get(i) or {}).get('chain')} for i, _ in started]
                obs.write_metrics({'avalon_slots_used': live_slots(running, steps, tasks),
                                   'avalon_slots_limit': slot_cap(cfg, 'P2', 'wip_live'),
                                   'avalon_queue_length': max(0, sum(v == 'queued' for v in pre.values()) - len(started)),
                                   'avalon_last_tick_timestamp_seconds': int(snap['now'])})
        except Exception as e:
            print(f'metrics failed: {e}', file=sys.stderr)
        try:                                        # the board is for the site: a failure must not stop the tick
            import quest_board
            quest_board.publish(_state(''), tasks, dict(snap, quests=_quests(tasks.values()), verdicts=verdicts), cfg, acts, _board_queue)
        except Exception as e:
            print(f'quest board snapshot failed: {e}', file=sys.stderr)
        try:                                        # shadow count of the slots: only a log
            slots_shadow(_shadow_snap(snap, tasks, pre, gone, started), cfg)
        except Exception as e:
            print(f'slots shadow failed: {e}', file=sys.stderr)
        try:                                        # move rule proposals on; errors must not stop the tick
            from rules import proposals
            proposals.advance(snap['now'])
        except Exception as e:
            print(f'rule proposals advance failed: {e}', file=sys.stderr)
        return acts


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] != ['tick']:
        print('usage: scheduler.py tick [--shadow]   (--shadow: decide only, no dispatching)', file=sys.stderr)
        return 2
    if '--shadow' in argv:
        tick_shadow()
    else:
        for a in tick():
            print(json.dumps(a, ensure_ascii=False))
        if LAST_CONFIG_PROBLEMS:
            print(json.dumps({'action': 'config-warning', 'reason': '; '.join(LAST_CONFIG_PROBLEMS)}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
