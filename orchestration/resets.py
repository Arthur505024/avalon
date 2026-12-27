#!/usr/bin/env python3
"""When is it best to press a manual "Limit reset" of a Claude account?

Only the owner can press it, on the account page, and we cannot read what is available: he notes it in claude-resets.json in the state folder.
- full: the week and the 5-hour window become 0. Its window is seven_day (all models).
- fable: Fable's quota and the 5-hour window. Its window is fable_week.

What it is worth: it brings back what is used at the moment of the press, but only what can still be used before the next natural reset counts.
  worth = used % * share that can still be used
That share: the real speed (growth in the last 24 hours, or the owner's expected use, whichever is more) * time to the reset / used;
if unknown, by experience: at full speed a week lasts about FULL_USE_HOURS hours.

Plan (optional, from the owner): planned {"press_when_used_pct": 90, "not_before": "2026-12-03T16:00+08:00"} for a reset.
Then its threshold is used, and no reminder comes before not_before. While it is useful, decide.outlook counts what it brings back
(planned_refill), and
decide.keep keeps nothing for the owner (floor = 100 - threshold). Nothing is pressed automatically: the owner decides.

  resets.py show       print the present advice
"""
import datetime, json, os, sys, time

import paths

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = paths.STATE
RESETS = f'{STATE}/claude-resets.json'
HISTORY = f'{STATE}/quota-history.jsonl'
TZ = datetime.timezone(datetime.timedelta(hours=8))

WINDOW = {'full': 'seven_day', 'fable': 'fable_week'}       # its window in the quota file
HIST_WINDOW = {'full': 'week', 'fable': 'fable_week'}       # its name in quota-history.jsonl
LABEL = {'full': 'Full reset', 'fable': 'Fable reset'}
WHAT = {'full': 'of the week', 'fable': 'of the Fable allowance'}
PRESS_USED_PCT = 85          # used at least so much
PRESS_MIN_HOURS = 24         # hours to the natural reset, at least; else wait for that
PRESS_MIN_VALUE = 30         # worth a reminder only if so many more % can be used
EXPIRY_REMIND_H = 48         # remind 2 days before it expires
FULL_USE_HOURS = 72          # by experience: a week at full speed lasts about 3 days


def rjson(p, d=None):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return d


def parse_ts(s):
    try:
        return datetime.datetime.fromisoformat(str(s)).timestamp()
    except (TypeError, ValueError):
        return None


def load(path=None):
    d = rjson(path or RESETS, {}) or {}
    out = []
    for r in d.get('resets') or []:
        if isinstance(r, dict) and r.get('kind') in WINDOW:
            out.append(dict(r, expires_ts=parse_ts(r.get('expires'))))
    return out


def when(ts, now=None):
    """'Thu 16:00' in Taipei time; more than 6 days away: 'Mar 9 15:59'."""
    d = datetime.datetime.fromtimestamp(ts, TZ)
    if abs(ts - (now or time.time())) > 6 * 86400:
        return f'{d.strftime("%b")} {d.day} {d.strftime("%H:%M")}'
    return d.strftime('%a %H:%M')


def recent_burn(kind, now, hours=24, hist=None):
    """Growth of this window in % per hour over the last hours, within one reset period. None without enough data."""
    rows = hist
    if rows is None:
        rows = []
        try:
            with open(HISTORY) as f:
                for l in f:
                    if HIST_WINDOW[kind] not in l:
                        continue
                    try:
                        r = json.loads(l)
                    except ValueError:
                        continue
                    rows.append(r)
        except OSError:
            return None
    rows = sorted((r for r in rows if r.get('window') == HIST_WINDOW[kind] and now - hours * 3600 <= (r.get('ts') or 0) <= now
                   and str(r.get('pool', '')).startswith('claude@')), key=lambda r: r['ts'])
    if len(rows) < 2:
        return None
    last = rows[-1]
    same = [r for r in rows if abs((r.get('resets_at') or 0) - (last.get('resets_at') or 0)) <= 900]
    first = same[0]
    span = (last['ts'] - first['ts']) / 3600
    if span < 6:
        return None
    return max(0.0, (last['used'] - first['used']) / span)


def value(kind, used, hours_left, now=None, est=None, hist=None, achievable=None, floor_min=1.0):
    """How many more % could be used before the natural reset after a press now: (value, share that can be used, basis).
    E = expected use until then (measured speed or the owner's expected use, whichever is more; else by experience, see FULL_USE_HOURS),
    limited by the 5-hour window (achievable, from decide.feasibility).
    What we keep falls to 0 toward the reset, so without a press H0 = 100 - used - floor_min can still be used; with it 100 - floor_min.
    value = min(E, 100 - floor_min) - min(E, H0)."""
    now = now or time.time()
    if used <= 0 or hours_left <= 0:
        return 0, 0.0, 'nothing used'
    burn = recent_burn(kind, now, hist=hist)
    arth = None
    if kind == 'full':
        try:
            sys.path.insert(0, HERE)
            import estimate
            v, ok = estimate.arthur_expected('claude', 'week', now, now + hours_left * 3600, est)
            arth = v if ok else None
        except Exception:
            arth = None
    if burn is not None or arth is not None:
        expected = max(burn * hours_left if burn is not None else 0.0, arth or 0.0)
        basis = f'measured use of about {round((burn or 0) * 24)}% a day' if burn is not None else 'your predicted use'
    else:
        expected = 100.0 * min(1.0, hours_left / FULL_USE_HOURS)
        basis = f'assumes the agents can use a full week in about {FULL_USE_HOURS // 24} days'
    if achievable is not None and achievable < expected:
        expected = max(0.0, achievable)
        basis += f'; the 5-hour limits allow about {round(achievable)}% at full speed'
    v = max(0.0, min(expected, 100 - floor_min) - min(expected, max(0.0, 100 - used - floor_min)))
    return round(v), round(min(1.0, v / used), 2), basis


