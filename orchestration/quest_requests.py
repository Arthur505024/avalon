"""The owner's moves on the QUEST board, as request files.

The website only writes a request into <paths.STATE>/quest-requests/<id>.json (submit) and later reads the
answer from quest-requests/results/<id>.json (status). Whether a move is allowed is decided ONLY here, in process(),
which the scheduler calls once per tick; it reuses the scheduler's own gates (scheduler._gate / live_gate / _units),
so the site never keeps a second copy of the rules.

Actions:
  start    drag to the Executing lane or press Start: same gates as the scheduler, then quest_runner.start
  reorder  drag inside the queue (target + before/after): pins `order`; P0 always stays on top; a chain moves as a whole
  link     drop on another card: `after` = the tail of the target's chain
  pause    stop a running run (kept branch, status paused) or pause a waiting card; also what Undo sends
  confirm  a live card (done, not dropped, done run record, not yet confirmed): writes confirmed_at
  send_back  same cards, with the owner's words (1-500 chars): run record moves to quest-runs/sent-back/, the card goes back to
           todo with his words appended to origin_words; the next start is round 1. Merged code is not reverted.
  confirm / send_back before deploy: record an answer for the runner, which resumes at deploy or undoes the merge
  cancel, undo_cancel, resume, choose: docs/quest-actions.md (options come from quest_options; every row has actor and why)
A move that is not allowed gets ok=false and a reason; nothing else changes."""
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import sys
import time

from owner_wait import answer_visual, reason as parked_wait

HERE = os.path.dirname(os.path.realpath(__file__))
ACTIONS = ('start', 'reorder', 'link', 'pause', 'confirm', 'send_back', 'cancel', 'undo_cancel', 'resume', 'choose')
UNDO_CANCEL_S, CHILDREN = 600, ('cancel', 'detach')
RESCUE, OPTIONS = 'rescue', 'quest_options'     # outside the engine release (engine-files.json): loaded by name like scheduler.RESCUE
CANCEL_KEEP = ('status', 'paused', 'paused_reason', 'paused_by', 'state', 'closed_as', 'closed_at', 'closed_reason',
               'closed_into', 'children')
AFTER_MERGE = ('verify', 'confirm', 'deploy', 'post', 'post-stopped', 'landing', 'remote', 'done')
WORDS_MAX = 500
WHERE = ('before', 'after')
QID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
RID_RE = re.compile(r'^r\d{10,}-[0-9a-f]{8}$')
MAX_PENDING, MAX_PER_TICK, EXPIRE_S, KEEP_S = 20, 20, 600, 86400


def _root(state_dir):
    return os.path.join(state_dir, 'quest-requests')


def _read(path):
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


# ---------- website side: write a request, read its answer ----------

def submit(state_dir, action, quest, target=None, where=None, now=None, words=None, who=None, option=None, children=None):
    """Validate and write one request. Returns (True, request_id) or (False, message)."""
    words = words.strip() if isinstance(words, str) else ''
    if action not in ACTIONS:
        return False, 'Unknown move'
    if not isinstance(quest, str) or not QID_RE.match(quest):
        return False, 'Bad QUEST id'
    if action in ('reorder', 'link') and not (isinstance(target, str) and QID_RE.match(target)):
        return False, 'This move needs a target QUEST'
    if action == 'reorder' and where not in WHERE:
        return False, 'Reorder needs before or after'
    if (action == 'send_back' or words and action in ('cancel', 'choose', 'resume')) and (why := words_problem(words)):
        return False, why
    if action == 'choose' and not (isinstance(option, str) and 0 < len(option) <= 120):
        return False, 'Choose needs an option'
    if children not in (None,) + CHILDREN:
        return False, 'Children must be cancel or detach'
    root = _root(state_dir)
    os.makedirs(root, exist_ok=True)
    if sum(n.endswith('.json') for n in os.listdir(root)) >= MAX_PENDING:
        return False, 'Too many moves are waiting for the scheduler'
    now = time.time() if now is None else now
    rid = f'r{int(now * 1000)}-{secrets.token_hex(4)}'
    req = {'id': rid, 'action': action, 'quest': quest, 'at': now}
    if action in ('reorder', 'link'):
        req['target'] = target
    if action == 'reorder':
        req['where'] = where
    if words and action in ('send_back', 'cancel', 'choose', 'resume'):
        req['words'] = words
    req['who'] = str(who or 'owner')[:64]
    if action == 'choose':
        req['option'] = option
    if children and action in ('choose', 'cancel'):
        req['children'] = children
    _write(os.path.join(root, f'{rid}.json'), req)
    return True, rid


def status(state_dir, rid):
    """The scheduler's answer, {'pending': True} while it waits, or None when the id is unknown."""
    if not isinstance(rid, str) or not RID_RE.match(rid):
        return None
    root = _root(state_dir)
    result = _read(os.path.join(root, 'results', f'{rid}.json'))
    if result:
        return result
    if os.path.exists(os.path.join(root, f'{rid}.json')):
        return {'pending': True}
    # The scheduler writes the result BEFORE it archives the request, so a request that just vanished has its answer now.
    return _read(os.path.join(root, 'results', f'{rid}.json'))


# ---------- scheduler side ----------

def owner_actions(task, run_where):
    """The ONE rule for the owner's confirm / send back. run_where = 'done' when quest-runs/done/<id>.json exists."""
    import scheduler
    task = task if isinstance(task, dict) else {}
    ok = (task.get('status') == 'done' and task.get('closed_as') not in scheduler.DROPPED_STATES
          and run_where == 'done' and not task.get('confirmed_at'))
    return {'can_confirm': ok, 'can_send_back': ok}


def awaits_owner(task):
    import scheduler
    return (task.get('status') not in ('done', 'paused') and not scheduler.is_paused(task) and not task.get('confirmed_at')
            and scheduler._quest_state(task) in ('review', 'ready', 'awaiting_confirmation'))


def words_problem(words):
    """Why these send-back words cannot be taken (None = fine): 1-500 chars, and no secret (they go into the Backlog and a prompt)."""
    if not 1 <= len(words) <= WORDS_MAX:
        return f'Sending back needs a sentence of 1-{WORDS_MAX} characters'
    sys.path.insert(0, HERE)
    import secretscan
    return 'Sending back: the sentence looks like it holds a secret; leave it out' if secretscan.scan_text('words.txt', words) else None


