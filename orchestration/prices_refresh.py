#!/usr/bin/env python3
"""Brings the price table up to date every day from the model catalogue (models.dev, fetched by model_catalogue.py refresh). No network, no model.
Rules and files: README.md. prices.json in git is not changed; the result goes to prices.auto.json.

  prices_refresh.py [--dry-run]
run() needs only model_catalogue, jsonio and paths, and gets the models as extra_names; the command line collects them from ledger and roster.
"""
import datetime, os, re, sys, time

import jsonio
import model_catalogue
import paths

HERE = os.path.dirname(os.path.abspath(__file__))
STATE, PRICES = paths.STATE, f'{HERE}/prices.json'
AUTO, CHANGES = f'{STATE}/prices.auto.json', f'{STATE}/price-changes.jsonl'
KEYS = ('input', 'output', 'cache_read', 'cache_write')
SNAPSHOT_MAX_DAYS, HOLD_DAYS, STALE_DAYS, MAX_JUMP, LO, HI = 3, 3, 30, 0.5, 0.01, 500
EFFORT = re.compile(r'-(low|medium|high|xhigh|max)$')


_day = lambda ts: datetime.datetime.fromtimestamp(ts, datetime.timezone(datetime.timedelta(hours=8))).date()
_same = lambda a, b: a == b or (a is not None and b is not None and abs(float(a) - float(b)) < 1e-9)

def used_names(roster, ledger_rows, since):
    """Names of the models in the roster and in the dispatch log of the last 7 days, as written there."""
    out = {str(r['model']) for r in ledger_rows if (r.get('ts') or 0) >= since and r.get('model')}
    return out.union(*(set(a.get('models') or {}) for a in ((roster or {}).get('agents') or {}).values() if isinstance(a, dict)))


def check(old, new):
    """New prices -> None (plausible), or why not. Such a price is held and used only after it has come for 3 days in a row."""
    if any(not (LO <= v <= HI) for v in new.values() if v is not None):
        return 'out of range'
    if (new.get('output') or 0) < (new.get('input') or 0):
        return 'output < input'
    if None not in (new.get('cache_read'), new.get('input')) and new['cache_read'] >= new['input']:
        return 'cache_read >= input'
    jump = [k for k, v in new.items() if v is not None and old.get(k) and abs(v - old[k]) / old[k] > MAX_JUMP]
    return f'{",".join(jump)} changed > 50%' if jump else None


def run(now=None, prices_path=None, cat_path=None, auto_path=None, changes_path=None, extra_names=(), dry=False):
    now = now or time.time()
    today, iso = _day(now), _day(now).isoformat()
    tbl = jsonio.rjson(prices_path or PRICES, {}) or {}
    base, aliases = tbl.get('models') or {}, tbl.get('aliases') or {}
    auto = jsonio.rjson(auto_path or AUTO, {}) or {}
    prev = auto.get('models') if isinstance(auto.get('models'), dict) else {}
    cat = jsonio.rjson(cat_path or model_catalogue.CATALOGUE, {}) or {}
    provs = cat.get('providers') if isinstance(cat.get('providers'), dict) else {}
    old_counts = auto.get('provider_counts') or {}
    fresh = bool(cat.get('fetched_at')) and now - cat['fetched_at'] <= SNAPSHOT_MAX_DAYS * 86400
    kept = cat.get('kept') if isinstance(cat.get('kept'), dict) else {}
    frozen = {p: ('snapshot older than 3 days' if not fresh else 'model count halved')
              for p, ms in provs.items() if not fresh or p in kept or len(ms) * 2 < (old_counts.get(p) or 0)}
    frozen.update({} if provs else {'catalogue': 'no snapshot (run model_catalogue.py refresh)'})
    where = {mid: p for p, ms in provs.items() for mid in ms}

    names = set(base) | set(aliases.values()) | set(prev)
    for n in extra_names:
        n = str(n).strip().lower()
        n = aliases.get(n, n)
        b = aliases.get(EFFORT.sub('', n), EFFORT.sub('', n))
        if n not in names and b not in names:
            names.add(n if n in where else b)

    out, rows, report = {}, [], []
    for name in sorted(names):
        p, b = prev.get(name) or {}, base.get(name) or {}
        cur = {k: p[k] if p.get(k) is not None else b.get(k) for k in KEYS}
        prov = where.get(name)
        e = dict(cur, checked=p.get('checked') or b.get('verified'), verified=p.get('verified') or b.get('verified'),
                 source='models.dev', provider=prov, **({'pending': p['pending']} if p.get('pending') else {}))
        if prov in frozen or not provs:
            e['status'] = f'skipped: {frozen.get(prov) or frozen["catalogue"]}'
        elif prov is None:
            e['status'] = 'not_in_catalogue'
        else:
            cost = provs[prov][name].get('cost') or {}
            new = {k: (cost[k] if isinstance(cost.get(k), (int, float)) else cur[k]) for k in KEYS}
            e['checked'] = e['verified'] = iso
            same = all(_same(new[k], cur[k]) for k in KEYS)
            why = None if same else check(cur, new)
            if why:                             # held: used after HOLD_DAYS days in a row with the same value
                pd = e.get('pending') or {}
                if pd.get('value') == new and pd.get('last') == (today - datetime.timedelta(days=1)).isoformat():
                    pd = dict(pd, days=pd['days'] + 1, last=iso)
                elif not (pd.get('value') == new and pd.get('last') == iso):
                    pd = {'value': new, 'days': 1, 'last': iso}
                e['pending'], why = pd, None if pd['days'] >= HOLD_DAYS else why
            e['status'] = 'same' if same else 'held' if why else 'adopted'
            if not why:
                e.update(new)
                e.pop('pending', None)
            if not same:
                rows.append({'ts': int(now), 'date': iso, 'model': name, 'old': cur, 'new': new,
                             'status': e['status'], 'source': 'models.dev', **({'reason': why} if why else {})})
        c = e.get('checked')
        e['price_stale'] = bool(c) and (today - datetime.date.fromisoformat(c)).days > STALE_DAYS
        if e.get('pending') or any(e.get(k) is not None for k in KEYS):
            out[name] = e
        report.append((name, e['status'], e['price_stale'], {k: e.get(k) for k in KEYS}))

    counts = dict(old_counts, **{p: len(ms) for p, ms in provs.items() if p not in frozen})
    if not dry:
        jsonio.wjson(auto_path or AUTO, {'updated': iso, 'source': 'models.dev',
                                           'catalogue_fetched_at': cat.get('fetched_at'), 'provider_counts': counts, 'models': out})
        jsonio.append(changes_path or CHANGES, rows)
    return report, frozen


def main(argv):
    import conductor_ledgers, estimate, model_roster     # only the command line needs ledger and roster
    dry, rows = '--dry-run' in argv, estimate.read_jsonl(estimate.LEDGER, conductor_ledgers.read)
    names = used_names(model_roster.load(f'{STATE}/model-roster.json') or {}, rows, time.time() - 7 * 86400)
    report, frozen = run(extra_names=names, dry=dry)
    for p, why in sorted(frozen.items()):
        print(f'{p}: not touched ({why})')
    for name, st, stale, v in report:
        price = ' '.join(f'{k}={v[k]}' for k in KEYS if v[k] is not None) or '-'
        print(f'{name:28} {st:22} {price}{"  price_stale" if stale else ""}')
    return print('dry run: nothing written' if dry else f'wrote {AUTO}') or 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
