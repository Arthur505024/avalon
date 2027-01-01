"""Back-test of the time and cost estimates (read-only, standard library only). Every finished quest, and every finished dependency group
(cards joined by after, parent or chain), is estimated with only what was known before it started; then the real value is compared with p50 and p80.
A quest: percentiles of the finished quests of its grade. A group: 2000 simulated runs that draw a past quest for each card it had at its start
and respect the dependencies, one card at a time per chain, and two slots; per-card p80 values are never added up.
Usage: python3 orchestration/sim/backtest_estimates.py [--state DIR] [--runs DIR] [--events FILE] [--backlog FILE] [--windows all 14]
[--min-history N] [--draws N] [--now EPOCH] [--sample] [--out FILE] [--json]"""
import argparse, contextlib, datetime, json, os, random, re, sys, time
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.realpath(__file__))
for _p in (os.path.dirname(HERE), HERE):
    if _p not in sys.path:
        sys.path.append(_p)
import paths  # noqa: E402
from deck import _jsonl, _ts  # noqa: E402
from parked_causes import _after_ids, _hist, load_backlog, load_runs, merged_at  # noqa: E402
from rules.start import taken_over  # noqa: E402
from scheduler import DROPPED_STATES  # noqa: E402

DAY, SLOTS, DRAWS, MIN_HISTORY, MIN_SCORED, LOW, HIGH = 86400, 2, 2000, 10, 10, 0.7, 0.9
GRADES = ('simple', 'dev', 'heavy')
GROUPINGS, MEASURES = ('grade', 'pooled'), ('time', 'cost')     # history of the same grade, or of all grades together
CLIMB_RE = re.compile(r'^[\w-]+ -> (simple|dev|heavy): ')     # an 'escalate' event that raised the grade
PLAN = '/plan'          # the planning of a parent is a step of its own in the simulation
REPORT = 'docs/reports/estimate-backtest-2026-12.md'


def pct(values, p):
    """Percentile as in the other sim scripts: the value at position int(p * n) of the sorted list."""
    v = sorted(values)
    return v[min(len(v) - 1, int(p * len(v)))]


def start_grade(run, task=None):
    """The grade at the start. A run record keeps the grade after a climb, which was not known yet when the quest started."""
    for h in _hist(run):
        m = CLIMB_RE.match(str(h.get('detail') or '')) if h.get('event') == 'escalate' else None
        if m:
            return GRADES[max(0, GRADES.index(m.group(1)) - 1)]
    return run.get('grade') or (task or {}).get('grade') or 'simple'


def usd(ledger):
    """equiv_usd_total, or None when it is missing or 0 (no step has a price). The report counts the quests with some unpriced steps."""
    v = ledger.get('equiv_usd_total') if isinstance(ledger, dict) else None
    return float(v) if v and isinstance(v, (int, float)) and not isinstance(v, bool) else None


def own_phases(run):
    """(planning, final check) of a parent in seconds, without the wait for its children; None for any other quest."""
    ts = {h.get('event'): h['ts'] for h in reversed(_hist(run))}                                    # the first of each event
    final = max((h['ts'] for h in _hist(run) if h.get('event') == 'final-start'), default=None)     # the last check, after any fix card
    return (ts['planned'] - min(ts.values()), max(h['ts'] for h in _hist(run)) - final) if 'planned' in ts and final else None


def quests_of(runs, events, backlog):
    """({id: quest} of the finished quests, counts of what was left out). costs = [(known since, usd, partly unpriced)]; merge = seconds to the merge."""
    rows, out, left = defaultdict(list), {}, Counter()
    for e in events:
        if e.get('field') == 'ledger' and isinstance(e.get('ledger'), dict) and _ts(e.get('ts')) is not None:
            rows[e.get('id')].append((_ts(e['ts']), usd(e['ledger']), bool(e['ledger'].get('unpriced'))))
    for sub, r in runs:
        ts = [h['ts'] for h in _hist(r)]
        if sub != 'done' or len(ts) < 2:
            left['not finished (parked or active)' if sub != 'done' else 'fewer than two events'] += 1
            continue
        q, led = r['id'], r.get('ledger')
        out[q] = {'id': q, 'grade': start_grade(r, backlog.get(q)), 'start': min(ts), 'end': max(ts), 'time': max(ts) - min(ts),
                  'merge': (merged_at(r) or max(ts)) - min(ts), 'own': own_phases(r),
                  'costs': sorted(rows.get(q) or [(max(ts), usd(led), bool((led or {}).get('unpriced')))], key=lambda x: x[0])}
        out[q]['cost'], out[q]['partial'] = out[q]['costs'][-1][1:]
    return out, left


