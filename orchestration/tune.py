#!/usr/bin/env python3
"""Adjusts the choice of models by evidence, so that the owner does not have to.

Reads the ledger (<STATE>/conductor-ledgers/ledger.jsonl: to, kind, model, seconds, tokens, ok, stopped, frm) and the reviews by other vendors.
Writes stats, history and ts to <STATE>/model-tuning.json, and adjustments to model-tuning.json in the settings repository (a commit "ai: tune",
only when something other than ts changed).
  stats: per vendor, kind of job and model: runs, share of successes (a rejected review is a failure; stopped jobs, tests and runs without quota or sign-in do not count), median
  tokens and seconds.
  adjustments: used by decide.pick(); they move a choice within the models in use, and each has a reason, a time and a basis:
    cheaper - from quality alone (reviews by another vendor), not from "it finished": the cheaper model has at least tune_cheaper_min_reviews
              reviews, the stronger one tune_compare_min_reviews, and their pass rates differ by at most tune_cheaper_within. Then the cheaper one
              is used, unless quota would be wasted. basis = reviews.
    weak    - a model with at least tune_weak_min_runs runs succeeds in less than tune_weak_below of them, and the stronger one does better:
              use the stronger one for this kind of job. Not finishing counts as evidence here. basis = reviews or completion.
    Quality also has the opinion of Jev about replies (judged_ok, judged_conf in the ledger; skills/jev/gate.py), only when it is sure enough.
    It weighs jev.judged_weight of policy.json (0.5, at most 0.9: always less than a review), and nothing for a job that has a review.
  An adjustment ends when its models have not run for tune_decay_days days.
  history: the last 50 adjustments added or removed.
  Auto (when model_matrix.auto_settings() is on): fills the tuned layer of the matrix from goal, grade and reviews (auto_run).
  tune.py            compute and write (every hour by checks.py, "Model tuning")
  tune.py --show     print the present adjustments
"""
import json, os, re, statistics, sys, time

import conductor_ledgers
import paths

HERE = os.path.dirname(os.path.abspath(__file__))
CORE = os.path.dirname(HERE)
STATE = paths.STATE
LEDGER = f'{STATE}/{conductor_ledgers.LEDGER}'
OUT = f'{STATE}/model-tuning.json'
BACKLOG = f'{CORE}/backlog/tasks.json'
SETTINGS = 'model-tuning.json'      # adjustments: in the settings repository; ts, history and stats: in OUT, not committed
_HOME_STATE = STATE                 # another state folder (tests): all of it goes into OUT
POLICY = f'{HERE}/policy.json'

DEFAULTS = {'tune_cheaper_min_reviews': 5, 'tune_compare_min_reviews': 3, 'tune_compare_min_runs': 3, 'tune_cheaper_within': 0.05,
            'tune_weak_min_runs': 6, 'tune_weak_below': 0.7, 'tune_decay_days': 14}

# Verdict in the text of a review: look for "failed" first, because the Chinese word for it contains the one for "passed"
_BAD = re.compile(r'\b(reject(ed|s)?|request(ed)? changes|changes requested|(?<!no )(?<!non-)(?<!not )blocking|must fix|not ready|do not merge|needs? (work|changes)|fail(s|ed)?)\b|不通過|退回|有問題|要修', re.I)
_GOOD = re.compile(r'\b(approve[ds]?|lgtm|looks good|no (blocking )?(issues|problems)|ready to merge|pass(es|ed)?)\b|通過|沒問題', re.I)


NOT_THE_MODEL = ('quota_exhausted', 'rate_limited', 'unauthorized')     # quota used up or not signed in: says nothing about the model


def rjson(p, d=None):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return d


def verdict(summary):
    """Text of a review -> True (passed), False (not), None (cannot tell)."""
    s = summary or ''
    if _BAD.search(s):
        return False
    if _GOOD.search(s):
        return True
    return None


