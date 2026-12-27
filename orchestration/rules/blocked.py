"""Blocked cards: the reason codes, the events when a block begins and ends, and the seconds per reason. rules/queued.py marks queued cards every
tick. See docs/blocked-queue.md. The mark is blocked_by in the record (state file, or the queued card). Each change adds {event:
blocked|unblocked, who: system, rule, params, ts, step, card} to the record's history (the last HISTORY_KEEP) and to
<STATE>/blocked-events.jsonl. These events have names of their own, so that the counts of parks, rescues and resumes stay right."""
import json, os

import paths

LOG = 'blocked-events.jsonl'
# code -> its params. Three have other names in scheduler.BLOCK_CODES: see LEGACY
CODES = {
    'chain_parked': ('after',),            # the predecessor is parked
    'chain_unmerged': ('after',),          # the predecessor is not merged yet
    'main_red': ('since', 'tests'),       # main is broken; tests = the failing ones that this card ran into
    'quiet_window': ('until',),            # quiet hours
    'quota': ('vendor', 'model'),          # not enough quota
    'deploy_lock': ('holder',),            # another card deploys
    'goal_off': ('goal',),                 # the goal is switched off
    'goal_budget': ('goal', 'spent', 'budget'),  # the goal has used its budget
    'start_denied': ('rule_id',),          # a start rule says no
    'scope_held': ('holder', 'path'),      # a running card holds a widened path (steps/scope._widen_held)
    'environment': (),                     # CI problems on every test runner (steps/test._ci_env); tried again after 15 minutes
}
LEGACY = {'quota': 'quota', 'quiet': 'quiet_window', 'chain': 'chain_unmerged'}   # scheduler.block_code -> code here
EVENTS = ('blocked', 'unblocked')
HISTORY_KEEP = 6   # queued cards change their reason often and tasks.json must stay small; the .jsonl file keeps everything


def path(state=None):
    return os.path.join(state or paths.STATE, LOG)


def _check(code, params):
    if code not in CODES:
        raise ValueError(f'unknown blocked code {code!r}; known: {sorted(CODES)}')
    extra = set(params or {}) - set(CODES[code])
    if extra:
        raise ValueError(f'{code}: unknown params {sorted(extra)}; allowed: {CODES[code]}')
    return dict(params or {})


def _event(rec, kind, code, params, now, state):
    ev = {'event': kind, 'who': 'system', 'rule': code, 'params': params, 'ts': int(now),
          'step': rec.get('step') or rec.get('status') or '?', 'card': rec.get('id')}
    hist = rec.setdefault('history', [])
    hist.append(ev)
    ours = [i for i, h in enumerate(hist) if isinstance(h, dict) and h.get('event') in EVENTS and h.get('who') == 'system']
    if len(ours) > HISTORY_KEEP:
        drop = set(ours[:len(ours) - HISTORY_KEEP])
        hist[:] = [h for i, h in enumerate(hist) if i not in drop]
    p = path(state)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'a') as f:
        f.write(json.dumps(ev, ensure_ascii=False) + '\n')
    return ev


def mark(rec, code, params=None, now=0, state=None):
    """Mark a record as blocked. Same code and params: nothing changes (None). Another reason: end the old block, then begin a new one."""
    params = _check(code, params)
    cur = rec.get('blocked_by')
    if cur and cur.get('code') == code and cur.get('params') == params:
        return None
    if cur:
        clear(rec, now, state)
    rec['blocked_by'] = {'code': code, 'params': params, 'since': int(now)}
    return _event(rec, 'blocked', code, params, now, state)


def clear(rec, now=0, state=None):
    """End the block and add its time to blocked_seconds[code]. None when the record was not blocked."""
    cur = rec.pop('blocked_by', None)
    if not cur:
        return None
    secs = rec.setdefault('blocked_seconds', {})
    secs[cur['code']] = secs.get(cur['code'], 0) + max(0, int(now) - int(cur.get('since') or now))
    return _event(rec, 'unblocked', cur['code'], cur.get('params') or {}, now, state)


def read(state=None):
    out = []
    try:
        with open(path(state)) as f:
            for line in f:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get('event') in EVENTS:
                    out.append(ev)
    except OSError:
        pass
    return out


def summary(now, state=None, since=0):
    """{code: seconds blocked}, from blocked-events.jsonl. An open block counts until now; only time after since counts."""
    open_, total = {}, {code: 0 for code in CODES}
    for ev in sorted(read(state), key=lambda e: e.get('ts') or 0):
        key = (ev.get('card'), ev.get('rule'))
        if ev['event'] == 'blocked':
            open_.setdefault(key, ev.get('ts') or 0)
        elif key in open_:
            start = max(open_.pop(key), since)
            total[key[1]] = total.get(key[1], 0) + max(0, (ev.get('ts') or 0) - start)
    for (_, code), start in open_.items():
        total[code] = total.get(code, 0) + max(0, int(now) - max(start, since))
    return total
