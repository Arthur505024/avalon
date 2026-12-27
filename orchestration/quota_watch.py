#!/usr/bin/env python3
"""Looks for signs that our picture of the quota is wrong. Reads state files only.
  A estimate_absurd     impossible numbers in estimates.json (a cost of 177502%), which others would use
  B top_quota_unpicked  the vendor with most quota is never chosen (picks.jsonl, written by decide)
  C stale_after_reset   a window was reset, but its reading is older than that
  D cannot_burn_dry     before a planned reset by hand, dispatch would stop below press_when_used_pct
  E unscheduled_reset   a window was reset before its time. Information only: the cause cannot be read, so it is always 'unknown'.
                        unscheduled_resets() finds them in quota-history, record_resets() keeps them in quota-resets.jsonl, because the history is
                        cut.
                        Only when resets_at was more than 15 minutes away and used fell by 3 points or more; a later resets_at alone does not
                        count.
findings(now=None) -> [{'key','level','text'}]. A and C are 'bad' (C is 'warn' for the window of a model), B and D 'warn', E 'info'.
  quota_watch.py       print the findings, or ok
"""
import datetime, json, os, sys, time

import paths

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = paths.STATE
POLICY = f'{HERE}/policy.json'
DISPATCH = os.path.join(os.path.dirname(HERE), 'skills', 'dispatch', 'dispatch')
PICK_HOURS, PICK_MIN = 6, 5          # B: look at so many hours, with at least so many choices
# C: counts only some minutes after resets_at without a new reading. dispatch who reads the quota at least every 25 minutes; with quiet hours
# (trading_window in the environment settings) reading also pauses, so with some room 45 minutes without a reading are normal.
STALE_MIN = 45
COST_WINDOWS = ('5h', 'week', 'fable_week')   # A: keys in costs that are a % of a window
RESETS = f'{STATE}/quota-resets.jsonl'      # E: the recorded resets (tests replace it)
RESET_DROP = 3                      # E: used must fall by so many points
RESET_SOON_S = 900                  # E: the old resets_at must be so many seconds away
RESET_INFO_H = 72                   # E: hours that findings looks back
TZ8 = datetime.timezone(datetime.timedelta(hours=8))
DISPATCH_WEEK_STOP = 95            # D: the weekly limit when dispatch has no block_threshold


def _rjson(name, default=None):
    try:
        with open(name if os.path.isabs(name) else f'{STATE}/{name}') as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def estimate_absurd():
    """A: a cost above 100 or below 0; in a trusted window band >= rate or > 3 * rate; rate above 100."""
    est = _rjson('estimates.json')
    if not isinstance(est, dict):
        return []
    bad = []
    # Skip bad data piece by piece: whatever has the wrong type is left out, the rest is still checked
    pools = est.get('pools')
    for pid, pool in (pools.items() if isinstance(pools, dict) else ()):
        wins = pool.get('windows') if isinstance(pool, dict) else None
        for wn, w in (wins.items() if isinstance(wins, dict) else ()):
            if not isinstance(w, dict):
                continue
            rate, band = w.get('rate'), w.get('band')
            if not _num(rate):
                continue
            if rate > 100:
                bad.append(f'{pid} {wn} rate {rate:g}%/100k (over 100)')
            elif w.get('status') in ('ok', 'shifted') and _num(band) and (band >= rate or band > 3 * rate):
                bad.append(f'{pid} {wn} rate {rate:g}±{band:g} %/100k (band swallows the rate)')
    costs = est.get('costs')
    for key, c in (costs.items() if isinstance(costs, dict) else ()):
        if not isinstance(c, dict):
            continue
        for wn in COST_WINDOWS:         # only these; units, tokens and n are large by nature
            v = c.get(wn)
            if not isinstance(v, list):
                continue
            if any(_num(x) and (x > 100 or x < 0) for x in v):
                bad.append(f'cost {key} {wn} {v} (outside 0-100%)')
    try:                                # with those of estimate.sanity(), if it exists
        sys.path.insert(0, HERE)
        import estimate
        fn = getattr(estimate, 'sanity', None)
        if callable(fn):
            extra = fn(est)
            bad += [str(x) for x in (extra or []) if str(x) not in bad]
    except Exception:
        pass
    if not bad:
        return []
    return [{'key': 'estimate_absurd', 'level': 'bad',
             'text': f'{len(bad)} absurd estimate(s): ' + '; '.join(bad[:3]) + (' …' if len(bad) > 3 else '')}]


