"""Goals: one folder <PRIVATE>/goals/<id>/ each, with goal.json, milestones.json, memory.json and instructions.md. Every write is checked against
schemas/goal*.jsonschema and the token limits in goal.json (always counted by tokens(); large files are not stored here, only their path and a
summary). Not valid: config_store.SettingsError with [{path, message, hint}], nothing changed. Looks like a secret: ValueError. Writing uses
the lock and commit of config_store: one write = one commit "<who>: <why>", undone when the commit fails. Switches: on for each goal, and a
main switch in _all.json; each change notes who, when and why. When a goal has spent its weekly_budget, check_budgets switches it off (reason
budget) and tells the owner; a new week does not switch it on. The start rule goal_off asks hold(). No model is called here. Fields:
docs/settings/goals.md."""
import datetime, fcntl, functools, json, os, re, shutil, tempfile, time, uuid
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


def _write_all(gid, docs, who, why):
    """docs = {file name: content}. All are checked before one is written; one commit; put back after an error. True = something changed."""
    d = _dir(gid)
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
        errs = _needs_errors(gid, docs['milestones.json']['milestones'])
        if errs:
            raise cs.SettingsError(f'{gid}/milestones.json', errs)
    if 'goal.json' in docs and limits and os.path.isfile(os.path.join(d, 'goal.json')):
        cur = read(gid)                                 # a limit cannot go below what is there already
        for name, obj in (('memory.json', cur['memory']), ('instructions.md', cur['instructions'])):
            errs = [] if name in docs else check(name, obj, limits)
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
                for name, text in texts.items():
                    p = os.path.join(d, name)
                    tmp, old = Path(staging, name), Path(staging, name + '.old')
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


def _needs_errors(gid, miles):
    """Errors in needs: no such milestone or goal, or a ring (also through other goals), which is named as a whole."""
    errs, graph = [], {gid: miles}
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


def _put_miles(gid, miles, who, why, also=None):
    """also = other files for the same commit {name: content}, for example plan.json without the accepted item."""
    return _write_all(gid, {**(also or {}), 'milestones.json': {**_doc(gid), 'milestones': miles}}, who, why)


def _doc(gid):
    if not os.path.isfile(os.path.join(_dir(gid), 'goal.json')):
        raise KeyError(gid)
    return rjson(os.path.join(_dir(gid), 'milestones.json'), {'milestones': []})


def add_milestone(gid, milestone, who, why, also=None):
    """Add a milestone at the end (name, short, state, needs, maybe quests). Returns its position from 0."""
    miles = _doc(gid)['milestones'] + [milestone]
    _put_miles(gid, miles, who, why, also)
    return len(miles) - 1


def edit_milestone(gid, index, changes, who, why, also=None):
    """Change fields of milestone number index; pass only those that change."""
    miles = _doc(gid)['milestones']
    if not isinstance(index, int) or not 0 <= index < len(miles):
        raise cs.SettingsError(f'{gid}/milestones.json', _err('index', f'no milestone at {index!r}',
                                                              f'use 0 to {len(miles) - 1}'))
    miles[index] = {**miles[index], **changes}
    return _put_miles(gid, miles, who, why, also)


def reorder_milestones(gid, order, who, why, also=None):
    """order = the old positions in their new order, for example [2, 0, 1]. needs in this goal still point to the same milestones.
    References from other goals ('id · n') are not changed."""
    miles = _doc(gid)['milestones']
    if sorted(order) != [*range(len(miles))]:
        raise cs.SettingsError(f'{gid}/milestones.json', _err('order', f'{order!r} is not an order of 0-{len(miles) - 1}',
                                                              'list every current position exactly once'))
    new = {old: i for i, old in enumerate(order)}
    out = [{**miles[old], 'needs': [new[n] if isinstance(n, int) and n in new else n for n in miles[old]['needs']]}
           for old in order]
    return _put_miles(gid, out, who, why, also)


def write(gid, name, obj, who, why):
    """Write one file of a goal (goal.json, milestones.json, memory.json, instructions.md)."""
    if not os.path.isfile(os.path.join(_dir(gid), 'goal.json')):
        raise KeyError(gid)
    return _write_all(gid, {name: obj}, who, why)


def _serial(fn):
    """Read, change and write a goal as one step: no lost additions, and an undo token works once. A lock of its own: _write_all needs cs._lock."""
    @functools.wraps(fn)
    def run(*a, **k):
        root = paths.get('PRIVATE')
        gd = os.path.join(root, '.git')
        with open(os.open(os.path.join(gd if os.path.isdir(gd) else root, 'goals-memory.lock'), os.O_WRONLY | os.O_CREAT, 0o600)) as f:
            fcntl.flock(f, fcntl.LOCK_EX)        # closing the file lets it go
            return fn(*a, **k)
    return run


