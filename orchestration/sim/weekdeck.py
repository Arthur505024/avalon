#!/usr/bin/env python3
"""Read-only week decks. Each card keeps its recorded step order, working seconds and last eligible period
before it started. The replay supplies waits and uses rescue delays and quota data measured before the week.
"""
import collections, json, os, statistics
from datetime import datetime, timezone

HOUR, DAY, WEEK = 3600, 86400, 7 * 86400
LIVE = ('P0', 'P1')
IDLE_ON = ('park', 'owner-wait', 'awaiting-confirmation', 'blocked', 'wait-quota', 'owner-question')          # the card stops working here
IDLE_OFF = ('resume', 'rescue', 'owner-answered', 'confirmed', 'unblocked', 'manual-unblock', 'launch', 'owner-choice', 'scope-ok', 'final-start', 'accepted',
            'built', 'tests-ok', 'retry', 'merged', 'done')
WAITS = {'park': 'park', 'owner-wait': 'confirm', 'awaiting-confirmation': 'confirm', 'owner-question': 'owner'}   # idle periods the sim must produce itself
SILENT = ('review-switch',)
BY_HAND = ('merged', 'merged_by_override', 'merged_by_avalon_review', 'relanded_by_avalon')     # closed_as of a card that a person or avalon merged
NO_SLOT = ('reused', 'elsewhere')          # detail of a test step that took no test slot here: result of the same tree reused, or run on GitHub
SUITES = ('test', 'retest', 'verify', 'final', 'deploy-tests')


def _ts(s):
    """Epoch seconds of an ISO time; quest-events.jsonl writes the host's own offset, a time without one is UTC."""
    d = datetime.fromisoformat(s)
    return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())


def _rows(path):
    try:
        with open(path, encoding='utf-8') as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    yield r
    except OSError:
        return


def _hand_merge(run, closed, until):
    """Add what the runner did not write for a merge made by hand: the merge, and the finish. Some of these runs have a finish event
    but no merge. A merge recorded after the last park is this same merge, so it is not added again."""
    h, parked = run['history'], last(run, 'park') or run['started']
    done = next((x for x in h if x['event'] == 'done' and x['ts'] >= parked), None)
    at = min(t for t in (closed, done and done['ts'], float('inf')) if t is not None)
    if not run['started'] <= at < until:
        return
    for event in ('merged', 'done'):
        known = [x for x in h if x['event'] == event and x['ts'] >= parked]
        for x in known:
            x['manual'] = True
        if not known:
            h.append({'ts': at, 'event': event, 'manual': True})
    h.sort(key=lambda x: (x['ts'], x['event'] == 'done'))          # the merge comes before a finish of the same second


def load(state, backlog, until=None):
    """Everything the two functions below need. `until`: drop every record at or after this time (hold-out guard:
    runs that started later are not read at all, later events of older runs are cut, a step under way
    then counts up to it). The command reads up to now for every week, so a week says the same alone or beside others."""
    until = until or float('inf')
    runs = []
    logs = os.path.join(state, 'quest-runs', 'logs')
    for where in ('done', 'parked', ''):
        d = os.path.join(state, 'quest-runs', where)
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            if not n.endswith('.json'):
                continue
            try:
                with open(os.path.join(d, n), encoding='utf-8') as f:
                    r = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(r, dict) or not isinstance(r.get('started'), (int, float)) or r['started'] >= until:
                continue
            r.setdefault('id', n[:-5])
            r['history'] = sorted((h for h in r.get('history') or [] if h.get('event') and h.get('ts') and h['ts'] < until), key=lambda h: h['ts'])
            r['closed'] = None
            r['stages'] = [{**s, 'ended': min(s['ended'], until)} for s in r.get('stages') or [] if s.get('started') and s.get('ended') and s['started'] < until]
            for s in r['stages']:
                if s['step'] in ('test', 'verify') and isinstance(s.get('log'), str) and s['log']:
                    log = os.path.join(logs, os.path.basename(s['log']))
                    # A split run can have an elsewhere marker on its local portion too.
                    s['elsewhere'] = os.path.isfile(log + '.elsewhere') and not os.path.isfile(os.path.splitext(log)[0] + '.select.json')
            runs.append(r)
    flips = collections.defaultdict(list)
    for e in _rows(os.path.join(state, 'quest-events.jsonl')):
        if e.get('field') in ('status', 'priority') and _ts(e['ts']) < until:
            flips[e['id']].append((_ts(e['ts']), e['field'], e.get('from'), e.get('to')))
    quota = [q for q in _rows(os.path.join(state, 'quota-history.jsonl'))
             if q.get('window') in ('5h', 'week') and isinstance(q.get('used'), (int, float)) and q['ts'] < until]
    with open(backlog, encoding='utf-8') as f:
        cards = {t['id']: t for t in json.load(f).get('tasks', []) if t.get('id')}
    for r in runs:
        r['closed'] = next((t for t, fld, _, to in reversed(flips.get(r['id'], ())) if fld == 'status' and to == 'done' and t >= r['started']), None)
        card = cards.get(r['id'], {})
        if card.get('closed_as') in BY_HAND:
            _hand_merge(r, card.get('closed_at') or r['closed'], until)
    return {'runs': runs, 'flips': flips, 'quota': quota, 'cards': cards}


