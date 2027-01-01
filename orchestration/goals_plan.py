"""The result of planning a goal; no model is called here. Form of a plan: $defs/plan in schemas/goal-plan.jsonschema. No plan at all:
SettingsError. One bad item: only that one is dropped, with a reason; check_plan also drops drafts that could not become cards. The rest waits
in plan.json of the goal, in one commit with an entry in runs. Of the input only token counts are kept, not its text.
docs/settings/goals.md#plan-json"""
import datetime, json, os, re, sys, time, uuid

import config_store as cs
import goals
import schema_check
from jsonio import rjson

FILE = 'plan.json'
TYPES = (('questions', 'question'), ('drafts', 'draft'), ('milestones', 'milestone'))
OPTIONS = (2, 4)
DISCARD_DAYS = 30                                       # days a discarded title is refused (_discarded in plan.json)
KEEP_RUNS = 200                                         # entries kept in runs
NEEDS = {'add': ('name', 'short'), 'reorder': ('order',), 'mark': ('index', 'state')}


def _item_reason(kind, i, item, drafts, miles, cards):
    errs = schema_check.validate(item, {'$ref': f'#/$defs/{kind}'}, f'{kind}s[{i}]', goals._schema('goal-plan'))
    if errs:
        return '; '.join(f'{e["path"]}: {e["message"]}' for e in errs)
    if kind == 'question':
        n = len([o for o in item['options'] if o.strip().lower() != 'other'])
        if not OPTIONS[0] <= n <= OPTIONS[1]:
            return f'needs {OPTIONS[0]}-{OPTIONS[1]} options besides other, got {n}'
    if kind == 'milestone':
        miss = [k for k in NEEDS[item['action']] if k not in item]
        if miss:
            return f'{item["action"]} needs ' + ', '.join(miss)
        act = item['action']
        if miles is not None and (sorted(item['order']) != [*range(miles)] if act == 'reorder' else act == 'mark' and item['index'] >= miles):
            return f'{act} {item.get("order", item.get("index"))} is not an order or position of the {miles} current milestones'
    if kind == 'draft':
        if miles is not None and isinstance(item.get('milestone'), int) and item['milestone'] >= miles:
            return f'milestone {item["milestone"]} is not a position of the {miles} current milestones'
        for ref in item['after']:
            if ref.startswith('draft:') and not (int(ref[6:]) < len(drafts) and int(ref[6:]) != i):
                return f'after {ref} is not another draft of this plan'
            if not ref.startswith('draft:') and cards is not None and ref not in cards:
                return f'after {ref}: no such card in the Backlog'
    return None


