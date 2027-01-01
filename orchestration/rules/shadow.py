"""Shadow period of a rule proposal: it judges beside the live engine and changes nothing. In every tick, each card of the dual run
(rules/dualrun.py) is judged again with the live settings plus the proposed change. Differences go to <STATE>/rule-proposals/<id>/shadow.jsonl
as {ts, card, live, proposed} (None = may start; the last MAX_ROWS lines), the counts to shadow-stats.json. It lasts DAYS; keep adds the same
time once. One proposal per decision point at a time; a new rule starts when its card is merged. The gate at the end wants MIN_TICKS ticks and
MIN_DECISIONS decisions (too few is a failure, not "no difference, so it is safe"), a share of ticks with errors of at most ERROR_CEILING, and
no harm. Harm = a card that only the proposal would have started was parked later, or its build failed (HARMFUL_ACTIONS). Failed = Refused;
passed stays in Shadow with its gate. Errors never touch the live gates or the dual run."""
import datetime, json, os

import paths
from jsonio import rjson

DAYS = {'tighter': 3, 'looser': 7, 'new': 7}
ERROR_CEILING = 0.10
HARMFUL_ACTIONS, MAX_ROWS = ('park', 'retry'), 500
MIN_TICKS, MIN_DECISIONS = 100, 20
TS_FMT = '%Y-%m-%dT%H:%M:%S%z'


def _dir(pid, name=''):
    return os.path.join(paths.get('STATE'), 'rule-proposals', pid, name)


def div_path(pid):
    return _dir(pid, 'shadow.jsonl')


def stats(pid):
    s = rjson(_dir(pid, 'shadow-stats.json'))
    return s if isinstance(s, dict) else {'ticks': 0, 'errors': 0, 'decisions': 0, 'started': {}}


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + '.tmp', 'w', encoding='utf-8') as f:
        f.write(text)
    os.replace(path + '.tmp', path)


def _proposed(p, cfg):
    """(cfg, start rules) with the proposed change on top. None for another decision point: the dual run judges starts only."""
    from rules import layers, proposals, start
    if p['point'] != 'start':
        return None
    change = {'id': p['rule_id'], 'enabled': True} if p['kind'] == 'new_rule' else proposals._change(p)
    cfg, tuned = json.loads(json.dumps(cfg or {})), rjson(os.path.join(paths.get('STATE'), 'rules-tuned.json'))
    tuned = tuned if isinstance(tuned, dict) and isinstance(tuned.get('rules'), list) else {'rules': []}
    node = cfg
    for k in (change.get('cfg') or [None])[:-1]:
        node = node.setdefault(k, {})
    if 'cfg' in change:
        node[change['cfg'][-1]] = change['value']
    else:
        tuned = {**tuned, 'rules': tuned['rules'] + [change]}
    return cfg, start.start_rules(layers.load(cfg, tuned_path=tuned, engine_path=layers.engine_path())['specs'])


class Shadow:
    """The shadow judgement of one tick: card() for each card of the dual run, then finish() writes the counts and differences."""

    def __init__(self, cfg, ts):
        from rules import proposals
        self.ts, self.runs = ts, []
        has = os.path.exists(os.path.join(paths.get('PRIVATE'), 'settings', proposals.FILE))
        for p in proposals.load()['proposals'] if has else []:
            if p['stage'] != 'Shadow' or (p.get('shadow') or {}).get('state') != 'running':
                continue
            run = {'id': p['id'], 'decisions': 0, 'rows': [], 'error': None, 'rules': None}
            try:
                got = _proposed(p, cfg)
                if got:
                    run['cfg'], run['rules'] = got
            except Exception as e:
                run['error'] = f'{type(e).__name__}: {e}'
            self.runs.append(run)

    def card(self, esnap, card, qid, live):
        from rules import evaluate
        for r in self.runs:
            if r['rules'] is None or r['error']:
                continue
            try:
                new = evaluate(r['rules'], esnap, card, r['cfg'])
                proposed = None if new['decision'] == 'allow' else new['detail']
                r['decisions'] += 1
                if proposed != live:
                    r['rows'].append({'ts': self.ts, 'card': qid, 'live': live, 'proposed': proposed})
            except Exception as e:
                r['error'] = f'{type(e).__name__}: {e}'

    def finish(self):
        for r in self.runs:
            try:
                s = stats(r['id'])
                s.update(ticks=s['ticks'] + 1, errors=s['errors'] + bool(r['error']),
                         decisions=s['decisions'] + r['decisions'])
                for row in r['rows']:
                    if row['live'] is not None and row['proposed'] is None:
                        s['started'].setdefault(row['card'], row['ts'])
                _write(_dir(r['id'], 'shadow-stats.json'), json.dumps(s, ensure_ascii=False))
                if r['rows']:
                    try:
                        with open(div_path(r['id']), encoding='utf-8') as f:
                            old = f.read().splitlines()
                    except OSError:
                        old = []
                    rows = old + [json.dumps(x, ensure_ascii=False) for x in r['rows']]
                    _write(div_path(r['id']), '\n'.join(rows[-MAX_ROWS:]) + '\n')
            except Exception:
                pass


