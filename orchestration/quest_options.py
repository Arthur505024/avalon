"""What a card waiting for the owner offers now: codes only, the page has the sentences (docs/quest-actions.md).
Never widen: PARAMS keys only, RESUME_STEPS only, and choose applies only what this offers at that moment."""
import owner_wait

RESUME_STEPS = ('plan', 'build', 'scope')
PARAMS = {'step', 'cause', 'fresh', 'builder', 'after', 'confirmation', 'child'}
# park cause (quest_runner.CAUSES) -> (resume step, resume cause code for rescue.resume); None = resuming as is will not help
BY_CAUSE = {'test_fail': ('scope', 'flaky_check'), 'test_timeout': ('scope', 'flaky_check'), 'timeout': ('scope', 'flaky_check'), 'reviewer_failure': ('scope', 'flaky_check'),
            'crash': ('build', 'flaky_check'), 'quota': ('scope', 'quota_window'), 'merge_conflict': ('build', 'main_moved'),
            'other': ('build', 'owner_request'), 'review_reject': None, 'guard': None}
NEW_BUILDER = ('test_fail', 'review_reject', 'crash', 'guard', 'other')


def _opt(code, consequence, default=False, **params):
    immediate = consequence in ('marks_confirmed', 'card_cancelled', 'opens_talk', 'drops_wait', 'back_to_queue', 'restores_card', 'parks_card', 'back_to_children')
    return {'id': code + ''.join(f':{params[k]}' for k in sorted(params)), 'code': code, 'params': params,
            'consequence': consequence, 'est_cost_usd': 0 if immediate else None,
            'est_minutes': 0 if immediate else None, 'default': default}


def safe(opt):
    """Never widen: known keys only; resume steps after which scope, test and review still run."""
    p = opt.get('params') or {}
    return set(p) <= PARAMS and p.get('step', 'scope') in RESUME_STEPS


def waiting_for(task, run, where):
    """Return the current wait (confirm, owner, paused or parked), if there is one."""
    import quest_requests
    import scheduler
    task, run = task or {}, run or {}
    if task.get('status') == 'done':
        return {'kind': 'confirm', 'step': 'live'} if quest_requests.owner_actions(task, where)['can_confirm'] else None
    if wait_step := owner_wait.pending_step(run, where):
        return {'kind': 'confirm', 'step': 'deploy'} if wait_step == 'confirm' else {'kind': 'owner', 'step': wait_step}
    parked_run = where == 'parked' and task.get('status') != 'todo'
    if task.get('status') == 'paused' or scheduler._quest_state(task) in ('parked', 'failed', 'broken') or scheduler.is_paused(task) or parked_run:
        if task.get('paused_by') or scheduler._owner_paused(task) or str(task.get('paused_reason') or '').lower().startswith('paused by'):
            pr = task.get('paused_reason')
            return {'kind': 'paused', 'by': task.get('paused_by') or (pr.get('owner') if isinstance(pr, dict) else None)}
        import quest_runner
        park = next((h for h in reversed(run.get('history') or []) if isinstance(h, dict) and h.get('event') == 'park'), {})
        cause = park.get('cause') or quest_runner.failure_cause(park.get('detail') or str(task.get('paused_reason') or ''))[0]
        return {'kind': 'parked', 'cause': cause}
    if where != 'running' and quest_requests.awaits_owner(task):
        return {'kind': 'confirm', 'step': 'owner'}
    return None


def _resume_step(run, step):
    """Never later than where the card had got: a card parked in plan or build has no branch to scope yet."""
    seen = [h.get('step') for h in (run or {}).get('history') or [] if isinstance(h, dict) and h.get('step') in RESUME_STEPS]
    if seen and seen[-1] == 'plan':
        return 'plan'
    if not seen or not (run or {}).get('wt'):
        return 'build'
    return min(step, seen[-1], key=RESUME_STEPS.index)


def _other_builder(task, run, cfg):
    import goals
    import quest_runner
    run, cfg = run or {}, cfg or {}
    seen = [h['agent'] for h in run.get('history') or [] if isinstance(h, dict) and h.get('agent')]   # a planner is in history only
    previous = (run.get('built_by') or seen[-1:] or run.get('crew') or [run.get('agent')])[0]
    gid = goals.goal_of(task)
    return next((v for v in quest_runner._ladder(cfg)['vendors'] if v != previous and quest_runner._can_work(v) and quest_runner._ranked(v, cfg)
                 and (not gid or goals.vendor_allowed(gid, v)[0])), None)


