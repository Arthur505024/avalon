"""Goals: one folder <PRIVATE>/goals/<id>/ each, with goal.json, milestones.json, memory.json and instructions.md. Every write is checked against
schemas/goal*.jsonschema and the token limits in goal.json (always counted by tokens(); large files are not stored here, only their path and a
summary). Not valid: config_store.SettingsError with [{path, message, hint}], nothing changed. Looks like a secret: ValueError. Writing uses
the lock and commit of config_store: one write = one commit "<who>: <why>", undone when the commit fails. Switches: on for each goal, and a
main switch in _all.json; each change notes who, when and why. When a goal has spent its weekly_budget, check_budgets switches it off (reason
budget) and tells the owner; a new week does not switch it on, and the site and the API refuse to while the budget is used up. The start rule
goal_off asks hold(). No model is called here. Fields: docs/settings/goals.md."""
import contextlib, datetime, fcntl, functools, hashlib, json, os, re, shutil, sys, tempfile, threading, time, uuid
from pathlib import Path

import config_store as cs
import context_budget
import paths
import projects
import schema_check
import secretscan
from jsonio import rjson

FILES = {'goal.json': 'goal', 'milestones.json': 'goal-milestones', 'memory.json': 'goal-memory', 'instructions.md': None, 'files.json': 'goal-files'}
LATER = {'plan.json': 'goal-plan'}                      # written later: plan.json, what waits from planning runs (goals_plan.py)
LIMITS = {'background': 3000, 'instructions': 800, 'file_list': 2000, 'summary': 400, 'per_talk': 6000, 'files_per_quest': 3,
          'talk_idle_minutes': 30}
OPTIONAL_LIMITS = ('talk_idle_minutes',)                # goals made before this limit existed lack it: the default applies
RANGES = {'background': (1000, 20000, 500), 'instructions': (300, 3000, 100), 'file_list': (500, 10000, 500),
          'summary': (100, 2000, 100), 'per_talk': (1000, 40000, 1000), 'files_per_quest': (0, 10, 1), 'talk_idle_minutes': (5, 1440, 5)}
BUDGET = (2, 60)                                        # weekly budget in dollars: lowest (also the default) and highest
SETTINGS = ('name', 'purpose', 'on', 'approval', 'automation', 'data_boundary', 'vendors', 'drive_copy', 'relations', 'limits',
            'weekly_budget', 'project')
BOUNDARY = ['This host.', 'Every vendor you use.']


def tokens(text):
    """The only token estimate for goals: background, instructions and file list all use it."""
    return context_budget.estimate_tokens(text)


def goals_dir():
    cs.settings_dir()                                   # creates the settings repository at the first use
    d = os.path.join(paths.get('PRIVATE'), 'goals')
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _dir(gid):
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]*', gid or ''):
        raise ValueError(f'bad goal id: {gid!r}')
    return os.path.join(goals_dir(), gid)


def _schema(kind):
    return rjson(os.path.join(schema_check.SCHEMA_DIR, f'{kind}.jsonschema'))

def _err(path, message, hint=''):
    return [{'path': path, 'message': message, 'hint': hint}]

def _over(path, text, limits, key):
    n, cap = tokens(text), limits[key]
    return _err(path, f'{path} is {n} tokens, over limits.{key} = {cap}',
                f'cut {n - cap} tokens or raise limits.{key}; keep a short summary and list the original under files') \
        if n > cap else []


def _ranges(goal):
    errs = []
    for key, (lo, hi, step) in RANGES.items():
        v = goal['limits'].get(key, LIMITS[key])
        if not lo <= v <= hi or (v - lo) % step:
            errs += _err(f'limits.{key}', f'limits.{key} = {v} is outside {lo}-{hi} in steps of {step}',
                         f'pick {lo}, {lo + step}, … up to {hi}')
    b = goal['weekly_budget']
    if not BUDGET[0] <= b <= BUDGET[1]:
        errs += _err('weekly_budget', f'weekly_budget = {b} is outside {BUDGET[0]}-{BUDGET[1]} dollars',
                     'the budget cannot be removed; pick a value in range')
    return errs


def check(name, obj, limits=None):
    """Errors per field. limits = the token limits in goal.json of this goal."""
    kinds = {**FILES, **LATER}
    if name not in kinds:
        return _err(name, 'unknown goal file', 'use one of: ' + ', '.join(kinds))
    limits = limits or LIMITS
    if name == 'instructions.md':
        return _over('instructions', obj, limits, 'instructions') if isinstance(obj, str) else _err('(root)', 'expected string')
    errs = schema_check.validate(obj, _schema(kinds[name]))
    if name == 'goal.json' and not errs:
        errs += _ranges(obj)
    if name == 'memory.json' and not errs:
        errs += _over('background', obj['background'], limits, 'background')
        for i, s in enumerate(obj['summaries']):
            errs += _over(f'summaries[{i}].text', s['text'], limits, 'summary')
        errs += _over('files', json.dumps(obj['files'], ensure_ascii=False), limits, 'file_list')
    return errs


_held = threading.local()


def _serial(fn):
    """Read, change and write a goal as one step: no lost additions, and an undo token works once. A lock of its own: _write_all needs cs._lock.
    Inside another _serial step of the same thread it only runs fn. Order of the locks: this one, the Backlog, cs._lock."""
    @functools.wraps(fn)
    def run(*a, **k):
        if getattr(_held, 'on', False):
            return fn(*a, **k)
        cs.settings_dir()                        # the first goal: make the repository now, so that every writer finds the lock at one place
        root = paths.get('PRIVATE')
        gd = os.path.join(root, '.git')
        with open(os.open(os.path.join(gd if os.path.isdir(gd) else root, 'goals-memory.lock'), os.O_WRONLY | os.O_CREAT, 0o600)) as f:
            fcntl.flock(f, fcntl.LOCK_EX)        # closing the file lets it go
            _held.on = True
            try:
                return fn(*a, **k)
            finally:
                _held.on = False
    return run


