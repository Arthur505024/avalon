"""Split the time that cards were parked by cause (read only, standard library only). A parked period goes from park / owner-wait /
awaiting-confirmation in the history of a run record (running, done/, parked/) to the next event, or to now when the card is still there. Cards
in the work list without a run record use its stages instead (gaps of more than 30 minutes). The cause is the recorded `cause`, else the
scheduler's own sorting (quest_runner.failure_cause). "Another card" needs structured evidence: an unmerged `after` in the work list, the same
failing test id (a test_fix card for main, or another card that failed it within two days), a parked child card, a manual wait for other cards
to merge, a merge conflict, or a red main. Also measures how long child cards of a mothership wait from ready (in the work list, all `after`
merged) to their start, split by blocked_seconds into chain rule / no slot / other. Usage: python3 orchestration/sim/parked_causes.py [--runs
DIR] [--backlog FILE] [--now EPOCH] [--out FILE] [--json]"""
import argparse, datetime, json, os, re, statistics, sys, time

DAY, H = 86400, 3600
WINDOW = 2 * DAY                 # how far to look back for a failing test id; two cards that fail the same test within this time share a broken test
STAGE_GAP = 1800                 # stages in the work list: the next step began more than 30 minutes after a failure, so it counts as parked
HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.realpath(os.path.join(HERE, '..', '..'))
sys.path.insert(0, os.path.dirname(HERE))
import paths  # noqa: E402  host paths always come from the settings
try:
    from quest_runner import failure_cause as _fc   # the scheduler's own sorting; if it cannot be loaded, only the recorded cause counts
except Exception:  # pragma: no cover
    _fc = None
BACKLOG = os.path.join(REPO, 'backlog', 'tasks.json')
CAUSES = (('other_card', "blocked by another card's breakage (shared failing test, unmerged dependency, parked child, merge conflict, red main)"),
          ('own_test', 'test failure in its own change'), ('review_reject', 'review reject'),
          ('quota_vendor', 'quota or vendor unavailable'), ('owner', 'waiting for the owner'), ('deploy_lock', 'deploy lock'),
          ('other_recorded', 'other recorded cause (scope guard, build/test timeout, crash, flapping)'), ('unknown', 'unknown'))
RECORDED = ('guard', 'build_timeout', 'test_timeout', 'timeout', 'crash', 'flapping')
NON_TEST_CAUSES = ('review_reject', 'guard', 'quota', 'reviewer_failure', 'crash', 'timeout', 'test_timeout', 'build_timeout')
TID_RE = re.compile(r'\b(test_\w+(?:\.\w+){1,2})\b')                       # normalised id: module.class.method (as in failed_tests)
FAIL_RE = re.compile(r'^(?:FAIL|ERROR): (\S+) \(([^)\s]*)\)', re.M)         # raw unittest output, same as merge_verify.FAIL_RE
CHILD_RE = re.compile(r'^(?:parked at round \d+: )?child (\w+) was parked')
P0_RE = re.compile(r'\(P0 card (\w+)\)')
SERIAL_RE = re.compile(r'serialising until ([0-9a-f]{8,16})(?: and ([0-9a-f]{8,16}))? merge', re.I)
OWNER_TXT = ('triage hold', 'paused by the owner', 'paused on board', 'waiting for the owner', 'waits for the owner',
             'paused by arthur', 'waits for arthur', 'waiting for arthur', 'awaiting_confirmation')
WORKTREE_ERR = ('could not attach worktree', 'invalid reference:', 'no worktree')
STEP_CAUSE = {'test': 'test_fail', 'verify': 'test_fail', 'review': 'reviewer_failure'}   # a failed step in the work list has no cause: go by step
PARK_EVENTS = ('park', 'owner-wait', 'awaiting-confirmation')
RESET_EVENTS = ('resume', 'rescue', 'tests-ok', 'merged', 'accepted')
SRC_EVENTS = ('retry', 'park', 'refresh-fix', 'refresh-main-red', 'final-fail', 'blocked')


def _read(p):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def load_runs(runs_dir):
    """'', done/ and parked/ of quest-runs → [(sub, run)]; unreadable files are skipped."""
    out = []
    for sub in ('', 'done', 'parked'):
        d = os.path.join(runs_dir, sub)
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else ():
            r = _read(os.path.join(d, n)) if n.endswith('.json') else None
            if isinstance(r, dict):
                r.setdefault('id', n[:-5])
                out.append((sub or 'active', r))
    return out


