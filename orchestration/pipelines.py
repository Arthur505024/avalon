#!/usr/bin/env python3
"""Pipelines as data: every kind of card has steps, and edges between them (forward edges and declared back edges). quest_runner moves a card only
through next_step; the exceptions write an end state (done, parked, post-stopped). validate() checks a pipeline: scope, test and review before
merge or push, merge and verify before deploy, approve before spawn, every path ends in done or parked, no loop except over back=True edges, no
merge / push / deploy in a report. The mothership part (MOTHERSHIP_EDGES) is fixed: a template sets only MOTHERSHIP_PARAMS."""
import copy, os

import schema_check

# Not named .json: schemas/*.json are the settings files of the user, and each of them needs a section in the docs. This one describes internal data
SCHEMA = os.path.join(schema_check.SCHEMA_DIR, 'pipeline.jsonschema')

TERMINAL = ('done', 'parked')
KINDS = ('model', 'test', 'deploy')                                              # model calls / test slots / deploy lock; live = holds a slot
GATES = {'merge': ('scope', 'test', 'review'), 'push': ('scope', 'test', 'review'), 'deploy': ('merge', 'verify')}
FAMILIES = ('change', 'report', 'plan')                                         # pipeline families; none given = change
FORBIDDEN = {'report': ('merge', 'push', 'deploy')}                              # a report never merges, pushes or deploys
FAMILY_GATES = {'plan': {'spawn': ('approve',)}}                                 # cards need an approval before they are created
SLOT_MAX, LABEL_MAX = 7, 8                                                       # at most 7 stages; 8 letters fit into one on a 390 px phone
MOTHERSHIP_PARAMS = ('max_children', 'final_cmd', 'child_kind', 'child_template')   # all that a template may change in a mothership


def _e(src, on, dst, back=False):
    return dict({'from': src, 'on': on, 'to': dst}, **({'back': True} if back else {}))


def _r(*uses, live=True, **modes):
    return dict({'uses': list(uses), 'live': live}, **({'modes': modes} if modes else {}))