def history(quests, at, window=None, grouping='grade'):
    """What was known at time `at`: {measure: {grade: [values]}}, and for the simulation 'span' {grade: [(merge, time)]} and 'own' {'parent': [...]}.
    Only quests that ended before `at` (and at most `window` days before it), and only ledger rows written before `at`."""
    h = {m: defaultdict(list) for m in (*MEASURES, 'span', 'own')}
    for q in quests.values():
        if q['end'] >= at or (window and q['end'] < at - window * DAY):
            continue
        g = q['grade'] if grouping == 'grade' else 'pooled'
        h['time'][g].append(q['time'])
        h['span'][g].append((q['merge'], q['time']))
        if q['own']:
            h['own']['parent'].append(q['own'])
        known = [c for ts, c, _ in q['costs'] if ts < at]
        if known and known[-1] is not None:
            h['cost'][g].append(known[-1])
    return h


def waits(i, backlog):
    """The cards in `after`, and the cards that took over their work."""
    a = _after_ids(backlog[i])
    return {x for x in (*a, *(taken_over(x, backlog) for x in a)) if x in backlog} - {i}


def groups_of(backlog, quests, unfinished=()):
    """(finished groups with at least two finished quests, counts of the others). known = the cards that existed when the group started, oldest
    first: only these may be used for an estimate. Cards that never ran stay as steps of no length."""
    root = {}

    def find(a):
        root.setdefault(a, a)
        while root[a] != a:
            root[a] = a = root[root[a]]
        return a
    for i, t in backlog.items():
        for d in (*waits(i, backlog), t.get('parent') if t.get('parent') in backlog else i, ('chain', t['chain']) if t.get('chain') else i):
            root[find(i)] = find(d)
    by, out, left = defaultdict(list), [], Counter()
    for i in backlog:
        by[find(i)].append(i)
    for ids in (g for g in by.values() if len(g) > 1):
        qs = [quests[i] for i in ids if i in quests]
        last = [backlog[taken_over(i, backlog)] for i in ids]                    # the card that finished the work of each card
        if any(t.get('status') != 'done' or t['id'] in unfinished for t in last) or any(i in unfinished for i in ids):
            left['not finished yet'] += 1
        elif any(t.get('closed_as') in DROPPED_STATES for t in last):
            left['a card was cancelled, expired or replaced without a named successor'] += 1
        elif len(qs) < 2:
            left['fewer than two finished quests with a run record'] += 1
        else:
            start, costs = min(q['start'] for q in qs), [q['cost'] for q in qs]
            since = {i: min(_ts(backlog[i].get('added')) or 0, quests[i]['start'] if i in quests else start + 1) for i in ids}
            known = sorted((i for i in ids if since[i] <= start), key=lambda i: (since[i], i))
            out.append({'id': min(qs, key=lambda q: (q['start'], q['id']))['id'], 'ids': ids, 'known': known, 'start': start,
                        'ran': [i for i in known if i in quests], 'time': max(q['end'] for q in qs) - start, 'cost': None if None in costs else sum(costs),
                        'grade': max((quests[i]['grade'] for i in known if i in quests), key=lambda g: GRADES.index(g) if g in GRADES else -1)})
    return out, left


def graph(ids, backlog):
    """({step: steps it waits for}, parents). A parent is two steps: its planning, before its children, and its final check, after them."""
    kids, deps = defaultdict(set), {}
    for i in ids:
        p = backlog[i].get('parent')
        if p in ids and p != i and p not in waits(i, backlog):
            kids[p].add(i)
    for i in ids:
        deps[i], p = waits(i, backlog) & set(ids), backlog[i].get('parent')
        if i in kids.get(p, ()):
            deps[i].add(p + PLAN)
        if i in kids:
            deps[i + PLAN], deps[i] = deps[i], {*kids[i], i + PLAN}
    return deps, set(kids)


