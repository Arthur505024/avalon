"""Chains: a follower waits until the card before it is merged (docs/chain-unpause.md). Names of the runner are written R.<name>."""
import os, sys
import quest_runner as R

CHAIN_CODES = ('chain_parked', 'chain_unmerged')
PRE_MERGE = ('plan', 'build', 'scope', 'test', 'review', 'merge', 'landing')
REBUILT_FROM_SCOPE = ('test', 'review', 'merge')   # main has changed: these results are void, start again at scope

def _descendants(qid, tasks):
    """Cards of the same chain that come after qid, directly or not: {id: card}, without qid."""
    head = tasks.get(qid) or {}
    if not head.get('chain'):
        return {}
    mates = {i: t for i, t in tasks.items() if t.get('chain') == head['chain'] and i != qid}
    hit, grew = {qid}, True
    while grew:
        grew = False
        for i, t in mates.items():
            a = t.get('after')
            if i not in hit and set([a] if isinstance(a, str) else a or []) & hit:
                hit.add(i)
                grew = True
    return {i: mates[i] for i in hit if i != qid}

def park_followers(qid, tasks):
    """For old callers. Queued followers are not parked: decide() marks why they wait, and they start by themselves after the merge."""
    head = tasks.get(qid) or {}
    mates = _descendants(qid, tasks)
    out = sorted(i for i, t in mates.items() if t.get('status', 'todo') == 'todo' and i not in R.active())
    for i in out:
        R._finish_task(i, f'parked with chain {head["chain"]}: {qid} was parked', paused=f'chain predecessor {qid} parked')
    return out

def _pred_state(pred):
    """State of the predecessor: 'merged' (deployed or not), 'parked' (or failed), 'unmerged' (running or not started)."""
    st = R.load(pred)
    if st:
        return 'merged' if st.get('step') in ('deploy', 'done') else 'unmerged'
    if os.path.exists(R._path(pred, ('parked',))):
        return 'parked'
    if os.path.exists(R._path(pred, ('done',))):
        return 'merged'
    import nightly
    t = next((t for t in (R.rjson(R.BACKLOG or nightly.BACKLOG) or {}).get('tasks') or [] if isinstance(t, dict) and t.get('id') == pred), {})
    if t.get('status') == 'done' and t.get('closed_as') not in ('expired', 'cancelled', 'superseded', 'merged_into'):
        return 'merged'
    return 'parked' if t.get('status') in ('paused', 'failed', 'broken') else 'unmerged'

def _adopt_wt(st):
    """A build was stopped half-way. dispatch prints the work copy only at its end, so find it now; a resume then keeps the commits.
    Taken from the log, or from wt-active/<name>, where dispatch writes the pid that holds the lock: it must be in the session of this card."""
    if st.get('wt') or st.get('step') != 'build':
        return
    try:
        for m in R.WT_RE.finditer(R._tail(st['log'], 400) if st.get('log') else ''):
            st['wt'], st['wt_path'] = m.group(1), (m.group(2) or '').strip() or None
    except OSError:
        pass
    d = os.path.join(R.paths.STATE, 'wt-active')
    for name in ([] if st.get('wt') or not st.get('pid') or not os.path.isdir(d) else sorted(os.listdir(d))):
        try:
            with open(os.path.join(d, name)) as f:
                if R.WT_RE.match(f'worktree:{name}') and os.getsid(int(f.read().strip())) == st['pid']:
                    st['wt'] = name
                    return
        except (OSError, ValueError):
            continue

def _stop_step(st):
    """Stop the running step of a card, with the sessions and process groups dispatch opened (see stop). True = nothing runs any more."""
    _adopt_wt(st)
    if st.get('pid') and R._rc(st) is None and not R.stop(st['pid']):
        return False
    _adopt_wt(st)
    st.update(pid=None, log=None)
    return True