def options(task, run, where, cfg=None, tasks=None):
    wait, task, out = waiting_for(task, run, where), task or {}, []
    if not wait or wait['kind'] == 'owner':
        return []
    import quest_runner
    local_run = where == 'parked' and not (task.get('env') or (run or {}).get('env') or quest_runner.read_proposal(task))
    if wait['kind'] == 'confirm':
        phase = wait['step']
        out = [_opt('confirm', 'deploys' if phase == 'deploy' else 'marks_confirmed', default=True, confirmation=phase)]
        if phase != 'live':
            out.append(_opt('reject', 'reverts_merge' if phase == 'deploy' else 'parks_card', confirmation=phase))
        out += [_opt('send_back', 'reverts_merge' if phase == 'deploy' else 'requeued_with_words', confirmation=phase)]
    elif wait['kind'] in ('paused', 'parked') and (cid := cancelled_child(task, tasks or {})) is not None:
        # a mothership paused (by a cancel request) or parked (by its run) because a child was cancelled: drop that child and keep waiting, or cancel the whole mothership
        # (once replaced but still paused, e.g. its run record could not be resumed: only the replacement retry and cancel)
        replaced = bool(_replaced_by(task, tasks or {}))
        out = [_opt('detach_cancelled', 'back_to_children', default=True, child=cid)] if cid and not replaced else []
        out += [_opt('add_replacement', 'back_to_children', default=not out, child=_cancelled_id(task, tasks or {})),
                _opt('cancel', 'card_cancelled')]
    elif wait['kind'] == 'paused':
        step = {'step': _resume_step(run, 'scope'), 'cause': 'owner_request'} if local_run else {}
        out = [_opt('resume', 'reruns_from_step' if step else 'back_to_queue', default=True, **step), _opt('cancel', 'card_cancelled')]
    else:
        cause = wait['cause']
        plan = BY_CAUSE.get(cause, BY_CAUSE['other'])
        if plan and local_run:
            out.append(_opt('resume', 'reruns_from_step', step=_resume_step(run, plan[0]), cause=plan[1]))
        elif not local_run and not str(task.get('paused_reason') or '').startswith('chain predecessor'):
            out.append(_opt('resume', 'back_to_queue'))
        if local_run and cause in NEW_BUILDER and (b := _other_builder(task, run, cfg)):
            out.append(_opt('retry_other_builder', 'new_builder_round1', step=_resume_step(run, 'build'), fresh=True, builder=b))
        out += [_opt('remove_dependency', 'drops_wait', after=d) for d in task.get('after') or []
                if (tasks or {}).get(d, {}).get('status') != 'done' or (tasks or {}).get(d, {}).get('closed_as')]
        out += [_opt('edit_contract', 'opens_talk'), _opt('cancel', 'card_cancelled')]
        out[0]['default'] = True
    return [o for o in out if safe(o)]


def _cfg():
    try:
        return __import__('scheduler').load_config()
    except Exception:
        return {}


def children(qid, tasks):
    listed = (tasks.get(qid) or {}).get('children') or []
    return [i for i, child in tasks.items() if child.get('parent') == qid
            or i in listed and not (child.get('parent') or child.get('detached_from'))]


def _replaced_by(task, tasks, cid=None):
    """The child in the plan that replaces the cancelled child `cid` (default: the one named by the pause); else None."""
    reason = str(task.get('paused_reason') or '')
    cid = cid if cid is not None else (reason[len('child cancelled: '):].split() or [''])[0] if reason.startswith('child cancelled: ') else ''
    return next((k for k in task.get('children') or [] if cid and (tasks.get(k) or {}).get('replaces') == cid), None)


def _cancelled_id(task, tasks):
    """The cancelled child named by a 'child cancelled: <id>' pause when it is still in the plan (or already replaced
    there while the mothership stays paused, so the replacement can be retried); else None."""
    reason = str(task.get('paused_reason') or '')
    if not reason.startswith('child cancelled: '):
        return None
    cid = reason[len('child cancelled: '):].split()[0] if reason[len('child cancelled: '):].strip() else ''
    if (cid not in (task.get('children') or []) and not _replaced_by(task, tasks, cid)) or (tasks.get(cid) or {}).get('closed_as') != 'cancelled':
        return None
    return cid


def cancelled_child(task, tasks):
    """Paused for 'child cancelled: <id>': that id when other open or done children remain, '' when none remain; else None."""
    cid, kids = _cancelled_id(task, tasks), task.get('children') or []
    if cid is None:
        return None
    rest = [k for k in kids if k != cid and k in tasks and (tasks[k].get('closed_as') or 'done') not in ('cancelled', 'merged_into')]
    return cid if rest else ''


def cancellable(task):
    return (task.get('closed_as') not in ('cancelled', 'merged_into')
            and (task.get('status') != 'done' or task.get('closed_as') in ('expired', 'superseded')))


def for_card(qid, state_dir, task, tasks=None, cfg=None, now=None):
    import time
    import quest_detail
    import quest_requests
    where, run = quest_detail._run(state_dir, qid)
    wait = waiting_for(task, run, where)
    pending = owner_wait.pending_step(run or {}, where)
    if pending == 'confirm' and owner_wait.answered(state_dir, qid):
        return {'waiting_for': None, 'options': []}
    out = {'waiting_for': wait, 'options': options(task, run, where, _cfg() if cfg is None else cfg, tasks)}
    mark = task.get('cancelled') or {}
    if task.get('closed_as') == 'cancelled' and mark:
        until = (mark.get('at') or 0) + quest_requests.UNDO_CANCEL_S
        out['cancellation'] = {'by': mark.get('by'), 'at': mark.get('at'), 'reason': quest_detail._line(mark.get('reason')),
                               'undo_until': until, 'parent': mark.get('parent')}
        if not mark.get('parent') and (time.time() if now is None else now) <= until:
            out['options'].append(_opt('undo_cancel', 'restores_card'))
    if not pending and cancellable(task) and (where != 'running' or run.get('step') not in quest_requests.AFTER_MERGE):
        out['cancel_children'] = list(quest_requests.CHILDREN) if children(qid, tasks or {}) else []
        if not any(o['code'] == 'cancel' for o in out['options']):
            out['options'].append(_opt('cancel', 'card_cancelled'))
    return out


def annotate(board, state_dir, backlog_path):
    """Board data: every card that waits for the owner gets waiting_for and options (one Backlog read)."""
    data = __import__('quest_detail')._read_json(backlog_path)
    tasks, cfg = {t.get('id'): t for t in (data.get('tasks') or [] if isinstance(data, dict) else []) if isinstance(t, dict)}, _cfg()
    for lane in board.get('lanes', {}).values():
        for card in (c for c in (lane if isinstance(lane, list) else []) if isinstance(c, dict) and c.get('id') in tasks):
            card.update(for_card(card['id'], state_dir, tasks[card['id']], tasks, cfg))
