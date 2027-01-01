"""Publish the owner's read-only QUEST board after the scheduler tick."""
import hashlib
import json
import re
from pathlib import Path

import pipelines
from owner_wait import pending_step
from quest_events import _write_atomic
from scheduler import DROPPED_STATES, QUOTA_STALE_S, drain_text, live_occupants, slot_step

LANES = ('queued', 'running', 'review', 'deploy', 'live', 'parked', 'dropped')
DROPPED_MAX = 30
WORK_STEPS = pipelines.steps_using('before:merge')    # "in progress" = steps before the merge that hold a slot, from the pipeline
DEPLOY_STEPS = ('merge', 'verify', 'deploy')
MODEL_STEPS = pipelines.steps_using('model')          # steps that need a model slot, also a final by review (one by command is final-cmd)
OWNER = 'arthur'
OWNER_PAUSES = ('paused by the owner', 'paused by arthur', 'paused on board', 'paused on the board')
# Park reason → card face, first match wins. Same patterns as rescue.py (NEVER / QUOTA / TESTS), which this module may not import.
PARK_SHORT = (('waiting for your confirmation', ('awaiting_confirmation',)),
              ('tests failed after merge', ('tests on main after merge',)),
              ('paused by you', (*OWNER_PAUSES, 'paused in backlog')),
              ('waiting for quota', ('waiting for quota', 'no quota to dispatch', 'quota exhausted')),
              ('scope check failed', ('scope check', 'locked area', 'forbidden', 'relaxed-zone')),
              ('review rejected twice', ('second review', 'review still failing')),
              ('rolled back after merge', ('rollback', 'rolled back', 'merge undone', 'post-merge', 'live checks failed')),
              ('merge failed', ('merge failed',)), ('tests failed', ('test still failing', 'tests failed')))
RUN_EVENTS = {'launch', 'retry', 'built', 'scope-ok', 'tests-ok', 'accepted', 'merged', 'verified',
              'deploy-busy', 'owner-wait', 'owner-answered', 'park', 'done'}
SITE_CHECKS = {'site', 'pages', 'js', 'built', 'frontend'}
FLEET_COLORS = ('amber', 'violet', 'mint', 'rose')
TT_DETAIL = 'waiting for the host to be quiet'     # detail text while a timed-out suite waits for less load
# Rescue's own constants (rescue.py; this module may not import it, tests/test_parked_label.py keeps them equal).
RESCUE_LIMIT = 2                                        # rescue.MAX_PER_CARD
RESCUABLE = ('test', 'transient', 'merge', 'quota')     # kinds rescue.evaluate() may resume
CHAIN_PAUSE = re.compile(r'^chain predecessor (\S+) (?:parked$|was rolled back after landing)')   # rescue.CHAIN_RE
OWNER_CATEGORIES = {'money', 'access', 'delete_data', 'risk', 'data_export', 'account', 'trading', 'protected'}
VISUAL_WAIT = 'an unconfirmed visual change is on main'   # quest_runner.VISUAL_WAIT (steps/post_confirm.py), the deploy step's wait reason


def _read(path):
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def _runs(root):
    runs = {}
    for state, path in (('live', root / 'done'), ('parked', root / 'parked'), ('running', root)):
        for file in sorted(path.glob('*.json')):
            row = _read(file)
            if row.get('id') == file.stem:
                runs[file.stem] = ('parked' if row.get('needs_owner') else state, row)
    return runs


def _owner_decision(task, deferrals, now):
    need = task.get('needs_arthur')
    defer = deferrals.get(f'task-{task["id"]}') or {}
    return (task.get('status') not in ('done', 'review') and task.get('state') not in
            ('live', 'closed', 'cancelled', 'expired', 'awaiting_confirmation')
            and isinstance(need, dict) and need.get('category') in OWNER_CATEGORIES
            and bool((need.get('because') or '').strip())
            and (not defer or (defer.get('until') is not None and defer['until'] <= now)))


def _owner_wait(task, run=None):
    """Reason code when a parked card waits on the owner, else None: 'owner-paused' (he paused it, by hand or on the
    board), 'owner-hold' (paused_reason / blocked_on object whose owner is him), 'owner-decision' (needs_arthur)."""
    if run and run.get('needs_owner'):
        return run.get('reason_code')
    paused = task.get('paused_reason')
    if isinstance(paused, str) and any(p in paused.casefold() for p in OWNER_PAUSES):
        return 'owner-paused'
    if any(isinstance(h, dict) and str(h.get('owner') or '').casefold() == OWNER
           for h in (paused, task.get('blocked_on'))):
        return 'owner-hold'
    need = task.get('needs_arthur')
    if need and (not isinstance(need, dict) or need.get('category')):
        return 'owner-decision'
    return None