PIPELINES = {'change': {
    'start': 'read',
    'slots': [{'label': 'build', 'steps': ['read', 'build', 'scope']}, {'label': 'test', 'steps': ['test']},
              {'label': 'review', 'steps': ['review']}, {'label': 'deploy', 'steps': ['merge', 'verify', 'deploy', 'post', 'post-stopped', 'landing', 'remote']},
              {'label': 'confirm', 'steps': ['confirm']}],                      # stages on the board; for motherships see MOTHERSHIP_SLOTS
    'steps': ['read', 'plan', 'children', 'final', 'build', 'scope', 'test', 'review', 'merge', 'verify',
              'confirm', 'deploy', 'post', 'post-stopped', 'remote', 'landing', 'done', 'parked'],
    'resources': {                                                               # read by the scheduler and the runner through steps_using
        'read': _r('model'), 'plan': _r('model'), 'children': _r(live=False),
        'final': _r('model', cmd=_r('test', live=False)),                        # final: a review uses a model, a command uses a test slot
        'build': _r('model'), 'scope': _r(), 'test': _r('test'), 'review': _r('model'),
        'merge': _r('test'), 'verify': _r('test', 'deploy'),                    # both run tests; a card in verify or post blocks other deploys
        'confirm': _r(live=False),                                               # waits for the owner only (OWNER_WAITS), so it holds no slot
        'deploy': _r('deploy', tests=_r('test')), 'post': _r('deploy'), 'post-stopped': _r(), 'remote': _r(), 'landing': _r(),
        'done': _r(live=False), 'parked': _r(live=False)},
    'edges': [
        _e('read', 'simple', 'build'), _e('read', 'heavy', 'plan'), _e('read', 'remote', 'remote'), _e('read', 'fail', 'parked'),
        _e('plan', 'ok', 'children'), _e('plan', 'fail', 'parked'),             # heavy card: plan, child cards, check of the whole
        _e('children', 'ok', 'final'), _e('children', 'fail', 'parked'),
        _e('final', 'ok', 'done'), _e('final', 'fix', 'children', back=True), _e('final', 'fail', 'parked'),   # fix = one more child card
        _e('build', 'ok', 'scope'), _e('build', 'fail', 'parked'),
        *[_e(s, 'heavy', 'plan') for s in ('build', 'scope', 'test', 'review')],  # grew to heavy before it had a work copy
        _e('scope', 'ok', 'test'), _e('scope', 'retry', 'build', back=True), _e('scope', 'fail', 'parked'),
        _e('test', 'ok', 'review'), _e('test', 'retry', 'build', back=True), _e('test', 'fail', 'parked'),
        _e('test', 'refreshed', 'merge', back=True),                            # tested again after main was merged in; the review stands
        _e('review', 'accept', 'merge'), _e('review', 'reject', 'build', back=True), _e('review', 'fail', 'parked'),
        _e('merge', 'merged', 'verify'), _e('merge', 'pushed', 'landing'), _e('merge', 'refresh', 'test', back=True),
        _e('merge', 'conflict', 'parked'),                                       # merged here, or pushed: someone else merges it
        _e('verify', 'ok', 'post'), _e('verify', 'deploy', 'deploy'), _e('verify', 'fail', 'post-stopped'),
        _e('verify', 'confirm', 'confirm'), _e('confirm', 'ok', 'deploy'), _e('confirm', 'fail', 'parked'),   # a visible change waits for the owner
        _e('deploy', 'ok', 'post'), _e('deploy', 'fail', 'post-stopped'),
        _e('landing', 'landed', 'post'), _e('landing', 'updated', 'scope', back=True), _e('landing', 'fail', 'parked'),
        _e('remote', 'done', 'done'), _e('remote', 'fail', 'parked'),             # another machine does the work and reports back
        _e('post', 'ok', 'done'), _e('post-stopped', 'ok', 'parked')]},
    'report': {                                                                  # compute, check sources and numbers, review, put into reports/
    'family': 'report', 'start': 'compute',
    'slots': [{'label': 'compute', 'steps': ['compute']}, {'label': 'check', 'steps': ['check-report']},
              {'label': 'review', 'steps': ['review']}, {'label': 'deliver', 'steps': ['deliver']}],
    'steps': ['compute', 'check-report', 'review', 'deliver', 'done', 'parked'],
    'resources': {'compute': _r('model'), 'check-report': _r('test'), 'review': _r('model'), 'deliver': _r(),   # check-report runs scripts again
                  'done': _r(live=False), 'parked': _r(live=False)},
    'edges': [
        _e('compute', 'ok', 'check-report'), _e('compute', 'fail', 'parked'),
        _e('check-report', 'ok', 'review'), _e('check-report', 'retry', 'compute', back=True), _e('check-report', 'fail', 'parked'),
        _e('review', 'accept', 'deliver'), _e('review', 'reject', 'compute', back=True), _e('review', 'fail', 'parked'),
        _e('deliver', 'ok', 'done'), _e('deliver', 'fail', 'parked')]},
    'plan': {                                                                    # proposes cards: plan, check the contracts, get approval, create
    'family': 'plan', 'start': 'plan',                                           # not the plan step of a mothership: see steps/plan_kind.py
    'slots': [{'label': 'plan', 'steps': ['plan']}, {'label': 'check', 'steps': ['check-plan']},
              {'label': 'approve', 'steps': ['approve']}, {'label': 'spawn', 'steps': ['spawn']}],
    'steps': ['plan', 'check-plan', 'approve', 'spawn', 'done', 'parked'],
    'resources': {'plan': _r('model'), 'check-plan': _r(), 'approve': _r(live=False), 'spawn': _r(),   # approve only waits: no slot
                  'done': _r(live=False), 'parked': _r(live=False)},
    'edges': [
        _e('plan', 'ok', 'check-plan'), _e('plan', 'fail', 'parked'),
        _e('check-plan', 'ok', 'approve'), _e('check-plan', 'retry', 'plan', back=True), _e('check-plan', 'fail', 'parked'),
        _e('approve', 'approved', 'spawn'), _e('approve', 'rejected', 'parked'),
        _e('spawn', 'ok', 'done'), _e('spawn', 'fail', 'parked')]}}
PIPELINES['goal-plan'] = copy.deepcopy(PIPELINES['plan'])                      # planning run of a goal: same steps, other prompt and output
OWNER_WAITS = {'confirm': 'awaiting_confirmation'}                               # steps that wait for the owner: the card is parked as "needs you"
MOTHERSHIP = ('plan', 'children', 'final')                                       # read -heavy-> plan -> children -> final; cannot be changed
MOTHERSHIP_SLOTS = [{'label': s, 'steps': [s]} for s in MOTHERSHIP + ('done',)]    # a template cannot change the stages of a mothership
MOTHERSHIP_EDGES = [_e('read', 'heavy', 'plan'), _e('plan', 'ok', 'children'), _e('plan', 'fail', 'parked'),
                    _e('children', 'ok', 'final'), _e('children', 'fail', 'parked'),
                    _e('final', 'ok', 'done'), _e('final', 'fix', 'children', back=True), _e('final', 'fail', 'parked')]


