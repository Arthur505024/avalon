#!/usr/bin/env python3
"""Quota view: one computation for the CLI, the API (/api/quota) and the Prometheus metrics (QUEST 1d9eebe5, docs/quota-view.md).

Per quota pool (vendor x account, from quota-history.jsonl) and window (whatever windows the readers wrote):
left %, refill time, pace over the last 3 hours, outlook ('runs dry before refill' or 'about N% unused'),
and 'who used it' per closed and current window: Avalon = its priced dispatch calls x quest_k (% per API dollar),
elsewhere = window total - Avalon. Readings are whole percents, so each number carries an error band and is
shown only when the band is narrower than the value. Vendors in providers.json without a quota reader say so.
Usage: quota_view.py [--json] [--closed N]"""
import json, os, sys, time

import estimate
import quest_k

PACE_S = 3 * 3600          # pace looks at the last 3 hours
SAME_CYCLE_S = 900         # a reading this close to the reset time already belongs to the next window
READ_BAND = 0.5            # a whole-percent reading is off by at most half a point
_cache = {'key': None, 'at': 0, 'val': None}


def _n(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _cycles(rows):
    """Readings of one pool/window -> [[rows of one window]] oldest first.
    A new window starts only when a reading comes after the current window's reset time, or when used drops
    (an early reset). Before that, resets_at may drift (rolling windows that have not started slide with every
    reading); those readings stay in the same window and the window takes its last reset time."""
    out = []
    for r in sorted(rows, key=lambda r: r['ts']):
        cur = out[-1] if out else None
        r_at = _n(cur[-1].get('resets_at')) if cur else None
        moved = (_n(r.get('resets_at')) or 0) > (r_at or 0) + SAME_CYCLE_S
        past = r_at and (r['ts'] >= r_at or (moved and r['ts'] >= r_at - SAME_CYCLE_S))
        if cur and not past and r['used'] >= cur[-1]['used'] - 1:
            cur.append(r)
        else:
            out.append([r])
    return out


def _length_s(rows, name):
    """Window length: the shared table for known names; otherwise the longest time-to-reset seen, up to the hour."""
    h = estimate.WINDOW_H.get(name)
    if h:
        return h * 3600
    left = [r['resets_at'] - r['ts'] for r in rows if _n(r.get('resets_at')) and r['resets_at'] > r['ts']]
    return -(-max(left) // 3600) * 3600 if left else None


def _band(value, band):
    return {'pct': None if value is None else round(value, 1), 'band': None if band is None else round(band, 1),
            'shown': value is not None and band is not None and band < value}


def attribution(pool, window, start, end, total, jobs, k_of, rel):
    """Avalon vs elsewhere in [start, end). total = the window's last whole-percent reading."""
    usd, avalon, unpriced, missing_k = 0.0, 0.0, 0, set()
    for j in jobs:
        if j['pool'] != pool or not start <= j['ts'] < end:
            continue
        if j['usd'] is None:                    # no price: Avalon used some unknown amount
            unpriced += 1
            continue
        k = k_of(j['agent'], window)
        if k is None:
            missing_k.add(j['agent'])
            continue
        usd += j['usd']
        avalon += j['usd'] * k
    out = {'start': start, 'end': end, 'total': _band(total, READ_BAND), 'usd': round(usd, 4), 'unpriced_calls': unpriced}
    if missing_k:
        out.update(avalon=_band(None, None), elsewhere=_band(None, None), note=f'k not calibrated yet for {", ".join(sorted(missing_k))}')
        return out
    a_band = avalon * rel                       # k comes from deltas of whole-percent readings: relative error <= 1 / min_delta_pct
    out['avalon'] = _band(avalon, a_band)
    out['elsewhere'] = _band(max(0.0, total - avalon), READ_BAND + a_band)
    if avalon - a_band > total + READ_BAND:     # more than the whole window used: k is off, neither number is real
        out['avalon']['shown'] = out['elsewhere']['shown'] = False
        out['note'] = f'Avalon estimate {avalon:.0f}% exceeds the {total:g}% reading; k not trustworthy'
        return out
    if unpriced:                                # Avalon is a floor and elsewhere a ceiling: never shown as a value
        out['avalon']['at_least'] = True
        out['elsewhere'].update(shown=False, at_most=True)
    return out


def pool_view(pool, window, rows, jobs, now, k_of, rel, closed=3):
    cycles = _cycles(rows)
    length = _length_s(rows, window)
    cur, last = cycles[-1], cycles[-1][-1]
    resets = _n(last.get('resets_at'))
    v = {'pool': pool, 'vendor': pool.split('@')[0], 'account': pool.split('@', 1)[-1], 'agents': sorted({r.get('agent') for r in rows if r.get('agent')}),
         'window': window, 'length_h': length and round(length / 3600, 1), 'read_at': last['ts'], 'resets_at': resets}
    if resets and resets <= now:                # refilled, no new reading yet
        v.update(used_pct=0, left_pct=100, refill_in_s=None, pace_pct_per_h=None, outlook={'kind': 'unknown', 'why': 'refilled; waiting for a new reading'})
    else:
        used = last['used']
        v.update(used_pct=used, left_pct=max(0, 100 - used), refill_in_s=resets and round(resets - now))
        pts = [(r['ts'], r['used']) for r in cur if r['ts'] >= now - PACE_S]
        start = resets - length if resets and length else None
        if start and len(cycles) > 1:           # after an early reset the window began at the drop
            start = max(start, cycles[-2][-1]['ts'])
        if start and start >= now - PACE_S and (not pts or pts[0][0] > start):
            pts.insert(0, (start, 0.0))
        rate = None
        if len(pts) >= 2 and pts[-1][0] - pts[0][0] >= 1800:
            rate = max(0.0, (pts[-1][1] - pts[0][1]) / ((pts[-1][0] - pts[0][0]) / 3600))
        v['pace_pct_per_h'] = None if rate is None else round(rate, 2)
        v['outlook'] = outlook(used, rate, resets, now)
    att, ends = [], []
    for i, c in enumerate(cycles):              # [lo, hi) per window; the next window starts where this one ended
        r_at = _n(c[-1].get('resets_at'))
        is_cur = c is cur and not (resets and resets <= now)
        nxt = cycles[i + 1][0]['ts'] if i + 1 < len(cycles) else None
        hi = min(x for x in (r_at, nxt, now if is_cur or not r_at else None) if x is not None)
        lo = r_at - length if r_at and length else c[0]['ts']
        if max(r['used'] for r in c) == 0:      # an unused rolling window has not started: count from its first reading
            lo = min(lo, c[0]['ts'])
        lo = max(lo, ends[-1]) if ends else lo
        ends.append(hi)
        if hi > lo:
            a = attribution(pool, window, lo, hi, max(r['used'] for r in c), jobs, k_of, rel)
            a['current'] = is_cur
            att.append(a)
    att = att[-(closed + 1):]
    return dict(v, attribution=att[::-1])


def outlook(used, rate, resets, now):
    if rate is None or not resets:
        return {'kind': 'unknown', 'why': 'not enough readings in the last 3 hours'}
    hours = max(0.0, (resets - now) / 3600)
    if rate > 0 and used + rate * hours >= 100:
        return {'kind': 'runs_dry', 'at': round(now + (100 - used) / rate * 3600)}
    return {'kind': 'unused', 'pct': round(100 - used - rate * hours)}


def build(history=None, ledger=None, providers=None, now=None, k_of=None, pm=None, closed=3):
    now = now or time.time()
    history = estimate.read_jsonl(estimate.HISTORY) if history is None else history
    pm = estimate.pool_map() if pm is None else pm
    if ledger is None:
        ledger = estimate.read_jsonl(estimate.LEDGER, estimate.conductor_ledgers.read)
    providers = estimate.rjson(estimate.PROVIDERS, {}) if providers is None else providers
    c = quest_k.cfg()
    if k_of is None:
        st = quest_k.load_state()
        k_of = lambda agent, win: quest_k.current_k(agent, win, st, c)
    rel = 1 / c['min_delta_pct']
    jobs = []
    for r in ledger:
        pool = estimate.pool_of(r.get('to'), r.get('env'), pm)
        if pool and _n(r.get('ts')):
            jobs.append({'pool': pool, 'agent': r.get('to'), 'ts': r['ts'], 'usd': estimate.equiv_usd(r)[0]})
    groups = {}
    for r in history:
        if r.get('pool') and r.get('window') and _n(r.get('ts')) is not None and _n(r.get('used')) is not None:
            groups.setdefault((r['pool'], r['window']), []).append(r)
    windows = [pool_view(p, w, rs, jobs, now, k_of, rel, closed) for (p, w), rs in sorted(groups.items())]
    seen = {p for p, _ in groups}
    vendors = []
    for name, p in sorted((k, v) for k, v in (providers or {}).items() if not k.startswith('_') and isinstance(v, dict)):
        if not p.get('quota'):
            vendors.append({'vendor': name, 'reader': False, 'level': 'unknown', 'why': 'no quota reader for this vendor'})
        elif not any(x.split('@')[0] == p['quota'] for x in seen):
            vendors.append({'vendor': name, 'reader': True, 'level': 'unknown', 'why': 'no readings yet'})
    return {'now': now, 'windows': windows, 'vendors_without_level': vendors}


def cached(ttl=60):
    """The site and /metrics poll often: rebuild at most once a minute or when the history or ledger file changes."""
    key = tuple(os.stat(p).st_mtime_ns if os.path.exists(p) else 0 for p in (estimate.HISTORY, estimate.LEDGER))
    if _cache['key'] != key or time.time() - _cache['at'] > ttl:
        _cache.update(key=key, at=time.time(), val=build())
    return _cache['val']


def metric_windows(usage, plan_labels):
    """The existing hub_quota_* series (live reader files) -> [(labels, used_ratio, resets_at, read_at)]."""
    rows = []
    for prov, u in (usage or {}).items():
        pl = (plan_labels or {}).get(prov) or {}
        lab = {'provider': prov, 'account': pl.get('account') or prov, 'plan': pl.get('plan') or 'unknown'}
        for w in ('five_hour', 'seven_day', 'fable_week'):
            x = u.get(w)
            if isinstance(x, dict) and isinstance(x.get('used_pct'), (int, float)):
                rows.append((dict(lab, window=w), x['used_pct'] / 100, x.get('resets_at'), x.get('checked_at') or u.get('checked_at')))
    return rows


def metric_series(view):
    """New series from the view: {name: (help, [(labels, value)])}."""
    s = {k: (h, []) for k, h in (('hub_quota_left_ratio', 'Share of the window left'),
                                 ('hub_quota_pace_ratio_per_hour', 'Use over the last 3 hours, share of the window per hour'),
                                 ('hub_quota_runs_dry_timestamp_seconds', 'When the window runs dry before refill at the current pace'),
                                 ('hub_quota_projected_unused_ratio', 'Share of the window that will go unused at the current pace'),
                                 ('hub_quota_avalon_used_ratio', 'Share of the current window used by Avalon (only when wider than its error band)'),
                                 ('hub_quota_elsewhere_used_ratio', 'Share of the current window used elsewhere (only when wider than its error band)'))}
    for v in (view or {}).get('windows', []):
        lab = {'pool': v['pool'], 'vendor': v['vendor'], 'account': v['account'], 'window': v['window']}
        s['hub_quota_left_ratio'][1].append((lab, v['left_pct'] / 100))
        if v.get('pace_pct_per_h') is not None:
            s['hub_quota_pace_ratio_per_hour'][1].append((lab, v['pace_pct_per_h'] / 100))
        o = v.get('outlook') or {}
        if o.get('kind') == 'runs_dry':
            s['hub_quota_runs_dry_timestamp_seconds'][1].append((lab, o['at']))
        if o.get('kind') == 'unused':
            s['hub_quota_projected_unused_ratio'][1].append((lab, o['pct'] / 100))
        cur = next((a for a in v.get('attribution', []) if a.get('current')), None)
        for who in ('avalon', 'elsewhere'):
            x = (cur or {}).get(who) or {}
            if x.get('shown'):
                s[f'hub_quota_{who}_used_ratio'][1].append((lab, x['pct'] / 100))
    return s


def _dur(s):
    if s is None:
        return '?'
    s = max(0, int(s))
    return f'{s // 86400}d{s % 86400 // 3600}h' if s >= 86400 else f'{s // 3600}h{s % 3600 // 60:02d}m'


def _pct(x):
    if x.get('at_most'):
        return f'≤{x["pct"] + x["band"]:g}%'
    if x.get('shown'):
        return ('≥' if x.get('at_least') else '') + f'{x["pct"]:g}±{x["band"]:g}%'
    return '—' if x.get('pct') is None else 'too small to tell'


def table(view, closed=0):
    lines = [f'{"pool":<22} {"win":<5} {"left":>5} {"refill":>7} {"pace/h":>7}  {"outlook":<18} Avalon / elsewhere']
    for v in view['windows']:
        o = v['outlook']
        ol = {'runs_dry': lambda: f'dry in {_dur(o["at"] - view["now"])}', 'unused': lambda: f'~{o["pct"]}% unused'}.get(o['kind'], lambda: 'unknown')()
        pace = '?' if v['pace_pct_per_h'] is None else f'{v["pace_pct_per_h"]:g}%'
        for i, a in enumerate(v['attribution'][:closed + 1]):
            who = a.get('note') or f'{_pct(a["avalon"])} / {_pct(a["elsewhere"])}'
            if a.get('unpriced_calls'):
                who += f' (+{a["unpriced_calls"]} unpriced calls)'
            if i == 0:
                lines.append(f'{v["pool"]:<22} {v["window"]:<5} {v["left_pct"]:>4g}% {_dur(v["refill_in_s"]):>7} {pace:>7}  {ol:<18} {who}')
            else:
                lines.append(f'{"":<22} {"":<5} {"":>5} {"":>7} {"":>7}  {"closed " + time.strftime("%m-%d %H:%M", time.localtime(a["end"])):<18} {who}')
    for x in view['vendors_without_level']:
        lines.append(f'{x["vendor"]:<22} level unknown: {x["why"]}')
    return '\n'.join(lines)


def main(argv):
    closed = int(argv[argv.index('--closed') + 1]) if '--closed' in argv else 0
    view = build(closed=max(3, closed))
    print(json.dumps(view, ensure_ascii=False, indent=1) if '--json' in argv else table(view, closed))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
