#!/usr/bin/env python3
"""A simple baseline for the rule simulator (read-only, standard library only).

1. Forecast: how many quests get merged in the next 7 days, by drawing days at random from the last 7, 14 or 28 days.
2. Back-test: the same forecast on every past day, with only the days before it, against 'same as last week'.
3. Little's law: average work in progress = throughput x average lead time, for the records and for one simulator run of the same 7 days.

Usage: python3 orchestration/sim/mc_baseline.py [--state DIR] [--backlog FILE] [--history FILE] [--now EPOCH] [--draws N] [--seed N]
[--out FILE] [--sample]. --state holds quest-runs/, quest-events.jsonl and quota-history.jsonl; --history is the record of rule changes."""
import argparse, contextlib, datetime, os, random, statistics, sys, time

HERE = os.path.dirname(os.path.realpath(__file__))
for _p in (os.path.dirname(HERE), HERE):
    if _p not in sys.path:
        sys.path.append(_p)
import config_store, paths, weekcal, weekdeck  # noqa: E402
from backtest_estimates import pct  # noqa: E402

DAY, TPE, WEEK = 86400, weekcal.TPE, 7
WINDOWS, DRAWS, LOW, HIGH = (7, 14, 28), 5000, 0.15, 0.85
MIN_CHECKS = 7            # fewer start days than this decide nothing
MARGIN = 0.05             # the mean miss must be this much smaller than that of 'same as last week'; less is a tie
FIT = 0.2                 # a Little's law gap up to this share of the work in progress is called small
REPORT = 'docs/reports/mc-baseline-2026-12.md'


