"""Steps of the goal-plan kind: plan, check-plan, approve, spawn. They plan the next step of a goal. plan uses launch / redo / poll of plan_kind
with its own prompt; check-plan calls goals_plan.check_plan; approve follows the approval mode of the goal and is never skipped; spawn saves
the waiting items and opens the approved ones (goals_plan.record, apply_approval). goals_plan.start_run opens the card. See
docs/quest-kinds.md#the-goal-plan-pipeline."""
import importlib

import quest_runner as R
from steps import plan_kind as P

WHO = 'scheduler: goal plan'
# Loaded when used: goals_plan and goals_files are not part of the exported engine (engine-files.json), because only the main install plans goals
_mod = importlib.import_module


def cut(text, cap):
    """The text, cut to at most cap tokens (estimate of goals.tokens)."""
    import goals
    text = str(text or '')
    while text and (n := goals.tokens(text)) > cap:
        text = text[:max(0, int(len(text) * cap / n) - 1)]
    return text


def newest(rows, cap):
    """rows (oldest first) as many as fit in cap tokens together: the oldest are left out whole, so that no id of a card is cut in two, and a first
    row says how many. The newest stays, cut when it is too long alone."""
    import goals
    size = lambda x: goals.tokens(x + ', ')  # noqa: E731  the caller joins with this or a new line
    said = '({} older left out)'
    total, n = sum(map(size, rows)), 0
    while n < len(rows) - 1 and total > cap - (size(said.format(n)) if n else 0):
        total -= size(rows[n])
        n += 1
    keep = rows[n:]
    if len(keep) == 1:
        keep = [cut(keep[0], cap - (size(said.format(n)) if n else 0))]
    return ([said.format(n)] if n else []) + keep


SAID = 40                                               # tokens kept free for the line that says what memory_text left out
LEAST = 20                                              # tokens an entry keeps when memory_text shortens it: enough to say what it is about