def achievable(kind, usage, now, est=None):
    """How many % of the week full speed can still use before the reset, limited by the 5-hour window (only full; decide.feasibility), or None."""
    if kind != 'full':
        return None
    try:
        sys.path.insert(0, HERE)
        import decide
        wk, f5 = (usage or {}).get('seven_day') or {}, (usage or {}).get('five_hour') or {}
        if not wk.get('resets_at') or wk['resets_at'] <= now:
            return None
        five = None
        if f5.get('resets_at') and f5['resets_at'] > now and isinstance(f5.get('used_pct'), (int, float)):
            five = {'left': 100 - f5['used_pct'], 'hours': (f5['resets_at'] - now) / 3600}
        share, _ = decide.five_hour_share('claude', est if est is not None else None)
        return decide.feasibility(0, wk['resets_at'], five, now, share)['achievable']
    except Exception:
        return None


def planned(r):
    """Plan of a reset (planned in claude-resets.json): {press_when_used_pct, not_before_ts}, or None when missing or malformed.
    No reminder before not_before; after it, the threshold of the plan replaces PRESS_USED_PCT."""
    p = r.get('planned') if isinstance(r, dict) else None
    if not isinstance(p, dict):
        return None
    pct = p.get('press_when_used_pct')
    if not isinstance(pct, (int, float)) or not 0 < pct <= 100:
        return None
    nb = parse_ts(p.get('not_before')) if p.get('not_before') else 0
    if nb is None:
        return None
    return {'press_when_used_pct': pct, 'not_before_ts': nb}


def advice(usage, now=None, resets=None, est=None, hist=None):
    """Entries for "Needs you": [{level, text, kind, reason}]. usage = the merged Claude quota file (five_hour, seven_day, fable_week)."""
    now = now or time.time()
    resets = load() if resets is None else resets
    out = []
    for r in resets:
        kind, exp = r['kind'], r.get('expires_ts')
        if r.get('used') or not exp or exp <= now:
            continue
        w = (usage or {}).get(WINDOW[kind]) or {}
        used, nat = w.get('used_pct'), w.get('resets_at')
        plan = planned(r)
        if isinstance(used, (int, float)) and nat and nat > now and not (plan and now < plan['not_before_ts']):
            hours = (nat - now) / 3600
            v, frac, basis = value(kind, used, hours, now, est, hist, achievable(kind, usage, now, est))
            at = plan['press_when_used_pct'] if plan else PRESS_USED_PCT
            if used >= at and hours >= PRESS_MIN_HOURS and v >= PRESS_MIN_VALUE:
                out.append({'level': 'warn', 'kind': kind, 'reason': 'press', 'value': v, 'planned': bool(plan),
                            'text': f'Press {LABEL[kind]} now' + (f' (your plan: at {at}% used)' if plan else '')
                                    + f' — about {v}% more {WHAT[kind]} before {when(nat, now)} '
                                    f'({used}% used, natural reset in {round(hours)} h; {basis}). Mark it used on the Claude card afterwards.'})
                continue
        if exp - now <= EXPIRY_REMIND_H * 3600:
            out.append({'level': 'warn', 'kind': kind, 'reason': 'expiring',
                        'text': f'{LABEL[kind]} expires {when(exp, now)} unused — pressing it before then beats losing it'
                                + (f' (now {used}% used {WHAT[kind]})' if isinstance(used, (int, float)) else '') + '. Mark it used on the Claude card afterwards.'})
    return out


def public(now=None, resets=None):
    """State of every reset for the site, without anything secret."""
    now = now or time.time()
    resets = load() if resets is None else resets
    return [{'kind': r['kind'], 'label': LABEL[r['kind']], 'what': r.get('what'), 'expires': r.get('expires_ts'),
             'expired': bool(r.get('expires_ts') and r['expires_ts'] <= now), 'used': bool(r.get('used')), 'used_at': r.get('used_at'),
             **({'planned': {'press_when_used_pct': planned(r)['press_when_used_pct'], 'not_before': planned(r)['not_before_ts'] or None}} if planned(r) else {})}
            for r in resets]


def mark_used(kind, who, now=None, path=None):
    """The owner has pressed a reset and says so on the site (only the signed-in owner can call this)."""
    path = path or RESETS
    if kind not in WINDOW:
        raise ValueError('unknown reset')
    d = rjson(path)
    if not isinstance(d, dict):
        raise ValueError('no resets on record')
    hit = None
    for r in d.get('resets') or []:
        if isinstance(r, dict) and r.get('kind') == kind and not r.get('used'):
            hit = r
            break
    if hit is None:
        raise ValueError(f'no unused {LABEL[kind]} on record')
    hit.update({'used': True, 'used_at': int(now or time.time()), 'used_by': str(who)[:60]})
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)
    return hit


def main():
    sys.path.insert(0, f'{paths.CORE}/skills/claude-usage')
    import claude_usage
    u = claude_usage.merge(rjson(f'{STATE}/usage/claude.json'), rjson(f'{paths.STATUS}/claude-usage.json'))
    for a in advice(u):
        print(a['text'])
    for r in public():
        p = r.get('planned')
        print(f'{r["label"]}: ' + ('used' if r['used'] else 'expired' if r['expired'] else f'unused, expires {when(r["expires"])}')
              + (f'; planned: press at {p["press_when_used_pct"]}% used' + (f', not before {when(p["not_before"])}' if p.get('not_before') else '') if p and not r['used'] else ''))


if __name__ == '__main__':
    main()
