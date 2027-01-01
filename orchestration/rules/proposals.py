"""Proposals to change a rule: how they are stored, judged and brought live. Everything is in rule-proposals.json of the settings repository
({candidates: [...], proposals: [...]}); every change is a commit "<who>: <why>". Intake: the code works out the direction (tighter = blocks
more, looser = blocks less, new). At most 3 new proposals a day. The same point, rule, param and direction is refused for 30 days after a
rejection, and a rejection needs a reason. Refused proposals are stored too, with that reason. Stages: Proposed -> Simulated -> Shadow -> Live
-> Checked; ends are Rejected, Expired, Refused, Retired, Undone. Any other move raises IllegalMove. advance(now) runs once a tick: 14 idle
days = Expired; at most 3 are in Simulated and Shadow; the simulator compares current and proposed rules in the background. The result is bound
to policy_hash: when the live rules change, it runs again. Shadow (rules/shadow.py): the proposal judges beside the live engine for some days,
then a gate decides. Approval (_approval) follows approval_mode. guarded: only what classify() calls tighter goes live by itself (logged as
rule_live). model: a vendor of another family reviews it, read-only (<STATE>/rule-proposals/reviews.jsonl). Live and undo are one commit for
the proposal and the engine layer; scheduler.json is not changed. Checked: from the next tick on, a start rule is tested at most once a day by
a simulation without it (sim ablate). It is of no use when the main measure gets no worse without it and the target scenario does not either.
Twice in a row: a proposal to retire it, with the usual limits."""
import datetime, functools, json, os, pathlib, re, subprocess, sys, uuid

import config_store
import paths
from jsonio import rjson
from rules import layers, shadow
from rules.catalog import START, TIGHTER
from rules.layers import CORE_RULES

FILE = 'rule-proposals.json'
KINDS = ('value', 'switch', 'new_rule', 'retire')
CORE_IDS = {rid for rid, _ in CORE_RULES}
PROTECTED = ('scoring_gate', 'approval_mode')   # no proposal may touch how the simulator scores, or the approval mode
DAILY_LIMIT = 3
COOLDOWN_DAYS = 30
MOVES = {'Proposed': ('Simulated', 'Rejected', 'Expired', 'Refused'),
         'Simulated': ('Shadow', 'Rejected', 'Expired', 'Refused'),
         'Shadow': ('Live', 'Simulated', 'Rejected', 'Expired', 'Refused'),
         'Live': ('Checked', 'Undone'),
         'Checked': ('Retired', 'Undone')}
CLOSED = ('Rejected', 'Expired', 'Refused', 'Retired', 'Undone')
EXPIRES = ('Proposed', 'Simulated', 'Shadow')    # a live rule does not expire: that would undo it
IN_FLIGHT, IDLE_DAYS = 3, 14
STRICT_MODES = ('model', 'auto')                # in these modes "cannot be simulated" = failed
ORCH = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DISPATCH = os.path.join(os.path.dirname(ORCH), 'skills', 'dispatch', 'dispatch')
CHECK_KEEP, CHECK_TARGET = 10, 'last_week'      # checks kept per proposal; target scenario when none is named
REVIEW_TIMEOUT, KEEP = 900, ('kind', 'point', 'rule_id', 'param', 'before', 'after', 'direction', 'evidence', 'sim')
# asks for the form that _review_poll accepts; it must not itself read as a verdict, in case the run repeats the question
VERDICT_ASK = ('First say why. Then, below that, give the verdict on a line of its own that holds only VERDICT: and one word (APPROVE, REJECT '
               'or UNSURE), from the start of the line. Write no other verdict line.')


class IllegalMove(ValueError):
    pass


def _now(now=None):
    return (now or datetime.datetime.now()).astimezone()


def load():
    v = rjson(config_store.path(FILE))
    v = v if isinstance(v, dict) else {}
    return {'candidates': list(v.get('candidates') or []), 'proposals': list(v.get('proposals') or [])}


def _save(data, who, why):
    if not isinstance(who, str) or not who or not isinstance(why, str) or not why:
        raise ValueError('who and why are required')
    config_store.write(FILE, data, who, why)


