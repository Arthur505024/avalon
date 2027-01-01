#!/usr/bin/env python3
"""Model catalogue: roles of each vendor's models (strongest / strong / mid / fast), effort and where the data comes from. It calls no model.

Data from models.dev, for the vendors in model-catalogue.json; the code names none. See README.md.
  refresh()  the only network access. After a failure, broken JSON, or a vendor with less than half of its models: the old data stays
  resolve()  reads files; no network, no models, writes nothing
Needs only paths.py and jsonio.py, so it can be copied out and used alone. _host() alone asks model_roster, for a list or policy not given.

  model_catalogue.py refresh
  model_catalogue.py show [--json]
"""
import contextlib, fcntl, json, os, re, sys, time, urllib.request

import jsonio
import paths

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = f'{HERE}/model-catalogue.json'
CATALOGUE = f'{paths.STATE}/model-catalogue.json'
ROLES = ('strongest', 'strong', 'mid', 'fast')
EFFORT_SUFFIX = ('low', 'medium', 'high', 'xhigh', 'max')     # effort at the end of a name, weakest first
FIELDS = ('id', 'family', 'name', 'release_date', 'reasoning', 'reasoning_options')
TIMEOUT = 30


def _read(p):
    try:
        with open(p) as f:
            return json.load(f), None
    except (OSError, ValueError) as e:
        return None, f'{p} not found' if isinstance(e, FileNotFoundError) else f'{p} unreadable: {type(e).__name__}'


def _host(name):
    """The roster path (ROSTER) and policy (policy) of model_roster, when the caller gives none."""
    import model_roster
    return getattr(model_roster, name)


def __getattr__(name):          # old code and tests use model_catalogue.model_roster: load it then
    if name == 'model_roster':
        import model_roster
        return model_roster
    raise AttributeError(name)


def _lst(d, agent):
    return [x for x in v if isinstance(x, str)] if isinstance(v := (d or {}).get(agent) or [], list) else []


def _rules(pol, vetoed, pinned):
    """vetoed / pinned ({vendor: [names]}); from the section model_roster of policy when not given."""
    if vetoed is None or pinned is None:
        c = (pol if pol is not None else _host('policy')()).get('model_roster') or {}
        vetoed, pinned = c.get('vetoed', {}) if vetoed is None else vetoed, c.get('pinned', {}) if pinned is None else pinned
    return vetoed, pinned


def _roster(path):
    """The roster, with the same check as model_roster.load; {} when it is not valid."""
    r, _ = _read(path)
    ok = isinstance(r, dict) and isinstance(r.get('agents'), dict) and \
        all(isinstance(x, dict) and isinstance(x.get('models'), dict) for x in r['agents'].values())
    return r if ok else {}


def config(path=None):
    c, err = _read(path or CONFIG)
    ok = isinstance(c, dict) and isinstance(c.get('vendors'), dict)
    return (c, None) if ok else (None, err or 'model-catalogue.json has no vendors')


# -- refresh: the only network access --
def _fetch(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'avalon-model-catalogue'})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read()


def _slim(m):
    cost = m.get('cost') if isinstance(m.get('cost'), dict) else {}
    keep = {k: cost.get(k) for k in ('cache_read', 'cache_write') if cost.get(k) is not None}     # cache prices, for prices_refresh
    return dict({k: m.get(k) for k in FIELDS}, cost=dict({'input': cost.get('input'), 'output': cost.get('output')}, **keep))


def refresh(fetch=None, path=None, cfg_path=None, now=None):
    """(ok, reason). After a failure the old data stays."""
    cfg, err = config(cfg_path)
    if not cfg:
        return False, err
    path = path or CATALOGUE
    with contextlib.suppress(OSError):          # the time of this try, for keep_fresh; a success writes the file again
        os.utime(path, (now or time.time(),) * 2)
    try:
        raw = (fetch or _fetch)(cfg.get('source') or 'https://models.dev/api.json')
        data = json.loads(raw)
        if not isinstance(data, dict): raise ValueError('not an object')
    except ValueError as e:
        return False, f'bad JSON from models.dev: {e}'
    except Exception as e:
        return False, f'fetch failed: {type(e).__name__}: {e}'
    prev, _ = _read(path)
    prev = (prev or {}).get('providers') or {} if isinstance(prev, dict) else {}
    out, kept = {}, {}
    for p in sorted({v.get('provider') for v in cfg['vendors'].values() if isinstance(v, dict)} - {None}):
        ms = ((data.get(p) or {}).get('models') or {}) if isinstance(data.get(p), dict) else {}
        out[p] = {k: _slim(m) for k, m in ms.items() if isinstance(m, dict)} if isinstance(ms, dict) else {}
        before = len((prev.get(p) or {}))
        if before and len(out[p]) * 2 < before:     # less than half: keep the old data for this vendor only
            kept[p] = f'{len(out[p])} models, down from {before}; kept the previous list'
            out[p] = prev[p]
    jsonio.wjson(path, {'fetched_at': int(now or time.time()), 'source': cfg.get('source'), 'providers': out, 'kept': kept})
    return True, f'{sum(len(v) for v in out.values())} models from {len(out)} providers' + (f'; kept {kept}' if kept else '')