class _Refused(Exception):
    """Raised by a callable edit (under the Backlog lock) to refuse a move; nothing is written."""


def _done_run(state_dir, qid):
    return os.path.join(state_dir, 'quest-runs', 'done', f'{qid}.json')


def child_id(mom_id, kind, n):
    """Child card id derived from the mothership, so writing it twice finds the same card."""
    return hashlib.sha1(f'{mom_id}:{kind}:{n}'.encode()).hexdigest()[:8]


def inherited(mom):
    """What every card that grows out of `mom` keeps: its project (which repo), its goal (budget, switch, vendor limits) and milestone, also when
    only the milestone lists `mom`."""
    import goals
    goal, milestone = goals.place_of(mom)
    return {k: v for k, v in (('project', mom.get('project')), ('goal', goal), ('milestone', milestone)) if v is not None}


def child_card(mom, cid, title, note, now, added_by, grade='dev', chain=None, after=(), **extra):
    """A new child card of mothership `mom` (Backlog shape shared by the fix child and the replacement child)."""
    return dict({'id': cid, 'title': str(title)[:200], 'note': note, 'agent': 'hub', 'status': 'todo', 'run_as': None, 'kind': 'write',
                 'added': int(now or time.time()), 'added_by': added_by, 'source': mom.get('source') or 'system',
                 'priority': mom.get('priority') or 'P2', 'grade': grade, 'chain': chain if chain is not None else mom.get('chain'),
                 'after': list(after), 'parent': mom['id'], **inherited(mom)}, **extra)


DROP = object()                                       # _edit: remove this field


class _New(dict):
    """_edit: a whole new card, added only when no card has that id yet (so writing it twice adds one card)."""


STAGES_MAX = 8192                               # a card's stages in the Backlog, in UTF-8 bytes


def _size(rows):
    """Bytes the stages take in the Backlog as nightly.wjson writes it (indent=1, the list sits 3 levels deep)."""
    text = json.dumps(rows, ensure_ascii=False, indent=1)
    return len(text.encode()) + 3 * text.count('\n')


def _pieces(summary):
    """A summary's pieces: its lines, and within a line each ' | '-joined finding (verdict, blockers, plain reason)."""
    return [p.split(' | ') for p in str(summary or '').split('\n')]


KEEP_STEPS = ('review', 'confirm')                  # verdicts, findings, notes and the owner's words shrink last


def _trim(rows, n, steps=None):
    """Every summary piece and note of rows whose step is in `steps` (None = all) cut to at most n characters:
    the longest pieces shrink first and none vanish."""
    cut = lambda x: x if len(x) <= n else x[:n - 1] + '…'
    out = []
    for s in rows:
        if steps is None or (s.get('step') in KEEP_STEPS) == (steps == KEEP_STEPS):
            s = dict(s, summary='\n'.join(' | '.join(map(cut, line)) for line in _pieces(s.get('summary'))))
            if s.get('notes'):
                s['notes'] = [cut(str(x)) for x in s['notes']]
        out.append(s)
    return out


def _fit(rows, limit, floor, steps):
    """(rows trimmed at the largest shared length that fits, True), or (rows trimmed at floor, False) when none fits."""
    if _size(_trim(rows, floor, steps)) > limit:
        return _trim(rows, floor, steps), False
    lo, hi = floor, max([len(p) for s in rows for line in _pieces(s.get('summary')) for p in line]
                        + [len(str(x)) for s in rows for x in s.get('notes') or []] + [floor])
    while lo < hi:                                     # largest n with _trim(rows, n) within the limit
        mid = (lo + hi + 1) // 2
        lo, hi = (mid, hi) if _size(_trim(rows, mid, steps)) <= limit else (lo, mid - 1)
    return _trim(rows, lo, steps), True


def capped_stages(stages, limit=STAGES_MAX, floor=24):
    """Stages written to the Backlog, at most `limit` bytes. Shorten the other steps' summaries first, then review /
    confirm summaries and notes (one shared length per pass, the largest that fits, so every line, verdict, finding and
    note keeps its start), then drop notes, then drop the oldest row."""
    out = [dict(s) for s in stages or [] if isinstance(s, dict)]
    if _size(out) <= limit:
        return out
    for steps in ('others', KEEP_STEPS):
        out, ok = _fit(out, limit, floor, steps)
        if ok:
            return out
    out = [{k: v for k, v in s.items() if k != 'notes'} for s in out]
    while out and _size(out) > limit:
        out.pop(0)
    return out


def stages_before(task, sent_back_dir, now=None):
    """The card's stages from earlier runs, kept when it runs again. An older card the owner sent back without a row for it
    (sent_back above the recorded ones) gets a confirm / sent_back row, timed by the newest archive in sent_back_dir."""
    before = [dict(s) for s in task.get('stages') or [] if isinstance(s, dict)]
    if (int(task.get('sent_back') or 0) > sum(s.get('outcome') == 'sent_back' for s in before)
            and not (before and before[-1].get('outcome') == 'sent_back')):
        pre = f'{task["id"]}-'
        names = os.listdir(sent_back_dir) if os.path.isdir(sent_back_dir) else []
        ts = [int(f[len(pre):-5]) for f in names if f.startswith(pre) and f.endswith('.json') and f[len(pre):-5].isdigit()]
        at = max(ts) if ts else int(now or time.time())
        words = [w for w in task.get('origin_words') or [] if isinstance(w, str)]
        before.append({'step': 'confirm', 'round': before[-1].get('round') if before else None, 'actor': 'owner', 'started': at,
                       'ended': at, 'seconds': 0, 'outcome': 'sent_back',
                       'summary': (words[-1] if words else 'sent back by the owner')[:600], 'log': None})
    return before


def pressed_at(req, now):
    """When the owner pressed the button (the request keeps it); the scheduler's own time only when that is missing or odd."""
    at = req.get('at') if isinstance(req, dict) else None
    return int(at) if isinstance(at, (int, float)) and 0 < at <= now else int(now)