def direction(kind, rule_id, param=None, before=None, after=None):
    """'tighter', 'looser' or 'new'. None when it cannot be told: param not in the table, same value, or not a number."""
    if kind == 'new_rule':
        return 'new'
    if kind == 'retire':
        return 'looser'
    if kind == 'switch':
        return {(False, True): 'tighter', (True, False): 'looser'}.get((bool(before), bool(after)))
    way = TIGHTER.get((rule_id, param))
    num = all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in (before, after))
    if way is None or not num or before == after:
        return None
    return 'tighter' if (after < before) == (way == 'lower') else 'looser'


def key(p):
    """What a proposal is about, in one key: other words for the same thing give the same key."""
    return '|'.join(str(p.get(k) or '') for k in ('point', 'rule_id', 'param', 'direction'))


def _refusal(data, p, now):
    if p['rule_id'] in CORE_IDS:
        return 'core rule'
    if p['rule_id'] in PROTECTED or p.get('param') in PROTECTED or p['point'] == 'simulator':
        return 'protected setting'
    if p['direction'] is None:
        return 'direction unknown'
    k, cutoff = key(p), now - datetime.timedelta(days=COOLDOWN_DAYS)
    for q in data['proposals']:
        if q['stage'] == 'Rejected' and key(q) == k and datetime.datetime.fromisoformat(q['rejected_at']) >= cutoff:
            return 'rejected within 30 days'
    today = now.date().isoformat()
    if sum(q['stage'] != 'Refused' and q['created_at'][:10] == today for q in data['proposals']) >= DAILY_LIMIT:
        return 'daily limit reached'
    return None


def _build(fields, proposed_by, now):
    kind = fields.get('kind')
    if kind not in KINDS:
        raise ValueError(f'kind must be one of {KINDS}, got {kind!r}')
    if not fields.get('point') or not fields.get('rule_id'):
        raise ValueError('decision point and rule id are required')
    if kind == 'value' and not fields.get('param'):
        raise ValueError('a value change needs a parameter')
    if kind == 'new_rule' and not fields.get('quest_id'):
        raise ValueError('a new rule needs a linked quest card id')
    ts = now.isoformat(timespec='seconds')
    return {'id': uuid.uuid4().hex[:12], 'kind': kind, 'point': fields['point'], 'rule_id': fields['rule_id'],
            'param': fields.get('param'), 'before': fields.get('before'), 'after': fields.get('after'),
            'evidence': list(fields.get('evidence') or []), 'proposed_by': proposed_by,
            'direction': direction(kind, fields['rule_id'], fields.get('param'), fields.get('before'), fields.get('after')),
            'quest_id': fields.get('quest_id'), 'vendor': fields.get('vendor'), 'target': fields.get('target'), 'stage': 'Proposed', 'reason': None, 'results': {},
            'created_at': ts, 'updated_at': ts}


def _intake(data, fields, proposed_by, now):
    p = _build(fields, proposed_by, now)
    reason = _refusal(data, p, now)
    if reason:
        p['stage'], p['reason'] = 'Refused', reason
    data['proposals'].append(p)
    return p


def propose(fields, proposed_by, why, now=None):
    """Take in a proposal. fields: kind, point, rule_id, param, before, after, evidence, quest_id (needed for new_rule). Returns it as stored;
    a refused one has stage 'Refused' and a reason. Missing fields raise ValueError, and nothing is stored."""
    now, data = _now(now), load()
    p = _intake(data, fields, proposed_by, now)
    _save(data, proposed_by, f'{"refuse" if p["reason"] else "propose"} {p["id"]}: {why}')
    return p


def add_candidate(fields, who, why, now=None):
    """Store a candidate: not a proposal yet, and not counted in the daily limit."""
    now, data = _now(now), load()
    c = {'id': uuid.uuid4().hex[:12], **fields, 'by': who, 'created_at': now.isoformat(timespec='seconds'),
         'proposal_id': None}
    data['candidates'].append(c)
    _save(data, who, f'candidate {c["id"]}: {why}')
    return c


