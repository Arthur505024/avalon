#!/usr/bin/env python3
"""Learns what jobs cost in quota, so that dispatch can look ahead instead of reacting when a window is empty.
A quota pool = vendor x account x quota group (claude@3f2a..., antigravity@9c1d..., antigravity_other@9c1d...). The account id is the first 10
digits
of a sha256 over the sign-in account (status/logins.json); the address itself is not stored. A new account or vendor needs no code: quota and
login
in providers.json and an account in logins.json make a new pool.

  estimate.py run      readings of the roster -> quota-history.jsonl, estimate again -> estimates.json (mode 600)
  estimate.py show     a summary for people
  estimate.py due      which quota should be read now (dispatch who --due); 0 = at once, because a window was reset after its last reading
1. Time series: every reading (pool, window, used%, resets_at, ts) is added to quota-history.jsonl (dispatch who calls ingest).
2. Rate: between two readings of one reset period, used% grows by r * (weighted units of our jobs, shared by time) + c * hours + noise.
   Weighted unit = tokens weighted by model and kind (input, output, thinking, cache write, cache read) with UNIT_WEIGHTS, an assumption taken
   from
   API prices. Only new ledger rows (field usage) know the kinds; old ones have only tokens: weight of the model, split=False.
   weights_check in each window compares whether weighted or plain tokens predict better; it is only recorded.
   Fitted by recursive weighted least squares: old data fades. c is use outside the ledger, by the owner himself. r and c are never below 0.
   The old averages (decide.rates) are a weak prior. Result: % per 100,000 tokens, error band, number of samples, implied limit.
3. The owner's use: what is left without our jobs, by hour and weekday / weekend in Taipei time, gives a forecast for the next hours.
4. Change: CUSUM over the errors of one-step predictions, with a threshold that follows the noise. Above it, the plan or limit may have changed:
   'shifted', a wider band, only newer data, a reading every 10 minutes (read_hint) and a note on the site.
5. Cost of a job: median units (p10-p90) by vendor, kind and model * rate = % of the 5-hour window and the week.
   No absurd forecasts: ok / shifted needs enough samples, band < r and r in (0,100], else thin (+ shifted_unconfirmed). r and r+band stay in
   [0,100]; cost() gives nothing above 100 or with a wild upper bound; then only what is left and the reset time count. sanity() lists absurd
   values.
6. Self-tuning: of several half-lives, the one with the smallest recent prediction error; estimates.json says which one and why.
7. Calibration: each forecast is kept in cost-predictions.jsonl. Later readings tell what the job really used; if too few forecasts were right,
   the error band grows and pick() becomes more careful.
`estimate` in policy.json (optional) gives start values and bounds, else DEFAULTS below.
"""
import re
import bisect, datetime, gzip, hashlib, json, math, os, sys, time

import conductor_ledgers
import paths
import plans

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = paths.ROOT
STATE = paths.STATE
HISTORY = f'{STATE}/quota-history.jsonl'
LAST = f'{STATE}/quota-history.last.json'
PREDS = f'{STATE}/cost-predictions.jsonl'
OUT = f'{STATE}/estimates.json'
LEDGER = f'{STATE}/{conductor_ledgers.LEDGER}'
ROSTER = f'{STATE}/roster.json'
LOGINS = f'{ROOT}/status/logins.json'
PROVIDERS = f'{ROOT}/core/skills/dispatch/providers.json'
POLICY = f'{HERE}/policy.json'
TZ = datetime.timezone(datetime.timedelta(hours=8))
WINDOW_H = {'5h': 5.0, 'week': 168.0, 'fable_week': 168.0}
# Windows that count only one model: fable_week is Fable's own weekly quota (its jobs count for the week as well)
WINDOW_MODEL = {'fable_week': 'fable'}


def model_counts(wname, model):
    m = WINDOW_MODEL.get(wname)
    return not m or m in str(model or '').lower()

# Weights of the units: assumptions, to be checked against readings (weights_check records it, but changes nothing).
# kind: relative to input = 1, from the official API prices; thinking counts as output. model: by a part of the name, else 1.0. Only
# Claude models have a price basis, and Fable = Opus is a guess.
# REREAD_AFTER_RESET_S: how long after a reset we ask for a reading at once. If none has come by then, go back to the normal interval
REREAD_AFTER_RESET_S = 7200
PREDS_DAYS = 15             # calibration looks at jobs of the last 14 days; 30 days of forecasts were 6 MB
COVER_MIN = 0.8             # a job is scored only when the usable intervals hold at least this share of its units
UNIT_WEIGHTS = {
    'kind': {'input': 1.0, 'output': 5.0, 'thinking': 5.0, 'cache_write': 1.25, 'cache_read': 0.1},
    'model': {'haiku': 1 / 3, 'sonnet': 1.0, 'opus': 5 / 3, 'fable': 5 / 3},
}
LEGACY_KIND_WEIGHT = 1.0          # for old rows with tokens only, kind unknown

DEFAULTS = {
    'half_life_days': 3, 'half_life_candidates': [1, 3, 7], 'half_life_bounds': [0.5, 14], 'select_days': 3,
    'min_samples': 8, 'min_token_samples': 5, 'min_gap_s': 120, 'max_gap_h': {'5h': 5, 'week': 24},
    'cusum_k': 0.5, 'cusum_false_alarm_days': 30, 'cusum_block_hours': 6, 'cusum_h_bounds': [3.0, 9.0], 'shift_memory_days': 3, 'shift_widen': 2.0,
    'shifted_read_minutes': 10, 'normal_read_minutes': 25,
    'profile_prior_hours': 1, 'profile_min_hours': 24, 'profile_half_life_days': 14,
    'calibration_jobs': 20, 'calibration_target': 0.8, 'calibration_min_jobs': 5, 'calibration_max_inflate': 3.0,
    'history_days': 60, 'history_max_bytes': 2 * 1024 * 1024, 'preds_max_bytes': 1024 * 1024,
}


def rjson(p, d=None):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return d


def wjson(p, obj):
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    tmp = f'{p}.{os.getpid()}.tmp'
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def append(p, rows):
    if not rows:
        return
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    with open(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), 'a') as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, separators=(',', ':')) + '\n')


def read_jsonl(p, opener=open):
    out = []
    try:
        with opener(p) as f:
            for l in f:
                try:
                    r = json.loads(l)
                    if isinstance(r, dict):
                        out.append(r)
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def cfg(pol=None):
    pol = rjson(POLICY, {}) if pol is None else pol
    c = dict(DEFAULTS)
    c.update({k: v for k, v in ((pol or {}).get('estimate') or {}).items() if not k.startswith('_')})
    return c


# -- Quota pools: vendor x account x quota group --
def acct_id(account):
    return hashlib.sha256(account.strip().lower().encode()).hexdigest()[:10] if account else 'unknown'


def pool_map():
    """{(agent, env): {pool, vendor, account, quota}}, without those that have no quota (local, codex)."""
    provs = {k: v for k, v in (rjson(PROVIDERS, {}) or {}).items() if not k.startswith('_') and isinstance(v, dict)}
    envs = {a.get('account'): {p.get('provider'): p for p in a.get('providers', [])} for a in (rjson(LOGINS, {}) or {}).get('agents', [])}
    envs.setdefault('hub', {})
    out = {}
    for env, logins in envs.items():
        for agent, p in provs.items():
            if not p.get('quota'):
                continue
            acc = acct_id((logins.get(p.get('login')) or {}).get('account'))
            out[(agent, env)] = {'pool': f'{p["quota"]}@{acc}', 'vendor': p.get('login') or p['quota'], 'account': acc, 'quota': p['quota']}
    return out


