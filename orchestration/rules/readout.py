"""Read-only data for the rules page (GET /api/rule-engine). It writes nothing.
policy = policy_hash of the start rules, as in the dual run; mismatch = number of differences there, and since when it is recorded;
points = the decision points (start is counted, the others are in catalog.POINTS); rules = the start rules in order, with the cards each one
held in 24 hours and the last time; crew_rules = the rules that choose models, with their params."""
import os

from rules import catalog, dualrun, holds, layers, policy_hash, review_pick, start


def _cfg_value(cfg, keys, default):
    cur, found = cfg, True
    for k in keys:
        if isinstance(cur, dict) and k in cur:
            cur = cur[k]
        else:
            found = False
            break
    return (cur, 'default') if found else (default, 'built-in')


def _show(v):
    if isinstance(v, (list, tuple)):
        return '–'.join(map(str, v)) if v and all(isinstance(x, str) and ':' in x for x in v) else ', '.join(map(str, v)) or 'none'
    return 'not set' if v is None else str(v)


def _params(labels, spec, cfg):
    out = []
    for label, (kind, *src), allowed in labels:
        if kind == 'cfg':
            v, layer = _cfg_value(cfg, *src)
        else:
            v, layer = spec.get('params', {}).get(src[0]), spec.get('sources', {}).get(src[0], 'not set')
        out.append({'label': label, 'value': _show(v), 'allowed': allowed, 'source': layer})
    return out


def build(state_dir, cfg, now):
    loaded = layers.load(cfg)
    specs = {s['id']: s for s in loaded['specs']}
    rules = start.start_rules(loaded['specs'])
    on = {r.id for r in rules}

    hold_rows = holds.read(os.path.join(state_dir, holds.LOG))
    by_rule = {}
    for r in hold_rows:
        t = holds.epoch(r.get('ts'))
        if t is None or not r.get('rule_id'):
            continue
        b = by_rule.setdefault(r['rule_id'], {'cards': set(), 'last': None, 'at': -1})
        if t >= now - 86400:
            b['cards'].add(r.get('card'))
        if t >= b['at']:
            b.update(at=t, last={'card': r.get('card'), 'reason': r.get('reason')})

    dual = holds.read(os.path.join(state_dir, dualrun.LOG))
    starts = [t for t in (holds.epoch(r.get('ts')) for r in dual + hold_rows) if t is not None]
    first = min(starts) if starts else None

    out_rules = []
    for rid, _fn, layer, _inv in start.START_RULES:
        name, what, labels = catalog.START.get(rid, (rid, '', []))
        b = by_rule.get(rid) or {'cards': set(), 'last': None}
        out_rules.append({'id': rid, 'name': name, 'what': what, 'layer': layer, 'enabled': rid in on,
                          'params': _params(labels, specs.get(rid, {}), cfg),
                          'held_24h': len(b['cards']), 'last_hold': b['last']})
    points = [{'id': pid, 'name': name, 'n': len(start.START_RULES) if n is None else n, 'live': live, 'what': what}
              for pid, name, n, live, what in catalog.POINTS]
    rid = review_pick.RULE_ID
    name, what, labels = catalog.CREW[rid]
    up = review_pick.params(cfg, loaded=loaded)
    review_spec = {'params': {'raise_levels': up['raise_levels']}, 'sources': {'raise_levels': up['source']}}
    crew_rules = [{'id': rid, 'name': name, 'what': what, 'layer': 'core', 'enabled': True,
                   'params': _params(labels, review_spec, cfg)}]
    return {'policy': policy_hash(rules),
            'mismatch': {'count': sum(1 for r in dual if 'old_reason' in r),
                         'errors': sum(1 for r in dual if 'error' in r),
                         'since': holds.stamp(first) if first is not None else None},
            'points': points, 'rules': out_rules, 'crew_rules': crew_rules, 'notes': loaded['notes']}
