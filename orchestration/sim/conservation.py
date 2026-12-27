#!/usr/bin/env python3
"""Conservation checks: maintainer-only, read-only, stdlib, no model calls. What each balance means: docs/conservation.md.

  python3 orchestration/sim/conservation.py [report] [--from ISO] [--to ISO] [--state DIR] [--backlog tasks.json]
  python3 orchestration/sim/conservation.py daily [--state DIR]   # yesterday (Taipei), once; writes <state>/conservation/
Balances: flow (cards in - out = change in present, per status), ledger (total = priced steps), mothership
(total_with_children = own + children), time (lead = steps + waiting + parked + blocked + residual). Quota is left out.
"""
import argparse, json, os, sys, tempfile, time
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.realpath(__file__))
if os.path.dirname(HERE) not in sys.path:      # orchestration/ only: sim/ on sys.path would shadow orchestration/metrics.py
    sys.path.append(os.path.dirname(HERE))
import importlib.util, paths  # noqa: E402
_spec = importlib.util.spec_from_file_location('sim_deck_for_conservation', os.path.join(HERE, 'deck.py'))
_deck = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_deck)
_json, _jsonl, _ts = _deck._json, _deck._jsonl, _deck._ts

USD_TOL = 0.005
TIME_TOL_S = 60
TZ = timezone(timedelta(hours=8))
UNPARK = ('rescue', 'resume')
UNBLOCK = ('unblocked', 'manual-unblock')
WAIT_STEPS = ('confirm', 'widen-wait')


def _num(v):
    return None if isinstance(v, bool) or not isinstance(v, (int, float)) else v


def _pct(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(p * len(v)))] if v else None


def flow(events, t0, t1, snapshot=None):
    """{'stages': {status: {in, out, start, end, balance}}, 'imbalances': [...]}; balance = (in - out) - (end - start)."""
    by = {}
    for e in events:
        if e.get('field') == 'status' and e.get('id') and _ts(e.get('ts')) is not None:
            by.setdefault(e['id'], []).append((_ts(e['ts']), e.get('from'), e.get('to')))
    snap_ts = _ts(snapshot.get('ts')) if isinstance(snapshot, dict) and 'cards' in snapshot else None
    cards = ((snapshot['cards'] if isinstance(snapshot.get('cards'), dict) else None)
             if isinstance(snapshot, dict) and 'cards' in snapshot else (snapshot if isinstance(snapshot, dict) else None))
    st, bad, sids = {}, [], {}

    def row(s):
        return st.setdefault(str(s), {'in': 0, 'out': 0, 'start': 0, 'end': 0})

    def at(evs, t):
        last = [x for x in evs if x[0] < t]
        return last[-1][2] if last else evs[0][1]

    def snap_s(cid):
        c = cards.get(cid)
        return c.get('status') if isinstance(c, dict) else c

    for cid in sorted(set(by) | set(cards or ())):
        evs = sorted(by.get(cid, ()), key=lambda x: x[0])
        if not evs:
            s = snap_s(cid)
            if s is not None:
                row(s)['start'] += 1
                row(s)['end'] += 1
            continue
        s0, s1 = at(evs, t0), at(evs, t1)
        prev = None
        for ts, a, b in evs:
            if t0 <= ts < t1:
                if a is not None:
                    row(a)['out'] += 1
                if b is not None:
                    row(b)['in'] += 1
                if prev is not None and a != prev[2]:
                    bad.append({'check': 'flow', 'id': cid, 'expected_from': prev[2], 'from': a})
                    for x in (prev[2], a):
                        if x is not None:
                            sids.setdefault(str(x), set()).add(cid)
            prev = (ts, a, b)
        if cards is not None:
            ss = snap_s(cid)
            upto = [x for x in evs if snap_ts is None or x[0] <= snap_ts]
            es = upto[-1][2] if upto else evs[0][1]
            if es != ss:
                bad.append({'check': 'flow', 'id': cid, 'expected_status': es, 'snapshot': ss})
                if (snap_ts is None or snap_ts >= t1) and not any(x[0] >= t1 for x in evs):
                    s1 = ss
                    for x in (es, ss):
                        if x is not None:
                            sids.setdefault(str(x), set()).add(cid)
        for a, b in ((s0, 'start'), (s1, 'end')):
            if a is not None:
                row(a)[b] += 1
    for s, r in st.items():
        r['balance'] = (r['in'] - r['out']) - (r['end'] - r['start'])
    out = [{'check': 'flow', 'stage': s, 'balance': r['balance'], 'ids': sorted(sids.get(s, ()))}
           for s, r in sorted(st.items()) if r['balance']]
    return {'stages': dict(sorted(st.items())), 'imbalances': out + bad}


def priced(ledger):
    return sum(_num(s.get('equiv_usd')) or 0 for s in (ledger or {}).get('steps') or [] if isinstance(s, dict))


