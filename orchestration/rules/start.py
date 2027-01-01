"""The start gates as rules. Order and texts are exactly those of scheduler.decide / _gate / live_gate / quota_gate, so that the dual run can
compare.
Merge, deploy, expiry and "nothing queued" are actions, not gates, and stay in decide.
Helpers of the scheduler are imported inside the functions: nothing is copied, and there is no circular import.
Quiet hours come from params['window'] only (rules in environments.json); without one that rule abstains.
A rule returns (reason_code, detail): the code is the id of the rule, detail the text of the old gate."""
import json, os
from pathlib import Path

import paths
from rules import DENY, Rule, result


def _ctx(snap):
    """What decide works out before the gates: by_id, running card -> chain, running chains, slots in use.
    With ctx_memo in the snapshot (an empty dict, only from sim/engine.py, whose snapshots do not change) it is worked out once."""
    import scheduler
    memo = snap.get('ctx_memo')
    if memo:
        return memo['ctx']
    by_id = {q['id']: q for q in snap.get('quests') or []}
    out = (scheduler, by_id, *scheduler._running_slots(snap, by_id))
    if memo is not None:
        memo['ctx'] = out
    return out


def quota_data(snap, card, cfg, p):
    import scheduler
    if snap.get('data_at') is None:
        return 'quota_data', 'quota data time unknown (roster checked_at missing)'
    if snap['now'] - snap['data_at'] > scheduler.STALE_S:
        return 'quota_data', f'quota data is {int(snap["now"] - snap["data_at"])}s old (> {scheduler.STALE_S}s); not deciding on stale data'


def trading_window(snap, card, cfg, p):
    import scheduler
    window, hm = p.get('window'), snap.get('taipei_hm') or ''
    if not window or not hm:
        return None
    start, end = window
    if scheduler.in_quiet(hm, (start, end)):
        return 'trading_window', f'no new work during {start}–{end} Taipei (now {hm})'


def chain(snap, card, cfg, p):                          # A11
    _, _, _, chains, _ = _ctx(snap)
    c = card.get('chain')
    if c and c in chains:
        return 'chain', f'chain {c} is already running in a slot (one card at a time)'


def drain(snap, card, cfg, p):                          # A12
    import scheduler
    if scheduler._pri(card) >= 2 and snap.get('unmerged_count', 0) >= cfg.get('drain_at', 3):
        return 'drain', f'drain mode: {snap["unmerged_count"]} unmerged branches >= {cfg.get("drain_at", 3)}; P2/P3 wait'


def slots(snap, card, cfg, p):                          # A13
    scheduler, _, _, _, used = _ctx(snap)
    cap = scheduler.slot_cap(cfg, scheduler._pri(card))
    if used >= cap:
        return 'slots', f'slots full: {used}/{cap} in use'


def taken_over(a, cards):
    """The card that does the work of card a now: when a was closed as replaced by or merged into another one, that one (closed_into), and so on.
    A loop, or a closed card that nobody took over, stays as it is. cards = {id: card as in the work list}."""
    seen, at = set(), a
    while at not in seen:
        seen.add(at)
        c = cards.get(at) or {}
        if c.get('status') != 'done' or c.get('closed_as') not in ('superseded', 'merged_into') or c.get('closed_into') not in cards:
            return at
        at = c['closed_into']
    return a


def waits_on(card, cards):
    """The ids in `after` of a card, each as the card that does its work now (taken_over). The card itself is left out: it does not wait for itself.
    The queue, handed-over branches, steps/chain.py and rescue.chain_unpause all read `after` here. Never write the result back to a card: when
    the closed card is opened again, the card must wait for that one."""
    import scheduler
    return [a for a in dict.fromkeys(taken_over(a, cards) for a in scheduler._list(card.get('after'))) if a != card.get('id')]


def halted(card):
    """Closed or paused in any form: a finished branch of this card is not adopted."""
    import scheduler
    return card.get('status') in ('done', 'paused') or scheduler.is_paused(card) or scheduler._owner_paused(card)