def pool_of(agent, env='hub', pm=None):
    pm = pool_map() if pm is None else pm
    return (pm.get((agent, env or 'hub')) or pm.get((agent, 'hub')) or {}).get('pool')


# -- 1. Readings --
def ingest(roster=None, pm=None, now=None):
    """Add the quota readings of the roster (from dispatch who) to quota-history.jsonl, each reading once. Returns how many were new."""
    roster = rjson(ROSTER, {}) if roster is None else roster
    pm = pool_map() if pm is None else pm
    env = (roster or {}).get('environment') or 'hub'
    last = rjson(LAST, {}) or {}
    rows = []
    for x in (roster or {}).get('agents', []):
        q = x.get('quota') or {}
        pool = pool_of(x.get('agent'), env, pm)
        if not q.get('checked_at') or not pool:
            continue
        for w in q.get('windows') or []:
            name = w.get('name')
            ts = w.get('checked_at') or q.get('checked_at')      # windows may be read at different times (Fable's only when Fable is used)
            if w.get('group') == 'other' or name not in WINDOW_H or not isinstance(w.get('used_pct'), (int, float)):
                continue
            key = f'{pool}|{name}'
            if (last.get(key) or 0) >= ts:
                continue
            last[key] = ts
            rows.append({'ts': int(ts), 'pool': pool, 'window': name, 'used': w['used_pct'], 'resets_at': w.get('resets_at'), 'agent': x.get('agent'), 'env': env})
    if rows:
        append(HISTORY, rows)
        wjson(LAST, last)
    return len(rows)


def rotate(path, max_bytes, keep_days, now=None):
    """A file over max_bytes: move the lines older than keep_days into archive/ (compressed), and replace the file in one step."""
    try:
        if os.path.getsize(path) <= max_bytes:
            return
    except OSError:
        return
    cutoff = (now or time.time()) - keep_days * 86400
    old, keep = [], []
    with open(path) as f:
        for l in f:
            try:
                (keep if json.loads(l).get('ts', 0) >= cutoff else old).append(l)
            except ValueError:
                pass
    if len(keep) > 20000:
        old, keep = old + keep[:-20000], keep[-20000:]
    if not old:                     # nothing to drop: no rewrite, and no empty section in the archive
        return
    os.makedirs(f'{STATE}/archive', mode=0o700, exist_ok=True)
    with gzip.open(f'{STATE}/archive/{os.path.basename(path)}.gz', 'at') as g:
        g.writelines(old)
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        f.writelines(keep)
    os.replace(tmp, path)


