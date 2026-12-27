"""Turns manual resumes into data: by cause and step, share of automatic ones, weekly report, and a rule candidate after two in 14 days.
See docs/manual-resume.md. rescue.tick calls daily() once a day."""
import collections, contextlib, datetime, json, os, re, time
import nightly, paths                          # orchestration/ is in sys.path already (rescue.metrics() loads this)

DAY, WINDOW_DAYS, TRIGGER_DAYS, TRIGGER_COUNT = 86400, 7, 14, 2
NO_PATTERN = ('unrecorded',)               # old rows without a code are no pattern; 'other' is grouped by the text of --why


def events(state=None):
    """All resumes in the histories of cards (running, parked/, done/): [{id, kind (manual/automatic), ts, step, cause, waited_h, why}]."""
    base, out = os.path.join(state or paths.STATE, 'quest-runs'), []
    for sub in ('', 'parked', 'done'):
        d = os.path.join(base, sub)
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else ():
            st = nightly.rjson(os.path.join(d, n)) if n.endswith('.json') else None
            park = None
            for h in [h for h in (st.get('history') or [] if isinstance(st, dict) else []) if isinstance(h, dict)]:
                if h.get('event') == 'park':
                    park = h.get('ts')
                elif h.get('event') in ('resume', 'rescue') and not h.get('with_child'):
                    ts = h.get('ts') or 0
                    out.append({'id': st.get('id') or n[:-5], 'kind': 'manual' if h['event'] == 'resume' else 'automatic',
                                'ts': ts, 'step': h.get('step') or '?', 'cause': h.get('cause') or 'unrecorded',
                                'waited_h': round((ts - park) / 3600, 1) if park and ts >= park else None,
                                'why': h.get('why') or h.get('detail') or ''})
                    park = None
    for e in out:                                # pattern of 'other' = its text: only the same repair twice counts
        e['cause'] = 'other: ' + ' '.join(e['why'].lower().split())[:80] if e['cause'] == 'other' else e['cause']
    # Followers that had not started and went back to todo (chain_unpause) have no state file, only a row in scheduler-actions.jsonl
    lines, seen = [], [(e['id'], e['ts']) for e in out]
    with contextlib.suppress(OSError), open(os.path.join(state or paths.STATE, 'scheduler-actions.jsonl')) as f:
        lines = f.readlines()
    for line in lines:
        with contextlib.suppress(ValueError, TypeError, AttributeError, KeyError):
            a = json.loads(line)
            ts = a.get('action') == 'chain-unpause' and int(datetime.datetime.strptime(a['ts'], '%Y-%m-%dT%H:%M:%S%z').timestamp())
            if ts and a.get('step') == 'todo' and not any(i == a['id'] and abs(ts - t) <= 300 for i, t in seen):
                out.append({'id': a['id'], 'kind': 'automatic', 'ts': ts, 'step': 'todo', 'cause': 'chain_unpause', 'waited_h': None, 'why': ''})
    return out


def share(evs, now, days=WINDOW_DAYS):
    """Automatic / all resumes of the last days; None when there were none."""
    recent = [e for e in evs if now - e['ts'] <= days * DAY]
    auto = sum(e['kind'] == 'automatic' for e in recent)
    return {'manual': len(recent) - auto, 'automatic': auto, 'auto_share': round(auto / len(recent), 3) if recent else None}


def group(evs, now, days=WINDOW_DAYS):
    """Manual resumes of the last days by (cause, step): [(cause, step, count, mean hours waited, ids)], most frequent first."""
    g = collections.defaultdict(list)
    for e in evs:
        if e['kind'] == 'manual' and 0 <= now - e['ts'] <= days * DAY:
            g[(e['cause'], e['step'])].append(e)
    rows = [(c, s, len(es), round(sum(w) / len(w), 1) if (w := [e['waited_h'] for e in es if e['waited_h'] is not None]) else None,
             sorted({e['id'] for e in es})) for (c, s), es in g.items()]
    return sorted(rows, key=lambda r: (-r[2], r[0], r[1]))


def _mentioned(code, backlog=None):
    """Does an open card, or an open proposal or candidate, mention this code?"""
    import scheduler
    for t in (nightly.rjson(backlog or scheduler.BACKLOG) or {}).get('tasks') or []:
        if isinstance(t, dict) and t.get('status') not in ('done', 'cancelled', 'canceled', 'dropped', 'rejected') and code in json.dumps(t, ensure_ascii=False):
            return True
    from rules import proposals
    data = proposals.load()
    live = {p['id']: p for p in data['proposals'] if p.get('stage') not in proposals.CLOSED}
    return any(code in json.dumps(x, ensure_ascii=False) for x in list(live.values()) + [
        c for c in data['candidates'] if not c.get('proposal_id') or c['proposal_id'] in live])


