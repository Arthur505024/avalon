#!/usr/bin/env python3
"""Rule-sim metrics and calibration (step 5/7). Pure stdlib, read-only.

  python3 orchestration/sim/metrics.py calibrate (--deck <deck.json> | [--state <dir>] [--backlog <tasks.json>])
                                       [--tolerance 0.2] [--quota-history <jsonl>] [--config <engine.json>]

Metrics of one sim result (core.simulate): merged_per_day (done quests / days from first arrival to last merge),
lead_p50_s / lead_p90_s (arrival -> merged, seconds), run_p50_s (first start -> close of done quests),
heavy_wait_p50_s (median arrival -> first start of dev/heavy cards: the cost of favouring small cards),
parked_rate (parked / finished), park_per_start (park events / start events), slot_idle_share (sum idle_s /
sum cap * makespan over every slot), quota_unused_pct (mean 'unused' over quota resets; None without quota).
The same first two plus parked_rate come from the deck itself (observed: arrival_ts, merged_ts, outcome).

calibrate runs the current rules (engine.Engine, default layers, live scheduler.json unless config has 'scheduler') on the real arrival order and compares
COMPARED (merged_per_day, run_p50_s, park_per_start; deck 'parks' = recorded park events) with the observed ones: each must be within ±tolerance (relative, default 0.2,
per-metric overrides). Every result carries calibrated: true/false and label 'calibrated' / 'not calibrated';
a metric that cannot be measured on either side counts as outside tolerance. Do not widen the tolerance to pass.
"""
import argparse, json, os, statistics, sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import core  # noqa: E402

DAY = 86400
TOLERANCE = 0.2
COMPARED = ('merged_per_day', 'run_p50_s', 'park_per_start')
HEAVY = ('dev', 'heavy')


def _pct(v, p):
    v = sorted(v)
    return round(v[min(len(v) - 1, int(p * len(v)))], 3) if v else None


def _uncal(d):
    return {**d, 'calibrated': False, 'label': 'not calibrated'}


def _summary(merged, parked, first, runs=(), parks=0, starts=0):
    """merged: [(arrival, merged_at)], parked: count, first: earliest arrival (same clock), runs: [start -> close s]."""
    leads = [m - a for a, m in merged]
    span = (max(m for _, m in merged) - first) if merged else 0
    finished = len(merged) + parked
    return {'merged': len(merged), 'parked': parked,
            'merged_per_day': round(len(merged) / (span / DAY), 4) if span > 0 else None,
            'lead_p50_s': round(statistics.median(leads), 3) if leads else None, 'lead_p90_s': _pct(leads, 0.9),
            'run_p50_s': round(statistics.median(runs), 3) if runs else None,
            'park_per_start': round(parks / starts, 4) if starts else None,
            'parked_rate': round(parked / finished, 4) if finished else None}


def observed(deck):
    """Metrics of what really happened, from deck entries (done with merged_ts, parked)."""
    qs = deck.get('quests', deck) if isinstance(deck, dict) else deck
    arr = [q.get('arrival_ts') or q.get('started_ts') for q in qs]
    merged = [(a, q['merged_ts']) for q, a in zip(qs, arr)
              if q.get('outcome') == 'done' and a is not None and q.get('merged_ts') is not None]
    parked = sum(1 for q in qs if q.get('outcome') == 'parked')
    first = min((a for a in arr if a is not None), default=0)
    done = [q for q in qs if q.get('outcome') == 'done']
    runs = [q['merged_ts'] - q['started_ts'] for q in done if q.get('merged_ts') and q.get('started_ts')]
    pk = [q.get('parks') or (q.get('outcome') == 'parked') for q in qs]
    out = _summary(merged, parked, first, runs, sum(pk), sum(pk) + len(done))
    out['done_without_merged_ts'] = sum(1 for q in qs if q.get('outcome') == 'done') - len(merged)
    return _uncal(out)


