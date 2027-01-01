#!/usr/bin/env python3
"""Calibrate the whole-pipeline replay (pipe.py) on named weeks of the recorded history, and ask what one mechanism
or one rule costs. Read-only.

  cd orchestration; python3 -m sim weeks [--weeks 2026-12-06,2026-12-08] [--seeds 5] [--state <dir>] [--backlog <tasks.json>]
                    [--history <rule-history.json>] [--off resync,confirm] [--set wip_live=3] [--test-slots 2]

A week starts at 00:00 Taipei and lasts 7 days. Without --weeks: every whole week of the records, counted back from last midnight. The cards, their priority and links, the steps each one ran and when the
owner released it are the week's own; everything else (rescue and confirmation delays, scope / merge time, quota burn and
readings) is measured on records older than the week. A week is replayed under the rules it really ran under
(design/proposals/rule-engine/rule-history.json); --set / --test-slots change one of them for the whole week.
Verdict: CHECKS within +-TOLERANCE of what happened, on the mean over the seeds. Do not widen it to pass. The output has the word
"calibrated" only for a week inside these limits, and only when nothing was changed or left out. No result file is written, so
rules/proposals.py, which wants the path of one, can never take a replayed week as proof.
"""
import argparse, importlib.util, json, os, statistics, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (os.path.dirname(HERE), HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import config_store, engine, pipe, weekdeck  # noqa: E402
_spec = importlib.util.spec_from_file_location('sim_metrics', os.path.join(HERE, 'metrics.py'))     # orchestration/ has a metrics.py too
metrics = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(metrics)

DAY, TPE = 86400, 8 * 3600
TOLERANCE = 0.2
CHECKS = ('finished', 'merged_per_day', 'run_p50_s', 'live_mean', 'test_busy')           # must hold
SHOWN = CHECKS + ('wait_p50_s', 'wait_mean_s', 'lead_p50_s', 'run_mean_s')   # printed; the wait ones decide whether a waiting answer can be trusted


def epoch(s):
    from datetime import datetime
    return datetime.fromisoformat(s if 'T' in s else s + 'T00:00+08:00').timestamp()


HISTORY = os.path.join(os.path.dirname(os.path.dirname(HERE)), 'design', 'proposals', 'rule-engine', 'rule-history.json')


def rule_history(path=None):
    """This host's own record of rule changes; an install without one replays every week under today's rules."""
    path = path or HISTORY
    try:
        with open(path, encoding='utf-8') as f:
            rows = json.load(f)['changes']
    except FileNotFoundError:
        return []
    out = []
    for r in rows:
        s = dict(r['set'])
        fx = s.get('gate.fixed_floor_week')
        if fx:
            s['gate.fixed_floor_week'] = {v: {**x, 'until': epoch(x['until'])} for v, x in fx.items()}
        out.append({'ts': epoch(r['at']), 'commit': r['commit'], 'set': s})
    return out


def quiet_window(core=os.path.dirname(HERE)):
    try:
        with open(os.path.join(core, 'environments.json'), encoding='utf-8') as f:
            rules = json.load(f)['rules']['rules']
        a, b = next(r['params']['window'] for r in rules if r['id'] == 'trading_window')
        return tuple(int(x[:2]) * 60 + int(x[3:]) for x in (a, b))
    except (OSError, ValueError, KeyError, StopIteration):
        return None


def slot_seconds(t0, t1, history, default):
    """Test slots x seconds this host had in [t0, t1), under the rules of the time (sim.test_slots; null = default)."""
    total, n, at = 0, default, t0
    for h in sorted(history, key=lambda h: h['ts']):
        if 'test_slots' in h['set'].get('sim', {}):
            t = min(max(h['ts'], t0), t1)
            total, n, at = total + n * (t - at), h['set']['sim']['test_slots'] or default, t
    return total + n * (t1 - at)


def prepare(rec, t0, days=7, history=()):
    slots = engine.Engine(metrics.current_config()).caps['test']
    t1 = t0 + days * DAY
    deck = weekdeck.week(rec, t0, t1)
    return {'deck': deck, 'before': weekdeck.before(rec, t0), 'resets': weekdeck.resets(rec, t0, t1),
            'real': {**weekdeck.real(deck), **weekdeck.load_of(rec, t0, t1, slot_seconds(t0, t1, history, slots))}}


def replay(w, seed=0, opts=None, change=None, test_slots=None, bg=None, cores=None, history=None):
    """One run. change = scheduler.json keys fixed for the whole week (also over the week's own rule changes)."""
    cfg = metrics.current_config({'cores': cores})
    sch = cfg['scheduler'] = json.loads(json.dumps(cfg['scheduler']))
    change = change or {}
    hist = [{**h, 'set': {**h['set'], **{k: v for k, v in change.items() if k in h['set']}}} for h in (rule_history() if history is None else history)]
    sch.update(change)
    e = engine.Engine(cfg)
    t0, t1 = w['deck']['header']['t0'], w['deck']['header']['t1']
    r = pipe.PipeSim(w['deck'], w['before'], e, sch, seed, opts, w['resets'], test_slots, quiet_window(), bg, hist).run()
    return {**weekdeck.score(r['rows'], t0, t1), **{k: v for k, v in r.items() if k != 'rows'}, 'rows': r['rows']}


def mean(runs, k):
    v = [r[k] for r in runs if r[k] is not None]
    return statistics.fmean(v) if v else None


def verdict(real, runs, tolerance=TOLERANCE):
    out = {}
    for k in SHOWN:
        o, s = real.get(k), mean(runs, k)
        gap = None if o is None or s is None else (s - o) / o if o else 0.0 if s == 0 else None
        out[k] = {'real': o, 'sim': None if s is None else round(s, 3), 'gap': None if gap is None else round(gap, 3),
                  'within': gap is not None and abs(gap) <= tolerance}
    return {'checks': out, 'calibrated': all(out[k]['within'] for k in CHECKS), 'waits_ok': out['wait_p50_s']['within'] and out['wait_mean_s']['within']}


def whole_weeks(rec, now):
    """Starts of the whole weeks in the records, oldest first, counted back from the last midnight."""
    first = min((r['started'] for r in rec['runs']), default=None)
    end = (now + TPE) // DAY * DAY - TPE
    n = 0 if first is None else int((end - first) // (7 * DAY))
    return [end - 7 * DAY * i for i in range(n, 0, -1)]


def report(w, runs, seeds, what_if):
    """(lines to print, does the week count as calibrated)."""
    v = verdict(w['real'], runs)
    ok = v['calibrated'] and not what_if
    said = 'what-if with changed rules or steps, not judged' if what_if else 'calibrated' if ok else 'OUTSIDE THE LIMITS, not a forecast'
    pct = lambda gap: 'n/a' if gap is None else f'{100 * gap:+.1f}%'
    f = v['checks']['finished']
    lines = [f"{time.strftime('%Y-%m-%d', time.gmtime(w['deck']['header']['t0'] + TPE))}  {len(w['deck']['quests'])} cards, {seeds} seeds: {said}",
             f"  finished quests  real {f['real']}  simulated {f['sim']}  difference {pct(f['gap'])}  {'ok' if f['within'] else 'OUT'}"]
    for k, c in v['checks'].items():
        if k == 'finished':
            continue
        lines.append(f"  {k:<15}  real {c['real']}  simulated {c['sim']}  difference {pct(c['gap'])}  " + (('ok' if c['within'] else 'OUT') if k in CHECKS else '(shown only)'))
    if not v['waits_ok']:
        lines.append('  the waiting times are off: do not quote hours of waiting from this week')
    return lines, ok


def main(argv=None, now=None):
    with config_store.reading_only():                     # the rules import the runner, whose first read would migrate the owner's settings
        return _main(argv, now)


def _main(argv, now):
    now = time.time() if now is None else now
    ap = argparse.ArgumentParser(prog='python3 -m sim weeks')
    ap.add_argument('--weeks', help='first days, for example 2026-12-06,2026-12-08; default: every whole week of the records')
    ap.add_argument('--seeds', type=int, default=5)
    for k in ('--state', '--backlog', '--history'):
        ap.add_argument(k)
    ap.add_argument('--off', default='', help='mechanisms to leave out: ' + ', '.join(pipe.OPTS))
    ap.add_argument('--set', action='append', default=[], metavar='KEY=JSON')
    ap.add_argument('--test-slots', type=int)
    a = ap.parse_args(argv)
    off = [k for k in a.off.split(',') if k]
    if a.seeds < 1 or set(off) - set(pipe.OPTS) or any('=' not in x for x in a.set):
        ap.error('--seeds must be 1 or more, --off takes ' + ', '.join(pipe.OPTS) + ', --set takes KEY=JSON')
    import paths
    weeks = [epoch(x) for x in a.weeks.split(',') if x] if a.weeks else []
    for t in [t for t in weeks if t + 7 * DAY > now]:
        ap.error(f"the week of {time.strftime('%Y-%m-%d', time.gmtime(t + TPE))} is not over yet")
    if not os.path.exists(a.history or HISTORY):          # said first: also when there is nothing to replay
        print(f"no rule history file ({a.history or HISTORY}): every week is replayed under today's rules")
    backlog = a.backlog or os.path.join(paths.get('CORE'), 'backlog', 'tasks.json')
    if not os.path.exists(backlog):
        ap.error(f'no backlog file: {backlog}')
    rec = weekdeck.load(a.state or paths.get('STATE'), backlog, until=now)
    weeks = weeks or whole_weeks(rec, now)
    if not weeks:
        print('no whole week in the records yet: nothing to replay')
        return 1
    history, change = rule_history(a.history), {k: json.loads(v) for k, v in (x.split('=', 1) for x in a.set)}
    ends = {k: v for h in history for k, v in h['set'].items()}
    sch = metrics.current_config()['scheduler']
    if old := [k for k, v in ends.items() if k in sch and sch[k] != v]:
        print(f"the rule history ends with other values than scheduler.json for {', '.join(old)}: add a row, or the newest week runs under old rules")
    good = True
    for t0 in weeks:
        w = prepare(rec, t0, history=history)
        runs = [replay(w, s, {k: False for k in off}, change, a.test_slots, history=history) for s in range(a.seeds)]
        lines, ok = report(w, runs, a.seeds, bool(off or change or a.test_slots))
        good &= ok
        print('\n'.join(lines), flush=True)
    return 0 if good else 1


if __name__ == '__main__':
    sys.exit(main())