def propose(evs, now, backlog=None):
    """The same code and step at least twice by hand within 14 days, and nobody has mentioned it: store one rule candidate per code. Returns them."""
    from rules import proposals
    out, seen = [], set()
    for cause, step, n, wait, ids in group(evs, now, TRIGGER_DAYS):
        if n < TRIGGER_COUNT or cause in NO_PATTERN or cause in seen or _mentioned(cause, backlog):
            continue
        seen.add(cause)
        ex = [f'{e["id"]} @ {time.strftime("%m-%d %H:%M", time.gmtime(e["ts"] + 28800))}: {e["why"][:200]}' for e in evs
              if e['kind'] == 'manual' and e['cause'] == cause and e['step'] == step and now - e['ts'] <= TRIGGER_DAYS * DAY]
        out.append(proposals.add_candidate(        # a new rule needs a card when it is promoted: take one of the examples
            {'kind': 'new_rule', 'point': 'rescue', 'rule_id': 'auto_' + re.sub(r'\W+', '_', cause).strip('_')[:60],
             'quest_id': ids[-1], 'cause': cause, 'step': step,
             'evidence': ex, 'note': f'{n} manual resumes with cause {cause} at step {step} in {TRIGGER_DAYS} days'},
            'interventions', f'{cause} fixed by hand {n} times at {step}'))
    return out


def _week(now):
    d = datetime.datetime.fromtimestamp(now, datetime.timezone(datetime.timedelta(hours=8))).date() - datetime.timedelta(days=7)
    return '{}-W{:02d}'.format(*d.isocalendar()[:2])


_report = lambda now: os.path.join(paths.CORE, 'docs', 'reports', f'interventions-{_week(now)}.md')  # noqa: E731


def weekly(now=None, write=False, state=None):
    """Report of the last 7 days (markdown). write=True: <CORE>/docs/reports/interventions-<last week>.md."""
    now = time.time() if now is None else now
    sh, rows = share(evs := events(state), now), group(evs, now)
    pct = 'n/a' if sh['auto_share'] is None else f'{sh["auto_share"] * 100:.0f}%'
    md = [f'# Interventions {_week(now)}', '',
          f'Last {WINDOW_DAYS} days: {sh["manual"]} manual resumes, {sh["automatic"]} automatic rescues; automatic share {pct}.', '',
          '| cause | step | count | avg hours waited | cards |', '|---|---|---|---|---|']
    md += [f'| {c} | {s} | {n} | {"-" if w is None else w} | {", ".join(ids)} |' for c, s, n, w, ids in rows] or ['| - | - | 0 | - | - |']
    out = {'week': _week(now), 'share': sh, 'rows': rows, 'markdown': '\n'.join(md) + '\n'}
    if write:
        os.makedirs(os.path.dirname(out.setdefault('path', _report(now))), exist_ok=True)
        with open(out['path'], 'w') as f:
            f.write(out['markdown'])
    return out


def export(sh, now):
    os.makedirs(d := os.path.join(paths.STATE, 'metrics'), exist_ok=True)
    nightly.wjson(os.path.join(d, 'interventions.json'), dict(sh, window_days=WINDOW_DAYS, updated=int(now)))
    tmp = os.path.join(d, f'.interventions.{os.getpid()}.tmp')   # written without any resume too (NaN): no old value stays
    with open(tmp, 'w') as f:
        f.write('# HELP avalon_rescue_auto_share Automatic rescues / all un-parkings, last 7 days\n'
                '# TYPE avalon_rescue_auto_share gauge\navalon_rescue_auto_share '
                f'{"NaN" if sh["auto_share"] is None else sh["auto_share"]}\n')
    os.replace(tmp, os.path.join(d, 'interventions.prom'))


def daily(now=None, backlog=None):
    """Once a day (Taipei): write the share, look for patterns, and write last week's report if it is missing and there was any resume."""
    now = time.time() if now is None else now
    mark, day = os.path.join(paths.STATE, 'interventions-run.json'), int((now + 28800) // DAY)
    if (nightly.rjson(mark) or {}).get('day') == day:
        return None
    nightly.wjson(mark, {'day': day})
    export(share(evs := events(), now), now)
    done = {'candidates': [c['id'] for c in propose(evs, now, backlog)]}
    if not os.path.exists(_report(now)) and any(0 <= now - e['ts'] <= WINDOW_DAYS * DAY for e in evs):
        done['report'] = weekly(now, write=True)['path']
    return done