def _write_all(gid, docs, who, why, others=None):
    """docs = {file name: content}. All are checked before one is written; one commit; put back after an error. True = something changed.
    others = {other goal: its milestones.json}, only with the numbers in needs corrected: written in the same commit.
    A token that changes text the planner reads is remembered in goal.json, in the same commit (create, settings and instructions do it themselves)."""
    d = _dir(gid)
    if (tid := api_token(who)) and 'goal.json' not in docs and any(
            _public(obj) != _public(rjson(os.path.join(d, name), {})) for name, obj in docs.items() if name in PLANNED):
        docs = {'goal.json': marked(gid, {tid}), **docs}
    limits = (docs.get('goal.json') or rjson(os.path.join(d, 'goal.json'), {})).get('limits')
    limits = limits if isinstance(limits, dict) and set(LIMITS) - set(OPTIONAL_LIMITS) <= set(limits) else None
    texts = {}
    for name, obj in docs.items():
        errs = check(name, obj, limits)
        if errs:
            raise cs.SettingsError(f'{gid}/{name}', errs)
        texts[name] = obj if name == 'instructions.md' else json.dumps(obj, ensure_ascii=False, indent=1) + '\n'
        if secretscan.scan_text(name, texts[name]):
            raise ValueError(f'refusing to write {gid}/{name}: looks like a secret')
    if 'milestones.json' in docs:
        errs = _needs_errors(gid, docs['milestones.json']['milestones'], others)
        if errs:
            raise cs.SettingsError(f'{gid}/milestones.json', errs)
    if 'goal.json' in docs and limits and os.path.isfile(os.path.join(d, 'goal.json')):
        cur = read(gid)                                 # a limit cannot go below what is there already; same limits: a goal over one can still be switched off
        for name, obj in (('memory.json', cur['memory']), ('instructions.md', cur['instructions'])):
            errs = [] if name in docs or limits == cur['goal'].get('limits') else check(name, obj, limits)
            if errs:
                raise cs.SettingsError(f'{gid}/goal.json', errs)
    with cs._lock():
        new = not os.path.isdir(d)
        os.makedirs(d, mode=0o700, exist_ok=True)
        pending, changed = {}, []
        try:
            with tempfile.TemporaryDirectory(dir=d) as staging:
                # Stage the whole update before publishing any file. Keep the old inodes
                # so rollback after ENOSPC can rename them back without rewriting data.
                every = {os.path.join(d, name): text for name, text in texts.items()}
                every |= {os.path.join(_dir(g), 'milestones.json'): json.dumps(o, ensure_ascii=False, indent=1) + '\n' for g, o in (others or {}).items()}
                for n, (p, text) in enumerate(every.items()):
                    tmp, old = Path(staging, f'{os.path.basename(p)}.{n}'), Path(staging, f'{n}.old')
                    data = text.encode()
                    if os.path.isfile(p):
                        if Path(p).read_bytes() == data:
                            continue
                        os.link(p, old)
                    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as f:
                        f.write(data)
                    pending[p] = (tmp, old)
                try:
                    for p, (tmp, _) in pending.items():
                        os.replace(tmp, p)
                        changed.append(p)
                    if changed:
                        cs._commit(paths.get('PRIVATE'), changed, f'{who}: {why}')
                except Exception:
                    for p in reversed(changed):
                        _, old = pending[p]
                        if old.exists():
                            os.replace(old, p)
                        else:
                            os.unlink(p)
                    raise
        except Exception:
            if new:
                shutil.rmtree(d, ignore_errors=True)     # writing a new goal failed: do not leave an empty folder with its id
            raise
    return bool(changed)


def _ref(gid, need):
    """One entry of needs -> (goal id, position from 0). A number: position in the same goal; in 'other-goal · n', n counts from 1."""
    if isinstance(need, int):
        return gid, need
    other, _, n = need.partition(' · ')
    return other, int(n) - 1


def _stored(gid):
    d = os.path.join(goals_dir(), gid)
    return rjson(os.path.join(d, 'milestones.json'), {'milestones': []})['milestones'] \
        if re.fullmatch(r'[a-z0-9][a-z0-9-]*', gid) and os.path.isfile(os.path.join(d, 'goal.json')) else None


def _needs_errors(gid, miles, others=None):
    """Errors in needs: no such milestone or goal, or a ring (also through other goals), which is named as a whole."""
    errs, graph = [], {gid: miles, **{g: o['milestones'] for g, o in (others or {}).items()}}
    for i, m in enumerate(miles):
        for j, need in enumerate(m['needs']):
            other, k = _ref(gid, need)
            if other not in graph:
                graph[other] = _stored(other)
            if graph[other] is None:
                errs += _err(f'milestones[{i}].needs[{j}]', f'{need!r} points to goal {other!r}, which does not exist',
                             'use the id of an existing goal: other-goal · n')
            elif not 0 <= k < len(graph[other]):
                errs += _err(f'milestones[{i}].needs[{j}]', f'{need!r} points to milestone {k + 1} of {other}, which has '
                             f'{len(graph[other])}', 'in-goal needs count from 0; other-goal · n counts from 1')
    if errs:
        return errs
    label = lambda node: f'{node[0]} · {node[1] + 1}'
    seen, path = set(), []

    def visit(node):                                    # depth first; meeting ourselves again = a ring
        if node in path:
            return path[path.index(node):] + [node]
        if node in seen:
            return None
        seen.add(node)
        path.append(node)
        if node[0] not in graph:
            graph[node[0]] = _stored(node[0]) or []
        ms = graph[node[0]]
        for need in (ms[node[1]].get('needs', []) if node[1] < len(ms) else []):
            cyc = visit(_ref(node[0], need))
            if cyc:
                return cyc
        path.pop()
        return None
    for i in range(len(miles)):
        cyc = visit((gid, i))
        if cyc:
            return _err(f'milestones[{cyc[0][1]}].needs' if cyc[0][0] == gid else 'milestones',
                        'needs form a cycle: ' + ' → '.join(map(label, cyc)), 'remove one of these needs')
    return []