def parse(raw, miles=None, cards=None):
    """raw = text of the model, or a dict -> (items to keep {questions, drafts, milestones}, dropped = [{type, index, reason}]). miles = number of
    milestones, cards = ids in the work list (None = do not check). Not a plan: SettingsError."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as e:
            raise cs.SettingsError('plan', goals._err('(root)', f'not JSON: {e}', 'Return one JSON object.'))
    if not isinstance(raw, dict) or set(raw) - {k for k, _ in TYPES} \
            or any(not isinstance(raw.get(k, []), list) for k, _ in TYPES):
        raise cs.SettingsError('plan', goals._err('(root)', 'expected an object with questions, drafts and milestones lists',
                                                  'Use only the keys questions, drafts, milestones.'))
    drafts = raw.get('drafts', [])
    kept, dropped = {}, []
    for key, kind in TYPES:
        kept[key] = {}
        for i, item in enumerate(raw.get(key, [])):
            reason = _item_reason(kind, i, item, drafts, miles, cards)
            if reason:
                dropped.append({'type': kind, 'index': i, 'reason': reason})
            else:
                kept[key][i] = item
    _close(kept, dropped)
    return kept, dropped


def _close(kept, dropped):
    ok, grew = set(), True                              # also drop drafts that need a dropped one, or each other
    while grew:
        new = {i for i, d in kept['drafts'].items() if i not in ok
               and all(int(r[6:]) in ok for r in d['after'] if r.startswith('draft:'))}
        ok, grew = ok | new, bool(new)
    for i in [i for i in kept['drafts'] if i not in ok]:
        bad = next(r for r in kept['drafts'].pop(i)['after'] if r.startswith('draft:') and int(r[6:]) not in ok)
        dropped.append({'type': 'draft', 'index': i, 'reason': f'after {bad}, which was dropped or waits in a loop'})


def _dollars(estimate):
    m = re.fullmatch(r'\s*\$?\s*(\d+(?:\.\d+)?)\s*(?:usd|dollars?)?\s*', str(estimate), re.I)
    return float(m.group(1)) if m else 0.0


def _draft_reason(d, have, gone, root=None):
    import requests
    c, title = d['contract'], _runner().plan_steps._norm(d['title'])
    blank = [k for k in ('done_when', 'verify') if not c[k].strip()]
    errs = [f'contract.{k}: empty' for k in blank] + [f'{e["path"]}: {e["message"]}' for e in requests.problems(
        allowed_paths=c['allowed_paths'], title=d['title'], done_when=c['done_when'], root=root) + requests.kind_problems(d.get('kind'))]
    if errs:
        return 'incomplete contract: ' + '; '.join(errs)
    if d.get('kind') == KIND:                           # no planning card from a plan: with automatic approval it would never end
        return f'kind {KIND} is started by the scheduler, not by a plan'
    if bad := [p for p in c['allowed_paths'] if requests.api_never(p)]:
        return f'protected path {bad[0]} (the same list requests.py refuses)'
    if title in have:
        return f'duplicates open Backlog card {have[title]}'
    if title in gone:
        return f'duplicates a draft discarded within {DISCARD_DAYS} days'
    return None


def project_root(gid):
    """The folder the goal's drafts are checked against: its project's repo."""
    import requests
    try:
        return requests._root(goals.project_of(gid))
    except ValueError as e:                             # the project was removed from projects.json while the goal still names it
        raise cs.SettingsError(f'{gid}/goal.json', goals._err('project', str(e), 'register it again or change the goal\'s project'))


def _runner():
    import quest_runner
    return quest_runner


def _repeats(kept, dropped, norm, waiting, miles):
    """Do not propose again what waits for the owner (draft, question, milestone of the same name) or is a milestone: it would be done twice."""
    key = {'question': lambda x: norm(x.get('text')), 'draft': lambda x: norm(x.get('title')),
           'milestone': lambda x: norm(x.get('name')) if x.get('action') == 'add' else None}
    there = {(w['type'], k): w['id'] for w in waiting if (k := key[w['type']](w['item']))}
    have = {norm(m.get('name')) for m in miles or []}
    for plural, kind in TYPES:
        for i, x in list(kept[plural].items()):
            k = key[kind](x)
            reason = f'the same {kind} already waits for a decision ({there[kind, k]})' if k and (kind, k) in there else \
                f'{x["name"]!r} already is a milestone' if kind == 'milestone' and k and k in have else None
            if reason:
                kept[plural].pop(i)
                dropped.append({'type': kind, 'index': i, 'reason': reason})


def check_plan(kept, dropped, tasks=(), discarded=(), now=None, budget_left=None, batch=None, root=None, waiting=(), miles=()):
    """Drops drafts from the items of parse() that cannot become cards (changes kept, adds to dropped, returns both): contract not complete
    (requests.problems), forbidden area (requests.api_never), same normalized title as an open card or a draft discarded within DISCARD_DAYS
    days, over the batch size (batch, default quest_runner.PLAN_MAX_CARDS) or the budget left (budget_left in dollars, by estimate; None = not
    checked). root = the repository of the draft's files (project_root; None = Avalon itself). waiting / miles = items that wait for a decision
    and the present milestones: not proposed again (_repeats). discarded = [{title, at}] (at = goals._stamp time); now can be set. Drafts that
    depend on a dropped one go too and use no place or budget."""
    norm, now = _runner().plan_steps._norm, now or time.time()
    have = {norm(t.get('title')): t.get('id') for t in tasks if t.get('status', 'todo') != 'done' and not t.get('closed_as')}
    gone = {norm(x['title']) for x in discarded
            if now - datetime.datetime.fromisoformat(x['at']).timestamp() < DISCARD_DAYS * 86400}
    _repeats(kept, dropped, norm, waiting, miles)
    for i, d in list(kept['drafts'].items()):
        if reason := _draft_reason(d, have, gone, root):
            kept['drafts'].pop(i)
            dropped.append({'type': 'draft', 'index': i, 'reason': reason})
    _close(kept, dropped)
    _admit(kept, dropped, norm, batch or _runner().PLAN_MAX_CARDS, budget_left)
    return kept, dropped


def _admit(kept, dropped, norm, batch, budget_left):
    """Title, number, budget. A draft is judged after those it needs; if one of them is dropped, it takes no place or budget. Money in cents."""
    left = None if budget_left is None else round(budget_left * 100)
    todo, ok, seen, spent = dict(kept['drafts']), set(), set(), 0
    size = None
    while todo and size != len(todo):                   # no progress: stop (rings are gone already)
        size = len(todo)
        for i in sorted(todo):
            deps = [int(r[6:]) for r in todo[i]['after'] if r.startswith('draft:')]
            if not all(j in ok or j in todo for j in deps):
                reason = f'after draft:{next(j for j in deps if j not in ok and j not in todo)}, which was dropped'
            elif any(j in todo for j in deps):
                continue
            else:
                cost, title = round(_dollars(todo[i]['estimate']) * 100), norm(todo[i]['title'])
                reason = ('duplicates another draft of this plan' if title in seen else
                          f'beyond the batch size {batch}' if len(ok) >= batch else
                          f'estimate ${cost / 100:g} would pass the ${left / 100:g} left in the budget (already ${spent / 100:g})'
                          if left is not None and spent + cost > left else None)
                if not reason:
                    ok.add(i)
                    seen.add(title)
                    spent += cost
                    del todo[i]
                    continue
            del todo[i], kept['drafts'][i]
            dropped.append({'type': 'draft', 'index': i, 'reason': reason})


def _doc(gid):
    return rjson(os.path.join(goals._dir(gid), FILE), None) or {'waiting': [], 'runs': []}


def waiting(gid): return _doc(gid)['waiting']           # noqa: E704  read-only: what waits for a decision
def runs(gid): return _doc(gid)['runs']                 # noqa: E704


@goals._serial
def record(gid, raw, trigger, inputs, cost, who, why, now=None, backlog=None, budget_left=None, run_id=None):
    """Save a planning run: the good items wait for a decision, and runs gets an entry, in one commit. inputs = {name: tokens}; backlog = path of
    tasks.json, for the ids in after and for equal titles; budget_left: see check_plan. run_id = id of the entry (a planning card passes its
    own): if it exists already, that entry is returned and nothing is saved, so a second run does no harm. Returns the entry."""
    if (miles := goals.milestones_of(gid)) is None:
        raise KeyError(gid)
    if run_id and (old := next((r for r in _doc(gid)['runs'] if r['id'] == run_id), None)):
        return old
    import nightly
    tasks = (nightly.rjson(str(backlog or nightly.BACKLOG)) or {}).get('tasks', [])
    try:
        kept, dropped = parse(raw, len(miles), {t.get('id') for t in tasks})
        check_plan(kept, dropped, tasks, _doc(gid).get('_discarded', []), now, budget_left,
                   root=project_root(gid), waiting=waiting(gid), miles=miles)
    except cs.SettingsError as e:                       # not a plan: keep nothing, but log the run
        kept, dropped = {k: {} for k, _ in TYPES}, [{'type': 'plan', 'index': 0, 'reason': e.errors[0]['message']}]
    run = {'id': run_id or uuid.uuid4().hex[:8], 'at': goals._stamp(now), 'trigger': trigger,
           'inputs': dict(inputs), 'cost': cost, 'proposed': [], 'dropped': dropped}
    ids = {('draft', i): uuid.uuid4().hex[:8] for i in kept['drafts']}
    items = []
    for key, kind in TYPES:
        for i, item in kept[key].items():
            if kind == 'draft':
                item = {**item, 'after': ['waiting:' + ids[('draft', int(r[6:]))] if r.startswith('draft:') else r for r in item['after']]}
            if kind == 'question':
                item = {**item, 'options': [o for o in item['options'] if o.strip().lower() != 'other']}
            items.append({'id': ids.get((kind, i)) or uuid.uuid4().hex[:8], 'type': kind, 'state': 'waiting',
                          'run': run['id'], 'added': run['at'], 'item': item})
            run['proposed'].append(f'{kind}: ' + (item.get('title') or item.get('text') or f'{item["action"]} — {item["reason"]}'))
    doc = _doc(gid)
    doc = {**doc, 'waiting': doc['waiting'] + items, 'runs': (doc['runs'] + [run])[-KEEP_RUNS:]}
    goals._write_all(gid, {FILE: doc}, who, why)
    return run


def _take(gid, wid, kind):
    """The waiting item wid of this kind -> (content of plan.json, item). KeyError when there is none."""
    if goals.milestones_of(gid) is None:
        raise KeyError(gid)
    doc = _doc(gid)
    item = next((w for w in doc['waiting'] if w['id'] == wid and w['type'] == kind), None)
    if item is None:
        raise KeyError(f'no waiting {kind} {wid} in goal {gid}')
    return doc, item


def _without(doc, wid, **extra):
    return {**doc, 'waiting': [w for w in doc['waiting'] if w['id'] != wid], **extra}


def _dec(doc, *rows):
    """Entries for _decided, in the same commit as the action: a card is never opened without a record of who decided."""
    rows = [r for r in rows if r]
    return {'_decided': (doc.get('_decided', []) + rows)[-KEEP_RUNS * 8:]} if rows else {}


@goals._serial
def open_draft(gid, wid, who, why, backlog=None, state_dir=None, decided=None, token_path=None):
    """Waiting draft -> card (through requests.submit, with its checks), with goal, milestone and after. Returns the id.
    waiting:<id> in after becomes the card of that draft; if it is not open yet: ValueError, nothing written. decided = entry for _decided."""
    doc, w = _take(gid, wid, 'draft')
    d, c, opened = w['item'], w['item']['contract'], doc.get('_opened', {})
    if d.get('kind') == KIND:                           # old waiting items too
        raise ValueError(f'kind {KIND} is started by the scheduler, not by a plan')
    after = []
    for ref in d['after']:
        if ref.startswith('waiting:') and ref[8:] not in opened:
            raise ValueError(f'after {ref}: that draft has not been opened as a card yet; open it first')
        after.append(opened[ref[8:]] if ref.startswith('waiting:') else ref)
    miles, ms = goals.milestones_of(gid), d.get('milestone')
    if isinstance(ms, str):
        ms = next((i for i, m in enumerate(miles) if ms in (m.get('name'), m.get('short'))), None)
        if ms is None:
            raise ValueError(f'milestone {d["milestone"]!r}: the goal has no milestone by that name')
    import requests
    note = f'{d["why"]}\n\n{d["what"]}' + (f'\n\nnot doing: {c["not_doing"]}' if c.get('not_doing') else '')
    draft = dict(request_id=f'goalplan-{wid}', title=d['title'], note=note, backlog_path=backlog, state_dir=state_dir,
                 allowed_paths=c['allowed_paths'], done_when=c['done_when'], verify=c['verify'], max_diff_lines=c.get('max_diff_lines'),
                 goal=gid, milestone=ms, after=after or None, kind=d['kind'], brief=_brief(gid, d), project=goals.project_of(gid))
    tid = goals.api_token(who)
    if decided is not None:  # automatic approval, including model review
        sources = goals.api_sources(goals.read(gid)['goal'])
        if len(sources) > 1:
            raise ValueError('Multiple API tokens contributed to this goal. The owner must open this draft.')
        tid = next(iter(sources), None)
    if tid:
        web = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'hub-web')
        if web not in sys.path:
            sys.path.insert(0, web)
        from avalon import api_tokens
        rec = api_tokens.submit_draft(tid, token_path, origin=f'api:{tid}', **draft)
    else:
        rec = requests.submit(origin=f'goal:{gid}', **draft)
    goals._write_all(gid, {FILE: _without(doc, wid, _opened={**opened, wid: rec['backlog_id']}, **_dec(doc, decided))}, who, why)
    return rec['backlog_id']


def _plain(text, cap):
    """Plain text: without words that look like code (brief.CODEY), at most cap characters."""
    import brief
    return ' '.join(brief.CODEY.sub(' ', str(text or '')).split())[:cap].strip()


def _brief(gid, d):
    """Brief of the card for a draft, in the interface language."""
    import brief
    name = _plain(goals.read(gid)['goal'].get('name'), 60)
    return brief.system_brief(name, _plain(d.get('title'), 150), _plain(d.get('why'), 200))


@goals._serial
def discard_draft(gid, wid, who, why, now=None):
    """Discard a waiting draft. Its title is refused for DISCARD_DAYS days; older entries are removed."""
    doc, w = _take(gid, wid, 'draft')
    now = now or time.time()
    keep = [x for x in doc.get('_discarded', []) if now - datetime.datetime.fromisoformat(x['at']).timestamp() < DISCARD_DAYS * 86400]
    goals._write_all(gid, {FILE: _without(doc, wid, _discarded=keep + [{'title': w['item']['title'], 'at': goals._stamp(now)}])}, who, why)


@goals._serial
def answer_question(gid, wid, answer, source, who, why, now=None):
    """Answer a waiting question: the owner's exact words and their source go into "decided" of the memory, in one commit with the removal."""
    doc, w = _take(gid, wid, 'question')
    if not str(answer).strip() or not str(source).strip():
        raise ValueError('an answer needs the owner\'s words and where they were said')
    mem, items = goals._mem(gid, 'decided')
    items.append({'title': w['item']['text'], 'words': answer, 'date': goals._stamp(now)[:10], 'source': source})
    goals._write_all(gid, {'memory.json': {**mem, 'decided': items}, FILE: _without(doc, wid)}, who, why)
    return len(items) - 1