def keep_fresh(now=None, path=None, **kw):
    """For the usage job of an install without the daily timer (public edition): fetch again, once a day and after a failure at most once an
    hour, a list that a person once fetched (avalon setup, or `refresh`). No list = no request: a person always starts the first one."""
    now, path = now or time.time(), path or CATALOGUE
    if not os.path.exists(path):
        return False
    with open(f'{path}.lock', 'a') as lock:     # two usage runs at once: only one passes the check and takes this hour
        fcntl.flock(lock, fcntl.LOCK_EX)
        cat, _ = _read(path)
        if not isinstance(cat, dict) or now - (cat.get('fetched_at') or 0) < 86400 or now - os.path.getmtime(path) < 3600:
            return False
        os.utime(path, (now, now))
    return refresh(path=path, now=now, **kw)[0]


# -- resolve: reads files only --
def split_effort(name):
    """x-pro-5-5-high -> ('x-pro-5-5', 'high'); without effort (name, None)."""
    base = re.sub(r'\[[^\]]*\]$', '', (name or '').strip())
    for e in EFFORT_SUFFIX:
        if base.endswith('-' + e) and len(base) > len(e) + 1:
            return base[:-len(e) - 1], e
    return base, None


def gone(x, name):
    """Does the vendor of this roster entry no longer offer the name? refused: a call said so. offered: the last list of its own tool; a vendor
    without such a list has none, and there only refused and retired count (retired by a veto does not: that is a rule of the owner).
    A name without effort is offered when it is listed with any effort, and gone when all its efforts are."""
    ms, offered, base = x.get('models') or {}, x.get('offered'), split_effort(name)[0]
    listed = isinstance(offered, list) and (name in offered or name in {split_effort(o)[0] for o in offered})

    def out(n):
        e = ms.get(n) or {}
        why = str(e.get('retired_reason') or '')
        return bool(e.get('refused')) or (e.get('status') == 'retired' and not why.startswith('vetoed') and (why.startswith('calls failed') or not listed))
    own = [n for n in (name, base) if n in ms][:1] or [n for n in ms if split_effort(n)[0] == base]
    if (ms.get(base) or {}).get('refused') or (own and all(map(out, own))):
        return True
    return isinstance(offered, list) and not listed


def _efforts(entry):
    for o in (entry or {}).get('reasoning_options') or []:
        if isinstance(o, dict) and o.get('type') == 'effort' and isinstance(o.get('values'), list):
            return list(o['values'])
    return []


def _match(base, vcfg, cat):
    """Name in the roster (without effort) -> entry of models.dev: by the table ids, else the same id, else an alias = the newest of its family."""
    if (vcfg.get('ids') or {}).get(base) in cat:
        return cat[vcfg['ids'][base]]
    if base in cat:
        return cat[base]
    pre = vcfg.get('alias_prefix')
    if pre and not any(ch.isdigit() for ch in base):
        fam = [m for m in cat.values() if m.get('family') == pre + base]
        if fam:
            return max(fam, key=lambda m: (m.get('release_date') or '', m.get('id') or ''))
    return None


def _out_price(m):
    v = (m.get('cost') or {}).get('output')
    return v if isinstance(v, (int, float)) else None


def _series(m):
    """Series = id without its version numbers: x-6.2-sol and x-6-sol are x-sol (old and new); x-pro-5-5 and x-pro-5 are x-pro;
    x-4-carbon is x-carbon and x-4-neon x-neon (two series of one generation). Not the family of models.dev, which may put both
    into one family; one of them would then be dropped as old."""
    return '-'.join(t for t in (m.get('id') or '').split('-') if not re.fullmatch(r'[\d.]+', t))