def _put_miles(gid, miles, keys, who, why, also=None, others=None):
    """also = other files for the same commit {name: content}, for example plan.json without the accepted item. others: see _write_all."""
    return _write_all(gid, {**(also or {}), 'milestones.json': {**_doc(gid), 'milestones': miles, '_keys': keys}}, who, why, others)


def _doc(gid):
    if not os.path.isfile(os.path.join(_dir(gid), 'goal.json')):
        raise KeyError(gid)
    return rjson(os.path.join(_dir(gid), 'milestones.json'), {'milestones': []})


ORDER = 'goals.milestones.order'                         # name of the API endpoint, and of its switch


def miles_keys(doc):
    """One lasting key for each milestone of milestones.json: it moves along, so two that are the same in every word stay apart.
    A file written before there were keys: by position, until its first change saves them."""
    keys, n = doc.get('_keys') or [], len(doc['milestones'])
    return keys if len(keys) == n else [f'm{i + 1}' for i in range(n)]


def miles_rev(doc):
    """Mark of all milestones together: it changes with every change, so also when positions moved."""
    return hashlib.sha256(json.dumps([doc['milestones'], miles_keys(doc)], sort_keys=True).encode()).hexdigest()[:16]


@_serial
def add_milestone(gid, milestone, who, why, also=None):
    """Add a milestone at the end (name, short, state, needs, maybe quests). Returns its position from 0."""
    doc = _doc(gid)
    miles = doc['milestones'] + [milestone]
    _put_miles(gid, miles, miles_keys(doc) + [uuid.uuid4().hex[:12]], who, why, also)
    return len(miles) - 1


@_serial
def edit_milestone(gid, index, changes, who, why, also=None):
    """Change fields of milestone number index; pass only those that change. rev (miles_rev, in progress()) = refuse when any milestone changed
    since. position, without other fields = move it to that place, from 0; over the API only while the switch of the order endpoint is on."""
    doc = _doc(gid)
    miles, fields = doc['milestones'], {k: v for k, v in changes.items() if k not in ('rev', 'position')}
    refuse = lambda path, message, hint: cs.SettingsError(f'{gid}/milestones.json', _err(path, message, hint))  # noqa: E731
    if 'position' in changes and who.startswith('api:'):
        from avalon import api_tokens                   # the API itself is calling, so it is loaded
        if not api_tokens.is_on(ORDER):
            raise api_tokens.DraftDenied(503, 'endpoint_disabled', f'{ORDER} is switched off on this install.')
    if 'rev' in changes and changes['rev'] != miles_rev(doc):
        raise refuse('rev', 'is not the present one: the milestones were changed after they were read', 'Read the goal again and send its new rev.')
    if not isinstance(index, int) or not 0 <= index < len(miles):
        raise refuse('index', f'no milestone at {index!r}', f'use 0 to {len(miles) - 1}')
    if 'position' in changes:
        to = changes['position']
        if fields or type(to) is not int or not 0 <= to < len(miles):
            raise refuse('position', f'cannot move to {to!r}', f'use 0 to {len(miles) - 1}, without other fields')
        order = [i for i in range(len(miles)) if i != index]
        return reorder_milestones(gid, order[:to] + [index] + order[to:], who, why, also)
    new = {**miles[index], **fields}
    if any(new[k] != miles[index][k] for k in ('name', 'short')):       # waiting drafts may call it by its old name
        also = _with_plan(gid, miles, also)
    miles[index] = new
    return _put_miles(gid, miles, miles_keys(doc), who, why, also)


def _with_plan(gid, miles, also, new=None):
    """also with plan.json, in which waiting drafts name their milestone by its position, no longer by its name. new = {old position: new}."""
    if 'plan.json' in (also or {}) or not os.path.isfile(os.path.join(_dir(gid), 'plan.json')):
        return also                                     # given: accept_milestone_change has moved its items already
    import goals_plan

    def pin(w):
        name = w['item'].get('milestone') if w['type'] == 'draft' else None
        at = next((i for i, m in enumerate(miles) if name in (m['name'], m['short'])), None) if isinstance(name, str) else None
        return w if at is None else {**w, 'item': {**w['item'], 'milestone': at}}
    doc = goals_plan._doc(gid)
    return {**(also or {}), 'plan.json': {**doc, 'waiting': [goals_plan._moved(pin(w), new or {}) for w in doc['waiting']]}}


@_serial
def reorder_milestones(gid, order, who, why, also=None):
    """order = the old positions in their new order, for example [2, 0, 1]. All that names a milestone by its position still means the same one:
    needs here and in other goals ('id · n'), waiting proposals, and the cards in the Backlog. An accepted proposal (also has plan.json) may
    leave out milestones that came after it: they keep their places and the named ones share out theirs."""
    doc = _doc(gid)
    miles, keys = doc['milestones'], miles_keys(doc)
    plan = (also or {}).get('plan.json')
    if plan and len(order) < len(miles) and len(set(order)) == len(order) and set(order) <= {*range(len(miles))}:
        import goals_plan
        named, order = dict(zip(sorted(order), order)), [*range(len(miles))]
        order = [named.get(i, i) for i in order]
        to = {old: i for i, old in enumerate(order)}    # accept_milestone_change moves the other proposals only for a whole order
        also = {**also, 'plan.json': {**plan, 'waiting': [goals_plan._moved(w, to) for w in plan['waiting']]}}
    if sorted(order) != [*range(len(miles))]:
        raise cs.SettingsError(f'{gid}/milestones.json', _err('order', f'{order!r} is not an order of 0-{len(miles) - 1}',
                                                              'list every current position exactly once'))
    new = {old: i for i, old in enumerate(order)}

    def moved(owner, ms):
        def one(need):
            other, k = _ref(owner, need)
            return need if other != gid or k not in new else new[k] if isinstance(need, int) else f'{gid} · {new[k] + 1}'
        return [{**m, 'needs': [one(n) for n in m['needs']]} for m in ms]
    others = {g['id']: {**doc, 'milestones': ms} for g in _all_goals() if g['id'] != gid
              and (ms := moved(g['id'], (doc := _doc(g['id']))['milestones'])) != doc['milestones']}
    here = moved(gid, miles)
    with _cards_moved(gid, new):
        return _put_miles(gid, [here[old] for old in order], [keys[old] for old in order], who, why, _with_plan(gid, miles, also, new), others)