def not_halted(found, tasks, snap):
    """The rows of scheduler.adoptable, each card read again just before it is adopted: the old task page can pause or close it after the tick has
    read the work list. A card that may not go on is brought up to date in tasks and snap, so that this tick does not start it either; one that is
    gone or cannot be read is held for this tick."""
    import scheduler
    for t, *rest in found:
        try:
            card = scheduler.load_tasks().get(t['id'])
        except (OSError, ValueError):
            card = None
        if card and not halted(card):
            tasks[t['id']] = card
            yield (card, *rest)
            continue
        if card:
            tasks[t['id']] = card
        row = {k: v for k, v in scheduler._quests([card])[0].items() if k != 'after'} if card else {'state': 'held'}
        for q in snap['quests']:
            if q['id'] == t['id']:
                q.update(row)


def adopt_locked(row, tasks, snap, cfg):
    """Adopt one row of not_halted, or return None when its card may not go on any more. The card is read again and the state file is written under
    the lock of the work list, so a pause by the old task page comes before the read or after the adoption. A card of an unknown project is parked
    by adopt, and that takes the same lock: it is adopted after the lock is released."""
    import quest_runner, scheduler
    from requests import _lock
    from steps.chain import remember
    path = os.path.abspath(scheduler.BACKLOG)
    with _lock(Path(f'{path}.lock'), mode=0o640):
        fresh = next(not_halted([row], tasks, snap), None)
        if fresh is None:
            return None
        t, wt, to, model = fresh
        if quest_runner._set_project({}, t) is None:
            act = quest_runner.adopt(t, wt, cfg, snap['now'], agent=to, model=model)
            remember(t['id'], tasks)
            return act
    return quest_runner.adopt(t, wt, cfg, snap['now'], agent=to, model=model)


STALE_GAP_S = 3600           # no start was blocked by an old reading for this long: the next time begins a new episode


def stale_over(mark, now):
    return now - (mark.get('seen') or mark['since']) > STALE_GAP_S


def still_stale(marks):
    """The notes of quota-stale.json without the windows that were read again since the note began: that episode is over, also when no card asked,
    or when that reading is too old by now (no tick ran in between). A reading that was fresh at `since` cannot be the one that began the note."""
    import decide, scheduler
    roster, cfg = decide.rjson(scheduler._state('roster.json')), scheduler.load_config()
    agents = roster.get('agents') if isinstance(roster, dict) else None
    again = set()
    for x in agents if isinstance(agents, list) else []:
        q = x.get('quota') if isinstance(x, dict) else None
        for w in (q.get('windows') or []) if isinstance(q, dict) else []:
            at = w.get('checked_at') or q.get('checked_at')
            k = f'{x.get("agent")} {w.get("name")}'
            if k in marks and isinstance(at, (int, float)) and marks[k]['since'] - at <= decide.fresh_s(x.get('agent'), w.get('name'), cfg):
                again.add(k)
    return {k: v for k, v in marks.items() if k not in again}


def after_text(a, state):
    """Why a card waits for card a. rules/queued.py reads the id and the state from the beginning of this text."""
    import scheduler
    never = '; it was closed without merging and will not merge: point this card at another one or close it'
    return f'waiting on {a} to merge (now {state or "unknown"})' + (never if state in scheduler.DROPPED_STATES else '')


def after(snap, card, cfg, p):                          # A14
    scheduler, by_id, _, _, _ = _ctx(snap)
    for a in scheduler._list(card.get('after')):
        st = (by_id.get(a) or {}).get('state')
        if st not in scheduler.MERGED:
            return 'after', after_text(a, st)


def excl(snap, card, cfg, p):                           # A15
    scheduler, by_id, running_ids, _, _ = _ctx(snap)
    mine = set(scheduler._list(card.get('excl')))
    for rid in running_ids:
        if rid in mine or card['id'] in set(scheduler._list((by_id.get(rid) or {}).get('excl'))):
            return 'excl', f'mutually exclusive with running {rid}'


def overlap(snap, card, cfg, p):                        # A16
    scheduler, by_id, running_ids, _, _ = _ctx(snap)
    why = scheduler._overlaps(card, snap, cfg, by_id, running_ids)
    if why:
        return 'overlap', why