def _owner_stage(task, outcome, now, summary):
    """The owner's own confirm / send back, appended to the card's stages at `now` = when he pressed it (kept within the cap)."""
    rows = [s for s in task.get('stages') or [] if isinstance(s, dict)]
    at = int(now)
    row = {'step': 'confirm', 'round': rows[-1].get('round') if rows else None, 'actor': 'owner', 'started': at, 'ended': at,
           'seconds': 0, 'outcome': outcome, 'summary': summary[:600], 'log': None}
    return {'stages': capped_stages(rows + [row])}


def finish_task(backlog, qid, summary, *, paused, result, stages, report, before, sent_back_dir):
    """Write the run result and its stage history under the same Backlog lock as card requests."""
    import nightly

    path = backlog or nightly.BACKLOG
    with open(f'{path}.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        nightly.update_task(qid, status=None if paused else 'done', ok=not paused, summary=summary, path=path)
        if paused or isinstance(result, dict) or stages or report:
            data = nightly.rjson(path) or {}
            if task := next((t for t in data.get('tasks', []) if t.get('id') == qid), None):
                if paused:
                    task['status'], task['paused_reason'] = 'paused', paused[:400]
                if isinstance(result, dict):
                    task['result'] = result
                if stages:
                    if before is None:
                        # Runs started before stages_before was stored may already have written some of their rows.
                        def key(row):
                            return row.get('step'), row.get('started'), row.get('ended')

                        written = {key(row) for row in stages}
                        before = [row for row in stages_before(task, sent_back_dir) if key(row) not in written]
                    task['stages'] = capped_stages([*before, *stages])
                if report:
                    task['report'] = report
                nightly.wjson(path, data)


def _edit(backlog, edits):
    """Write fields onto Backlog cards under the same lock the runner uses. edits = {id: {field: value}}; a value
    that is DROP removes the field; a callable gets the card and returns the edits (read and write under one lock)."""
    sys.path.insert(0, HERE)
    import nightly
    path = backlog or nightly.BACKLOG
    with open(f'{path}.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        data = nightly.rjson(path)
        if not isinstance(data, dict):
            raise OSError('cannot read the Backlog')
        pending = set(edits)
        for task in data.get('tasks', []):
            if task.get('id') in edits:
                pending.discard(task['id'])
                fields = edits[task['id']]
                if isinstance(fields, _New):
                    edits[task['id']] = {}
                    continue
                fields = edits[task['id']] = fields(task) if callable(fields) else fields
                task.update({k: v for k, v in fields.items() if v is not DROP})
                for k in [k for k, v in fields.items() if v is DROP]:
                    task.pop(k, None)
        by = {t.get('id'): t for t in data['tasks']} if pending else {}
        for i in [i for i in pending if isinstance(edits[i], _New)]:
            if mom := by.get(edits[i].get('parent')):   # read again under the lock: the milestones may have a new order since the card was made
                for k in ('project', 'goal', 'milestone'):
                    edits[i].pop(k, None)
                edits[i].update(inherited(mom))
            data['tasks'].append(dict(edits[i]))
            pending.discard(i)
        if pending:
            raise _Refused('Unknown QUEST: it is not in the Backlog')
        nightly.wjson(path, data)


class _Move:
    """One tick's view; the three mutable pieces (snap, tasks, busy) are updated in place so the rest of the tick sees the move."""

    def __init__(self, snap, cfg, tasks, busy, now, backlog, state_dir=None):
        self.snap, self.cfg, self.tasks, self.busy, self.now, self.backlog = snap, cfg, tasks, busy, now, backlog
        self.state_dir = state_dir
        self.by_id = {q['id']: q for q in snap['quests']}

    def apply(self, edits):
        _edit(self.backlog, edits)
        for qid, fields in edits.items():
            task = self.tasks.setdefault(qid, {}) if isinstance(fields, _New) else self.tasks.get(qid, {})
            task.update({k: v for k, v in fields.items() if v is not DROP})
            for k in [k for k, v in fields.items() if v is DROP]:
                task.pop(k, None)
            if isinstance(fields, _New) and qid not in self.by_id:   # a new card: the rest of the tick sees it too
                import scheduler
                self.by_id[qid] = scheduler._quests([task])[0]
                self.snap['quests'].append(self.by_id[qid])
            self.by_id.get(qid, {}).update({k: v for k, v in fields.items() if k in ('order', 'order_pinned', 'chain')})
        from rules.start import waits_on
        for qid, quest in self.by_id.items():           # as in scheduler._quests: an edit can also change whom other cards wait for
            if qid in self.tasks:
                quest['after'] = waits_on(self.tasks[qid], self.tasks)

    def queued(self):
        return [q for q in self.snap['quests'] if q.get('state') == 'queued']

    def unit_of(self, qid):
        import scheduler
        return next((u for u in scheduler._units(self.queued()) if any(m['id'] == qid for m in u[1])), None)

    def start(self, req):
        import quest_runner
        import scheduler
        from steps.chain import remember
        qid, quest = req['quest'], self.by_id.get(req['quest'])
        if quest['state'] != 'queued':
            return False, f'Cannot start: it is {quest["state"]}, not waiting in the queue', None
        if scheduler.in_quiet(self.snap.get('taipei_hm') or ''):
            return False, f'Cannot start: no new work during {scheduler.QUIET[0]}–{scheduler.QUIET[1]} Taipei', None
        age = self.snap['now'] - self.snap['data_at'] if self.snap.get('data_at') is not None else None
        if age is None or age > scheduler.STALE_S:
            return False, 'Cannot start: quota data is missing or stale, so the scheduler will not decide yet', None
        running, chains, used = scheduler._running_slots(self.snap, self.by_id)
        scheduler.FALLBACK.pop(qid, None)              # a stand-in of the last round must not apply to this one
        why = (scheduler._gate(quest, quest.get('chain'), self.snap, self.cfg, self.by_id, used, running, chains)
               or scheduler.live_gate(self.tasks.get(qid) or {}, self.cfg, scheduler.live_slots(
                   self.snap['running'], self.snap.get('steps'), self.tasks, joining=self.tasks.get(qid) or quest), self.busy)
               or scheduler.quota_gate(self.tasks.get(qid) or {}, self.cfg, self.snap['now']))     # same last gate as tick()
        if why:
            return False, f'Cannot start: {why}', None
        fb = scheduler.FALLBACK.pop(qid, None)
        act = quest_runner.start(quest_runner.card_for_start(self.tasks[qid], fb), self.cfg, self.now)
        remember(qid, self.tasks)
        if fb and isinstance(act, dict):
            act['reason'] = f'{act.get("reason") or "started"}; built by {fb[0]} because {fb[2]}'
        if act.get('action') == 'park':                # nothing was launched (e.g. unknown project): no slot taken, nothing to undo
            self.tasks[qid].update(status='paused', paused_reason=act.get('reason'))
            quest.update(state='parked', status='paused', paused_reason=act.get('reason'))
            return False, f'Cannot start: {act.get("reason")}. The card is now paused', act
        self.busy.add(qid)
        self.snap['running'].append({'id': qid, 'chain': quest.get('chain')})
        quest['state'] = 'running'
        return True, 'Started: the build is running', dict(act, action='start')

    def reorder(self, req):
        qid, target = req['quest'], req['target']
        mine, theirs = self.unit_of(qid), self.unit_of(target)
        if qid == target:
            return False, 'Drop it on a different card', None
        if not mine:
            return False, 'Only QUESTs waiting in the queue can be moved', None
        if not theirs:
            return False, 'The card you dropped on is not waiting in the queue', None
        if mine[2] == 0:
            return False, 'P0 always runs first, so it cannot be moved', None
        if mine[0]['id'] == theirs[0]['id']:                  # unit_of makes new tuples: compare the first card
            return False, 'Both cards are in the same chain; a chain moves as a whole', None
        import scheduler
        rest = [u for u in scheduler._units(self.queued()) if u[2] != 0 and not any(m['id'] == qid for m in u[1])]
        tid = theirs[0]['id']
        spot = next((i for i, u in enumerate(rest) if u[0]['id'] == tid), None)
        at = 0 if spot is None else spot + (req['where'] == 'after')      # a P0 target: just below the P0 cards
        position = at + 1
        edits = {m['id']: {'order': position, 'order_pinned': True} for m in mine[1]}
        for number, unit in enumerate(rest[:at] + [None] + rest[at:], 1):
            if unit is not None:                       # renumber the already-pinned units to their new place:
                for m in unit[1]:                      # no two cards ever share a position
                    if m.get('order_pinned'):
                        edits[m['id']] = {'order': number, 'order_pinned': True}
        self.apply(edits)
        return True, f'Moved to position {position} in the queue', {'id': qid, 'action': 'reorder', 'step': None, 'reason': f'order {position}'}

    def _ahead(self, qid, written=False):
        """The cards that qid waits for, directly or not. written: also along the ids on the cards, where a closed card still has its place."""
        import scheduler
        seen, stack = set(), [qid]
        while stack:
            node = stack.pop()
            more = [*((self.by_id.get(node) or {}).get('after') or []),
                    *(scheduler._list((self.tasks.get(node) or {}).get('after')) if written else [])]
            stack += [a for a in more if a not in seen]
            seen.update(more)
        return seen

    def link(self, req):
        qid, target = req['quest'], req['target']
        quest, goal = self.by_id.get(qid), self.by_id.get(target)
        if qid == target:
            return False, 'Drop it on a different card', None
        if not goal:
            return False, 'Unknown card to link to', None
        if quest['state'] not in ('queued', 'draft'):
            return False, f'Only waiting QUESTs can be linked; this one is {quest["state"]}', None
        if goal['state'] not in ('queued', 'draft', 'running'):
            return False, f'Cannot wait for a QUEST that is {goal["state"]}', None
        chain = goal.get('chain')
        if quest.get('chain') and quest.get('chain') == chain:
            return False, 'Already in this chain', None
        if quest.get('chain'):
            return False, f'Already in chain {quest["chain"]}; a chain moves as a whole', None
        import scheduler
        members = [q for q in self.snap['quests'] if chain and q.get('chain') == chain] or [goal]
        # the end of the chain: a card that is not finished or closed, and that no other such card comes after
        live = [m for m in members if m['state'] not in (*scheduler.MERGED, *scheduler.DROPPED_STATES)]
        inner = set().union(*(self._ahead(m['id'], written=True) for m in live))
        tail = next((m for m in reversed(live) if m['id'] not in inner), goal)
        if qid in self._ahead(tail['id']):              # the new wait would close a loop
            return False, 'That would make the two wait on each other', None
        cid = chain or goal['id']
        # onto the ids written on the card, not onto quest['after'], where a closed card is already the one that took it over
        edits = {qid: lambda t: {'after': [*scheduler._list(t.get('after')), tail['id']], 'chain': cid}}
        if not chain:
            edits[goal['id']] = {'chain': cid}
        self.apply(edits)
        return True, f'Linked: it now waits for {tail["id"]}', {'id': qid, 'action': 'link', 'step': None, 'reason': f'after {tail["id"]}'}

    def _stoppable_run(self, qid, cancelling=False):
        import quest_runner
        run = quest_runner.load(qid)
        if not run:
            raise _Refused('No scheduler run record to stop (it may be work outside the scheduler)')
        if (parked_wait(self.state_dir, qid) or run.get('step') in AFTER_MERGE
                or (run.get('step') == 'merge' and not cancelling)):
            raise _Refused(f'Cannot pause: it is already in {run["step"]}; the scheduler finishes it first')
        return run

    def pause(self, req, reason=None, run=None):
        import quest_runner
        qid, quest = req['quest'], self.by_id.get(req['quest'])
        who = req.get('who') or 'owner'
        # Heal and the board still consume these legacy markers. Identity is stored separately.
        why, reason = reason, reason or 'paused by the owner'
        if run or quest['state'] == 'running' or qid in (self.snap.get('steps') or {}):
            try:
                run = run or self._stoppable_run(qid, cancelling=req.get('action') in ('cancel', 'choose'))
            except _Refused as e:
                return False, str(e), None
            if not quest_runner.stop(quest_runner.run_pid(run)):
                return False, 'Could not stop the run (the agent is still running); the slot stays taken. Try again', None
            act = quest_runner.park(run, reason, self.now)
            self.apply({qid: {'status': 'paused', 'paused_reason': reason, 'paused_by': who}})
            self.busy.discard(qid)
            (self.snap.get('steps') or {}).pop(qid, None)      # its record is gone: it holds no slot in this tick
            self.snap['running'] = [r for r in self.snap['running'] if r['id'] != qid]
            quest['state'] = 'parked'
            return True, 'Paused: the run was stopped and its branch is kept', act
        if quest['state'] in ('queued', 'draft'):
            self.apply({qid: {'status': 'paused', 'paused_reason': why or 'Paused by the owner', 'paused_by': who}})
            quest['state'] = 'parked'
            return True, 'Paused', {'id': qid, 'action': 'pause', 'step': None, 'reason': reason}
        return False, f'Nothing to pause: it is {quest["state"]}', None


    def _owner_check(self, qid, task, verb):          # under the Backlog lock, on the card as it is now
        where = 'done' if os.path.exists(_done_run(self.state_dir, qid)) else None
        if owner_actions(task, where)['can_confirm']:
            return None
        if task.get('confirmed_at'):
            return f'Cannot {verb}: it is already confirmed'
        return f'Cannot {verb}: only a live QUEST that is not yet confirmed can be (it is {self.by_id[qid]["state"]})'

    def confirm(self, req):
        if parked_wait(self.state_dir, req['quest']) or awaits_owner(self.tasks.get(req['quest']) or {}):
            return self.choose(req, 'confirm')
        qid = req['quest']
        def edit(task):
            if why := self._owner_check(qid, task, 'confirm'):
                raise _Refused(why)
            return {'confirmed_at': int(self.now), **_owner_stage(task, 'ok', pressed_at(req, self.now), 'confirmed by the owner')}
        try:
            self.apply({qid: edit})
        except _Refused as e:
            return False, str(e), None
        return True, 'Confirmed', {'id': qid, 'action': 'confirm', 'step': None, 'reason': 'confirmed by the owner'}

    def send_back(self, req):
        if parked_wait(self.state_dir, req['quest']) or awaits_owner(self.tasks.get(req['quest']) or {}):
            return self.choose(req, 'send_back')
        qid, words = req['quest'], (req.get('words') or '').strip() if isinstance(req.get('words'), str) else ''
        if why := words_problem(words):
            return False, why, None
        folder = os.path.join(self.state_dir, 'quest-runs', 'sent-back')
        kept = os.path.join(folder, f'{qid}-{int(self.now)}.json')
        line = f'退回 {time.strftime("%Y-%m-%d", time.localtime(pressed_at(req, self.now)))}：{words}'

        def edit(task):                               # under the Backlog lock: check, archive the run, then the card
            if why := self._owner_check(qid, task, 'send back'):
                raise _Refused(why)
            os.makedirs(folder, exist_ok=True)
            os.replace(_done_run(self.state_dir, qid), kept)
            said = task.get('origin_words') if isinstance(task.get('origin_words'), list) else []
            # a heavy parent re-plans: old child ids are kept aside, new ones get a fresh id (quest_runner.write_children)
            old = {'children_before': list(task.get('children_before') or []) + list(task['children'])} if task.get('children') else {}
            return {'status': 'todo', 'confirmed_at': DROP, 'state': DROP, 'children': DROP, **old,
                    'origin_words': said + [line], 'sent_back': int(task.get('sent_back') or 0) + 1,
                    **_owner_stage(task, 'sent_back', pressed_at(req, self.now), line)}
        try:
            self.apply({qid: edit})
        except _Refused as e:
            return False, str(e), None
        except Exception:
            if os.path.exists(kept):                  # the Backlog write failed: put the run record back, card stays as it was
                os.replace(kept, _done_run(self.state_dir, qid))
            raise
        quest = self.by_id[qid]
        quest.update(state='queued', status='todo')
        return True, 'Sent back: it is queued again with your words', {'id': qid, 'action': 'send_back', 'step': None,
                                                                       'reason': 'sent back by the owner'}

    def cancel(self, req):
        import quest_runner
        qid = req['quest']
        opts = __import__(OPTIONS)
        kids = opts.children(qid, self.tasks)
        if kids and req.get('children') not in CHILDREN:
            return False, 'It has child cards: choose to cancel them too or detach them', None
        ids = [qid]
        if req.get('children') == 'cancel':
            queue = list(kids)
            seen = {qid}
            for i in queue:
                if i in seen:
                    continue
                seen.add(i)
                if opts.cancellable(self.tasks[i]):
                    ids.append(i)
                queue.extend(opts.children(i, self.tasks))
        run_steps, mother = {}, None
        mom = self.tasks[qid].get('parent')
        # the scheduler shows a mothership waiting on children or in its final check as 'children'
        held = mom not in ids and (self.by_id.get(mom) or {}).get('state') in ('running', 'queued', 'draft', 'children')
        note = (self.tasks.get(mom) or {}).get('held_by_cancel') or {}
        mother = note if mom not in ids and note.get('child') == qid else None   # a retry after a crash mid-cancel
        try:                                           # check all children and the mothership before stopping any runs
            for i in ids:
                if not opts.cancellable(self.tasks.get(i, {})) or parked_wait(self.state_dir, i):
                    raise _Refused('Cannot cancel: the card is merged or already cancelled')
                if self.by_id[i]['state'] == 'running' or i in (self.snap.get('steps') or {}):
                    run_steps[i] = self._stoppable_run(i, cancelling=True).get('step')
            # a live mothership would count this child as done: pause it in whatever step it is (plan, children, final);
            # its run record is read here, not taken from the slot view, since a mothership waiting on children holds no slot
            mom_run = (quest_runner.load(mom) and self._stoppable_run(mom)) if held else None
        except _Refused as e:
            return False, str(e).replace('Cannot pause', 'Cannot cancel'), None
        stopped, who = [], req.get('who') or 'owner'
        if held and not mother:                        # write down its step first, so a retry can still undo it
            prev = {k: self.tasks[mom][k] for k in ('status', 'paused', 'paused_reason', 'paused_by', 'state') if k in self.tasks[mom]}
            mother = {'id': mom, 'child': qid, 'step': (mom_run or {}).get('step'), 'prev': prev, 'reason': f'child cancelled: {qid}'}
            if why := self._try({mom: {'held_by_cancel': mother}}, [mom]):
                return False, why, None
        if held:
            ok, msg, act = self.pause(dict(req, quest=mom), reason=mother['reason'], run=mom_run)
            if not ok:
                return False, msg.replace('Cannot pause', 'Cannot cancel'), stopped
        for i in run_steps:
            ok, msg, act = self.pause(dict(req, quest=i))
            if not ok:
                return False, msg.replace('Cannot pause', 'Cannot cancel'), stopped
            stopped.append(act)
        mark = {'by': who, 'at': self.now, 'reason': req.get('words') or 'cancelled by the owner',
                'request': req['id']}
        detached = {k: {f: self.tasks[k][f] for f in ('parent', 'detached_from') if f in self.tasks[k]}
                    for k in kids} if req.get('children') == 'detach' else {}

        def edit(t):
            if not opts.cancellable(t):
                raise _Refused('Cannot cancel: the card is merged or already cancelled')
            prev = {k: t[k] for k in CANCEL_KEEP if k in t}
            links = {'children': ids[1:], 'detached': detached, 'mother': mother} if t['id'] == qid else {'parent': qid}
            return {'status': 'done', 'state': 'cancelled', 'closed_as': 'cancelled', 'paused': DROP,
                    'paused_reason': DROP, 'paused_by': DROP, 'closed_into': DROP,
                    'closed_at': int(self.now), 'closed_reason': mark['reason'],
                    'cancelled': dict(mark, prev=prev, was_running=t['id'] in run_steps, run_step=run_steps.get(t['id']), **links),
                    'children': DROP if detached else t.get('children', DROP)}

        edits = {i: edit for i in ids}
        edits.update({k: {'parent': DROP, 'detached_from': qid} for k in detached})
        if mother:                                     # the child's cancel and the mothership's pause land in one write
            edits[mom] = {'held_by_cancel': DROP, 'status': 'paused', 'paused_reason': mother['reason'], 'paused_by': who}
        if why := self._try(edits, ids + ([mom] if mother else [])):
            return False, why, stopped
        rows = [{'id': i, 'action': 'cancel', 'step': None, 'reason': mark['reason'], 'children': req.get('children')} for i in ids]
        if mother:
            return True, f'Cancelled {qid}; mothership {mom} paused ({mother["reason"]})', rows + [
                {'id': mom, 'action': 'pause', 'step': mother['step'], 'reason': mother['reason']}]
        return True, 'Cancelled', rows

    def undo_cancel(self, req):
        qid = req['quest']
        mark = (self.tasks.get(qid) or {}).get('cancelled') or {}
        def edit(t):
            c = t.get('cancelled') or {}
            if (t.get('closed_as') != 'cancelled' or c.get('request') != mark.get('request')
                    or self.now - (c.get('at') or 0) > UNDO_CANCEL_S or mark.get('parent')):
                raise _Refused('Cannot undo: use the mothership for a group cancellation, within 10 minutes')
            return dict({k: DROP for k in CANCEL_KEEP + ('cancelled',)}, **c.get('prev', {}), cancel_undone=int(self.now))

        def reattach(t):
            if t.get('parent') or t.get('detached_from') != qid:
                raise _Refused('Cannot undo: a detached child has since moved')
            return dict({'parent': DROP, 'detached_from': DROP}, **mark['detached'][t['id']])

        ids = [qid] + list(mark.get('children') or [])
        running = {i: c.get('run_step') for i in ids if (c := self.tasks.get(i, {}).get('cancelled') or {}).get('was_running')}
        edits = {i: edit for i in ids}
        edits.update({i: reattach for i in mark.get('detached') or {}})
        if why := self._try(edits, ids):
            return False, why, None
        acts = [{'id': i, 'action': 'undo_cancel', 'step': None, 'reason': 'restored'} for i in ids]
        held = False
        for i, step in running.items():
            move = dict(req, quest=i)
            if step in ('children', 'final'):         # restore the mothership's existing plan and still run its final check
                ok, _, resumed = self._use(move, {'id': 'undo_cancel', 'code': 'resume', 'params': {'step': step}}, None)
            else:
                ok, _, resumed = self.resume(move)
            held |= not ok
            if ok and isinstance(resumed, list):
                acts.extend(resumed)
        if (m := mark.get('mother')) and str((self.tasks.get(m['id']) or {}).get('paused_reason')).startswith(m['reason']):
            move = dict(req, quest=m['id'])           # still held by this cancel: back to its step, children/final keep the plan;
            if m.get('step'):                         # it gets back the slot it gave up even if another card took it since
                ok, _, resumed = self._use(move, {'id': 'undo_cancel', 'code': 'resume', 'params': {'step': m['step'], 'force': True}}, None)
            else:
                ok, resumed = True, None
                self._try({m['id']: dict({k: DROP for k in ('status', 'paused', 'paused_reason', 'paused_by', 'state')},
                                         **m['prev'])}, [m['id']])
            held |= not ok
            acts.extend(resumed if ok and isinstance(resumed, list) else [{'id': m['id'], 'action': 'undo_cancel', 'step': m.get('step'),
                                                                           'reason': 'mothership restored' if ok else 'mothership stays paused'}])
        return True, 'Cancel undone; stopped runs without a slot stay paused' if held else 'Cancel undone', acts

    def _replacement(self, qid, cid, words):
        """A new child card copying the cancelled child's contract, with the owner's words in the note (same shape as the fix child)."""
        old, mom = self.tasks.get(cid) or {}, self.tasks.get(qid) or {}
        note = f'Replaces cancelled child {cid} of mother QUEST {qid}.' + (f' Owner: {words}' if words else '')
        c = old.get('contract') or {}
        return _New(child_card(
            dict(mom, id=qid), child_id(qid, 'replace', cid), old.get('title') or f'Replacement for {cid}', note, self.now,
            'owner:replacement', grade=old.get('grade') or 'dev', chain=old.get('chain'),
            after=[a for a in old.get('after') or [] if a != cid], replaces=cid,
            contract={k: c[k] for k in ('done_when', 'allowed_paths', 'verify', 'max_diff_lines') if k in c},
            **({'brief': old['brief']} if old.get('brief') else {})))

    def _detach_cancelled(self, req, cid, row, replace=False):
        """Drop the cancelled child from the paused mothership's plan (the child keeps detached_from) and wait on the rest;
        with replace, a new child copying its contract takes its place (in the plan and in its siblings' after).
        The run record is written first and put back if the Backlog refuses, so a failed write can be retried."""
        import quest_runner
        qid = req['quest']
        mark = ((self.tasks.get(cid) or {}).get('cancelled') or {}).get('mother') or {}
        prior = [a for a in (self.tasks.get(cid) or {}).get('after') or [] if a != cid]
        new = self._replacement(qid, cid, req.get('words') or '') if replace else None
        prior = [new['id']] if new else prior

        def swap(ids):
            if new:
                return [new['id'] if k == cid else k for k in ids]
            return [k for k in ids if k != cid]

        path = next((f for f in (quest_runner._path(qid, ('parked',)), quest_runner._path(qid)) if os.path.exists(f)), None)
        st = _read(path) if path else None
        plan = isinstance(st, dict) and bool(st.get('children'))
        if plan:
            try:
                # An interrupted write can leave the run missing a child or listing a replacement the Backlog never got.
                _write(path, dict(st, children=swap(self.tasks[qid]['children'])))
            except OSError as e:
                return False, f'Cannot detach {cid}: {e}', None

        def mom(t):
            o = __import__(OPTIONS)
            if (o._cancelled_id if replace else o.cancelled_child)(t, self.tasks) != cid:
                raise _Refused('The mothership no longer waits on that cancelled child')
            back = {} if plan else dict({k: DROP for k in ('status', 'paused', 'paused_reason', 'paused_by', 'state')},
                                        **(mark.get('prev') or {'status': 'todo'}))   # no plan run: the status before the pause
            return dict(back, children=swap(t['children']))

        def child(t):
            if t.get('closed_as') != 'cancelled':
                raise _Refused('That child is no longer cancelled')
            return {'parent': DROP, 'detached_from': qid}

        def sibling(t):                                 # a sibling after the cancelled child now waits on what it waited on
            after = [a for a in t.get('after') or [] if a != cid]
            after += [a for a in prior if a not in after and a != t['id']]
            unpause = t.get('status') == 'paused' and t.get('paused_reason') == f'chain predecessor {cid} parked'
            return dict({'after': after}, **({'status': 'todo', 'state': DROP, 'paused_reason': DROP} if unpause else {}))
        sibs = [k for k in self.tasks[qid].get('children') or [] if k != cid and cid in ((self.tasks.get(k) or {}).get('after') or [])]
        try:
            why = self._try(dict({qid: mom, cid: child}, **({new['id']: new} if new else {}), **{k: sibling for k in sibs}), [qid, cid, *sibs])
        except OSError as e:
            why = f'Cannot detach {cid}: {e}'
        if why:
            if plan:
                _write(path, st)
            return False, why, None
        done = f'Replaced {cid} with {new["id"]}' if new else f'Detached {cid}'
        if not plan:
            return True, done, row
        ok, msg, acts = self._use(dict(req, option=row['option']), {'id': row['option'], 'code': 'resume',
                                                                   'params': {'step': 'children', 'force': True}}, None)
        if not ok:
            return False, f'{done}; mothership stays paused: {msg}', [dict(row, reason=f'child cancelled: {cid}')]
        return True, f'{done}; mothership waits on its children', [row] + acts

    def _try(self, edits, ids):                     # apply under the lock; a refusal comes back as its reason
        import scheduler
        try:
            self.apply(edits)
        except _Refused as e:
            return str(e)
        for i in ids:
            quest, task = self.by_id[i], self.tasks[i]
            quest.update(state=scheduler._quest_state(task), status=task.get('status'), paused=scheduler.is_paused(task),
                         paused_reason=task.get('paused_reason'), paused_by=task.get('paused_by'))

    def resume(self, req):
        return self.choose(req, 'resume')

    def choose(self, req, code=None):
        offered = __import__(OPTIONS).for_card(req['quest'], self.state_dir, self.tasks.get(req['quest']) or {}, self.tasks, self.cfg, self.now)
        opt = next((o for o in offered['options'] if (o['code'] == code if code else o['id'] == req.get('option'))), None)
        return self._use(dict(req, option=opt['id']), opt, offered['waiting_for']) if opt else (False, f'That {code or "option"} is not offered for this card now', None)

    def _use(self, req, opt, waiting):
        """Apply one offered option; its params come from quest_options, never from the request."""
        import quest_runner
        qid, p, code, who = req['quest'], opt['params'], opt['code'], req.get('who') or 'owner'
        row = {'id': qid, 'action': code, 'step': p.get('step'), 'reason': f'option {opt["id"]}', 'option': opt['id']}
        if code in ('resume', 'retry_other_builder') and 'step' in p:
            builder = p.get('builder')
            ranked = quest_runner._ranked(builder, self.cfg) if builder else []
            if builder and not ranked:
                return False, 'That builder is no longer available', None
            try:
                acts = __import__(RESCUE).resume(
                    qid, p['step'], p.get('cause') or 'owner_request', req.get('words') or opt['id'], who,
                    fresh=bool(p.get('fresh')), force=bool(p.get('force')), now=self.now, cfg=self.cfg, backlog=self.backlog,
                    locked=True, crew=[builder, ranked[0][1]] if ranked else None)
            except (ValueError, LookupError, RuntimeError) as e:
                return False, f'Cannot resume: {e}', None
            self.busy.add(qid)
            self.snap['running'].append({'id': qid, 'chain': self.by_id[qid].get('chain')})
            self.snap.setdefault('steps', {})[qid] = p['step']
            self.by_id[qid]['state'] = 'running'
            for a in acts:
                if a['action'] == 'resume-backlog':
                    t = self.tasks[a['id']]
                    t['status'] = 'todo'
                    for key in ('paused_reason', 'paused_by'):
                        t.pop(key, None)
                    if a['id'] != qid:
                        self.by_id[a['id']]['state'] = 'queued'
            return True, f'Resumed at {p["step"]}', [dict(a, option=opt['id']) for a in acts]
        if code == 'resume':                                   # owner-paused card without a run: back to the queue
            def requeue(t):
                if __import__(OPTIONS).waiting_for(t, None, None) != waiting:
                    raise _Refused('Card no longer has that waiting state')
                return {'status': 'todo', 'state': DROP, 'paused': DROP, 'paused_reason': DROP, 'paused_by': DROP}
            if why := self._try({qid: requeue}, [qid]):
                return False, why, None
            return True, 'Back in the queue', row
        if code == 'remove_dependency':
            def remove(t):
                after = t.get('after') or []
                if p['after'] not in after or not __import__(OPTIONS).cancellable(t):
                    raise _Refused('That dependency is no longer offered')
                unpause = t.get('status') == 'paused' and t.get('paused_reason') == f'chain predecessor {p["after"]} parked'
                return dict({'after': [a for a in after if a != p['after']]},
                            **({'status': 'todo', 'state': DROP, 'paused_reason': DROP} if unpause else {}))
            if why := self._try({qid: remove}, [qid]):
                return False, why, None
            return True, f'No longer waits for {p["after"]}', row
        if code in ('detach_cancelled', 'add_replacement'):
            return self._detach_cancelled(req, p['child'], row, replace=code == 'add_replacement')
        if code == 'edit_contract':
            return True, 'Open Talk to edit the contract', row
        if code in ('cancel', 'undo_cancel'):
            return getattr(self, code)(req)
        words = req.get('words') or ''
        if code == 'send_back' and (why := words_problem(words)):
            return False, why, None
        if waiting['step'] == 'deploy':
            if not answer_visual(self.state_dir, qid, 'confirm' if code == 'confirm' else 'reject', words):
                return False, 'This confirmation has already been answered', None
            return True, 'Answer sent', dict(row, step='confirm')
        if waiting['step'] == 'owner':
            def answer(t):
                if not awaits_owner(t):
                    raise _Refused('Card is no longer waiting for confirmation')
                if code == 'confirm':                  # accepted: the card closes (status review / ready has nothing left to run)
                    return {'confirmed_at': int(self.now), 'status': 'done', 'state': DROP, 'closed_at': int(self.now),
                            **_owner_stage(t, 'ok', pressed_at(req, self.now), 'confirmed by the owner')}
                at = pressed_at(req, self.now)         # note it on the card too, with the time the button was pressed
                if code == 'reject':
                    return {'status': 'paused', 'state': DROP, 'paused_by': who, 'paused_reason': words or 'rejected by the owner',
                            **_owner_stage(t, 'reject', at, f'rejected by the owner: {words}' if words else 'rejected by the owner')}
                line = f'退回 {time.strftime("%Y-%m-%d", time.localtime(at))}：{words}'
                return {'status': 'todo', 'state': DROP, 'origin_words': [*(t.get('origin_words') or []), words],
                        **_owner_stage(t, 'sent_back', at, line)}
            if why := self._try({qid: answer}, [qid]):
                return False, why, None
            return True, 'Answer recorded', row
        return getattr(self, code)(req)



def _handle(move, req):
    if not isinstance(req.get('quest'), str) or req['quest'] not in move.by_id:
        return False, 'Unknown QUEST', None
    if req.get('action') not in ACTIONS:
        return False, 'Unknown move', None
    if move.now - (req.get('at') or 0) > EXPIRE_S:
        return False, 'Expired: the scheduler did not pick this up in time. Try again', None
    ok, msg, act = getattr(move, req['action'])(req)
    for a in act if isinstance(act, list) else [act] if act else []:
        a.setdefault('actor', req.get('who') or 'owner')
        a.setdefault('why', (req.get('words') or req.get('option') or a.get('option') or a.get('reason') or '')[:500])
        if req.get('option'):
            a.setdefault('option', req['option'])
    return ok, msg, act


def process(state_dir, snap, cfg, tasks, busy, now, backlog=None):
    """Handle every waiting request (oldest first) and write each answer. Returns scheduler action rows."""
    root = _root(state_dir)
    try:
        names = sorted(n for n in os.listdir(root) if n.endswith('.json') and RID_RE.match(n[:-5]))[:MAX_PER_TICK]
    except OSError:
        return []
    import quest_runner
    move, acts = _Move(snap, cfg, tasks, busy, now, backlog, state_dir), []
    for name in names:
        rid, path = name[:-5], os.path.join(root, name)
        result_path = os.path.join(root, 'results', name)
        if not os.path.exists(result_path):                  # a crash between answer and move must not run it twice
            req = _read(path) or {}
            try:
                ok, msg, act = _handle(move, dict(req, id=rid))
            except quest_runner.QuotaGateHeld as e:          # EnvHeld too: a held card answers with the reason, not with Scheduler error
                ok, msg, act = False, f'Cannot start: {e}', None
            except Exception as e:
                ok, msg, act = False, f'Scheduler error: {type(e).__name__}', None
            acts += act if isinstance(act, list) else [act] if act else []
            answer = {'id': rid, 'ok': ok, 'msg': msg, 'action': req.get('action'), 'quest': req.get('quest'), 'at': int(now)}
            if ok and req.get('action') == 'start':
                answer['undo_s'] = cfg.get('undo_s', 5)
            if ok and isinstance(act, list) and any(a.get('action') == 'cancel' for a in act):
                answer['undo_s'] = UNDO_CANCEL_S
            _write(result_path, answer)
        os.makedirs(os.path.join(root, 'done'), exist_ok=True)
        os.replace(path, os.path.join(root, 'done', name))
    for sub in ('results', 'done'):                           # keep a day of history, no more
        folder = os.path.join(root, sub)
        try:
            for name in os.listdir(folder):
                if now - os.path.getmtime(os.path.join(folder, name)) > KEEP_S:
                    os.remove(os.path.join(folder, name))
        except OSError:
            pass
    return acts