@contextlib.contextmanager
def _cards_moved(gid, new):
    """The cards of the goal get the new positions of their milestones, and their old ones back when the change of the goal fails."""
    import nightly, requests
    path = Path(nightly.BACKLOG).absolute()
    if not path.is_file():
        yield
        return
    with requests._lock(Path(f'{path}.lock'), mode=0o640):
        data, mode = requests._read(path), path.stat().st_mode & 0o777
        was = [(t, t['milestone']) for t in data['tasks'] if t.get('goal') == gid and new.get(t.get('milestone'), t.get('milestone')) != t.get('milestone')]
        for t, at in was:
            t['milestone'] = new[at]
        if was:
            requests._write(path, data, mode)
        try:
            yield
        except BaseException:
            for t, at in was:
                t['milestone'] = at
            if was:
                requests._write(path, data, mode)
            raise


def write(gid, name, obj, who, why):
    """Write one file of a goal (goal.json, milestones.json, memory.json, instructions.md)."""
    if not os.path.isfile(os.path.join(_dir(gid), 'goal.json')):
        raise KeyError(gid)
    return _write_all(gid, {name: obj}, who, why)


def api_token(who):
    return who[4:] if who.startswith('api:') and who != 'api:owner' else None


def api_sources(goal):
    # Older goals already identify the creator. An owner edit must not launder token text.
    return set(goal.get('_api_tokens', [])) | ({tid} if (tid := api_token(goal['created_by'])) else set())


PLANNED = ('milestones.json', 'files.json', 'memory.json')      # files whose text the planner reads, next to goal.json and instructions.md


def _public(doc):
    return {k: v for k, v in doc.items() if not k.startswith('_')}


def marked(gid, tids):
    """goal.json with these tokens added to those whose text the planner reads."""
    goal = read(gid)['goal']
    goal['_api_tokens'] = sorted(api_sources(goal) | tids)
    if goal.get('weekly_budget') is None:
        goal['weekly_budget'] = BUDGET[0]               # old goals without a budget get the default
    return goal


@_serial
def put_instructions(gid, text, who, why):
    """Write instructions.md; refused above limits.instructions tokens."""
    if (tid := api_token(who)) and read(gid)['instructions'] != text:
        return _write_all(gid, {'goal.json': marked(gid, {tid}), 'instructions.md': text}, who, why)
    return write(gid, 'instructions.md', text, who, why)


@_serial
def patch_settings(gid, changes, who, why, week=None, now=None):
    """Change settings in goal.json; automation and limits may be partial. Refused when out of range, or when the content no longer fits.
    week = this_week(gid, ...), for a change that switches the goal on: refused while the budget is used up."""
    goal = read(gid)['goal']
    bad = [k for k in changes if k not in SETTINGS]
    if bad:
        raise cs.SettingsError(f'{gid}/goal.json', [{'path': k, 'message': f'{k} cannot be changed here',
                                                     'hint': 'change one of: ' + ', '.join(SETTINGS)} for k in bad])
    if changes.get('project') is not None and changes['project'] not in (known := projects.load()):     # checked here only: a project removed later must not lock the goal
        raise cs.SettingsError(f'{gid}/goal.json', _err('project', f'unknown project {changes["project"]!r}', f'use one of: {", ".join(sorted(known))}'))
    if (tid := api_token(who)) and any(changes[k] != goal[k] for k in {'name', 'purpose'} & changes.keys()):
        goal['_api_tokens'] = sorted(api_sources(goal) | {tid})
    if goal.get('weekly_budget') is None:
        goal['weekly_budget'] = BUDGET[0]               # old goal without a budget: the default
    if isinstance(changes.get('on'), bool) and changes['on'] != goal.get('on'):
        _affordable(goal, changes['on'], changes.get('weekly_budget', goal['weekly_budget']), week)
        goal['_switch'] = _switched(goal, changes['on'], who, why, 'owner', now)
    for k, v in changes.items():
        goal[k] = {**goal[k], **v} if k in ('automation', 'limits') and isinstance(v, dict) else v
    return _write_all(gid, {'goal.json': goal}, who, why)


MEMORY_KINDS = ('decided', 'not_doing')
MEMORY_FIELDS = ('title', 'words', 'date', 'source')


def _mem(gid, kind):
    if kind not in MEMORY_KINDS:
        raise cs.SettingsError(f'{gid}/memory.json', _err('kind', f'unknown kind {kind!r}', 'use one of: ' + ', '.join(MEMORY_KINDS)))
    if not os.path.isfile(os.path.join(_dir(gid), 'goal.json')):
        raise KeyError(gid)
    mem = read(gid)['memory']
    return mem, [*mem.get(kind, [])]


def _mem_index(gid, items, index):
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(items):
        raise cs.SettingsError(f'{gid}/memory.json', _err('index', f'no entry at {index!r}', f'use 0 to {len(items) - 1}'))


def _mem_put(gid, mem, kind, items, who, why, undo=None):
    mem = {**mem, kind: items}
    token = None
    if undo:
        token = uuid.uuid4().hex
        mem['_undo'] = {**mem.get('_undo', {}), token: {**undo, 'kind': kind, 'used': False}}
    _write_all(gid, {'memory.json': mem}, who, why)
    return token


