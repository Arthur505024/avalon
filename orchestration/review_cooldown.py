"""Cooldown of a reviewer across cards: a vendor twice without a verdict (timeout, empty, no readable VERDICT) in window_min minutes is
skipped by new reviews for cooldown_min minutes; fallback in the same vendor still works, a verdict from a running review ends it early.
A review log that does not grow for silent_min minutes counts as no verdict: a number, or {vendor: {full, list}} (missing: 8).
<state>/review-cooldown.json = {vendor: {"fails": [ts...], "until": ts, "full": [1|0...], "full_at": [ts...]}}. full: last 10 full reviews of
the past 7 days (one without a time counts as older); 5 without a verdict: put last."""
import json, os, time

import paths

FILE = 'review-cooldown.json'
STRIKES = 2
DEFAULTS = {'window_min': 60, 'cooldown_min': 60, 'silent_min': 8}
BOUNDS = {'window_min': (5, 720), 'cooldown_min': (5, 720), 'silent_min': (2, 60)}


def params(cfg):
    """review_cooldown in scheduler.json, kept within the limits; bad values: default. silent_min as an object stays 8 here (see silent_for)."""
    raw, out = (cfg or {}).get('review_cooldown') or {}, {}
    for k, d in DEFAULTS.items():
        lo, hi = BOUNDS[k]
        try:
            out[k] = min(max(int(raw.get(k, d)), lo), hi)
        except (TypeError, ValueError):
            out[k] = d
    return out


SILENT_LO, SILENT_HI, FULL_KEEP, BEHIND_AT = 2, 60, 10, 5
FULL_MAX_AGE = 7 * 86400


def _minutes(value):
    if isinstance(value, bool):
        return None
    try:
        return min(max(int(value), SILENT_LO), SILENT_HI)
    except (TypeError, ValueError, OverflowError):
        return None


def silent_for(cfg, vendor, kind):
    """Minutes without a growing log that count as no verdict. A number is for all; an object is {vendor: {full, list}}; missing or bad: 8."""
    raw = ((cfg or {}).get('review_cooldown') or {}).get('silent_min', DEFAULTS['silent_min'])
    if not isinstance(raw, dict):
        return _minutes(raw) or DEFAULTS['silent_min']
    entry = raw.get(str(vendor or '').lower())
    if isinstance(entry, dict) and kind in entry:
        return _minutes(entry[kind]) or DEFAULTS['silent_min']
    return DEFAULTS['silent_min']


def _ends(v, now):
    """[(result, time)] of the full reviews that still count."""
    full, at = (v.get('full'), v.get('full_at')) if isinstance(v, dict) else (None, None)
    if not isinstance(full, list) or not isinstance(at, list) or len(full) != len(at):
        return []
    return [(x, t) for x, t in zip(full, at) if type(x) is int and x in (0, 1) and type(t) is int and now - t <= FULL_MAX_AGE][-FULL_KEEP:]


def _with_ends(v, ends):
    if ends:
        v['full'], v['full_at'] = [x for x, _ in ends], [t for _, t in ends]
    return v


def behind_reasons(vendors, now=None):
    """At least 5 of the last 10 full reviews without a verdict -> {vendor: reason for the skip}."""
    now, d, out = int(now or time.time()), load(), {}
    for name in vendors:
        ends = _ends(d.get(name), now)
        if (n := sum(x == 0 for x, _ in ends)) >= BEHIND_AT:
            out[name] = f'behind: {n} of last {len(ends)} full reviews gave no verdict'
    return out


def _path():
    return os.path.join(paths.STATE, FILE)


def load():
    try:
        with open(_path()) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(d):
    os.makedirs(paths.STATE, exist_ok=True)
    tmp = f'{_path()}.{os.getpid()}.tmp'
    with open(tmp, 'w') as f:
        json.dump(d, f)
    os.replace(tmp, _path())


def _hhmm(ts):
    return time.strftime('%H:%M', time.localtime(ts))


def record_no_verdict(vendor, cfg, now=None, full=False):
    """Note one missing verdict; STRIKES of them in the window start the cooldown. Returns its reason or None. full: adds 0 to full."""
    if not vendor or vendor == '?':
        return None
    now, p, d = int(now or time.time()), params(cfg), load()
    prev = d.get(vendor) if isinstance(d.get(vendor), dict) else {}
    fails = [t for t in prev.get('fails') or [] if now - t < p['window_min'] * 60] + [now]
    v = {'fails': fails, 'until': prev.get('until') or 0}
    ends = _ends(prev, now)
    if full:
        ends = (ends + [(0, now)])[-FULL_KEEP:]
    _with_ends(v, ends)
    if len(fails) >= STRIKES:
        v['until'] = now + p['cooldown_min'] * 60
    d[vendor] = v
    _save(d)
    return reason(v, now)


def record_verdict(vendor, full=False):
    """The vendor gave a verdict: a cooldown ends early; misses in the window stay (empty, verdict, empty is still two). full: adds 1 to full."""
    d = load()
    prev = d.get(vendor) if isinstance(d.get(vendor), dict) else {}
    v, changed = dict(prev), bool(prev.get('until'))
    if changed:
        v['until'] = 0
    if full and vendor and vendor != '?':
        now = int(time.time())
        _with_ends(v, (_ends(prev, now) + [(1, now)])[-FULL_KEEP:])
        changed = True
    if changed:
        d[vendor] = v
        _save(d)


def reason(v, now):
    if (v or {}).get('until', 0) <= now:
        return None
    fails = v.get('fails') or []
    return f'cooldown: {len(fails)} no-verdicts since {_hhmm(fails[0])}' if fails else 'cooldown'


def cooling(now=None):
    """{vendor: 'cooldown: N no-verdicts since HH:MM'}, only those cooling down now."""
    now = int(now or time.time())
    return {k: r for k, v in load().items() if (r := reason(v, now))}