def quota_wait(snap, card):
    import scheduler
    ok, crew = snap.get('quota_ok') or {}, scheduler._list(card.get('crew'))
    if not any(ok.get(a) for a in (crew or ok)) or (snap.get('connect') and not crew):     # a local model can only read
        return snap.get('connect') or (f'no crew member ({", ".join(crew)}) has quota to dispatch' if crew else 'no provider has quota to dispatch')


def quota_ok(snap, card, cfg, p):                       # A17
    if why := quota_wait(snap, card):
        return 'quota_ok', why


LOAD_MAX = 1.0      # load_per_cpu_max, for systems without PSI (macOS): 1-minute load / cores; 1.0 = every core is busy


def no_psi(snap):
    """This snapshot has load instead of PSI (steps/procs.host_pressure)."""
    return snap.get('psi_cpu') is None and snap.get('psi_mem') is None and snap.get('load_per_cpu') is not None


def load_wait(snap, cfg):
    """The reason when the load is too high, else None. Begins like the PSI text, because messages.py looks for that. scheduler._gate uses it too."""
    load, limit = snap['load_per_cpu'], cfg.get('load_per_cpu_max', LOAD_MAX)
    if load >= limit:
        return f'CPU pressure {round(load, 2)} >= {limit} (1-minute load per CPU; this system has no pressure readings)'


def pressure_unknown(snap, card, cfg, p):               # A18
    if no_psi(snap):
        return None
    if snap.get('psi_cpu') is None or snap.get('psi_mem') is None:
        return 'pressure_unknown', 'host pressure unknown'


def cpu(snap, card, cfg, p):                            # A18
    if no_psi(snap):
        why = load_wait(snap, cfg)
        return why and {**result('cpu', DENY, 'cpu', why),
                        'params': {'pressure': round(snap['load_per_cpu'], 2), 'limit': cfg.get('load_per_cpu_max', LOAD_MAX)}}
    limit = cfg.get('psi_cpu_max', 20)
    if snap['psi_cpu'] >= limit:
        # detail is the text of the old gate; params carry the numbers for the sentence the owner reads
        return {**result('cpu', DENY, 'cpu', f'CPU pressure {snap["psi_cpu"]} >= {limit}'),
                'params': {'pressure': snap['psi_cpu'], 'limit': limit}}


def memory(snap, card, cfg, p):                         # A18
    if (snap.get('psi_mem') or 0) >= cfg.get('psi_mem_max', 10):
        return 'memory', f'memory pressure {snap["psi_mem"]} >= {cfg.get("psi_mem_max", 10)}'


def p3(snap, card, cfg, p):                             # A19
    import scheduler
    if scheduler._pri(card) == 3 and not snap.get('quota_waste'):
        return 'p3', 'P3 only starts when some provider is at waste level'


# The gates at the real start: scheduler.live_gate and scheduler.quota_gate. card is the whole card from tasks.json. The snapshot also has busy (ids
# dispatch works on; missing = the running ids), tasks (to count slots) and roster (the quota readings; missing or malformed = not readable). The
# quota rules read only roster and now, except first_reading, which looks into the history. They do not set quest_runner.GATED: that is left to the
# old gate.

def dispatch_running(snap, card, cfg, p):
    busy = snap['busy'] if 'busy' in snap else [r['id'] for r in snap.get('running') or []]
    if card.get('id') in busy:
        return 'dispatch_running', f'a dispatch job for {card.get("id")} is already running'


def goal_off(snap, card, cfg, p):                       # the switch of the goal; core
    import goals
    held = goals.hold(card)
    if held:
        return {**result('goal_off', DENY, 'goal_off', held[0]), 'params': held[1]}


def children(snap, card, cfg, p):                       # A21
    if card.get('children'):
        return 'children', f'{card.get("id")} was already planned into child cards ({len(card["children"])})'


def live_grade(snap, card, cfg, p):                     # A22
    grade = card.get('grade') or 'dev'
    if grade not in cfg.get('live_grades', ['simple']):
        return 'live_grade', f'grade {grade} is not live yet (live: {", ".join(cfg.get("live_grades", ["simple"]))})'