def daily(runs, now):
    """(start of the first day, [merged quests per day]): whole Taipei days only, from the first full day of the records up to the last
    midnight. A quest counts once, on the day of its first merge: that never changes later, so a past day looks as it did then."""
    if not runs:
        return None, []
    end = int((now + TPE) // DAY)
    first = int(-(-(min(r['started'] for r in runs) + TPE) // DAY))
    counts = [0] * max(0, end - first)
    for r in runs:
        merges = [h['ts'] for h in r['history'] if h['event'] == 'merged']
        day = int((min(merges) + TPE) // DAY) - first if merges else -1
        if 0 <= day < len(counts):
            counts[day] += 1
    return first * DAY - TPE, counts


def resample(past, k, draws=DRAWS, seed=0):
    """Draw 7 days with replacement from the last k days, `draws` times -> (p15, p50, p85) of the 7-day total; None: fewer than k days."""
    if len(past) < k:
        return None
    rnd, pool = random.Random(seed), past[-k:]
    totals = [sum(rnd.choices(pool, k=WEEK)) for _ in range(draws)]
    return tuple(pct(totals, p) for p in (LOW, 0.5, HIGH))


def backtest(counts, k, draws=DRAWS, seed=0):
    """Walk forward: for each start day, forecast the 7 days from it with only the days before it."""
    rows = []
    for i in range(max(k, WEEK), len(counts) - WEEK + 1):
        past = counts[:i]                                  # nothing from day i on reaches a forecast
        lo, mid, hi = resample(past, k, draws, f'{seed}:{k}:{i}')
        rows.append({'day': i, 'lo': lo, 'mid': mid, 'hi': hi, 'naive': sum(past[-WEEK:]), 'real': sum(counts[i:i + WEEK])})
    return rows


def judge(rows):
    """'Same as last week' is one number, so for the hit rate it gets a range as wide as the forecast's, centred on it."""
    n = len(rows)
    if not n:
        return {'n': 0, 'verdict': 'too few'}
    out = {'n': n, 'hits': sum(r['lo'] <= r['real'] <= r['hi'] for r in rows),
           'naive_hits': sum(abs(r['real'] - r['naive']) <= (r['hi'] - r['lo']) / 2 for r in rows),
           'miss': statistics.fmean(abs(r['real'] - r['mid']) for r in rows),
           'naive_miss': statistics.fmean(abs(r['real'] - r['naive']) for r in rows)}
    better = out['miss'] < out['naive_miss'] * (1 - MARGIN) and out['hits'] >= out['naive_hits']
    return {**out, 'verdict': 'too few' if n < MIN_CHECKS else 'beats it' if better else 'does not beat it'}


def conclusion(judged):
    """The drop rule of the research report, applied to {window: judge(...)}."""
    rule = "Drop rule (research report, translation 4): if the simple forecast does not beat 'same as last week', neither it nor the simulator is used for decisions."
    good = [k for k, j in judged.items() if j['verdict'] == 'beats it']
    if good:
        days = ' or '.join(str(k) for k in good)
        return (f"{rule} **It does not apply**: drawing from the last {days} days beats 'same as last week'. Only that forecast may be used. "
                'This says nothing good about the simulator, which has to pass its own calibration.')
    if all(j['verdict'] == 'too few' for j in judged.values()):
        return f'{rule} **Not proven yet**: no window has {MIN_CHECKS} start days to check, so until then neither is used for decisions.'
    return f"{rule} **It applies**: no window beats 'same as last week', so neither is used for decisions."


def spans(quests, rows, enter):
    """[(enter, leave or None)] of the quests in both the records and the simulation. A quest leaves at its first merge, or when it finished
    without one. A card closed without a merge (replaced, cancelled) leaves when it was closed, on both sides: that is a decision from
    outside, which the simulator does not make. Left out on both sides: merged before the week."""
    t0, by, out = quests['header']['t0'], {r['id']: r for r in rows}, []
    for q in quests['quests']:
        if any(m < t0 for m in q['merges']):
            continue
        r, closed = by[q['id']], q['closed_ts'] if q['end'] == 'dropped' and not q['merges'] else None
        if r[enter] is None or (closed is not None and r[enter] > closed):      # never entered, or closed before the simulator got to it
            continue
        out.append((r[enter], closed if closed is not None else min(r['merges']) if r['merges'] else r['done']))
    return out


def little(items, t0, t1):
    """Little's law on [t0, t1), times in days. wip is the time average of the quests inside, counted without the other two numbers.
    gap = wip - throughput x lead, and it is exactly `open` (time of quests that did not leave) - `before` (time the leavers spent before t0)."""
    bad = sum(b is not None and b < a for a, b in items)
    items = [(a, t1 if b is None else b) for a, b in items if a < t1 and (b is None or b >= max(a, t0))]
    inside = lambda some: sum(min(b, t1) - max(a, t0) for a, b in some) / (t1 - t0)
    left, still = [x for x in items if x[1] < t1], [x for x in items if x[1] >= t1]
    wip, rate = inside(items), len(left) / ((t1 - t0) / DAY)
    lead = statistics.fmean(b - a for a, b in left) / DAY if left else 0.0
    return {'left': len(left), 'wip': wip, 'rate': rate, 'lead': lead, 'product': rate * lead, 'gap': wip - rate * lead, 'bad': bad,
            'open': inside(still),
            'before': sum(max(0, t0 - a) for a, _ in left) / (t1 - t0)}


def law(rec, t1, history, seed=0):
    """[(who, from where, little(...))] for the 7 days before t1: the records, and one run of the week simulator (sim/pipe.py) on them."""
    t0 = t1 - WEEK * DAY
    w = weekcal.prepare(rec, t0, WEEK, history)
    real = [{'id': q['id'], 'eligible': q['eligible_ts'], 'start': q['started_ts'], 'merges': q['merges'], 'done': q['done_ts']} for q in w['deck']['quests']]
    sides = (('records', real), ('simulator', weekcal.replay(w, seed, history=history)['rows']))
    return [(who, what, little(spans(w['deck'], rows, enter), t0, t1))
            for enter, what in (('eligible', 'released'), ('start', 'started')) for who, rows in sides]


def _law_lines(rows):
    out = ['| source | inside from | left in the week | average in progress | per day | average lead (days) | per day x lead | gap | open at the end | before the week |',
           '|---|---|---|---|---|---|---|---|---|---|']
    for who, what, r in rows:
        share = f' ({r["gap"] / r["wip"]:+.0%}, {"small" if abs(r["gap"]) <= FIT * r["wip"] else "large"})' if r['wip'] else ''
        out.append(f'| {who} | {what} | {r["left"]} | {r["wip"]:.2f} | {r["rate"]:.2f} | {r["lead"]:.2f} | {r["product"]:.2f} | {r["gap"]:+.2f}{share} '
                   f'| +{r["open"]:.2f} | -{r["before"]:.2f} |')
    bad = [f'{who}, {what}: {r["bad"]}' for who, what, r in rows if r['bad']]
    return out + ['', f'Quests that leave before they enter (impossible, left out): {"; ".join(bad) or "none"}.']


def render(res, sample=False):
    day = lambda t: datetime.datetime.fromtimestamp(t + TPE, datetime.timezone.utc).strftime('%Y-%m-%d')
    counts, judged = res['counts'], {k: judge(rows) for k, rows in res['tests'].items()}
    cmd = f'`python3 orchestration/sim/mc_baseline.py --out {REPORT}`'
    out = ['SAMPLE: generated from fixtures', ''] if sample else []
    out += ['# Merged quests per day: a simple forecast, and a check of the simulator (2026-12)', '']
    out += ['The numbers below are made up and say nothing about this host. Command for the real report, to run after the merge where the state folder '
            f'can be read: {cmd}', ''] if sample else [f'Command: {cmd}', '']
    out += [f'Source: {sum(counts)} quests merged on {len(counts)} whole days, {day(res["first"])} to {day(res["end"] - 1)} (Taipei days), '
                      f'{statistics.fmean(counts):.1f} a day; {counts.count(0)} days without a merge.', '',
                      '## Result', '', conclusion(judged), '', f'## Forecast: the 7 days from {day(res["end"])}', '',
                      '| drawn from | 7-day total p15 / p50 / p85 | per day p15 / p50 / p85 |', '|---|---|---|']
    for k, f in res['forecast'].items():
        out.append(f'| last {k} days | ' + (f'{" / ".join(map(str, f))} | {" / ".join(f"{x / WEEK:.1f}" for x in f)} |' if f else 'not enough days | - |'))
    out += ['', 'Per day = the 7-day total divided by 7. One single day varies more than that.', '', "## Back-test against 'same as last week'", '',
            '| drawn from | start days | real total inside p15 to p85 | last week, range of the same width | mean miss of p50 | mean miss of last week | verdict |',
            '|---|---|---|---|---|---|---|']
    for k, j in judged.items():
        out.append(f'| last {k} days | {j["n"]} | ' + (f'{j["hits"]} ({j["hits"] / j["n"]:.0%}) | {j["naive_hits"]} ({j["naive_hits"] / j["n"]:.0%}) | '
                   f'{j["miss"]:.1f} | {j["naive_miss"]:.1f} | ' if j['n'] else '- | - | - | - | ') + f'{j["verdict"]} |')
    out += ['', f'A good range holds the real total in about {HIGH - LOW:.0%} of the checks. Much less: the range is too narrow, do not quote it. Miss = quests per 7 days.',
            f"\"Beats it\" = a mean miss more than {MARGIN:.0%} smaller, and at least as many hits. Below {MIN_CHECKS} start days: too few.",
            '', "## Little's law", '']
    if res['law']:
        out += [f'Week {day(res["end"] - WEEK * DAY)} to {day(res["end"] - 1)}; one run of the simulator, rules of the time ({res["changes"]} recorded rule changes).', '',
                *_law_lines(res['law'])]
    else:
        out.append(f'Not computed: it needs {WEEK} whole days of records.')
    return '\n'.join(out + ['', '### How to read the gap', '',
        "- Little's law: average work in progress = quests leaving per day x average days inside. It is exact when the week starts and ends empty.",
        '- A gap is therefore not an error by itself. It is the time of quests still open at the end (+) minus the time that quests which left had spent '
        'before the week (-). The last two columns are these parts, and they add up to the gap.',
        '- Positive gap: work piles up, or cards sit parked. Negative gap: old work was cleared. Either way the week was not steady, '
        f'so "in progress / per day" is not a lead time to quote. Up to {FIT:.0%} of the work in progress is called small here.',
        '- Compare the simulator with the records, line by line. Gaps alike: the simulator fills and empties like the real queue. '
        'Different gaps: see which of in progress, per day and lead differs. Fewer per day with a longer lead means that it holds cards too long; '
        'fewer per day with the same lead means that too few cards get in.',
        '- A small gap does not prove the simulator right: it can be wrong in all three numbers and still fit. An impossible quest (line under the table) is always a fault.',
        '', '## How it was computed', '',
        f'- Forecast: 7 days drawn with replacement from the last K days, added up, {res["draws"]} times; then p15, p50 and p85 of the totals. It starts today at 00:00, '
        'because today is not over and is not in the history.',
        '- Back-test: every day with K days before it and 7 whole days from it on. Only the days before it are used. Last week = the real total of the 7 days before it.',
        '- Last week is one number without a range. To compare hits fairly it gets a range as wide as that of the forecast, centred on it.',
        '- A quest counts once, on the day of its first merge. In Little\'s law a quest leaves at its first merge, or when it finished without one (a report, a parent card).',
        '- Merges made by hand count too, at the time the card was closed. A card closed without a merge (replaced, cancelled) counts as in progress until it was closed '
        'and then as leaving, so "per day" in Little\'s law can be higher than merged per day. The simulator does not decide such closings: it gets the recorded time.',
        '- "Released" = from the release into the queue, so waiting counts. "Started" = from the first start. Parked time counts in both.',
        '', '## What is unknown', '',
        f'- Start days next to each other share 6 of their 7 days. {len(counts)} days hold only {len(counts) // WEEK} separate weeks, so the checks are far fewer than they look.',
        '- Three windows are tried, so one can win by luck. Check again when there is more history.',
        '- Drawing 7 from the last 7 days has the same centre as last week. It adds a range, it cannot be clearly better.',
        '- Days are drawn one by one: runs of good or bad days, weekdays, quota resets and holds of the queue are not in the forecast. A rule change makes old days a poor guide.',
        '- Cards that were never started have no run record, so the real queue is longer than "released" shows, on both sides alike.',
        '- One simulator run is one draw of its random delays. Whether the simulator is right is the question of `python3 -m sim weeks`, not of this report.']) + '\n'


def analyse(rec, now, history=(), draws=DRAWS, seed=0):
    first, counts = daily(rec['runs'], now)
    if not counts:
        return None
    end = first + len(counts) * DAY
    return {'first': first, 'end': end, 'counts': counts, 'draws': draws, 'changes': len(history),
            'forecast': {k: resample(counts, k, draws, f'{seed}:{k}:{len(counts)}') for k in WINDOWS},
            'tests': {k: backtest(counts, k, draws, seed) for k in WINDOWS},
            'law': law(rec, end, history, seed) if len(counts) >= WEEK else []}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    for a in ('--state', '--backlog', '--history', '--out'):
        ap.add_argument(a)
    for a, default in (('--now', None), ('--draws', DRAWS), ('--seed', 0)):
        ap.add_argument(a, type=int, default=default)
    ap.add_argument('--sample', action='store_true')
    a = ap.parse_args(argv)
    now = time.time() if a.now is None else a.now
    backlog = a.backlog or os.path.join(paths.get('CORE'), 'backlog', 'tasks.json')
    if a.draws < 1 or not os.path.exists(backlog):
        ap.error(f'--draws must be at least 1, and the backlog file must exist: {backlog}')
    with config_store.reading_only():                     # as in weekcal: the rules must not touch the owner's settings
        res = analyse(weekdeck.load(a.state or paths.get('STATE'), backlog, until=now), now, weekcal.rule_history(a.history), a.draws, a.seed)
    if not res:
        sys.exit('no whole day of quest records found: check --state')
    with open(a.out, 'w', encoding='utf-8') if a.out else contextlib.nullcontext(sys.stdout) as f:
        f.write(render(res, a.sample))


if __name__ == '__main__':
    main()