def parked_holders(ids, tasks, runs, rescue_state, now, rescue_off=False):
    """Who moves each parked card next ({id: {'who': 'owner'|'auto'|'avalon', 'reason', 'used', 'limit', 'title'}}), read
    from the scheduler's own recorded decisions (rescue.json skips / breaker, chain pauses, run history), not recomputed.
    owner = waits on him (_owner_wait code); auto = rescue or chain-unpause will still pick it up; avalon = nothing
    automatic will, so avalon's hourly check lists it. Chain followers and parents follow the card they wait on."""
    rst, memo = rescue_state if isinstance(rescue_state, dict) else {}, {}
    circuit = rescue_off or (rst.get('paused_until') or 0) > now

    def parked_run(qid):
        state, run = runs.get(qid) or (None, {})
        return run if state == 'parked' and isinstance(run, dict) else {}

    def one(qid, seen=frozenset()):
        if qid not in memo:
            memo[qid] = {'who': 'avalon', 'reason': 'chain_loop'} if qid in seen else decide(qid, seen | {qid})
        return memo[qid]

    def decide(qid, seen):
        task, run = tasks.get(qid) or {}, parked_run(qid)
        history = [e for e in run.get('history') or [] if isinstance(e, dict)]
        used = sum(e.get('event') == 'rescue' for e in history)
        title = str(task.get('title') or qid)[:120]

        def out(who, reason):
            return {'who': who, 'reason': reason, 'used': used, 'limit': RESCUE_LIMIT, 'title': title}
        if wait := _owner_wait(task, run):
            return out('owner', wait)
        park = next((e for e in reversed(history) if e.get('event') == 'park'), {})
        detail = re.sub(r'^parked at round \d+:\s*', '', str(park.get('detail') or '')).strip()
        kids = [k for k in run.get('children') or [] if isinstance(k, str)]
        if m := CHAIN_PAUSE.match(str(task.get('paused_reason') or '')):      # rescue.chain_unpause: once it has merged
            pred, pstate = m[1], (runs.get(m[1]) or (None,))[0]
            if (tasks.get(pred) or {}).get('closed_as') == 'cancelled' or pred not in tasks and pstate not in ('live', 'running'):
                return out('avalon', 'predecessor_closed')                    # it will never merge
            stuck = pstate == 'parked' and one(pred, seen)['who'] == 'avalon'   # owner's cards: he moves them
            return out('avalon', 'predecessor_stuck') if stuck else out('auto', 'chain')
        if detail.startswith('child ') and 'chain predecessor' in detail:   # back to children once no child is paused
            paused = [k for k in kids if (tasks.get(k) or {}).get('status') == 'paused']
            return out('avalon', 'child_stuck') if any(one(k, seen)['who'] == 'avalon' for k in paused) else out('auto', 'chain')
        if not run:
            return out('avalon', 'not_rescuable')     # no parked run: rescue never looks at it
        if circuit:
            return out('avalon', 'circuit_open')
        if kids or detail.startswith('child '):       # before the rescue-skip: a skip on the mothership must not hide a child it can still follow
            alive = any(parked_run(k) and one(k, seen)['who'] == 'auto' for k in kids)
            return out('auto', 'child') if alive else out('avalon', 'child_stuck')
        stamp, _, kind = str((rst.get('skipped') or {}).get(qid) or '').partition(':')
        if stamp and stamp == str(park.get('ts') or 0):        # rescue logged a final rescue-skip for this very park
            return out('avalon', 'not_rescuable' if kind not in RESCUABLE else 'cap_reached' if used >= RESCUE_LIMIT else 'same_reason')
        return out('auto', 'retry')
    return {qid: one(qid) for qid in ids}


def _stage(quest, record, running, action):
    qid = quest['id']
    state, run = record or (quest.get('state'), {})
    if state == 'parked' and run.get('needs_owner'):
        running.pop(qid, None)
        return state, run
    if action in ('park', 'close') and qid not in running:
        state = 'parked' if action == 'park' else 'live'
    if qid in running:
        return 'running', run if state == 'running' else {}
    if quest.get('paused') and quest.get('status') == 'todo':
        return 'parked', {}  # paused flag wins over a stale archived run (scheduler never starts it)
    if state == 'parked' and quest.get('status') == 'done':
        return 'closed', {}  # Manual completion supersedes a previously parked run.
    # A retry or owner requeue overrides an old archived run.
    if quest.get('state') in ('draft', 'queued') and record and action not in ('park', 'close'):
        return quest['state'], {}
    if state == 'live' and record and not any(e.get('step') == 'deploy' for e in run.get('history', [])):
        state = 'closed'
    if state == 'ready':
        state = 'awaiting_confirmation'
    return state or 'draft', run


def _owner_rows(task):
    """Older cards keep the owner's `Looks right` only as confirmed_at: shown as its own confirm row, at the real time
    (newer cards already carry that row in stages, written when he pressed it)."""
    at = task.get('confirmed_at')
    if (not isinstance(at, (int, float)) or isinstance(at, bool)
            or any(s.get('actor') in ('owner', 'Arthur') and s.get('outcome') == 'ok' for s in task.get('stages') or [] if isinstance(s, dict))):
        return []
    return [{'step': 'confirm', 'round': None, 'actor': 'owner', 'started': int(at), 'ended': int(at), 'seconds': 0,
             'outcome': 'ok', 'summary': 'confirmed by the owner'}]