def live_priority(snap, card, cfg, p):                  # A22
    import scheduler
    pri, live_pri = card.get('priority') or 'P2', cfg.get('live_priorities', list(scheduler.LIVE_PRIORITIES))
    if pri not in live_pri:
        return 'live_priority', f'{pri} is not live yet (only {"/".join(live_pri)})'


def contract(snap, card, cfg, p):
    import quest_runner
    if not quest_runner.read_proposal(card) and not quest_runner.contract_ok(card):
        return 'contract', 'contract incomplete (needs done_when, allowed_paths, verify)'


def post_merge(snap, card, cfg, p):
    c = card.get('contract') or {}
    if 'post_merge' in c or 'live_checks' in c:
        import post_merge as pm
        if bad := pm.validate(c, check_files=False):
            return 'post_merge', 'post-merge contract rejected: ' + '; '.join(bad)[:500]


def brief(snap, card, cfg, p):                          # A25
    import scheduler
    cutoff = scheduler._brief_cutoff(cfg)
    if cutoff is not None and (card.get('added') or 0) >= cutoff:
        import brief as bmod
        if not bmod.ok_for_gate(card):
            return 'brief', 'brief missing (needs what and see)'


def live_wip(snap, card, cfg, p):                       # A26
    import scheduler
    used = scheduler.live_slots(snap.get('running'), snap.get('steps'), snap.get('tasks') or {}, joining=card)
    cap = scheduler.slot_cap(cfg, card.get('priority') or 'P2', 'wip_live')
    if used >= cap:
        return 'live_wip', f'live WIP full: {used}/{cap} running'


def _quota(snap, card, cfg, check):
    """What the quota rules share: the switch, a check of the roster, and the reason after an exception, as in scheduler.quota_gate."""
    try:
        if cfg.get('quota_gate', True) is False:
            return None
        roster = snap.get('roster')
        if not isinstance(roster, dict) or not isinstance(roster.get('agents'), list):
            return 'quota gate: roster unreadable, not starting'
        import decide as dmod, model_matrix, quest_runner
        blocked = check(dmod, quest_runner, roster, quest_runner._crew(card, cfg))
        return (model_matrix.connect_first(roster) or 'quota gate: ' + '; '.join(blocked)) if blocked else None
    except Exception as e:
        return f'quota gate error, not starting: {type(e).__name__}: {e}'


def fallback(task, cfg, v, qr, ok, win_ok=None):
    """No reading, or below the floor: the first vendor of the ladder that can build, may see the data, has a model and passes ok, or None.
    Shared by scheduler.quota_gate and the rules quota_gate / model_quota below. Main windows come first: no candidate, no file read.
    Matrix: a cell that is off or missing is not used; a resolved model wins over the strongest. Catalogue has no model for the role: skipped."""
    alts = [alt for alt in qr._ladder(cfg)['vendors'] if alt != v and (win_ok is None or win_ok(alt))]
    if not alts:
        return None
    import goals
    gid = goals.goal_of(task)
    cells = _matrix_row(task.get('grade') or 'simple')
    for alt in alts:
        ranked = qr._can_work(alt) and (not gid or goals.vendor_allowed(gid, alt)[0]) and qr._ranked(alt, cfg)
        if not ranked:
            continue
        model = ranked[0][1]
        if cells is not None:
            c = cells.get(alt) or {}
            if c.get('value') is None:          # that cell is off, or the matrix does not have this vendor
                continue
            if c.get('resolved_model'):
                model = c['resolved_model']
            elif 'has no model for role' in (c.get('reason') or ''):
                continue                         # catalogue readable, no model for this role: do not take the strongest instead
        if picked := _stand_in_model(ok, alt, model):
            return picked


def _matrix_row(grade):
    """The row of the model matrix for grade, {vendor: cell}. model-matrix.off, not readable or no such grade: None (order of the catalogue)."""
    import decide
    if os.path.exists(decide.MATRIX_OFF):
        return None
    try:
        import model_matrix
        return model_matrix.matrix().get(grade) or None
    except Exception:
        return None