def makespan(deps, length, chain=None, slots=SLOTS):
    """Time until the last card ends, or None when cards wait in a circle. length = {card: (merge, end)}: the cards after it start at the merge, its
    slot is free at the end. A chain runs one card at a time and shares one slot. First in `deps` starts first. No length = no slot, no time."""
    wait, done, events, merging, held, t, last = list(deps), set(), [], {}, {}, 0, 0
    while wait or events:
        for i in [i for i in wait if deps[i] <= done]:
            unit, (merge, end) = (chain or {}).get(i) or i, length.get(i, (0, 0))
            if i in length:
                if merging.get(unit, 0) > t or (held.get(unit, 0) <= t and sum(e > t for e in held.values()) >= slots):
                    continue
                merging[unit], held[unit] = t + merge, max(held.get(unit, 0), t + end)
            wait.remove(i)
            events += [(t + merge, i), (t + end, None)]
        if not events:
            return None
        t, last = min(e[0] for e in events), max(e[0] for e in events)
        done |= {i for at, i in events if at == t}
        events = [e for e in events if e[0] > t]
    return last


def pools_of(x, quests, backlog, known, measure, by):
    """{card: past values to draw from}. In a group a parent whose children are known draws (planning, final check) of past parents."""
    grade = {i: quests[i]['grade'] if by == 'grade' else 'pooled' for i in x.get('ran', [x['id']])}
    if measure == 'cost' or 'ran' not in x:
        return {i: known[measure].get(g, []) for i, g in grade.items()}
    parents = graph(x['known'], backlog)[1]
    return {i: known['own'].get('parent', []) if i in parents else known['span'].get(g, []) for i, g in grade.items()}


def simulate(group, backlog, pools, measure, draws=DRAWS):
    """Sorted totals of the simulated group. pools: see pools_of. The seed is the group, so a second run gives the same."""
    rnd = random.Random(f'{group["id"]}:{measure}')
    if measure == 'cost':
        return sorted(sum(rnd.choice(p) for p in pools.values()) for _ in range(draws))
    deps, parents = graph(group['known'], backlog)
    chain = {i: ('chain', c) for i in deps if (c := backlog[i.removesuffix(PLAN)].get('chain'))}
    if makespan(deps, {}) is None:
        return None
    out = []
    for length in ({i: rnd.choice(p) for i, p in pools.items()} for _ in range(draws)):
        for i in parents & length.keys():
            plan, final = length[i]
            length[i + PLAN], length[i] = (plan, plan), (final, final)
        out.append(makespan(deps, length, chain))
    return sorted(out)


