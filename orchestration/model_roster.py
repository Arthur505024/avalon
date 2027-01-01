#!/usr/bin/env python3
"""The model list: finds new models, retires those that no longer answer, applies pinned and vetoed. It calls no model and costs no quota.
List: model-roster.json in the state folder (mode 600), with the states listed and retired; for their order see model_catalogue.role_tiers().
Retired = "no such model" retire_after_failures times in 7 days, or missing_checks times not in a complete list. A pinned one gets a warning
instead. Not picked even before that: model_catalogue.gone().
  model_roster.py tick    every hour ("Model roster" in checks.py)"""
import contextlib, fcntl, json, os, re, subprocess, sys, time

import conductor_ledgers
import model_catalogue
import paths

HERE = os.path.dirname(os.path.abspath(__file__))
STATE, POLICY = paths.STATE, f'{HERE}/policy.json'
ROSTER, AGY_MODELS, DISPATCH_LOG = f'{STATE}/model-roster.json', f'{STATE}/usage/models-gemini.json', f'{STATE}/{conductor_ledgers.DISPATCH_LOG}'
DISPATCH, CLAUDE_BIN = f'{os.path.dirname(HERE)}/skills/dispatch/dispatch', f'{paths.ROOT}/tools/bin/claude'
CLAUDE_CFG, VENDOR_LISTS = os.path.expanduser('~/.claude.json'), ('codex', 'grok')
CLAUDE_ALIASES = ('fable', 'opus', 'sonnet', 'haiku')       # claude --help:「Use an alias for the latest model (e.g. 'fable', 'opus', or 'sonnet')」
NOT_FOUND = re.compile(r"issue with the selected model|not_found_error|unrecognized_model|is not recognized as a known model|invalid model selection|"
                       r"model[ _]not[ _]found|not recognized as a known model|does not exist or you do not have access|"
                       r"model[^\n]{0,60}(has been |is )?(deprecated|retired|no longer (available|supported))|unknown model", re.I)
DEFAULTS = {'retire_after_failures': 2, 'missing_checks': 2, 'pinned': {}, 'vetoed': {}}
EFFORT = {'xhigh': 4, 'high': 3, 'medium': 2, 'low': 1}

def rjson(p, d=None):
    try:
        with open(p) as f: return json.load(f)
    except (OSError, ValueError): return d
def wjson(p, d):
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    tmp = f'{p}.{os.getpid()}.tmp'
    with open(tmp, 'w') as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)

@contextlib.contextmanager
def locked():
    os.makedirs(STATE, mode=0o700, exist_ok=True)
    with open(f'{ROSTER}.lock', 'a') as f:
        os.chmod(f.name, 0o600)
        fcntl.flock(f, fcntl.LOCK_EX)
        yield
def policy(): return rjson(POLICY, {}) or {}
def cfg(pol=None): return dict(DEFAULTS, **((pol if pol is not None else policy()).get('model_roster') or {}))
def _lst(d, agent):
    return [x for x in v if isinstance(x, str)] if isinstance(v := (d or {}).get(agent) or [], list) else []

def load(path=None):
    """The list, or None when missing or not valid. Old states such as active or candidate are read too; only retired means retired."""
    r = rjson(path or ROSTER)
    if not isinstance(r, dict) or not isinstance(r.get('agents'), dict) or \
            not all(isinstance(x, dict) and isinstance(x.get('models'), dict) for x in r['agents'].values()):
        return None
    for x in r['agents'].values():
        x.setdefault('tiers', [])
    return r
def seed(pol, now):
    r = {'version': 2, 'ts': now, 'agents': {}, 'history': [], 'alerts': [], 'scan_ts': now, 'discovery': {}}
    for a, t in (pol.get('model_tiers') or {}).items():
        if isinstance(t, list):
            r['agents'][a] = {'tiers': [], 'models': {m: {'status': 'listed', 'since': now, 'source': 'seed', 'first_seen': now} for m in t}}
    return r
def _hist(r, agent, model, change, reason, now):
    r['history'] = (r.get('history') or [])[-199:] + [{'ts': int(now), 'agent': agent, 'model': model, 'change': change, 'reason': reason}]
def _alert(r, key, text, level='warn'):
    r['alerts'] = ([x for x in r.setdefault('alerts', []) if x.get('key') != key] + [{'key': key, 'level': level, 'text': text}])[-20:]
def is_gone(agent, model): return bool(model) and model_catalogue.gone(((load() or {}).get('agents') or {}).get(agent) or {}, model)
def tool_default(agent):
    """The model that the tool takes when a call names none: default_model of providers.json, else the one in the settings of Codex. None = not known."""
    folder = os.path.dirname(DISPATCH)
    p = (rjson(f'{folder}/providers.json') or {}).get(agent) or {}
    if p.get('default_model') or p.get('output') != 'codex_jsonl':
        return p.get('default_model')
    folder in sys.path or sys.path.insert(0, folder)
    return __import__('vendors').codex_config_model()
