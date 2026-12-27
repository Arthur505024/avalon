"""The Rules tab on /quests: rules in force for each grade, and their results of the last 7 days. Read-only; pure functions, except load, which
reads files.

The rules are those quest_runner really uses (crew_default, _reviewer, next_rung, timeouts_min, ladder.max_diff, max_rounds, gate.est_5h).
Results: closed cards (quest-runs/done, parked) by the time of their last done or park. First time right = done, no retry in the history.
Climbs = length of climbed. Cost = equiv_usd_total of the ledger; a card without one, or with a step without a price, is counted apart."""
import glob, json, os, time

import paths

GRADES = ('simple', 'dev', 'heavy', 'long')
RUN_GRADES = ('simple', 'dev', 'heavy')            # quest_runner.GRADES: a climb stays within these


def _crew(cfg, grade):
    """As quest_runner._crew: crew_default, then _matrix_crew (layers of the matrix, Auto). None for a grade without crew_default."""
    c = (cfg.get('crew_default') or {}).get(grade)
    if not (isinstance(c, (list, tuple)) and len(c) >= 2):
        return None
    import quest_runner
    a, m = quest_runner._matrix_crew(grade, cfg, c[0], c[1])[:2]
    return [a, m]


def _ladder_cfg(cfg):
    lad = cfg.get('ladder') or {}
    return {'models': lad.get('models', {'claude': ['sonnet', 'opus']}), 'vendors': lad.get('vendors', ['claude', 'codex']),
            'max_diff': lad.get('max_diff', {'simple': 200, 'dev': 400, 'heavy': 800})}


def _reviewer(impl, cfg):
    """From quest_runner.review_chain with the same settings: others in the order of review_vendors, else the same one (_same_vendor_model)."""
    import quest_runner
    _, skipped = quest_runner.review_chain(impl[0], impl[1], None, cfg)
    order = [n for n, why in skipped if why is None]
    same = quest_runner._same_vendor_model(impl[0], impl[1], cfg)
    fb = [impl[0], same[1] if same else impl[1]]
    from rules import catalog, review_pick
    name, what, _ = catalog.CREW[review_pick.RULE_ID]
    p = review_pick.params(cfg)
    first = (f'first of {" → ".join(order)} that has quota, can read the worktree and has a model at least as strong as '
             f'{impl[0]} {impl[1]} (the lowest qualifying model'
             f'{", aiming one level higher" if p["raise_levels"] else ""}); otherwise ') if order else ''
    return {'first': [order[0], None] if order else None, 'order': order, 'fallback': fb,
            'rule': {'id': review_pick.RULE_ID, 'name': name, 'what': what, **p},
            'text': f'{first}{fb[0]} {fb[1]} (same-vendor review, queued for a cross-vendor recheck). '
                    'The build model matrix does not affect review selection.'}


def _climb(cfg, grade, impl):
    """As quest_runner.next_rung: a higher grade (up to live_grades), a stronger model of the vendor, another vendor (if it has quota).
    For a higher grade next_rung takes crew_default of that grade without the matrix, else the present builder; later rungs go on from there."""
    lad, steps, crew = _ladder_cfg(cfg), [], impl
    if grade in RUN_GRADES[:-1]:
        up = RUN_GRADES[RUN_GRADES.index(grade) + 1]
        if up in (cfg.get('live_grades') or ['simple']):
            c = (cfg.get('crew_default') or {}).get(up)
            crew = list(c[:2]) if isinstance(c, (list, tuple)) and len(c) >= 2 else crew
            steps.append({'rung': 'grade', 'grade': up, 'vendor': (crew or [None])[0], 'model': (crew or [None, None])[1]})
    if not crew:
        return steps
    agent, model = crew
    models = lad['models'].get(agent) or []
    if model in models and models.index(model) + 1 < len(models):
        model = models[models.index(model) + 1]
        steps.append({'rung': 'model', 'vendor': agent, 'model': model})
    for v in lad['vendors']:
        if v != agent:
            steps.append({'rung': 'vendor', 'vendor': v, 'model': (lad['models'].get(v) or [None])[-1], 'needs_quota': True})
            break
    return steps


