"""Steps of the plan kind: plan, check-plan, approve, spawn. It reads, changes nothing, and proposes a set of independent cards.
The approval follows approval_mode of rules/proposals.py and is never skipped. Runner names are written R.<name> (docs/quest-kinds.md).
The plan step of a mothership is another one: the runner looks here first, by (kind, step)."""
import contextlib, fcntl, hashlib, json, os, re, time
import quest_runner as R

DECIDED = ('approve', 'reject')
PROMPTS = {}                                    # kind -> prompt function(task, st); none = plan_prompt


def plan_prompt(task, st):
    c, work = task.get('contract') or {}, R.language.work_language(task)
    t = R.language.prompts(work)
    lines = [t['plan_kind'].format(id=task['id'], title=R._q(task, task.get('title')), note=R._q(task, task.get('note')), done=R._q(task, c.get('done_when')),
                                   n=R.PLAN_MAX_CARDS, brief=R.language.child_brief_line(work, R.language.interface_language())), 'PLAN_BEGIN', '{"cards": [{"title": "...", "grade": "simple", "done_when": "...", '
             '"allowed_paths": ["..."], "verify": "...", "max_diff_lines": 100, '
             '"brief": {"what": "...", "why": "...", "steps": ["...", "...", "..."], "see": ["..."], "scope": "..."}}]}', 'PLAN_END', R.guarded_words_rule(work), *R.owner_words(task)]
    if st.get('fail'):
        lines += ['', t['plan_again'].format(n=st['round']), st['fail']]
    body = '\n'.join(lines) + '\n'
    return R.safe_title(task['id'], f'QUEST {task["id"]} plan', body) + '\n' + body


def launch_plan(st, task, cfg, now, crew=None, edge=None):
    if edge:
        st['step'] = R.next_step(st, edge)
    crew = crew or st.get('built_by')
    if crew and not _vendor_ok(task, crew[0]):      # the goal no longer allows the last vendor: pick another
        R._note(st, 'goal_vendor', f'goal_vendor_not_allowed: {crew[0]} no longer allowed; picking again', now)
        crew = None
    agent, model = st['built_by'] = list(crew or R._impl(st, task, cfg))
    if not agent or not _vendor_ok(task, agent):
        return R.park(st, 'goal_vendor_not_allowed: no planner inside the goal\'s data boundary', now)
    cmd = [R.DISPATCH, 'ask', agent, '--from', 'scheduler', '--mode', 'read', '--kind', 'plan', '--request', st['id'],
           *(['--model', model] if model else []), *R._effort(st), '--dir', R._repo(st),
           '--timeout', str(R._plan_limit(cfg)), '--title-stdin', '--', '-']
    R.launch(st, cmd, PROMPTS.get(st.get('kind'), plan_prompt)(task, st), now=now)
    R._note(st, 'plan-launch', f'{agent} {model}', now, agent=agent)
    R.save(st)
    return R._act(st, 'advance' if edge else 'start', f'plan-kind planner launched by {agent} (round {st["round"]})')


def _vendor_ok(task, vendor):
    """May this vendor see the data of the card's goal? Yes without a goal. Asked before every start: the owner may change it."""
    import goals
    gid = goals.goal_of(task or {})
    return not gid or goals.vendor_allowed(gid, vendor)[0]


def _redo(st, task, cfg, why, now, edge=None):
    st['pid'], st['round'] = None, st['round'] + 1
    if st['round'] > st['max_rounds']:
        return R.park(st, f'{st["step"]} still failing after {st["max_rounds"]} round(s): {why}'[:800], now)
    st['fail'] = why[-1500:]
    R._note(st, 'retry', why.splitlines()[0][:300], now)
    return launch_plan(st, task, cfg, now, edge=edge)


def _step_plan(st, task, cfg, quota_ok, now):
    if not st.get('pid'):
        return launch_plan(st, task, cfg, now)
    if (rc := R.poll(st, R._plan_limit(cfg) + R.GRACE_S, now)) is None:
        return None
    found = R.PLAN_RE.findall(R._tail(st['log'], R.ALL_LINES))
    if rc != 0 or not found:
        return _redo(st, task, cfg, f'planner gave no PLAN block (exit {rc})', now)
    st.update(pid=None, draft=found[-1], step=R.next_step(st, 'ok'))
    for k in ('approved_by', 'approved_hash', 'approval'):     # new draft: the old approval is void
        st.pop(k, None)
    R.save(st)
    return R._act(st, 'advance', 'plan drafted; checking the proposed cards')