def _live(x): return [m for m, e in x['models'].items() if (e or {}).get('status') != 'retired']

# -- Parts of a name: family, version, effort (only to drop old versions and doubles, not to judge strength) --
def parse_name(m):
    """claude-opus-5-5-high → ('opus', (5, 5), 'high');gemini-4-carbon-low → ('carbon', (4,), 'low');opus → ('opus', None, None)。"""
    p = [x for x in (m or '').lower().split('-') if x]
    if p and p[0] in ('claude', 'gemini'):
        p = p[1:]
    eff = p.pop() if p and p[-1] in EFFORT else None
    nums = tuple(int(x) for x in p if x.isdigit())
    return '-'.join(x for x in p if not x.isdigit()), nums or None, eff
def newest_only(ids):
    """Of each family and effort only the newest version; an alias (without a version) stays."""
    best = {}
    for m in ids:
        fam, ver, eff = parse_name(m)
        if ver is not None and ((k := (m.split('-')[0], fam, eff)) not in best or ver > best[k][0]):
            best[k] = (ver, m)
    keep = {v[1] for v in best.values()}
    return sorted(m for m in ids if parse_name(m)[1] is None or m in keep)
def same_model(a, b, ids):
    """An alias of Claude Code is the newest full name of its family: opus = claude-opus-5-5, by the names seen here."""
    if a == b:
        return True
    (fa, va, ea), (fb, vb, eb) = parse_name(a), parse_name(b)
    if fa != fb or ea != eb or (va is None) == (vb is None):
        return False
    newest = max((parse_name(m)[1] for m in ids if parse_name(m)[0] == fa and parse_name(m)[1] is not None and parse_name(m)[2] == ea), default=None)
    return parse_name(a if va is not None else b)[1] == newest

def discover_antigravity(now=None, refresh=True):
    """({'gemini': [...], 'agclaude': [...]}, complete?, time). Older than 26 hours: ask dispatch for a new list."""
    now = now or time.time()
    j = rjson(AGY_MODELS) or {}
    if refresh and now - (j.get('t') or 0) > 26 * 3600 and os.path.exists(DISPATCH):
        with contextlib.suppress(Exception):
            subprocess.run([DISPATCH, 'who', '--json'], capture_output=True, timeout=180)
        j = rjson(AGY_MODELS) or {}
    ids = [m.get('id') for m in j.get('models', []) if isinstance(m, dict) and isinstance(m.get('id'), str)]
    fresh = bool(ids) and now - (j.get('t') or 0) < 2 * 86400
    return {'gemini': [m for m in ids if m.startswith('gemini-')], 'agclaude': [m for m in ids if m.startswith('claude-')]}, fresh, j.get('t')
def discover_claude(help_text=None):
    """Aliases in --help, and names in ~/.claude.json (only those under two keys). Never complete: Claude models retire by failed calls only."""
    al = set(CLAUDE_ALIASES)
    if help_text is None:
        try: help_text = subprocess.run([CLAUDE_BIN, '--help'], capture_output=True, text=True, timeout=30).stdout
        except Exception: help_text = ''
    if m := re.search(r'--model <model>(.*?)(\n\s{2}-|\Z)', help_text or '', re.S):
        al |= set(re.findall(r"'([a-z]+)'", m.group(1)))
    c = rjson(CLAUDE_CFG) or {}
    names = {o['value'] for o in c.get('additionalModelOptionsCache') or [] if isinstance(o, dict) and isinstance(o.get('value'), str)}
    names |= {k for k in (c.get('additionalModelCostsCache') or {}) if isinstance(k, str)}
    names = {n for n in (re.sub(r'\[[^\]]*\]$', '', n.strip()) for n in names) if re.fullmatch(r'claude-[a-z]+(-\d+)+', n)}
    return sorted(al | set(newest_only(sorted(names))))