def _ledger_rows():
    rows = []
    try:
        with conductor_ledgers.read(LEDGER) as f:
            for l in f:
                try:
                    r = json.loads(l)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    rows.append(r)
    except OSError:
        pass
    return rows


def _reviewed_runs():
    """Cards whose last run was reviewed by another vendor with a clear verdict: [(task, last_run, passed, time of the review)]."""
    tasks = rjson(BACKLOG, [])
    tasks = tasks.get('tasks', []) if isinstance(tasks, dict) else tasks
    for t in tasks if isinstance(tasks, list) else []:
        rv, run = t.get('last_review'), t.get('last_run')
        if not (isinstance(rv, dict) and isinstance(run, dict) and run.get('model') and rv.get('ok')):
            continue
        if (rv.get('ts') or 0) < (run.get('ts') or 0):
            continue
        v = rv.get('verdict')
        v = v if isinstance(v, bool) else verdict(rv.get('summary'))
        if v is not None:
            yield t, run, v, rv.get('ts') or 0


def reviews():
    """[(agent, kind, model, passed, ts)]: only reviews after that run, with a clear verdict.
    If reviews get a field for it (last_review.verdict), this will use it."""
    return [(run.get('provider'), t.get('kind') or 'chore', run['model'], v, ts) for t, run, v, ts in _reviewed_runs()]


def _stage_reviews(t):
    """Stage log of a card -> [(run that built it, passed, time of the review)]. Each review belongs to the last build before it (actor = "vendor
    model"); its round number cannot be used (a rejection in round 1 is logged as 2). Only reviews by another vendor: not the same one or its
    family, nor an unknown one."""
    build, out = None, []
    for s in t.get('stages') or []:
        if not isinstance(s, dict):
            continue
        who = str(s.get('actor') or '').split()
        if s.get('step') == 'build':
            build = who if len(who) >= 2 else None
        elif s.get('step') == 'review' and s.get('outcome') in ('ok', 'reject') and build and who \
                and who[0] not in ('reviewer', 'scheduler', 'auto', build[0]):
            out.append(({'provider': build[0], 'model': build[1]}, s['outcome'] == 'ok', s.get('ended') or 0))
    return out


def _grade_evidence():
    """(task, run, passed, ts): from the stage log if there is one (cards of the scheduler have no last_review), else from last_review."""
    tasks = rjson(BACKLOG, [])
    tasks = tasks.get('tasks', []) if isinstance(tasks, dict) else tasks
    staged = set()
    for t in tasks if isinstance(tasks, list) else []:
        if isinstance(t, dict) and any(isinstance(s, dict) and s.get('step') == 'review' for s in t.get('stages') or []):
            staged.add(t.get('id'))
            for run, v, ts in _stage_reviews(t):
                yield t, run, v, ts
    for t, run, v, ts in _reviewed_runs():
        if t.get('id') not in staged:
            yield t, run, v, ts


def grade_reviews(now=None, days=None):
    """For Auto: {(vendor, grade, model): [passed, failed]}; "vendor:model" is split. Reviews older than days do not count."""
    now, out = now or time.time(), {}
    for t, run, v, ts in _grade_evidence():
        vendor, model = run.get('provider'), run['model']
        if ':' in model:
            vendor, model = model.split(':', 1)
        if t.get('grade') and (days is None or now - ts <= days * 86400):
            out.setdefault((vendor, t['grade'], model), [0, 0])[0 if v else 1] += 1
    return out