def _rank(found):
    """found = [(name, entry)] -> (names by price, highest first; unranked names). Of each series only the newest; no other name is lost."""
    newest = {}
    for name, m in found:
        fam = _series(m)
        if fam not in newest or (m.get('release_date') or '') > (newest[fam][1].get('release_date') or ''):
            newest[fam] = (name, m)
    priced = [(n, m) for n, m in newest.values() if _out_price(m) is not None]
    unranked = sorted(n for n, m in newest.values() if _out_price(m) is None)
    key = lambda x: (_out_price(x[1]), x[1].get('release_date') or '')
    priced.sort(key=key, reverse=True)
    tied = [n for n, m in priced if [key(o) for o in priced].count(key((n, m))) > 1]
    return [n for n, _ in priced if n not in tied], unranked + tied


def never_listed(entry):
    """A start value of policy.json that the vendor's tool does not list: missing in a complete list and never seen in one. Not to be used, without
    waiting for the second check that retires a model once seen."""
    return entry.get('source') == 'seed' and bool(entry.get('missing')) and not entry.get('last_seen')


def _vendor(agent, vcfg, cat, roster, vetoed, pinned, as_of):
    x = ((roster or {}).get('agents') or {}).get(agent) or {}
    veto, pinned = set(_lst(vetoed, agent)), [p for p in _lst(pinned, agent) if not gone(x, p)]
    ms = x.get('models') if isinstance(x.get('models'), dict) else {}
    names = [m for m, e in ms.items() if isinstance(e, dict) and e.get('status') != 'retired' and m not in veto and not gone(x, m) and not never_listed(e)]
    names += [p for p in pinned if p not in names and p not in veto]
    seen_eff, found, detail, unmatched = {}, {}, {}, []
    for n in names:
        base, eff = split_effort(n)
        m = _match(base, vcfg, cat)
        if eff:
            seen_eff.setdefault(base, set()).add(eff)
        if m is None:
            unmatched += [base] if base not in unmatched else []
            continue
        found.setdefault(m['id'], (base, m))
    for base, m in found.values():
        ev = _efforts(m)
        if base in seen_eff:
            order = ev + [e for e in EFFORT_SUFFIX if e not in ev]
            ev = [e for e in order if e in seen_eff[base]]
        detail[base] = {'id': m.get('id'), 'family': m.get('family'), 'release_date': m.get('release_date'),
                        'output': _out_price(m), 'efforts': ev}
    tiers = [t for t in x.get('tiers') or [] if isinstance(t, str) and (ms.get(t) or {}).get('status') == 'active' and t not in veto and not gone(x, t)]
    listed, lp_unranked = _rank(found.values())
    if tiers and all(ms[t].get('promoted') or (ms[t].get('exam') or {}).get('ok') for t in tiers):   # a start value without an exam
        tiers += [p for p in pinned if p not in tiers and p not in veto]
        tb = {split_effort(t)[0] for t in tiers}   # names the exam did not rank go to unranked: none may get lost
        ranked, unranked, source = tiers, [n for n in listed + lp_unranked if n not in tb], 'examined'
    else:
        ranked, unranked, source = listed, lp_unranked, 'list-price'
    unranked = unranked + ranked[len(ROLES):] + [u for u in unmatched if u not in ranked]
    top = split_effort(ranked[0])[0] if ranked else None
    efforts = (detail.get(top) or {}).get('efforts') or []
    return {'roles': dict(zip(ROLES, ranked)), 'unranked': unranked, 'efforts': efforts, 'fast_mode': None,
            'source': source, 'as_of': as_of, 'models': detail}


def _local(vcfg, cfg_dir):
    src = vcfg.get('model_from') or {}
    p, _ = _read(os.path.join(cfg_dir, src.get('file') or ''))
    m = ((p or {}).get(src.get('key') or '') or {}).get('model') if isinstance(p, dict) else None
    return {'roles': {ROLES[0]: m} if m else {}, 'unranked': [], 'efforts': [], 'fast_mode': None, 'source': 'local', 'as_of': None, 'models': {}}