def apply_discovery(r, agent, ids, complete, pol, now):
    """New names become listed; one missing in missing_checks complete lists in a row retires (pinned: a warning). True = changed."""
    c = cfg(pol)
    x = r['agents'].setdefault(agent, {'tiers': [], 'models': {}})
    ms, changed, veto = x['models'], False, set(_lst(c['vetoed'], agent))
    ids = newest_only(sorted(set(ids)))
    live = _live(x)
    for m in ids:
        if m in ms:
            changed |= bool(ms[m].get('missing'))
            ms[m].update(last_seen=int(now), missing=0)
            continue
        if m in veto or any(same_model(m, a, ids + live) for a in live):
            continue
        ms[m] = {'status': 'listed', 'since': int(now), 'source': 'discovered', 'first_seen': int(now), 'last_seen': int(now)}
        changed = _hist(r, agent, m, 'discovered', f'new in the {agent} model list', now) or True
    for m in live if complete else []:
        if m in ids or any(same_model(m, i, ids) for i in ids):
            continue
        e = ms[m]
        if now - (e.get('missing_ts') or 0) > 20 * 3600:       # at most once a day
            e['missing'], e['missing_ts'], changed = (e.get('missing') or 0) + 1, int(now), True
        if e['missing'] >= c['missing_checks']:
            changed |= retire(r, agent, m, f'no longer in the {agent} model list ({e["missing"]} checks in a row)', pol, now)
    return changed
def retire(r, agent, m, reason, pol, now):
    x = r['agents'][agent]
    if m in _lst(cfg(pol)['pinned'], agent):
        _alert(r, f'pinned:{agent}:{m}', f'Pinned model {m} ({agent}) looks unusable: {reason}. Unpin it or pick a replacement in policy.json.', 'bad')
        return True
    e = x['models'].setdefault(m, {})
    if e.get('status') == 'retired':
        return False
    e.update(status='retired', since=int(now), retired_reason=reason)
    x['tiers'] = [t for t in x['tiers'] if t != m]
    _hist(r, agent, m, 'retired', reason, now)
    if not _live(x):
        _alert(r, f'empty:{agent}', f'No models left for {agent}; falling back to model_tiers in policy.json.', 'bad')
    return True
def scan_failures(r, pol, now, log=None):
    """Look for "no such model" in the failures of dispatch.jsonl since the last scan. retire_after_failures times in 7 days: retired."""
    c, since, changed = cfg(pol), r.get('scan_ts') or 0, False
    try:
        with conductor_ledgers.read(log or DISPATCH_LOG) as f: lines = f.read().splitlines()[-2000:]
    except OSError: lines = []
    newest = since
    for l in lines:
        try: row = json.loads(l)
        except ValueError: continue
        ts = row.get('ts') or 0
        if ts <= since or row.get('exit') in (0, None) or not row.get('model'):
            continue
        newest = max(newest, ts)
        a, m = row.get('to'), row['model']
        if not (NOT_FOUND.search(str(row.get('reply') or '')) or row.get('error') == 'not_found' and not row.get('tokens')) or a not in r['agents']:
            continue
        e = r['agents'][a]['models'].setdefault(m, {'status': 'listed', 'since': int(now), 'source': 'used', 'first_seen': int(now)})
        e['not_found'] = [t for t in (e.get('not_found') or []) if now - t < 7 * 86400] + [ts]
        changed = True
        if len(e['not_found']) >= c['retire_after_failures'] and e.get('status') != 'retired':
            e['refused'] = int(now)
            retire(r, a, m, f'calls failed with "model not found" {len(e["not_found"])} times in 7 days', pol, now)
    if newest != since:
        r['scan_ts'], changed = newest, True
    return changed
def enforce_rules(r, pol, now):
    """Pinned models are always listed, vetoed ones always retired."""
    c, changed = cfg(pol), False
    for a in [a for a in (c['pinned'] or {}) if _lst(c['pinned'], a)]:
        r['agents'].setdefault(a, {'tiers': [], 'models': {}})
    for a, x in r['agents'].items():
        for m in _lst(c['vetoed'], a):
            e = x['models'].get(m)
            if e and e.get('status') != 'retired':
                e.update(status='retired', since=int(now), retired_reason='vetoed in policy.json')
                changed = _hist(r, a, m, 'retired', 'vetoed in policy.json', now) or True
        for m in _lst(c['pinned'], a):
            e = x['models'].setdefault(m, {'first_seen': int(now), 'source': 'pinned'})
            if e.get('status') in (None, 'retired'):
                e.update(status='listed', since=int(now), pinned=True)
                changed = _hist(r, a, m, 'added', 'pinned in policy.json', now) or True
        stale = [al['key'] for al in r.get('alerts', []) if al.get('key', '').startswith(f'pinned:{a}:') and al['key'].split(':', 2)[2] not in _lst(c['pinned'], a)]
        stale += [f'empty:{a}'] if _live(x) and any(al.get('key') == f'empty:{a}' for al in r.get('alerts', [])) else []
        r['alerts'] = [al for al in r.get('alerts', []) if al.get('key') not in stale]
        changed |= bool(stale)
    return changed