def _stage_row(row):
    """One finished step for the Timeline. A rejected review gets `blockers`: the reviewer's plain-language reason lines,
    else its BLOCKER lines; paths and commands are cut out either way (the raw summary stays behind Log)."""
    out = {k: v for k, v in row.items() if k != 'log'}
    if row.get('step') == 'review' and row.get('outcome') == 'reject' and not row.get('blockers'):
        text = re.sub(r' \| (?=BLOCKER|FOLLOWUP|白話原因)', '\n', str(row.get('summary') or ''))   # findings of one kind share a line
        found = re.findall(r'^白話原因\s*[:：]\s*(.+)$', text, re.M) or re.findall(r'^BLOCKER\s*[:：]\s*(.+)$', text, re.M)
        clean = [re.sub(r'\s{2,}', ' ', re.sub(r'`[^`\n]*[/\s][^`\n]*`|[\w.~-]*/[\w.~/-]+(?::[\d–-]+)?', '…', b)).strip()
                 for b in found]
        out['blockers'] = [b for b in clean if b.strip('… ')]
    return out


def _lights(task, state, step, history):
    """Stage lights from pipelines.slot_state: {slots, index, state}, or {progress, state} for a 'progress' pipeline.
    history = the steps the run went through (event rows' step, repeats collapsed); a mother card gets plan/children/final/done."""
    kind = pipelines.kind_of(task) if pipelines.kind_of(task) in pipelines.PIPELINES else 'change'
    p = pipelines.PIPELINES[kind]
    seen = [e.get('step') for e in history if isinstance(e, dict) and e.get('step') in p['steps']]
    seen = [s for i, s in enumerate(seen) if not i or seen[i - 1] != s]
    now = ('parked' if state == 'parked' or state in DROPPED_STATES
           else 'done' if state in ('live', 'closed', 'merged', 'awaiting_confirmation') and step in (None, 'done') else step)
    labels, at, light = pipelines.slot_state(kind, now if now in p['steps'] else p['start'], seen)
    return {'progress': at, 'state': light} if labels is None else {'slots': labels, 'index': at, 'state': light}


def _card(task, quest, state, run, needs_owner):
    owner_step = state in ('running', 'review') and run.get('owner_step') == 'owner'
    asked = owner_step and pending_step(run, 'running') == 'owner'
    step = 'owner' if owner_step else run.get('step') or task.get('step')
    stored = task.get('run') or {}
    history = run.get('history') or []
    actor_event = {'build': 'launch', 'read': 'launch', 'review': 'tests-ok'}.get(step) if state == 'running' else None
    actor = next((e.get('detail', '').partition(' ')[0] for e in reversed(history)
                  if actor_event and e.get('event') == actor_event), None)
    event = next((e for e in reversed(history) if e.get('event') in RUN_EVENTS), {})
    files = run.get('files')
    stages = (list(run.get('stages_before') or []) + list(run.get('stages') or []) if state == 'running'
              else list(task.get('stages') or run.get('stages') or [])) + _owner_rows(task)
    files_changed = len(files) if isinstance(files, list) else stored.get('files_changed')
    card = {'id': quest['id'], 'title': task.get('title') or quest['id'], 'priority': quest['priority'],
            'grade': quest['grade'], 'state': state, 'step': step, 'chain': quest.get('chain'),
            'after': quest['after'], 'excl': quest['excl'],
            'needs_owner': needs_owner or asked, 'failed': bool(run and state == 'parked' and not run.get('needs_owner')),
            'sealed': bool((task.get('contract') or {}).get('sealed_at')),
            'stages': [_stage_row(s) for s in stages or [] if isinstance(s, dict)],
            'run': {'round': run.get('round', stored.get('round')), 'started': run.get('started', stored.get('started')),
                    'step_started': run.get('step_started'), 'agent': actor or stored.get('agent'),
                    'files_changed': files_changed, 'lines_changed': stored.get('lines_changed'),
                    'outside_scope': stored.get('outside_scope'),
                    'event': event.get('event'), 'event_at': event.get('ts'),
                    'ended': event.get('ts') if event.get('event') in ('owner-wait', 'park', 'done') else None},
            'lights': _lights(task, state, 'review' if owner_step else step, history)}
    if asked and isinstance(q := run.get('owner_question'), dict):
        card['owner_question'] = {'why': str(q.get('why') or ''), 'blockers': [str(b) for b in q.get('blockers') or []][:10],
                                  'since': run.get('owner_since')}
    if isinstance(task.get('report'), str):         # a delivered report quest: the report's path in its project
        card['report'] = task['report']
    if isinstance(task.get('followup_of'), str):    # a review follow-up card: drawn small, under the card it came from
        card['followup_of'] = task['followup_of']
    if run.get('crew_override'):  # Owner-named model differs from the rules matrix (data only; no UI change)
        card['crew_override'] = run['crew_override']
    env = run.get('env') or task.get('env')
    if env:  # Only env cards carry these; other cards are unchanged.
        progress = next((e.get('ts') for e in reversed(history) if e.get('event') == 'remote-progress'), None)
        card.update(env=env, remote={'seq': run.get('seq'), 'lease_until': run.get('lease_until'),
                                     'engine': run.get('engine'), 'last_report_at': progress})
    if step == 'test' and (label := {'ci': 'test · CI', 'local': 'test · local'}.get(run.get('test_runner'))):
        card['reason'] = f'{label} ({run["runner_note"]})' if run.get('runner_note') else label   # note = why not on GitHub (steps/test.py)
        # the step id stays test; the reason of a host timeout replaces this line later
    if step == 'final' and state in ('running', 'review'):
        card['reason'] = 'Running the final check'
    if state == 'running' and (note := __import__('test_sandbox').running_note(run)):      # quest.html finds it at the end of the reason
        card['reason'] = ' · '.join(x for x in (card.get('reason'), note) if x)
    return card