def load_backlog(path):
    d = _read(path) or {}
    return {t['id']: t for t in (d.get('tasks') if isinstance(d, dict) else d) or [] if isinstance(t, dict) and t.get('id')}


def _hist(r):
    return [h for h in r.get('history') or [] if isinstance(h, dict) and isinstance(h.get('ts'), (int, float))]


def test_ids(text):
    """Failure text → set of normalised test ids; 'FAIL: name (where)' becomes module.class.method; only test_ names, no .py files."""
    text = str(text or '')
    ids = {where if where.endswith('.' + name) else f'{where}.{name}' for name, where in FAIL_RE.findall(text)}
    ids |= set(TID_RE.findall(FAIL_RE.sub('', text)))      # FAIL lines are read already: the module.class in brackets is not another id
    return {i for i in ids if i.split('.')[0].startswith('test_') and i.count('.') >= 1 and not i.endswith('.py')}


def _row_text(h):
    p = h.get('params') or {}
    return ' '.join(str(x or '') for x in (h.get('detail'), h.get('why'), ' '.join(p.get('tests') or []) if isinstance(p, dict) else ''))


def merged_at(r):
    hs = _hist(r)
    return next((h['ts'] for h in hs if h.get('event') == 'merged'), None) or \
        next((h['ts'] for h in reversed(hs) if h.get('event') == 'done'), None)


def dep_done_at(dep_id, by_id, backlog):
    """When the predecessor was merged (or closed); None if it is neither."""
    r = by_id.get(dep_id)
    if r is not None:
        return merged_at(r)
    t = backlog.get(dep_id) or {}
    return t.get('closed_at') if t.get('status') == 'done' else None


def _after_ids(task):
    a = (task or {}).get('after') or []
    return [a] if isinstance(a, str) else [x for x in a if isinstance(x, str) and x]


def stretches_from_runs(runs, now):
    """Every parked period as {id, start, end, hours, event, cause, text, tests, src}; tests: only the failing ids of that attempt."""
    out = []
    for sub, r in runs:
        hs = _hist(r)
        fallback = str(r.get('parked_reason') or r.get('paused_reason') or '').strip()
        for i, h in enumerate(hs):
            if h.get('event') not in PARK_EVENTS:
                continue
            end = hs[i + 1]['ts'] if i + 1 < len(hs) else (now if sub in ('parked', 'active') else None)
            if end is None or end < h['ts']:
                continue
            lo = 0
            for k in range(i - 1, -1, -1):
                if hs[k].get('event') in RESET_EVENTS:
                    lo = k + 1
                    break
            prior = [x for x in hs[lo:i + 1] if x.get('event') in SRC_EVENTS and h['ts'] - x['ts'] <= WINDOW]
            text = _row_text(h).strip() or fallback
            out.append({'id': r['id'], 'start': h['ts'], 'end': end, 'hours': (end - h['ts']) / H, 'event': h['event'],
                        'cause': h.get('cause'), 'text': text, 'src': 'runs',
                        'tests': set().union(*(test_ids(_row_text(x)) for x in prior)) if prior else test_ids(text),
                        'main_red': any(x.get('event') == 'refresh-main-red' or (x.get('rule') == 'main_red') for x in prior)})
    return out


def stretches_from_backlog(backlog, skip, now):
    """Cards without a run record: gaps longer than STAGE_GAP after a failed stage; for a paused card, from its last step to now."""
    out = []
    for t in backlog.values():
        if t['id'] in skip:
            continue
        ss = sorted((s for s in t.get('stages') or [] if isinstance(s, dict) and isinstance(s.get('ended'), (int, float))),
                    key=lambda s: s.get('started') or 0)
        for j, s in enumerate(ss):
            last = j + 1 == len(ss)
            end = now if last and t.get('status') == 'paused' else (None if last else ss[j + 1].get('started'))
            if end is None or end - s['ended'] < STAGE_GAP or (s.get('outcome') == 'ok' and not last):
                continue
            text = (str(t.get('paused_reason') or '') if last else '') or str(s.get('summary') or '')
            if last and t.get('triage_hold'):
                text = 'triage hold ' + text
            cause = 'review_reject' if s.get('outcome') == 'reject' else ('quota' if 'out of quota' in text else None)
            if cause is None and _fc and (not text.strip() or _fc(text)[0] == 'other') and s.get('outcome') == 'fail':
                cause = STEP_CAUSE.get(s.get('step'))
            out.append({'id': t['id'], 'start': s['ended'], 'end': end, 'hours': (end - s['ended']) / H, 'event': 'park',
                        'cause': cause, 'text': text, 'src': 'backlog', 'tests': test_ids(text) | test_ids(s.get('summary')),
                        'main_red': 'main needs a fix' in text})
    return out