def _moved(w, new):
    """After a reorder (new = {old position: new}) the waiting items must point to the same milestones as before."""
    it = dict(w['item'])
    if w['type'] == 'draft' and isinstance(it.get('milestone'), int):
        it['milestone'] = new.get(it['milestone'], it['milestone'])     # an unknown place (old item) stays: it must not stop a reorder
    if w['type'] == 'milestone' and 'index' in it:
        it['index'] = new.get(it['index'], it['index'])
    if w['type'] == 'milestone' and 'order' in it:
        it['order'] = [new.get(o, o) for o in it['order']]
    return {**w, 'item': it}


@goals._serial
def accept_milestone_change(gid, wid, who, why, decided=None):
    """Accept a waiting change of milestones (add, reorder, mark) through goals.*, with its checks. The change and the removal of the item are
    one commit, so a retry cannot apply it twice. After a reorder, the positions in the other waiting items are updated."""
    doc, w = _take(gid, wid, 'milestone')
    m, rest = w['item'], _without(doc, wid, **_dec(doc, decided))
    if m['action'] == 'add':
        goals.add_milestone(gid, {'name': m['name'], 'short': m['short'], 'state': 'next', 'needs': []}, who, why, also={FILE: rest})
    elif m['action'] == 'reorder':
        order, n = list(m['order']), len(goals.milestones_of(gid))
        if sorted(order) == [*range(len(order))]:       # milestones added after the plan stay at the end
            order += range(len(order), n)
        if sorted(order) == [*range(n)]:
            new = {old: i for i, old in enumerate(order)}
            rest = {**rest, 'waiting': [_moved(x, new) for x in rest['waiting']]}
        goals.reorder_milestones(gid, order, who, why, also={FILE: rest})
    else:
        goals.edit_milestone(gid, m['index'], {'state': m['state']}, who, why, also={FILE: rest})