def promote(candidate_id, who, why, now=None):
    """Turn a candidate into a proposal, with the same checks. Possible once; the candidate keeps the id of the proposal."""
    now, data = _now(now), load()
    c = next((c for c in data['candidates'] if c['id'] == candidate_id), None)
    if c is None:
        raise KeyError(f'unknown candidate: {candidate_id}')
    if c.get('proposal_id'):
        raise ValueError(f'candidate {candidate_id} was already promoted')
    p = _intake(data, c, c.get('by') or who, now)
    c['proposal_id'] = p['id']
    _save(data, who, f'promote {candidate_id} -> {p["id"]}: {why}')
    return p


def _owner(owner):
    if owner is not True:
        raise PermissionError('only the owner can do this')


def reject(proposal_id, who, reason, now=None, owner=False):
    """The owner rejects a proposal, with a reason. The same proposal is refused for the next 30 days."""
    _owner(owner)
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError('rejecting needs a reason')
    now, data = _now(now), load()
    p = next((p for p in data['proposals'] if p['id'] == proposal_id), None)
    if p is None:
        raise KeyError(f'unknown proposal: {proposal_id}')
    _move(p, 'Rejected', now, reason.strip(), who)
    p['rejected_at'] = p['updated_at']
    _save(data, who, f'reject {proposal_id}: {reason.strip()}')
    return p


def _move(p, to, now, reason=None, by='scheduler'):
    """The only place that changes a stage. A move that is not in MOVES raises IllegalMove and changes nothing."""
    if to not in MOVES.get(p['stage'], ()):
        raise IllegalMove(f'proposal {p["id"]}: {p["stage"]} -> {to} is not allowed')
    ts = now.isoformat(timespec='seconds')
    p['results'][p['stage']] = {'outcome': to.lower() if to in CLOSED else 'moved', 'to': to, 'by': by,
                                'reason': reason, 'at': ts}
    p.update(stage=to, stage_at=ts, updated_at=ts, **({'reason': reason} if to in CLOSED else {}))


def move(proposal_id, to, who, why, now=None):
    """A move by a person or another step, checked and committed. Going live and undoing have their own functions."""
    if to in ('Live', 'Undone'):
        raise IllegalMove(f'proposal {proposal_id}: use approve / undo to go {to}')
    now, data = _now(now), load()
    p = next((p for p in data['proposals'] if p['id'] == proposal_id), None)
    if p is None:
        raise KeyError(f'unknown proposal: {proposal_id}')
    _move(p, to, now, why, who)
    _save(data, who, f'move {proposal_id} -> {to}: {why}')
    return p


def keep_in_shadow(proposal_id, who, why, now=None, owner=False):
    """The owner makes the shadow period longer, once, by its original length (rules/shadow.keep)."""
    _owner(owner)
    now, data = _now(now), load()
    p = next((p for p in data['proposals'] if p['id'] == proposal_id), None)
    if p is None:
        raise KeyError(f'unknown proposal: {proposal_id}')
    shadow.keep(p, now)
    p['updated_at'] = now.isoformat(timespec='seconds')
    _save(data, who, f'keep {proposal_id} in shadow: {why}')
    return p


def _change(p):
    """The proposed change as an entry of the tuned layer, or 'cannot simulate: <reason>'."""
    if p['point'] != 'start':
        return f'cannot simulate: the simulator only covers the start decision point, not {p["point"]}'
    if p['kind'] == 'new_rule':
        return 'cannot simulate: a new rule has no code in the simulator yet'
    if p['kind'] == 'value':                        # a param from scheduler.json changes there, others in the rule
        cfg = next((list(src[1]) for _, src, _ in START.get(p['rule_id'], ('', '', []))[2]
                    if src[0] == 'cfg' and src[1][-1] == p['param']), None)
        return {'cfg': cfg, 'value': p['after']} if cfg else {'id': p['rule_id'], 'params': {p['param']: p['after']}}
    return {'id': p['rule_id'], 'enabled': p['kind'] == 'switch' and bool(p['after'])}


def _live_hash():
    try:
        from rules import layers
        return layers.load()['policy_hash']
    except Exception:
        return None


def _mode():
    try:
        from rules import registry
        return registry.get('approval_mode')
    except Exception:
        return 'guarded'