def _stand_in_model(ok, alt, model):
    """ok is True, or a (crew, why) of model_quota with an empty why -> (vendor, model).
    Takes the weaker model if that is the one with quota: the start fixes the crew, and a model without quota would be refused every tick."""
    got = ok(alt, model)
    if got is True:
        return alt, model
    if not isinstance(got, tuple) or len(got) < 2 or not isinstance(got[0], (tuple, list)) or len(got[0]) < 2:
        return None
    crew, why = got[0], got[1]
    if why or crew[0] != alt:
        return None
    return crew[0], crew[1]


def _ever_read(vendor):
    """Is there any reading of this vendor in quota-history.jsonl? No file = no. A file that cannot be read raises, and the gate then blocks."""
    try:
        with open(os.path.join(paths.STATE, 'quota-history.jsonl')) as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get('agent') == vendor:
                    return True
    except FileNotFoundError:
        pass
    return False


ONE_CARD = 'one card at a time until the first quota reading'


def waits_first(blocked):
    """Blocked only by "one card at a time until the first reading": wait, do not take another vendor."""
    return any(ONE_CARD in why for why in blocked)


def _working(ids, steps):
    """The cards that really run. Blocked, merged and waiting ones do not count: a card would be held by the fix or the child card it waits for.
    steps = {id: slot_step}; a card without a step (just started, or only in dispatch) counts."""
    import scheduler
    from rules import resume
    rest = {'deploy', 'done', *scheduler.FINAL_STEPS, *scheduler.KIND_WAITS}
    return [i for i in ids if steps.get(i) not in rest and not resume.idle(steps.get(i))]


def active_quests(qr):
    """Ids of the running cards for scheduler.quota_gate, from the same sources as snap['running']."""
    import scheduler
    by_id, runs = {q['id']: q for q in scheduler.load_quests()}, qr.active()
    ids = {*runs, *(i for i, q in by_id.items() if q['state'] == 'running'), *(r['id'] for r in scheduler.dispatch_running(by_id))}
    return _working(ids, {r: scheduler.slot_step(qr.load(r)) for r in runs})


def _snap_running(snap):
    """Ids of the running cards for the rules. A card that has just ended is still in snap['running'], but has no step: it does not count."""
    steps = snap.get('steps') or {}
    known = {q['id'] for q in snap['quests']} | set(steps) if 'quests' in snap else None
    ids = [r['id'] for r in snap.get('running') or []]
    return _working([i for i in ids if known is None or i in known or i.startswith('dispatch:')], steps)


def first_reading(blocked, roster, vendor, qid, running):
    """Public edition, vendor ready but never read (no window in the roster, none in the history): [] when no other card runs, so the first card
    can start and bring the first reading; otherwise wait. In all other cases blocked is returned as it came. running() gives the ids of the
    running cards. Used by scheduler.quota_gate too."""
    x = next((a for a in roster['agents'] if isinstance(a, dict) and a.get('agent') == vendor), None)
    q = (x or {}).get('quota') or {}
    if not blocked or not x or not x.get('ready') or not isinstance(q, dict) or q.get('windows'):
        return blocked
    if paths.EDITION != 'public' or _ever_read(vendor):
        return blocked
    others = sorted(set(running()) - {qid})
    return [f'{vendor} quota is unreadable so far: {ONE_CARD} ({others[0]} is running)'] if others else []


def not_connected(roster, vendor):
    """[reason] when the vendor is not installed or not signed in; [] when it is, or when we do not know. Also used by scheduler.quota_gate."""
    import model_matrix
    why = model_matrix.connections(roster)[1].get(vendor)
    return [f'{vendor} is {why}'] if why else []


def quota_windows(dmod, roster, v, card, cfg, now, running):
    """(reasons that block, windows whose reading is too old), for the real start and for the rule engine."""
    if gone := not_connected(roster, v):
        return gone, []
    res = [dmod.gate(v, w, card.get('grade') or 'dev', now=now, cfg=cfg, roster=roster) for w in ('5h', 'week')]
    blocked = first_reading([r['reason'] for r in res if not r['ok']], roster, v, card.get('id'), running)
    return blocked, [r['window'] for r in res if dmod.STALE_MARK in r['reason']]