def api_token(who):
    return who[4:] if who.startswith('api:') and who != 'api:owner' else None


def api_sources(goal):
    # Older goals already identify the creator. An owner edit must not launder token text.
    return set(goal.get('_api_tokens', [])) | ({tid} if (tid := api_token(goal['created_by'])) else set())


@_serial
def put_instructions(gid, text, who, why):
    """Write instructions.md; refused above limits.instructions tokens."""
    if tid := api_token(who):
        g = read(gid)
        if g['instructions'] != text:
            goal = g['goal']
            goal['_api_tokens'] = sorted(api_sources(goal) | {tid})
            if goal.get('weekly_budget') is None:
                goal['weekly_budget'] = BUDGET[0]       # old goals without a budget get the default
            return _write_all(gid, {'goal.json': goal, 'instructions.md': text}, who, why)
    return write(gid, 'instructions.md', text, who, why)


@_serial
def patch_settings(gid, changes, who, why):
    """Change settings in goal.json; automation and limits may be partial. Refused when out of range, or when the content no longer fits."""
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
        goal['_switch'] = _switched(goal, changes['on'], who, why, 'owner')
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


def milestones_of(gid):
    """Milestones of a goal, or None. Read-only: creates no folder and no repository, so checks of a card may use it."""
    if not isinstance(gid, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]*', gid):
        return None
    d = os.path.join(paths.get('PRIVATE'), 'goals', gid)
    if not os.path.isfile(os.path.join(d, 'goal.json')):
        return None
    return rjson(os.path.join(d, 'milestones.json'), {'milestones': []}).get('milestones', [])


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
    """{done, total, waiting, milestones: [{name, short, state, cards: [{id, title, state}]}], unassigned}.
    done and total count milestones. Cards are read from the work list and quest-runs each time and never written into the goal."""
    miles = milestones_of(gid)
    if miles is None:
        raise KeyError(gid)
    import nightly
    tasks = (nightly.rjson(str(backlog_path or nightly.BACKLOG)) or {}).get('tasks', [])
    mine = [t for t in tasks if t.get('goal') == gid or any(t.get('id') in m.get('quests', []) for m in miles)]
    row = lambda t: {'id': t['id'], 'title': t.get('title', ''), 'state': card_state(t, runs)}  # noqa: E731
    out = [{'name': m['name'], 'short': m['short'], 'state': m['state'],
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
def set_switch(gid, on, who, why, reason='owner', now=None, **extra):
    """Switch a goal on or off and note {on, by, at, why, reason}; reason is owner or budget."""
    _need(who, why, on)
    goal = read(gid)['goal']
    goal.setdefault('weekly_budget', BUDGET[0])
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
    return next((g['id'] for g in _all_goals() if any(card.get('id') in m.get('quests', []) for m in milestones_of(g['id']) or [])), None)


def build_instructions(card):
    """Instructions of the card's goal for the build prompt, cut to limits.instructions -> (gid, text, revision); None without a goal.
    revision = first 12 digits of a sha256 over the full text (empty text has one too). Read-only."""
    import hashlib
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


def check_budgets(tasks, now=None, rows=None, equiv=None, state_dir=None):
    """Switch off each goal that has spent its weekly_budget (reason budget) and tell the owner. Returns the messages.
    Goals that are off are not looked at, so there is one message. A new week does not switch a goal on; only the owner does."""
    import quest_ledger
    now, tasks = now or time.time(), [*tasks]
    sd = state_dir or paths.STATE
    rows = quest_ledger._dispatch_rows(sd) if rows is None else rows
    out = []
    for g in _all_goals():
        if g.get('on') is False:
            continue
        spent, per = week_spend(g['id'], tasks, now, rows, equiv)
        budget = g.get('weekly_budget', BUDGET[0])
        if spent < budget:
            continue
        why = f'spent ${spent:.2f} of the ${budget} weekly budget'
        set_switch(g['id'], False, 'ai: budget breaker', why, 'budget', now, spent=per)
        n = {'ts': _stamp(now), 'for': 'owner', 'goal': g['id'], 'kind': 'budget', 'budget': budget, 'spent': spent, 'quests': per,
             'message': f'{g.get("name") or g["id"]} was switched off: {why}. It stays off until you switch it on.'}
        os.makedirs(sd, exist_ok=True)
        with open(os.path.join(sd, NOTICES), 'a', encoding='utf-8') as f:
            f.write(json.dumps(n, ensure_ascii=False) + '\n')
        out.append(n)
    return out