def idle_periods(run):
    """[(from, to, kind, cause)] when the run was not working and gave its slot back. to None = still idle at the end."""
    out, open_ = [], None
    for h in run['history']:
        e = h['event']
        if open_ and e in IDLE_OFF and not h.get('manual'):          # a manual close supplies no sample of a rescue or answer
            out.append((open_[0], h['ts'], open_[1], open_[2]))
            open_ = None
        if not open_ and e in IDLE_ON:
            open_ = (h['ts'], WAITS.get(e, 'quota'), h.get('cause') or 'other')
    return out + ([(open_[0], None, open_[1], open_[2])] if open_ else [])


def _own(a, b, idle):
    """Seconds of a..b minus the idle periods inside it."""
    return max(0, b - a - sum(max(0, min(b, y or b) - max(a, x)) for x, y, _, _ in idle))


def _from_history(run):
    """Steps of a run closed before stage records existed (before 2026-12-06): pairs of history events."""
    out, h = [], run['history']
    pair = {'launch': 'build', 'scope-ok': 'test', 'refresh': 'test', 'merged': 'verify', 'plan-launch': 'plan', 'final-launch': 'final', 'tests-ok': 'review'}
    skip = ('reviewer', 'matrix', 'crew', 'fixed-reserve', 'followup-opened', 'followup-failed', 'verify-skipped')
    h = [x for x in h if x['event'] not in skip]
    for a, b in zip(h, h[1:]):
        s = pair.get(a['event'])
        if (s == 'review' and b['event'] == 'merged') or a.get('manual'):
            continue                                  # tests-ok after the refresh: straight to merge
        if s:
            out.append((a['ts'], b['ts'], s, b['event']))
    return out


def _reused(run, stages):
    """Starts of the checks on main that ran nothing: the first one that ends after a 'verify-skipped', unless the tests were started after all."""
    out = set()
    for h in run['history']:
        if h['event'] == 'verify-skipped':
            a = next((a for a, b, s, _ in stages if s == 'verify' and b > h['ts']), None)
            if a is not None and not any(x['event'] == 'verify-relaunch' and h['ts'] <= x['ts'] <= a for x in run['history']):
                out.add(a)
    return out


def _repeats(run, stages):
    """Starts of the tests repeated because main was merged into the branch: tested since the last build, then synced, then this test."""
    sync = [h['ts'] for h in run['history'] if h['event'] in ('refresh', 'sync-main')] + [a for a, _, s, o in stages if s == 'refresh' and o == 'ok']
    out, built = set(), 0
    for a, b, s, _ in stages:
        if s == 'build':
            built = b
        elif s == 'test' and any(x[2] == 'test' and built <= x[0] < x[1] <= t <= a for t in sync for x in stages):
            out.add(a)
    return out