def _latest_cause(history):
    """Latest retry / park / quota-wait cause from the run history: {category, summary, ts}, or None.
    Older events without a stored cause are classified with the same function the scheduler uses."""
    import quest_runner
    ev = next((e for e in reversed(history) if isinstance(e, dict) and e.get('event') in quest_runner.CAUSED_EVENTS), None)
    if not ev:
        return None
    category, summary = quest_runner.failure_cause(ev.get('detail'))
    return {'category': ev.get('cause') if ev.get('cause') in quest_runner.CAUSES else category,
            'summary': summary, 'ts': ev.get('ts')}


def _causes(sidecar, cards, tasks, runs, actions, now):
    """Each board card's latest cause. Newest wins among: the run history, the previous sidecar (keeps causes that
    only lived in an earlier tick's actions), this tick's actions; a paused card with nothing else uses paused_reason."""
    import quest_runner
    previous = _read(sidecar).get('cards') or {}
    out = {}
    for cid in cards:
        run = (runs.get(cid) or (None, {}))[1]
        if run.get('needs_owner'):
            continue
        hold = quest_runner.tt_pending(run)      # until the rerun, only test_timeout counts as the reason
        found = [c for c in (_latest_cause(run.get('history') or []), previous.get(cid))
                 if isinstance(c, dict) and c.get('category') in quest_runner.CAUSES and not (hold and c['category'] != 'test_timeout')]
        found += [{'category': a['cause'], 'summary': a.get('summary'), 'ts': now} for a in actions
                  if a.get('id') == cid and a.get('cause') in quest_runner.CAUSES and not (hold and a['cause'] != 'test_timeout')]
        paused = (tasks.get(cid) or {}).get('paused_reason')
        if not found and isinstance(paused, str) and paused.strip():
            category, summary = quest_runner.failure_cause(paused)
            found = [{'category': category, 'summary': summary, 'ts': None}]
        if found:
            out[cid] = max(reversed(found), key=lambda c: c.get('ts') or 0)   # on a tie the later source (this tick) wins
    return out


def _park_reason(task, run, fallback):
    """Why a card was parked: the Backlog paused_reason (always the latest write, e.g. a pause after a requeue),
    else the last park event's detail; one scrubbed line."""
    import quest_detail
    event = 'owner-wait' if run.get('needs_owner') else 'park'
    park = next((e for e in reversed(run.get('history') or []) if e.get('event') == event), None)
    paused = task.get('paused_reason')
    for raw in (paused.get('text') if isinstance(paused, dict) else paused, (park or {}).get('detail')):
        line = quest_detail._line(raw, 400) if isinstance(raw, str) else None
        line = re.sub(r'^parked at round \d+: ', '', line or '')
        if line:
            return line[:120]
    return fallback


def _reason_short(reason):
    """English short line for a parked card, from PARK_SHORT; an unknown reason keeps its first sentence."""
    low = reason.lower()
    for short, pats in PARK_SHORT:
        if any(p in low for p in pats):
            return short + (' · rolled back' if short == 'tests failed after merge' and 'revert failed' not in low else '')
    return re.split(r'(?<=[。;!?])|(?<=[.;!?])\s|\n', reason, maxsplit=1)[0][:60]


def _confirm(previous, sample, problem):
    """Advance only for distinct observations from the health check or quota reader."""
    if not sample or sample <= previous.get('sample', 0):
        return previous
    old_problem = previous.get('candidate')
    streak = previous.get('streak', 0) + 1 if problem == old_problem else 1
    old_incident = previous.get('incident')
    incident = problem if streak >= 2 else old_incident
    since = (previous.get('since') or sample) if incident == old_incident else sample
    return {'sample': sample, 'candidate': problem, 'streak': streak,
            'incident': incident, 'since': since if incident else None}


