#!/usr/bin/env python3
"""Which vendor and model does a job get, and what did it cost? Rules: policy.json; abilities: capabilities.json; log:
  conductor-ledgers/ledger.jsonl. decide.py pick --kind <kind> [--env E] [--exclude a,b] [--public] [--grade G]   the choice as JSON; --public:
  may try the free AI Studio first decide.py record --to A --kind K --seconds N --ok 1|0 [--model M --env E --mode read|work --frm X --q0 w,f --q1
  w,f --stopped --error quota_exhausted] decide.py stats [--json]                                          counts for each vendor and kind of job
"""
import argparse, datetime, fcntl, json, os, re, sys, threading, time

import conductor_ledgers
import paths

HERE = os.path.dirname(os.path.abspath(__file__))
POLICY = f'{HERE}/policy.json'
CAPS = f'{HERE}/capabilities.json'
STATE = paths.STATE
LEDGER = f'{STATE}/{conductor_ledgers.LEDGER}'
UNCOUNTED = ('test', 'exam', 'verify')       # senders that do not count in statistics, breaker and tuning: tests, old model trials, sign-in checks


def rjson(p, d=None):
    try:
        return json.load(open(p))
    except (OSError, ValueError):
        return d


_ledger_lock = threading.Lock()
_ledger_cache = {'key': None, 'rows': []}


def ledger():
    try:
        with conductor_ledgers.read(LEDGER) as f:
            st1 = os.fstat(f.fileno())
            key = (st1.st_dev, st1.st_ino, st1.st_mtime_ns, st1.st_size)
            with _ledger_lock:
                if _ledger_cache['key'] == key:
                    return list(_ledger_cache['rows'])
            text = f.read()
            st2 = os.fstat(f.fileno())
    except OSError:
        return []
    rows = []
    for l in text.splitlines():
        if not l.strip():
            continue
        try:
            r = json.loads(l)
            if isinstance(r, dict):
                rows.append(r)
        except ValueError:
            continue
    if (st1.st_mtime_ns, st1.st_size) == (st2.st_mtime_ns, st2.st_size):
        with _ledger_lock:
            _ledger_cache['key'] = key
            _ledger_cache['rows'] = rows
    return list(rows)


def stats():
    out = {}
    for r in ledger():
        if r.get('stopped') or r.get('frm') in UNCOUNTED:     # stopped by a person, a test, or a trial of a new model
            continue
        s = out.setdefault((r.get('to'), r.get('kind') or 'chore'), {'n': 0, 'ok': 0, 'seconds': 0.0, 'week': 0.0, 'five': 0.0, 'q': 0, 'tok': 0, 'tn': 0})
        if isinstance(r.get('tokens'), (int, float)):
            s['tok'] += r['tokens']
            s['tn'] += 1
        s['n'] += 1
        s['ok'] += 1 if r.get('ok') else 0
        s['seconds'] += r.get('seconds') or 0
        q0, q1 = r.get('q0'), r.get('q1')
        if q0 and q1 and q1[0] >= q0[0] and q1[1] >= q0[1] - 50:
            s['week'] += q1[0] - q0[0]
            s['five'] += max(0, q1[1] - q0[1])
            s['q'] += 1
    return [{'agent': a, 'kind': k, 'runs': s['n'], 'success': round(s['ok'] / s['n'], 2), 'avg_seconds': round(s['seconds'] / s['n']),
             'avg_week_pct': round(s['week'] / s['q'], 1) if s['q'] else None, 'avg_5h_pct': round(s['five'] / s['q'], 1) if s['q'] else None,
             'avg_tokens': int(s['tok'] / s['tn']) if s['tn'] else None, 'n_5h': s['q']}
            for (a, k), s in sorted(out.items(), key=lambda x: (str(x[0][0]), x[0][1]))]


WINDOW = {'week': 7 * 86400, '5h': 5 * 3600, 'fable_week': 7 * 86400}


def pace(used_pct, resets_at, name, now=None):
    """Pace: share used / share of the window that has passed. 1 = even, more = too fast, less = some of it will be lost at the reset."""
    now = now or time.time()
    if not resets_at or name not in WINDOW:
        return None
    elapsed = 1 - max(0.0, min(1.0, (resets_at - now) / WINDOW[name]))
    if elapsed < 0.05:
        return None
    return round((used_pct / 100) / elapsed, 2)


def _estimates():
    """Estimates of estimate.py (estimates.json, written with each quota reading). Not readable: None, and all goes on without them."""
    try:
        import estimate
        est = estimate.load()
    except Exception:
        return None, {}
    if not isinstance(est, dict) or any(k in est and not isinstance(est[k], dict) for k in ('pools', 'agents', 'costs')):
        return estimate, {}               # broken file: no estimates, but never an error in a choice
    return estimate, est


def _d(x):
    return x if isinstance(x, dict) else {}