def work(run):
    """[(started, ended, step, own seconds, detail)] in real order: the steps with a cost of their own, the idle
    periods the sim must produce ('park', 'confirm', 'owner'; seconds = 0) and 'merged' markers."""
    idle, out = idle_periods(run), []
    st = [(s['started'], s['ended'], s['step'], s.get('outcome')) for s in run['stages']] or _from_history(run)
    reused, repeats = _reused(run, st), _repeats(run, st)
    away = {(s['step'], s['started']) for s in run['stages'] if s.get('elsewhere') or s['step'] == 'test'
            and (s.get('log', '') is None or '.review.' in os.path.basename(s.get('log', '')))}
    asked = None
    for h in run['history']:                          # a reviewer that says nothing for 8+ min is replaced; its time is in no stage record
        if h['event'] in ('tests-ok', 'reviewer', 'review-relaunch') and asked is None:
            asked = h['ts']
        elif h['event'] in SILENT and asked is not None:
            out.append((asked, h['ts'], 'silent', _own(asked, h['ts'], idle), None))
            asked = h['ts']
        elif h['event'] in ('accepted', 'retry', 'park', 'escalate', 'launch', 'merged'):
            asked = None
    for a, b, step, o in st:
        if step in ('build', 'plan', 'test', 'review', 'verify', 'deploy', 'final', 'post') and o != 'skipped':
            if step == 'verify' and a in reused:
                o = 'reused'
            elif (step, a) in away:
                o = 'elsewhere'
            step = 'silent' if step == 'review' and o == 'fail' else 'retest' if step == 'test' and a in repeats else step
            out.append((a, b, step, _own(a, b, idle), o))
        elif step == 'children':
            out.append((a, b, 'children', 0, o))
    launched = None
    for h in run['history']:
        if h['event'] == 'deploy-tests':
            launched = h['ts']
        elif h['event'] in ('deploy-tests-ok', 'park') and launched:
            out.append((launched, h['ts'], 'deploy-tests', h['ts'] - launched, 'ok'))
            launched = None
        elif h['event'] == 'merged':
            out.append((h['ts'], h['ts'], 'merge', 0, 'ok'))
    out += [(a, b, k, 0, c) for a, b, k, c in idle if k != 'quota']
    rank = {'merge': 0, 'verify': 1, 'park': 9, 'confirm': 2, 'owner': 9}
    return sorted(out, key=lambda w: (w[0], rank.get(w[2], 5)))


def last(run, event, t1=float('inf')):
    """Time of the last such event before t1; none before it: of the last one at all, or None."""
    ts = [h['ts'] for h in run['history'] if h['event'] == event]
    return ([t for t in ts if t < t1] or ts or [None])[-1]


def finished_at(run):
    """When the run gave its slot back for good: finished ('done'), or closed by hand. None: still open in the records."""
    return last(run, 'done') or run.get('closed')


def _was(flips, card, t):
    """(status, priority) of a card just before t, replayed from its recorded changes."""
    st, pr = None, card.get('priority')
    first = next((x for x in flips if x[1] == 'priority'), None)
    pr = first[2] if first else pr
    for ts, field, _, to in flips:
        if ts >= t:
            break
        st, pr = (to, pr) if field == 'status' else (st, to)
    return st, pr


def eligible(flips, card, started):
    """Start of the last period before `started` in which the card was todo with a live priority."""
    since, st, first = None, None, next((x for x in flips if x[1] == 'priority'), None)
    pr = first[2] if first else card.get('priority')
    for ts, field, _, to in flips:
        if ts > started:
            break
        st, pr = (to, pr) if field == 'status' else (st, to)
        ok = st == 'todo' and pr in LIVE
        since = (since or ts) if ok else None
    return min(since, started) if since else started


def _vendor(run):
    v = run.get('built_by') or run.get('crew') or run.get('agent') or 'claude'
    v = v[0] if isinstance(v, (list, tuple)) and v else v
    return str(v).split()[0].split('/')[0]


def usd(run, vendor='claude'):
    return [(s['ts'], s['equiv_usd']) for s in (run.get('ledger') or {}).get('steps') or []
            if s.get('provider') == vendor and isinstance(s.get('equiv_usd'), (int, float)) and s.get('ts')]