def ledger_check(qid, led, tol=USD_TOL):
    total, out = _num(led.get('equiv_usd_total')) or 0, []
    by = sum(_num(v) or 0 for v in (led.get('equiv_usd_by_provider') or {}).values())
    for what, v in (('steps', priced(led)), ('by_provider', by)):
        if abs(total - v) > tol:
            out.append({'check': 'ledger', 'id': qid, 'total': round(total, 4), what: round(v, 4)})
    return out


def _unpriced_child(led):
    if not isinstance(led, dict) or _num(led.get('equiv_usd_total')) is None:
        return True
    return bool(led.get('unpriced')) or any(isinstance(s, dict) and _num(s.get('equiv_usd')) is None for s in led.get('steps') or [])


def mothership_check(qid, run, led, ledgers, shown=None, tol=USD_TOL):
    """own priced steps + children's priced steps vs the stored and the shown total_with_children."""
    kids = [k for k in run.get('children') or [] if isinstance(k, str)]
    unpriced = [k for k in kids if _unpriced_child(ledgers.get(k))]
    expect = priced(led) + sum(priced(ledgers[k]) for k in kids
                               if isinstance(ledgers.get(k), dict) and _num(ledgers[k].get('equiv_usd_total')) is not None)
    res = {'id': qid, 'expected': round(expect, 4), 'children': len(kids), 'unpriced_children': unpriced}
    bad = [{'check': 'mothership', 'id': qid, 'which': w, 'total': round(v, 4), 'expected': round(expect, 4)}
           for w, v in (('stored', _num(led.get('total_with_children'))), ('shown', shown)) if v is not None and abs(v - expect) > tol]
    return res, bad


def closed_at(run):
    ts = [_ts(s.get('ended')) for s in run.get('stages') or [] if isinstance(s, dict)]
    ts += [_ts(h.get('ts')) for h in run.get('history') or [] if isinstance(h, dict)]
    ts = [t for t in ts if t is not None]
    return max(ts) if ts else None


def _intervals(hist, opens, closes, end):
    ivs, since = [], None
    for h in hist:
        ev, ts = h.get('event'), _ts(h.get('ts'))
        if ts is None:
            continue
        if ev in opens and since is None:
            since = ts
        elif ev in closes and since is not None:
            if ts > since:
                ivs.append((since, ts))
            since = None
    if since is not None and end > since:
        ivs.append((since, end))
    return ivs


def _merge(ivs):
    out = []
    for a, b in sorted(ivs):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _dur(ivs):
    return sum(b - a for a, b in ivs)


def _stage_s(s, blk_ivs):
    sec = _num(s.get('seconds')) or 0
    if s.get('step') not in WAIT_STEPS or not blk_ivs or not sec:
        return sec
    b, a = _ts(s.get('ended')), _ts(s.get('started'))
    if a is None and b is not None:
        a = b - sec
    if a is None or b is None:
        return sec
    return max(0, sec - sum(max(0, min(b, y) - max(a, x)) for x, y in blk_ivs))


def time_parts(run, arrival):
    """{lead, steps, waiting, parked, blocked, residual} in seconds, or None without start / close."""
    start, end = _ts(run.get('started')), closed_at(run)
    if start is None or end is None:
        return None
    arrival = min(arrival if arrival is not None else start, start)
    hist = sorted((h for h in run.get('history') or [] if isinstance(h, dict)), key=lambda h: _ts(h.get('ts')) or 0)
    ow_ivs = _intervals(hist, ('owner-wait',), ('owner-answered',), end)
    bl_ivs = _intervals(hist, ('blocked',), UNBLOCK, end)
    blk_ivs = _merge(ow_ivs + bl_ivs)
    rec_bl = sum(_num(v) or 0 for v in (run.get('blocked_seconds') or {}).values()) if isinstance(run.get('blocked_seconds'), dict) else 0
    p = {'lead': end - arrival, 'waiting': start - arrival,
         'steps': sum(_stage_s(s, blk_ivs) for s in run.get('stages') or [] if isinstance(s, dict)),
         'parked': _dur(_intervals(hist, ('park',), UNPARK, end)),
         'blocked': _dur(blk_ivs) + max(0, rec_bl - _dur(bl_ivs))}
    p['residual'] = p['lead'] - p['steps'] - p['waiting'] - p['parked'] - p['blocked']
    return p


def time_check(runs, arrivals, t0, t1, tol=TIME_TOL_S):
    res, bad = [], []
    for run in runs:
        if run.get('_where') != 'done' or not (t0 <= (closed_at(run) or -1) < t1):
            continue
        p = time_parts(run, arrivals.get(run['id']))
        if p is None:
            continue
        res.append(p['residual'])
        if p['residual'] < -tol:
            bad.append({'check': 'time', 'id': run['id'], **p})
    return {'quests': len(res), 'residual_p50_s': _pct(res, 0.5), 'residual_p95_s': _pct(res, 0.95)}, bad