def cause_of(iv):
    """The recorded cause, else the scheduler's failure_cause (the same words as on the board and in rescue)."""
    if iv['cause']:
        return iv['cause']
    return _fc(iv['text'])[0] if _fc and iv['text'].strip() else None


def _is_worktree_err(text):
    low = str(text or '').lower()
    return any(p in low for p in WORKTREE_ERR)


def blockers(iv, ivs, fixes, backlog, by_id):
    """Structured evidence → [(card id, 'sure' | 'maybe', rule)]; empty means it is not another card."""
    out, c = [], cause_of(iv)
    if iv['event'] in ('owner-wait', 'awaiting-confirmation'):
        return out
    for dep in _after_ids(backlog.get(iv['id'])):       # started and failed before an `after` in the work list was merged
        done_ts = dep_done_at(dep, by_id, backlog)
        if done_ts is None or done_ts > iv['start']:
            out.append((dep, 'sure', 'dependency in Backlog after not merged yet'))
    if m := CHILD_RE.match(iv['text']):
        out.append((m.group(1), 'sure', 'mothership child parked'))
    if m := SERIAL_RE.search(iv['text']):
        for cid in (m.group(1), m.group(2)):
            if cid:
                out.append((cid, 'sure', 'serialised waiting for another card to merge'))
    if m := P0_RE.search(iv['text']):
        out.append((m.group(1), 'sure', 'red main (P0 test-fix card)'))
    elif iv['main_red']:
        out.append(('?', 'maybe', 'red main event before the park'))
    if iv['tests'] and c not in NON_TEST_CAUSES and not CHILD_RE.match(iv['text']):
        for fid, (tids, opened, closed) in fixes.items():   # a card that fixes a test on main: the test was broken there while the card was open
            if iv['tests'] & tids and opened - WINDOW <= iv['start'] and (closed is None or closed > iv['start']):
                out.append((fid, 'sure', 'shared failing test (main test-fix card open)'))
        for o in ivs:
            if o['id'] != iv['id'] and o['tests'] and iv['tests'] & o['tests'] and abs(o['start'] - iv['start']) <= WINDOW:
                out.append((o['id'], 'sure', 'shared failing test (another card failed the same test)'))
    if c == 'merge_conflict' and not _is_worktree_err(iv['text']):
        out.append(('?', 'maybe', 'merge conflict with a card merged first'))
    seen = set()
    return [b for b in out if not (b[0] in seen or seen.add(b[0]))]


def classify(iv, ivs, fixes, backlog):
    """One parked period → a code from CAUSES: owner > deploy lock > another card > quota/vendor > review > own test > other recorded > unknown."""
    low, c = iv['text'].lower(), cause_of(iv)
    if iv['event'] in ('owner-wait', 'awaiting-confirmation') or c == 'owner_request' or any(p in low for p in OWNER_TXT):
        return 'owner'
    if c == 'deploy_lock' or 'deploy lock' in low:
        return 'deploy_lock'
    if iv['blockers']:
        return 'other_card'
    if c == 'merge_conflict' and _is_worktree_err(iv['text']):
        return 'other_recorded'
    if c in ('quota', 'reviewer_failure'):
        return 'quota_vendor'
    if c == 'review_reject':
        return 'review_reject'
    if c == 'test_fail':
        return 'own_test'
    return 'other_recorded' if c in RECORDED else 'unknown'


def test_fixes(backlog):
    """Cards in the work list that fix a test on main (test_fix): {card id: (set of test ids, opened, closed or None)}."""
    return {t['id']: (set(str(t['test_fix']).split()), t.get('added') or 0, t.get('closed_at') if t.get('status') == 'done' else None)
            for t in backlog.values() if t.get('test_fix')}


def _row(ivs):
    hs = [i['hours'] for i in ivs]
    ex = list(dict.fromkeys(i['id'] for i in sorted(ivs, key=lambda i: -i['hours'])))[:3]
    lo = sum(i['hours'] for i in ivs if i['avoid'] == 'sure')
    hi = lo + sum(i['hours'] for i in ivs if i['avoid'] == 'maybe')
    return {'count': len(ivs), 'hours': round(sum(hs), 1), 'median_h': round(statistics.median(hs), 1) if hs else 0,
            'graph_avoidable_h': [round(lo, 1), round(hi, 1)], 'examples': ex}