@_serial
def add_memory(gid, kind, title, words, source, who, why, date=None, undo=False):
    """Add an entry to "decided" or "not doing"; words = the owner's exact words. Returns its position from 0, or with undo=True (position,
    token)."""
    mem, items = _mem(gid, kind)
    items.append({'title': title, 'words': words, 'date': date or datetime.date.today().isoformat(), 'source': source})
    token = _mem_put(gid, mem, kind, items, who, why, {'op': 'add', 'index': len(items) - 1, 'after': items[-1]} if undo else None)
    return (len(items) - 1, token) if undo else len(items) - 1


@_serial
def edit_memory(gid, kind, index, changes, who, why):
    """Change fields of an entry (title, words, date, source). Returns an undo token."""
    mem, items = _mem(gid, kind)
    _mem_index(gid, items, index)
    bad = [k for k in changes if k not in MEMORY_FIELDS]
    if bad:
        raise cs.SettingsError(f'{gid}/memory.json', [{'path': k, 'message': f'{k} cannot be changed here',
                                                       'hint': 'change one of: ' + ', '.join(MEMORY_FIELDS)} for k in bad])
    before = items[index]
    items[index] = {**before, **changes}
    return _mem_put(gid, mem, kind, items, who, why, {'op': 'edit', 'index': index, 'before': before, 'after': items[index]})


@_serial
def remove_memory(gid, kind, index, who, why):
    """Delete an entry. Returns an undo token."""
    mem, items = _mem(gid, kind)
    _mem_index(gid, items, index)
    before = items.pop(index)
    return _mem_put(gid, mem, kind, items, who, why, {'op': 'remove', 'index': index, 'before': before})


@_serial
def undo_memory(gid, token, who, why):
    """Put an entry back as it was before a change or deletion (an added one is removed), as a new commit. Refused for an unknown or used token."""
    if not os.path.isfile(os.path.join(_dir(gid), 'goal.json')):
        raise KeyError(gid)
    mem = read(gid)['memory']
    rec = mem.get('_undo', {}).get(token) if isinstance(token, str) else None
    if rec is None or rec['used']:
        raise cs.SettingsError(f'{gid}/memory.json', _err('token', 'unknown or already used undo token' if rec is None else 'undo token already used',
                                                          'use the token returned by add_memory, edit_memory or remove_memory, once'))
    kind, items = rec['kind'], [*mem.get(rec['kind'], [])]
    if rec['op'] in ('edit', 'add'):
        i = rec['index']                    # still at its place? Else find it by its content
        at = i if i < len(items) and items[i] == rec['after'] else items.index(rec['after']) if rec['after'] in items else None
        if at is None:
            raise cs.SettingsError(f'{gid}/memory.json', _err('token', f'the {rec["op"]}ed entry changed or is gone',
                                                              'undo later edits or removals of that entry first'))
        if rec['op'] == 'add':
            items.pop(at)
        else:
            items[at] = rec['before']
    else:
        items.insert(min(rec['index'], len(items)), rec['before'])
    mem = {**mem, '_undo': {**mem['_undo'], token: {**rec, 'used': True}}}
    _mem_put(gid, mem, kind, items, who, why)


def _slug(sentence):
    words = re.findall(r'[a-z0-9]+', sentence.lower())
    s = '-'.join(words)[:40].strip('-') or 'goal'
    base, n = s, 2
    while os.path.exists(os.path.join(goals_dir(), s)):
        s, n = f'{base}-{n}', n + 1
    return s


@_serial
def create(sentence, who):
    """Make a goal from one sentence: defaults for the rest, no milestones, empty memory. Returns goal.json."""
    sentence = ' '.join((sentence or '').split())
    if not sentence:
        raise ValueError('a goal needs one sentence')
    gid = _slug(sentence)
    goal = {'id': gid, 'name': sentence[:80], 'purpose': sentence, 'on': True, 'approval': 'guarded',
            'automation': {'batch': True, 'sched': False, 'every': 'week'}, 'limits': dict(LIMITS),
            'weekly_budget': BUDGET[0], 'data_boundary': [*BOUNDARY], 'relations': [], 'conversation': 'ready',
            'created_by': who}
    if tid := api_token(who):
        goal['_api_tokens'] = [tid]
    _write_all(gid, {'goal.json': goal, 'milestones.json': {'milestones': []},
                     'memory.json': {'background': '', 'summaries': [], 'files': []}, 'instructions.md': '',
                     'files.json': {'files': [], 'links': []}},
               who, f'create goal {gid}')
    return goal


def read(gid):
    """{goal, milestones, memory, instructions}. KeyError when there is no such goal."""
    d = _dir(gid)
    goal = rjson(os.path.join(d, 'goal.json'))
    if goal is None:
        raise KeyError(gid)
    with open(os.path.join(d, 'instructions.md')) as f:
        instructions = f.read()
    return {'goal': goal, 'milestones': rjson(os.path.join(d, 'milestones.json'), {'milestones': []})['milestones'],
            'memory': rjson(os.path.join(d, 'memory.json'), {'background': '', 'summaries': [], 'files': []}),
            'instructions': instructions}


def list_goals():
    """goal.json of all goals, sorted by id."""
    d = goals_dir()
    return [g for n in sorted(os.listdir(d)) if isinstance(g := rjson(os.path.join(d, n, 'goal.json')), dict)]


list = list_goals                                       # the public name is list(); inside, it would hide the built-in


def _folder(gid):
    if not isinstance(gid, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]*', gid):
        return None
    d = os.path.join(paths.get('PRIVATE'), 'goals', gid)
    return d if os.path.isfile(os.path.join(d, 'goal.json')) else None


def milestones_of(gid):
    """Milestones of a goal, or None. Read-only: creates no folder and no repository, so checks of a card may use it."""
    d = _folder(gid)
    return None if d is None else rjson(os.path.join(d, 'milestones.json'), {'milestones': []}).get('milestones', [])