def top_quota_unpicked(now):
    """B: at least PICK_MIN choices in the last PICK_HOURS hours, and the vendor in top_need was never chosen and always in skipped."""
    rows = []
    try:
        with open(f'{STATE}/picks.jsonl') as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                # Previews of the site and routine checks are in picks.jsonl too; rows with source 'preview' do not count. If a preview would
                # choose the vendor, the rules do not skip it, and that is what we look for
                if isinstance(r, dict) and r.get('source') != 'preview' and _num(r.get('ts')) \
                        and now - PICK_HOURS * 3600 <= r['ts'] <= now and r.get('top_need'):
                    rows.append(r)
    except OSError:
        return []
    if len(rows) < PICK_MIN:
        return []
    out = []
    for agent in sorted({r['top_need'] for r in rows}):
        mine = [r for r in rows if r['top_need'] == agent]
        if len(mine) < PICK_MIN or any(r.get('chosen') == agent for r in rows):
            continue                    # chosen once, in any row: fine. The reasons below come from mine only
        # Only rows that give a reason for this vendor; one where it was excluded, or without a dict, neither counts nor clears it
        reasons = [str(r['skipped'][agent]) for r in mine
                   if isinstance(r.get('skipped'), dict) and r['skipped'].get(agent)]
        if len(reasons) < PICK_MIN:
            continue
        top = max(set(reasons), key=reasons.count)
        out.append({'key': 'top_quota_unpicked', 'level': 'warn',
                    'text': f'{agent} has the most quota to burn but was never picked in {len(reasons)} picks over {PICK_HOURS} h; '
                            f'most common skip reason: {top[:80]}'})
    return out


def stale_after_reset(now):
    """C: resets_at passed more than STALE_MIN minutes ago, and the reading (checked_at of the window, else of the vendor) is older than that."""
    out = []
    for x in (_rjson('roster.json') or {}).get('agents') or []:
        q = x.get('quota') or {}
        for w in q.get('windows') or []:
            reset = w.get('resets_at')
            if w.get('group') == 'other' or not _num(reset) or now - reset <= STALE_MIN * 60:
                continue
            read = w.get('checked_at') if _num(w.get('checked_at')) else q.get('checked_at')
            if _num(read) and read < reset:
                # The window of a model (such as fable_week) is read only when that model is used, so this is a warning; for others a failure
                out.append({'key': 'stale_after_reset', 'level': 'warn' if w.get('model') else 'bad',
                            'text': f'{x.get("agent")} {w.get("name")} reset {int((now - reset) // 60)} min ago '
                                    f'but the reading is from before it ({w.get("used_pct")}% used)'})
    return out


def cannot_burn_dry(now):
    """D: dispatch stops at a lower used% than press_when_used_pct of a planned reset: part of what the reset brings back is lost."""
    try:
        sys.path.insert(0, HERE)
        import decide
        reset = next((w.get('resets_at') for x in (_rjson('roster.json') or {}).get('agents') or [] if x.get('agent') == 'claude'
                      for w in (x.get('quota') or {}).get('windows') or [] if w.get('name') == 'week'), None)
        plan = decide.planned_refill('claude', reset, now, f'{STATE}/claude-resets.json')
        if not plan:
            return []
        pol = _rjson(POLICY) or {}
        try:                            # old versions of keep have no argument plan
            k = decide.keep(pol, 'claude', reset, now, 'week', plan=plan)
        except TypeError:
            k = decide.keep(pol, 'claude', reset, now, 'week')
    except Exception:
        return []
    try:
        with open(DISPATCH, encoding='utf-8') as f:
            has_fn = 'def block_threshold(' in f.read()
    except OSError:
        has_fn = False
    inner = 100 - k['reserve'] - k['floor']
    stop = inner if has_fn else min(DISPATCH_WEEK_STOP, inner)
    press = plan['press_when_used_pct']
    if stop >= press - 1:
        return []
    src = 'dispatch refusal follows block_threshold; ' if has_fn else f'dispatch refuses at {DISPATCH_WEEK_STOP}%; '
    return [{'key': 'cannot_burn_dry', 'level': 'warn',
             'text': f'Auto work stops at about {stop:.0f}% used, but the plan presses the reset at {press:g}%: '
                     f'about {press - stop:.0f}% would be wasted ({src}keep reserve {k["reserve"]:g}% + floor {k["floor"]:g}%)'}]