# Auto: goal and grade give a first role; the reviews of that vendor and grade by others move it up or down by one.
# The rule is fixed in the code. No model judges difficulty, only connected vendors count, and cells set by hand (mine) are left alone
AUTO_START = {
    'quality':  {'simple': 'strong', 'dev': 'strongest', 'heavy': 'strongest', 'long': 'strongest', 'design': 'strongest'},
    'balanced': {'simple': 'mid', 'dev': 'strong', 'heavy': 'strong', 'long': 'strongest', 'design': 'strongest'},
    'saver':    {'simple': 'fast', 'dev': 'mid', 'heavy': 'strong', 'long': 'strong', 'design': 'strong'},
}
AUTO_STEP_DOWN_WITHIN = {'quality': None, 'balanced': 0.05, 'saver': 0.10}     # one cheaper if its pass rate is this near; 'quality' never goes down
AUTO_MIN_REVIEWS = 3
AUTO_WEAK_BELOW = 0.7


def auto_cells(goal, vendors, shipped, mine, revs):
    """{grade: {vendor: {'role', 'effort'}}}, only for cells that are shipped with a value, not set by hand, and whose vendor is connected.
    effort stays empty (default of the tool): nobody has decided to spend more."""
    import model_catalogue
    roles, out = list(model_catalogue.ROLES), {}
    for grade, row in shipped.items():
        for vendor, entry in row.items():
            have = (vendors.get(vendor) or {}).get('roles') or {}
            avail = [r for r in roles if r in have]
            if entry is None or vendor in mine.get(grade, {}) or not avail:
                continue
            start = roles.index(AUTO_START[goal].get(grade, 'strong'))
            i = min(range(len(avail)), key=lambda k: (abs(roles.index(avail[k]) - start), roles.index(avail[k])))

            def rate(k):
                g, b = revs.get((vendor, grade, have[avail[k]]), (0, 0))
                return g / (g + b) if g + b >= AUTO_MIN_REVIEWS else None
            p, within = rate(i), AUTO_STEP_DOWN_WITHIN[goal]
            if p is not None and p < AUTO_WEAK_BELOW and i > 0:
                i -= 1
            elif p is not None and within is not None and i + 1 < len(avail):
                q = rate(i + 1)
                if q is not None and q >= p - within:
                    i += 1
            out.setdefault(grade, {})[vendor] = {'role': avail[i], 'effort': None}
    return out


def auto_run(now=None, pol=None):
    """Writes the tuned layer when Auto is on. Off, or no model catalogue: writes nothing, returns None."""
    import model_catalogue, model_matrix
    settings = model_matrix.auto_settings()
    if not settings['auto']:
        return None
    catalogue = model_catalogue.resolve()
    if catalogue.get('note'):
        return None
    days = dict(DEFAULTS, **((pol if pol is not None else rjson(POLICY, {}) or {}).get('model_choice') or {}))['tune_decay_days']
    grades = auto_cells(settings['goal'], catalogue['vendors'], model_matrix._read(model_matrix.SHIPPED),
                        model_matrix._read(model_matrix._state_path('mine'), optional=True), grade_reviews(now, days))
    model_matrix.write_tuned(grades, settings['goal'])
    return grades


def judged_weight(pol=None):
    """Weight of Jev's opinion, compared with one review by another vendor; 0 to 0.9."""
    pol = rjson(POLICY, {}) if pol is None else pol
    try:
        w = float(((pol or {}).get('jev') or {}).get('judged_weight', 0.5))
    except (TypeError, ValueError):
        w = 0.5
    return 0.5 if w != w else min(0.9, max(0.0, w))


def reviewed_tasks():
    """Ids of cards with a verdict by another vendor: for these, Jev's opinion does not count as well."""
    tasks = rjson(BACKLOG, [])
    tasks = tasks.get('tasks', []) if isinstance(tasks, dict) else tasks
    out = set()
    for t in tasks if isinstance(tasks, list) else []:
        rv = t.get('last_review')
        if isinstance(rv, dict) and rv.get('ok') and (isinstance(rv.get('verdict'), bool) or verdict(rv.get('summary')) is not None):
            out.add(t.get('id'))
    return out