def mark_gone(r, now):
    """Entries that are gone for the first time get gone and the role they had, by the files before this change. Returns [(agent, model, role)],
    one per model without its efforts. A refusal ends after a day unless the model retired."""
    out, before = [], model_catalogue.resolve()['vendors']
    for a, x in r['agents'].items():
        base = lambda m: model_catalogue.split_effort(m)[0]
        name = lambda m: base(m) if model_catalogue.gone(x, base(m)) else m      # one effort may be gone alone
        for e in x['models'].values():
            if e.get('status') != 'retired' and now - e.get('refused', now) > 86400:
                del e['refused']
        known = {name(m) for m, e in x['models'].items() if e.get('gone')}
        for m, e in x['models'].items():
            if not model_catalogue.gone(x, m):
                e.pop('gone', None)
            elif not e.get('gone'):
                v = before.get(a) or {}
                e.update(gone=int(now), role=next((k for k, n in (v.get('roles') or {}).items() if base(m) in (base(n), (v['models'].get(base(n)) or {}).get('id'))), None))
                if name(m) not in known and (e.get('refused') or e.get('status') != 'retired'):       # old retired names are no news
                    out.append((a, name(m), e['role']))
                known.add(name(m))
    return out
def log_gone(news, now):
    """One line per model in the log of the scheduler."""
    after = model_catalogue.resolve()['vendors'] if news else {}
    for a, m, role in news:
        text = f'{a} no longer offers {m}' + (f'; role {role} goes to {((after.get(a) or {}).get("roles") or {}).get(role) or "no model"}' if role else '')
        with open(f'{STATE}/scheduler-actions.jsonl', 'a') as f:
            f.write(json.dumps({'ts': time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(now)), 'id': None, 'action': 'model-gone', 'step': a, 'reason': text}) + '\n')

def tick(now=None, discover=True, help_text=None, refresh=True, refused=None):
    """Hourly: new models, failures, rules. Calls no model. Returns one line. refused = (agent, model): a call just failed with "no such model"."""
    now, pol = int(now or time.time()), policy()
    with locked():
        r = load() or seed(pol, now)
        was = json.dumps(r['agents'])
        changed = enforce_rules(r, pol, now) | (not os.path.exists(ROSTER))
        d = r.setdefault('discovery', {})
        if refused:
            ms = r['agents'].setdefault(refused[0], {'tiers': [], 'models': {}})['models']
            ms.setdefault(refused[1], {'status': 'listed', 'since': now, 'source': 'used', 'first_seen': now})['refused'] = now
        if discover:
            ag, fresh, t = discover_antigravity(now, refresh)
            if t and t != (d.get('antigravity') or {}).get('list_ts'):
                for a in ('gemini', 'agclaude'):
                    if a in r['agents'] or ag[a]:
                        apply_discovery(r, a, ag[a], fresh, pol, now)
                        r['agents'][a].update({'offered': ag[a]} if fresh else {})
                d['antigravity'], changed = {'ts': now, 'list_ts': t, 'count': len(ag['gemini']) + len(ag['agclaude']), 'complete': fresh}, True
            for a in ('gemini', 'agclaude') if fresh else ():       # a list that an older version has read: it did not keep offered
                if a in r['agents']:
                    r['agents'][a].setdefault('offered', ag[a])
            if now - (d.get('claude') or {}).get('ts', 0) > 20 * 3600:
                ids = discover_claude(help_text)
                apply_discovery(r, 'claude', ids, False, pol, now)
                d['claude'], changed = {'ts': now, 'count': len(ids), 'complete': False, 'note': 'aliases from claude --help plus its cache in ~/.claude.json'}, True
            for a in VENDOR_LISTS:
                j = rjson(f'{STATE}/usage/models-{a}.json') or {}
                ids = [m.get('id') for m in j.get('models', []) if isinstance(m, dict) and isinstance(m.get('id'), str)]
                if j.get('t') and ids and j['t'] != (d.get(a) or {}).get('list_ts'):
                    apply_discovery(r, a, ids, False, pol, now)
                    r['agents'][a]['offered'] = ids
                    d[a], changed = {'ts': now, 'list_ts': j['t'], 'count': len(ids), 'complete': False}, True
                elif ids and a in r['agents']:
                    r['agents'][a].setdefault('offered', ids)
        changed |= scan_failures(r, pol, now)
        news = mark_gone(r, now)
        if changed or was != json.dumps(r['agents']):
            r['ts'] = now
            wjson(ROSTER, r)
        log_gone(news, now)
    n = [e.get('status') == 'retired' for x in r['agents'].values() for e in x['models'].values()]
    return f'{n.count(False)} listed across {len(r["agents"])} agents; {n.count(True)} retired'

if __name__ == '__main__':
    print(tick()) if sys.argv[1:2] == ['tick'] else print(__doc__)