def miles_or_none(gid):
    """milestones_of for a file somebody broke by hand: what is no milestone becomes an empty one at the same position. None only without the goal."""
    if (d := _folder(gid)) is None:
        return None
    many = type([])                                     # the name list is taken here, see above
    doc = rjson(os.path.join(d, 'milestones.json'))
    miles = doc.get('milestones') if isinstance(doc, dict) else None
    return [m if isinstance(m, dict) and isinstance(m.get('quests', []), many) else {} for m in miles] if isinstance(miles, many) else []


def card_state(card, runs=None):
    """State of a card, read each time: its step in quest-runs/<id>.json, parked when it is in parked/, else its status in the work list."""
    runs = runs or os.path.join(paths.get('STATE'), 'quest-runs')
    if card.get('status') != 'done':
        run = rjson(os.path.join(runs, f'{card["id"]}.json'))
        if isinstance(run, dict) and run.get('step'):
            return run['step']
        if os.path.isfile(os.path.join(runs, 'parked', f'{card["id"]}.json')):
            return 'parked'
    return card.get('status') or 'todo'


WAITING = ('parked', 'paused', 'confirm')               # parked, paused, or waits for the owner's confirmation


def progress(gid, backlog_path=None, runs=None):
    """{done, total, waiting, milestones: [{name, short, state, key, rev, cards: [{id, title, state}]}], unassigned}. key, rev: see miles_keys, miles_rev.
    done and total count milestones. Cards are read from the work list and quest-runs each time and never written into the goal."""
    if milestones_of(gid) is None:
        raise KeyError(gid)
    doc = _doc(gid)                                     # read once: the rev must belong to the milestones shown with it
    miles, keys, rev = doc['milestones'], miles_keys(doc), miles_rev(doc)
    import nightly
    tasks = (nightly.rjson(str(backlog_path or nightly.BACKLOG)) or {}).get('tasks', [])
    mine = [t for t in tasks if t.get('goal') == gid or any(t.get('id') in m.get('quests', []) for m in miles)]
    row = lambda t: {'id': t['id'], 'title': t.get('title', ''), 'state': card_state(t, runs)}  # noqa: E731
    out = [{'name': m['name'], 'short': m['short'], 'state': m['state'], 'key': keys[i], 'rev': rev,
            'cards': [row(t) for t in mine if t.get('goal') == gid and t.get('milestone') == i or t.get('id') in m.get('quests', [])]}
           for i, m in enumerate(miles)]
    states = [card_state(t, runs) for t in mine]
    return {'done': sum(m['state'] == 'done' for m in miles), 'total': len(miles),
            'waiting': sum(s in WAITING for s in states), 'milestones': out,
            'unassigned': [row(t) for t in mine if t.get('milestone') is None and not any(t['id'] in m.get('quests', []) for m in miles)]}


# ---------- Switches and weekly budget ----------
ALL = '_all.json'                                       # <PRIVATE>/goals/_all.json: {on, tz, log}; no goal id begins with _
TZ_DEFAULT, LOG_KEEP = 'Asia/Taipei', 50
NOTICES = 'goal-notices.jsonl'                          # in <STATE>: messages for the owner about budgets


def _zone(name):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name) if isinstance(name, str) and name else None
    except Exception:
        return None


def _stamp(now=None):
    return datetime.datetime.fromtimestamp(now or time.time()).astimezone().isoformat(timespec='seconds')


def _need(who, why, on):
    if not isinstance(on, bool):
        raise cs.SettingsError('switch', _err('on', 'is required: true or false', 'Send on: true or on: false.'))
    if not (isinstance(who, str) and who and isinstance(why, str) and why.strip()):
        raise cs.SettingsError('switch', _err('why', 'is required: say why the switch changes', 'One short sentence.'))


def _switched(goal, on, who, why, reason, now=None, **extra):
    log = [*(goal.get('_switch') or {}).get('log', []), {'on': on, 'by': who, 'at': _stamp(now), 'why': why, 'reason': reason, **extra}]
    return {'reason': None if on else reason, 'log': log[-LOG_KEEP:]}


def all_switch():
    """The main switch {on, tz, log}, read-only. No file = on, Taipei. tz = the owner's time zone: it says when a week begins."""
    v = rjson(os.path.join(paths.get('PRIVATE'), 'goals', ALL), {})
    v = v if isinstance(v, dict) else {}
    return {'on': v.get('on') is not False, 'tz': v['tz'] if _zone(v.get('tz')) else TZ_DEFAULT, 'log': v.get('log') or []}