def _windows(dmod, roster, v, card, cfg, snap):
    blocked, _ = quota_windows(dmod, roster, v, card, cfg, snap['now'], lambda: _snap_running(snap))
    return blocked


def _fell_back(dmod, qr, roster, crew, card, cfg, snap):
    """True when the main window blocks, but the next vendor of the ladder can take the card (its main and model windows have room)."""
    return bool(card.get('id')) and fallback(
        card, cfg, crew[0], qr, lambda a, m: qr.model_quota(card, cfg, (a, m), snap['now'], roster),
        win_ok=lambda a: not _windows(dmod, roster, a, card, cfg, snap)) is not None


def quota_gate(snap, card, cfg, p):                     # A27
    def check(dmod, qr, roster, crew):
        blocked = _windows(dmod, roster, crew[0], card, cfg, snap)
        return [] if blocked and not waits_first(blocked) and _fell_back(dmod, qr, roster, crew, card, cfg, snap) else blocked
    why = _quota(snap, card, cfg, check)
    return ('quota_gate', why) if why else None


def model_quota(snap, card, cfg, p):                    # runs only when quota_gate passed; for a stand-in, that was checked there
    def check(dmod, qr, roster, crew):
        if _windows(dmod, roster, crew[0], card, cfg, snap):
            return []
        return [why for why in [qr.model_quota(card, cfg, crew, snap['now'], roster)[1]] if why]
    why = _quota(snap, card, cfg, check)
    return ('model_quota', why) if why else None


# In the order of decide, _gate, live_gate, quota_gate: (id, function, layer, number in the old list of gates)
START_RULES = (
    ('quota_data', quota_data, 'core', 'A3'),
    ('trading_window', trading_window, 'environment', 'A9'),
    ('chain', chain, 'default', 'A11'),
    ('drain', drain, 'default', 'A12'),
    ('slots', slots, 'default', 'A13'),
    ('after', after, 'default', 'A14'),
    ('excl', excl, 'default', 'A15'),
    ('overlap', overlap, 'default', 'A16'),
    ('quota_ok', quota_ok, 'default', 'A17'),
    ('pressure_unknown', pressure_unknown, 'default', 'A18'),
    ('cpu', cpu, 'default', 'A18'),
    ('memory', memory, 'default', 'A18'),
    ('p3', p3, 'default', 'A19'),
    ('dispatch_running', dispatch_running, 'core', 'A20'),
    ('goal_off', goal_off, 'core', 'goals'),           # same place as in scheduler.live_gate
    ('children', children, 'default', 'A21'),
    ('live_grade', live_grade, 'default', 'A22'),
    ('live_priority', live_priority, 'default', 'A22'),
    ('contract', contract, 'core', 'A23'),
    ('post_merge', post_merge, 'core', 'A24'),
    ('brief', brief, 'default', 'A25'),
    ('live_wip', live_wip, 'default', 'A26'),
    ('quota_gate', quota_gate, 'default', 'A27'),
    ('model_quota', model_quota, 'default', 'A28'),
)
START_ORDER = tuple(r[0] for r in START_RULES)
DECIDE_ORDER = START_ORDER[:START_ORDER.index('dispatch_running')]          # the part of decide / _gate
LIVE_ORDER = START_ORDER[len(DECIDE_ORDER):START_ORDER.index('quota_gate')]  # the part of live_gate
QUOTA_ORDER = START_ORDER[START_ORDER.index('quota_gate'):]
CORE_START = tuple(r[0] for r in START_RULES if r[2] == 'core')


def start_rules(specs=None):
    """The start rules, always in START_ORDER. specs = layers.load()['specs']: params and switches of all layers. Core rules stay on.
    Without specs everything is on and has no params, so the quiet hours abstain."""
    by_id = {s['id']: s for s in specs or []}
    out = []
    for rid, fn, _layer, _inv in START_RULES:
        s = by_id.get(rid, {})
        if s.get('enabled', True) is False and rid not in CORE_START:
            continue
        out.append(Rule(rid, fn, s.get('params', {})))
    return out