def summarize(ivs):
    tot = sum(i['hours'] for i in ivs)
    rows = {k: _row([i for i in ivs if i['kind'] == k]) for k, _ in CAUSES}
    sure = sum(i['hours'] for i in ivs if i['avoid'] == 'sure')
    maybe = sum(i['hours'] for i in ivs if i['avoid'] == 'maybe')
    rules = {}
    for i in ivs:
        if i['kind'] != 'other_card':
            continue
        for _, _, rule in i['blockers'][:1]:
            rules[rule] = rules.get(rule, 0.0) + i['hours']
    rules = {k: round(v, 1) for k, v in sorted(rules.items(), key=lambda kv: -kv[1])}
    return {'total_hours': round(tot, 1), 'count': len(ivs), 'by_cause': rows, 'other_card_rules': rules,
            'from_backlog': sum(1 for i in ivs if i['src'] == 'backlog'),
            'unknown_share': round(rows['unknown']['hours'] / tot, 4) if tot else 0,
            'graph_avoidable_h': [round(sure, 1), round(sure + maybe, 1)]}


def child_waits(backlog, runs_by_id, now, since=0):
    """Child cards of a mothership: the wait from ready (all predecessors merged) to the start, split by blocked_seconds into chain rule /
    refused by a start rule (no slot) / other block / not recorded; also the hours from added to ready spent on predecessors."""
    tot = {'dep_wait_h': 0.0, 'ready_wait_h': 0.0, 'chain_h': 0.0, 'start_denied_h': 0.0, 'other_blocked_h': 0.0, 'unblocked_h': 0.0}
    n, waiting, ex = 0, 0, []
    for t in backlog.values():
        if not t.get('parent') or not t.get('added') or t['added'] < since:
            continue
        dep_ts = [dep_done_at(d, runs_by_id, backlog) for d in _after_ids(t)]
        ready = max([t['added']] + [x for x in dep_ts if isinstance(x, (int, float))])
        r = runs_by_id.get(t['id']) or {}
        ss = [s.get('started') for s in t.get('stages') or [] if isinstance(s, dict) and isinstance(s.get('started'), (int, float))]
        start = r.get('started') or (min(ss) if ss else None)
        if start is None:
            waiting += t.get('status') == 'todo'
            continue
        dep_wait = max(0, min(start, ready) - t['added'])
        wait = max(0, start - ready)
        b = {k: v for k, v in (t.get('blocked_seconds') or {}).items() if isinstance(v, (int, float))}
        parts = {'chain_h': sum(v for k, v in b.items() if k.startswith('chain')), 'start_denied_h': b.get('start_denied', 0),
                 'other_blocked_h': sum(v for k, v in b.items() if not k.startswith('chain') and k != 'start_denied')}
        s = sum(parts.values())
        scale = min(1.0, wait / s) if s else 1.0
        tot['dep_wait_h'] += dep_wait / H
        tot['ready_wait_h'] += wait / H
        for k, v in parts.items():
            tot[k] += v * scale / H
        tot['unblocked_h'] += max(0, wait - s) / H
        n += 1
        ex.append((wait, t['id']))
    return {'count': n, 'still_queued': waiting, **{k: round(v, 1) for k, v in tot.items()},
            'examples': [k for _, k in sorted(ex, reverse=True)[:3]]}


def deploy_busy_stats(runs, since=0):
    """How often and for how many hours the deploy step tried again because of the deploy lock (deploy-busy), while the card was not in parked/."""
    n, secs = 0, 0.0
    for _, r in runs:
        hs = _hist(r)
        for i, h in enumerate(hs[:-1]):
            if h.get('event') == 'deploy-busy' and h['ts'] >= since:
                n += 1
                secs += max(0, hs[i + 1]['ts'] - h['ts'])
    return {'count': n, 'hours': round(secs / H, 1)}


def _span_days(runs):
    ts = [h['ts'] for _, r in runs for h in _hist(r)]
    return (min(ts), max(ts), round((max(ts) - min(ts)) / DAY, 1)) if ts else (None, None, 0.0)