def entry(run, rec, t0, t1=float('inf')):
    card = rec['cards'].get(run['id']) or {}
    flips = rec['flips'].get(run['id']) or []
    started, w = run['started'], work(run)
    todo, begun, under_way = w, None, False
    if started < t0:
        idle = next((x for x in idle_periods(run) if x[0] < t0 and (x[1] is None or x[1] > t0)), None)
        left = []
        for a, b, step, own, d in w:
            if a >= t0:
                left.append((a, b, step, own, d))
            elif (b is None or b > t0) and step in ('park', 'confirm', 'owner', 'children'):
                left.append((a, b, step, 0, d))
            elif b is not None and b > t0 and own:
                left.append((a, b, step, _own(t0, b, idle_periods(run)), d))
        m = [h['ts'] for h in run['history'] if h['event'] == 'merged']
        begun = 'parked' if idle and idle[2] == 'park' else 'merged' if m and max(m) < t0 else 'running'
        todo = left
        under_way = bool(left) and left[0][0] < t0 and left[0][3] > 0
    st, pr = _was(flips, card, started + 1)
    spent = usd(run)
    builds = max(1, sum(1 for x in w if x[2] in ('build', 'plan')))
    return {'id': run['id'], 'priority': pr or card.get('priority'), 'grade': run.get('grade') or card.get('grade') or 'dev',
            'vendor': _vendor(run), 'chain': card.get('chain'), 'after': [a for a in card.get('after') or [] if isinstance(a, str)] if not isinstance(card.get('after'), str) else [card['after']],
            'children': [c for c in card.get('children') or [] if isinstance(c, str)],
            'files': [f for f in run.get('files') or [] if isinstance(f, str)],
            'allowed': [p for p in (card.get('contract') or {}).get('allowed_paths') or [] if isinstance(p, str)],
            'arrival_ts': max(t0, eligible(flips, card, started)), 'eligible_ts': eligible(flips, card, started),
            'started_ts': started, 'merged_ts': last(run, 'merged', t1), 'done_ts': last(run, 'done', t1), 'closed_ts': run.get('closed'), 'begun': begun, 'under_way': under_way,
            'merges': [h['ts'] for h in run['history'] if h['event'] == 'merged'],
            'end': 'done' if last(run, 'done') else 'dropped' if run.get('closed') else None,      # None: open, what comes after its steps is not known
            'usd_per_build': round(sum(u for _, u in spent) / builds, 5), 'steps': [[s, round(o), d] for _, _, s, o, d in todo]}


def week(rec, t0, t1):
    """Deck of one week: every run that worked in [t0, t1) or was startable before t1. 'after' keeps only links the
    history confirms (the other card is in the deck and merged before this one really started)."""
    qs = []
    for r in rec['runs']:
        fin = finished_at(r)
        if fin is not None and fin < t0:
            continue
        e = entry(r, rec, t0, t1)
        if e['arrival_ts'] < t1 and (e['steps'] or e['begun'] is None or e['end']):
            qs.append(e)
    by = {q['id']: q for q in qs}
    for q in qs:
        q['after'] = [a for a in q['after'] if a in by and (by[a]['merged_ts'] or 9e18) <= q['started_ts'] + 60]
        q['children'] = [c for c in q['children'] if c in by]
    qs.sort(key=lambda q: (q['arrival_ts'], q['started_ts'], q['id']))
    return {'header': {'t0': t0, 't1': t1, 'quests': len(qs)}, 'quests': qs}


def rises(rec, vendor, window, a, b):
    """[(ts, points)]: how a window filled up in [a, b). Two readers write the history and differ by a point or two, so only
    a new high counts; a drop of more than 5 points is a refill and starts over."""
    out, top = [], None
    for q in sorted((q for q in rec['quota'] if q.get('agent') == vendor and q['window'] == window and a <= q['ts'] < b), key=lambda q: q['ts']):
        if top is not None and q['used'] > top:
            out.append((q['ts'], q['used'] - top))
        top = q['used'] if top is None or q['used'] > top or q['used'] < top - 5 else top
    return out


