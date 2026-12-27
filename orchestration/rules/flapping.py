"""Flapping guard: a running card that goes slot → queue → slot too often within a window is parked with cause 'flapping'.
Counted per card from blocked-events.jsonl (rules/blocked): 'blocked' = slot → queue, 'unblocked' = queue → slot.
Switching reason (unblocked + blocked at the same second) is not a transition. Queued cards' marks (step = Backlog status)
are not slot transitions and are skipped. Settings: scheduler.json flap_max / flap_window_min. Docs: docs/blocked-queue.md"""
from rules import blocked

FLAP_MAX = 3            # round trips (slot → queue → slot) ...
FLAP_WINDOW_MIN = 60    # ... within this many minutes
QUEUE_STEPS = ('todo', 'paused', 'running', 'doing', 'in_progress', 'done', '?')   # Backlog statuses: queued-card marks


def settings(cfg):
    cfg = cfg or {}
    return int(cfg.get('flap_max') or FLAP_MAX), int(cfg.get('flap_window_min') or FLAP_WINDOW_MIN)


def round_trips(card, now, window_min=FLAP_WINDOW_MIN, events=None, state=None):
    """Completed slot → queue → slot trips of this card that started within the last window_min minutes."""
    since = int(now) - int(window_min) * 60
    evs = sorted((e for e in (blocked.read(state) if events is None else events)
                  if e.get('card') == card and e.get('step') not in QUEUE_STEPS), key=lambda e: e.get('ts') or 0)
    moves = []
    for e in evs:
        if moves and e['event'] == 'blocked' and moves[-1]['event'] == 'unblocked' and moves[-1].get('ts') == e.get('ts'):
            moves.pop()          # reason switch: still out of the slot
            continue
        moves.append(e)
    trips, out = 0, None
    for e in moves:
        if e['event'] == 'blocked':
            out = e.get('ts') or 0
        elif out is not None:
            trips += out >= since
            out = None
    return trips


def check(st, task, cfg, now, state=None):
    """→ park reason when the card flaps; None otherwise. Owner-paused cards are never touched."""
    import scheduler
    if scheduler._owner_paused(task or {}):
        return None
    mx, win = settings(cfg)
    n = round_trips(st.get('id'), now, win, state=state)
    return f'flapping: moved between queue and slot {n} times within {win} min (limit {mx})' if n >= mx else None