def analyse(runs, backlog, now):
    by_id = {r['id']: r for _, r in runs}
    ivs = stretches_from_runs(runs, now) + stretches_from_backlog(backlog, set(by_id), now)
    fixes = test_fixes(backlog)
    for i in ivs:
        i['blockers'] = []
    for i in ivs:
        i['blockers'] = blockers(i, ivs, fixes, backlog, by_id)
    for i in ivs:
        i['kind'] = classify(i, ivs, fixes, backlog)
        bs = i['blockers'] if i['kind'] == 'other_card' else []
        sure = any(v == 'sure' and (dep_done_at(b, by_id, backlog) is None or dep_done_at(b, by_id, backlog) > i['start'])
                   for b, v, _ in bs)
        i['avoid'] = 'sure' if sure else ('maybe' if bs else None)
    recent = [i for i in ivs if i['start'] >= now - 14 * DAY]
    lo_ts, hi_ts, span = _span_days(runs)
    counts = {k: sum(1 for sub, _ in runs if sub == k) for k in ('done', 'parked', 'active')}
    return {'now': now, 'runs': len(runs), 'run_counts': counts, 'span': [lo_ts, hi_ts, span],
            'all': summarize(ivs), 'last14': summarize(recent),
            'deploy_busy_all': deploy_busy_stats(runs), 'deploy_busy_last14': deploy_busy_stats(runs, now - 14 * DAY),
            'children_all': child_waits(backlog, by_id, now), 'children_last14': child_waits(backlog, by_id, now, now - 14 * DAY)}


def _fmt_range(rg):
    lo, hi = rg
    return '-' if hi == 0 else f'{lo}–{hi}'