def _backlog():
    import nightly
    return R.BACKLOG or nightly.BACKLOG


def _norm(s):
    return re.sub(r'\s+', ' ', str(s or '')).strip().lower()


def _existing_titles(tasks, plan_id):
    # Only cards already spawned by this plan are exempt, so a rerun can finish.
    return {_norm(t.get('title')) for t in tasks if t.get('planned_by') != plan_id}


def problems(st, task, cfg):
    """Draft -> (cards, problems): contracts complete, no locked files, not too many cards, no title twice, and requests.problems()."""
    import brief, nightly, requests
    cards, err = R.parse_plan(f'PLAN_BEGIN\n{st.get("draft") or ""}\nPLAN_END', task, cfg)
    if err:
        return None, [err]
    tasks = (nightly.rjson(_backlog()) or {}).get('tasks', [])
    have = _existing_titles(tasks, st['id'])
    out, seen = [], set()
    for i, c in enumerate(cards, 1):
        if (n := _norm(c['title'])) in have or n in seen:
            out.append(f'card {i}: duplicates an existing card ({c["title"][:80]})')
        seen.add(n)
        root = R._repo(st)
        if c.get('project') is not None:        # the draft names a project itself: its paths are checked there
            try:
                root = requests._root(str(c['project']) or '?')
            except ValueError as e:
                out.append(f'card {i}: {e}')
                continue
        if not brief.ok_for_gate(c):            # the start gate wants 'what' and 'see' in the brief
            out.append(f'card {i}: brief missing (needs what and see)')
        out += [f'card {i}: {e["path"]}: {e["message"]}' for e in requests.problems(
            brief=c.get('brief'), allowed_paths=c['allowed_paths'], title=c['title'], done_when=c['done_when'], root=root)]
    return cards, out


def _step_check(st, task, cfg, quota_ok, now):
    _, probs = problems(st, task, cfg)
    if probs:
        return _redo(st, task, cfg, 'check-plan found problems:\n' + '\n'.join(probs[:20]), now, edge='retry')
    st['step'] = R.next_step(st, 'ok')
    R.save(st)
    return R._act(st, 'advance', 'check-plan passed; waiting for approval')


def decision_path(qid):
    return os.path.join(R.state_dir('plan-approvals'), f'{qid}.json')


def draft_hash(st):
    """Hash of the draft; an approval is bound to it. None without a draft."""
    return hashlib.sha256(st['draft'].encode()).hexdigest()[:16] if (st or {}).get('draft') else None


def approved(st):
    """Is the present draft approved, that is, does the approval carry its hash? spawn and a manual resume both ask."""
    return bool(st.get('approved_by') and st.get('approved_hash') and st['approved_hash'] == draft_hash(st))