def level(sizes, room):
    """The largest size an entry may have so that all fit in room together, when only the longer ones are shortened."""
    for i, size in enumerate(sorted(sizes)):
        if size > (share := room // (len(sizes) - i)):
            return share
        room -= size
    return max(sizes, default=0)


def memory_text(mem, per, cap):
    """Notes, decisions and what is ruled out, each entry within per tokens and all within cap. Too much: the oldest decisions go first, down to a
    quarter of cap; then the oldest notes, then more decisions. The newest decision and all that is ruled out stay: the longest of them are
    shortened. Only when not even LEAST tokens are left for each, the oldest of what is ruled out go."""
    import goals
    size = lambda x: goals.tokens(x + '\n')  # noqa: E731
    rows = {'notes': [cut(f'- {s["topic"]}: {s["text"]}', per) for s in mem.get('summaries', [])],          # the limit counts the topic too
            **{k: [cut(f'- {k.replace("_", " ")}: {d["title"]} — {d["words"]}', per) for d in mem.get(k, [])] for k in ('decided', 'not_doing')}}
    text = lambda: '\n'.join(r for part in rows.values() for r in part)  # noqa: E731
    if goals.tokens(text()) <= cap:
        return text()
    room = cap - SAID
    total, left = sum(size(r) for part in rows.values() for r in part), dict.fromkeys(rows, 0)
    for kind, floor, last in (('decided', cap // 4, 1), ('notes', 0, 0), ('decided', 0, 1)):
        part, n = [size(r) for r in rows[kind]], 0
        have = sum(part)
        while total > room and len(part) - n > last and have - part[n] >= floor:
            total, have, n = total - part[n], have - part[n], n + 1
        rows[kind], left[kind] = rows[kind][n:], left[kind] + n
    if total > room:                                    # the newest decision and what is ruled out are too long together
        newest_one, ruled = [size(r) for r in rows['decided']], [size(r) for r in rows['not_doing']]
        while (most := level(newest_one + ruled, room)) < LEAST and len(ruled) > 1:
            ruled.pop(0)
        left['not_doing'] = len(rows['not_doing']) - len(ruled)
        rows['not_doing'] = rows['not_doing'][left['not_doing']:]
        rows = {k: [r if size(r) <= most else cut(r, most - 1) for r in part] for k, part in rows.items()}
    names = (('decided', 'decisions'), ('notes', 'notes'), ('not_doing', 'entries of not doing'))
    said = ', '.join(f'{left[k]} older {name}' for k, name in names if left[k])
    return (f'(left out for lack of room: {said})\n' if said else '') + text()


def inputs(gid, backlog=None):
    """What the planner gets: {name: text}, each cut to the limits of the goal: background, instructions, file_list, and 'summary' for each
    memory entry and each milestone line. The whole memory counts as background (memory_text). Each card stands behind its id: a draft names it in after."""
    import goals
    g = goals.read(gid)
    lim, mem = {**goals.LIMITS, **(g['goal'].get('limits') or {})}, g['memory']
    per = lim['summary']
    prog = goals.progress(gid, backlog)
    card = lambda c: f'{c["id"]} {c["title"]} [{c["state"]}]'  # noqa: E731

    def mile(i, m):
        tail = f' — {m["state"]}; cards: '
        head = f'{i}. ' + cut(f'{m["name"]} ({m["short"]})', per - (60 if m['cards'] else 20)) + tail
        return head + (', '.join(newest([card(c) for c in m['cards']], per - goals.tokens(head))) or 'none')
    miles = [mile(i, m) for i, m in enumerate(prog['milestones'])]
    plans = {t.get('id') for t in (_mod('nightly').rjson(str(backlog or _mod('nightly').BACKLOG)) or {}).get('tasks', []) if t.get('kind') == 'goal-plan'}
    loose = [cut(f'- {card(c)}', per) for c in prog['unassigned'] if c['id'] not in plans]   # finished cards count too
    wait = [cut(f'- {w["type"]}: ' + str(next(w['item'][k] for k in ('title', 'text', 'name', 'action') if w['item'].get(k))), per)
            for w in _mod('goals_plan').waiting(gid)]
    miles += ['\n'.join([title, *reversed(newest(rows, lim['background'] - goals.tokens(title + '\n')))]) for title, rows in (
        ('Cards without a milestone (newest first; do not propose them again):', loose),
        ('Already proposed and waiting for the owner (do not propose them again):', wait)) if rows]
    goal = g['goal']                                                    # a goal made from one sentence has only a name and a purpose
    head = cut(f'name: {goal.get("name") or gid}\npurpose: {goal.get("purpose") or goal.get("name") or "(none)"}'
               + (f'\nproject: {goal["project"]} (allowed_paths are relative to its repository, the folder you read)' if goal.get('project') else ''), lim['background'])
    return {'goal': head, 'background': cut(mem.get('background'), lim['background']), 'instructions': cut(g['instructions'], lim['instructions']),
            'memory': memory_text(mem, per, lim['background']),
            'milestones': f'{prog["done"]}/{prog["total"]} done, {prog["waiting"]} card(s) waiting\n' + '\n'.join(miles),
            'files': _mod('goals_files').file_list(gid)}


def plan_prompt(task, st):
    import goals, requests
    gid, words = task['goal'], R.language.prompts(R.language.work_language(task))
    parts = inputs(gid, P._backlog())
    st['goal_miles'] = [[m.get('name'), m.get('short')] for m in goals.milestones_of(gid) or []]   # positions in the plan refer to this list
    st['goal_inputs'] = {k: goals.tokens(v) for k, v in parts.items()}        # only token counts: the texts themselves stay out of git
    lines = [f'你是目標 {gid} 的規劃者(QUEST {task["id"]},只讀;不要改任何檔案、不要開工)。依下面的目標資料提出下一步。',
             *[f'## {k}\n{v or "(none)"}' for k, v in parts.items()],
             '只回一個 JSON 物件,鍵只有 questions、drafts、milestones(格式 = orchestration/schemas/goal-plan.jsonschema 的 $defs/plan):',
             'questions:[{text, options(2-4 個)}] 只問主人才能決定的事;drafts:[{title, kind, why, what, estimate(例 "$0.50"), '
             'contract: {done_when, allowed_paths, verify}, after: [], milestone(可省)}];milestones:[{action: add|reorder|mark, reason, …}]。'
             f'草稿最多 {R.PLAN_MAX_CARDS} 張,不要重提 Backlog 已有的卡或記憶裡不做的事;核准方式由目標設定決定。',
             words['goal_after'], requests.never_rule(words),
             '最後輸出一個 JSON 區塊,前後各一行標記:', 'PLAN_BEGIN', '{"questions": [], "drafts": [], "milestones": []}', 'PLAN_END',
             R.guarded_words_rule(), *R.owner_words(task)]
    if st.get('fail'):
        lines += ['', f'這是第 {st["round"]} 次規劃。上一次沒過的原因:', st['fail']]
    body = '\n'.join(lines) + '\n'
    return R.safe_title(task['id'], f'QUEST {task["id"]} goal plan', body) + '\n' + body


P.PROMPTS['goal-plan'] = plan_prompt


def checked(st, task, now):
    """Draft -> (kept, dropped). A text that is no plan at all raises SettingsError."""
    import goals, nightly
    gp, gid = _mod('goals_plan'), task['goal']
    tasks = (nightly.rjson(P._backlog()) or {}).get('tasks', [])
    kept, dropped = gp.parse(st.get('draft') or '', len(goals.milestones_of(gid) or []), {t.get('id') for t in tasks})
    return gp.check_plan(kept, dropped, tasks, gp._doc(gid).get('_discarded', []), now, root=gp.project_root(gid),
                         waiting=gp.waiting(gid), miles=goals.milestones_of(gid) or [])


def _step_plan(st, task, cfg, quota_ok, now):
    """The plan step of plan_kind; with the goal off it does not start and stops a running one (as a build). A finished plan is taken: paid."""
    done = st.get('pid') and R._rc(st) == 0 and R.PLAN_RE.search(R._tail(st['log'], R.ALL_LINES))
    return (None if done else _goal_wait(st, task, cfg, quota_ok, now)) or P._step_plan(st, task, cfg, quota_ok, now)


def _step_check(st, task, cfg, quota_ok, now):
    import config_store as cs
    if w := _goal_wait(st, task, cfg, quota_ok, now):   # a bad plan is made again and costs again: with the goal off, wait first
        return w
    try:
        _mod('goals_plan').project_root(task['goal'])
    except cs.SettingsError as e:               # the goal's project was removed meanwhile: planning again cannot cure that
        return R.park(st, e.errors[0]['message'], now)
    try:
        kept, dropped = checked(st, task, now)
    except cs.SettingsError as e:
        return P._redo(st, task, cfg, f'the planner did not return a structured goal plan: {e.errors[0]["message"]}', now, edge='retry')
    st.update(step=R.next_step(st, 'ok'), checked={'kept': {k: len(v) for k, v in kept.items()}, 'dropped': len(dropped)})
    R.save(st)
    return R._act(st, 'advance', f'check-plan kept {sum(st["checked"]["kept"].values())} item(s), dropped {len(dropped)}')


def _review(st, task, now):
    """Approval mode 'model': another vendor reviews the plan, read-only and in its own process, with the review functions of rules/proposals.
    False = still running. True = the result is in st['approval']: vendor and verdict, or 'owner' = why the owner has to decide everything."""
    import goals
    from rules import proposals
    ap = st['approval']
    if ap.get('owner') or ap.get('verdict'):
        return True
    if not ap.get('log'):
        pseudo = {'id': f'goal-plan-{st["id"]}', 'kind': 'plan', 'proposed_by': (st.get('built_by') or ['scheduler'])[0], 'evidence': st.get('draft')}
        if (v := proposals._review_vendor(pseudo)) is None:
            ap['owner'] = 'model: no reviewer from another vendor family'
        elif not goals.vendor_allowed(task['goal'], v)[0]:
            ap['owner'] = f'model: reviewer {v} is outside the goal\'s data boundary'
        else:
            body = (f'goal plan {st["id"]} review\nRead-only review of a proposed plan for goal {task["goal"]}; edit nothing. '
                    f'{proposals.VERDICT_ASK}\n{st.get("draft") or ""}\n')
            ap.update(vendor=v, **proposals._review_launch(pseudo, v, request=st['id'], body=body))   # the cost of the review counts for this card
            R._note(st, 'review-launch', f'goal plan review by {v}', now, agent=v)
        R.save(st)
        return bool(ap.get('owner'))
    if (verdict := proposals._review_poll(ap)) is None:
        return False
    ap['verdict'] = verdict
    R.save(st)
    return True


def _goal_wait(st, task, cfg, quota_ok, now):
    """Goal or main switch off: mark goal_off / goal_budget and wait (as build and review do, without a slot); switched on it goes on from here.
    No park: nobody rescues a parked planning card, and until it ends the goal does not plan again (no automatic start, 409 by hand)."""
    import goals
    if goals.hold(task) or (st.get('blocked_by') or {}).get('code') in ('goal_off', 'goal_budget'):
        if w := R._resume_or_wait_quota(st, quota_ok, now, task, cfg):
            return w
        R.save(st)                              # save the release: later steps (waiting for a review) may return without saving, and it would repeat
    return None


def _step_approve(st, task, cfg, quota_ok, now):
    """Applies the approval mode of the goal (guarded / manual / auto / model); an approval holds for the hash of this draft. Off: _goal_wait.
    model: first wait for the review by another vendor (_review), then spawn opens cards by its verdict; no review: the owner decides all."""
    import goals
    if w := _goal_wait(st, task, cfg, quota_ok, now):
        return w
    mode, h = goals.read(task['goal'])['goal'].get('approval') or 'guarded', P.draft_hash(st)
    if (st.get('approval') or {}).get('drafts') != h or st['approval'].get('mode') != mode:
        st['approval'] = {'mode': mode, 'drafts': h}
    if mode == 'model' and not _review(st, task, now):
        return None
    st.update(step=R.next_step(st, 'approved'), approved_by=f'goal approval {mode}', approved_hash=h)
    R._note(st, 'approved', f'goal approval {mode}', now)
    R.save(st)
    return R._act(st, 'advance', f'goal approval mode {mode}')


def reviewer(st):
    """The reviewer for apply_approval: (vendor, fn(item)): plan accepted = every item approved, else the owner decides. None without a review."""
    ap = st.get('approval') or {}
    if not (ap.get('vendor') and ap.get('verdict')):
        return None
    return ap['vendor'], lambda w: 'approve' if ap['verdict'] == 'APPROVE' else f'reviewer {ap["vendor"]}: {ap["verdict"]}'


def _cost(st, now):
    try:
        import quest_ledger
        return float(quest_ledger.so_far(st['id'], st, quest_ledger.STATE, now).get('equiv_usd_total') or 0)
    except Exception:                           # save the plan even without a cost
        return 0.0


def remap(raw, snap, miles):
    """Milestone places in a plan are those of the planning time (snap = [[name, short], …]); turn them into the present ones (miles) by name.
    Drafts get the name (for open_draft). mark / reorder not found, and places that never existed, become invalid: record drops them."""
    import json
    try:
        plan = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return raw
    if not isinstance(plan, dict) or snap is None:
        return raw
    now_at = {(m.get('name'), m.get('short')): i for i, m in enumerate(miles)}
    pos = lambda i: now_at.get(tuple(snap[i]), len(miles)) if isinstance(i, int) and 0 <= i < len(snap) else len(miles)  # noqa: E731
    out = {**plan}
    if isinstance(plan.get('drafts'), list):
        out['drafts'] = [{**d, 'milestone': snap[d['milestone']][0] if 0 <= d['milestone'] < len(snap) else len(miles)}
                         if isinstance(d, dict) and isinstance(d.get('milestone'), int) else d for d in plan['drafts']]
    if isinstance(plan.get('milestones'), list):
        out['milestones'] = [{**m, 'index': pos(m['index'])} if isinstance(m, dict) and m.get('action') == 'mark' and 'index' in m else
                             {**m, 'order': [pos(o) for o in m['order']]}
                             if isinstance(m, dict) and m.get('action') == 'reorder' and isinstance(m.get('order'), list) else m
                             for m in plan['milestones']]
    return json.dumps(out, ensure_ascii=False)


def _step_spawn(st, task, cfg, quota_ok, now):
    """Save the waiting items (goals_plan.record; run id = card id, so a restart does not save twice), then open the approved ones
    (apply_approval). Goal or main switch off after the approval: wait until it is on again; nothing is saved or opened meanwhile."""
    import config_store as cs, goals
    gp = _mod('goals_plan')
    if not P.approved(st):
        return R.park(st, 'spawn refused: the current drafts carry no approval', now)
    if w := _goal_wait(st, task, cfg, quota_ok, now):
        return w
    gid, why = task['goal'], f'plan run {st["id"]}'
    planner, agreed = (st.get('built_by') or [None])[0], st['approval']['mode']
    now_mode = goals.read(gid)['goal'].get('approval') or 'guarded'
    mode = agreed if now_mode == agreed else 'manual'   # the owner changed the mode after the approval: the owner decides
    try:
        if not st.get('goal_run'):
            raw = remap(st['draft'], st.get('goal_miles'), goals.milestones_of(gid) or [])
            st['goal_run'] = gp.record(gid, raw, task.get('trigger') or 'manual', st.get('goal_inputs') or {}, _cost(st, now),
                                       WHO, why, now=now, backlog=P._backlog(), run_id=st['id'])['id']
            R.save(st)
        rows = gp.apply_approval(gid, st['goal_run'], WHO, why, planner=planner, reviewer=reviewer(st),
                                 backlog=P._backlog(), now=now, mode=mode)
    except (OSError, ValueError, KeyError, cs.SettingsError) as e:
        return R.park(st, f'spawn failed: {e}'[:800], now)
    opened = sum(r['result'] == 'opened' for r in rows)
    st.update(step=R.next_step(st, 'ok'), spawned=[r['item'] for r in rows if r['result'] == 'opened'])
    changed = f'; approval changed {agreed} -> {now_mode} after approve' if now_mode != agreed else ''
    summary = f'scheduler: goal plan run {st["goal_run"]} ({mode}{changed}): {opened} opened, {len(rows) - opened} waiting for the owner'
    R._close(st, 'done', 'done', summary, now)
    return R._act(st, 'close', summary)


STEPS = {'plan': _step_plan, 'check-plan': _step_check, 'approve': _step_approve, 'spawn': _step_spawn}