def chain_block(st, pred, reason, now=None):
    """A follower that has started but is not merged: stop its step, remember it (resume_step) and mark it chain_parked {after: pred}.
    It is not parked, and no round or rescue counts; _chain_wait goes on after the merge. A process that still runs is stopped next tick."""
    from rules import blocked
    if not (st.get('blocked_by') and st.get('resume_step')):
        st['resume_step'] = st['step']
    st.pop('waiting_quota', None)
    stopped = _stop_step(st)
    state = _pred_state(pred)
    blocked.mark(st, 'chain_unmerged' if state == 'unmerged' else 'chain_parked', {'after': pred}, now)
    R._note(st, 'chain-block', reason, now)
    R.save(st)
    return R._act(st, 'block', reason if stopped else f'{reason}; waiting for the running step to stop')

def block_running_followers(qid, tasks, why, now=None):
    """The predecessor was undone after its merge (deploy or verify failed): stop its followers that have started but are not merged
    (chain_block). Returns the actions for the log."""
    out = []
    for i in sorted(_descendants(qid, tasks)):
        st = R.load(i)
        if not st or st.get("step") not in PRE_MERGE:
            continue
        out.append(chain_block(st, qid, f'chain predecessor {qid} was rolled back after landing ({why[:200]}); '
                                        f'stopped at {st["step"]} so it does not build on a reverted change', now))
    return out

park_running_followers = block_running_followers    # old name

def _chain_wait(st, now):
    """A card held by chain_block. Predecessor not merged: wait, and keep the reason up to date. Merged and a slot free: merge main into the
    branch and go on at resume_step (from scope if it was in test, review or merge). None = the chain does not hold this card."""
    from rules import blocked
    cur = st.get('blocked_by') or {}
    if cur.get('code') not in CHAIN_CODES:
        return None
    pred = (cur.get('params') or {}).get('after')
    if not _stop_step(st):
        return R._act(st, 'wait', f'chain predecessor {pred} is not merged; waiting for the running step to stop')
    state = _pred_state(pred)
    if state != 'merged':
        code = 'chain_parked' if state == 'parked' else 'chain_unmerged'
        if code != cur['code']:
            blocked.mark(st, code, {'after': pred}, now)
        R.save(st)
        return R._act(st, 'wait', f'waiting on {pred} to merge (now {state})')
    resume = st.get('resume_step') or st['step']
    if R.ROOM is not None and not R.ROOM(st):
        R.save(st)
        return R._act(st, 'wait', f'{cur["code"]} cleared; waiting for a free slot to resume at {resume}')
    blocked.clear(st, now)
    st.pop('resume_step', None)
    st['step'] = resume
    if st.get('wt') and resume in REBUILT_FROM_SCOPE:   # with main merged in, the branch is as good as rebuilt: go to scope
        st['step'] = R.next_step({**st, 'step': 'build'}, 'ok')
    if st.get('wt') and (m := R.outside.merge_main(st, (R._rgit(st, 'rev-parse', 'HEAD') or '').strip(), f' after chain predecessor {pred} merged')):
        fork, n, ok, conflicts, mr = m
        if not ok:
            return R.park(st, f'merge failed: syncing main into the branch after chain predecessor {pred} merged conflicts in '
                            + (", ".join(conflicts) or f'unknown files (git: {R._git_why(mr)})'), now)
        R._note(st, 'sync-main', f'{fork[:12]} -> {n} commit(s); chain predecessor {pred} merged', now)
    R.save(st)
    return R._act(st, 'advance', f'chain predecessor {pred} merged; resuming at {st["step"]}')

def rolled_back(a):
    """Cards that this action undid after a merge: its own card, and those undone together with it by the same deploy."""
    return ([a['id']] if a.get('rolled_back') else []) + [i for i in a.get('also_rolled_back') or [] if i != a.get('id')]

def chain_after_advance(acts, tasks, now=None):
    """After a tick moved the cards: (ids parked or undone, actions on their followers). Only an undone merge stops followers that have started;
    queued ones are marked by decide(). An error in one card does not stop the tick."""
    parked_now, out = set(), []
    for a in list(acts):
        if a.get('action') == 'park' and not a.get('needs_owner'):
            parked_now.add(a['id'])
        for r in rolled_back(a):
            parked_now.add(r)
            try:
                out += R.block_running_followers(r, tasks, a.get('reason') or '', now)
            except Exception as e:
                print(f'block running chain followers of {r} failed: {e}', file=sys.stderr)
    return parked_now, out