def model_stats(rows=None, revs=None, weight=None, reviewed=None):
    """{(agent, kind, model): {runs, ok, success, median_tokens, median_seconds, last_ts, review_bad, review_good,
    judged_good, judged_bad, quality_good, quality_n}}. quality_* = reviews + weight * Jev's opinion (for derive)."""
    w = judged_weight() if weight is None else weight
    reviewed = (reviewed_tasks() if revs is None else set()) if reviewed is None else reviewed
    acc = {}
    for r in _ledger_rows() if rows is None else rows:
        if r.get('stopped') or r.get('frm') in ('test', 'exam', 'verify') or not r.get('model') or r.get('error') in NOT_THE_MODEL:
            continue
        s = acc.setdefault((r.get('to'), r.get('kind') or 'chore', r['model']), {'runs': 0, 'ok': 0, 'tok': [], 'sec': [], 'last_ts': 0, 'review_bad': 0, 'review_good': 0,
                                                                                  'judged_good': 0, 'judged_bad': 0})
        s['runs'] += 1
        s['ok'] += 1 if r.get('ok') else 0
        if r.get('ok') and isinstance(r.get('judged_ok'), bool) and r.get('task') not in reviewed:
            s['judged_good' if r['judged_ok'] else 'judged_bad'] += 1
        if isinstance(r.get('tokens'), (int, float)):
            s['tok'].append(r['tokens'])
        if isinstance(r.get('seconds'), (int, float)):
            s['sec'].append(r['seconds'])
        s['last_ts'] = max(s['last_ts'], r.get('ts') or 0)
    for a, k, m, good, ts in reviews() if revs is None else revs:
        s = acc.get((a, k, m))
        if not s:
            continue
        s['review_good' if good else 'review_bad'] += 1
        s['last_ts'] = max(s['last_ts'], ts)
    out = {}
    for key, s in acc.items():
        ok = max(0, s['ok'] - s['review_bad'] - w * s['judged_bad'])     # finished, but judged bad by a review (or Jev): no success
        ok = round(ok, 3) if ok != int(ok) else int(ok)
        out[key] = {'runs': s['runs'], 'ok': ok, 'success': round(ok / s['runs'], 3),
                    'median_tokens': int(statistics.median(s['tok'])) if s['tok'] else None,
                    'median_seconds': round(statistics.median(s['sec']), 1) if s['sec'] else None,
                    'last_ts': s['last_ts'], 'review_good': s['review_good'], 'review_bad': s['review_bad'],
                    'judged_good': s['judged_good'], 'judged_bad': s['judged_bad'],
                    'quality_good': round(s['review_good'] + w * s['judged_good'], 3),
                    'quality_n': round(s['review_good'] + s['review_bad'] + w * (s['judged_good'] + s['judged_bad']), 3)}
    return out


def _pct(x):
    return f'{round(x * 100)}%'


def _tiers(pol):
    """Models, strongest first (model_catalogue.role_tiers; model_tiers of policy when that cannot be read)."""
    try:
        import model_catalogue
        return model_catalogue.role_tiers(pol)
    except Exception:
        return {a: t for a, t in (pol.get('model_tiers') or {}).items() if isinstance(t, list)}