# -- 2. Observations --
def _ok(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0


def _num(v):
    return float(v) if _ok(v) and v > 0 else 0.0


def model_weight(model):
    m = str(model or '').lower()
    return next((w for k, w in UNIT_WEIGHTS['model'].items() if k in m), 1.0)


def usage_of(row):
    u = row.get('usage')
    return u if isinstance(u, dict) and any(_ok(u.get(k)) for k in UNIT_WEIGHTS['kind']) else None


def units(row):
    """Weighted units of a job -> (units or None, split). With usage: by kind and model (split=True).
    Old rows have only tokens: tokens * weight of the model * LEGACY_KIND_WEIGHT (split=False). Neither: (None, False)."""
    mw = model_weight(row.get('model'))
    u = usage_of(row)
    if u:
        return sum(w * _num(u.get(k)) for k, w in UNIT_WEIGHTS['kind'].items()) * mw, True
    if _ok(row.get('tokens')):
        return float(row['tokens']) * mw * LEGACY_KIND_WEIGHT, False
    return None, False


# -- Cost in dollars, as if paid by API (prices.json) --
PRICES = f'{HERE}/prices.json'
PRICES_AUTO = f'{STATE}/prices.auto.json'       # from models.dev, daily (prices_refresh.py); goes over prices.json


def prices():
    """prices.json with prices.auto.json on top; without the second when it is missing or broken."""
    tbl, auto = rjson(PRICES, {}) or {}, rjson(PRICES_AUTO, {})
    ms, auto = dict(tbl.get('models') or {}), auto.get('models') if isinstance(auto, dict) else None
    for name, a in (auto if isinstance(auto, dict) else {}).items():
        if isinstance(a, dict) and isinstance(ms.get(name, {}), dict):
            c = a.get('checked') if isinstance(a.get('checked'), str) else ''      # older than 30 days = stale, also when the refresh has stopped
            b = ms.get(name) or {}
            ms[name] = dict(b, **{k: a[k] for k in ('input', 'output', 'cache_read', 'cache_write') if isinstance(a.get(k), (int, float))},
                            verified=b.get('verified') or a.get('verified'), price_stale=a.get('price_stale') is True or
                            bool(re.fullmatch(r'\d{4}-\d{2}-\d{2}', c)) and (datetime.date.today() - datetime.date.fromisoformat(c)).days > 30)
    return {'models': ms, 'aliases': tbl.get('aliases') or {}}


def equiv_usd(row):
    """Dollars for one job at the official API prices -> (dollars or None, reason). thinking costs as output; local and aistudio cost 0.
    No price (unchecked or unknown model, no usage, a kind without a price): (None, 'unverified-price' / 'no-usage'); never a guess.
    Prices not compared with the catalogue for 30 days: 'price_stale' instead of 'ok'."""
    if row.get('to') in ('local', 'aistudio') or str(row.get('model') or '').lower() == 'local':
        return 0.0, 'free'
    tbl = prices()
    name = str(row.get('model') or '').strip().lower()
    models, al = tbl.get('models') or {}, tbl.get('aliases') or {}
    p = models.get(al.get(name, name))
    if not p:                                   # effort at the end of the name: same price as the model
        base = re.sub(r'-(low|medium|high|xhigh|max)$', '', name)
        p = models.get(al.get(base, base))
    if not p or p.get('verified') is None:
        return None, 'unverified-price'
    u = usage_of(row)
    if not u:
        return None, 'no-usage'
    n = {k: _num(u.get(k)) for k in ('input', 'output', 'thinking', 'cache_write', 'cache_read')}
    n['output'] += n.pop('thinking')
    # Long-context prices depend on one request, but we know only the sum of a job: use the normal price, and mark long-unknown (may be too low)
    lg = p.get('long')
    why = 'long-unknown' if lg and n['input'] + n['cache_write'] + n['cache_read'] >= lg['from'] else 'ok'
    total = 0.0
    for k, t in n.items():
        if t > 0:
            if p.get(k) is None:
                return None, 'unverified-price'
            total += t * p[k] / 1e6
    if p.get('price_stale') and why == 'ok':    # long-unknown stays, because the ledger counts it
        why = 'price_stale'
    return round(total, 10), why


def units_legacy(row):
    """Units by the old basis: raw_tokens * weight of the model * LEGACY_KIND_WEIGHT, for old and new rows. None without tokens."""
    t = raw_tokens(row)
    return None if t is None else t * model_weight(row.get('model')) * LEGACY_KIND_WEIGHT


def raw_tokens(row):
    """Plain tokens, without cache reads."""
    u = usage_of(row)
    if u:
        return sum(_num(u.get(k)) for k in UNIT_WEIGHTS['kind'] if k != 'cache_read')
    return float(row['tokens']) if _ok(row.get('tokens')) else None


def jobs(pm=None, since=0):
    """Jobs of the ledger that have tokens, also tests and stopped ones: they use quota too. units = weighted by kind and model (only with
    split=True), units_legacy = the old basis, for all rows. One window is fitted with one basis only, never a mix (see estimate)."""
    pm = pool_map() if pm is None else pm
    out = []
    for r in read_jsonl(LEDGER, conductor_ledgers.read):
        ts = r.get('ts') or 0
        if ts < since or r.get('to') in (None, 'local'):
            continue
        pool = pool_of(r.get('to'), r.get('env'), pm)
        if not pool:
            continue
        sec = max(0.0, float(r.get('seconds') or 0))
        tok = raw_tokens(r)
        u, split = units(r)
        out.append({'pool': pool, 'agent': r.get('to'), 'kind': r.get('kind') or 'chore', 'model': r.get('model') or '', 'start': ts - sec, 'end': ts,
                    'tokens': tok, 'units': u, 'units_legacy': units_legacy(r), 'split': split, 'seconds': sec, 'id': f'{r.get("to")}:{ts}:{sec}'})
    return out


def overlap(a0, a1, b0, b1):
    return max(0.0, min(a1, b1) - max(a0, b0))


def intervals(readings, pool_jobs, c):
    """Neighbouring readings of one reset period -> observations. Not used: a reset between, falling values, bad distance, a job without tokens."""
    rs = sorted(readings, key=lambda r: r['ts'])
    out, pairs, prev = [], [], None
    for r in rs:
        if prev is None:
            prev = r
            continue
        dt = r['ts'] - prev['ts']
        if dt < c['min_gap_s']:
            continue
        ra, rb = prev.get('resets_at'), r.get('resets_at')
        broken = r['used'] < prev['used'] - 0.5 or bool(ra and rb and abs(ra - rb) > 900) or bool(ra and r['ts'] > ra)
        p_used, t0, t1 = prev['used'], prev['ts'], r['ts']
        prev = r
        if broken or dt > c['max_gap_h'].get(r['window'], 24) * 3600 or r['used'] >= 99:     # at the limit we cannot see how much was really used
            continue
        pairs.append((t0, t1, float(r['used'] - p_used), []))
    # The pairs are in order and do not overlap: each job is read once and finds its own pairs by bisection. A job outside every pair is
    # never compared. Jobs stay in the given order, so that the sums are the same to the last digit
    t0s, t1s = [p[0] for p in pairs], [p[1] for p in pairs]
    for j in pool_jobs:
        start, end = j['start'], j['end']
        first = bisect.bisect_right(t1s, start) if end > start else bisect.bisect_left(t1s, end)
        for k in range(first, bisect.bisect_left(t0s, end)):
            pairs[k][3].append((j, start, end))
    for t0, t1, y, near in pairs:
        share, share_l, tok, tok_l, raw, unknown, split = {}, {}, 0.0, 0.0, 0.0, False, True
        for j, start, end in near:
            span = end - start
            ov = overlap(t0, t1, start, end) if span > 0 else 1.0
            if ov <= 0:
                continue
            if j['units_legacy'] is None:
                unknown = unknown or span > 30
                continue
            f_ = ov / span if span > 0 else 1.0
            share[j['id']] = (j['units'] or 0.0) * f_
            share_l[j['id']] = j['units_legacy'] * f_
            tok += (j['units'] or 0.0) * f_
            tok_l += j['units_legacy'] * f_
            raw += (j['tokens'] or 0) * f_
            split = split and j['split']
        if not unknown:      # /100,000: x = weighted (0 unless all jobs are split), xl = old basis, xr = plain tokens (weights_check)
            out.append({'t0': t0, 't1': t1, 'h': (t1 - t0) / 3600, 'x': tok / 1e5 if split else 0.0, 'xl': tok_l / 1e5, 'xr': raw / 1e5,
                        'split': split and tok > 0, 'y': y, 'jobs': share, 'jobs_l': share_l})
    return out



# -- 2b. Recursive weighted least squares (r >= 0, c >= 0) --
def _solve(A, b):
    (a, bb), (_, d) = A
    det = a * d - bb * bb
    if det <= 1e-12:
        return None
    inv = ((d / det, -bb / det), (-bb / det, a / det))
    return (inv[0][0] * b[0] + inv[0][1] * b[1], inv[1][0] * b[0] + inv[1][1] * b[1]), inv


def _constrained(A, b):
    s = _solve(A, b)
    if s is None:
        return None
    (r, c), inv = s
    if r < 0 or c < 0:
        cands = [(0.0, max(0.0, b[1] / A[1][1]) if A[1][1] > 0 else 0.0), (max(0.0, b[0] / A[0][0]) if A[0][0] > 0 else 0.0, 0.0)]
        sse = lambda rc: rc[0] * rc[0] * A[0][0] + 2 * rc[0] * rc[1] * A[0][1] + rc[1] * rc[1] * A[1][1] - 2 * (rc[0] * b[0] + rc[1] * b[1])
        r, c = min(cands, key=sse)
    return (r, c), inv


def fit(obs, hl_days, prior=None, min_samples=4):
    """Add the observations in order of time (old ones fade with half-life hl_days). Before each one, predict it: these errors are honest.
    prior = (r0, sd_r), weak and not fading. Returns the last estimate and every one-step prediction."""
    lam = math.log(2) / (hl_days * 86400)
    A = [[0.0, 0.0], [0.0, 0.0]]
    b = [0.0, 0.0]
    W = W2 = Syy = 0.0
    n = 0
    t_prev = None
    P = [[0.0, 0.0], [0.0, 1 / 100.0]]          # prior for c: mean 0, sd 10 %/h, very weak
    pb = [0.0, 0.0]
    if prior and prior[0] is not None and prior[1]:
        P[0][0] = 1 / prior[1] ** 2
        pb[0] = prior[0] / prior[1] ** 2
    q_var = 1 / 6                               # noise of the difference of two rounded percentages
    steps = []

    def state():
        At = ((A[0][0] + P[0][0] + 1e-9, A[0][1]), (A[0][1], A[1][1] + P[1][1]))
        bt = (b[0] + pb[0], b[1] + pb[1])
        s = _constrained(At, bt)
        if s is None:
            return None
        (r, c), inv = s
        rss = Syy - 2 * (r * b[0] + c * b[1]) + r * r * A[0][0] + 2 * r * c * A[0][1] + c * c * A[1][1]
        neff = W * W / W2 if W2 > 0 else 0
        s2 = max(q_var, rss / W * (neff / max(1.0, neff - 2)) if W > 0 else q_var)
        return r, c, inv, s2, neff

    for o in obs:
        if t_prev is not None:
            f = math.exp(-lam * (o['t1'] - t_prev))
            for i in range(2):
                b[i] *= f
                for j in range(2):
                    A[i][j] *= f
            W *= f; W2 *= f * f; Syy *= f
        t_prev = o['t1']
        if n >= min_samples:
            st = state()
            if st:
                r, c, inv, s2, _ = st
                z_ = (o['x'], o['h'])
                lev = sum(z_[i] * inv[i][j] * z_[j] for i in range(2) for j in range(2))
                pred = r * o['x'] + c * o['h']
                var = s2 * (1 + lev)
                steps.append({'t': o['t1'], 'e': o['y'] - pred, 'z': (o['y'] - pred) / math.sqrt(var), 'pred': pred, 'y': o['y']})
        z_ = (o['x'], o['h'])
        for i in range(2):
            b[i] += z_[i] * o['y']
            for j in range(2):
                A[i][j] += z_[i] * z_[j]
        W += 1; W2 += 1; Syy += o['y'] * o['y']
        n += 1
    st = state() if n else None
    if not st:
        return {'n': n, 'steps': steps}
    r, c, inv, s2, neff = st
    return {'n': n, 'neff': round(neff, 1), 'r': r, 'c': c, 'r_se': math.sqrt(max(0.0, s2 * inv[0][0])), 'c_se': math.sqrt(max(0.0, s2 * inv[1][1])),
            'sigma': math.sqrt(s2), 'steps': steps}


def choose_half_life(obs, c, prior, now):
    """Try each half-life and take the one with the smallest squared error in the last select_days days; the default without enough evidence."""
    lo, hi = c['half_life_bounds']
    cands = sorted({min(hi, max(lo, float(h))) for h in c['half_life_candidates']} | {min(hi, max(lo, float(c['half_life_days'])))})
    since = now - c['select_days'] * 86400
    scores, fits = {}, {}
    for h in cands:
        f = fit(obs, h, prior, c['min_samples'])
        fits[h] = f
        es = [s['e'] ** 2 for s in f['steps'] if s['t'] >= since]
        if len(es) >= 3:
            scores[h] = sum(es) / len(es)
    default = min(hi, max(lo, float(c['half_life_days'])))
    if len(scores) >= 2:
        best = min(scores, key=lambda h: (scores[h], abs(h - default)))
        why = f'lowest one-step error over the last {c["select_days"]} days (' + ', '.join(f'{h:g} d: {scores[h]:.2f}' for h in sorted(scores)) + ')'
    else:
        best, why = default, 'default: not enough recent intervals to compare half-lives'
    return best, fits[best], why, {f'{h:g}': round(v, 3) for h, v in scores.items()}


# -- 4. Has the plan or limit changed? --
def _arl(h, k):
    """Siegmund's approximation: average number of samples until a one-sided CUSUM gives a false alarm."""
    b = h + 1.166
    return (math.exp(2 * k * b) - 2 * k * b - 1) / (2 * k * k)


def cusum(steps, c, now):
    """Two-sided CUSUM over the standardised prediction errors. It adjusts itself:
    - z is divided by how much wider than normal the errors are (MAD), so that noise gives no alarms;
    - errors are joined into blocks of cusum_block_hours (z = sum z / sqrt n): a changed plan lasts for days, one busy evening does not;
    - the threshold h follows the number of blocks: one false alarm in cusum_false_alarm_days days on average."""
    lo, hi = c['cusum_h_bounds']
    k = c['cusum_k']
    if len(steps) < 6:
        return {'shifted': False, 'h': None, 'scale': None, 'why': 'too few residuals to watch for changes'}
    med = sorted(s['z'] for s in steps)[len(steps) // 2]
    scale = max(1.0, sorted(abs(s['z'] - med) for s in steps)[len(steps) // 2] * 1.4826)
    blk, t_first = {}, steps[0]['t']
    for s in steps:
        b = blk.setdefault(int((s['t'] - t_first) // (c['cusum_block_hours'] * 3600)), {'t': s['t'], 'sz': 0.0, 'n': 0})
        b['t'] = s['t']; b['sz'] += s['z']; b['n'] += 1
    steps = [{'t': b['t'], 'z': b['sz'] / math.sqrt(b['n'])} for _, b in sorted(blk.items())]
    span_days = max(c['cusum_block_hours'] / 24, (steps[-1]['t'] - t_first) / 86400)
    per_day = len(steps) / span_days
    target = 2 * c['cusum_false_alarm_days'] * per_day          # two sides: each may alarm half as often
    h = lo
    while h < hi and _arl(h, k) < target:
        h += 0.05
    h = min(hi, h)
    sp = sm = 0.0
    start_p = start_m = steps[0]['t']
    alarm = None
    for s in steps:
        if sp == 0:
            start_p = s['t']
        if sm == 0:
            start_m = s['t']
        z = s['z'] / scale
        sp = max(0.0, sp + z - k)
        sm = max(0.0, sm - z - k)
        if sp > h or sm > h:
            alarm = {'at': s['t'], 'since': start_p if sp > h else start_m, 'direction': 'up' if sp > h else 'down'}
            sp = sm = 0.0
    recent = bool(alarm and now - alarm['at'] < c['shift_memory_days'] * 86400)
    return {'shifted': recent, 'h': round(h, 2), 'scale': round(scale, 2), 'alarm': alarm,
            'why': f'threshold {h:.1f} on {c["cusum_block_hours"]:g}-hour blocks ({per_day:.1f} a day) for about one false alarm per {c["cusum_false_alarm_days"]} days; residuals scaled by their spread {scale:.2f}'}


# -- 3. Use outside the ledger (the owner) --
def bucket(ts):
    d = datetime.datetime.fromtimestamp(ts, TZ)
    return ('weekend' if d.weekday() >= 5 else 'weekday'), d.hour


def profile(obs, r, c_glob, now, c):
    """What is left of each interval without our jobs (r * tokens), spread over its hours and added up by hour and weekday / weekend in Taipei
    time. Each value is drawn toward the mean c_glob (a prior worth profile_prior_hours hours). Unit: % of this window per hour. Habits change
    more slowly than rates: a half-life of its own, profile_half_life_days."""
    lam = math.log(2) / (c['profile_half_life_days'] * 86400)
    use = {t: [0.0] * 24 for t in ('weekday', 'weekend')}
    hrs = {t: [0.0] * 24 for t in ('weekday', 'weekend')}
    total_h = 0.0
    for o in obs:
        w = math.exp(-lam * max(0, now - o['t1']))
        rate = (o['y'] - r * o['x']) / o['h'] if o['h'] > 0 else 0
        t = o['t0']
        while t < o['t1'] - 1:
            nxt = min(o['t1'], (math.floor(t / 3600) + 1) * 3600)
            dh = (nxt - t) / 3600
            k_, hr = bucket(t)
            use[k_][hr] += w * rate * dh
            hrs[k_][hr] += w * dh
            total_h += dh
            t = nxt
    k = c['profile_prior_hours']
    prof = {t: [round(max(0.0, (use[t][h] + k * c_glob) / (hrs[t][h] + k)), 3) for h in range(24)] for t in use}
    return {'per_hour': prof, 'hours_observed': round(total_h, 1), 'enough': total_h >= c['profile_min_hours'], 'mean': round(max(0.0, c_glob), 3)}


def expected_use(prof, t0, t1):
    """Expected use outside the ledger in this time, in % of the window."""
    if not prof or t1 <= t0:
        return 0.0
    tot, t = 0.0, t0
    while t < t1 - 1:
        nxt = min(t1, (math.floor(t / 3600) + 1) * 3600)
        k_, hr = bucket(t)
        tot += prof['per_hour'][k_][hr] * (nxt - t) / 3600
        t = nxt
    return tot


# -- 5. Cost of a job --
def quantile(xs, q):
    xs = sorted(xs)
    if not xs:
        return None
    i = (len(xs) - 1) * q
    lo = int(i)
    return xs[lo] + (xs[min(lo + 1, len(xs) - 1)] - xs[lo]) * (i - lo)


def token_stats(all_jobs, now, days=30):
    """One table per basis: {'split': {...}, 'legacy': {...}}. split has only jobs with split=True, in weighted units; legacy has all of them
    (raw_tokens * weight of the model). p10 / p50 / p90 in the unit of the basis; tok_p50 = median of plain tokens, only to show."""
    def one(use, field):
        groups = {}
        for j in all_jobs:
            if not use(j) or j[field] is None or now - j['end'] > days * 86400:
                continue
            for key in (f'{j["agent"]}|{j["kind"]}|{j["model"]}', f'{j["agent"]}|{j["kind"]}|*', f'{j["agent"]}|*|*'):
                g = groups.setdefault(key, {'tok': [], 'sec': [], 'raw': []})
                g['tok'].append(j[field]); g['sec'].append(j['seconds']); g['raw'].append(j['tokens'] or 0)
        out = {}
        for k, g in groups.items():
            n = len(g['tok'])
            if n < 3:
                continue
            lo_q, hi_q = (0.1, 0.9) if n >= 10 else (0.0, 1.0)
            out[k] = {'n': n, 'p10': quantile(g['tok'], lo_q), 'p50': quantile(g['tok'], 0.5), 'p90': quantile(g['tok'], hi_q), 'tok_p50': quantile(g['raw'], 0.5), 'seconds': quantile(g['sec'], 0.5)}
        return out
    return {'split': one(lambda j: j['split'], 'units'), 'legacy': one(lambda j: True, 'units_legacy')}


def lookup_tokens(ts, agent, kind, model):
    for key in (f'{agent}|{kind}|{model or ""}', f'{agent}|{kind}|*', f'{agent}|*|*'):
        if key in ts:
            return key, ts[key]
    return None, None


def cost(tok, win):
    """Units * rate with its error band -> % this job will use: [lo, mid, hi], each within [0,100].
    None when the upper value is above 100 or above 3 * max(mid, 1): then a decision goes by what is really left."""
    if not tok or not win or win.get('rate') is None:
        return None
    r, band = win['rate'] / 1e5, (win.get('band') or 0) / 1e5
    lo, mid, hi = tok['p10'] * max(0.0, r - band), tok['p50'] * r, tok['p90'] * (r + band)
    if not all(math.isfinite(v) for v in (lo, mid, hi)) or hi > 100 or hi > 3 * max(mid, 1.0):
        return None
    return [round(min(100.0, max(0.0, v)), 2) for v in (lo, mid, hi)]


def weights_check(obs, hl, prior, c):
    """Do the weights help? Mean squared prediction error of weighted x and plain xr, on split=True only. Recorded, changes nothing."""
    sp = [o for o in obs if o.get('split')]
    n = len(sp)
    if n < c['min_samples']:
        return {'n': n, 'weighted_mse': None, 'raw_mse': None, 'holds': None,
                'why': f'still collecting: {n} of {c["min_samples"]} intervals with a per-kind token split'}
    mse = lambda f: (sum(s['e'] ** 2 for s in f['steps']) / len(f['steps'])) if f['steps'] else None
    wm = mse(fit(sp, hl, prior, c['min_samples']))
    rm = mse(fit([dict(o, x=o['xr']) for o in sp], hl, prior, c['min_samples']))
    if wm is None or rm is None:
        return {'n': n, 'weighted_mse': None, 'raw_mse': None, 'holds': None, 'why': 'still collecting: too few split intervals for a one-step prediction'}
    holds = wm <= rm
    return {'n': n, 'weighted_mse': round(wm, 4), 'raw_mse': round(rm, 4), 'holds': holds,
            'why': f'weighted units predict {"better" if holds else "worse"} than raw tokens (MSE {wm:.3f} vs {rm:.3f} over {n} intervals)'}


# -- 7. Calibration --
def implied_cost(job_id, obs, prof, whole):
    """What a job really used, from the readings: of each interval, (growth of used% - expected other use), shared by tokens.
    whole = all units of the job in this basis. None when the intervals hold less than COVER_MIN of them: the cost would come out too low."""
    tot, cov = 0.0, 0.0
    for o in obs:
        part = o['jobs'].get(job_id)
        if not part:
            continue
        allt = sum(o['jobs'].values())
        tot += max(0.0, o['y'] - expected_use(prof, o['t0'], o['t1'])) * part / allt
        cov += part
    return tot if cov and whole and cov >= COVER_MIN * whole else None


def calibrate(evals, c):
    ev = evals[-c['calibration_jobs']:]
    if len(ev) < c['calibration_min_jobs']:
        return {'n': len(ev), 'inflate': 1.0, 'why': f'only {len(ev)} jobs with a prediction and later readings (need {c["calibration_min_jobs"]})'}
    inside = sum(1 for e in ev if e['lo'] <= e['actual'] <= e['hi']) / len(ev)
    errs = [abs(e['actual'] - e['mid']) for e in ev]
    p80 = quantile(errs, 0.8)
    half = quantile([(e['hi'] - e['lo']) / 2 for e in ev], 0.5) or 0.0
    inflate = 1.0
    if inside < c['calibration_target']:
        inflate = min(c['calibration_max_inflate'], max(1.25, p80 / half if half > 0 else c['calibration_max_inflate']))
    return {'n': len(ev), 'within': round(p80, 2), 'coverage': round(inside, 2), 'mae': round(sum(errs) / len(errs), 2), 'inflate': round(inflate, 2),
            'why': f'{round(inside * 100)}% of the last {len(ev)} job predictions fell inside their band' + ('' if inflate == 1 else f'; bands widened x{inflate:.2f}')}


def legacy_prior(agent_names):
    """decide.rates() (readings before and after a job) as a weak prior: mean = its value, sd = its value."""
    try:
        sys.path.insert(0, HERE)
        import decide
        lr = decide.rates()
    except Exception:
        return {}
    out = {}
    for a in agent_names:
        v = lr.get(a)
        if v:
            out['5h'] = (v['five_hour_per_100k'], max(0.5, v['five_hour_per_100k']))
            out['week'] = (v['week_per_100k'], max(0.1, v['week_per_100k']))
            break
    return out


# -- The whole run --
def estimate(now=None, pol=None, write=True):
    now = now or time.time()
    c = cfg(pol)
    pm = pool_map()
    hist = read_jsonl(HISTORY)
    all_jobs = jobs(pm, since=now - max(c['history_days'], 30) * 86400)
    tstats = token_stats(all_jobs, now)
    prev = rjson(OUT, {}) or {}
    snaps = sorted(read_jsonl(PREDS), key=lambda s: s.get('ts', 0))      # sorted: rows written late must not end the search early
    snap_ts = [s.get('ts', 0) for s in snaps]
    pools = {}
    for (agent, env), info in pm.items():
        p = pools.setdefault(info['pool'], {'vendor': info['vendor'], 'account': info['account'], 'quota': info['quota'], 'agents': set(), 'envs': set()})
        p['agents'].add(agent); p['envs'].add(env)
    out_pools, read_hint = {}, {}
    blind = {x.get('agent') for x in (rjson(ROSTER, {}) or {}).get('agents', []) if (x.get('quota') or {}).get('visible') is False}
    pcmp = plans.compare(roster=rjson(ROSTER, {}) or {}, logins=rjson(LOGINS, {}) or {})
    for pid, meta in sorted(pools.items()):
        pj = [j for j in all_jobs if j['pool'] == pid]
        pinfo, pchg = pool_plan(meta, pcmp, ((prev.get('pools') or {}).get(pid) or {}), prev.get('computed_at') or now, now, c)
        prior = legacy_prior(sorted(meta['agents']))
        wins = {}
        for wname in WINDOW_H:
            rd = [r for r in hist if r.get('pool') == pid and r.get('window') == wname and now - r['ts'] < c['history_days'] * 86400]
            if not rd:
                continue
            pjw = [j for j in pj if model_counts(wname, j['model'])]
            full = intervals(rd, pjw, c)
            # One basis per window, never a mix: with enough split observations only those (or intervals without a job), else the old basis for all
            if sum(1 for o in full if o['split'] and o['x'] > 0) >= c['min_token_samples']:
                basis, obs = 'split', [o for o in full if o['split'] or (o['x'] == 0 and o['xl'] == 0)]
            else:
                basis, obs = 'legacy', [dict(o, x=o['xl'], jobs=o['jobs_l']) for o in full]
            pw = prior.get(wname) if basis == 'legacy' else None          # legacy_prior is in plain tokens: only for the old basis
            hl, f, hl_why, hl_scores = choose_half_life(obs, c, pw, now)
            # The owner works at the hours when our jobs run: fit again with his hours taken out (backfitting), or every evening looks like a change
            for _ in range(2):
                if f.get('r') is None:
                    break
                prof0 = profile(obs, f['r'], f['c'], now, c)
                adj = [dict(o, y=o['y'] - (expected_use(prof0, o['t0'], o['t1']) - prof0['mean'] * o['h'])) for o in obs]
                hl, f, hl_why, hl_scores = choose_half_life(adj, c, pw, now)
            cp = cusum(f['steps'], c, now)
            if pchg and not cp['shifted']:          # a changed plan counts as shifted: newer data only, wider band
                cp = dict(cp, shifted=True, alarm={'since': pchg['since'], 'direction': None}, why=pchg['text'])
            used_obs = obs
            post_short = False                                         # fewer than 3 intervals since the change: not enough, whatever came before
            if cp['shifted'] and cp.get('alarm'):
                post = [o for o in obs if o['t1'] >= cp['alarm']['since']]
                if len(post) >= 3:
                    used_obs = post
                    f = fit(post, hl, pw, 2)
                else:
                    post_short = True
            calib = (((prev.get('pools') or {}).get(pid) or {}).get('windows') or {}).get(wname, {}).get('calibration') or {}
            if calib.get('basis') != basis:
                calib = {}                                              # a correction from the old basis does not fit the new one
            r = f.get('r')
            n_tok = sum(1 for o in used_obs if o['x'] > 0)             # count the intervals that were really used
            row = {'basis': basis, 'readings': len(rd), 'samples': f.get('n', 0), 'token_samples': n_tok, 'effective_samples': f.get('neff'),
                   'last_reading': max(x['ts'] for x in rd), 'used': sorted(rd, key=lambda x: x['ts'])[-1]['used'],
                   'resets_at': sorted(rd, key=lambda x: x['ts'])[-1].get('resets_at'),
                   'half_life_days': hl, 'half_life_why': hl_why, 'half_life_scores': hl_scores, 'change': cp}
            if r is not None:
                widen = (c['shift_widen'] if cp['shifted'] else 1.0) * (calib.get('inflate') or 1.0)
                band = 2 * f['r_se'] * widen
                r = min(100.0, r)                                                         # 100,000 units cannot use more than 100%
                band = max(0.0, min(band, r, 100.0 - r))
                r_out, band_out = round(r, 3), round(band, 3)                              # judged by the rounded values that are written
                enough = (not post_short) and f['n'] >= c['min_samples'] and n_tok >= c['min_token_samples'] and 0 < r_out <= 100 and 0 <= band_out < r_out
                status = ('shifted' if cp['shifted'] else 'ok') if enough else 'thin'      # shifted needs enough evidence
                if cp['shifted'] and not enough:
                    row['shifted_unconfirmed'] = True
                row.update({'status': status, 'rate': r_out, 'band': band_out, 'sigma': round(f['sigma'], 3),
                            'other_per_hour': round(f['c'], 3), 'other_per_hour_band': round(2 * f['c_se'] * widen, 3),
                            'cap_tokens': int(1e7 / r) if r > 1e-6 else None,
                            'cap_tokens_range': [int(1e7 / (r + band)) if r + band > 1e-6 else None, int(1e7 / (r - band)) if r - band > 1e-6 else None],
                            'one_step': {'n': len(f['steps']), 'within_2sd': round(sum(1 for s in f['steps'] if abs(s['z']) < 2) / len(f['steps']), 2) if f['steps'] else None}})
                row['arthur'] = profile(obs, r, f['c'], now, c)      # habits change slowly: all data, a half-life of its own
            else:
                row['status'] = 'thin'
            row['weights_check'] = weights_check(full, hl, pw, c)
            # Calibration: the last forecast before the start against what the readings show
            evals = []
            for j in pjw:
                whole = j['units_legacy'] if basis == 'legacy' else (j['units'] if j['split'] else None)
                if whole is None or j['end'] > row['last_reading'] or now - j['end'] > 14 * 86400 or 'arthur' not in row:
                    continue
                i = bisect.bisect_right(snap_ts, j['start'])
                snap = snaps[i - 1] if i else None
                if snap_basis(snap, pid, wname) != basis:
                    continue                                            # the forecast used another basis: no comparison
                pr = ((snap or {}).get('preds') or {})
                pred = next((pr[k][wname] for k in (f'{j["agent"]}|{j["kind"]}|{j["model"]}', f'{j["agent"]}|{j["kind"]}|*', f'{j["agent"]}|*|*')
                             if k in pr and pr[k].get(wname)), None)
                act = implied_cost(j['id'], obs, row['arthur'], whole) if pred else None
                if pred and act is not None:
                    evals.append({'t': j['end'], 'lo': pred[0], 'mid': pred[1], 'hi': pred[2], 'actual': round(act, 3)})
            evals.sort(key=lambda e: e['t'])
            row['calibration'] = dict(calibrate(evals, c), basis=basis)
            wins[wname] = row
        if not wins:
            if blind & meta['agents']:          # no readings yet: only tokens and "out of quota" failures, no percentages
                out_pools[pid] = {'vendor': meta['vendor'], 'account': meta['account'], 'quota': meta['quota'], 'agents': sorted(meta['agents']),
                                  'envs': sorted(meta['envs']), 'windows': {}, 'shifted': False, 'visible': False,
                                  'learning': blind_learning(sorted(meta['agents']), now), **pinfo}
            continue
        shifted = any(w.get('status') == 'shifted' for w in wins.values()) or bool(pchg)
        watch = shifted or any(w.get('shifted_unconfirmed') for w in wins.values())      # a possible change: read more often too
        read_hint[meta['quota']] = (c['shifted_read_minutes'] if watch else c['normal_read_minutes']) * 60
        out_pools[pid] = {'vendor': meta['vendor'], 'account': meta['account'], 'quota': meta['quota'], 'agents': sorted(meta['agents']),
                          'envs': sorted(meta['envs']), 'windows': wins, 'shifted': shifted, **pinfo}
    # 5. Forecast of the cost of each kind of job
    costs = {}
    for key in sorted(set(tstats['legacy']) | set(tstats['split'])):
        agent = key.split('|')[0]
        pid = pool_of(agent, 'hub', pm)
        wins = (out_pools.get(pid) or {}).get('windows') or {}
        e, sec_by = {}, {}
        for wn, w in wins.items():
            tok = tstats.get(w.get('basis'), {}).get(key)        # each window with the table of its own basis, or nothing
            if tok and w.get('status') in ('ok', 'shifted') and (wn not in WINDOW_MODEL or model_counts(wn, key.split('|')[2])):
                v = cost(tok, w)
                if v:
                    e[wn] = v
                    sec_by[wn] = round(tok['seconds'] or 0)          # median length of the jobs in that table
        lg, sp = tstats['legacy'].get(key), tstats['split'].get(key)
        base = lg or sp
        d = {'pool': pid, 'n': base['n'], 'seconds': round(base['seconds'] or 0), 'tokens_p50': int(base['tok_p50'] or 0)}
        if lg:
            d['tokens'] = [int(lg['p10']), int(lg['p50']), int(lg['p90'])]      # old field name, old basis
        if sp:
            d['units'] = [int(sp['p10']), int(sp['p50']), int(sp['p90'])]
        costs[key] = {**d, **e, 'seconds_by': sec_by, 'basis': {wn: w.get('basis') for wn, w in wins.items() if wn in e}}
    res = {'computed_at': int(now), 'version': 2, 'unit': {'kind_weights': UNIT_WEIGHTS['kind'], 'model_weights': UNIT_WEIGHTS['model'], 'assumed': True}, 'settings': {k: c[k] for k in ('half_life_candidates', 'half_life_bounds', 'cusum_false_alarm_days', 'cusum_h_bounds', 'calibration_target', 'min_samples')},
           'pools': out_pools, 'costs': costs, 'read_hint': read_hint,
           'agents': {a: info['pool'] for (a, env), info in pm.items() if env == 'hub'}}
    if write:
        wjson(OUT, res)
        snap = {k: {wn: v[wn] for wn in WINDOW_H if v.get(wn)} for k, v in costs.items()}
        snap = {k: v for k, v in snap.items() if v}
        if snap:
            pb = {}                                                # by pool and window: pools may differ
            for k, v in costs.items():
                for wn, b in (v.get('basis') or {}).items():
                    if k in snap and wn in snap[k]:
                        pb.setdefault(v['pool'], {})[wn] = b
            append(PREDS, [{'ts': int(now), 'preds': snap, 'pool_basis': pb}])
        rotate(HISTORY, c['history_max_bytes'], c['history_days'], now)
        rotate(PREDS, c['preds_max_bytes'], PREDS_DAYS, now)
    return res


def pool_plan(meta, pcmp, prev_pool, prev_ts, now, c):
    """Fields about the plan of a pool (declared in plans.json, and read) and a change of it -> (fields, event or None).
    Another plan than last time: an event plan_change, and for plan_change_days days the pool counts as shifted.
    Declared and read differ: plan_unconfirmed."""
    vendor = next((a for a in sorted(meta['agents']) if a in pcmp), None)
    r = pcmp.get(vendor) or {}
    pi = plans.info(vendor) if vendor else {'plan': None, 'monthly_usd': None}
    out = {'plan': pi['plan'], 'monthly_usd': pi['monthly_usd'], 'plan_detected': r.get('detected') or prev_pool.get('plan_detected')}
    if r.get('match') is False:
        out['plan_unconfirmed'] = True
    chg = prev_pool.get('plan_change')
    old = prev_pool.get('plan_detected')
    if r.get('detected') and old and r['detected'] != old:
        chg = {'since': int(prev_ts), 'ts': int(now), 'from': old, 'to': r['detected'], 'text': f'方案從 {old} 變 {r["detected"]}'}
    if chg and now - chg.get('ts', 0) < c.get('plan_change_days', 3) * 86400:
        out['plan_change'] = chg
        return out, chg
    return out, None


def snap_basis(snap, pid, wname):
    """Basis of this pool and window when the forecast was made: pool_basis (missing = None, no comparison); older rows: basis, else 'legacy'."""
    snap = snap or {}
    if isinstance(snap.get('pool_basis'), dict):
        return (snap['pool_basis'].get(pid) or {}).get(wname)
    return (snap.get('basis') or {}).get(wname, 'legacy')


def blind_learning(agents, now, days=14):
    """What can be learnt about a vendor without quota readings: jobs, tokens (sum, median) and "out of quota" failures in the last days days."""
    rows = [r for r in read_jsonl(LEDGER, conductor_ledgers.read) if r.get('to') in agents and now - (r.get('ts') or 0) < days * 86400
            and r.get('frm') not in ('test', 'exam', 'verify') and not r.get('stopped')]
    tok = sorted(r['tokens'] for r in rows if isinstance(r.get('tokens'), (int, float)))
    ex = [r.get('ts') or 0 for r in rows if r.get('error') == 'quota_exhausted']
    return {'jobs': len(rows), 'tokens': int(sum(tok)), 'median_tokens': int(tok[len(tok) // 2]) if tok else None,
            'quota_errors': len(ex), 'last_quota_error': max(ex) if ex else None, 'days': days}


# -- Questions of decide.py and the site; they only read estimates.json --
def load():
    return rjson(OUT, {}) or {}


def _win(est, agent, wname, env='hub'):
    pid = pool_of(agent, env) if env != 'hub' else (est.get('agents') or {}).get(agent) or pool_of(agent, env)
    return ((est.get('pools') or {}).get(pid) or {}).get('windows', {}).get(wname)


def arthur_expected(agent, wname, t0, t1, est=None, env='hub'):
    """Expected use outside the ledger (by the owner) in this time, in % of the window. (value, enough evidence?)."""
    est = load() if est is None else est
    w = _win(est, agent, wname, env) or {}
    prof = w.get('arthur')
    if not prof:
        return 0.0, False
    return round(min(100.0, max(0.0, expected_use(prof, t0, t1))), 2), bool(prof.get('enough')) and w.get('status') in ('ok', 'shifted')


def decay_frac(reset, now, window_h, mode='linear'):
    """Share of the window left until its reset (0..1): near the reset, saving is of no use. 1 when reset is unknown or mode is not linear."""
    if mode != 'linear' or not reset or not window_h:
        return 1.0
    return max(0.0, min(1.0, (reset - now) / (window_h * 3600)))


def week_reserve(agent, policy_reserve, reset, now=None, est=None, wname='week', decay='linear'):
    """How much of a week (or fable_week) to keep for the owner -> (reserve in %, text).
    The reserve of policy is the value at the start of the window; it falls in a line to 0 at the reset.
    With enough evidence: the larger of that and the owner's expected use until the reset."""
    now = now or time.time()
    policy_reserve = policy_reserve or 0
    clamp = lambda v: min(100.0, max(0.0, v))
    if not reset or reset <= now:
        return clamp(policy_reserve), 'policy'
    cap = round(clamp(policy_reserve * decay_frac(reset, now, WINDOW_H.get(wname, 168.0), decay)), 2)
    exp, ok = arthur_expected(agent, wname, now, reset, est)
    if not ok:
        return cap, 'policy'
    if exp > cap:
        return round(clamp(exp), 1), 'predicted'
    return cap, 'policy floor'


def job_cost(agent, kind, model, est=None):
    est = load() if est is None else est
    for key in (f'{agent}|{kind}|{model or ""}', f'{agent}|{kind}|*', f'{agent}|*|*'):
        v = (est.get('costs') or {}).get(key)
        if not v:
            continue
        good = lambda x: isinstance(x, list) and x and all(isinstance(y, (int, float)) and not isinstance(y, bool) and math.isfinite(y) and 0 <= y <= 100 for y in x)
        v = {k: x for k, x in v.items() if k not in WINDOW_H or good(x)}          # an impossible cost counts as none
        if v.get('5h') or v.get('week'):
            return v
    return None


def fit_check(agent, kind, model, five_left, five_reset, now=None, est=None):
    """Does the upper estimate of this job fit into the 5-hour window, after the owner's expected use until the reset?
    (True / False / None, text). None = not enough evidence: do not block."""
    now = now or time.time()
    est = load() if est is None else est
    jc = job_cost(agent, kind, model, est)
    if not jc or not jc.get('5h') or five_left is None:
        return None, None
    w5 = _win(est, agent, '5h') or {}
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    rate, band = w5.get('rate'), w5.get('band')
    if w5.get('status') not in ('ok', 'shifted') or not (num(rate) and 0 < rate <= 100 and num(band) and 0 <= band < rate) \
            or len(jc['5h']) != 3 or not all(num(v) and 0 <= v <= 100 for v in jc['5h']):
        return None, None                                    # estimate not usable (also old rows): do not block, go by what is left
    lo, mid, hi = jc['5h']
    frac = 1.0
    secs = (jc.get('seconds_by') or {}).get('5h') or jc.get('seconds')       # length from the same jobs as the cost
    if five_reset and five_reset > now and secs:
        frac = min(1.0, (five_reset - now) / max(1.0, secs))     # a job that crosses the reset: only the part before it counts
    hi_now = hi * frac
    arth, ok = arthur_expected(agent, '5h', now, five_reset or now + 5 * 3600, est)
    arth = arth if ok else 0.0
    room = five_left - arth
    keep = f' after keeping {arth:.0f}% for your own use' if arth >= 0.5 else ''
    if hi_now <= room:
        return True, f'predicted ~{mid:.0f}% of the 5-hour window (up to {hi:.0f}%); fits'
    return False, f'predicted up to {hi:.0f}% of the 5-hour window but only {max(0, room):.0f}% is left{keep}'


def panel(now=None, est=None):
    """One line per vendor for "How Avalon decides" on the site."""
    now = now or time.time()
    est = load() if est is None else est
    rows = []
    for agent, pid in sorted((est.get('agents') or {}).items()):
        p = (est.get('pools') or {}).get(pid)
        if not p:
            continue
        r = {'agent': agent, 'pool': pid, 'vendor': p['vendor'], 'shifted': p.get('shifted'), 'windows': {}}
        if p.get('visible') is False:
            rows.append(dict(r, visible=False, learning=p.get('learning') or {}))
            continue
        for wn, w in p['windows'].items():
            x = {k: w.get(k) for k in ('basis', 'status', 'rate', 'band', 'readings', 'samples', 'token_samples', 'cap_tokens', 'half_life_days')}
            al = (w.get('change') or {}).get('alarm') or {}
            if w.get('status') == 'shifted':
                x['shifted_since'], x['shifted_direction'] = al.get('since'), al.get('direction')
            prof = w.get('arthur')
            if prof:
                k_, hr = bucket(now)
                x['arthur_now'] = prof['per_hour'][k_][hr]
                x['arthur_enough'] = prof.get('enough')
            cal = w.get('calibration') or {}
            x['calibration'] = {k: cal.get(k) for k in ('n', 'within', 'coverage', 'inflate')}
            r['windows'][wn] = x
        rows.append(r)
    return {'computed_at': est.get('computed_at'), 'rows': rows}


def reset_unread(q, now=None):
    """True when a window was reset after its last reading: read it again, however new the reading is."""
    now = now or time.time()
    for w in (q or {}).get('windows') or []:
        rs, ts = w.get('resets_at'), w.get('checked_at') or q.get('checked_at')
        if w.get('group') != 'other' and not w.get('model') and isinstance(rs, (int, float)) and isinstance(ts, (int, float)) and rs <= now and ts < rs and now - rs <= REREAD_AFTER_RESET_S:
            return True
    return False


def due(now=None, est=None, roster=None):
    """Which quota should be read: {quota key: oldest reading in seconds that is good enough}, for dispatch who --due.
    0 = at once, for a window that was reset after its last reading. Without a roster: the normal intervals."""
    now = now or time.time()
    est = load() if est is None else est
    out = dict(est.get('read_hint') or {})
    try:
        roster = rjson(ROSTER, {}) if roster is None else roster
        pm = pool_map()
        env = (roster or {}).get('environment') or 'hub'
        for x in (roster or {}).get('agents', []):
            q = x.get('quota') or {}
            info = pm.get((x.get('agent'), env)) or pm.get((x.get('agent'), 'hub'))
            if not info:
                continue
            if reset_unread(q, now):
                out[info['quota']] = 0
    except Exception:
        pass
    return out


def sanity(est=None):
    """Absurd values in estimates.json (empty = fine): cost below 0 or above 100, ok / shifted with band >= rate, rate above 100, version not 2."""
    est = load() if est is None else est
    bad = []
    if est.get('version') != 2:
        bad.append(f'version is {est.get("version")}, expected 2')
    for key, v in (est.get('costs') or {}).items():
        for wn in WINDOW_H:
            if isinstance(v.get(wn), list) and any(not isinstance(x, (int, float)) or x < 0 or x > 100 for x in v[wn]):
                bad.append(f'cost {key} {wn} out of [0,100]: {v[wn]}')
    for pid, p in (est.get('pools') or {}).items():
        for wn, w in (p.get('windows') or {}).items():
            rate, band = w.get('rate'), w.get('band')
            if isinstance(rate, (int, float)) and rate > 100:
                bad.append(f'{pid} {wn} rate {rate} > 100')
            if w.get('status') in ('ok', 'shifted') and isinstance(rate, (int, float)) and (band or 0) >= rate:
                bad.append(f'{pid} {wn} status {w["status"]} but band {band} >= rate {rate}')
    return bad


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'show'
    if cmd == 'run':
        ingest()
        try:                    # note unplanned resets; an error here must not stop the run
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import quota_watch
            quota_watch.record_resets()
        except Exception:
            pass
        est = estimate()
        print(f'{len(est["pools"])} pools, {len(est["costs"])} cost keys')
    elif cmd == 'due':
        print(json.dumps(due()))
    else:
        est = load()
        for pid, p in (est.get('pools') or {}).items():
            for wn, w in p['windows'].items():
                print(f'{",".join(p["agents"]):18} {wn:4} {w.get("status"):7} rate {w.get("rate")}±{w.get("band")} %/100k  n={w.get("samples")} tok={w.get("token_samples")} '
                      f'cap={w.get("cap_tokens")} other={w.get("other_per_hour")}%/h hl={w.get("half_life_days")}d calib={w.get("calibration", {}).get("why")}')
                print(f'{"":18} unit weights assumed: {(w.get("weights_check") or {}).get("why")}')
        if not est:
            print('no estimates yet')


if __name__ == '__main__':
    main()
