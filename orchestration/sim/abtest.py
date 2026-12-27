#!/usr/bin/env python3
"""Rule-sim compare / ablate (step 7/7): two engine configs on the same scenarios and seeds, a gate verdict.

  cd orchestration; python3 -m sim compare --a <cfg|current> --b <cfg|current> [--n N] [--scenarios a,b] [--target <scenario>]
  cd orchestration; python3 -m sim ablate --rule <id>[,<id>…] [--n N] [--scenarios ...] [--target <scenario>]
  cd orchestration; python3 -m sim calibrate [--tolerance 0.2]    # last_week, current config vs the real week
  common: [--deck <deck.json>] [--state <dir>] [--backlog <tasks.json>] [--seed S]

cfg = an engine.py config JSON path, or 'current' (default layers + the live scheduler.json, read-only).
ablate = 'current' vs 'current with <rule> off'. Seeds S..S+N-1; each seed builds the scenarios (synthetic cards
depend on it) and runs A and B with that same seed (paired). Orders: ORDER below (shuffle deals the real cards onto
the real arrival times; the burst / pileup scenarios keep their arrival times, their seeded synthetic cards vary).
One JSON file per run in <STATE>/sim-results/. Runs at low priority (os.nice).

Gate (THRESHOLD_TEXT is also written into the result file):
- verdict INSENSITIVE (not PASS) when every per-seed diff of every metric in every scenario is exactly 0: the
  change never bound in the sim, so the sim says nothing about it;
- primary not worse: merged_per_day paired mean diff, averaged over the scenarios run, is not below minus the
  paired spread averaged the same way (a diff inside the seed noise does not fail);
- target better: with --target, that scenario's own target metric (scenarios.TARGETS) has a better paired mean;
  without --target this check is not required (null);
- others not clearly worse: in every other scenario no metric is clearly worse = the paired mean is worse by more
  than WORSE_REL (5%) of the before mean AND by more than the paired spread (sample stdev of the per-seed diffs).
"""
import argparse, json, os, statistics, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (HERE, os.path.dirname(HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import core, engine, metrics, paths, scenarios  # noqa: E402

N = 5
PRIMARY = 'merged_per_day'
METRICS = ('merged_per_day', 'lead_p50_s', 'parked_rate', 'lead_p90_s', 'heavy_wait_p50_s', 'run_p50_s',
           'park_per_start', 'slot_idle_share', 'quota_unused_pct')
HIGHER_BETTER = {'merged_per_day'}
WORSE_REL = 0.05
EPS = 1e-9
ORDER = {'last_week': 'shuffle', 'held_out_week': 'shuffle', 'vendor_no_quota': 'shuffle',
         'p0_burst': 'real', 'same_file_pileup': 'real'}
THRESHOLD_TEXT = ("clearly worse = paired mean worse by more than 5% of the before mean AND by more than the paired "
                  "spread (sample stdev of per-seed after-before diffs); primary (merged_per_day) not worse = its paired "
                  "mean diff averaged over scenarios >= minus the averaged paired spread; INSENSITIVE = every diff is 0; target better = paired mean of the target scenario's own "
                  "metric strictly better")


def _stats(vals):
    v = [x for x in vals if x is not None]
    return {'mean': round(statistics.fmean(v), 6) if v else None,
            'spread': round(statistics.stdev(v), 6) if len(v) > 1 else (0.0 if v else None), 'n': len(v)}


def diff_stats(metric, before, after):
    """Paired per-seed values -> {before, mean, spread, rel, worse, clearly_worse, better}; pairs with a None drop."""
    pairs = [(b, a) for b, a in zip(before, after) if b is not None and a is not None]
    if not pairs:
        return {'before': None, 'mean': None, 'spread': None, 'rel': None, 'n': 0, 'zero': True,
                'worse': False, 'clearly_worse': False, 'better': False}
    d = [a - b for b, a in pairs]
    base = statistics.fmean(b for b, _ in pairs)
    mean = statistics.fmean(d)
    spread = statistics.stdev(d) if len(d) > 1 else 0.0
    worse_by = -mean if metric in HIGHER_BETTER else mean
    return {'before': round(base, 6), 'mean': round(mean, 6), 'spread': round(spread, 6),
            'rel': round(mean / base, 6) if base else None, 'n': len(d), 'zero': all(abs(x) <= EPS for x in d),
            'worse': worse_by > EPS, 'better': worse_by < -EPS,
            'clearly_worse': worse_by > WORSE_REL * abs(base) + EPS and worse_by > spread + EPS}


def gate(scens, target=None):
    """scens: {name: {'target': metric, 'diff': {metric: diff_stats}}} -> gate verdict."""
    prim = [s['diff'][PRIMARY] for s in scens.values() if s['diff'].get(PRIMARY, {}).get('mean') is not None]
    primary_ok = bool(prim) and statistics.fmean(p['mean'] for p in prim) >= -statistics.fmean(p['spread'] for p in prim) - EPS
    reasons = [] if primary_ok else [f'{PRIMARY} paired mean over scenarios is worse' if prim else f'{PRIMARY} not measured']
    target_ok = None
    if target:
        t = scens.get(target)
        target_ok = bool(t) and t['diff'].get(t['target'], {}).get('better', False)
        reasons += [] if target_ok else [f'target {target}: {t["target"] if t else "?"} not better']
    bad = [f'{n}: {m} clearly worse' for n, s in scens.items() if n != target
           for m, d in s['diff'].items() if d.get('clearly_worse')]
    reasons += bad
    insensitive = all(d.get('zero', False) for s in scens.values() for d in s['diff'].values())
    ok = primary_ok and target_ok is not False and not bad and not insensitive
    if insensitive:
        reasons = ['every paired diff is 0 in every scenario: the change never binds in the sim']
    return {'verdict': 'INSENSITIVE' if insensitive else 'PASS' if ok else 'FAIL', 'insensitive': insensitive,
            'primary_not_worse': primary_ok, 'target_better': target_ok, 'others_not_clearly_worse': not bad,
            'pass': ok, 'reasons': reasons}


def config(spec, off=()):
    c = metrics.current_config(None if spec in (None, 'current') else spec)
    if off:
        c['off'] = sorted(set(c.get('off') or ()) | set(off))
    return c


def run(deck, cfg_a, cfg_b, n=N, names=scenarios.NAMES, seed=0):
    """Paired runs -> {name: {target, order, seeds, before, after, diff}}; per-seed values kept under 'values'."""
    vals = {nm: {'a': [], 'b': [], 'seeds': []} for nm in names}
    meta = {}
    for s in range(seed, seed + n):
        for nm, sc in scenarios.build(deck, s, names).items():
            meta[nm] = sc
            for side, cfg in (('a', cfg_a), ('b', cfg_b)):
                res = core.simulate(sc['deck'], seed=s, order=ORDER.get(nm, 'real'), pick=engine.Engine(cfg), quota=sc['quota'])
                vals[nm][side].append(metrics.measure(res))
            vals[nm]['seeds'].append(s)
    out = {}
    for nm, v in vals.items():
        side = lambda k: {m: {**_stats([r[m] for r in v[k]]), 'values': [r[m] for r in v[k]]} for m in METRICS}
        out[nm] = {'target': meta[nm]['target'], 'order': ORDER.get(nm, 'real'), 'quests': len(meta[nm]['deck']['quests']),
                   'seeds': {'before': v['seeds'], 'after': v['seeds']}, 'before': side('a'), 'after': side('b'),
                   'diff': {m: diff_stats(m, [r[m] for r in v['a']], [r[m] for r in v['b']]) for m in METRICS}}
    return out


def evaluate(kind, deck, cfg_a, cfg_b, n=N, names=scenarios.NAMES, target=None, seed=0, labels=('A', 'B'), **extra):
    t0 = time.time()
    scens = run(deck, cfg_a, cfg_b, n, names, seed)
    cal = calibration(deck, cfg_a, seed)
    return {'v': 1, 'kind': kind, 'created': int(t0), 'a': labels[0], 'b': labels[1], **extra, 'n': n,
            'seed': seed, 'scenarios_run': list(names), 'target': target, 'primary': PRIMARY,
            'threshold': {'text': THRESHOLD_TEXT, 'worse_rel': WORSE_REL, 'beyond_paired_spread': True},
            'calibrated': cal['calibrated'], 'calibration_label': cal['label'],
            'gate': gate(scens, target), 'scenarios': scens, 'wall_s': round(time.time() - t0, 2)}


def calibration(deck, cfg, seed=0, tolerance=metrics.TOLERANCE):
    """last_week replayed in the real order with cfg (and its quota windows) vs what really happened that week."""
    sc = scenarios.last_week(deck, seed)
    return metrics.calibrate(sc['deck'], tolerance, config=cfg, quota=sc['quota'])


def write(result, state):
    d = os.path.join(state, 'sim-results')
    os.makedirs(d, exist_ok=True)
    tag = result.get('rule') or 'ab'
    p = os.path.join(d, f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime(result['created']))}-{result['kind']}-{tag}.json")
    with open(p, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    return p


def summary(r, path):
    g = r['gate']
    head = f"{r['kind']} {r['a']} vs {r['b']}  n={r['n']}  {r['calibration_label']}  gate: {g['verdict']}"
    lines = [head]
    for nm, s in r['scenarios'].items():
        d = s['diff']
        cell = lambda m: f"{m}={d[m]['mean']:+.4g}" if d[m]['mean'] is not None else f'{m}=n/a'
        flag = ' worse!' if any(x['clearly_worse'] for x in d.values()) else ''
        lines.append(f"  {nm:<17} " + ' '.join(cell(m) for m in METRICS[:3]) + flag)
    lines += [f'  - {x}' for x in g['reasons']] + [f'  {r["wall_s"]}s -> {path}']
    return '\n'.join(lines)


def _deck(a):
    if a.deck:
        with open(a.deck, encoding='utf-8') as f:
            return json.load(f)
    import deck as deckmod
    return deckmod.build(a.state or deckmod.paths.get('STATE'),
                         a.backlog or os.path.join(deckmod.paths.get('CORE'), 'backlog', 'tasks.json'))


def main(argv=None):
    try:
        os.nice(10)
    except OSError:
        pass
    ap = argparse.ArgumentParser(prog='python3 -m sim')
    sub = ap.add_subparsers(dest='cmd', required=True)
    for name in ('compare', 'ablate', 'calibrate'):
        p = sub.add_parser(name)
        if name == 'calibrate':
            p.add_argument('--tolerance', type=float, default=metrics.TOLERANCE)
            p.add_argument('--explain', action='store_true', help='per quest real vs sim merged_ts and where merges are lost')
        elif name == 'compare':
            p.add_argument('--a', default='current')
            p.add_argument('--b', default='current')
        else:
            p.add_argument('--rule', required=True)
        p.add_argument('--n', type=int, default=N)
        p.add_argument('--scenarios', nargs='+', default=list(scenarios.NAMES))
        p.add_argument('--target')
        p.add_argument('--seed', type=int, default=0)
        for k in ('--deck', '--state', '--backlog'):
            p.add_argument(k)
    a = ap.parse_args(argv)
    names = [x for s in a.scenarios for x in s.split(',') if x]
    unknown = [x for x in names + ([a.target] if a.target else []) if x not in scenarios.NAMES]
    if unknown:
        ap.error(f'unknown scenario(s) {unknown}; known: {", ".join(scenarios.NAMES)}')
    deck = _deck(a)
    if a.cmd == 'calibrate' and a.explain:
        sc = scenarios.last_week(deck, a.seed)
        print(metrics.format_explain(metrics.explain(sc['deck'], config('current'), sc['quota'])))
        return 0
    if a.cmd == 'calibrate':
        c = calibration(deck, config('current'), a.seed, a.tolerance)
        lw = scenarios.last_week(deck, a.seed)['deck']
        print(f"last_week: {len(lw['quests'])} quests" + ('  (short history: the newest 7 days)' if lw['header'].get('short_history') else ''))
        for k, x in c['verdict']['checks'].items():
            print(f"  {k:<15} real {x['observed']}  sim {x['simulated']}  gap {x['gap']}  tol ±{x['tolerance']}  "
                  f"{'ok' if x['within'] else 'OUT'}")
        print(c['label'])
        return 0 if c['calibrated'] else 1
    if a.cmd == 'compare':
        r = evaluate('compare', deck, config(a.a), config(a.b), a.n, names, a.target, a.seed, (a.a, a.b))
    else:
        base = config('current')
        b = engine.build(base)
        rules = [x for x in a.rule.split(',') if x]
        if set(rules) - ({r.id for r in b['rules']} | {s['id'] for s in b['specs']}):
            ap.error(f'unknown rule {a.rule!r}')
        r = evaluate('ablate', deck, base, config('current', rules), a.n, names, a.target, a.seed,
                     ('current', f'current without {a.rule}'), rule=a.rule)
    path = write(r, a.state or paths.get('STATE'))
    print(summary(r, path))
    return 0 if r['gate']['pass'] else 1


if __name__ == '__main__':
    sys.exit(main())