def _unavailable(agent, roster_at):
    if agent.get('logged_in') is False:
        return True
    quota = agent.get('quota') or {}
    return any(w.get('name') in ('week', '5h') and (w.get('used_pct') or 0) >= 100
               and 0 <= roster_at - (w.get('checked_at') or quota.get('checked_at') or roster_at) <= QUOTA_STALE_S
               for w in quota.get('windows') or [])


def _sky(path, lanes, tasks, now, previous, needs_owner):
    checks = _read(path / 'checks.json')
    incidents = _read(path / 'incidents.json').get('items', {})
    roster = _read(path / 'roster.json')
    site_at, quota_at = checks.get('ts') or 0, roster.get('checked_at') or 0
    site_results = {c['key']: c['ok'] for c in checks.get('checks', [])
                    if c.get('key') in SITE_CHECKS and isinstance(c.get('ok'), bool)}
    site_fresh = bool(site_results) and 0 < site_at and 0 <= now - site_at <= 7200
    quota_fresh = 0 < quota_at and 0 <= now - quota_at <= QUOTA_STALE_S
    terminal = [i for i in incidents.values() if site_results.get(i.get('check_key')) is False
                and (i.get('status') == 'handed_to_arthur'
                     or i.get('status') == 'open' and i.get('attempts', 0) >= 2)]
    problem = min((i['id'] for i in terminal), default=None)
    vendors = [a for a in roster.get('agents', []) if a.get('installed') and 'work' in (a.get('modes') or [])]
    exhausted = bool(vendors) and all(_unavailable(a, quota_at) for a in vendors)
    urgent = any(c['priority'] in ('P0', 'P1') for c in lanes['queued'])
    prev = previous.get('health', {})
    health = {'site': _confirm(prev.get('site', {}), site_at if site_fresh else None, problem),
              'quota': _confirm(prev.get('quota', {}), quota_at if quota_fresh else None,
                                'no-agent-available' if exhausted and urgent else None)}
    incident = health['site'].get('incident') if site_fresh else None
    if not incident and quota_fresh and health['quota'].get('incident'):
        incident = f'no-agent-available-{int(health["quota"].get("since") or quota_at)}'

    work = lanes['running'] + lanes['review']
    repair = any((tasks.get(c['id']) or {}).get('source') == 'heal' for c in work + lanes['deploy'])
    return {'working': sum(c['step'] in WORK_STEPS for c in work),
            'needs_owner': sum(needs_owner.values()), 'repairing': repair,
            'broken': bool(incident), 'incident_id': incident, 'health': health}


def _kids(mid, tasks):
    kids = [k for k in tasks[mid].get('children') or [] if isinstance(k, str)]
    return kids + [k for k, t in tasks.items() if t.get('parent') == mid and k not in kids]


def _docked(task, card, tasks):
    """An open mother card stays in QUEUE (no slot) while a child is open or it waits on children; its final check takes a slot."""
    return bool(task.get('children')) and task.get('status') != 'done' and card['step'] != 'final' and (
        card['step'] == 'children' or any((tasks.get(k) or {}).get('status') != 'done' for k in _kids(card['id'], tasks)))


def _colors(tasks, previous):
    """Open mothers keep last snapshot's colour; new ones start from an id hash and take the next free colour in id order."""
    mothers = sorted(k for k, t in tasks.items() if isinstance(t.get('children'), list) and t['children'])
    start = {m: FLEET_COLORS[int(hashlib.sha1(m.encode()).hexdigest()[:8], 16) % 4] for m in mothers}
    out, used = {}, set()
    opened = [m for m in mothers if tasks[m].get('status') != 'done']
    for m in opened:
        if previous.get(m) in FLEET_COLORS and previous[m] not in used:
            out[m] = previous[m]
            used.add(out[m])
    for m in opened:
        if m not in out:
            i = FLEET_COLORS.index(start[m])
            out[m] = next((c for c in FLEET_COLORS[i:] + FLEET_COLORS[:i] if c not in used), start[m])
            used.add(out[m])
    return {m: out.get(m) or (previous.get(m) if previous.get(m) in FLEET_COLORS else start[m]) for m in mothers}