def unscheduled_resets(rows):
    """E: for each (pool, window), compare neighbouring readings: resets_at was more than 15 minutes away, but used fell by RESET_DROP or more.
    A pure function; bad rows are skipped. cause is always 'unknown'."""
    groups = {}
    for r in rows or ():
        if isinstance(r, dict) and _num(r.get('ts')) and _num(r.get('used')) and isinstance(r.get('pool'), str) and isinstance(r.get('window'), str):
            groups.setdefault((r['pool'], r['window']), []).append(r)
    out = []
    for (pool, win), rs in groups.items():
        rs.sort(key=lambda r: r['ts'])
        for prev, cur in zip(rs, rs[1:]):
            due = prev.get('resets_at')
            if not _num(due) or due <= 0 or due <= cur['ts'] + RESET_SOON_S or prev['used'] - cur['used'] < RESET_DROP:
                continue
            new = cur.get('resets_at')
            out.append({'pool': pool, 'agent': cur.get('agent'), 'window': win, 'ts': int(cur['ts']), 'prev_ts': int(prev['ts']),
                        'used_before': prev['used'], 'used_after': cur['used'], 'old_resets_at': due,
                        'new_resets_at': new if _num(new) else None, 'cause': 'unknown'})
    out.sort(key=lambda e: e['ts'])
    return out


def _ekey(e):
    return f'{e.get("pool")}|{e.get("window")}|{e.get("ts")}'


def _read_events():
    out = []
    try:
        with open(RESETS) as f:
            for l in f:
                try:
                    e = json.loads(l)
                except ValueError:
                    continue
                if isinstance(e, dict) and _num(e.get('ts')):
                    out.append(e)
    except OSError:
        pass
    return out


def record_resets(rows=None):
    """Look through quota-history and add new events (by pool|window|ts) to RESETS (600). Returns the new ones."""
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import estimate
    if rows is None:
        rows = estimate.read_jsonl(estimate.HISTORY)
    seen = {_ekey(e) for e in _read_events()}
    new = [e for e in unscheduled_resets(rows) if _ekey(e) not in seen]
    estimate.append(RESETS, new)
    return new


def recent_resets(now, hours=RESET_INFO_H):
    """Events of the last hours, newest first, from the file; without a file, from the history."""
    evs = _read_events()
    if not evs and not os.path.exists(RESETS):
        try:
            if HERE not in sys.path:
                sys.path.insert(0, HERE)
            import estimate
            evs = unscheduled_resets(estimate.read_jsonl(estimate.HISTORY))
        except Exception:
            evs = []
    seen, out = set(), []
    for e in evs:
        if now - hours * 3600 <= e['ts'] <= now and _ekey(e) not in seen:
            seen.add(_ekey(e))
            out.append(e)
    return sorted(out, key=lambda e: -e['ts'])


def _fmt_t(ts):
    return datetime.datetime.fromtimestamp(ts, TZ8).strftime('%m/%d %H:%M') if _num(ts) else '?'


def reset_text(e):
    who = e.get('agent') or str(e.get('pool', '')).split('@')[0]
    return (f'{who} {e.get("window")} reset early {_fmt_t(e.get("ts"))} ({e.get("used_before"):g}% -> {e.get("used_after"):g}%, '
            f'was due {_fmt_t(e.get("old_resets_at"))}, now {_fmt_t(e.get("new_resets_at"))}; cause {e.get("cause", "unknown")})')


def unscheduled_reset(now):
    out = []
    for e in recent_resets(now):
        try:
            out.append({'key': 'unscheduled_reset', 'level': 'info', 'text': reset_text(e)})
        except (TypeError, ValueError):
            continue
    return out


def findings(now=None):
    now = now or time.time()
    out = []
    for fn in (lambda: estimate_absurd(), lambda: top_quota_unpicked(now), lambda: stale_after_reset(now), lambda: cannot_burn_dry(now),
               lambda: unscheduled_reset(now)):
        try:
            out += fn()
        except Exception:               # one broken check must not stop the others
            pass
    return out


if __name__ == '__main__':
    fs = findings()
    for f in fs:
        print(f'{f["level"]:4} {f["key"]}: {f["text"]}')
    print('' if fs else 'ok')
