#!/usr/bin/env python3
"""Rule-sim deck export (step 1/7): one entry per finished or parked QUEST, read-only.

  python3 orchestration/sim/deck.py export --out <file> [--state <dir>] [--backlog <tasks.json>]
  python3 orchestration/sim/deck.py freeze --in <raw deck> --out <fixture> [--rm-in]

freeze = an anonymized copy for tests/fixtures: each quest keeps only FREEZE_KEYS (stage entries only STAGE_KEYS,
quota only numbers); any title/body/prompt text and unknown keys are dropped; the header keeps its counts.
--rm-in deletes the raw export after the fixture is written.

Sources (state dir from paths.STATE; nothing in it is written):
- quest-runs/done/<id>.json and quest-runs/parked/<id>.json (quest_runner state files: started, grade, crew/agent,
  files, stages[], history[], ledger);
- the quest ledger: the run's own 'ledger', else the last quest-events.jsonl row with field='ledger';
- quota-history.jsonl: only counted in the header (the ledger already holds the per-quest quota delta).
- cutoff: the earliest ts in scheduler-actions.jsonl, else the earliest 'timestamp' in shadow_decisions.jsonl,
  else FALLBACK_CUTOFF (the scheduler spec date). Runs started before the cutoff are excluded.

Differences from the plan, matched to the real records:
- priority, arrival ('added') and after/chain live on the Backlog card, not in the state dir: they are read
  read-only from <CORE>/backlog/tasks.json; a card missing there gives None and arrival falls back to run 'started'.
- quota windows are the ones quota-history records ('5h', 'week', 'fable_week'), not '5h'/'weekly'.
- stage records ('stages') exist only on runs closed after the stage log was added; older runs give stages={}.
  Steps other than build/test/review/merge/deploy (scope, plan, verify, post, confirm, refresh) are kept as is.
- vendor = who finished the build, not who was picked first: crew/agent keep the first pick after an escalation
  switches vendor, and the ledger can hold build/gemini then build/claude. Order: built_by > last ledger build
  provider > last history agent > crew/agent > last ledger provider > a single quota_delta_pct key (heavy runs
  have no crew and only step=review). build_vendors lists every ledger build provider in order.
- merged_ts = ts of the last history 'merged' event (done runs only; None when missing).
- retries / parks = history events 'retry' / 'park'; park cause = the 'cause' of the last 'park' event (None for done runs).
"""
import argparse, json, os, sys, time
from datetime import datetime

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import paths  # noqa: E402

FALLBACK_CUTOFF = 1796313600          # 2026-12-04T00:00+08:00, the scheduler spec date
MAIN_STEPS = ('build', 'test', 'review', 'merge', 'deploy')