def _fleet(card, tasks, cards, run, color):
    mid = card['id']
    kids = _kids(mid, tasks)
    after = {k: [a for a in (tasks.get(k) or {}).get('after') or [] if a in kids] for k in kids}
    waves = {}

    def wave(k, seen=()):
        if k not in waves:
            waves[k] = max((wave(a, seen + (k,)) for a in after[k] if a not in seen), default=-1) + 1
        return waves[k]
    rows = []
    for k in kids:
        t, c = tasks.get(k) or {}, cards.get(k)
        rows.append({'id': k, 'title': t.get('title') or k,
                     'state': c['state'] if c else ('done' if t.get('status') == 'done' else None),
                     'step': c['step'] if c else t.get('step'), 'after': list(t.get('after') or []),
                     'wave': wave(k), 'fix': bool(t.get('fix_of'))})
    finals = [e.get('event') for e in run.get('history') or [] if str(e.get('event') or '').startswith('final')]
    final = ('running' if card['step'] == 'final' else 'passed' if tasks[mid].get('status') == 'done'
             else 'failed' if finals and finals[-1] == 'final-fail' else 'waiting')
    return {'color': color, 'total': len(rows), 'done': sum((tasks.get(k) or {}).get('status') == 'done' for k in kids),
            'final': final, 'children': rows}


def _slot_title(qid, tasks):
    """Words for a slot occupant: a card's own title; dispatch:<kind>:<card> work without a card is named by its kind."""
    title = (tasks.get(qid) or {}).get('title')
    if title:
        return title
    parts = qid.split(':', 2) if isinstance(qid, str) else []
    if len(parts) == 3 and parts[0] == 'dispatch' and parts[1] == 'recheck':
        return f"Cross-vendor recheck · {(tasks.get(parts[2]) or {}).get('title') or parts[2]}"
    return f'Other scheduler work · {qid}' if isinstance(qid, str) and qid.startswith('dispatch:') else 'Other scheduler work'


SYSTEM_WORK = {'rule-proposal': 'Rule proposal review', 'chore': 'Chore'}     # dispatch:<kind>:<ref> kinds with their own words


def _slot_work(ids, tasks, recheck):
    """A slot held by work without a card: kind recheck (original card, its merge, the reviewer vendor, start time) or system
    (label in words; card only when the id names a real card, otherwise ref). A bare dispatch:<job id> is a background job."""
    qid = ids[0] if len(ids) == 1 and isinstance(ids[0], str) else ''
    parts = qid.split(':', 2)
    if not qid.startswith('dispatch:') or qid in tasks:
        return {}
    if len(parts) == 3 and parts[1] == 'recheck':
        run = recheck if recheck.get('id') == parts[2] else {}
        return {'kind': 'recheck', 'card': parts[2], 'card_title': (tasks.get(parts[2]) or {}).get('title') or run.get('title') or None,
                'merge': run.get('merge_sha'), 'vendor': run.get('vendor'), 'started': run.get('step_started')}
    if len(parts) < 3:
        return {'kind': 'system', 'label': 'Background job', 'card': None, 'ref': None}
    ref = parts[2] if parts[2] not in tasks else None
    return {'kind': 'system', 'label': SYSTEM_WORK.get(parts[1]) or parts[1].replace('-', ' ').replace('_', ' ').capitalize(),
            'card': parts[2] if parts[2] in tasks else None, 'ref': ref}


def _recheck_over(qid, queue):
    """dispatch:recheck:<id> whose run the recheck queue no longer holds: it ended earlier in this tick (ACCEPT/REJECT), so the
    slot is free now, not on the next tick. Without a queue file nothing is known and the occupant stays."""
    run = queue.get('running') if isinstance(queue, dict) else None
    return (queue is not None and isinstance(qid, str) and qid.startswith('dispatch:recheck:')
            and (run if isinstance(run, dict) else {}).get('id') != qid.split(':', 2)[2])


def _blocked_by(task, why, running, now):
    """A queued card's blocked_by {code, params, since} (docs/blocked-queue.md). scheduler.tick marks the Backlog file
    (rules/queued.py) but hands this board the tasks it read before, so this tick's reason (snap['verdicts']) is mapped
    the same way here; since stays when the code and params are unchanged. Without a verdict the Backlog mark is copied."""
    cur = task.get('blocked_by') if isinstance(task.get('blocked_by'), dict) else None
    if why is not None and task.get('status', 'todo') == 'todo':
        from rules import queued
        want = queued.queued_block(why, task, running)
        if not want:
            return None
        code, params = want[0], dict(want[1] or {})
        keep = cur and cur.get('code') == code and dict(cur.get('params') or {}) == params
        return {'code': code, 'params': params, 'since': cur.get('since') if keep else int(now)}
    if cur and isinstance(cur.get('code'), str):
        return {'code': cur['code'], 'params': dict(cur.get('params') or {}), 'since': cur.get('since')}
    return None


def _visual_holds(runs, actions, cards):
    """{deploy card id: id of the card whose unconfirmed visual change on main holds its deploy}. The deploy step's own
    wait this tick ('... (<id>)') wins; else the same rule as post_confirm._unconfirmed: another card of the same project
    waits in confirm (running, or parked awaiting confirmation) and this deploy has not started."""
    said = {a['id']: m[1] for a in actions if a.get('id') and a.get('action') == 'wait'
            and (m := re.match(re.escape(VISUAL_WAIT) + r' \((\S+)\)', str(a.get('reason') or '')))}
    from projects import DEFAULT
    waits = [(qid, run.get('project') or DEFAULT) for qid, (state, run) in runs.items() if pending_step(run, state) == 'confirm']
    out = {}
    for c in cards:
        state, run = runs.get(c['id']) or (None, {})
        if c.get('step') != 'deploy' or state != 'running':
            continue
        hold = said.get(c['id']) or (None if run.get('pid') else next(
            (w for w, proj in waits if w != c['id'] and proj == (run.get('project') or DEFAULT)), None))
        if hold:
            out[c['id']] = hold
    return out