OPENERS = {'draft': lambda gid, wid, who, why, k: open_draft(gid, wid, who, why, **k),
           'milestone': lambda gid, wid, who, why, k: accept_milestone_change(gid, wid, who, why, k['decided'])}


def apply_approval(gid, run_id, who, why, planner=None, reviewer=None, backlog=None, state_dir=None, now=None, mode=None):
    """Handle the waiting items of one run by the approval mode of the goal. Returns the decisions (also added to _decided). guarded, manual: the
    owner decides everything. auto: open the drafts and apply the changes. model: reviewer = (vendor, fn(item) -> 'approve' / 'unsure'), a
    vendor other than the planner that the goal allows (goals.vendor_allowed); only approved items are done. Questions always go to the owner.
    What cannot be opened stays, with the reason. mode = the mode noted at the approve step; None = read goal.json."""
    mode = mode or goals.read(gid)['goal'].get('approval') or 'guarded'
    items = [w for w in waiting(gid) if w['run'] == run_id]
    refuse = None
    if mode == 'model':
        vendor = (reviewer or (None,))[0]
        if not vendor or not planner:
            refuse = 'no reviewer or planner vendor given'
        elif vendor.lower() == planner.lower():
            refuse = f'reviewer {vendor} is the same vendor as the planner'
        elif not goals.vendor_allowed(gid, vendor)[0]:
            refuse = f'reviewer {vendor} is outside the data boundary'
    by, at = (f'model:{reviewer[0]}' if mode == 'model' and not refuse else mode), goals._stamp(now)
    row = lambda w, by, result, reason: {'item': w['id'], 'type': w['type'], 'run': run_id, 'approval': mode,  # noqa: E731
                                         'by': by, 'result': result, 'reason': reason, 'at': at}
    out, todo = {}, []
    for w in items:
        if w['type'] not in OPENERS or mode in ('guarded', 'manual') or refuse:
            out[w['id']] = row(w, 'owner', 'owner', refuse or ('questions are answered by the owner' if w['type'] not in OPENERS
                                                               else f'approval {mode} leaves it for the owner'))
            continue
        if mode == 'model':
            try:
                verdict = reviewer[1](w)
            except Exception as e:                      # a failed review = unsure
                verdict = f'reviewer failed: {e}'
            if verdict != 'approve':
                out[w['id']] = row(w, by, 'owner', 'reviewer unsure' if verdict == 'unsure' else str(verdict))
                continue
        todo.append(w)
    todo.sort(key=lambda w: w['type'] == 'draft')       # milestones first: drafts refer to their positions and names
    while todo:                                         # first the drafts that others need, until nothing moves
        left = []
        for w in todo:
            out[w['id']] = row(w, by, 'opened', None)
            try:                                        # in the same commit as the card or change
                OPENERS[w['type']](gid, w['id'], who, why, {'backlog': backlog, 'state_dir': state_dir, 'decided': out[w['id']]})
            except (ValueError, cs.SettingsError) as e:
                out[w['id']] = row(w, by, 'owner', f'could not open: {e}')
                left.append(w)
        if len(left) == len(todo):
            break
        todo = left
    if rest := [r for r in out.values() if r['result'] == 'owner']:
        _note(gid, rest, who, why)
    return [out[w['id']] for w in items]