def derive(pol, st, now=None):
    """Adjustments from the statistics, without times. Only models in use (_tiers)."""
    now = now or time.time()
    c = dict(DEFAULTS, **(pol.get('model_choice') or {}))
    fresh = lambda s: s and now - (s.get('last_ts') or 0) <= c['tune_decay_days'] * 86400
    kinds = sorted({k for (_, k, _) in st} | set(pol.get('kinds', {})))
    adj = []
    for agent, tiers in _tiers(pol).items():
        if not isinstance(tiers, list) or len(tiers) < 2:
            continue
        for kind in kinds:
            s = [st.get((agent, kind, m)) for m in tiers]
            weak = set()
            for j in range(1, len(tiers)):
                sj = s[j]
                if not (sj and fresh(sj) and sj['runs'] >= c['tune_weak_min_runs'] and sj['success'] < c['tune_weak_below']):
                    continue
                better = [i for i in range(j) if s[i] and s[i]['runs'] >= c['tune_compare_min_runs'] and s[i]['success'] > sj['success']]
                if better:
                    i = better[-1]
                    weak.add(j)
                    adj.append({'agent': agent, 'kind': kind, 'rule': 'weak', 'from': tiers[j], 'to': tiers[j - 1],
                                'evidence_ts': max(sj['last_ts'], s[i]['last_ts']), 'basis': 'reviews' if sj['review_bad'] or sj.get('judged_bad') else 'completion',
                                'reason': f'{tiers[j]} is too weak for {kind}: {_pct(sj["success"])} over {sj["runs"]} runs vs {_pct(s[i]["success"])} for {tiers[i]}'})
            for i in range(len(tiers) - 1):
                j = i + 1
                si, sj = s[i], s[j]
                if j in weak or not (si and sj) or not (fresh(si) or fresh(sj)):
                    continue
                qn = lambda x: x.get('quality_n', x['review_good'] + x['review_bad'])
                qg = lambda x: x.get('quality_good', x['review_good'])
                ni, nj = qn(si), qn(sj)
                if nj < c['tune_cheaper_min_reviews'] or ni < c['tune_compare_min_reviews']:
                    continue                    # "finished" is not enough for a cheaper model: quality must be judged
                pi, pj = qg(si) / ni, qg(sj) / nj
                nj, ni = round(nj, 1) if nj != int(nj) else int(nj), round(ni, 1) if ni != int(ni) else int(ni)
                if pj >= pi - c['tune_cheaper_within']:
                    adj.append({'agent': agent, 'kind': kind, 'rule': 'cheaper', 'from': tiers[i], 'to': tiers[j],
                                'evidence_ts': max(si['last_ts'], sj['last_ts']), 'basis': 'reviews',
                                'reason': f'{tiers[j]} does {kind} as well as {tiers[i]}: reviews passed {_pct(pj)} of {nj} vs {_pct(pi)} of {ni}'})
    return adj


def _key(a):
    return (a['agent'], a['kind'], a['rule'], a['from'], a['to'])


def _in_repo():
    return STATE == _HOME_STATE


_LIVE = ('evidence_ts', 'reason')      # change with every run: the repository keeps the first values, 'live' the newest


def _kstr(a):
    return '|'.join(str(x) for x in _key(a))


def _stored(adj, prev=None):
    """As stored in the settings repository: without ts, and a known rule keeps its evidence_ts / reason. So the same decision makes no commit."""
    prev = prev or {}
    return {'adjustments': [{k: (prev[_key(a)].get(k, a[k]) if k in _LIVE and _key(a) in prev else a[k]) for k in sorted(a) if k != 'ts'}
                            for a in adj if isinstance(a, dict)]}


def _adjustments(raw=False):
    """The stored adjustments, from the settings repository (moved there once from the state file); from OUT when tests change the state folder."""
    if not _in_repo():
        return (rjson(OUT, {}) or {}).get('adjustments', [])
    import config_store
    p = config_store.path(SETTINGS)
    if not os.path.exists(p):
        old = (rjson(OUT, {}) or {}).get('adjustments')
        if isinstance(old, list):
            config_store.write(SETTINGS, _stored(old), 'avalon', 'migrate model-tuning adjustments from state dir')
    live = {} if raw else (rjson(OUT, {}) or {}).get('live') or {}
    return [dict(a, **{k: v for k, v in (live.get(_kstr(a)) or {}).items() if k in _LIVE})
            for a in (rjson(p, {}) or {}).get('adjustments', []) if isinstance(a, dict)]


def _label(a):
    return f"{a.get('rule')} {a.get('agent')}/{a.get('kind')} {a.get('from')}->{a.get('to')} ({a.get('reason')})"