@_serial
def set_all(on, who, why, tz=None, now=None):
    """Set the main switch (and time zone), in one commit "<who>: <why>". Returns the new {on, tz, log}."""
    _need(who, why, on)
    if tz is not None and not _zone(tz):
        raise cs.SettingsError(ALL, _err('tz', f'{tz!r} is not a known time zone', 'Use an IANA name such as Asia/Taipei.'))
    cur = all_switch()
    new = {'on': on, 'tz': tz or cur['tz'],
           'log': [*cur['log'], {'on': on, 'by': who, 'at': _stamp(now), 'why': why, 'reason': 'owner'}][-LOG_KEEP:]}
    p, text = os.path.join(goals_dir(), ALL), json.dumps(new, ensure_ascii=False, indent=1) + '\n'
    if secretscan.scan_text(ALL, text):
        raise ValueError(f'refusing to write {ALL}: looks like a secret')
    with cs._lock():
        old = Path(p).read_bytes() if os.path.isfile(p) else None
        with open(os.open(f'{p}.tmp', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
            f.write(text)
        os.replace(f'{p}.tmp', p)
        cs._commit(paths.get('PRIVATE'), [p], f'{who}: all goals {"on" if on else "off"}: {why}', undo=lambda: cs._restore(p, old))
    return new


@_serial
def set_switch(gid, on, who, why, reason='owner', now=None, week=None, **extra):
    """Switch a goal on or off and note {on, by, at, why, reason}; reason is owner or budget. week = this_week(gid, ...), to switch on:
    refused while the budget is used up, because the next check would switch it off again."""
    _need(who, why, on)
    goal = read(gid)['goal']
    if goal.get('weekly_budget') is None:
        goal['weekly_budget'] = BUDGET[0]               # old goal without a budget: the default
    _affordable(goal, on, goal['weekly_budget'], week)
    goal.update(on=on, _switch=_switched(goal, on, who, why, reason, now, **extra))
    return _write_all(gid, {'goal.json': goal}, who, f'switch {gid} {"on" if on else "off"}: {why}')


def switch_state(goal):
    sw = goal.get('_switch') or {}
    return {'on': goal.get('on') is not False, 'reason': None if goal.get('on') is not False else sw.get('reason') or 'owner',
            'log': sw.get('log') or []}


def _all_goals():
    d = os.path.join(paths.get('PRIVATE'), 'goals')
    return [g for n in (sorted(os.listdir(d)) if os.path.isdir(d) else []) if isinstance(g := rjson(os.path.join(d, n, 'goal.json')), dict)]


def quests_of(gid, tasks):
    """Cards of a goal: those with this goal in their field, or listed in one of its milestones."""
    listed = {q for m in (milestones_of(gid) or []) for q in m.get('quests', [])}
    return [t['id'] for t in tasks if isinstance(t, dict) and t.get('id') and (t.get('goal') == gid or t['id'] in listed)]


def project_of(gid):
    """The project this goal's cards change (goal.json `project`); None = Avalon itself, like a card without a project."""
    return read(gid)['goal'].get('project')


def goal_of(card):
    if isinstance(card.get('goal'), str) and card['goal']:
        return card['goal']
    return _listed(card.get('id'))[0]


def place_of(card):
    """(goal, position of the milestone) a card belongs to: its own fields first, else the milestone that lists it. No goal: (None, None)."""
    own, at = card.get('goal'), card.get('milestone')
    if not (isinstance(own, str) and own):
        return _listed(card.get('id'))
    return own, _listed(card.get('id'), own)[1] if at is None else at


def _listed(qid, gid=None):
    """(goal, position) of the first milestone that lists this card, in every goal or only in gid. A goal whose files are broken lists nothing:
    it must not stop the cards of the others."""
    try:
        every = [g.get('id') for g in _all_goals()]
    except OSError:                                     # a folder that went away or cannot be read
        every = []
    for g in every:
        if gid is None or g == gid:
            for i, m in enumerate(miles_or_none(g) or []):
                if qid in m.get('quests', []):
                    return g, i
    return None, None


def build_instructions(card):
    """Instructions of the card's goal for the build prompt, cut to limits.instructions -> (gid, text, revision); None without a goal.
    revision = first 12 digits of a sha256 over the full text (empty text has one too). Read-only."""
    gid = goal_of(card or {})
    if not gid or milestones_of(gid) is None:
        return None
    g = read(gid)
    full = g['instructions'] or ''
    cap, text = {**LIMITS, **(g['goal'].get('limits') or {})}['instructions'], full
    while text and tokens(text) > cap:
        text = text[:int(len(text) * 0.9) - 1]
    return gid, text, hashlib.sha256(full.encode()).hexdigest()[:12]


def prompt_lines(task, st, vendor=None):
    """Lines for the build prompt. Notes {goal, revision} in st['goal_instructions'], for the ledger.
    Nothing when the goal does not allow this vendor to see its data. Dispatch should not have chosen it; this is the second barrier."""
    if not (gi := build_instructions(task)) or (vendor and not vendor_allowed(gi[0], vendor)[0]):
        return []
    st['goal_instructions'] = {'goal': gi[0], 'revision': gi[2]}
    return ['', f'目標 {gi[0]} 的指示:', gi[1]] if gi[1].strip() else []


def vendor_allowed(gid, vendor):
    """May this vendor see the data of the goal? (yes or no, reason code). No list of vendors in goal.json = all may."""
    allowed = (rjson(os.path.join(paths.get('PRIVATE'), 'goals', gid, 'goal.json')) or {}).get('vendors') if gid else None
    ok = allowed is None or (vendor or '').lower() in [v.lower() for v in allowed]   # always a list of strings, by the schema
    return ok, None if ok else 'goal_vendor_not_allowed'


def blocked_vendors(gid, vendors):
    return [v for v in vendors if v and not vendor_allowed(gid, v)[0]]


def hold(card):
    """Start rule goal_off: goal or main switch off -> (reason, params); None otherwise or without a goal. Read-only."""
    gid = goal_of(card or {})
    if gid is None:
        return None
    if not all_switch()['on']:
        return f'all goals are switched off; {gid} waits', {'goal': gid, 'switch': 'all', 'reason': 'owner'}
    g = rjson(os.path.join(paths.get('PRIVATE'), 'goals', gid, 'goal.json')) if re.fullmatch(r'[a-z0-9][a-z0-9-]*', gid) else None
    if not isinstance(g, dict) or g.get('on') is not False:
        return None
    why = switch_state(g)['reason']
    return f'goal {gid} is switched off ({why}); its quests wait', {'goal': gid, 'switch': 'goal', 'reason': why}


def week_start(now, tz=None):
    """Monday 00:00 of this week in the owner's time zone, as epoch."""
    z = _zone(tz or all_switch()['tz']) or _zone(TZ_DEFAULT)
    d = datetime.datetime.fromtimestamp(now, z).date()
    return datetime.datetime.combine(d - datetime.timedelta(days=d.weekday()), datetime.time(0), z).timestamp()


def week_spend(gid, tasks, now, rows, equiv=None, tz=None):
    """Spent this week in API-equivalent dollars (as in quest_ledger): (sum, {card id: amount}). Only jobs that began this week."""
    import quest_ledger
    since, ids = week_start(now, tz), quests_of(gid, tasks)
    mine = [r for r in rows if r.get('request') in ids and isinstance(r.get('ts'), (int, float)) and r['ts'] >= since]
    per = {q: quest_ledger.build(q, since, now, mine, equiv=equiv)['equiv_usd_total'] for q in ids}
    per = {q: round(v, 4) for q, v in per.items() if v}
    return round(sum(per.values()), 4), per


def next_week(now, tz=None):
    """The Monday on which the next week begins in the owner's time zone, as YYYY-MM-DD."""
    tz = tz or all_switch()['tz']
    d = datetime.datetime.fromtimestamp(week_start(now, tz), _zone(tz) or _zone(TZ_DEFAULT)).date()
    return (d + datetime.timedelta(days=7)).isoformat()


def this_week(gid, backlog, state_dir=None, now=None):
    """For set_switch and patch_settings: a function tz -> {spent, monday, tz}, the sum check_budgets will see and when the next week begins.
    None when it cannot be read. It reads a large file, so call it before a function that takes the lock. The function reads no large file:
    the writer asks it under the lock, with the time zone of that moment, which may have changed since."""
    def look(tz):
        try:
            return {'spent': week_spend(gid, tasks, now, rows, tz=tz)[0], 'monday': next_week(now, tz), 'tz': tz}
        except Exception as e:
            return unread(e)

    def unread(e):
        print(f'what goal {gid} spent this week cannot be read, it may be switched on: {type(e).__name__}: {e}', file=sys.stderr)
    try:
        import quest_ledger
        now = now or time.time()
        with open(backlog, encoding='utf-8') as f:
            tasks = json.load(f)['tasks']
        ids = quests_of(gid, tasks)
        rows = [r for r in quest_ledger._dispatch_rows(state_dir or paths.STATE) if r.get('request') in ids]
        first = look(all_switch()['tz'])
    except Exception as e:
        return unread(e)
    return first and (lambda tz: first if tz == first['tz'] else look(tz))


def _way_out(spent, monday, tz):
    """How a goal that used up its budget can be switched on again, for the owner. Above the highest budget only the new week is left."""
    day = f'Monday {monday} ({tz})'
    return (f'Raise weekly_budget above ${spent:.2f} or wait until {day}, then switch it on.' if spent < BUDGET[1] else
            f'${BUDGET[1]} is the highest budget, so wait until {day}, then switch it on.')


def _affordable(goal, on, budget, week):
    """Refuse to switch on a goal that is off and has used up its budget. A budget that is no number or out of range is refused by check()."""
    if not on or goal.get('on') is not False or not week or not (week := week(all_switch()['tz'])):
        return
    if not isinstance(budget, (int, float)) or not BUDGET[0] <= budget <= min(BUDGET[1], week['spent']):
        return
    name = goal.get('name') or goal['id']
    raise cs.SettingsError(f'{goal["id"]}/goal.json', [{
        **_err('on', f'{name} stays off: it spent ${week["spent"]:.2f} of its ${budget} weekly budget since Monday', _way_out(**week))[0],
        'over_budget': {**week, 'name': name, 'budget': budget, 'highest': BUDGET[1]}}])


def _trip(gid, tasks, now, rows, equiv, sd):
    """Switch off one goal when it has spent its weekly_budget. Returns the message for the owner, or None.
    First without the lock; a goal to switch off, or one that cannot be read, is looked at again under it: the owner may just have changed it."""
    locked = getattr(_held, 'on', False)
    if not isinstance(g := rjson(os.path.join(paths.get('PRIVATE'), 'goals', gid, 'goal.json')), dict):
        if not locked:
            return _serial(_trip)(gid, tasks, now, rows, equiv, sd)
        raise ValueError('goal.json is missing or cannot be read')
    if g.get('on') is False:
        return None
    seen, log = now, switch_state(g)['log']             # a tick keeps the time it began; switched on since then, in a new week: that week counts
    if log and log[-1].get('on'):
        now = max(now, datetime.datetime.fromisoformat(log[-1]['at']).timestamp())
    spent, per = week_spend(gid, tasks, now, rows, equiv)
    budget = BUDGET[0] if g.get('weekly_budget') is None else g['weekly_budget']
    if spent < budget:
        return None
    if not locked:
        return _serial(_trip)(gid, tasks, seen, rows, equiv, sd)
    why = f'spent ${spent:.2f} of the ${budget} weekly budget'
    set_switch(gid, False, 'ai: budget breaker', why, 'budget', now, spent=per)
    n = {'ts': _stamp(now), 'for': 'owner', 'goal': gid, 'kind': 'budget', 'budget': budget, 'spent': spent, 'quests': per,
         'message': f'{g.get("name") or gid} was switched off: {why}. It stays off. {_way_out(spent, next_week(now), all_switch()["tz"])}'}
    os.makedirs(sd, exist_ok=True)
    with open(os.path.join(sd, NOTICES), 'a', encoding='utf-8') as f:
        f.write(json.dumps(n, ensure_ascii=False) + '\n')
    return n


def check_budgets(tasks, now=None, rows=None, equiv=None, state_dir=None):
    """Switch off each goal that has spent its weekly_budget (reason budget) and tell the owner. Returns the messages.
    Goals that are off are not looked at, so there is one message. A new week does not switch a goal on; only the owner does (set_switch).
    A goal that cannot be checked is named on stderr (the scheduler's log), and the others are checked all the same."""
    import quest_ledger
    now, tasks = now or time.time(), [*tasks]
    sd = state_dir or paths.STATE
    rows = quest_ledger._dispatch_rows(sd) if rows is None else rows
    d, out = os.path.join(paths.get('PRIVATE'), 'goals'), []
    for gid in sorted(os.listdir(d)) if os.path.isdir(d) else []:
        try:
            if not os.path.isdir(p := os.path.join(d, gid)) or not os.listdir(p):
                continue                                # _all.json, or an empty folder; files without a goal.json are a broken goal
            if n := _trip(gid, tasks, now, rows, equiv, sd):
                out.append(n)
        except Exception as e:
            print(f'budget check of goal {gid} failed, its budget is NOT enforced: {type(e).__name__}: {e}', file=sys.stderr)
    return out