def _num(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else 0


def _windows(est, agent):
    """The windows of a vendor in estimates.json; any part of the wrong type counts as empty."""
    est = _d(est)
    pid = _d(est.get('agents')).get(agent)
    return _d(_d(_d(est.get('pools')).get(pid) if isinstance(pid, str) else None).get('windows'))


def _safe_plan(agent, reset, now):
    try:
        return planned_refill(agent, reset, now)
    except Exception:
        return None


FLOOR_MIN = 1.0             # lowest floor in % when policy.json has no floor_min


def _fresh(w, now):
    """A window whose resets_at has passed, but was not read again: count it as 0% used, next reset one window later. Returns a copy marked
    stale_after_reset; other windows come back as they are. For outlook and pick: old percentages must not count against a vendor."""
    r, span = (w or {}).get('resets_at'), WINDOW.get((w or {}).get('name'))
    if not isinstance(r, (int, float)) or r > now or not span:
        return w
    return dict(w, used_pct=0, resets_at=r + span * (int((now - r) // span) + 1), stale_after_reset=True)


_AUTO = object()           # default of plan in keep: look it up; None = no plan


def keep(pol, agent, reset, now, wname='week', est_mod=None, est=None, plan=_AUTO):
    """How much of a window to keep now. Both parts shrink toward the reset: what is kept then would only be lost. f = time to the reset / length
    of the window (0..1). reserve (for the owner's own use) = max(his expected use until the reset, if there is enough evidence, policy reserve
    * f). floor = max(floor_min, policy floor * f). The numbers in policy are those at the start of a window. Returns {reserve, reserve_basis,
    floor, frac, planned}. plan = result of planned_refill, for the week only: the owner will reset by hand at press_when_used_pct, and all of
    it comes back. So nothing has to be kept for him until then: reserve = 0, floor = 100 - that threshold (0 at 100, even below floor_min). A
    full 5-hour window is no reason for a reset, so the plan does not change it. plan not given (_AUTO): looked up here for a week with a
    future reset, so that all callers get the same numbers. None = no plan; a dict is used."""
    if plan is _AUTO:
        plan = _safe_plan(agent, reset, now) if wname == 'week' and isinstance(reset, (int, float)) and reset > now else None
    mode = pol.get('reserve_decay', 'linear')
    hours = {'5h': 5.0}.get(wname, 168.0)
    span = hours * 3600
    f = 1.0 if mode != 'linear' or not reset else max(0.0, min(1.0, (reset - now) / span))
    fmin = float(pol.get('floor_min', FLOOR_MIN))
    if plan and wname == 'week':
        return {'reserve': 0.0, 'reserve_basis': 'planned', 'floor': max(0.0, 100.0 - plan['press_when_used_pct']), 'frac': f, 'planned': True}
    if wname == '5h':
        return {'reserve': 0.0, 'reserve_basis': 'policy', 'floor': max(fmin, pol.get('floor', {}).get('five_hour_left', 15) * f), 'frac': f, 'planned': False}
    cap = pol.get('reserve', {}).get(agent, 0) or 0
    reserve, basis = round(cap * f, 2), 'policy'
    if est_mod and reset and reset > now:
        try:
            reserve, basis = est_mod.week_reserve(agent, cap, reset, now, est, wname=wname, decay=mode)
        except Exception:
            pass
    return {'reserve': reserve, 'reserve_basis': basis, 'floor': max(fmin, pol.get('floor', {}).get('week_left', 10) * f), 'frac': f, 'planned': False}


def floor5(pol, five_hours_left=None, now=None):
    """Floor of a 5-hour window now: five_hour_left of policy * share of the time left, at least floor_min; the policy value when the time is
    unknown. A planned reset by hand concerns the week only. now = the caller's time."""
    if five_hours_left is None:
        return pol.get('floor', {}).get('five_hour_left', 15)
    now = time.time() if now is None else now
    return keep(pol, None, now + five_hours_left * 3600, now, '5h')['floor']


# -- Is the 5-hour window the bottleneck? Quota kept for too long cannot be used in the last hours, because of the 5-hour limit --
FIVE_H_DEFAULT_WEEK_PCT = 15.0      # without evidence: one full 5-hour window is about 15% of a week (low, so it starts early)
BURN_SHARE = 0.8                    # usable is at least 80% of what full speed can still use: go at full speed now


_hist_cache = {'key': None, 'rows': []}


def _quota_history():
    """Readings of 5h / week in quota-history.jsonl. Cached by time and size of the file, because one page of the site asks several times."""
    path = f'{STATE}/quota-history.jsonl'
    try:
        st = os.stat(path)
    except OSError:
        return []
    key = (path, st.st_mtime_ns, st.st_size)
    if _hist_cache['key'] == key:
        return _hist_cache['rows']
    rows = []
    try:
        with open(path) as f:
            for l in f:
                if '"5h"' not in l and '"week"' not in l:
                    continue
                try:
                    r = json.loads(l)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    rows.append(r)
    except OSError:
        return []
    _hist_cache.update(key=key, rows=rows)
    return rows


def _weight(est_mod, model):
    """estimate.model_weight(model); 1.0 when it fails."""
    f = getattr(est_mod, 'model_weight', None)
    try:
        w = float(f(model)) if f else 1.0
    except Exception:
        return 1.0
    return w if w > 0 else 1.0


def five_hour_share(agent, est=None, hist=None):
    """How much of a week one full 5-hour window can use: (%, basis).
    1. 100 * weekly rate / 5-hour rate, if estimate.py trusts both; 2. how both grew in quota-history (20 points of 5h at least); 3. the
    default."""
    wins = _windows(est, agent)
    w5, ww = _d(wins.get('5h')), _d(wins.get('week'))
    # Rates have a unit (basis: split or legacy); only equal ones may be divided. Both missing counts as equal
    r5, rw = _num(w5.get('rate')), _num(ww.get('rate'))
    if w5.get('status') in ('ok', 'shifted') and ww.get('status') in ('ok', 'shifted') and 0 < r5 <= 100 and 0 < rw <= 100 \
            and _num(w5.get('band')) < r5 and _num(ww.get('band')) < rw and w5.get('basis') == ww.get('basis'):
        return round(max(1.0, min(100.0, 100 * ww['rate'] / w5['rate'])), 1), 'estimated'
    rows = _quota_history() if hist is None else hist
    snaps = {}
    for r in rows:
        if r.get('agent') == agent and r.get('window') in ('5h', 'week') and isinstance(r.get('used'), (int, float)):
            snaps.setdefault(r.get('ts'), {})[r['window']] = r
    seq = [snaps[t] for t in sorted(k for k in snaps if k) if len(snaps[t]) == 2]
    d5 = dw = 0.0
    for a, b in zip(seq, seq[1:]):
        same = all(abs((a[w].get('resets_at') or 0) - (b[w].get('resets_at') or 0)) <= 900 and a[w].get('resets_at') for w in ('5h', 'week'))
        x5, xw = b['5h']['used'] - a['5h']['used'], b['week']['used'] - a['week']['used']
        if same and x5 >= 0 and xw >= 0 and b['5h']['used'] < 100:
            d5 += x5
            dw += xw
    if d5 >= 20:
        return round(max(1.0, min(100.0, 100 * dw / d5)), 1), 'observed'
    return FIVE_H_DEFAULT_WEEK_PCT, 'assumed'


def absorb_per_window(agent, pol, est=None, now=None, rows=None, est_mod=None):
    """How much of a week our own jobs can use in one 5-hour window: max_parallel * 5 h * tokens per hour of the last 14 days * weekly rate.
    Fewer than 3 jobs with tokens, or no weekly rate: None (no limit)."""
    now = now or time.time()
    ww = _d(_windows(est, agent).get('week'))
    rate = _num(ww.get('rate'))
    # rate is per 100,000 weighted units (tokens * weight of the model). Only 'legacy' (or no basis) fits here; 'split' means no limit
    if not 0 < rate <= 100 or ww.get('status') not in ('ok', 'shifted') or ww.get('basis') not in (None, 'legacy'):
        return None
    tok = hrs = 0.0
    n = 0
    for r in (ledger() if rows is None else rows):
        t, sec = r.get('tokens'), r.get('seconds') or 0
        if r.get('to') != agent or not isinstance(t, (int, float)) or sec < 60 or r.get('frm') in UNCOUNTED or r.get('stopped') \
                or now - (r.get('ts') or 0) > 14 * 86400:
            continue
        tok += t * _weight(est_mod, r.get('model'))
        hrs += sec / 3600
        n += 1
    if n < 3 or hrs <= 0:
        return None
    par = (pol.get('max_parallel') or {}).get(agent, 1) or 1
    return round(par * 5 * (tok / hrs) * rate / 1e5, 1)


def feasibility(usable, week_reset, five, now, share, absorb=None):
    """How much of a week full speed can still use before its reset: the rest of this 5-hour window + the windows after it * min(what one allows,
    what we can use). five = {'left': %, 'hours': h} or None (not started: the next use opens one). Returns {achievable, loss, burn}."""
    per = min(share, absorb) if absorb else share
    hours = max(0.0, (week_reset - now) / 3600)
    cur, rest = 0.0, hours
    if five and five.get('hours') is not None and five['hours'] > 0:
        h5 = min(hours, five['hours'])
        cur = min(share * max(0.0, five.get('left', 0)) / 100, per * h5 / 5)
        rest = hours - h5
    ach = round(cur + per * rest / 5, 1)
    loss = round(max(0.0, usable - ach), 1)
    return {'achievable': ach, 'loss': loss, 'burn': usable >= 2 and usable >= BURN_SHARE * ach}


def _tpe(ts):
    """'Thu 16:00' in Taipei time."""
    return time.strftime('%a %H:%M', time.gmtime(ts + 8 * 3600))


def _pct(x):
    x = round(x, 1)
    return f'{x:g}' if x < 1 else f'{x:.0f}'


def keep_text(reserve, basis, reset, fixed=None):
    """Text for the site: how much is kept for the owner now. fixed = result of fixed_floor(): a fixed % until a day."""
    if fixed:
        return f'Kept for you now: {_pct(fixed["pct"])}% (fixed until {time.strftime("%a %m-%d %H:%M", time.gmtime(fixed["until"] + 8 * 3600))} Taipei)'
    if basis == 'planned':
        return 'Nothing is kept for you now: your manual reset is waiting and refills everything when you press it'
    if basis == 'predicted':
        return f'Kept for you now: {_pct(reserve)}% (what you usually use before the reset {_tpe(reset)})'
    return f'Kept for you now: {_pct(reserve)}% (shrinks to 0 by the reset {_tpe(reset)})'


def feasible_text(feas):
    """Text for the site: how much is lost even at full speed because of the 5-hour limit, or that full speed is needed now. None if fine."""
    note = f' (assumes one 5-hour window is about {FIVE_H_DEFAULT_WEEK_PCT:.0f}% of the week until there is evidence)' if feas.get('share_basis') == 'assumed' else ''
    if feas.get('loss', 0) >= 0.5:
        return f'At full speed it can still use about {feas["achievable"]:.0f}% of the week before the reset; {feas["loss"]:.0f}% will be lost' + note
    if feas.get('burn'):
        return f'Behind: needs near full speed to use the rest before the reset (about {feas["achievable"]:.0f}% possible at full speed)' + note
    return None


def outlook(now=None, cfg=None):
    """How much quota each vendor will lose if it is not used: by what is left and by the time to the reset, never by one of them alone.
    Week: usable = left - reserve - floor; needed per day = usable / days to the reset; and how much stays unused at the present speed.
    5-hour window: left / hours to the reset = how much per hour could be used and is lost otherwise."""
    now = now or time.time()
    pol = rjson(POLICY) or {}
    est_mod, est = _estimates()
    cfg = rjson(os.path.join(os.path.dirname(POLICY), 'scheduler.json')) if cfg is None else cfg     # same folder as policy: tests use fixtures
    out = []
    for x in (rjson(f'{STATE}/roster.json') or {}).get('agents', []):
        a = x.get('agent')
        q = {w['name']: w for w in ((x.get('quota') or {}).get('windows') or []) if w.get('group', 'main') != 'other'}
        wk, f5 = _fresh(q.get('week') or {}, now), _fresh(q.get('5h') or {}, now)      # reset has passed, not read again: 0%
        if not wk or not x.get('ready') or a == 'local':
            continue
        used, reset = wk.get('used_pct', 0), wk.get('resets_at')
        if not reset or reset <= now:
            continue
        days = (reset - now) / 86400
        # A reset the owner plans to press (claude-resets.json): meanwhile reserve 0, floor = 100 - threshold (keep); what it brings back is usable
        plan = _safe_plan(a, reset, now)
        # Both shrink toward the reset (keep). With enough evidence, reserve = max(his expected use until then, policy * share of time left)
        k = keep(pol, a, reset, now, 'week', est_mod, est, plan=plan)
        reserve, reserve_basis = k['reserve'], k['reserve_basis']
        usable = max(0.0, 100 - used - reserve - k['floor'])
        fixed = fixed_floor(a, now, cfg)
        if fixed:                                                      # fixed reserve: builds stop at 100 - pct, as in gate
            usable = min(usable, max(0.0, 100 - used - fixed['pct']))
        elapsed = 1 - min(1.0, (reset - now) / WINDOW['week'])
        rate = used / elapsed if elapsed > 0.02 else None          # % of a week at the present speed
        unused = None if rate is None or wk.get('stale_after_reset') else max(0.0, round(100 - min(100.0, rate) - reserve, 1))
        at_press = bool(plan) and used >= plan['press_when_used_pct']     # at the threshold: he should press now, use no more
        if plan and not at_press:
            usable += plan['refill']
        r5 = None
        if f5.get('resets_at') and f5['resets_at'] > now:
            r5 = {'left': 100 - f5.get('used_pct', 0), 'hours': round((f5['resets_at'] - now) / 3600, 1)}
        need = round(usable / max(days, 0.25), 1)
        # Is the 5-hour window the bottleneck? If usable comes near (80%) or above what full speed can still use, hurry now (waste); the rest is lost
        feas = {}
        if f5:
            share, share_basis = five_hour_share(a, est)
            feas = feasibility(usable, reset, r5, now, share, absorb_per_window(a, pol, est, now, est_mod=est_mod))
            feas.update(share=share, share_basis=share_basis)
        burn = feas.get('burn', False) and not at_press
        level = 'tight' if at_press else 'waste' if burn else _level(need)
        cap = pol.get('reserve', {}).get(a, 0)
        out.append({'agent': a, 'week_left': 100 - used, 'days_to_reset': round(days, 1), 'hours_to_reset': round(days * 24, 1), 'usable': round(usable, 1),
                    'need_per_day': need, 'unused_at_pace': unused, 'five_hour': r5, 'reserve': round(reserve, 1), 'reserve_basis': reserve_basis,
                    'reserve_cap': cap, 'floor': round(k['floor'], 1), 'resets_at': reset,
                    'keep_text': keep_text(reserve, reserve_basis, reset, fixed) if cap or fixed or reserve_basis == 'predicted' else None,
                    **({'fixed_floor': fixed} if fixed else {}),
                    'feasible_text': feasible_text(feas),
                    'level': level, 'burn': burn, 'feasible': feas, 'fable': _model_week(a, q.get('fable_week'), pol, est_mod, est, now),
                    **({'planned_refill': plan['refill'], 'planned': plan} if plan else {}),
                    **({'at_press_threshold': True} if at_press else {}),
                    **({'stale_after_reset': True} if wk.get('stale_after_reset') or f5.get('stale_after_reset') else {})})
    return sorted(out, key=lambda r: -r['need_per_day'])


# -- Start gate: a card starts only if, in each window, left % - estimate for its grade >= floor --
GATE_SEED = {'floor_5h': 10.0, 'floor_5h_ramp_min': 30, 'floor_week': 15.0,
             'est_5h': {'simple': 2.0, 'dev': 6.0, 'heavy': 15.0, 'long': 30.0}, 'min_samples': 5, 'quantile': 0.8}
UNMETERED_VENDORS = ('local', 'aistudio')      # have no quota window; for all others, no reading = no start
GATE_STALE_S = 1800                # older readings do not count (default; per vendor and window: gate.fresh_s in scheduler.json)
READ_LEAD_S = 600                  # the usage timer (every 10 minutes) reads again this long before the gate calls it too old
STALE_MARK = 'quota reading is older than'     # the scheduler looks for this text and reads again first


def fresh_s(vendor, window, cfg=None):
    """Oldest reading the gate accepts, in seconds: gate.fresh_s in scheduler.json = {"default": 1800, "<vendor>": {"<window>": s}}. The gate and
    the usage timer (due_s, dispatch who --due) both ask here. If they differed, a reading could stay too old and block every start."""
    f = _d(_d(_d(cfg if cfg is not None else rjson(f'{HERE}/scheduler.json')).get('gate')).get('fresh_s'))
    v = _d(f.get(vendor)).get(window)
    return float(v if _num(v) > 0 else f['default'] if _num(f.get('default')) > 0 else GATE_STALE_S)


def due_s(vendor, quota, now=None, cfg=None):
    """For the usage timer: (age in seconds at which this vendor must be read again, time of its oldest reading). The age is the smallest
    fresh_s - READ_LEAD_S over the windows the gate looks at. (None, None) when it has no such window."""
    q = _d(quota)
    ws = [w for w in q.get('windows') or [] if isinstance(w, dict) and w.get('name') in ('5h', 'week') and w.get('group', 'main') != 'other']
    if not ws:
        return None, None
    seen = [w.get('checked_at') if _num(w.get('checked_at')) else q.get('checked_at') for w in ws]
    return (min(fresh_s(vendor, w['name'], cfg) for w in ws) - READ_LEAD_S,
            min((_num(t) for t in seen), default=0))


def _gate_cfg(cfg=None):
    """The section gate of scheduler.json over the defaults; a value of the wrong type is ignored."""
    if cfg is None:
        cfg = rjson(f'{HERE}/scheduler.json')
    g = _d(_d(cfg).get('gate'))
    out = dict(GATE_SEED, _cfg=cfg)
    for k, v in GATE_SEED.items():
        if k == 'est_5h':
            out[k] = {**v, **{a: float(b) for a, b in _d(g.get(k)).items() if _num(b) > 0}}
        elif _num(g.get(k)) > 0:
            out[k] = g[k]
    return out


def _until_ts(v):
    """The field until: epoch seconds, or an ISO time with a zone (2030-01-01T00:00+00:00). Not readable: None."""
    if _num(v) > 0:
        return float(v)
    try:
        d = datetime.datetime.fromisoformat(str(v))
        return d.timestamp() if d.tzinfo else None
    except (TypeError, ValueError):
        return None


def fixed_floor(vendor, now=None, cfg=None):
    """gate.fixed_floor_week in scheduler.json = {"<vendor>": {"pct": 20, "until": "2030-01-01T00:00+00:00"}}:
    until then the weekly floor of the vendor is at least pct and does not shrink. After that the entry has no effect.
    Returns {'pct', 'until' (epoch)} or None."""
    now = now or time.time()
    if cfg is None:
        cfg = rjson(f'{HERE}/scheduler.json')
    e = _d(_d(_d(_d(cfg).get('gate')).get('fixed_floor_week')).get(vendor))
    pct, until = e.get('pct'), _until_ts(e.get('until'))
    if not (_num(pct) > 0) or until is None or now >= until:
        return None
    return {'pct': min(100.0, float(pct)), 'until': until}


def _quest_events(path=None):
    rows = []
    try:
        with open(path or f'{STATE}/quest-events.jsonl', encoding='utf-8') as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get('field') == 'ledger':
                    rows.append(r)
    except OSError:
        pass
    return rows


def _quest_grades(path=None):
    d = rjson(path or os.path.join(os.path.dirname(HERE), 'backlog', 'tasks.json'))
    tasks = d.get('tasks') if isinstance(d, dict) else d
    return {t['id']: t.get('grade') for t in tasks or [] if isinstance(t, dict) and t.get('id')}


def gate_samples(vendor, window, grade, events, grades):
    """What cards of this grade really used of this window: clean rows of the ledger (dirty = False, with quota_delta_pct[vendor][window]) of
    merged cards, in % of the window. The grade comes from the work list; an unknown card does not count. One value per card, the last one."""
    got = {}
    for e in events:
        led = _d(e.get('ledger'))
        v = _d(_d(led.get('quota_delta_pct')).get(vendor)).get(window)
        if led.get('dirty') is False and _d(grades).get(e.get('id')) == grade and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
            got[e.get('id')] = float(v)
        else:
            got.pop(e.get('id'), None)
    return list(got.values())


def _p80(xs, q):
    xs = sorted(xs)
    return xs[max(0, min(len(xs) - 1, int(-(-q * len(xs) // 1)) - 1))]


def gate(vendor, window, grade, now=None, cfg=None, roster=None, events=None, grades=None, pol=None):
    """The start gate: {ok, vendor, window, grade, reason, left, est, floor, short, est_basis, samples}. Never raises. No reading: ok = False,
    with a reason. left = 100 - used_pct (0% used when the reset has passed, see _fresh); a reading older than fresh_s counts as none. floor:
    5h = 10%, falling to 0 in the last 30 minutes; week = 15% * share of the time left. With a planned reset by hand: the floor of keep(). est,
    in % of a 5-hour window: simple 2, dev 6, heavy 15, long 30; with min_samples clean values for this grade, vendor and window, their 80%
    quantile. Week without values: the 5-hour estimate * five_hour_share. No such window (free or local): nothing to protect, ok = True. The
    window of one model (such as fable_week) works as a week, but its reading changes only when that model is used. If it is 6 hours older than
    the others, the last reading decides: over the limit and not reset yet = no, else yes. The result also has model and resets_at."""
    r = {'ok': False, 'vendor': vendor, 'window': window, 'grade': grade, 'reason': '', 'left': None, 'est': None, 'floor': None, 'short': None,
         'est_basis': None, 'samples': 0}
    try:
        now = now or time.time()
        if window not in ('5h', 'week'):
            if roster is None:
                roster = rjson(f'{STATE}/roster.json')
            x = next((a for a in _d(roster).get('agents', []) if isinstance(a, dict) and a.get('agent') == vendor), None)
            w0 = next((w for w in _d(_d(x).get('quota')).get('windows') or [] if isinstance(w, dict) and w.get('name') == window and w.get('model')), None)
            if w0 is None:
                return dict(r, ok=True, reason=f'{window} is not gated')
            return _model_gate(r, vendor, window, w0, _d(x.get('quota')), _d(roster), grade, now, cfg, events, grades, pol)
        g = _gate_cfg(cfg)
        if roster is None:
            roster = rjson(f'{STATE}/roster.json')
        x = next((a for a in _d(roster).get('agents', []) if isinstance(a, dict) and a.get('agent') == vendor), None)
        if x is None:
            return dict(r, reason=f'{vendor} is not in the roster (quota unreadable)')
        # Paused, over the usage limit or not verified: a start would be refused at once. No field = not known
        if x.get('ready') is False and not ready_now(x, now):
            return dict(r, reason=f'{vendor} is not dispatchable now: {x.get("why_not") or "not ready"}')
        q = _d(x.get('quota'))
        allw = [w for w in (q.get('windows') or []) if isinstance(w, dict) and w.get('group', 'main') != 'other']
        wins = [w for w in allw if w.get('name') == window]
        if not wins:
            if not allw and vendor not in UNMETERED_VENDORS:
                return dict(r, reason=f'{vendor} has a subscription quota but none is readable (visible={q.get("visible")}), treated as unreadable')
            return dict(r, ok=True, reason=f'{vendor} has no {window} window to protect')
        if q.get('visible') is False:
            return dict(r, reason=f'{vendor} quota is not visible (treated as unreadable)')
        w0 = wins[0]
        seen = w0.get('checked_at') if _num(w0.get('checked_at')) else q.get('checked_at')     # the time of this window's own reading, if it has one
        limit = fresh_s(vendor, window, cfg)
        if not _num(seen) or now - seen > limit:
            return dict(r, reason=f'{vendor} {window} {STALE_MARK} {int(limit) // 60} min (treated as unreadable)')
        w = _fresh(w0, now)
        used, reset = w.get('used_pct'), w.get('resets_at')
        reset = now + WINDOW.get(window, 0) if used == 0 and not _num(reset) and window in WINDOW else reset    # 0 used, no reset time = not started
        if not isinstance(used, (int, float)) or not _num(reset) or reset <= now:
            return dict(r, reason=f'{vendor} {window} quota reading is incomplete (treated as unreadable)')
        return _gate_calc(r, vendor, window, window, used, reset, grade, now, g, events, grades, pol)
    except Exception as e:
        return dict(r, ok=False, reason=f'gate error for {vendor} {window}: {type(e).__name__}: {e}')


MODEL_STALE_S = 6 * 3600           # an older model window: judge by its last reading, do not call the model for a new one


def model_window(entry, model):
    """The window of this model (a substring match, as in choose_model), or None."""
    m = str(model or '').lower()
    return next((w for w in _d(_d(entry).get('quota')).get('windows') or []
                 if m and isinstance(w, dict) and w.get('model') and str(w['model']).lower() in m), None) if m else None


def _model_gate(r, vendor, window, w0, q, roster, grade, now, cfg, events, grades, pol):
    """The gate for the window of a model (see gate). No resets_at, or passed: yes; the call itself brings a new reading."""
    used, reset = w0.get('used_pct'), w0.get('resets_at')
    r = dict(r, model=w0.get('model'), resets_at=reset)
    if not isinstance(used, (int, float)) or not _num(reset) or reset <= now:
        return dict(r, ok=True, reason=f'{vendor} {window}: reset has passed or no reading; usable until a call refreshes it')
    peers = [w.get('checked_at') for w in q.get('windows') or [] if isinstance(w, dict) and not w.get('model') and _num(w.get('checked_at'))]
    ref = max(peers) if peers else next((t for t in (q.get('checked_at'), roster.get('checked_at')) if _num(t)), None)
    seen = w0.get('checked_at')
    if not _num(seen) or (_num(ref) and ref - seen > MODEL_STALE_S):
        thr = 100.0 - keep(_d(pol if pol is not None else rjson(POLICY)), vendor, reset, now, window, plan=None)['floor']
        ok = used < thr
        return dict(r, ok=ok, left=round(100.0 - used, 2), reason=f'{vendor} {window}: last reading {used:g}% (over {MODEL_STALE_S // 3600} h old) '
                    + (f'< block threshold {thr:.0f}%' if ok else f'>= block threshold {thr:.0f}%, resets {_tpe(reset)} Taipei'))
    return _gate_calc(r, vendor, window, 'week', used, reset, grade, now, _gate_cfg(cfg), events, grades, pol)


def _gate_calc(r, vendor, window, kind, used, reset, grade, now, g, events, grades, pol):
    """The sums of gate. kind = 5h or week (a model window counts as a week); a planned reset applies to the real week only."""
    try:
        left = round(100.0 - used, 2)
        if kind == '5h':
            floor = g['floor_5h'] * max(0.0, min(1.0, (reset - now) / (g['floor_5h_ramp_min'] * 60)))
        else:
            floor = g['floor_week'] * max(0.0, min(1.0, (reset - now) / WINDOW['week']))
            k = keep(_d(pol if pol is not None else rjson(POLICY)), vendor, reset, now, 'week') if window == 'week' else {}
            if k.get('planned'):
                floor = k['floor']
            fixed = fixed_floor(vendor, now, g.get('_cfg')) if window == 'week' else None
            if fixed and fixed['pct'] > floor:
                floor, r['fixed_until'] = fixed['pct'], fixed['until']
        seeds = g['est_5h']
        base = seeds.get(grade, seeds['dev'])
        basis = 'seed' if grade in seeds else f'seed {grade or "unknown"}->dev'
        samples = gate_samples(vendor, window, grade, _quest_events() if events is None else events, _quest_grades() if grades is None else grades)
        if len(samples) >= int(g['min_samples']):
            est, basis = _p80(samples, float(g['quantile'])), f'p80 of {len(samples)} clean samples'
        elif kind == 'week':
            est_mod, est_all = _estimates()
            share, _ = five_hour_share(vendor, est_all)
            est, basis = base * share / 100.0, f'{basis} x 5h-share {share}%'
        else:
            est = base
        raw = floor + est - left                # compare unrounded: 24.998 is not 25
        short = round(raw, 2)
        r.update(left=left, est=round(est, 2), floor=round(floor, 2), short=max(0.0, short), est_basis=basis, samples=len(samples), ok=raw <= 1e-9)
        d = 2 if r['ok'] or short > 0 else 3    # short by less than 0.01: one more digit, to show why
        r['reason'] = (f'{vendor} {window}: left {left:g}% - est {est:.{d}f}% ({grade}, {basis}) = {left - est:.{d}f}% '
                       + (f'>= floor {floor:.2f}%' if r['ok'] else f'< floor {floor:.2f}%, short by {max(raw, 0.001):.{d}f} pts'))
        return r
    except Exception as e:
        return dict(r, ok=False, reason=f'gate error for {vendor} {window}: {type(e).__name__}: {e}')


# Which window a reset by hand fills again: 'full' = the week of all models. One for Fable fills fable_week and does not count here
PLANNED_WINDOW ={'full': ('claude', 'week')}


def planned_refill(agent, reset, now, path=None):
    """How many % a manual reset gives back that the owner plans to press, in the time when it is of use; not used and not expired.
    In claude-resets.json a reset may have planned: {"press_when_used_pct": 90, "not_before": "2030-01-01T00:00+00:00"}.
    That time runs from not_before to the expiry or the next natural reset after the press, whichever is earlier.
    Once not_before has passed, the press falls in this week, so the next natural reset is resets_at of this week.
    Amount = % used at the press = press_when_used_pct. Outside that time, used, expired or without planned: None.
    After it is marked as used it no longer counts here: the readings after the press already contain it."""
    try:
        import resets
        rows = resets.load(path or f'{STATE}/claude-resets.json')
    except Exception:
        return None
    for r in rows:
        if PLANNED_WINDOW.get(r.get('kind'), (None,))[0] != agent:
            continue
        p = r.get('planned')
        if r.get('used') or not isinstance(p, dict):
            continue
        exp = r.get('expires_ts')
        nb = resets.parse_ts(p.get('not_before')) if p.get('not_before') else 0
        pct = p.get('press_when_used_pct')
        if not exp or exp <= now or nb is None or now < nb or not isinstance(pct, (int, float)) or not (0 < pct <= 100):
            continue
        until = min(exp, reset) if reset and reset > now else exp
        if until <= now:
            continue
        return {'kind': r['kind'], 'refill': float(pct), 'press_when_used_pct': pct, 'not_before': nb or None, 'until': until, 'expires': exp}
    return None


def _level(need):
    return 'waste' if need >= 10 else 'use' if need >= 4 else 'tight'


def _model_week(agent, fw, pol, est_mod, est, now):
    """The weekly quota of one model (Claude's Fable, window fable_week), with the same sums as for a week.
    No reading: None, and choose_model does not avoid the model for that. If its reset has passed: 0% used, next reset 168 h later (_fresh)."""
    if not fw or not fw.get('resets_at'):
        return None
    fw = _fresh(dict(fw, name='fable_week'), now)
    if fw['resets_at'] <= now:
        return None
    used = fw.get('used_pct', 0)
    days = (fw['resets_at'] - now) / 86400
    k = keep(pol, agent, fw['resets_at'], now, 'fable_week', est_mod, est)
    usable = max(0.0, 100 - used - k['reserve'] - k['floor'])
    need = round(usable / max(days, 0.25), 1)
    return {'model': fw.get('model') or 'fable', 'left': 100 - used, 'hours_to_reset': round(days * 24, 1), 'days_to_reset': round(days, 1),
            'usable': round(usable, 1), 'need_per_day': need, 'level': _level(need), 'checked_at': fw.get('checked_at')}


def rates():
    """How much 5-hour and weekly quota 100,000 tokens cost for each vendor, from ledger rows that have tokens and a reading before and after.
    Readings come late and jump at a reset, so only plausible rows count, and at least 3 are needed."""
    acc = {}
    for r in ledger():
        q0, q1, tk = r.get('q0'), r.get('q1'), r.get('tokens')
        if not (q0 and q1 and isinstance(tk, (int, float)) and tk > 2000) or r.get('frm') in UNCOUNTED or r.get('stopped'):
            continue
        d5, dw = q1[1] - q0[1], q1[0] - q0[0]
        if d5 < 0 or dw < 0 or d5 > 60:
            continue
        a = acc.setdefault(r.get('to'), [0, 0.0, 0.0, 0])
        a[0] += tk; a[1] += d5; a[2] += dw; a[3] += 1
    return {k: {'five_hour_per_100k': round(v[1] / v[0] * 1e5, 1), 'week_per_100k': round(v[2] / v[0] * 1e5, 2), 'samples': v[3]}
            for k, v in acc.items() if v[3] >= 3 and v[0] > 0}


def tripped(agent, now=None):
    """Breaker: three failures in a row within an hour, so give this vendor nothing for now. Ends after 30 minutes."""
    now = now or time.time()
    recent = [r for r in ledger() if r.get('to') == agent and now - (r.get('ts') or 0) < 3600 and not r.get('stopped') and r.get('frm') not in UNCOUNTED][-3:]
    return len(recent) == 3 and not any(r.get('ok') for r in recent) and now - recent[-1].get('ts', 0) < 1800


def model_label(m):
    """claude-fable-5-2 → Fable 5.2、opus → Opus、gemini-4-carbon-high → Carbon high。"""
    parts = [p for p in (m or '').split('-') if p]
    if parts and parts[0] in ('claude', 'gemini'):
        parts = parts[1:]
        if parts and parts[0].isdigit() and len(parts) > 1 and not parts[1].isdigit():
            parts = parts[1:]                       # gemini-4-carbon → carbon
    words, nums = [], []
    for p in parts:
        if p.isdigit():
            nums.append(p)
            continue
        if nums:
            words.append('.'.join(nums)); nums = []
        words.append(p)
    if nums:
        words.append('.'.join(nums))
    return ' '.join(words).capitalize() if words else (m or '')


def _span(hours):
    return f'{hours / 24:.1f} days' if hours >= 48 else f'{round(hours)} h' if hours >= 1 else f'{max(1, round(hours * 60))} min'


def _explore_turn(agent, rate, pol, rows=None):
    """At level 'use', one simple job in 1/rate tries the next cheaper model (at most 10%). Counted, not random: preview and real choice agree."""
    rate = max(0.0, min(0.1, float(rate or 0)))
    if rate <= 0:
        return False
    period = int(-(-1 // rate))                  # ceil(1 / rate)
    diff = pol.get('difficulty') or {}
    n = sum(1 for r in (ledger() if rows is None else rows) if r.get('to') == agent and r.get('frm') not in UNCOUNTED and diff.get(r.get('kind') or 'chore', 'hard') == 'easy')
    return n % period == period - 1


def model_tiers(pol):
    """Models of each vendor, strongest first: by role from the catalogue (model_catalogue.role_tiers, list in <STATE>/model-roster.json).
    model_tiers in policy.json only when that list is missing or broken."""
    try:
        import model_catalogue
        return model_catalogue.role_tiers(pol)
    except Exception:
        return {a: t for a, t in (pol.get('model_tiers') or {}).items() if isinstance(t, list)}


MATRIX_OFF = f'{STATE}/model-matrix.off'


def matrix_model(agent, grade):
    """The matrix cell -> (model, effort, 'matrix:<layer>'). None without a grade, with model-matrix.off, or when empty or unreadable."""
    if not grade or os.path.exists(MATRIX_OFF):
        return None
    try:
        import model_matrix
        mx = model_matrix.matrix()
    except Exception:
        return None
    return _matrix_cell(mx, agent, grade)


def _matrix_cell(mx, agent, grade):
    """The same for a matrix mx that is already loaded."""
    try:
        c = mx.get(grade, {}).get(agent) or {}
    except Exception:
        return None
    return (c['resolved_model'], c.get('effort'), f'matrix:{c.get("layer")}') if c.get('value') is not None and c.get('resolved_model') else None


def choose_model(pol, agent, kind, five_left=None, now=None, level_row=None, grade=None):
    """With a grade, the model matrix comes first (matrix_model; source = matrix:<layer>, and effort). Else as in _choose_model."""
    m = matrix_model(agent, grade)
    if m:
        return _matrix_choice(m, agent, grade)
    return _choose_model(pol, agent, kind, five_left, now, level_row)


def _matrix_choice(m, agent, grade):
    return m[0], f'{model_label(m[0])} from the model matrix ({grade} × {agent}, {m[2][7:]} layer)', {'source': m[2], 'effort': m[1]}


def _model_inputs(pol, agents, kind, grade, ol, now):
    """Read all that the choice of a model needs, once per vendor, so that _pick and _choose_model read no file, ledger or clock."""
    tiers_all, mx, adj_all, led = model_tiers(pol), None, [], []
    if grade and not os.path.exists(MATRIX_OFF):
        try:
            import model_matrix
            mx = model_matrix.matrix()
        except Exception:
            mx = None
    try:
        import tune
        adj_all = tune.load(now)
    except Exception:
        adj_all = []
    rate = (pol.get('model_choice') or {}).get('explore_rate', 0)
    try:
        if max(0.0, min(0.1, float(rate or 0))) > 0:
            led = ledger()
    except (TypeError, ValueError):
        rate = 0
    out = {}
    for a in agents:
        tiers = tiers_all.get(a)
        try:
            adj = [x for x in adj_all if x.get('agent') == a and x.get('kind') == kind]
        except Exception:
            adj = []
        out[a] = {'table': None if tiers else _models_table(pol, a), 'cell': _matrix_cell(mx, a, grade) if mx is not None else None, 'tiers': tiers, 'row': ol.get(a), 'adj': adj,
                  'explore': bool(tiers) and _explore_turn(a, rate, pol, led)}
    return out


def _models_table(pol, agent):
    """The old table models of a vendor without model_tiers; a model that is gone is replaced (model_matrix.usable)."""
    import model_matrix
    return {k: model_matrix.usable(agent, m)[1] if isinstance(m, str) else m for k, m in ((pol.get('models') or {}).get(agent) or {}).items()}


def _choose_model(pol, agent, kind, five_left=None, now=None, level_row=None, pre=None):
    """Choose a model by difficulty and quota: (model, reason, details).
    Week (level of outlook()): waste = always the strongest; use = strongest for hard jobs, second for simple ones; tight = second, cheapest.
    5-hour window: one step down if it would end before its reset, or less than floor + margin is left; not if it resets within an hour, half
    left.
    Then the corrections of tune.py, and now and then a cheaper model for a simple job. A vendor without model_tiers uses the old table models.
    pre = what _model_inputs has read (tiers, adj, explore, row): with it nothing else is read, and now comes from the caller."""
    if pre is None:
        now = now or time.time()
    else:
        level_row = pre['row']
    tiers = model_tiers(pol).get(agent) if pre is None else pre['tiers']
    if not tiers:
        m = _models_table(pol, agent) if pre is None else pre['table']
        low = five_left is not None and five_left < pol.get('low_quota_five_hour_left', 40) and m.get('low_quota')
        return (m.get('low_quota') if low else m.get(kind) or m.get('default')), None, {'source': 'models'}
    c = pol.get('model_choice') or {}
    hard = (pol.get('difficulty') or {}).get(kind, 'hard') != 'easy'
    if level_row is None and pre is None:
        level_row = next((r for r in outlook(now) if r['agent'] == agent), None)
    level = (level_row or {}).get('level', 'use')
    last = len(tiers) - 1
    at = lambda lv: min(last, {'waste': 0, 'use': 0 if hard else 1, 'tight': 1 if hard else last}.get(lv, 0 if hard else 1))
    idx = at(level)
    name = agent.capitalize() if agent != 'agclaude' else 'Claude via Antigravity'
    lr = level_row or {}
    if level == 'waste':
        clause = f"{name}'s week resets in {_span(lr.get('hours_to_reset') or lr.get('days_to_reset', 0) * 24)} with {lr.get('week_left')}% left"
    elif level == 'tight':
        clause = f"{name}'s week is tight ({lr.get('need_per_day')}% a day to spare)"
    else:
        clause = f"{name}'s week is on pace" + (f" ({lr['need_per_day']}% a day to spare)" if lr.get('need_per_day') is not None else '')
    clause += ' and this is ' + ('a hard task' if hard else 'an easy task')
    steps = []
    f5 = lr.get('five_hour')
    if f5 and f5.get('left') is not None:
        left, hours = f5['left'], f5['hours']
        used, elapsed = 100 - left, max(0.0, 5 - hours)
        burn = used / elapsed * hours if elapsed >= 0.25 else 0          # what the present speed will use before the reset
        low = left < floor5(pol, hours, now) + c.get('five_hour_margin', 10)
        if hours <= c.get('resets_soon_hours', 1) and left >= c.get('resets_soon_left', 50):
            steps.append(f'the 5-hour window resets in {_span(hours)} with {left}% left, so no step-down')
        elif (low or burn >= left) and idx < last:
            idx += 1
            steps.append(f'one tier down because the 5-hour window has {left}% left for {_span(hours)}')
    elif five_left is not None and five_left < floor5(pol, None) + c.get('five_hour_margin', 10) and idx < last:
        idx += 1
        steps.append(f'one tier down because the 5-hour window has {five_left}% left')
    if pre is not None:
        adj = pre['adj']
    else:
        try:
            import tune
            adj = [a for a in tune.load(now) if a.get('agent') == agent and a.get('kind') == kind]
        except Exception:
            adj = []
    weak = {a['from']: a for a in adj if a.get('rule') == 'weak'}
    tuned = None
    if level != 'waste':
        ch = next((a for a in adj if a.get('rule') == 'cheaper' and a.get('from') == tiers[idx]), None)
        if ch and ch['to'] in tiers and ch['to'] not in weak:
            idx, tuned = tiers.index(ch['to']), ch
    for _ in range(len(tiers)):
        if tiers[idx] in weak and idx > 0:
            tuned = weak[tiers[idx]]
            idx -= 1
        else:
            break
    if tuned:
        steps.append(f'tuned: {tuned["reason"]}')
    # Fable has a weekly quota of its own (fable_week): use it only if both that and the common week allow this level, else the next model (opus)
    fr, fable_limited = lr.get('fable'), False
    if fr and 'fable' in tiers[idx].lower() and idx < last and at(fr['level']) > tiers.index(tiers[idx]):
        while idx < last and 'fable' in tiers[idx].lower():
            idx += 1
        fable_limited = True
        steps.append(f"one tier down because Fable's own weekly allowance is " + ('tight' if fr['level'] == 'tight' else 'only on pace')
                     + f" ({fr['left']}% left for {_span(fr['hours_to_reset'])}, {fr['need_per_day']}% a day to spare)")
    explored = False
    if level == 'use' and not hard and not tuned and idx < last and tiers[idx + 1] not in weak and (pre['explore'] if pre is not None else _explore_turn(agent, c.get('explore_rate', 0), pol)):
        idx += 1
        explored = True
        steps.append(f'trying it to collect evidence (1 in {int(-(-1 // max(0.01, min(0.1, c.get("explore_rate") or 0.1))))} easy jobs)')
    model = tiers[idx]
    why = f'{model_label(model)} because {clause}' + ('; ' + '; '.join(steps) if steps else '')
    return model, why, {'source': 'model_tiers', 'level': level, 'hard': hard, 'tier': idx, 'tuned': tuned and tuned.get('rule'), 'explored': explored,
                        'fable_level': (fr or {}).get('level'), 'fable_limited': fable_limited}


PUBLIC_KINDS = ('research', 'chore', 'chat')      # read-only kinds: marked public, they try the free AI Studio first
PUBLIC_REASON = "Free pool: task is marked public, so Google AI Studio's free tier is used first (paid quota saved)"


def _avg5(rec):
    """avg_5h_pct of the old averages is an estimate too: fewer than 3 samples, or not within 0-100, and it does not count."""
    v = (rec or {}).get('avg_5h_pct')
    n = (rec or {}).get('n_5h')              # rows with a 5-hour value (runs counts all jobs); missing = do not trust it
    return v if rec and isinstance(n, int) and n >= 3 and isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 100 else None


PICKS = 'picks.jsonl'


def _log_pick(kind, chosen, top, skipped, now):
    """Log each choice {ts, kind, chosen, top_need, skipped}: shows a vendor with much quota that is never chosen. 2000 lines, then cut to 1000."""
    try:
        path = f'{STATE}/{PICKS}'
        os.makedirs(STATE, mode=0o700, exist_ok=True)
        with open(os.open(f'{path}.lock', os.O_WRONLY | os.O_CREAT, 0o600), 'w') as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)          # one lock for adding and cutting; cutting reads again
            with open(path, 'a') as f:
                f.write(json.dumps({'ts': int(now), 'kind': kind, 'chosen': chosen, 'top_need': top, 'skipped': skipped}, ensure_ascii=False) + '\n')
            os.chmod(path, 0o600)
            with open(path) as f:
                lines = f.readlines()
            if len(lines) > 2000:
                tmp = f'{path}.{os.getpid()}.tmp'
                with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
                    f.writelines(lines[-1000:])
                os.replace(tmp, path)
    except Exception:
        pass


def pick(kind='chore', env='hub', exclude=(), busy=(), public=False, log=True, grade=None, goal=None):
    """Choose a vendor and log it in picks.jsonl (only for env == 'hub' and log=True; previews and health checks pass log=False). Result: see
    _pick. goal = id of the goal this is for: vendors that may not see its data are skipped as goal_vendor_not_allowed."""
    ctx = {'skipped': {}, 'top': None}
    if goal:
        import goals
        no = goals.blocked_vendors(goal, [a.get('agent') for a in (rjson(f'{STATE}/roster.json') or {}).get('agents', [])])
        exclude, out_of_bounds = (*exclude, *no), {a: 'goal_vendor_not_allowed' for a in no}
    out = _pick(kind, env, exclude, busy, public, ctx, grade)
    ctx['skipped'].update(out_of_bounds if goal else {})
    if out.get('agent'):                     # where the model comes from: matrix:<layer>, model_tiers, models or free_pool
        out['model_source'] = (out.get('model_choice') or {}).get('source')
        out['effort'] = (out.get('model_choice') or {}).get('effort')
    if env == 'hub' and log:
        now = time.time()
        try:
            top = ctx['top'] if ctx['top'] is not None else max(outlook(now), key=lambda r: r.get('need_per_day') or 0, default={}).get('agent')
        except Exception:
            top = None
        _log_pick(kind, out.get('agent'), top, ctx['skipped'], now)
    return out


def _late(fn):
    """Read late: fn runs at the first use, and its value stays. The breaker of a vendor must be read when the loop reaches it: while the others
    were judged, a third failure in a row may have been logged."""
    box = []
    def get():
        if not box:
            box.append(bool(fn()))
        return box[0]
    get.late = True
    return get


def _now_val(v):
    """A value from inputs: call it if it came from _late, else take it as it is."""
    return v() if callable(v) and getattr(v, 'late', False) else v


_NO_POOL = '-'        # looked up, has no quota pool: a true value, so that estimate._win does not read files in choose


def _resolve_pools(est_mod, est, agents):
    """Look up the quota pool of each vendor and put it into est['agents'], in a copy. Without that, estimate._win would read files inside choose,
    which must use its inputs only. Unknown: _NO_POOL, the same as no estimate."""
    if not est_mod:
        return est_mod, est
    have = dict(est.get('agents') or {})
    miss = [a for a in agents if a and not have.get(a)]
    if miss:
        try:
            pm = est_mod.pool_map()
        except Exception:
            pm = {}
        for a in miss:
            try:
                have[a] = est_mod.pool_of(a, 'hub', pm) or _NO_POOL
            except Exception:
                have[a] = _NO_POOL
    return est_mod, dict(est, agents=have)


def _pick_inputs(kind, env, exclude, busy, public, grade=None):
    """Read all that _pick needs, once: settings, roster, sign-ins, ledger, outlook, estimates, time; per vendor breaker (late), verification,
    blind reason, planned reset. The scoring reads only this. Functions are called by their module names, so that tests can patch them."""
    pol, caps = rjson(POLICY), rjson(CAPS)
    providers = rjson(f'{HERE}/../skills/dispatch/providers.json', {})
    roster = (rjson(f'{STATE}/roster.json') or {}).get('agents', [])
    env_ok = None
    if env != 'hub':
        for a in (rjson(os.path.join(paths.STATUS, 'logins.json')) or {}).get('agents', []):
            if a.get('account') == env:
                env_ok = {('gemini' if p['provider'] == 'antigravity' else p['provider']) for p in a.get('providers', []) if p.get('logged_in')}
                if 'gemini' in env_ok:
                    env_ok.add('agclaude')     # the same sign-in as Antigravity
        if not {env, '*'} & set(pol.get('antigravity_envs', ['hub'])):     # '*' = every environment
            env_ok = (env_ok or set()) - {'gemini', 'agclaude'}
    st = {(s['agent'], s['kind']): s for s in stats()}
    now = time.time()
    ol = {r_['agent']: r_ for r_ in outlook(now)}
    top = max(ol.values(), key=lambda r_: r_.get('need_per_day') or 0)['agent'] if ol else None
    est_mod, est = _resolve_pools(*_estimates(), [x.get('agent') for x in roster])
    per = {}
    for x in roster:
        a = x.get('agent')
        q = {q_['name']: q_ for q_ in ((x.get('quota') or {}).get('windows') or []) if q_.get('group', 'gemini') != 'other'}
        ok = verified_ok(a)
        is_blind = (x.get('quota') or {}).get('visible') is False or (a in INVISIBLE_OK and not q)
        wkw = _fresh(q.get('week') or {}, now)
        reset = wkw.get('resets_at')
        per[a] = {'q': q, 'ready': ready_now(x, now), 'pause': None if is_blind else pause_reason(a, now),
                  'tripped': _late(lambda a=a: tripped(a, now)), 'verified_ok': ok, 'verified_why': None if ok else verified_why(a), 'blind': is_blind,
                  'blind_reason': blind_reason(a, kind, now) if is_blind else None, 'week': wkw,
                  'plan': _safe_plan(a, reset, now) if not is_blind and reset and reset > now else None}
    return {'pol': pol, 'caps': caps, 'providers': providers, 'roster': roster, 'env_ok': env_ok, 'stats': st, 'outlook': ol, 'top': top,
            'est_mod': est_mod, 'est': est, 'now': now, 'per': per, 'model_in': _model_inputs(pol, list(per), kind, grade, ol, now)}


def _pick(kind, env, exclude, busy, public, ctx, grade=None):
    """public = the caller says that all content is public (dispatch ask --public). Only then can aistudio be chosen by itself;
    skills/aistudio/aistudio checks the data once more.
    ctx['skipped'] = why each vendor was left out, ctx['top'] = the one with most need per day, for the log. = _pick_inputs, then choose."""
    g = _pick_inputs(kind, env, exclude, busy, public, grade)
    return choose(g, kind, env, exclude, busy, public, grade, g['now'], ctx)


def choose(inputs, kind, env, exclude, busy, public, grade, now, ctx=None):
    """Only the scoring: it uses inputs and its arguments, no file, environment or clock. One exception: the breaker is read when a vendor is
    reached. ctx (optional) receives skipped and top."""
    ctx = ctx if ctx is not None else {'skipped': {}, 'top': None}
    skipped, g = ctx['skipped'], inputs
    pol, caps, providers, roster, env_ok, st, ol = g['pol'], g['caps'], g['providers'], g['roster'], g['env_ok'], g['stats'], g['outlook']
    est_mod, est, per = g['est_mod'], g['est'], g['per']
    k = pol['kinds'].get(kind) or pol['kinds']['chore']
    if public and kind in PUBLIC_KINDS and k.get('mode') == 'read' and env == 'hub' and 'aistudio' not in exclude:
        ai = next((x for x in roster if x.get('agent') == 'aistudio'), None)
        if ai and ai.get('ready') and not _now_val(per['aistudio']['tripped']):        # ready = has a key and is not paused
            return {'agent': 'aistudio', 'model': 'auto', 'model_choice': {'source': 'free_pool'}, 'mode': 'read', 'autonomy': k['autonomy'],
                    'review_by': None, 'kind': kind, 'public': True, 'reason': PUBLIC_REASON + '.', 'scores': []}
    w, rows, notes = pol['weights'], [], []
    kept = {}           # reserve and floor of each vendor, for the reason
    ctx['top'] = g['top']
    blind = []          # quota unknown: only when all others are short
    for x in roster:
        a = x.get('agent')
        card, pa = caps.get(a) or {}, per[a]
        if a in exclude or a == 'local' or x.get('explicit_only') or not pa['ready'] or (env_ok is not None and a not in env_ok):
            continue
        if not pa['verified_ok']:              # verification after the sign-in failed or has not run
            notes.append(f'{a.capitalize()} is not routed: {pa["verified_why"]}')
            skipped[a] = 'not verified'
            continue
        if k['mode'] == 'work' and (
            'work' not in (providers.get(a) or {}).get('run', {})
            or not (card.get('can') or {}).get('edit_files')
        ):
            skipped[a] = 'cannot do work-mode tasks'
            continue
        q = pa['q']
        if pa['blind']:
            why_blind = pa['blind_reason']
            notes.append(f'{a.capitalize()} has no visible quota' + (f' ({why_blind})' if why_blind else ''))
            skipped[a] = 'no visible quota' + (f': {why_blind}' if why_blind else '')
            if a not in busy and not why_blind and not _now_val(pa['tripped']):
                blind.append({'agent': a, 'score': round((card.get('strengths') or {}).get(kind, 0) * w['strength'], 1), 'week_left': None, 'five_hour_left': None,
                              'resets_soon': False, 'strength': (card.get('strengths') or {}).get(kind, 0), 'avg_cost_5h': 0, 'week_pace': None,
                              'five_hour_pace': None, 'track_record': st.get((a, kind)), 'fit': None, 'quota_visible': False})
            continue
        if pa['pause']:                        # a job ran out of quota after the roster was written
            notes.append(f'{a.capitalize()} is paused ({pa["pause"]})')
            skipped[a] = f'paused: {pa["pause"]}'
            continue
        wkw = pa['week']                       # reset passed, not read again: 0%, common for 5 h
        week_left = 100 - wkw.get('used_pct', 0)
        five = _fresh(q['5h'], now) if q.get('5h') is not None else None
        five_left = 100 - five.get('used_pct', 0) if five else None
        remaining = f'{week_left}% of the week'
        if five is not None:
            remaining += f' and {five_left}% of the 5-hour window'
        notes.append(f'{a.capitalize()} has {remaining} left' + (' and is busy with another job' if a in busy else ''))
        if a in busy:
            skipped[a] = 'busy'
            continue
        if _now_val(pa['tripped']):
            notes[-1] += ' (paused: its last 3 jobs failed)'
            skipped[a] = 'paused: last 3 jobs failed'
            continue
        reset = wkw.get('resets_at')
        # Reserve and floor as in outlook (keep, floor5). With a planned reset by hand: weekly reserve 0, floor = 100 - threshold; 5h unchanged
        plan = pa['plan']
        kp = keep(pol, a, reset, now, 'week', est_mod, est, plan=plan) if reset and reset > now else keep(pol, a, None, now, 'week', plan=None)
        r5 = five.get('resets_at') if five else None
        fl5 = floor5(pol, (r5 - now) / 3600 if r5 and r5 > now else None, now)
        usable = week_left - kp['reserve']
        if usable < kp['floor'] or (kp.get('planned') and week_left <= kp['floor']) or (five_left is not None and five_left < fl5):
            notes[-1] += f' (below what is kept: reserve {kp["reserve"]:.0f}% + floor {kp["floor"]:.0f}% of the week'
            if five_left is not None:
                notes[-1] += f', floor {fl5:.0f}% of the 5-hour window'
            notes[-1] += ')'
            skipped[a] = 'below what is kept'
            continue
        kept[a] = kp
        soon = bool(reset and 0 < reset - now < 86400)
        rec = st.get((a, kind))
        avg5 = _avg5(rec)
        if five_left is not None and avg5 is not None and avg5 * 1.5 > five_left:      # not enough of the 5-hour window left for such a job
            notes[-1] += ' (not enough of the 5-hour window for a typical job of this kind)'
            skipped[a] = 'not enough of the 5-hour window for a typical job'
            continue
        fits, fit_why = None, None
        if est_mod and five_left is not None:  # does the upper estimate fit, after the owner's expected use?
            try:
                fits, fit_why = est_mod.fit_check(a, kind, None, five_left, r5, now, est)
            except Exception:
                fits = None
        if fits is False:
            notes[-1] += f' (skipped: {fit_why})'
            skipped[a] = f'estimated cost does not fit: {fit_why}'
            continue
        track = (rec['success'] - 0.8) * w['track_record'] if rec and rec['runs'] >= 3 else 0
        score = usable * w['week_left'] + (five_left or 0) * w['five_hour_left'] + (w['resets_within_24h'] if soon else 0) \
            + (card.get('strengths') or {}).get(kind, 0) * w['strength'] + track
        pc = pace(100 - week_left, reset, 'week', now) if not wkw.get('stale_after_reset') else None     # an assumed 0% after a reset gives no bonus
        if pc is not None:                     # slower than even: a bonus, or it is lost. Faster: a penalty
            score += max(-40, min(40, (1 - pc) * w.get("pacing", 0)))
        pc5 = pace(100 - five_left, r5, '5h', now) if five_left is not None and not five.get('stale_after_reset') else None
        if pc5 is not None:                    # the same for the 5-hour window
            score += max(-30, min(15, (1 - pc5) * w.get('pacing_5h', 0)))
        # What is lost if not used: how much per day is needed, from what is left and the time to the reset
        if reset and reset > now:                         # plan: what a reset brings back must be used before the reset too
            need = (max(0.0, usable - kp['floor']) + (plan['refill'] if plan else 0)) / max((reset - now) / 86400, 0.25)
            score += min(40, need * w.get('need_per_day', 0))
        burn = bool((ol.get(a) or {}).get('burn'))
        if burn:                               # the 5-hour window is the bottleneck: use it now
            score += w.get('resets_within_24h', 25)
        cost = (avg5 or 0) if five_left is not None else 0          # measured: 5-hour quota that such a job costs here
        score -= cost * w.get('cost_5h', 0)
        rows.append({'agent': a, 'score': round(score, 1), 'week_left': week_left, 'five_hour_left': five_left, 'resets_soon': soon,
                     'strength': (card.get('strengths') or {}).get(kind, 0), 'avg_cost_5h': cost, 'week_pace': pc, 'five_hour_pace': pc5, 'track_record': rec, 'fit': fit_why, 'burn': burn})
    levels = {k_: r_['level'] for k_, r_ in ol.items()}
    if blind and (not rows or all(levels.get(r_['agent']) == 'tight' for r_ in rows)):
        # A vendor whose quota we cannot see comes last, only when the others are short: we do not guess
        for b_ in blind:
            b_['score'] = round(min([r_['score'] for r_ in rows] or [0]) - 1 + b_['score'] / 100, 1)
        rows += [b_ for b_ in blind if b_['strength'] > 0 or not rows]
        notes.append('the others are tight, so an agent with no visible quota may be used')
    if not rows:
        return {'agent': None, 'reason': 'No agent has enough quota left right now. ' + '; '.join(notes) + '.', 'scores': []}
    rows.sort(key=lambda r: -r['score'])
    best = rows[0]
    mi = g['model_in'][best['agent']]           # uses only what was read before
    model, model_why, model_info = _matrix_choice(mi['cell'], best['agent'], grade) if mi['cell'] else \
        _choose_model(pol, best['agent'], kind, best['five_hour_left'], now, pre=mi)
    reviewer = None
    if k.get('review_by_other'):
        reviewer = next((r['agent'] for r in rows[1:]), None)
    why = [f'{k["label"]} task'] + ([model_why] if model_why else []) + ['; '.join(notes)]
    cap = pol['reserve'].get(best['agent']) or 0
    kb = kept.get(best['agent'])
    if kb and kb.get('planned'):
        why.append('nothing is held back while your manual reset is waiting')
    elif cap and kb:
        if kb['frac'] < 0.999 and kb['reserve_basis'] != 'predicted':
            why.append(f'reserve {_pct(kb["reserve"])}% this close to the reset')
        else:
            why.append(f'{kb["reserve"]:.0f}% of {best["agent"].capitalize()} is kept back for your own conversations')
    if best['strength'] >= 2:
        why.append(f'{best["agent"].capitalize()} is a first choice for this kind of task')
    if best.get('week_pace') is not None and best['week_pace'] < 0.8:
        why.append(f'{best["agent"].capitalize()} is being used at {best["week_pace"]}x the even weekly rate, so there is quota to spare')
    if best.get('burn'):
        fz = (ol.get(best['agent']) or {}).get('feasible') or {}
        why.append(f'{best["agent"].capitalize()} needs near full speed to use its week before the reset' + (f' (~{fz["loss"]:.0f}% will be lost anyway)' if fz.get('loss') else ''))
    if best['resets_soon']:
        why.append('its weekly quota resets within a day, so it is used first')
    if best.get('fit'):
        why.append(best['fit'])
    if best.get('quota_visible') is False:
        why.append(f'{best["agent"].capitalize()} shows no quota, so it is only used when the others are tight, and stops for the day after a quota-exhausted error')
    return {'agent': best['agent'], 'model': model, 'model_choice': model_info, 'mode': k['mode'], 'autonomy': k['autonomy'], 'review_by': reviewer, 'kind': kind,
            'reason': f'Auto chose {best["agent"].capitalize()}' + (f' ({model})' if model else '') + ': ' + '. '.join(why) + '.', 'scores': rows}


def _readiness():
    dispatch_dir = os.path.abspath(f'{HERE}/../skills/dispatch')
    if dispatch_dir not in sys.path:
        sys.path.insert(0, dispatch_dir)
    import readiness
    return readiness


def verified_ok(agent):
    """readiness.py: codex and grok get jobs only when their check after the sign-in has passed. State not readable: they get none."""
    try:
        return _readiness().routable(agent)
    except Exception:
        return agent not in INVISIBLE_OK


def verified_why(agent):
    try:
        return _readiness().why_not(agent) or 'not verified'
    except Exception:
        return 'verification state unreadable'


# Without any reading, their quota counts as unknown (codex before its first one)
INVISIBLE_OK = ('codex', 'grok')


def _vendors():
    dispatch_dir = os.path.abspath(f'{HERE}/../skills/dispatch')
    if dispatch_dir not in sys.path:
        sys.path.insert(0, dispatch_dir)
    import vendors
    return vendors


def pause_reason(agent, now):
    """Paused in exhausted.json right now, and no newer reading shows room → the reason, else None. The roster may be older than the pause."""
    try:
        vendors = _vendors()
        until = vendors.exhausted_until(agent, now)
        if not until or _reading_clears(vendors, agent, now)():
            return None
    except Exception:
        return None
    return f'stopped after a quota-exhausted error until {time.strftime("%m/%d %H:%M", time.gmtime(until + 8 * 3600))} Taipei'


USAGE_BLOCK = re.compile(r'^\S+ 額度已用 \S+%$')     # why_not of `dispatch who` for a used-up window (also in steps/crew.py)
PAUSE_BLOCK = re.compile(r'^quota exhausted until \d\d/\d\d \d\d:\d\d Taipei$')     # the same for a pause in exhausted.json


def ready_now(x, now):
    """ready of a roster entry, corrected for a reset since then: not ready only because of a used-up window or a pause, a window has reset or the
    pause is over, and now none blocks → True. why_not names these first, so the verification after sign-in is asked again."""
    why = x.get('why_not') or ''
    paused = bool(PAUSE_BLOCK.match(why))
    if x.get('ready') or not (paused or USAGE_BLOCK.match(why)):
        return bool(x.get('ready'))
    try:
        if _vendors().exhausted_until(x.get('agent'), now) and pause_reason(x.get('agent'), now):
            return False
        ws = [w for w in _d(x.get('quota')).get('windows') or [] if w.get('group', 'main') != 'other' and not w.get('model')]
        blocked = _window_blocked(x.get('agent'), now)
        return (paused or any(_fresh(w, now).get('stale_after_reset') for w in ws)) and not any(blocked(w) for w in ws) and bool(verified_ok(x.get('agent')))
    except Exception:
        return False


def blind_reason(agent, kind, now=None):
    """Why a vendor with unknown quota gets no jobs now, or None.
    1. After an "out of quota" error: until its next reset, or midnight UTC+8 when that is unknown (exhausted.json, written by dispatch).
    2. The ledger has such a failure today, in case exhausted.json was not written."""
    now = now or time.time()
    if why := pause_reason(agent, now):
        return why
    try:
        cleared = _reading_clears(_vendors(), agent, now)
    except Exception:
        cleared = lambda since=None: False
    day = lambda t: int((t + 8 * 3600) // 86400)
    errs = [r.get('ts') or 0 for r in ledger() if r.get('to') == agent and r.get('error') == 'quota_exhausted' and day(r.get('ts') or 0) == day(now)]
    if errs and not cleared(max(errs)):
        return 'stopped for today after a quota-exhausted error'
    return None


def _window_blocked(agent, now):
    """w → is this window at its limit now (100 - floor of keep)? A window whose reset has passed is not."""
    pol = rjson(POLICY) or {}

    def blocked(w):
        if _fresh(w, now).get('stale_after_reset'):
            return False
        return (w.get('used_pct') or 0) >= 100 - keep(pol, agent, w.get('resets_at'), now, '5h' if w['name'].startswith('5h') else w['name'])['floor']
    return blocked


def _reading_clears(vendors, agent, now):
    """Reset early? True when the roster has a reading newer than the stop (or since) and every window is below the limit."""
    q = next(((x.get('quota') or {}) for x in (rjson(f'{STATE}/roster.json') or {}).get('agents', []) if x.get('agent') == agent), {})
    blocked = _window_blocked(agent, now)
    return lambda since=None: vendors.reading_clears(agent, q, blocked, now, since=since)


def record(**r):
    r.setdefault('ts', int(time.time()))
    conductor_ledgers.append(LEDGER, r)


USAGE_KEYS = ('input', 'output', 'thinking', 'cache_write', 'cache_read')


def parse_usage(s):
    """--usage as JSON -> a dict of the five known keys with numbers >= 0. None for anything else: the ledger must not fail for this."""
    try:
        d = json.loads(s) if s else None
    except (ValueError, TypeError):
        return None
    if not isinstance(d, dict):
        return None
    out = {k: v for k, v in d.items() if k in USAGE_KEYS and isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < float('inf')}
    return out or None


def main(argv=None):
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('pick'); p.add_argument('--kind', default='chore'); p.add_argument('--env', default='hub'); p.add_argument('--exclude', action='append', default=[], help='可重複,也可用逗號分隔:--exclude a,b')
    p.add_argument('--public', action='store_true', help='任務內容全部是公開資料:只讀的任務先用免費的 AI Studio')
    p.add_argument('--grade', help='難度(simple / dev / heavy …):有給就先問模型矩陣選模型')
    p = sub.add_parser('stats'); p.add_argument('--json', action='store_true')
    p = sub.add_parser('record')
    for a in ('to', 'kind', 'model', 'env', 'mode', 'frm', 'q0', 'q1'):
        p.add_argument('--' + a)
    p.add_argument('--seconds', type=float, default=0); p.add_argument('--ok', type=int, default=1); p.add_argument('--tokens', type=int); p.add_argument('--stopped', action='store_true'); p.add_argument('--prompt-chars', type=int)
    p.add_argument('--error', choices=['unauthorized', 'quota_exhausted', 'rate_limited', 'not_found'])
    p.add_argument('--judged-ok', type=int, choices=[0, 1]); p.add_argument('--judged-conf', type=float)
    p.add_argument('--usage', help='分種類的 token,JSON 物件:鍵 input / output / thinking / cache_write / cache_read,值為非負數字;壞的一律忽略')
    a = ap.parse_args(argv)
    if a.cmd == 'pick':
        exclude = [x.strip() for e in a.exclude for x in e.split(',') if x.strip()]
        print(json.dumps(pick(a.kind, a.env, exclude, public=a.public, grade=a.grade), ensure_ascii=False, indent=1))
    elif a.cmd == 'stats':
        s = stats()
        if a.json:
            return print(json.dumps(s, ensure_ascii=False, indent=1))
        for r in s:
            print(f'{r["agent"]:8} {r["kind"]:9} runs {r["runs"]:3}  success {int(r["success"]*100):3}%  avg {r["avg_seconds"]:4}s  week {r["avg_week_pct"]}%  5h {r["avg_5h_pct"]}%  tokens {r["avg_tokens"]}')
        if not s:
            print('帳本還是空的。')
    else:
        pq = lambda v: [float(x) for x in v.split(',')] if v else None
        usage = parse_usage(a.usage)
        record(to=a.to, kind=a.kind or 'chore', model=a.model, env=a.env or 'hub', mode=a.mode or 'read', frm=a.frm, seconds=a.seconds, ok=bool(a.ok), q0=pq(a.q0), q1=pq(a.q1), tokens=a.tokens, stopped=bool(a.stopped),
               **({'prompt_chars': a.prompt_chars} if a.prompt_chars is not None else {}), **({'error': a.error} if a.error else {}), **({'usage': usage} if usage else {}),
               **({'judged_ok': bool(a.judged_ok), 'judged_conf': a.judged_conf} if a.judged_ok is not None and a.judged_conf is not None else {}))


if __name__ == '__main__':
    main()