@contextlib.contextmanager
def _locked(qid):
    """Lock between writing a decision and acting on it: a rejection must not come in while the approval of a model is used."""
    with open(decision_path(qid) + '.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        yield


def waiting():
    """Plan cards that wait for an approval: [(id, state)]."""
    return [(q, st) for q in R.active() if (st := R.load(q)) and st.get('kind') == 'plan' and st.get('step') == 'approve' and st.get('draft')]


def decide(qid, verdict, who, reason='', owner=False, now=None, drafts=None):
    """Record the owner's decision; a rejection needs a reason. drafts = hash of the draft the owner saw: it must still be the waiting one."""
    from rules import proposals
    proposals._owner(owner)
    if verdict not in DECIDED or verdict == 'reject' and not str(reason).strip():
        raise ValueError('verdict must be approve or reject; rejecting needs a reason')
    with _locked(qid):
        st = R.load(qid)
        if not st or st.get('kind') != 'plan' or st.get('step') != 'approve' or not st.get('draft'):
            raise ValueError(f'{qid} has no plan draft waiting for approval')
        if drafts != draft_hash(st):
            raise LookupError(f'{qid}: the drafts changed since they were shown; decide on the new drafts')
        rec = {'decision': verdict, 'by': who, 'reason': str(reason).strip(), 'at': int(now or time.time()), 'drafts': drafts}
        with open(decision_path(qid) + '.tmp', 'w') as f:
            json.dump(rec, f)
        os.replace(decision_path(qid) + '.tmp', decision_path(qid))
        return rec


def _elsewhere(st, task, cfg):
    """Does the draft put a card into another goal or project than the plan card's? Then only the owner approves it: a model must not leave the
    budget, the vendor limits or the repository it was started for by itself."""
    import nightly
    from quest_requests import inherited
    cards, _ = R.parse_plan(f'PLAN_BEGIN\n{st.get("draft") or ""}\nPLAN_END', task, cfg)
    home = inherited(_now(st, task, (nightly.rjson(_backlog()) or {}).get('tasks', [])))
    return any(_leaves(_place(c, home), home) for c in cards or [])


def _now(st, task, tasks):
    """The plan card as the work list has it now: its goal may have changed since the scheduler read `task`."""
    return {'project': task.get('project'), **next((t for t in tasks if t.get('id') == st['id']), task)}


def _leaves(place, home):
    where = lambda p: (p.get('goal'), p.get('project') or R.projects.DEFAULT)  # noqa: E731
    return where(place) != where(home)


def _owners(st):
    """The owner's decision on the present draft, or None. A decision on another draft does not count."""
    try:
        with open(decision_path(st['id'])) as f:
            return rec if (rec := json.load(f)).get('drafts') == draft_hash(st) else None
    except (OSError, ValueError, AttributeError):
        return None


def _decision(st, now, elsewhere=False):
    """The decision {'decision', 'by', 'reason'}: the owner's if there is one, else by approval_mode. None = still waiting."""
    from rules import proposals
    h = draft_hash(st)
    if rec := _owners(st):
        return rec
    if (st.get('approval') or {}).get('drafts') != h:
        st['approval'] = {'mode': proposals._mode(), 'drafts': h}
    mode, ap = 'manual' if elsewhere else st['approval']['mode'], st['approval']
    if mode == 'auto':
        return {'decision': 'approve', 'by': 'approval mode auto', 'reason': '', 'drafts': h}
    if mode == 'model' and not ap.get('owner'):
        if not ap.get('log'):
            pseudo = {'id': f'plan-{st["id"]}', 'kind': 'plan', 'proposed_by': (st.get('built_by') or ['scheduler'])[0], 'evidence': st.get('draft')}
            if (v := proposals._review_vendor(pseudo)) is None:
                ap['owner'] = 'model: no reviewer from another vendor family'
            else:
                ap.update(vendor=v, **proposals._review_launch(pseudo, v))
            R.save(st)
            return None
        if (verdict := proposals._review_poll(ap)) is None:
            return None
        if verdict in ('APPROVE', 'REJECT'):
            return {'decision': verdict.lower(), 'by': f'model review by {ap["vendor"]}', 'reason': verdict, 'drafts': h}
        ap['owner'] = f'model review {verdict}'
    R._note_once(st, 'approval-wait', 'a draft names another goal or project: this needs the owner' if elsewhere else
                 ap.get('owner') or f'{mode}: new cards need the owner')
    R.save(st)
    return None


def _step_approve(st, task, cfg, quota_ok, now):
    """Nothing goes on without a decision, however long it takes. Rejected: park, and create no card."""
    with _locked(st['id']):
        if (d := _decision(st, now, _elsewhere(st, task, cfg))) is None:
            return None
        if d['decision'] != 'approve':
            return R.park(st, f'plan rejected by {d["by"]}: {d.get("reason") or ""}'[:800], now)
        st.update(step=R.next_step(st, 'approved'), approved_by=d['by'], approved_hash=d['drafts'])
        R._note(st, 'approved', d['by'], now)
        R.save(st)
    return R._act(st, 'advance', f'plan approved by {d["by"]}')


class Leaves(Exception):
    """A card would leave the goal or project of the plan card, and the owner did not approve the draft."""


def _place(c, home):
    """Goal, milestone and project of a new card: those of the plan card (`home`), unless the draft `c` names them itself (a goal that is gone does not
    count)."""
    import requests
    place = dict(home)
    goal, milestone = requests._live_goal({k: c[k] for k in ('goal', 'milestone') if k in c}) if c.get('goal') else (None, None)
    if goal and goal != place.get('goal'):
        place.pop('milestone', None)                    # a position in the other goal
    own = {'goal': goal, 'milestone': milestone, 'project': c.get('project')}
    return {**place, **{k: v for k, v in own.items() if v is not None}}


def write_cards(st, task, cards, now, may_leave=True):
    """Add the cards to the work list, under its lock. They depend on nothing. Ids come from the plan id and a number, so a rerun adds none twice.
    may_leave=False: raise Leaves, and add none, when a new one would go elsewhere than the plan card. Asked under the lock: that card may have moved."""
    import brief, nightly
    from quest_requests import inherited
    path = _backlog()
    with open(f'{path}.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        d = nightly.backlog_read(path)       # a broken file raises and is left as it is
        tasks, ids = d.setdefault('tasks', []), []
        have = {t.get('id') for t in tasks}
        home = inherited(_now(st, task, tasks))
        titles = _existing_titles(tasks, st['id'])
        if dup := [c['title'] for c in cards if _norm(c['title']) in titles]:
            raise ValueError(f'a card with the same title was added meanwhile: {dup[0][:80]}')   # someone may have added it meanwhile
        for i, c in enumerate(cards):
            ids.append(cid := hashlib.sha1(f'{st["id"]}:spawn:{i}'.encode()).hexdigest()[:8])
            if cid in have:
                continue
            if _leaves(place := _place(c, home), home) and not may_leave:
                raise Leaves(c['title'])
            contract = {k: (c[k].strip() if isinstance(c[k], str) else c[k]) for k in ('done_when', 'allowed_paths', 'verify', 'max_diff_lines')}
            tasks.append({'id': cid, 'title': c['title'].strip()[:200], 'agent': 'hub', 'status': 'todo', 'run_as': None, 'kind': 'write',
                          'note': (str(c.get('note') or '').strip() + f'\n\nProposed by plan QUEST {st["id"]} (card {i + 1}/{len(cards)}).').strip(),
                          'added': int(now), 'added_by': 'scheduler:plan-kind', 'source': task.get('source') or 'system',
                          'priority': task.get('priority') or 'P2', 'grade': c['grade'], 'planned_by': st['id'], 'contract': contract,
                          'brief': brief.normalize(c['brief']) or c['brief'], **place})
        nightly.wjson(path, d)
        return ids


def _step_spawn(st, task, cfg, quota_ok, now):
    if not approved(st):                        # a manual change of the step does not replace the approval
        return R.park(st, 'spawn refused: the current drafts carry no approval', now)
    cards, probs = problems(st, task, cfg)      # check again: the work list may have changed during the wait
    if probs:
        return R.park(st, 'spawn: cards no longer pass validation: ' + '; '.join(probs)[:700], now)
    try:
        ids = write_cards(st, task, cards, now, may_leave=bool(_owners(st)))
    except Leaves as e:                         # the plan card moved after a mode or a model approved: ask the owner
        st['step'] = 'approve'
        for k in ('approved_by', 'approved_hash'):
            st.pop(k, None)
        R._note(st, 'approval-void', f'the plan card moved to another goal or project: {e}'[:300], now)
        R.save(st)
        return R._act(st, 'advance', 'the plan card moved after the approval; a draft now leaves its goal or project: waiting for the owner')
    except (OSError, ValueError) as e:
        return R.park(st, f'spawn failed: {e}', now)
    st.update(spawned=ids, step=R.next_step(st, 'ok'))
    summary = f'scheduler: plan approved by {st.get("approved_by")}; created {len(ids)} card(s): {", ".join(ids)}'
    R._close(st, 'done', 'done', summary, now)
    return R._act(st, 'close', summary)


STEPS = {'plan': _step_plan, 'check-plan': _step_check, 'approve': _step_approve, 'spawn': _step_spawn}