def _json(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _jsonl(path):
    try:
        with open(path, encoding='utf-8') as f:
            lines = f.readlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append(r)
    return out


def _ts(v):
    """int seconds from an int/float or an ISO string; anything else -> None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str):
        try:
            return int(datetime.fromisoformat(v.replace('Z', '+00:00')).timestamp())
        except ValueError:
            try:
                return int(datetime.strptime(v, '%Y-%m-%dT%H:%M:%S%z').timestamp())
            except ValueError:
                return None
    return None


def cutoff(state):
    """(ts, source): the earliest scheduler decision record, else the fallback constant."""
    for name, key in (('scheduler-actions.jsonl', 'ts'), ('shadow_decisions.jsonl', 'timestamp')):
        ts = [t for t in (_ts(r.get(key)) for r in _jsonl(os.path.join(state, name))) if t is not None]
        if ts:
            return min(ts), name
    return FALLBACK_CUTOFF, 'fallback'


def _ledgers(state):
    out = {}
    for r in _jsonl(os.path.join(state, 'quest-events.jsonl')):
        if r.get('field') == 'ledger' and isinstance(r.get('ledger'), dict) and r.get('id'):
            out[r['id']] = r['ledger']            # append-only: last wins
    return out


def _stages(run):
    out = {}
    for s in run.get('stages') or []:
        if not isinstance(s, dict) or not s.get('step'):
            continue
        e = out.setdefault(str(s['step']), {'seconds': 0, 'attempts': 0, 'outcome': None, 'outcomes': []})
        e['seconds'] += s.get('seconds') if isinstance(s.get('seconds'), (int, float)) else 0
        e['attempts'] += 1
        e['outcome'] = s.get('outcome')
        e['outcomes'].append(s.get('outcome'))
    return out


def _name(v):
    """'claude opus' / 'codex/gpt' / ['gemini', 'pro'] -> the vendor token."""
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    if not isinstance(v, str) or not v.strip():
        return None
    return v.strip().split()[0].split('/')[0].split(':')[0] or None


def _vendor(run, ledger):
    """Who finished the work: built_by (quest_runner: the last builder who really built) > the LAST ledger build
    provider > the last history agent (launch, escalation, plan-launch) > crew[0] / agent (the first pick; stale
    after a vendor switch) > the last ledger step provider > the only quota_delta_pct key."""
    steps = [s for s in (ledger or {}).get('steps') or [] if isinstance(s, dict) and _name(s.get('provider'))]
    builds = [s for s in steps if s.get('step') == 'build']
    hist = [e for e in run.get('history') or [] if isinstance(e, dict) and _name(e.get('agent'))]
    for v in (run.get('built_by'), builds[-1]['provider'] if builds else None,
              hist[-1]['agent'] if hist else None, run.get('crew'), run.get('agent'),
              steps[-1]['provider'] if steps else None):
        if _name(v):
            return _name(v)
    q = (ledger or {}).get('quota_delta_pct')
    return next(iter(q)) if isinstance(q, dict) and len(q) == 1 else None


def _build_vendors(ledger):
    """Every ledger build provider in order (shows retries that switched vendor)."""
    return [_name(s.get('provider')) for s in (ledger or {}).get('steps') or []
            if isinstance(s, dict) and s.get('step') == 'build' and _name(s.get('provider'))]


def entry(run, where, task, ledger):
    hist = [e for e in run.get('history') or [] if isinstance(e, dict)]
    park = next((e for e in reversed(hist) if e.get('event') == 'park'), None)
    merged = next((e for e in reversed(hist) if e.get('event') == 'merged'), None)
    stages = _stages(run)
    after = task.get('after')
    return {'id': run.get('id'), 'outcome': where,
            'arrival_ts': _ts(task.get('added')) or _ts(run.get('started')), 'started_ts': _ts(run.get('started')),
            'merged_ts': _ts(merged.get('ts')) if merged and where == 'done' else None,
            'grade': run.get('grade') or task.get('grade'), 'priority': task.get('priority'),
            'vendor': _vendor(run, ledger), 'build_vendors': _build_vendors(ledger),
            'stages': {**{k: stages.get(k) for k in MAIN_STEPS}, **stages},
            'has_stages': bool(stages), 'rounds': run.get('round'),
            'retries': sum(1 for e in hist if e.get('event') == 'retry'),
            'parks': sum(1 for e in hist if e.get('event') == 'park'),   # every park, rescued ones too (sim replays them)
            'park_cause': (park.get('cause') or 'other') if where == 'parked' and park else None,
            'quota_used_pct': (ledger or {}).get('quota_delta_pct') if isinstance((ledger or {}).get('quota_delta_pct'), dict) else None,
            'quota_dirty': (ledger or {}).get('dirty'),
            'files': [f for f in run.get('files') or [] if isinstance(f, str)],
            'after': [after] if isinstance(after, str) else [a for a in after or [] if isinstance(a, str)],
            'chain': task.get('chain')}


def build(state, backlog=None):
    bl = _json(backlog) if backlog else None
    tasks = {t['id']: t for t in (bl or {}).get('tasks', []) if isinstance(t, dict) and t.get('id')} if isinstance(bl, dict) else {}
    ledgers = _ledgers(state)
    cut, cut_src = cutoff(state)
    counts, quests, excluded = {}, [], 0
    for where in ('done', 'parked'):
        d = os.path.join(state, 'quest-runs', where)
        names = sorted(n for n in os.listdir(d) if n.endswith('.json')) if os.path.isdir(d) else []
        counts[where] = len(names)
        for n in names:
            run = _json(os.path.join(d, n))
            if not isinstance(run, dict):
                excluded += 1
                continue
            run.setdefault('id', n[:-5])
            started = _ts(run.get('started'))
            if started is None or started < cut:
                excluded += 1
                continue
            led = run['ledger'] if isinstance(run.get('ledger'), dict) else ledgers.get(run['id'])
            quests.append(entry(run, where, tasks.get(run['id']) or {}, led))
    quests.sort(key=lambda q: (q['arrival_ts'] or 0, q['id']))
    counts['ledger'] = len(ledgers)
    counts['quota_history'] = len(_jsonl(os.path.join(state, 'quota-history.jsonl')))
    counts['backlog_cards'] = len(tasks)
    return {'header': {'v': 1, 'generated': int(time.time()), 'sources': counts, 'excluded': excluded,
                       'cutoff': cut, 'cutoff_source': cut_src, 'quests': len(quests),
                       'with_stages': sum(1 for q in quests if q['has_stages'])},
            'quests': quests}


SCALAR_KEYS = ('id', 'outcome', 'arrival_ts', 'started_ts', 'merged_ts', 'grade', 'priority', 'vendor',
               'has_stages', 'rounds', 'retries', 'parks', 'park_cause', 'quota_dirty', 'chain')
LIST_KEYS = ('build_vendors', 'files', 'after')
FREEZE_KEYS = SCALAR_KEYS + LIST_KEYS + ('stages', 'quota_used_pct')
STAGE_KEYS = ('seconds', 'attempts', 'outcome', 'outcomes')
HEADER_KEYS = ('v', 'generated', 'sources', 'excluded', 'cutoff', 'cutoff_source', 'quests', 'with_stages')


def _scalar(v):
    return v if v is None or isinstance(v, (str, int, float, bool)) else None


def _quota(v):
    """{vendor: {window: number}} with only numeric leaves; anything else dropped."""
    if not isinstance(v, dict):
        return None
    out = {}
    for k, w in v.items():
        if isinstance(w, dict):
            out[str(k)] = {str(a): b for a, b in w.items()
                           if isinstance(b, (int, float)) and not isinstance(b, bool)}
    return out


def freeze_quest(q):
    out = {k: _scalar(q.get(k)) for k in SCALAR_KEYS}
    out.update({k: [_scalar(x) for x in q.get(k) or [] if isinstance(x, str)] for k in LIST_KEYS})
    st = q.get('stages') if isinstance(q.get('stages'), dict) else {}
    out['stages'] = {str(k): ({f: v[f] for f in STAGE_KEYS if f in v} if isinstance(v, dict) else None)
                     for k, v in st.items()}
    for v in out['stages'].values():
        if v and 'outcomes' in v:
            v['outcomes'] = [_scalar(x) for x in v['outcomes'] or []] if isinstance(v['outcomes'], list) else []
        if v and 'outcome' in v:
            v['outcome'] = _scalar(v['outcome'])
    out['quota_used_pct'] = _quota(q.get('quota_used_pct'))
    return out


def freeze(raw):
    """Anonymized deck: allowed keys only; header counts preserved."""
    h = raw.get('header') if isinstance(raw.get('header'), dict) else {}
    quests = [freeze_quest(q) for q in raw.get('quests') or [] if isinstance(q, dict)]
    header = {k: h[k] for k in HEADER_KEYS if k in h}
    header['frozen'] = True
    return {'header': header, 'quests': quests}


def main(argv=None):
    ap = argparse.ArgumentParser(prog='deck.py')
    sub = ap.add_subparsers(dest='cmd', required=True)
    ex = sub.add_parser('export')
    ex.add_argument('--out', required=True)
    ex.add_argument('--state', default=None)
    ex.add_argument('--backlog', default=None)
    fr = sub.add_parser('freeze')
    fr.add_argument('--in', dest='inp', required=True)
    fr.add_argument('--out', required=True)
    fr.add_argument('--rm-in', action='store_true')
    a = ap.parse_args(argv)
    if a.cmd == 'freeze':
        raw = _json(a.inp)
        if not isinstance(raw, dict):
            print(f'cannot read raw deck {a.inp}', file=sys.stderr)
            return 1
        deck = freeze(raw)
        with open(a.out, 'w', encoding='utf-8') as f:
            json.dump(deck, f, ensure_ascii=False, indent=1)
        if a.rm_in:
            os.remove(a.inp)
        print(f"froze {len(deck['quests'])} quests (header says {deck['header'].get('quests')}) -> {a.out}")
        return 0
    deck = build(a.state or paths.get('STATE'), a.backlog or os.path.join(paths.get('CORE'), 'backlog', 'tasks.json'))
    with open(a.out, 'w', encoding='utf-8') as f:
        json.dump(deck, f, ensure_ascii=False, indent=1)
    h = deck['header']
    print(f"{h['quests']} quests ({h['with_stages']} with stage records), {h['excluded']} excluded, "
          f"cutoff {h['cutoff']} from {h['cutoff_source']}; sources {h['sources']}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