def measure(result):
    """Metrics of a core.simulate result."""
    qs = result['quests'].values()
    merged = [(q['arrival'], q['end']) for q in qs if q.get('result') == 'done' and q.get('end') is not None]
    parked = sum(1 for q in qs if q.get('result') == 'parked')
    runs = [q['end'] - q['start'] for q in qs if q.get('result') == 'done' and q.get('start') is not None]
    out = _summary(merged, parked, min((q['arrival'] for q in qs), default=0), runs,
                   sum(e['ev'] == 'park' for e in result['log']), sum(e['ev'] == 'start' for e in result['log']))
    waits = [q['start'] - q['arrival'] for q in qs if q.get('grade') in HEAVY and q.get('start') is not None]
    out['heavy_wait_p50_s'] = round(statistics.median(waits), 3) if waits else None
    slots = result.get('slots') or {}
    total = sum(s['cap'] for s in slots.values()) * result.get('makespan', 0)
    out['slot_idle_share'] = round(sum(s['idle_s'] for s in slots.values()) / total, 4) if total > 0 else None
    resets = result.get('quota_resets') or []
    out['quota_unused_pct'] = round(sum(r['unused'] for r in resets) / len(resets), 3) if resets else None
    return _uncal(out)


def compare(obs, sim, tolerance=TOLERANCE):
    """tolerance: a number for both metrics or {metric: number}. -> verdict dict with calibrated / label."""
    tol = {k: (tolerance.get(k, TOLERANCE) if isinstance(tolerance, dict) else tolerance) for k in COMPARED if k in obs}
    checks = {}
    for k in tol:
        o, s = obs.get(k), sim.get(k)
        gap = 0.0 if o == s is not None else (s - o) / o if o and s is not None else None
        checks[k] = {'observed': o, 'simulated': s, 'gap': None if gap is None else round(gap, 4),
                     'tolerance': tol[k], 'within': gap is not None and abs(gap) <= tol[k] + 1e-12}
    ok = all(c['within'] for c in checks.values())
    return {'checks': checks, 'calibrated': ok, 'label': 'calibrated' if ok else 'not calibrated'}


LIVE_SCHEDULER = os.path.join(os.path.dirname(HERE), 'scheduler.json')


def current_config(config=None, scheduler_path=LIVE_SCHEDULER):
    """Engine config for 'the current rules': without a 'scheduler' key, read the live scheduler.json (read-only).
    An empty cfg would fall back to live_grades [simple] and wip_live 1, which is not what ran."""
    import engine
    c = engine.load_config(config)
    if 'scheduler' not in c:
        with open(scheduler_path, encoding='utf-8') as f:
            c['scheduler'] = json.load(f)
    if 'max_parallel' not in c:                  # per-vendor concurrent sessions (dispatch's limit)
        with open(os.path.join(os.path.dirname(scheduler_path), 'policy.json'), encoding='utf-8') as f:
            c['max_parallel'] = json.load(f).get('max_parallel') or {}
    return c


def calibrate(deck, tolerance=TOLERANCE, config=None, quota=None):
    """Current rules on the real arrival order vs the deck. -> {observed, simulated, verdict, calibrated, label}."""
    import engine
    res = core.simulate(deck, order='real', pick=engine.Engine(current_config(config)), quota=quota)
    obs, sim = observed(deck), measure(res)
    v = compare(obs, sim, tolerance)
    flag = {'calibrated': v['calibrated'], 'label': v['label']}
    return {'observed': {**obs, **flag}, 'simulated': {**sim, **flag}, 'verdict': v, **flag}