def _launch(p, change):
    """Write the settings current and proposed, and start python3 -m sim compare in the background at low priority. Returns {pid, log}."""
    d = os.path.join(paths.get('STATE'), 'rule-proposals', p['id'])
    os.makedirs(d, exist_ok=True)
    tuned = rjson(os.path.join(paths.get('STATE'), 'rules-tuned.json'))
    tuned = tuned if isinstance(tuned, dict) and isinstance(tuned.get('rules'), list) else {'rules': []}
    tuned, sched = {'rules': tuned['rules'] + (_engine().get('rules') or [])}, layers.overlay(_sched())   # both start from what is live
    b, node = json.loads(json.dumps(sched)), None
    if 'cfg' in change:
        node = b
        for k in change['cfg'][:-1]:
            node = node.setdefault(k, {})
        node[change['cfg'][-1]] = change['value']
    cfgs = {'a': (sched, tuned), 'b': (b, tuned if node is not None else {**tuned, 'rules': tuned['rules'] + [change]})}
    for k, (sc, layer) in cfgs.items():
        with open(os.path.join(d, f'{k}.json'), 'w', encoding='utf-8') as f:
            json.dump({'scheduler': sc, 'layers': {'tuned': layer}}, f, ensure_ascii=False, indent=1)
    log = os.path.join(d, 'sim.log')
    with open(log, 'w') as out:
        pr = subprocess.Popen(['nice', '-n', '10', sys.executable, '-m', 'sim', 'compare', '--a', os.path.join(d, 'a.json'),
                               '--b', os.path.join(d, 'b.json')], cwd=ORCH, stdin=subprocess.DEVNULL, stdout=out,
                              stderr=subprocess.STDOUT, start_new_session=True)
    return {'pid': pr.pid, 'log': log}


def _alive(pid):
    try:
        if os.waitpid(pid, os.WNOHANG)[0]:
            return False
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _poll(sim):
    """None while it runs, then {path, verdict, passed} or {error}. INSENSITIVE never counts as passed."""
    try:
        with open(sim['log'], encoding='utf-8', errors='replace') as f:
            lines = f.read().splitlines()
    except OSError:
        lines = []
    m = next((m for m in map(re.compile(r' -> (\S+\.json)$').search, reversed(lines)) if m), None)
    if m:
        g = (rjson(m.group(1)) or {}).get('gate') or {}
        verdict = g.get('verdict') or 'unreadable'
        return {'path': m.group(1), 'verdict': verdict, 'passed': g.get('pass') is True and verdict == 'PASS'}
    if sim.get('pid') and _alive(sim['pid']):
        return None
    return {'error': (lines[-1] if lines else 'simulator exited without a result')[:300]}


def _simulate(p, now, live):
    change = _change(p)
    ts = now.isoformat(timespec='seconds')
    if isinstance(change, str):
        p['sim'] = {'state': 'cannot', 'passed': False, 'reason': change, 'policy_hash': live, 'at': ts}
    else:
        p['sim'] = {'state': 'running', 'passed': False, 'policy_hash': live, 'at': ts, **_launch(p, change)}
    p['updated_at'] = ts


def _step_simulated(p, now, live, mode):
    sim = p.get('sim') or {}
    if sim.get('state') == 'running':
        r = _poll(sim)
        if r is None:
            return None
        sim.update(state='done', **r, at=now.isoformat(timespec='seconds'))
    if sim.get('state') not in ('done', 'cannot') or sim.get('policy_hash') != live:
        _simulate(p, now, live)                     # never run, or the live rules have changed since
        return f'{p["id"]} simulating'
    if sim['state'] == 'done' and not sim['passed']:
        why = f'simulation {sim.get("verdict") or "error"}: {sim.get("error") or sim.get("path")}'
        _move(p, 'Refused', now, why)
        return f'{p["id"]} refused ({sim.get("verdict") or "error"})'
    if sim['passed']:
        _move(p, 'Shadow', now, f'simulation PASS: {sim["path"]}')
        return f'{p["id"]} -> Shadow'
    if mode in STRICT_MODES:                        # guarded and manual: a person decides instead
        _move(p, 'Refused', now, sim['reason'])
        return f'{p["id"]} refused (cannot simulate)'
    return None


def _when(now):
    if isinstance(now, (int, float)):
        return datetime.datetime.fromtimestamp(now).astimezone()
    return _now(now)