def burn(rec, t0, vendor='claude', since=None, bin_s=3 * HOUR):
    """What drains a vendor's windows, from records before t0: pct per USD of card work (k) and pct per hour of
    everything else on the account (bg), by least squares over 3-hour bins. The ledger's own quota_delta_pct cannot
    tell the two apart: it is the whole account's change while the card ran. days: bg of each whole day (same order in both windows)."""
    spent = sorted(x for r in rec['runs'] for x in usd(r, vendor) if x[0] < t0)
    out = {}
    if not spent:
        return out
    since = max(since or spent[0][0], t0 - WEEK)          # one weekly cycle: what the owner did two weeks ago says little
    for w in ('5h', 'week'):
        rows, xs, ys, t = rises(rec, vendor, w, since, t0), [], [], since
        while t + bin_s <= t0:
            xs.append(sum(u for a, u in spent if t <= a < t + bin_s))
            ys.append(sum(p for a, p in rows if t <= a < t + bin_s))
            t += bin_s
        if len(xs) < 4:
            continue
        mx, my = statistics.fmean(xs), statistics.fmean(ys)
        sxx = sum((x - mx) ** 2 for x in xs)
        k = max(0.0, sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx) if sxx else 0.0
        out[w] = {'per_usd': round(k, 4), 'bg_per_h': round(max(0.0, my - k * mx) / (bin_s / HOUR), 4), 'bins': len(xs), 'days': []}
        n = round(DAY / bin_s)
        for i in range(0, len(xs) - n + 1, n):            # the owner's days differ a lot: the replay draws whole days
            out[w]['days'].append(round(max(0.0, sum(ys[i:i + n]) - k * sum(xs[i:i + n])) / 24, 4))
    return out


def before(rec, t0, cfg=None):
    """The outside world as known at t0. Every list and number comes from records older than t0."""
    delays, tick, scope = collections.defaultdict(list), [], []
    for r in rec['runs']:
        for a, b, kind, cause in idle_periods(r):
            if a < t0 and b is not None and b < t0 and kind != 'quota':
                delays[kind].append(b - a)
        h = [x for x in r['history'] if x['ts'] < t0]
        for a, b in zip(h, h[1:]):
            if a['event'] == 'built' and b['event'] == 'scope-ok':
                scope.append(b['ts'] - a['ts'])
            if a['event'] == 'accepted' and b['event'] == 'merged' and not b.get('manual'):
                tick.append(b['ts'] - a['ts'])
    start = {}
    for q in rec['quota']:
        if q['ts'] < t0:
            start[(q.get('agent'), q['window'])] = q
    med = lambda v, d: statistics.median(v) if v else d
    return {'t0': t0, 'delays': {k: sorted(v) for k, v in delays.items()}, 'scope_s': med(scope, 60), 'merge_s': med(tick, 60),
            'burn': {'claude': burn(rec, t0)},
            'quota_start': {f'{a}:{w}': {'used': q['used'], 'resets_at': q.get('resets_at')} for (a, w), q in start.items() if a}}


def other_use(rec, t0, t1, per_usd, vendor='claude', bin_s=3 * HOUR):
    """{window: [[from, pct per hour]]}: what the account really burned in [t0, t1) beside the cards, per 3-hour bin
    (reading change minus per_usd x card cost). It is the week's own data: use it only to ask how much of a gap the
    owner's use explains (pipe opts bg='week'), never for a calibration verdict."""
    spent = [x for r in rec['runs'] for x in usd(r, vendor)]
    out = {}
    for w in ('5h', 'week'):
        rows = rises(rec, vendor, w, t0 - bin_s, t1)
        out[w], carry, t = [], 0.0, t0
        while t < t1:
            got = sum(p for a, p in rows if t <= a < t + bin_s) + carry
            mine = per_usd[w] * sum(u for a, u in spent if t <= a < t + bin_s)
            carry = min(0.0, got - mine)                  # a card's cost is booked at its start, the reading moves later
            out[w].append([t, max(0.0, got - mine) / (bin_s / HOUR)])
            t += bin_s
    return out