def week(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime('%G-W%V')


def replay(quests, groups, backlog, windows=(None, 14), min_history=MIN_HISTORY, draws=DRAWS):
    """One row per quest or group, window, grouping and measure: p50, p80 and real, and whether real is at or under each; or `why` there is no estimate."""
    out = []
    for kind, items in (('quest', quests.values()), ('group', groups)):
        for x in sorted(items, key=lambda x: (x['start'], x['id'])):
            for w, by in [(w, by) for w in windows for by in GROUPINGS]:
                known = history(quests, x['start'], w, by)
                for m in MEASURES:
                    row = {'kind': kind, 'id': x['id'], 'grade': x['grade'], 'week': week(x['start']), 'window': w, 'by': by, 'measure': m, 'real': x[m],
                           'grew': len(x.get('known', ())) < len(x.get('ids', ()))}
                    out.append(row)
                    pools = pools_of(x, quests, backlog, known, m, by)
                    row['history'] = min(len(p) for p in pools.values())
                    if x[m] is None:
                        row['why'] = 'real cost unknown (no ledger total)'
                    elif row['history'] < min_history:
                        row['why'] = 'not enough history'
                    else:
                        v = pools[x['id']] if kind == 'quest' else simulate(x, backlog, pools, m, draws)
                        row.update({'p50': pct(v, 0.5), 'p80': pct(v, 0.8)} if v else {'why': 'cards wait for each other in a circle'})
                        row.update({f'at_or_under_{p}': x[m] <= row[p] for p in ('p50', 'p80') if p in row})
    return out


def coverage(rows):
    """Share of real values at or under p50 and p80, over the rows that have an estimate."""
    s = [r for r in rows if 'p80' in r]
    return {'scored': len(s), 'none': len(rows) - len(s), **{p: sum(r[f'at_or_under_{p}'] for r in s) / len(s) if s else None for p in ('p50', 'p80')}}


def verdict(tried):
    """The drop rule for one estimate. tried = {(window, grouping): coverage}; fewer than MIN_SCORED checks prove nothing."""
    judged = {k: c for k, c in tried.items() if c['scored'] >= MIN_SCORED}
    good = [k for k, c in judged.items() if LOW <= c['p80'] <= HIGH]
    return {'show': bool(good), 'good': good, 'why': 'in range' if good else 'outside the range' if judged else 'too few checks'}


def summarise(rows):
    """{(kind, measure): {'parts': {part: {(window, grouping): coverage}}, 'why': {(window, grouping): counts}, 'verdict': ...}}; part = all, a grade, a week ..."""
    by, res = defaultdict(lambda: defaultdict(lambda: defaultdict(list))), {}
    for r in rows:
        for part in ('all', f'grade {r["grade"]}', f'week {r["week"]}', *(['no cards added later'] if r['kind'] == 'group' and not r['grew'] else [])):
            by[r['kind'], r['measure']][part][r['window'], r['by']].append(r)
    for k, parts in by.items():
        cov = {p: {w: coverage(v) for w, v in parts[p].items()} for p in sorted(parts)}
        res[k] = {'parts': cov, 'verdict': verdict(cov['all']), 'why': {w: Counter(r['why'] for r in v if 'why' in r) for w, v in parts['all'].items()}}
    return res


def _way(k):
    return f'{f"last {k[0]} days" if k[0] else "all history"}, {"same grade" if k[1] == "grade" else "all grades together"}'


def _cell(c):
    note = 'too few' if c['scored'] < MIN_SCORED else 'yes' if LOW <= c['p80'] <= HIGH else 'no'
    return f'{c["p50"]:.0%} / {c["p80"]:.0%} ({c["scored"]}; {c["none"]}) {note}' if c['scored'] else f'- (0; {c["none"]})'


def render(res, meta, sample=False):
    name, rng = {k: f'{k[0]} {k[1]}' for k in res}, f'{LOW:.0%} to {HIGH:.0%}'
    hidden = [name[k] for k, r in res.items() if not r['verdict']['show']]
    ways = list(next(iter(res.values()))['parts']['all'])
    out = (['SAMPLE: generated from fixtures', ''] if sample else []) + [
        '# Do the time and cost estimates hold? (2026-12)', '',
        f'Source: {meta["quests"]} finished quests and {meta["groups"]} finished dependency groups (measured {meta["at"]} UTC).',
        f'Command: `python3 orchestration/sim/backtest_estimates.py --out {REPORT}`', '', '## Result', '',
        f'A p80 estimate is good when about 80% of the real values are at or under it. Accepted: {rng}.', '']
    says = {'in range': 'may be shown, with: ', 'outside the range': f'**must not be shown**: coverage is outside {rng} for every window and grouping '
            'with enough checks', 'too few checks': f'**must not be shown yet**: no window and grouping has {MIN_SCORED} checks, so it is unproven'}
    out += [f'- **{name[k]}**: {says[(v := r["verdict"])["why"]]}{"; ".join(map(_way, v["good"]))}.' for k, r in res.items()]
    out += ['', f'Drop rule (research report, translation 1): outside {rng} for every window and grouping tried = do not show the estimate. '
            + (f'Not to be shown now: {", ".join(hidden)}.' if hidden else 'It applies to none of the four.'), '', '## Coverage', '',
            'Cell: at or under p50 / at or under p80 (checked; no estimate), and if p80 is in range. A group counts under the highest grade of the cards it '
            'had at its start. Week = week of the start.', '', f'| estimate | of | {" | ".join(map(_way, ways))} |', '|---|---|' + '---|' * len(ways)]
    out += [f'| {name[k]} | {p} | {" | ".join(_cell(c[w]) for w in ways)} |' for k, r in res.items() for p, c in r['parts'].items()]
    out += ['', '## Why there is no estimate', '']
    out += [f'- {name[k]}: ' + '; '.join(f'{_way(w)}: {y} {n}' for w, c in r['why'].items() for y, n in c.most_common()) for k, r in res.items() if any(r['why'].values())]
    out += [f'- Left out before the check, {what}: {y} {n}' for what in ('quests', 'groups') for y, n in meta['left'][what].items()]
    return '\n'.join(out + ['', '## How it was computed', '',
        '- Time = first to last event of a quest, so waiting and parked time count. Cost = `equiv_usd_total` of its last ledger row.',
        '- History = quests that ended before the start, and ledger rows written before it. The grade is the one at the start, before any climb.',
        f'- Below {meta["min_history"]} past quests of a grade no estimate is given; a group needs this for the grade of each of its cards. '
        f'Below {MIN_SCORED} checks a coverage is marked "too few" and decides nothing.',
        f'- Group: only the cards that existed at its start are estimated. The real value is that of the whole group: {meta["grown"]} of {meta["groups"]} '
        'groups got cards later, and that growth counts as a miss of the estimate.',
        f'- Group: {meta["draws"]} simulated runs, each with one past quest drawn per card, with replacement. {SLOTS} slots, one card at a time per chain, oldest '
        'card first. A card starts when those it waits for are merged; its slot is free at its last event. p50 and p80 are read from the simulated totals.',
        '- A parent whose children exist at the start is a planning step before them and a final check after them, drawn from past parents of any grade. '
        'Without known children it is drawn whole, so planning, children and final check are in its time.',
        '', '## What is unknown', '',
        '- Parked and active quests have no final value. Without them the history looks a little better than it is.',
        f'- {meta["partial"]} of {meta["quests"]} quests have a step without a price. Their recorded cost is used as it is, so it is too low. '
        'The cost of a parent is only its own calls. When its children are not known yet, the group cost estimate is too low.',
        '- Links between cards, and cards closed without a run (no time, no cost), are as they are now; how they were at the start is not recorded.',
        '- Draws are independent: one fault that hits several cards at once is not in the simulation, and neither are other groups using the slots. '
        'A drawn time includes parked time, which holds a slot in the simulation but not in reality (too long). This error was not measured.',
        '- Several windows and groupings are tried, so one can be in range by luck. Check again when there is more history.']) + '\n'


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    for a in ('--state', '--runs', '--events', '--backlog', '--out'):
        ap.add_argument(a)
    ap.add_argument('--windows', nargs='+', default=['all', '14'], help='all, or a number of days')
    for a, default in (('--min-history', MIN_HISTORY), ('--draws', DRAWS), ('--now', None)):
        ap.add_argument(a, type=int, default=default)
    ap.add_argument('--sample', action='store_true')
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    if a.min_history < 1 or a.draws < 1 or any(w != 'all' and not (w.isdigit() and int(w)) for w in a.windows):
        ap.error('--min-history and --draws must be at least 1; --windows takes all or a number of days')
    state, windows = a.state or paths.STATE, [None if w == 'all' else int(w) for w in a.windows]
    runs = load_runs(a.runs or os.path.join(state, 'quest-runs'))
    backlog = load_backlog(a.backlog or os.path.join(paths.CORE, 'backlog', 'tasks.json'))
    quests, left_q = quests_of(runs, _jsonl(a.events or os.path.join(state, 'quest-events.jsonl')), backlog)
    if not quests:
        sys.exit('no finished quests found: check --state / --runs')
    groups, left_g = groups_of(backlog, quests, {r['id'] for sub, r in runs if sub != 'done'})
    rows = replay(quests, groups, backlog, windows, a.min_history, a.draws)
    at = datetime.datetime.fromtimestamp(a.now or time.time(), datetime.timezone.utc).strftime('%Y-%m-%d %H:%M')
    text = json.dumps(rows, indent=1) if a.json else render(summarise(rows), {
        'quests': len(quests), 'groups': len(groups), 'at': at, 'min_history': a.min_history, 'draws': a.draws,
        'grown': sum(len(g['known']) < len(g['ids']) for g in groups), 'partial': sum(q['partial'] for q in quests.values()),
        'left': {'quests': left_q, 'groups': left_g}}, a.sample)
    with open(a.out, 'w', encoding='utf-8') if a.out else contextlib.nullcontext(sys.stdout) as f:
        f.write(text)


if __name__ == '__main__':
    main()