def advance(now=None, who='scheduler'):
    """Once a tick: expire, collect simulation results, go back when the rules changed, start the next simulation. Commits only a change."""
    if not os.path.exists(os.path.join(paths.get('PRIVATE'), 'settings', FILE)):
        return []                                   # no proposals yet: do not create the settings repository
    now, data = _when(now), load()
    ps = data['proposals']
    if not any(p['stage'] in EXPIRES + ('Live', 'Checked') for p in ps):
        return []
    live, mode, done = _live_hash(), _mode(), []
    for p in [p for p in ps if p['stage'] in ('Live', 'Checked')]:
        done.append(_step_checked(data, p, now))
    for p in ps:
        sh = p.get('shadow') if p['stage'] == 'Shadow' else None
        if sh and sh.get('entered') == p.get('stage_at') and sh.get('state') == 'running':
            continue                                # a running shadow period is not idle
        since = datetime.datetime.fromisoformat(((sh or {}).get('gate') or {}).get('at') or p.get('stage_at') or p['created_at'])
        if p['stage'] in EXPIRES and now - since >= datetime.timedelta(days=IDLE_DAYS):
            _move(p, 'Expired', now, f'idle {IDLE_DAYS} days in {p["stage"]}')
            done.append(f'{p["id"]} expired')
    for p in ps:
        if p['stage'] == 'Shadow' and (p.get('sim') or {}).get('policy_hash') != live:
            _move(p, 'Simulated', now, 'live policy changed since the simulation')
            done.append(f'{p["id"]} back to Simulated')
        if p['stage'] == 'Simulated':
            done.append(_step_simulated(p, now, live, mode))
    for p in ps:
        if p['stage'] == 'Shadow':
            done.append(shadow.step(p, ps, now))
            if p['stage'] == 'Shadow' and gates_ok(p):
                done.append(_approval(p, data, now, mode, who))
    busy = sum(p['stage'] in ('Simulated', 'Shadow') for p in ps)
    for p in sorted((p for p in ps if p['stage'] == 'Proposed'), key=lambda p: p['created_at']):
        if busy >= IN_FLIGHT:
            break
        _move(p, 'Simulated', now, 'slot free')
        _simulate(p, now, live)
        busy += 1
        done.append(f'{p["id"]} -> Simulated')
    done = [d for d in done if d]
    if done:
        _save(data, who, 'advance: ' + '; '.join(done)[:200])
    return done