def resolve(catalogue=None, roster=None, cfg_path=None, pol=None, vetoed=None, pinned=None):
    """{'vendors': {vendor: {...}}, 'note': reason or None}. A missing or broken file gives an empty result and a reason; nothing is raised.
    vetoed / pinned come from pol, else policy.json; roster from model_roster.ROSTER."""
    try:
        cfg, err = config(cfg_path)
        if not cfg:
            return {'vendors': {}, 'note': err}
        cat, err = _read(catalogue or CATALOGUE)
        if not isinstance(cat, dict) or not isinstance(cat.get('providers'), dict):
            return {'vendors': {}, 'note': err or 'catalogue is malformed; run model_catalogue.py refresh'}
        r, err = _read(roster or _host('ROSTER'))
        if not isinstance(r, dict) or not isinstance(r.get('agents'), dict):
            return {'vendors': {}, 'note': err or 'model roster is malformed'}
        vetoed, pinned = _rules(pol, vetoed, pinned)
        cfg_dir = os.path.dirname(os.path.abspath(cfg_path or CONFIG))
        out = {}
        for agent, v in ((a, v) for a, v in cfg['vendors'].items() if isinstance(v, dict)):
            if v.get('provider') is None:
                out[agent] = _local(v, cfg_dir)
            else:
                prov = cat['providers'].get(v['provider']) or {}
                out[agent] = _vendor(agent, v, prov if isinstance(prov, dict) else {}, r, vetoed, pinned, cat.get('fetched_at'))
        return {'vendors': out, 'note': None}
    except Exception as e:
        return {'vendors': {}, 'note': f'resolve failed: {type(e).__name__}: {e}'}


def role_tiers(pol=None, catalogue=None, roster=None, cfg_path=None, sources=None, vetoed=None, pinned=None):
    """{vendor: [full names, strongest first]}: the roles, then unranked. Vendors whose names carry effort get the highest one of the roster.
    A note, or no models: model_tiers of policy. Pinned names are always in, vetoed never. sources gets {vendor: 'catalogue' | 'policy'}."""
    pol = pol if pol is not None else _host('policy')()
    vetoed, pinned = _rules(pol, vetoed, pinned)
    roster = roster or _host('ROSTER')
    res, r = resolve(catalogue, roster, cfg_path, pol, vetoed, pinned), _roster(roster)
    seed = {a: t for a, t in (pol.get('model_tiers') or {}).items() if isinstance(t, list)}
    out = {}
    for a in sorted(set(seed) | {a for a in (pinned or {}) if _lst(pinned, a)}):
        v, veto = {} if res['note'] else res['vendors'].get(a) or {}, set(_lst(vetoed, a))
        x = (r.get('agents') or {}).get(a) or {}
        ms, top = x.get('models') or {}, {}
        for m, e in ms.items():
            base, eff = split_effort(m)
            if not eff or (e or {}).get('status') == 'retired' or m in veto or gone(x, m) or never_listed(e or {}):
                continue
            if EFFORT_SUFFIX.index(eff) >= EFFORT_SUFFIX.index(top.get(base, eff)):
                top[base] = eff
        names = [n if n in ms or n not in top else f'{n}-{top[n]}' for n in list((v.get('roles') or {}).values()) + list(v.get('unranked') or [])]
        names = [n for i, n in enumerate(names) if n not in veto and n not in names[:i]]
        src, names = ('catalogue', names) if names else ('policy', [m for m in seed.get(a, []) if m not in veto and not gone(x, m)])
        if names := names + [p for p in _lst(pinned, a) if p not in names and p not in veto and not gone(x, p)]:
            out[a], (sources if sources is not None else {})[a] = names, src
    return out


def main(argv):
    if argv[:1] == ['refresh']:
        ok, why = refresh()
        return print(('ok: ' if ok else 'not updated: ') + why) or (0 if ok else 1)
    if argv[:1] == ['show']:
        r = resolve()
        if '--json' in argv:
            return print(json.dumps(r, ensure_ascii=False, indent=1)) or 0
        print('note:', r['note']) if r['note'] else None
        for a, v in r['vendors'].items():
            when = time.strftime('%Y-%m-%d %H:%M', time.localtime(v['as_of'])) if v['as_of'] else '-'
            print(f'{a} [{v["source"]}, as of {when}]', ' · '.join(f'{k}={m}' for k, m in v['roles'].items()) or '(none)',
                  *[f'\n  {k}: ' + ', '.join(v[k]) for k in ('unranked', 'efforts') if v[k]], sep=' ')
        return 0
    print('usage: model_catalogue.py refresh | show [--json]')
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