def run(now=None, write=True):
    now = int(now or time.time())
    pol = rjson(POLICY, {}) or {}
    st = model_stats()
    old = rjson(OUT, {}) or {}
    prev = {_key(a): a for a in _adjustments() if isinstance(a, dict) and 'agent' in a}
    adj, hist, changes = [], list(old.get('history', [])), []
    for a in derive(pol, st, now):
        p = prev.get(_key(a))
        a['since'] = p['since'] if p else now
        a['ts'] = now
        adj.append(a)
        if not p:
            hist.append({'ts': now, 'change': 'added', **{k: a[k] for k in ('agent', 'kind', 'rule', 'from', 'to', 'reason')}})
            changes.append('added ' + _label(a))
    days = dict(DEFAULTS, **(pol.get('model_choice') or {}))['tune_decay_days']
    keep = {_key(a) for a in adj}
    for k, p in prev.items():
        if k not in keep:
            stale = now - (p.get('evidence_ts') or 0) > days * 86400
            hist.append({'ts': now, 'change': 'removed', **{x: p.get(x) for x in ('agent', 'kind', 'rule', 'from', 'to')},
                         'reason': f'no new evidence for {days} days' if stale else 'evidence no longer supports it'})
            changes.append('removed ' + _label(dict(p, reason=hist[-1]['reason'])))
    res = {'ts': now, 'adjustments': adj, 'history': hist[-50:],
           'stats': [{'agent': a, 'kind': k, 'model': m, **v} for (a, k, m), v in sorted(st.items(), key=lambda x: tuple(str(y) for y in x[0]))]}
    if write:
        state = res
        if _in_repo():
            import config_store
            repo = {_key(a): a for a in _adjustments(raw=True) if 'agent' in a}
            config_store.write(SETTINGS, _stored(adj, repo), 'ai: tune', '; '.join(changes) or f'update basis for {len(adj)} rule(s)')
            state = dict({k: res[k] for k in ('ts', 'history', 'stats')}, live={_kstr(a): {k: a[k] for k in _LIVE} for a in adj})
        os.makedirs(STATE, mode=0o700, exist_ok=True)
        tmp = f'{OUT}.{os.getpid()}.tmp'
        with open(tmp, 'w') as f:
            json.dump(state, f, ensure_ascii=False, indent=1)
        os.chmod(tmp, 0o600)
        os.replace(tmp, OUT)
        try:
            res['auto'] = auto_run(now, pol)
        except (OSError, ValueError) as e:      # an error of Auto does not stop the other adjustments
            res['auto_error'] = f'{type(e).__name__}: {e}'
    return res


def load(now=None):
    """For decide.pick(): the adjustments in force (not decayed, model still in use). Reads one small file."""
    now = now or time.time()
    pol = rjson(POLICY, {}) or {}
    days = dict(DEFAULTS, **(pol.get('model_choice') or {}))['tune_decay_days']
    tiers = _tiers(pol)
    return [a for a in _adjustments()
            if isinstance(a, dict) and now - (a.get('evidence_ts') or 0) <= days * 86400
            and a.get('from') in tiers.get(a.get('agent'), []) and a.get('to') in tiers.get(a.get('agent'), [])]


def summary(now=None):
    """Short texts for "How Avalon decides" on the site."""
    return [{'agent': a['agent'], 'kind': a['kind'], 'rule': a['rule'], 'from': a['from'], 'to': a['to'], 'reason': a['reason'], 'since': a.get('since'), 'basis': a.get('basis', 'completion')}
            for a in load(now)]


if __name__ == '__main__':
    r = run(write='--show' not in sys.argv) if '--show' not in sys.argv else {'adjustments': load()}
    for a in r['adjustments']:
        print(f'{a["agent"]:8} {a["kind"]:9} {a["rule"]:7} {a["from"]} -> {a["to"]}: {a["reason"]}')
    if not r['adjustments']:
        print('No model tuning adjustments (not enough evidence yet).')