def load(state, backlog=None):
    runs = []
    for where in ('done', 'parked'):
        d = os.path.join(state, 'quest-runs', where)
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            r = _json(os.path.join(d, n)) if n.endswith('.json') else None
            if isinstance(r, dict):
                runs.append({**r, 'id': r.get('id') or n[:-5], '_where': where})
    events = _jsonl(os.path.join(state, 'quest-events.jsonl'))
    ledgers = {e['id']: e['ledger'] for e in events                       # append-only: the last row wins
               if e.get('field') == 'ledger' and e.get('id') and isinstance(e.get('ledger'), dict)}
    bl = _json(backlog or os.path.join(paths.CORE, 'backlog', 'tasks.json'))
    tasks = bl.get('tasks', []) if isinstance(bl, dict) else []
    ev_arr = {}
    for e in events:
        if e.get('field') == 'status' and e.get('id') and (ts := _ts(e.get('ts'))) is not None:
            ev_arr[e['id']] = min(ts, ev_arr.get(e['id'], ts))
    arrivals = {**ev_arr, **{t['id']: ts for t in tasks if isinstance(t, dict) and t.get('id') and (ts := _ts(t.get('added'))) is not None}}
    snap = _json(os.path.join(state, 'quest-snapshot.json'))
    snap = snap if isinstance(snap, dict) and isinstance(snap.get('cards'), dict) else None
    return runs, events, ledgers, arrivals, snap


def report(state, t0, t1, backlog=None):
    import quest_ledger
    runs, events, ledgers, arrivals, snap = load(state, backlog)
    fl, moms = flow(events, t0, t1, snap), []
    closed = [q for q, led in ledgers.items() if t0 <= (_num(led.get('until')) or -1) < t1]
    bad = fl['imbalances'] + [i for q in closed for i in ledger_check(q, ledgers[q])]
    for run in runs:
        if not (t0 <= (closed_at(run) or -1) < t1) or not (isinstance(run.get('children'), list) or any(
                isinstance(h, dict) and h.get('event') == 'plan-launch' for h in run.get('history') or [])):
            continue
        led = run['ledger'] if isinstance(run.get('ledger'), dict) else ledgers.get(run['id'])
        if not isinstance(led, dict):
            continue
        wv = quest_ledger.with_children(led, run, state) or {}
        view = _num(wv.get('total_with_children'))
        if view is None:
            view = _num(wv.get('equiv_usd_total')) or 0.0
        m, b = mothership_check(run['id'], run, led, ledgers, view)
        moms.append(m)
        bad += b
    tm, tb = time_check(runs, arrivals, t0, t1)
    return {'v': 1, 'from': int(t0), 'to': int(t1), 'tolerance': {'usd': USD_TOL, 'time_s': TIME_TOL_S},
            'flow': fl['stages'], 'ledgers_checked': len(closed), 'motherships': moms, 'time': tm,
            'imbalances': bad + tb}


def day_range(now):
    start = (int(now) + 28800) // 86400 * 86400 - 28800
    return start - 86400, start


def daily(now=None, state=None, backlog=None):
    """Yesterday (Taipei) once: <state>/conservation/<day>.json; one line in conservation-notes.jsonl only on imbalance."""
    now, state = time.time() if now is None else now, state or paths.STATE
    t0, t1 = day_range(now)
    day = datetime.fromtimestamp(t0, TZ).strftime('%Y-%m-%d')
    out = os.path.join(state, 'conservation', f'{day}.json')
    if os.path.exists(out):
        return None
    rep = report(state, t0, t1, backlog)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(out), prefix=f'.{day}.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(rep, f, ensure_ascii=False, indent=1)
        try:
            os.link(tmp, out)
        except FileExistsError:
            return None
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
    if rep['imbalances']:
        with open(os.path.join(state, 'conservation-notes.jsonl'), 'a', encoding='utf-8') as f:
            f.write(json.dumps({'ts': int(now), 'day': day, 'imbalances': len(rep['imbalances']), 'report': out,
                                'ids': sorted({i['id'] for i in rep['imbalances'] if i.get('id')})[:50]}) + '\n')
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description='conservation checks (maintainer-only, read-only)')
    ap.add_argument('cmd', nargs='?', choices=('report', 'daily'), default='report')
    for flag, dest in (('--from', 't0'), ('--to', 't1'), ('--state', 'state'), ('--backlog', 'backlog')):
        ap.add_argument(flag, dest=dest)
    a = ap.parse_args(argv)
    state = a.state or paths.STATE
    if a.cmd == 'daily':
        print(daily(state=state, backlog=a.backlog) or 'already done today')
        return 0
    d0, d1 = day_range(time.time()) if not (a.t0 and a.t1) else (None, None)
    t0, t1 = _ts(a.t0) if a.t0 else d0, _ts(a.t1) if a.t1 else d1
    if t0 is None or t1 is None:
        print('invalid --from/--to timestamp', file=sys.stderr)
        return 2
    rep = report(state, t0, t1, a.backlog)
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    return 1 if rep['imbalances'] else 0


if __name__ == '__main__':
    sys.exit(main())