def _utc_day(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime('%Y-%m-%d')


def render(res, source):
    L = ['# Where parked time goes (2026-12)\n', f'Source: {source}\n',
         'Command: `python3 orchestration/sim/parked_causes.py --out docs/reports/parked-causes-2026-12.md`\n']
    s, c = res['all'], res['children_all']
    if s['total_hours']:
        top = sorted(((r['hours'], lbl) for k, lbl in CAUSES for r in [s['by_cause'][k]]), reverse=True)[:3]
        lo, hi = s['graph_avoidable_h']
        oc = s['by_cause']['other_card']['hours']
        L.append('In plain words: of ' + f'{s["total_hours"]} parked hours, the biggest causes are '
                 + '; '.join(f'{lbl} ({h} h, {round(100 * h / s["total_hours"])}%)' for h, lbl in top)
                 + f'. Another card or unmerged dependency caused {oc} h ({round(100 * oc / s["total_hours"])}%), '
                 + f'so a dependency graph would turn **{lo}–{hi} h** ({round(100 * lo / s["total_hours"])}–{round(100 * hi / s["total_hours"])}%) '
                 + 'of parked time into ordinary waiting. For mothership children, waiting after becoming ready is '
                 + f'{c["ready_wait_h"]} h (on top of {c["dep_wait_h"]} h waiting for `after` predecessors to merge), mostly '
                 + max((('the chain rule', c['chain_h']), ('start-rule refusals (no free slot)', c['start_denied_h']),
                        ('unrecorded queueing / triage holds', c['unblocked_h'])), key=lambda x: x[1])[0] + '.\n')
    lo_ts, hi_ts, span = res.get('span') or (None, None, 0)
    if lo_ts and hi_ts and res['last14']['count'] == res['all']['count'] and res['all']['count'] > 0:
        L.append(f'Note: all {res["runs"]} quest run records fall within the last {span} days '
                 f'({_utc_day(lo_ts)} to {_utc_day(hi_ts)}), so the Last 14 days and All history tables match.\n')
    for key, title in (('last14', 'Last 14 days'), ('all', 'All history')):
        s, c, db = res[key], res['children_' + key], res['deploy_busy_' + key]
        lo, hi = s['graph_avoidable_h']
        L += [f'## {title}\n', f'{s["count"]} parked stretches ({s["from_backlog"]} read from Backlog stages), {s["total_hours"]} h in total. '
              f'A dependency graph would have turned **{lo}–{hi} h** of this into ordinary waiting.\n',
              '| cause | count | hours | median h | graph-avoidable h | examples |', '|---|---|---|---|---|---|']
        L += [f'| {label} | {r["count"]} | {r["hours"]} | {r["median_h"]} | {_fmt_range(r["graph_avoidable_h"])} | {", ".join(r["examples"]) or "-"} |'
              for k, label in CAUSES for r in [s['by_cause'][k]]]
        L.append('\nAnother-card hours by evidence: ' + ('; '.join(f'{k} {v} h' for k, v in s['other_card_rules'].items()) or 'none') + '.')
        if s['by_cause']['deploy_lock']['count'] == 0 and db['count']:
            L.append(f'Deploy lock note: no quest parked for deploy lock; {db["count"]} short deploy-step waits (`deploy-busy`, {db["hours"]} h total) retried in place.')
        L.append(f'\nUnknown is {round(s["unknown_share"] * 100, 1)}% of parked hours'
                 + (' — over the 20% bar, see "What is unknown".\n' if s['unknown_share'] >= 0.2 else '.\n'))
        L.append(f'Mothership children, becoming ready → started ({c["count"]} children, {c["still_queued"]} still queued; '
                 f'{c["ready_wait_h"]} h after ready, plus {c["dep_wait_h"]} h waiting for `after` predecessors before ready): '
                 f'{c["chain_h"]} h held by the chain rule, {c["start_denied_h"]} h refused by a start rule (no free slot), '
                 f'{c["other_blocked_h"]} h other blocks (quiet window, quota), {c["unblocked_h"]} h not blocked but not started (queue / holds). '
                 f'Longest after ready: {", ".join(c["examples"]) or "-"}.\n')
    L += ['## Rules used\n',
          '- A parked stretch: from a `park`, `owner-wait`, or `awaiting-confirmation` event to the next event in the quest history; '
          'still-parked or currently waiting runs count to now. Cards with no run record fall back to failed Backlog stages (gaps over 30 min).',
          '- Cause: the `cause` recorded on the park row (or run `parked_reason`); rows without one go through the scheduler\'s failure classifier. '
          'Worktree-attach reference errors recorded as `merge_conflict` are counted under other recorded causes, not merge conflicts.',
          '- Another card needs structured evidence: an unmerged Backlog `after` dependency; a parked mothership child; '
          'explicit serialisation waiting for named cards to merge; a P0 red-main card or red-main event; '
          'a failing test id (normalised to module.Class.test, scoped to the current attempt) covered by an open main test-fix card or failed by another card within 2 days; or a real merge conflict.',
          '- Graph-avoidable range: low = another-card stretches whose named blocker had not merged when this one parked; '
          'high = low + stretches whose blocker cannot be named or had already merged (merge conflict, red main without a card id, shared test with an already-merged card).',
          '- Mothership children: ready time is `max(added, max(merged/closed time of Backlog after predecessors))`. '
          'Blocked seconds on the child card are scaled down to never exceed its ready → started wait.\n',
          '## What is unknown\n',
          '- Run records keep the full park history; the Backlog keeps only the last run\'s stages, so Backlog-only stretches undercount repeat parks.',
          '- Rows before 2026-12-07 have no `cause`; when the classifier finds no known phrase they land in unknown.',
          '- Backlog `blocked_seconds` accumulates from when a child is queued, not only after it becomes ready, and whole-queue holds (triage hold) do not write blocked seconds; '
          'scaling to ready → started avoids double-counting predecessor wait, while unblocked hours remain an upper bound on true slot shortage.',
          '- A failing test only links two cards when its id was printed in the current attempt; truncated logs cannot be linked.']
    return '\n'.join(L) + '\n'


def _display_path(p):
    rp = os.path.realpath(p)
    if rp == REPO or rp.startswith(REPO + os.sep):
        return os.path.relpath(rp, REPO)
    return paths.short(p)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--runs', default=None, help='quest-runs folder (default: <paths.STATE>/quest-runs)')
    ap.add_argument('--backlog', default=BACKLOG)
    ap.add_argument('--now', type=float, default=None)
    ap.add_argument('--source', default=None, help='source line printed at the top of the report')
    ap.add_argument('--out')
    ap.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    a.runs = a.runs or os.path.join(paths.get('STATE'), 'quest-runs')
    runs = load_runs(a.runs)
    now = a.now if a.now is not None else time.time()
    res = analyse(runs, load_backlog(a.backlog), now)
    rc = res['run_counts']
    ts_str = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    src = a.source or (f'{len(runs)} quest run records ({rc["done"]} done, {rc["parked"]} parked, {rc["active"]} active) '
                       f'from {_display_path(a.runs)} and {_display_path(a.backlog)} (measured {ts_str}).')
    text = json.dumps(res, indent=1, default=sorted) if a.json else render(res, src)
    if a.out:
        with open(a.out, 'w') as f:
            f.write(text)
    else:
        sys.stdout.write(text)


if __name__ == '__main__':
    main()