def explain(deck, config=None, quota=None):
    """Per quest real vs sim merged_ts, and where the sim loses merges. Window = first arrival .. last real merge."""
    import engine
    res = core.simulate(deck, order='real', pick=engine.Engine(current_config(config)), quota=quota)
    qs = deck.get('quests', deck) if isinstance(deck, dict) else deck
    arr = [q.get('arrival_ts') or q.get('started_ts') or 0 for q in qs]
    t0 = min(arr, default=0)
    real = {q.get('id') or f'q{i}': q for i, q in enumerate(qs)}
    ends = [q['merged_ts'] for q in qs if q.get('outcome') == 'done' and q.get('merged_ts') is not None]
    wend = max(ends, default=t0)
    rows, waits = [], {}
    for qid, r in res['quests'].items():
        rq = real.get(qid) or {}
        rm = rq['merged_ts'] if rq.get('outcome') == 'done' else None
        sm = t0 + r['end'] if r.get('result') == 'done' and r.get('end') is not None else None
        for k, v in r['waits'].items():
            waits[k] = round(waits.get(k, 0) + v)
        rows.append({'id': qid, 'real_merged_ts': rm, 'sim_merged_ts': sm, 'late_s': None if rm is None or sm is None else round(sm - rm),
                     'sim_unmerged_at_window_end': rm is not None and rm <= wend and (sm is None or sm > wend), 'waits': r['waits']})
    n_real = sum(r['real_merged_ts'] is not None for r in rows)
    n_sim = sum(r['sim_merged_ts'] is not None and r['sim_merged_ts'] <= wend for r in rows)
    lost = [r['id'] for r in rows if r['sim_unmerged_at_window_end']]
    return {'window_end_ts': wend, 'window_days': round((wend - t0) / DAY, 3), 'real_merged': n_real, 'sim_merged_in_window': n_sim,
            'sim_unmerged_at_window_end': lost, 'wait_s_by_reason': dict(sorted(waits.items())), 'quests': rows}


def format_explain(x):
    out = ['id  real_merged_ts  sim_merged_ts  late_s  waits(s)']
    for r in x['quests']:
        out.append(f"{r['id']}  {r['real_merged_ts']}  {r['sim_merged_ts']}  {r['late_s']}  {json.dumps(r['waits'], sort_keys=True)}"
                   + ('  UNMERGED@END' if r['sim_unmerged_at_window_end'] else ''))
    out += [f"window {x['window_days']}d: real merged {x['real_merged']}, sim merged inside window {x['sim_merged_in_window']}",
            f"quests unmerged at window end: {len(x['sim_unmerged_at_window_end'])} (first 10: {x['sim_unmerged_at_window_end'][:10]})",
            'wait seconds by reason: ' + json.dumps(x['wait_s_by_reason'])]
    return '\n'.join(out)


def _jsonl(path):
    with open(path, encoding='utf-8') as f:
        return [json.loads(x) for x in f if x.strip()]


def main(argv=None):
    ap = argparse.ArgumentParser(prog='metrics.py')
    sub = ap.add_subparsers(dest='cmd', required=True)
    c = sub.add_parser('calibrate')
    c.add_argument('--deck')
    c.add_argument('--state')
    c.add_argument('--backlog')
    c.add_argument('--tolerance', type=float, default=TOLERANCE)
    c.add_argument('--merged-tolerance', type=float)
    c.add_argument('--lead-tolerance', type=float)
    c.add_argument('--quota-history')
    c.add_argument('--config')
    a = ap.parse_args(argv)
    if a.deck:
        with open(a.deck, encoding='utf-8') as f:
            deck = json.load(f)
    else:
        import deck as deckmod
        deck = deckmod.build(a.state or deckmod.paths.get('STATE'),
                             a.backlog or os.path.join(deckmod.paths.get('CORE'), 'backlog', 'tasks.json'))
    tol = {'merged_per_day': a.merged_tolerance if a.merged_tolerance is not None else a.tolerance,
           'lead_p50_s': a.lead_tolerance if a.lead_tolerance is not None else a.tolerance}
    out = calibrate(deck, tol, a.config, _jsonl(a.quota_history) if a.quota_history else None)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if out['calibrated'] else 1


if __name__ == '__main__':
    sys.exit(main())