def publish(state_dir, tasks, snap, cfg, actions, queue):
    """Combine the scheduler order, archived runs, and current health in one atomic snapshot."""
    path = Path(state_dir)
    target = path / 'quest-board.json'
    previous = _read(target)
    runs = _runs(path / 'quest-runs')
    latest = {a['id']: a['action'] for a in actions if a.get('id')}
    active = {r['id']: r.get('chain') for r in snap['running']
              if latest.get(r['id']) not in ('park', 'close')}
    active.update({qid: None for qid, (state, _) in runs.items() if state == 'running'})
    active.update({qid: None for qid, action in latest.items() if action == 'start'})
    lanes = {lane: [] for lane in LANES}
    pending, occupants, docked = {}, {}, set()
    now = snap['now']
    deferrals = _read(path / 'decision-deferrals.json')
    needs_owner = {qid: _owner_decision(task, deferrals, now) for qid, task in tasks.items()}
    owner_wait = {}   # parked card id → why it waits on the owner (reason code); published in the sidecar
    held = []         # parked card ids; parked_holders() says who moves each next (sidecar, read by checks.py)
    quests = []
    for original in snap['quests']:
        quest = dict(original)
        quests.append(quest)
        qid = quest['id']
        task = tasks.get(qid, {})
        closed = task.get('closed_as') if task.get('status') == 'done' else None
        if closed in DROPPED_STATES or quest.get('state') in ('expired', 'cancelled'):
            quest['state'] = state = closed if closed in DROPPED_STATES else quest['state']
            active.pop(qid, None)
            card = dict(_card(task, quest, state, {}, False), reason=task.get('closed_reason'),
                        closed_at=task.get('closed_at'))
            if task.get('closed_into'):
                card['closed_into'] = task['closed_into']
            lanes['dropped'].append(card)
            continue
        state, run = _stage(quest, runs.get(qid), active, latest.get(qid))
        quest['state'] = state
        if qid in active:
            active[qid] = quest.get('chain')
        card = _card(task, quest, state, run, needs_owner.get(qid, False))
        if state == 'parked':
            reason = _park_reason(task, run, 'Parked by the scheduler' if run else 'Paused in Backlog')
            wait = _owner_wait(task, run)
            if wait:
                owner_wait[qid] = wait
            held.append(qid)
            lanes['parked'].append(dict(card, reason=reason, reason_short=_reason_short(reason), needs_owner=bool(wait)))
        elif state not in ('queued', 'draft') and _docked(task, card, tasks):
            docked.add(qid)
            lanes['queued'].append(dict(card, reason='Waiting for its child cards'))
        elif state == 'queued':
            pending[qid] = card
            b = _blocked_by(task, (snap.get('verdicts') or {}).get(qid), snap.get('running') or [], now)
            if b:
                card['blocked_by'] = b
        elif state == 'draft':
            lanes['queued'].append(dict(card, reason='Waiting for a complete contract'))
        elif state in ('running', 'review'):
            lane = 'review' if state == 'review' or card['step'] in ('review', 'owner') else (
                'deploy' if card['step'] in DEPLOY_STEPS else 'running')
            lanes[lane].append(card)
        elif state in ('live', 'closed', 'awaiting_confirmation', 'merged'):
            lanes['live'].append(card)

    running = [{'id': qid, 'chain': chain} for qid, chain in active.items()]
    view = dict(snap, quests=quests, running=running)
    lanes['queued'][:0] = [dict(pending[qid], reason=reason) for qid, reason in queue(view, cfg, tasks)]
    for lane in ('live', 'parked'):
        lanes[lane].sort(key=lambda c: c['run']['ended'] or (tasks.get(c['id']) or {}).get('added') or 0, reverse=True)
    lanes['dropped'] = sorted(lanes['dropped'], key=lambda c: float(c['closed_at'] or 0), reverse=True)[:DROPPED_MAX]
    steps = {qid: slot_step(run) for qid, (state, run) in runs.items()
             if state == 'running' and qid in active and qid not in docked}
    jobs = {r['id'] for r in snap['running']}         # jobs of dispatch count too, by the same live_occupants as in the scheduler
    rq = _read(path / 'recheck-queue.json') if (path / 'recheck-queue.json').exists() else None
    holders = [r for r in running if r['id'] not in docked and (r['id'] not in steps or r['id'] in jobs) and not _recheck_over(r['id'], rq)]
    recheck = (rq or {}).get('running') if isinstance(rq, dict) else None
    for (kind, key), ids in live_occupants(holders, steps, tasks).items():
        occupants[(kind, key)] = dict({'chain': key if kind == 'chain' else None,
                                       'quests': [{'id': qid, 'title': _slot_title(qid, tasks)}
                                                  for qid in ids]}, **_slot_work(ids, tasks, recheck if isinstance(recheck, dict) else {}))
    cards = {c['id']: c for lane in lanes.values() for c in lane}
    colors = _colors(tasks, {c['id']: c['fleet']['color'] for lane in (previous.get('lanes') or {}).values()
                             for c in lane if isinstance(c, dict) and isinstance(c.get('fleet'), dict)})
    causes = _causes(path / 'quest-board-causes.json', cards, tasks, runs, actions, now)
    # Sidecar next to the board: the board schema is closed, so each card's latest cause, and for a parked card that
    # waits on the owner its reason code (owner-paused / owner-hold / owner-decision), and every parked card's holder
    # (who moves it next, docs/api/quest-board.md), are published here by id.
    # Each holder entry carries its title, so a reader never joins it with a board snapshot from another tick.
    held_by = parked_holders(held, tasks, runs, _read(path / 'rescue.json'), now, (path / 'rescue.off').exists())
    _write_atomic(path / 'quest-board-causes.json', {'updated_at': now, 'cards': causes, 'owner_wait': owner_wait,
                                                     'holder': held_by})
    for qid, hold in _visual_holds(runs, actions, lanes['deploy']).items():   # quest.html names and links the holding card
        cards[qid]['reason'] = f'{VISUAL_WAIT} ({hold})'
    for card in lanes['parked']:      # the same decision on the card face (quest.html: who moves it next)
        if card['id'] in held_by:
            card['holder'] = {k: held_by[card['id']][k] for k in ('who', 'reason', 'used', 'limit')}
    followups = {}
    for tid, t in tasks.items():
        if isinstance(t, dict) and isinstance(t.get('followup_of'), str):
            followups.setdefault(t['followup_of'], []).append({'id': tid, 'title': t.get('title') or tid,
                                                               'done': t.get('status') == 'done'})
    for card in cards.values():
        if card['id'] in followups:
            card['followups'] = followups[card['id']]
        parent = (tasks.get(card['id']) or {}).get('parent')
        card.update(parent=parent if isinstance(parent, str) else None, fleet_color=colors.get(parent))
        if card['id'] in colors:
            card['fleet'] = _fleet(card, tasks, cards, (runs.get(card['id']) or (None, {}))[1], colors[card['id']])
    import quest_runner
    waiters = sorted((run['cpu_wait'], qid) for qid, (state, run) in runs.items()
                     if state == 'running' and run.get('cpu_wait') is not None and qid in cards)
    for ahead, (since, qid) in enumerate(waiters):     # waiting for a test slot: first come, first served; ahead = cards in front
        cards[qid]['run'].update(waiting='cpu', wait_since=since, ahead=ahead)
    for qid, (state, run) in runs.items():    # suite timed out: say so on the card until the rerun starts, not "running"
        if state == 'running' and qid in cards and quest_runner.tt_pending(run):
            cards[qid].update(reason_short=quest_runner.TT_TEXT, reason=TT_DETAIL)
            cards[qid]['run'].update(waiting='host', wait_since=run.get('tt_wait') or run.get('cpu_wait'), ahead=None)
    limit = quest_runner.cpu_limit(cfg)
    unmerged, drain_at = snap['unmerged_count'], cfg.get('drain_at', 3)
    wip = cfg.get('wip_live', cfg.get('wip', 2))
    gate = [bool(runs[c['id']][1].get('pid')) for c in lanes['deploy'] if c['step'] == 'deploy' and c['id'] in runs]
    board = {'updated_at': now, 'lanes': lanes,
             'slots': {'capacity': wip, 'used': len(occupants), 'occupants': list(occupants.values()),
                       'model': {'used': sum((slot_step((runs.get(c['id']) or (0, {}))[1]) if c['step'] == 'final' else c['step']) in MODEL_STEPS
                                             for c in lanes['running'] + lanes['review']), 'limit': wip},     # a check by review uses a model slot
                       'cpu': {'used': quest_runner.cpu_used(limit), 'limit': limit, 'waiting': len(waiters)},
                       'deploy': {'busy': bool(snap.get('deploy_busy')) or any(gate), 'waiting': gate.count(False)}},
             'drain': {'active': unmerged >= drain_at, 'unmerged': unmerged, 'threshold': drain_at,
                       'reason': ('P2/P3 wait while branches are collected: ' if unmerged >= drain_at else '') + drain_text(snap)},
             'sky': _sky(path, lanes, tasks, now, previous.get('sky') or {}, needs_owner)}
    _write_atomic(target, board)