def resets(rec, t0, t1, vendor='claude'):
    """Weekly windows refilled early in [t0, t1) (the owner pressed a reset): an outside event of the week, like an arrival."""
    rows = [q for q in rec['quota'] if q.get('agent') == vendor and q['window'] == 'week' and t0 <= q['ts'] < t1]
    return [b['ts'] for a, b in zip(rows, rows[1:]) if b['used'] < a['used'] - 5 and (a.get('resets_at') or 0) - b['ts'] > HOUR]


def real(deck):
    """What really happened in the deck's window, by the same definitions pipe.py's result is scored with."""
    t0, t1 = deck['header']['t0'], deck['header']['t1']
    return score([{'eligible': q['eligible_ts'], 'start': q['started_ts'], 'merges': q['merges'], 'done': q['done_ts']}
                  for q in deck['quests']], t0, t1)


def load_of(rec, t0, t1, slot_s=None):
    """Real {live_mean, test_busy} in the window: mean live slots in use (cards of one chain share a slot; parked,
    waiting for the owner or for children = no slot) and the share of the test slots'
    time that a suite used. slot_s: slots x seconds the host had in the window (default: one slot)."""
    ev, busy = [], 0
    for r in rec['runs']:
        key = (rec['cards'].get(r['id']) or {}).get('chain') or r['id']
        h = r['history']
        end = finished_at(r) or (h[-1]['ts'] if h else r['started'])
        if len(h) > 1 and h[-1]['event'] == 'done' and h[-2]['event'] == 'verified':
            end = h[-2]['ts']                         # the slot is free from the verify on; 'done' is written a tick later
        off = [(a, b or end) for a, b, _, _ in idle_periods(r)] + [(s['started'], s['ended']) for s in r['stages'] if s['step'] == 'children']
        cuts = sorted({r['started'], end, *[x for p in off for x in p if r['started'] < x < end]})
        for a, b in zip(cuts, cuts[1:]):
            if not any(x <= a and b <= y for x, y in off):
                a, b = max(a, t0), min(b, t1)
                ev += [(a, 1, key), (b, -1, key)] if b > a else []
        idle = idle_periods(r)
        busy += sum(_own(max(a, t0), min(b, t1), idle) for a, b, s, _, d in work(r) if s in SUITES and d not in NO_SLOT and a < t1 and b > t0)
    ev.sort(key=lambda e: (e[0], e[1]))
    n, area, last, cur = collections.Counter(), 0.0, t0, 0
    for t, d, key in ev:
        area += cur * (t - last)
        before_ = n[key] > 0
        n[key] += d
        cur += (n[key] > 0) - before_
        last = t
    return {'live_mean': round(area / (t1 - t0), 3), 'test_busy': round(busy / (slot_s or t1 - t0), 3)}


def score(rows, t0, t1):
    """Count finished cards once and each merge in the window, including repeated merges of a card."""
    m = [(ts, r) for r in rows for ts in r.get('merges', [r.get('merged')]) if ts is not None and t0 <= ts < t1]
    s = [r for r in rows if r['start'] is not None and t0 <= r['start'] < t1]
    med = lambda v: round(statistics.median(v)) if v else None
    mean = lambda v: round(statistics.fmean(v)) if v else None
    return {'finished': sum(1 for r in rows if r.get('done') and t0 <= r['done'] < t1), 'merged': len(m), 'merged_per_day': round(len(m) / ((t1 - t0) / DAY), 3),
            'run_p50_s': med([ts - r['start'] for ts, r in m]), 'run_mean_s': mean([ts - r['start'] for ts, r in m]),
            'wait_p50_s': med([r['start'] - r['eligible'] for r in s]), 'wait_mean_s': mean([r['start'] - r['eligible'] for r in s]),
            'lead_p50_s': med([ts - r['eligible'] for ts, r in m]), 'started': len(s),
            'by_day': [sum(1 for ts, _ in m if t0 + d * DAY <= ts < t0 + (d + 1) * DAY) for d in range(round((t1 - t0) / DAY))]}
