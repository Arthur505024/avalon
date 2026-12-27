"""blocked_by for queued cards: every tick, the reason why a card waits (queue_reasons) becomes a code of rules/blocked. See
docs/blocked-queue.md. Helpers of the scheduler are imported inside the functions, to avoid a circular import."""
import re
import sys
from pathlib import Path

from rules import blocked

NOT_BLOCKED = ('unselected', 'other', 'running', 'quota')    # not held by a rule: not its turn, ending, running, readings too old
STARTED_STATUS = ('running', 'doing', 'in_progress', 'done')   # the card says that it has started or ended: clear the mark


def queued_block(why, task=None, running=()):
    """Reason for waiting -> (code, params), or None when no rule holds the card."""
    import scheduler
    why, task = why or '', task or {}
    if m := re.search(r'goal (\S+) is switched off \((\w+)\)', why):
        return ('goal_budget' if m[2] == 'budget' else 'goal_off'), {'goal': m[1]}
    if m := re.search(r'all goals are switched off; (\S+) waits', why):
        return 'goal_off', {'goal': m[1]}
    if 'trading window' in why:
        return 'quiet_window', {'until': scheduler.QUIET[1]}
    if m := re.search(r'waiting on (\S+) to merge \(now (\w+)\)', why):
        return ('chain_parked' if m[2] == 'parked' else 'chain_unmerged'), {'after': m[1]}
    if m := re.search(r'[Ww]aits behind (\S+)', why):
        return 'chain_unmerged', {'after': m[1]}
    if m := re.search(r'chain (\S+) is already running in a slot', why):
        return 'chain_unmerged', {'after': next((r['id'] for r in running if r.get('chain') == m[1]), m[1])}
    if why.startswith('quota gate') or 'has quota to dispatch' in why:
        crew = scheduler._list((task.get('contract') or {}).get('crew'))
        return 'quota', {k: v for k, v in zip(('vendor', 'model'), crew) if isinstance(v, str) and v}
    code = scheduler.block_code(why)
    return None if code in NOT_BLOCKED else ('start_denied', {'rule_id': code})


def mark_queue(verdicts, started, now, running=(), state=None):
    """Mark or clear the queued cards (status todo, not paused). Cards that have started are cleared; paused ones and those in review are left
    alone. Started = by this tick (started), running now by any way (running), or their status says so. Reads the work list again under its
    lock and writes only a change. Returns the number of events."""
    import scheduler
    from requests import _lock, _read, _write
    path, n = Path(scheduler.BACKLOG).absolute(), 0
    started = set(started) | {r['id'] for r in running if isinstance(r, dict) and r.get('id')}
    if not path.exists():
        return 0
    with _lock(Path(f'{path}.lock'), mode=0o640):
        data = _read(path)
        for t in (data or {}).get('tasks') or []:
            qid, status = t.get('id'), t.get('status', 'todo')
            if status in ('review', 'paused') or scheduler.is_paused(t) or scheduler._owner_paused(t):
                continue
            if qid in started or (status in STARTED_STATUS and t.get('blocked_by')):
                n += blocked.clear(t, now, state) is not None
            elif qid in verdicts and status == 'todo':
                want = queued_block(verdicts[qid], t, running)
                n += (blocked.mark(t, *want, now=now, state=state) if want else blocked.clear(t, now, state)) is not None
        if n:
            _write(path, data, path.stat().st_mode & 0o777)
    return n


def tick_marks(verdicts, started, now, running=(), state=None):
    """For scheduler.tick: an error goes to stderr and does not stop the tick."""
    try:
        return mark_queue(verdicts, started, now, running, state)
    except Exception as e:
        print(f'blocked marks failed: {e}', file=sys.stderr)
        return 0