def _merged(qid):
    import scheduler
    return any(q['id'] == qid and q['state'] in scheduler.MERGED for q in scheduler.load_quests())


def _outcomes(started):
    """started = {card: when only the proposal would have started it} -> those that were parked later, or whose build failed."""
    import scheduler
    bad = {q['id'] for q in scheduler.load_quests() if q['id'] in started and q['state'] == 'parked'}
    try:
        with open(os.path.join(paths.get('STATE'), 'scheduler-actions.jsonl'), encoding='utf-8', errors='replace') as f:
            for line in f:
                try:
                    a = json.loads(line)
                    if a.get('id') in started and a.get('action') in HARMFUL_ACTIONS and \
                            datetime.datetime.strptime(a['ts'], TS_FMT) >= datetime.datetime.strptime(started[a['id']], TS_FMT):
                        bad.add(a['id'])
                except (ValueError, KeyError, TypeError, AttributeError):      # a cut or foreign line: only that one is skipped
                    continue
    except OSError:
        pass
    return sorted(bad)


def gate(pid):
    """The gate at the end of the period: {'passed', 'reason', 'ticks', 'errors', 'decisions'}."""
    s = stats(pid)
    out = {k: s[k] for k in ('ticks', 'errors', 'decisions')}
    if s['ticks'] < MIN_TICKS or s['decisions'] < MIN_DECISIONS:
        why = f'too few decisions ({s["ticks"]} ticks, {s["decisions"]} decisions)'
    elif s['errors'] > ERROR_CEILING * s['ticks']:
        why = f'evaluation errors on {s["errors"]}/{s["ticks"]} ticks'
    else:
        bad = _outcomes(s['started'])
        why = f'harmful divergence: would have started {", ".join(bad)}' if bad else None
    return {'passed': why is None, 'reason': why, **out}


def step(p, ps, now):
    """Called by advance once a tick for each proposal in Shadow. Returns a text when something changed, else None."""
    from rules import proposals
    sh = p.get('shadow') or {}
    new = None
    if sh.get('entered') != p.get('stage_at'):        # it has just come in, or come back: a new period
        sh = p['shadow'] = {'entered': p.get('stage_at'), 'state': 'waiting'}
        new = f'{p["id"]} shadow waiting'
    ts = now.isoformat(timespec='seconds')
    if sh['state'] == 'waiting':
        if p['kind'] == 'new_rule' and not _merged(p['quest_id']):
            return new
        if any(q is not p and q['stage'] == 'Shadow' and q['point'] == p['point']
               and (q.get('shadow') or {}).get('state') in ('running', 'done') for q in ps):
            return new
        days = DAYS[p['direction']]
        sh.update(state='running', started_at=ts, days=days, extended=False, path=div_path(p['id']))
        for f in (_dir(p['id'], 'shadow-stats.json'), div_path(p['id'])):
            if os.path.exists(f):
                os.remove(f)
        return f'{p["id"]} shadow started ({days}d)'
    if sh['state'] != 'running' or now < _end(sh, now):
        return None
    g = gate(p['id'])
    sh.update(state='done', gate={**g, 'at': ts})
    if not g['passed']:
        proposals._move(p, 'Refused', now, f'shadow: {g["reason"]}')
        return f'{p["id"]} refused (shadow)'
    return f'{p["id"]} shadow passed'


def _end(sh, now):
    if sh.get('until'):
        return datetime.datetime.fromisoformat(sh['until'])
    return datetime.datetime.fromisoformat(sh.get('started_at') or now.isoformat()) + datetime.timedelta(days=sh.get('days', 0))


def keep(p, now):
    """Keep in shadow: the original length once more, from the old end or from now, whichever is later."""
    sh = p.get('shadow') or {}
    if p['stage'] != 'Shadow' or sh.get('state') not in ('running', 'done') or sh.get('extended'):
        raise ValueError(f'proposal {p["id"]} cannot be kept in shadow')
    until = max(_end(sh, now), now) + datetime.timedelta(days=sh['days'])
    sh.update(state='running', days=sh['days'] * 2, extended=True, until=until.isoformat(timespec='seconds'))
    sh.pop('gate', None)