def _mothership_errs(p):
    """Problems of the mothership part: every core edge must be there, no extra or changed edge, no other way into children or final."""
    if 'children' not in p['steps']:
        return []
    errs = [f'mothership step {s!r} missing' for s in ('read',) + MOTHERSHIP if s not in p['steps']]
    errs += [f'mothership edge {e["from"]}--{e["on"]}->{e["to"]} missing or changed' for e in MOTHERSHIP_EDGES if e not in p['edges']]
    errs += [f'edge {e["from"]}--{e["on"]}->{e["to"]} changes the core mothership segment' for e in p['edges']
             if e not in MOTHERSHIP_EDGES and (e['from'] in MOTHERSHIP or e['to'] in MOTHERSHIP[1:])]
    return errs


def _slot_errs(p):
    """slots is 'progress' (too many steps: only a bar), or 1 to 7 stages {label, steps} that hold every step except the end states exactly once."""
    sl, steps = p['slots'], p['steps']
    if sl == 'progress':
        return []
    if not isinstance(sl, list) or not all(isinstance(x, dict) and isinstance(x.get('label'), str) and isinstance(x.get('steps'), list) for x in sl):
        return ["slots must be 'progress' or a list of {label, steps}"]
    errs = [] if 1 <= len(sl) <= SLOT_MAX else [f'slots: need 1-{SLOT_MAX} slots (or "progress"), got {len(sl)}']
    errs += [f'slot label {x["label"]!r} must be 1-{LABEL_MAX} characters' for x in sl if not x['label'].strip() or len(x['label']) > LABEL_MAX]
    core = set(MOTHERSHIP) if 'children' in steps else set()
    seen = [s for x in sl for s in x['steps']]
    errs += [f'slot step {s!r} is unknown' for s in sorted(set(seen) - set(steps))]
    errs += [f'slot step {s!r} is in more than one slot' for s in sorted({s for s in seen if seen.count(s) > 1})]
    errs += [f'slot step {s!r} is terminal or core mothership, not a slot step' for s in sorted(set(seen) & (set(TERMINAL) | core))]
    return errs + [f'step {s!r} is not in any slot' for s in sorted(set(steps) - set(TERMINAL) - core - set(seen))]


def slot_state(kind, step, history=()):
    """What the stage bar shows: (labels, index of the current stage, 'active' / 'done' / 'parked'), or (None, share done, state) for
    slots='progress'. history = the steps this card has been through. Once it was in the mothership part, it keeps the mothership stages."""
    p = PIPELINES[kind]
    seen = [*history, step]
    mother = 'children' in p['steps'] and any(s in MOTHERSHIP for s in seen)
    state = 'done' if step == 'done' else 'parked' if step in ('parked', 'post-stopped') else 'active'
    last = next((s for s in reversed(seen) if s not in TERMINAL and s != 'post-stopped'), p['start'])     # a parked card shows its last working step
    if p['slots'] == 'progress' and not mother:
        todo = [s for s in p['steps'] if s not in TERMINAL]
        return None, 1.0 if state == 'done' else len({s for s in history if s in todo} - {step}) / len(todo), state
    sl = MOTHERSHIP_SLOTS if mother else p['slots']
    at = len(sl) if state == 'done' and not mother else next((i for i, x in enumerate(sl) if (step if state != 'parked' else last) in x['steps']), 0)
    return [x['label'] for x in sl], at, state


def _reach(start, edges, skip=None):
    seen, todo = set(), [start]
    while todo:
        s = todo.pop()
        if s in seen or s == skip:
            continue
        seen.add(s)
        todo += [e['to'] for e in edges if e['from'] == s]
    return seen