def _ablate(p):
    """Start python3 -m sim ablate --rule <id> in the background at low priority. Returns {pid, log}."""
    log = shadow._dir(p['id'], 'ablate.log')
    os.makedirs(os.path.dirname(log), exist_ok=True)
    with open(log, 'w') as out:
        pr = subprocess.Popen(['nice', '-n', '10', sys.executable, '-m', 'sim', 'ablate', '--rule', p['rule_id']], cwd=ORCH,
                              stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    return {'pid': pr.pid, 'log': log}


def _contribution(path, target):
    """Result of ablate -> (benefit, of no use?). benefit = how much worse the main measure gets without the rule, averaged over the scenarios."""
    r = rjson(path) or {}
    scens, g = r.get('scenarios') or {}, r.get('gate') or {}
    prim = [s['diff'][r.get('primary') or 'merged_per_day']['mean'] for s in scens.values()
            if (s.get('diff', {}).get(r.get('primary') or 'merged_per_day') or {}).get('mean') is not None]
    t = scens.get(target) or {}
    t_worse = (t.get('diff', {}).get(t.get('target')) or {}).get('clearly_worse', True) if t else True
    contrib = round(-sum(prim) / len(prim), 6) if prim else None
    return contrib, g.get('primary_not_worse') is True and not t_worse


def _step_checked(data, p, now):
    ts = now.isoformat(timespec='seconds')
    if p['stage'] == 'Live':
        _move(p, 'Checked', now, 'live: periodic checks start')
        return f'{p["id"]} -> Checked'
    ck = p.setdefault('check', {'streak': 0, 'runs': []})
    if p['point'] != 'start' or p['kind'] == 'retire':
        return None                                 # only start rules can be tested; not a proposal to retire one
    if ck.get('state') == 'running':
        r = _poll(ck)
        if r is None:
            return None
        target = p.get('target') or CHECK_TARGET
        contrib, none = _contribution(r['path'], target) if 'path' in r else (None, False)
        ck['runs'] = (ck['runs'] + [{'at': ts, 'path': r.get('path'), 'error': r.get('error'), 'target': target,
                                     'contribution': contrib, 'no_contribution': none}])[-CHECK_KEEP:]
        ck.update(state='done', streak=ck['streak'] + 1 if none else 0 if 'path' in r else ck['streak'])
        if ck['streak'] >= 2 and not ck.get('retire_id'):
            return _retire(data, p, ck, now)
        return f'{p["id"]} checked ({"no contribution" if none else contrib})'
    last = ck.get('started') or p['stage_at']
    if now.date() <= datetime.datetime.fromisoformat(last).astimezone().date():
        return None                                 # at most once a day, and not on the day it became Checked
    ck.update(state='running', started=ts, **_ablate(p))
    return f'{p["id"]} ablating'


def _retire(data, p, ck, now):
    fields = {'kind': 'retire', 'point': p['point'], 'rule_id': p['rule_id'], 'target': p.get('target'),
              'evidence': [r['path'] for r in ck['runs'] if r['path']][-2:]}
    why = _refusal(data, _build(fields, 'scheduler', now), now)
    if why in ('daily limit reached', 'rejected within 30 days'):
        ck['retire_wait'] = why
        return f'{p["id"]} retire waits ({why})'
    q = _intake(data, fields, 'scheduler', now)
    ck.update(retire_id=q['id'], retire_wait=None)
    return f'{p["id"]} no contribution twice: retire proposal {q["id"]}'


def _sched():
    with open(os.path.join(ORCH, 'scheduler.json'), encoding='utf-8') as f:
        return json.load(f)


def _engine():
    v = rjson(layers.engine_path())
    return v if isinstance(v, dict) else {}


def gates_ok(p):                                    # a failed simulation or shadow gate stops it in every mode
    sh = p.get('shadow') or {}
    return (p.get('sim') or {}).get('passed') is True and sh.get('state') == 'done' and (sh.get('gate') or {}).get('passed') is True


def _flat(layer):
    """Engine layer -> {(rule, 'enabled') | (rule, 'params', key) | ('_cfg', path): value}."""
    out = {('_cfg', k): v for k, v in ((layer or {}).get('_cfg') or {}).items()}
    for r in (layer or {}).get('rules') or []:
        if 'enabled' in r:
            out[(r['id'], 'enabled')] = r['enabled']
        out.update({(r['id'], 'params', k): v for k, v in (r.get('params') or {}).items()})
    return out


def _unflat(flat):
    out, rules = {'rules': []}, {}
    for k, v in flat.items():
        if k[0] == '_cfg':
            out.setdefault('_cfg', {})[k[1]] = v
        elif k[1] == 'enabled':
            rules.setdefault(k[0], {'id': k[0]})['enabled'] = v
        else:
            rules.setdefault(k[0], {'id': k[0]}).setdefault('params', {})[k[2]] = v
    return {**out, 'rules': list(rules.values())}


def _with(layer, p):
    """A new engine layer with the proposed change in it. Values of scheduler.json become '_cfg' entries."""
    change = {'id': p['rule_id'], 'enabled': True} if p['kind'] == 'new_rule' else _change(p)
    if isinstance(change, str):
        raise ValueError(change)
    f = _flat(layer)
    if 'cfg' in change:
        f[('_cfg', '.'.join(change['cfg']))] = change['value']
    if 'enabled' in change:
        f[(change['id'], 'enabled')] = change['enabled']
    f.update({(change.get('id'), 'params', k): v for k, v in (change.get('params') or {}).items()})
    return _unflat(f)


def classify(old, new):
    """Direction of the real difference between two engine layers; its text does not count. Mixed, removed or unclear = looser, to be safe."""
    a, b = _flat(old), _flat(new)
    eff = {r['id']: r for r in layers.load()['specs']}
    cfg, ways = layers.overlay(_sched(), old), set()
    cfg_src = {'.'.join(src[1]): (rid, src[1][-1], src[2]) for rid, (_, _, ps) in START.items()
               for _, src, _ in ps if src[0] == 'cfg'}
    for k in set(a) | set(b):
        if a.get(k, ...) == b.get(k, ...):
            continue
        if k not in b:
            ways.add(None)
        elif k[0] == '_cfg':
            rid, param, dflt = cfg_src.get(k[1], (None, None, None))
            node = functools.reduce(lambda n, h: n.get(h) if isinstance(n, dict) else None, k[1].split('.'), cfg)
            ways.add(direction('value', rid, param, dflt if node is None else node, b[k]) if rid else None)
        elif k[0] not in eff and k[0] not in START:
            ways.add('new')
        elif k[1] == 'enabled':
            ways.add(direction('switch', k[0], None, a.get(k, eff.get(k[0], {}).get('enabled', True)), b[k]))
        else:
            before = a.get(k, (eff.get(k[0]) or {}).get('params', {}).get(k[2]))
            ways.add(direction('value', k[0], k[2], before, b[k]))
    return ways.pop() if ways in ({'tighter'}, {'new'}) else 'looser'


def _go_live(data, p, now, who, why, notice=False):
    """Go live: proposal and engine layer in one commit. IllegalMove when a gate has not passed."""
    if not gates_ok(p):
        raise IllegalMove(f'proposal {p["id"]}: the simulation and shadow gates must both pass before Live')
    old = _engine()
    new = _with(old, p)
    _move(p, 'Live', now, why, who)
    p['live'] = {'before': old, 'after': new, 'at': p['stage_at']}
    config_store.write_many({FILE: data, layers.ENGINE_FILE: new}, who, f'live {p["id"]}: {why}')
    if notice:                                      # as scheduler._append writes it
        __import__('scheduler')._append(os.path.join(paths.get('STATE'), 'scheduler-actions.jsonl'),
                {'ts': now.strftime(shadow.TS_FMT), 'id': p['id'], 'action': 'rule_live', 'step': 'live', 'reason': why})
    return f'{p["id"]} -> Live ({why})'


def _wait(p, at, now, why):
    p['approval'] = {'gate_at': at, 'state': 'owner', 'reason': why, 'at': now.isoformat(timespec='seconds')}
    return f'{p["id"]} waits for the owner ({why})'


def _approval(p, data, now, mode, who):
    """The step after the shadow gate has passed. Decided once per shadow period; a proposal that waits for the owner is left alone."""
    at = p['shadow']['gate']['at']
    ap = p.get('approval') if (p.get('approval') or {}).get('gate_at') == at else None
    if ap and ap['state'] == 'owner':
        return None
    if mode == 'auto':
        return _go_live(data, p, now, who, 'approval mode auto')
    if mode == 'guarded':
        way = classify(_engine(), _with(_engine(), p))
        if way == 'tighter':
            return _go_live(data, p, now, who, 'guarded: tighter by the settings diff', notice=True)
        return _wait(p, at, now, f'guarded: {way} needs the owner')
    if mode != 'model':
        return _wait(p, at, now, 'manual: every change needs the owner')
    if ap is None:
        v = _review_vendor(p)
        if v is None:
            return _wait(p, at, now, 'model: no reviewer from another vendor family')
        p['approval'] = {'gate_at': at, 'state': 'review', 'vendor': v, **_review_launch(p, v)}
        return f'{p["id"]} model review by {v}'
    verdict = _review_poll(ap)
    if verdict is None:
        return None
    __import__('scheduler')._append(os.path.join(paths.get('STATE'), 'rule-proposals', 'reviews.jsonl'),
            {'ts': now.isoformat(timespec='seconds'), 'id': p['id'], 'vendor': ap['vendor'], 'verdict': verdict})
    why = f'model review {verdict} by {ap["vendor"]}'
    if verdict == 'APPROVE':
        return _go_live(data, p, now, who, why)
    if verdict == 'REJECT':
        _move(p, 'Rejected', now, why, who)
        p['rejected_at'] = p['updated_at']
        return f'{p["id"]} rejected ({why})'
    return _wait(p, at, now, why)


def _review_vendor(p):
    cfg = _sched()
    fam = lambda v: (cfg.get('vendor_family') or {}).get(v, v)
    mine = fam(p.get('vendor') or p['proposed_by'])
    return next((v for v in cfg.get('review_vendors') or [] if fam(v) != mine), None)


def _review_launch(p, vendor, request=None, body=None):
    """Start a read-only review through dispatch, in the background; the task goes through standard input. Returns {pid, log}; the exit code goes
    to <log>.exit. request = the name in the dispatch log, default rule-proposal:<id>; a card passes its own id, so that it pays for the review.
    body = another task text."""
    log = shadow._dir(p['id'], 'review.log')
    os.makedirs(os.path.dirname(log), exist_ok=True)
    body = body or (f'rule proposal {p["id"]} review\nRead-only review of a scheduler rule change; edit nothing. {VERDICT_ASK}'
                    f'\n{json.dumps({k: p.get(k) for k in KEEP}, ensure_ascii=False)}\n')
    pathlib.Path(log + '.exit').unlink(missing_ok=True)     # the code of an earlier run does not count
    with open(log, 'w') as out:
        pr = subprocess.Popen(['/bin/sh', '-c', '"$@"; echo $? > "$0"', log + '.exit', DISPATCH, 'ask', vendor, '--from', 'scheduler',
                               '--mode', 'read', '--kind', 'review', '--request',
                               request or f'rule-proposal:{p["id"]}', '--timeout', str(REVIEW_TIMEOUT), '--title-stdin', '--', '-'], cwd=ORCH,
                              stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT, start_new_session=True, text=True)
        pr.stdin.write(body)
        pr.stdin.close()
    return {'pid': pr.pid, 'log': log}


def _review_poll(ap):
    """None while it runs, then APPROVE, REJECT or UNSURE; NO_ANSWER without output, UNPARSABLE when it is not clear. An approval acts by itself,
    so it needs exit code 0, a line of its own below the reason and no other verdict in the log; else it is UNSURE and the owner decides.
    Below the reason: dispatch strips the reply, so an indented first line looks like a plain one. A failed run is UNSURE unless it rejects."""
    if ap.get('pid') and _alive(ap['pid']):
        return None
    text = pathlib.Path(ap['log']).read_text(errors='replace') if os.path.exists(ap['log']) else ''
    m = re.findall(r'VERDICT:\s*(APPROVE|REJECT|UNSURE)\b', text)
    path = pathlib.Path(ap['log'] + '.exit')
    code = path.read_text().strip() if path.exists() else None
    if m and m[-1] == 'APPROVE':
        own = re.search(r'^(\*\*)?VERDICT:[ \t]*APPROVE(\*\*)?[ \t\r]*$', text, re.M)
        every = re.findall(r'\bVERDICT[\s:*_`]*(?:APPROVE|REJECT|UNSURE)\b', text, re.I)
        # a line in brackets is a note that dispatch puts before the reply, not the reviewer's reason
        why = own and any(x.strip() and not x.startswith('(') for x in text[:own.start()].splitlines())
        if not (why and len(every) == 1 and code == '0'):
            return 'UNSURE'
    if code not in (None, '0') and text.strip() and m[-1:] != ['REJECT']:     # timed out or broke off
        return 'UNSURE'
    return m[-1] if m else 'UNPARSABLE' if text.strip() else 'NO_ANSWER'


def approve(proposal_id, who, why='approved by the owner', now=None, owner=False):
    """The owner approves a proposal in Shadow whose gates have passed: it goes live, in one commit."""
    _owner(owner)
    now, data = _now(now), load()
    p = {p['id']: p for p in data['proposals']}[proposal_id]
    _go_live(data, p, now, who, why)
    return p


def undo(proposal_id, who, why='undo', now=None, owner=False):
    """The owner takes a live change back: its value returns to the one before, later changes elsewhere stay. One commit, stage Undone."""
    _owner(owner)
    now, data = _now(now), load()
    p = {p['id']: p for p in data['proposals']}[proposal_id]
    before, after, cur = _flat((p.get('live') or {}).get('before')), _flat((p.get('live') or {}).get('after')), _flat(_engine())
    for k in (k for k in set(before) | set(after) if before.get(k, ...) != after.get(k, ...)):
        cur.pop(k, None)
        cur.update({k: before[k]} if k in before else {})
    _move(p, 'Undone', now, why, who)
    config_store.write_many({FILE: data, layers.ENGINE_FILE: _unflat(cur)}, who, f'undo {proposal_id}: {why}')
    return p