def rules(cfg):
    """Rules in force for each grade, without results."""
    t, est = cfg.get('timeouts_min') or {}, (cfg.get('gate') or {}).get('est_5h') or {}
    out = []
    for g in GRADES:
        impl = _crew(cfg, g)
        out.append({'grade': g, 'live': g in (cfg.get('live_grades') or ['simple']),
                    'implementer': {'vendor': impl[0], 'model': impl[1]} if impl else None,
                    'reviewer': _reviewer(impl, cfg) if impl else None,
                    'timeout_min': t.get(g, t.get(f'{g}_plan')),
                    'max_diff': _ladder_cfg(cfg)['max_diff'].get(g),
                    'max_rounds': cfg.get('max_rounds', 2),
                    'ladder': _climb(cfg, g, impl),
                    'est_5h': est.get(g)})
    return out


def overrides(tasks):
    """Open cards with crew_by in the contract: the owner chose the model, shown as "owner override". A crew without crew_by is ignored."""
    out = []
    for t in tasks or []:
        c = (t.get('contract') or {}) if isinstance(t, dict) else {}
        by = c.get('crew_by')
        if c.get('crew') and by and t.get('status') != 'done':
            out.append({'id': t.get('id'), 'title': t.get('title'), 'crew': c['crew'], 'label': 'owner override',
                        'by': str((by.get('by') if isinstance(by, dict) else by) or 'unknown')})
    return out


def _closed_at(st):
    ts = [h.get('ts') for h in st.get('history') or [] if isinstance(h, dict) and isinstance(h.get('ts'), (int, float))]
    ends = [h['ts'] for h in st.get('history') or [] if isinstance(h, dict) and h.get('event') in ('done', 'park')
            and isinstance(h.get('ts'), (int, float))]
    return (ends or ts or [None])[-1]


def _price(ledger):
    if not isinstance(ledger, dict) or ledger.get('unpriced'):
        return None
    v = ledger.get('equiv_usd_total')
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def stats(runs, ledgers, now, days=7):
    """runs = [('done' or 'parked', state)], ledgers = {id: ledger}. Returns {grade: results}."""
    since = now - days * 86400
    out = {g: {'closed': 0, 'parked': 0, 'first_pass': 0, 'climbs': 0, 'priced': 0, 'unpriced': 0, 'usd_sum': 0.0}
           for g in GRADES}
    for sub, st in runs:
        at = _closed_at(st)
        g = st.get('grade') or 'simple'
        if at is None or at < since or at > now or g not in out:
            continue
        s = out[g]
        s['closed'] += 1
        s['parked'] += sub == 'parked'
        s['first_pass'] += sub != 'parked' and not any(isinstance(h, dict) and h.get('event') == 'retry' for h in st.get('history') or [])
        s['climbs'] += len(st.get('climbed') or [])
        usd = _price(ledgers.get(st.get('id')) or st.get('ledger'))
        if usd is None:
            s['unpriced'] += 1
        else:
            s['priced'] += 1
            s['usd_sum'] += usd
    for s in out.values():
        n = s['closed']
        s['first_pass_pct'] = round(100 * s['first_pass'] / n) if n else None
        s['avg_usd'] = round(s['usd_sum'] / s['priced'], 4) if s['priced'] else None
        del s['usd_sum']
    return out


def _read_json(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def load(state_dir=None, cfg=None, now=None, days=7, backlog=None):
    """Build the table from the real files. cfg: by default scheduler.json in this folder."""
    sd = state_dir or paths.STATE
    if cfg is None:
        cfg = _read_json(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'scheduler.json')) or {}
    now = now or time.time()
    runs = []
    for sub in ('done', 'parked'):
        for p in glob.glob(os.path.join(sd, 'quest-runs', sub, '*.json')):
            st = _read_json(p)
            if isinstance(st, dict):
                runs.append((sub, st))
    ledgers = {}
    try:
        with open(os.path.join(sd, 'quest-events.jsonl'), encoding='utf-8') as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get('field') == 'ledger' and isinstance(e.get('ledger'), dict):
                    ledgers[e.get('id')] = e['ledger']
    except OSError:
        pass
    st = stats(runs, ledgers, now, days)
    tasks = (_read_json(backlog or os.path.join(paths.CORE, 'backlog', 'tasks.json')) or {}).get('tasks')
    return {'days': days, 'generated_at': int(now), 'grades': [dict(r, recent=st[r['grade']]) for r in rules(cfg)],
            'overrides': overrides(tasks if isinstance(tasks, list) else [])}