def validate(p):
    """List of problems; empty = the pipeline is valid."""
    errs = [f"schema: {schema_check.describe([x])}" for x in schema_check.validate(p, schema_check.rjson(SCHEMA))]
    if errs:
        return errs
    steps, edges = set(p['steps']), p['edges']
    errs += [f'unknown step {s!r}' for s in sorted(({p['start']} | {e[k] for e in edges for k in ('from', 'to')}) - steps)]
    errs += [f'terminal step {t!r} missing' for t in TERMINAL if t not in steps]
    errs += [f'duplicate edge {e["from"]}--{e["on"]}' for i, e in enumerate(edges)
             if any((e['from'], e['on']) == (x['from'], x['on']) for x in edges[:i])]
    if errs:
        return errs
    res = p['resources']
    errs += [f'step {s!r} has no resource declaration' for s in p['steps'] if s not in res]
    errs += [f'resource declaration for unknown step {s!r}' for s in sorted(set(res) - steps)]
    errs += [f'step {s!r}: unknown resource kind {k!r}' for s, r in res.items()
             for k in r['uses'] + [k for m in r.get('modes', {}).values() for k in m['uses']] if k not in KINDS]
    errs += [f'terminal step {e["from"]!r} has an outgoing edge' for e in edges if e['from'] in TERMINAL]
    errs += [f'owner-wait step {s!r} must not hold a live slot' for s in OWNER_WAITS if s in res and res[s]['live']]
    errs += [f'step {s!r} is unreachable' for s in sorted(steps - _reach(p['start'], edges))]
    fwd = [e for e in edges if not e.get('back')]
    errs += [f'path ends at {s!r}, not done or parked' for s in sorted(steps - set(TERMINAL))
             if not any(e['from'] == s for e in fwd)]
    state, cyc = {}, []

    def dfs(s):                                                                  # without the back edges there must be no loop
        state[s] = 1
        for e in fwd:
            if e['from'] == s:
                if state.get(e['to']) == 1:
                    cyc.append(f'cycle via undeclared back-edge {s}->{e["to"]}')
                elif e['to'] not in state:
                    dfs(e['to'])
        state[s] = 2
    [dfs(s) for s in sorted(steps) if s not in state]
    errs += cyc
    for gated, need in GATES.items():                                            # reachable without the needed step = that step can be skipped
        if gated in steps:                                                       # a back edge repeats steps; it is never the first way in
            errs += [f'{gated!r} reachable without passing {n!r}' for n in need
                     if n not in steps or gated in _reach(p['start'], fwd, skip=n)]
    fam = p.get('family', 'change')
    errs += [f'{fam} pipeline cannot contain {s!r}' for s in FORBIDDEN.get(fam, ()) if s in steps]
    errs += [f'{fam} pipeline: {g!r} reachable without passing {n!r}' for g, need in FAMILY_GATES.get(fam, {}).items() if g in steps
             for n in need if n not in steps or g in _reach(p['start'], fwd, skip=n)]
    return errs + _slot_errs(p) + _mothership_errs(p)


def apply_template(kind, template):
    """A copy of the pipeline with a template applied. A template may set MOTHERSHIP_PARAMS only; anything else raises."""
    p = PIPELINES[kind]
    if 'children' not in p['steps']:
        raise ValueError(f'pipeline {kind!r} has no mothership to parametrize')
    if bad := sorted(set(template) - set(MOTHERSHIP_PARAMS)):
        raise ValueError(f'template may only set mothership parameters {MOTHERSHIP_PARAMS}, not {bad}')
    out = dict(p, params={**p.get('params', {}), **template})
    if errs := validate(out):
        raise ValueError(f'template for {kind!r} is invalid: ' + '; '.join(errs))
    return out


def kind_of(task):
    return task.get('kind') or 'change'


def steps_using(res, kind='change', held=True):
    """Steps that declare a resource (one of KINDS), 'live' (they hold a slot), or 'before:<step>' (they hold a slot and come before that step).
    held=False: the steps that do not. A mode is written '<step>-<mode>', for example final-cmd. Nothing else reads the resource table."""
    p = PIPELINES[kind]
    fwd = [e for e in p['edges'] if not e.get('back')]
    has = {'live': lambda s, d: d['live']}.get(res) or (
        (lambda s, d: d['live'] and s != res[7:] and res[7:] in _reach(s, fwd)) if res.startswith('before:') else (lambda s, d: res in d['uses']))
    return tuple(n for s, r in p['resources'].items() for n, d in [(s, r), *((f'{s}-{m}', v) for m, v in r.get('modes', {}).items())]
                 if bool(has(s, d)) == held)


def next_step(kind, step, edge):
    for e in PIPELINES[kind]['edges']:
        if e['from'] == step and e['on'] == edge:
            return e['to']
    raise ValueError(f'pipeline {kind!r}: no edge {edge!r} from step {step!r}')


for _k, _p in PIPELINES.items():
    if _bad := validate(_p):
        raise ValueError(f'pipeline {_k!r} is invalid: ' + '; '.join(_bad))