@goals._serial
def _note(gid, rows, who, why):
    doc = _doc(gid)
    goals._write_all(gid, {FILE: {**doc, **_dec(doc, *rows)}}, who, why)


class Busy(ValueError):
    """This goal has a planning card that is not finished (the API answers 409 plan_busy)."""


TRIGGERS = ('manual', 'batch_done', 'schedule')        # = runs[].trigger in goal-plan.jsonschema
KIND = 'goal-plan'                                      # pipelines.PIPELINES['goal-plan'](steps/goal_plan.py)


def start_run(gid, trigger, who, now=None, backlog=None):
    """Start a planning run: adds a goal-plan card (the scheduler starts it like any card) and returns its id. ValueError if the goal or the main
    switch is off, or if a planning card of the goal is still open (then Busy); KeyError for an unknown goal. A parked one (_parked) is not
    busy for a manual start: it is closed as superseded and the new card takes over, else the goal could never plan again. An automatic trigger
    (not manual) is also Busy while cards of an earlier plan are open. Switches and checks are read again under the lock of the list of cards;
    from the last look at the switch to the write the settings lock (cs._lock) is held, so switching off cannot fall in between. seen of the
    new card = finished cards of plans that no earlier planning card has counted (the batch trigger looks only at uncounted ones)."""
    import fcntl, nightly
    if trigger not in TRIGGERS:
        raise ValueError(f'trigger must be one of {TRIGGERS}')
    if goals.milestones_of(gid) is None:
        raise KeyError(gid)
    if held := goals.hold({'goal': gid}):
        raise ValueError(f'refused: {held[0]}')
    name, path = goals.read(gid)['goal'].get('name') or gid, str(backlog or nightly.BACKLOG)
    with open(f'{path}.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        d = nightly.backlog_read(path)       # a broken file raises and is left as it is
        tasks = d.setdefault('tasks', [])
        plans = [t for t in tasks if t.get('kind') == KIND and t.get('goal') == gid and not _finished(t)]
        if busy := next((t['id'] for t in plans if trigger != 'manual' or not _parked(t)), None):
            raise Busy(f'goal {gid} already has a planning run open: {busy}')
        if trigger != 'manual' and (left := _unfinished(gid, tasks)):
            raise Busy(f'goal {gid} still has unfinished planned cards: {left[0]}')
        opened = set((_doc(gid).get('_opened') or {}).values())
        seen = _seen(gid, tasks, opened)
        new = [t['id'] for t in tasks if isinstance(t, dict) and _planned(gid, t, opened) and _finished(t) and t.get('id') not in seen]
        with cs._lock():                                # switches are written under this lock too
            if held := goals.hold({'goal': gid}):       # may have been switched off while we waited
                raise ValueError(f'refused: {held[0]}')
            cid = _append(tasks, gid, name, trigger, who, now, new, goals.project_of(gid))
            for t in plans:                             # close parked old planning cards in the same write (fields as in requests.close)
                t.update(status='done', closed_as='superseded', closed_reason=f'a new planning run was started by {who}',
                         closed_into=cid, closed_at=int(now or time.time()))
            nightly.wjson(path, d)
    return cid


def _append(tasks, gid, name, trigger, who, now, seen, project=None):
    """The new planning card (both locks are held). P1, with allowed_paths (only plan.json of the goal) and a brief, to pass the start gates."""
    cid = uuid.uuid4().hex[:8]
    tasks.append({'id': cid, 'title': f'Plan the next steps of goal {name}'[:200], 'agent': 'hub', 'status': 'todo', 'run_as': None,
                  'kind': KIND, 'goal': gid, **({'project': project} if project else {}), 'trigger': trigger, 'seen': seen, 'added': int(now or time.time()), 'added_by': who, 'source': 'system',
                  'priority': 'P1', 'grade': 'simple', 'note': f'Planning run for goal {gid} ({trigger}), started by {who}.',
                  'contract': {'done_when': 'the plan run is recorded in the goal', 'allowed_paths': [f'goals/{gid}/{FILE}'], 'verify': 'goals_plan.runs',
                               'max_diff_lines': 0},
                  'brief': {'what': f'規劃目標「{name}」的下一步', 'why': '讓目標往前走', 'steps': ['讀目標資料', '提出問題、草稿與里程碑變更', '依核准方式處理'],
                            'see': ['目標頁的等待項目'], 'scope': '只提案,不改檔'}})
    return cid


EVERY = {'day': 86400, 'week': 7 * 86400, 'month': 30 * 86400}     # automation.every in seconds


def _finished(t):
    return t.get('status') == 'done' or bool(t.get('closed_as'))


def _parked(t):
    """The planning card really stands still: paused in the list of cards and no state file of a run (just paused or being rescued: no)."""
    return t.get('status') == 'paused' and _runner().load(t['id']) is None


def _planned(gid, t, opened):
    """A card opened from a plan (not a planning card): in _opened of plan.json, or, before that was written, in the work list from goal:<id>."""
    return t.get('kind') != KIND and (t.get('id') in opened or t.get('added_by') == f'counter:goal:{gid}')


def _unfinished(gid, tasks, opened=None):
    """Ids of all unfinished cards from any plan of this goal, not only from the last one."""
    opened = set((_doc(gid).get('_opened') or {}).values()) if opened is None else opened
    return [t.get('id') for t in tasks if isinstance(t, dict) and _planned(gid, t, opened) and not _finished(t)]


def _seen(gid, tasks, opened):
    """Cards that earlier planning cards have counted: all their seen together. An old planning card without seen has counted all before it."""
    out, before = set(), []
    for t in tasks:
        if not isinstance(t, dict):
            continue
        if t.get('kind') == KIND and t.get('goal') == gid:
            out |= set(t['seen']) if isinstance(t.get('seen'), list) else set(before)
        elif _planned(gid, t, opened):
            before.append(t.get('id'))
    return out


def due_triggers(tasks, now=None, start=None, backlog=None, who='scheduler'):
    """Once a tick: start planning by the automation of each goal. tasks = the cards in the order of the work list.
    batch (on by default): all cards from plans are finished, and at least one is not counted yet (_seen) -> batch_done.
    sched (off by default): the last planning card is older than every -> schedule.
    Neither starts while a planning card or any card from a plan is open, or the goal or main switch is off. The end of a planning card is
    no batch, so planning cannot trigger itself; and a manual run that only asked questions does not use up a batch.
    start_run checks again under the lock, because tasks may be old. start = replacement for tests. Returns [(goal, trigger, id)]."""
    now, start, tasks = now or time.time(), start or start_run, [t for t in tasks if isinstance(t, dict)]
    out = []
    for g in goals._all_goals():
        gid, auto = g.get('id'), {'batch': True, 'sched': False, 'every': 'week', **(g.get('automation') or {})}
        if not gid or not (auto['batch'] or auto['sched']) or goals.hold({'goal': gid}):
            continue
        plans = [i for i, t in enumerate(tasks) if t.get('kind') == KIND and t.get('goal') == gid]
        if any(not _finished(tasks[i]) for i in plans):
            continue                                    # planning is still running
        opened = set((_doc(gid).get('_opened') or {}).values())
        if _unfinished(gid, tasks, opened):
            continue                                    # a card from some plan is not finished
        last = plans[-1] if plans else -1
        trigger, seen = None, _seen(gid, tasks, opened)
        if auto['batch'] and plans and any(_planned(gid, t, opened) and t.get('id') not in seen for t in tasks):
            trigger = 'batch_done'
        elif auto['sched'] and now - ((tasks[last].get('added') or 0) if plans else 0) >= EVERY.get(auto['every'], EVERY['week']):
            trigger = 'schedule'
        if trigger:
            try:
                out.append((gid, trigger, start(gid, trigger, who, now=now, backlog=backlog)))
            except (KeyError, ValueError) as e:         # switched off or busy: next tick
                print(f'goal {gid} {trigger} trigger skipped: {e}', file=sys.stderr)
    return out


def tick(tasks, now, backlog=None):
    """The part of a tick for goals: weekly budgets (goals.check_budgets), then automatic planning. An error in one does not stop the other."""
    tasks = list(tasks)
    for name, fn in (('budget check', lambda: goals.check_budgets(tasks, now)),
                     ('plan triggers', lambda: due_triggers(tasks, now, backlog=backlog))):
        try:
            fn()
        except Exception as e:
            print(f'goal {name} failed: {e}', file=sys.stderr)
