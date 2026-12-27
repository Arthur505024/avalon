#!/usr/bin/env python3
"""Rules for the look of the site that correct themselves: a rule that raises false alarms is demoted, one that finds real problems is promoted.
Each check is a row of data (hub-web/quality/rules.json in git; rules the system adds are in <FQ>/rules-local.json).
Every hour the render check adds its results to <FQ>/runs.jsonl. This program lets the rules develop:
  ingest        read the new lines of runs.jsonl (mode=live only), count runs, hits and episodes; a run in which all rules hit does not count
  false_positive / hit / confirm   a reviewer reports a false alarm, a hit of a design rule, or that a hit was a real problem
  tune          move rules between trial, active, demoted and retired, by evidence, and log {ts, from, to, reason, numbers}; a threshold whose
  decisions
                are often reversed is adjusted too. active needs a confirmation: a hit that was later fixed, or a confirm. Hits alone are not
                enough
  conflicts     rules that contradict each other, equal ids, rules that go on and off (flapping): only reported
  propose       make a trial rule from a comment of the owner, a missed defect or a review
  sync_missed   propose a rule for each frontend row of memory/missed-detections.md that has none
  health        weekly report (<FQ>/health.json and a short text): unconfirmed rules, suspect_runs, state_recovered
  tick          called every hour: ingest, sync_missed, tune, and health after 7 days; catches every error and returns one line (240 characters)
All thresholds are in LIFECYCLE ("lifecycle" in rules-state.json overrides them), their bounds in BOUNDS ("lifecycle_bounds").
Without the lock (lock_wait_seconds) nothing is written. A broken state or rules-local file is kept as .corrupt-<ts> (3 at most) and starts empty.
Time and paths are arguments, so tests need no real files. <FQ> = $AVALON_FQ_DIR, else frontend-quality in the state folder.
  frontend_rules.py tick | health [--write] | list | conflicts
  frontend_rules.py fp <id> --reason R [--by B]
  frontend_rules.py hit <id> --detail D [--by B]
  frontend_rules.py confirm <id> [--detail D] [--by B]
  frontend_rules.py propose --text T --source-type S --ref R [--quote Q] [--probe P] [--params JSON]
  (--json prints everything)
"""
import contextlib, datetime, glob, hashlib, json, os, re, sys, time, unicodedata

import paths

HERE = os.path.dirname(os.path.abspath(__file__))
CORE = os.path.dirname(HERE)
DAY = 86400
TZ = datetime.timezone(datetime.timedelta(hours=8))
SOURCE_TYPES = ('arthur', 'missed-detection', 'review', 'backlog')
EVIDENCE_SOURCES = ('arthur', 'missed-detection')

# Default thresholds. "lifecycle" in the state file overrides them, and the tuning writes there
LIFECYCLE = {
    'trial_min_days': 3,          # trial -> active: days on trial
    'trial_min_runs': 24,         # and this many runs (render rules)
    'promote_min_hits': 1,        # and hits (disputed ones do not count)
    'promote_min_hit_runs': 2,    # and hits in this many different runs (render rules)
    'promote_max_fp': 0,          # and no more false alarms than this; a confirmation is needed as well
    'unconfirmed_days': 7,        # a trial rule that hits this long without confirmation or false alarm: health lists it
    'trial_retire_days': 30,      # trial without a hit for so many days: retired (not when it has evidence)
    'trial_retire_min_runs': 100,  # and at least so many runs (render rules)
    'demote_min_fp': 2,           # active -> demoted: false alarms
    'demote_fp_rate': 0.5,        # and more than this share of the episodes
    'recover_days': 7,            # demoted -> active: days since then
    'recover_min_hits': 1,        # and new hits since then, no false alarm, and a confirmation
    'demoted_retire_days': 30,    # demoted -> retired: days without a hit (not when it has evidence)
    'demoted_retire_fp': 3,       # or so many more false alarms
    'reversal_days': 14,          # a decision reversed within so many days adjusts the threshold
    'tune_cooldown_days': 7,      # days between two changes of one threshold
    'flap_window_days': 7,        # window for going on and off (window_days of the rule comes first)
    'flap_min_recurrences': 2,    # so many times cleared and back in that window
    'quiet_days': 30,             # no hit for so long = quiet / dead
    'catching_days': 30,          # a hit within so many days = catching
    'unknown_probe_days': 2,      # checks run, but this rule has not appeared for so many days: unknown_probe
    'category_min_rules': 2,      # rules in a category before we ask whether it is needed
    'health_days': 7,             # days between two health reports
    'storm_min_rules': 4,         # rules with a result in a run, at least
    'storm_ratio': 1.0,           # if this share of them hits, the run is suspect and counts for no rule
    'history_limit': 200,         # entries kept in the history of a rule
    'lock_wait_seconds': 5,       # seconds to wait for the lock, then give up
    'missed_key_chars': 40,       # characters compared by sync_missed
    'max_line_bytes': 262144,     # longer lines of runs.jsonl are skipped and counted
}
# Bounds and step of the thresholds: key -> (low, high, step). A step goes to the careful side. "lifecycle_bounds" in the state overrides them
BOUNDS = {'trial_min_days': (1, 14, 1), 'demote_min_fp': (1, 6, 1)}
# A reversed decision -> the threshold to adjust: (state before the last move, present state, new state)
REVERSALS = {('trial', 'active', 'demoted'): 'trial_min_days', ('active', 'demoted', 'active'): 'demote_min_fp'}
STATUSES = ('trial', 'active', 'demoted', 'retired')
COUNTERS = ('runs', 'hits', 'episodes', 'false_positives', 'confirmations', 'hit_runs')  # counted from the last move on


# ----- Paths and files -----
def fq():
    d = os.environ.get('AVALON_FQ_DIR') or os.path.join(paths.STATE, 'frontend-quality')
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
    except OSError:
        pass
    return d


def _git_rules(core):
    return f'{core}/hub-web/quality/rules.json'


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _read_json(path, default):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _load(path):
    """(content, state): 'missing', 'ok', or 'corrupt' = readable, but no JSON. Other I/O errors are raised: they are not an empty file."""
    try:
        with open(path, encoding='utf-8') as f:
            raw = f.read()
    except FileNotFoundError:
        return None, 'missing'
    except UnicodeDecodeError:
        return None, 'corrupt'
    try:
        return json.loads(raw), 'ok'
    except ValueError:
        return None, 'corrupt'


def _write_json(path, obj):
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f'{path}.tmp{os.getpid()}'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _quarantine(path, keep=3):
    """Rename a broken file to <path>.corrupt-<ts>, never over an older one, and keep the newest few. Returns the new name."""
    base = f'{path}.corrupt-{int(time.time())}'
    new, n = base, 0
    while os.path.exists(new):
        n += 1
        new = f'{base}-{n}'
    os.replace(path, new)
    for x in sorted(glob.glob(f'{path}.corrupt-*'), key=lambda x: (os.path.getmtime(x), x))[:-keep]:
        try:
            os.remove(x)
        except OSError:
            pass
    return new


class LockTimeout(OSError):
    """No lock: this action is given up, and nothing was written."""


_lock_depth = 0


@contextlib.contextmanager
def _lock():
    """One process at a time may change the state (a manual report can meet the hourly tick). Reentrant. LockTimeout after lock_wait_seconds."""
    global _lock_depth
    fd = None
    if _lock_depth == 0:
        try:
            import fcntl
        except ImportError:
            fcntl = None
        if fcntl is not None:
            raw = _read_json(f'{fq()}/rules-state.json', {})
            wait = (raw.get('lifecycle') or {}).get('lock_wait_seconds') if isinstance(raw, dict) and isinstance(raw.get('lifecycle'), dict) else None
            wait = wait if _num(wait) and 0 <= wait <= 60 else LIFECYCLE['lock_wait_seconds']
            fd = open(os.path.join(fq(), '.lock'), 'a')
            end = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= end:
                        fd.close()
                        raise LockTimeout('state locked (another process is writing); nothing was changed, try again') from None
                    time.sleep(0.05)
    _lock_depth += 1
    try:
        yield
    finally:
        _lock_depth -= 1
        if fd is not None:
            try:
                fd.close()
            except OSError:
                pass


# ----- Load -----
def _read_rules(path):
    data = _read_json(path, {})
    rules = data.get('rules') if isinstance(data, dict) else None
    return [r for r in rules if isinstance(r, dict) and isinstance(r.get('id'), str) and r['id']] if isinstance(rules, list) else []


def definitions(core=CORE):
    """rules.json of git with <FQ>/rules-local.json; for the same id, git wins.
    If the content differs, the row of git gets _local_variant (for conflicts). A missing or broken file counts as empty."""
    out = {}
    for r in _read_rules(_git_rules(core)):
        out.setdefault(r['id'], dict(r))
    for r in _read_rules(f'{fq()}/rules-local.json'):
        cur = out.get(r['id'])
        if cur is None:
            out[r['id']] = dict(r)
        elif _canon({k: v for k, v in cur.items() if k != '_local_variant'}) != _canon(r) and '_local_variant' not in cur:
            cur['_local_variant'] = dict(r)
    return out


def _canon(o):
    return json.dumps(o, sort_keys=True, ensure_ascii=False)


def _blank():
    return {'runs': 0, 'hits': 0, 'false_positives': 0, 'episodes': 0, 'confirmations': 0, 'hit_runs': 0, 'disputed_hits': 0,
            'last_hit': 0, 'last_run': 0, 'history': []}


def state():
    """Read rules-state.json. If it is unreadable and we hold the lock: keep it as .corrupt-<ts> (3 at most), start empty and note
    state_recovered. Without the lock: return an empty state and touch nothing, because a reader must have no side effects."""
    path = f'{fq()}/rules-state.json'
    st, status = _load(path)
    recovered = None
    if status == 'corrupt' or (status == 'ok' and not isinstance(st, dict)):
        if _lock_depth > 0:
            moved = _quarantine(path)
            recovered = {'ts': int(time.time()), 'file': os.path.basename(path), 'moved_to': os.path.basename(moved)}
        st = {}
    elif not isinstance(st, dict):
        st = {}
    st['version'] = 1
    st['cursor'] = st['cursor'] if isinstance(st.get('cursor'), int) and st['cursor'] >= 0 else 0
    rules = st.get('rules') if isinstance(st.get('rules'), dict) else {}
    st['rules'] = {k: v for k, v in rules.items() if isinstance(v, dict)}
    for k in ('lifecycle', 'lifecycle_bounds'):
        if not isinstance(st.get(k), dict):
            st[k] = {}
    if not isinstance(st.get('lifecycle_history'), list):
        st['lifecycle_history'] = []
    if recovered:
        st['state_recovered'] = recovered
        st['_just_recovered'] = True
    return st


def save_state(st):
    _write_json(f'{fq()}/rules-state.json', {k: v for k, v in st.items() if not k.startswith('_')})


def _rs(st, rid, create=True):
    cur = st['rules'].get(rid)
    if cur is None:
        cur = _blank()
        if create:
            st['rules'][rid] = cur
    else:
        for k, v in _blank().items():
            cur.setdefault(k, v)
        if not isinstance(cur['history'], list):
            cur['history'] = []
    return cur


def effective(rule, st):
    """(status, params) in force: the state wins over the definition, for params key by key."""
    rs = (st.get('rules') or {}).get(rule.get('id'))
    rs = rs if isinstance(rs, dict) else {}
    status = rs.get('status') or rule.get('status') or 'trial'
    params = dict(rule.get('params') or {})
    if isinstance(rs.get('params'), dict):
        params.update(rs['params'])
    return status, params


def bounds(st):
    """Bounds of the thresholds: BOUNDS, with lifecycle_bounds {key: [low, high, step]} of the state on top."""
    B = dict(BOUNDS)
    for k, v in (st.get('lifecycle_bounds') or {}).items():
        if k in LIFECYCLE and isinstance(v, (list, tuple)) and len(v) == 3 and all(_num(x) for x in v) and v[0] <= v[1] and v[2] > 0:
            B[k] = tuple(v)
    return B


def _lifecycle(st):
    """(thresholds, overrides that were out of bounds). Such values are cut to the bounds and named in health."""
    L, clamped, B = dict(LIFECYCLE), [], bounds(st)
    for k, v in (st.get('lifecycle') or {}).items():
        if k in LIFECYCLE and _num(v):
            if k in B:
                nv = min(B[k][1], max(B[k][0], v))
                if nv != v:
                    clamped.append({'key': k, 'value': v, 'clamped_to': nv, 'bounds': [B[k][0], B[k][1]]})
                v = nv
            L[k] = v
    return L, clamped


def lifecycle(st):
    return _lifecycle(st)[0]


# ----- Helpers -----
def _date(now):
    return datetime.datetime.fromtimestamp(now, TZ).strftime('%Y-%m-%d')


def _created_ts(rule):
    try:
        d = datetime.datetime.strptime(str(rule.get('created')), '%Y-%m-%d')
        return int(d.replace(tzinfo=TZ).timestamp())
    except ValueError:
        return 0


def _evidence(rule):
    """Has it evidence: a way to reproduce it, or a source such as the owner or a missed defect? Then it is not retired for being quiet."""
    src = rule.get('source') if isinstance(rule.get('source'), dict) else {}
    return bool(rule.get('repro')) or src.get('type') in EVIDENCE_SOURCES


def _is_design(rule):
    return rule.get('kind') == 'design' or not rule.get('probe')


def _last_change(rs):
    for e in reversed(rs.get('history') or []):
        if isinstance(e, dict) and e.get('from') != e.get('to') and e.get('to'):
            return e
    return None


def _since(rule, rs, status, now):
    """Since when the rule has its status: the last move into it, else when it was made, else when it was first seen."""
    e = _last_change(rs)
    if e and e.get('to') == status and isinstance(e.get('ts'), (int, float)):
        return e['ts']
    c = _created_ts(rule)
    if c:
        return c
    if not rs.get('first_seen'):
        rs['first_seen'] = now
    return rs['first_seen']


def _counts(rs):
    """Evidence since the last move: the counts now minus those at the move."""
    return {k: max(0, rs.get(k, 0) - rs.get(k + '_base', 0)) for k in COUNTERS}


def _confirmed(rs, since, c):
    """Proof that hits are real, since the last move: (a) an undisputed episode was cleared, so somebody fixed it, or (b) somebody confirmed one."""
    if c['confirmations'] > 0:
        return True
    return any(isinstance(e, dict) and e.get('start', 0) >= since and 'end' in e and not e.get('disputed') for e in rs.get('episode_log') or [])


def _change(rs, rid, old, new, reason, numbers, now, limit=200):
    rs.setdefault('history', []).append({'ts': now, 'from': old, 'to': new, 'reason': reason, 'numbers': numbers})
    del rs['history'][:-max(1, int(limit))]
    rs['status'] = new
    for k in COUNTERS:
        rs[k + '_base'] = rs.get(k, 0)
    return {'id': rid, 'from': old, 'to': new, 'reason': reason, 'numbers': numbers}


# ----- Read the results of the checks -----
def _apply(rs, ts, hit):
    rs['runs'] += 1
    rs['last_run'] = ts
    if hit:
        rs['last_hit'] = ts
        log = rs.setdefault('episode_log', [])
        if not rs.get('in_hit'):
            log.append({'start': ts, 'after_clear': rs['episodes'] > 0})
            del log[:-50]
            rs['episodes'] += 1
            rs['in_hit'] = True
        if log and log[-1].get('disputed'):
            rs['disputed_hits'] = rs.get('disputed_hits', 0) + 1  # disputed episode: more hits are no evidence
        else:
            rs['hits'] += 1
            if rs.get('last_hit_run') != ts:
                rs['hit_runs'] = rs.get('hit_runs', 0) + 1
                rs['last_hit_run'] = ts
            rs.setdefault('first_hit', ts)
    elif rs.get('in_hit'):
        rs['in_hit'] = False
        rs['cleared_at'] = ts
        log = rs.get('episode_log') or []
        if log and 'end' not in log[-1]:
            log[-1]['end'] = ts


def _lines(path, maxlen):
    """Read line by line, not the whole file: the text, or None when it is too long. An unfinished last line is left for later."""
    with open(path, encoding='utf-8', errors='replace') as f:
        while True:
            ln = f.readline(maxlen + 1)
            if not ln:
                return
            if len(ln) > maxlen and not ln.endswith('\n'):
                done = False
                while True:
                    more = f.readline(maxlen + 1)
                    if not more:
                        break
                    if more.endswith('\n'):
                        done = True
                        break
                if done:
                    yield None
                continue
            if ln.endswith('\n'):
                yield ln


def ingest(now, core=CORE):
    """Read the new lines of runs.jsonl (after the cursor). If the file became shorter, start again and skip what last_ts covers. Only mode ==
    live. A run with at least storm_min_rules rules and a share of hits of storm_ratio is suspect and counts for no rule."""
    with _lock():
        st = state()
        L = lifecycle(st)
        out = {'lines': 0, 'live': 0, 'recovered': False, 'skipped': 0, 'suspect': 0, 'state_recovered': bool(st.pop('_just_recovered', False))}
        path = f'{fq()}/runs.jsonl'
        maxlen = max(1, int(L['max_line_bytes']))
        try:
            total = sum(1 for _ in _lines(path, maxlen))
        except OSError:
            if out['state_recovered']:
                save_state(st)
            return out
        cursor = st['cursor']
        if cursor > total:
            cursor, out['recovered'] = 0, True
        last_ts = st.get('last_ts') if _num(st.get('last_ts')) else 0
        top = last_ts
        defs = definitions(core)
        for idx, ln in enumerate(_lines(path, maxlen)):
            if idx < cursor:
                continue
            out['lines'] += 1
            try:
                row = json.loads(ln) if ln is not None else None
            except ValueError:
                row = None
            if not isinstance(row, dict):
                out['skipped'] += 1
                continue
            if not _num(row.get('ts')):
                out['skipped'] += 1
                continue
            ts = row['ts']
            if out['recovered'] and ts <= last_ts:
                continue
            if row.get('mode') != 'live' or not isinstance(row.get('results'), list):
                continue
            out['live'] += 1
            top = max(top, ts)
            res = [(r['id'], bool(r.get('hit'))) for r in row['results'] if isinstance(r, dict) and isinstance(r.get('id'), str) and r['id']]
            eff = [h for rid, h in res if effective(defs.get(rid) or {'id': rid}, st)[0] != 'retired']
            if len(eff) >= L['storm_min_rules'] and sum(eff) / len(eff) >= L['storm_ratio']:
                st['suspect_runs'] = st.get('suspect_runs', 0) + 1
                st['suspect_last'] = ts
                out['suspect'] += 1
                continue
            for rid, h in res:
                _apply(_rs(st, rid), ts, h)
        out['skipped_total'] = st['skipped_lines'] = st.get('skipped_lines', 0) + out['skipped']
        st['cursor'] = total
        st['last_ts'] = top
        save_state(st)
        return out


# ----- Reports -----
def _known(rule_id, defs, st):
    if rule_id not in defs and rule_id not in st['rules']:
        raise ValueError(f'unknown rule {rule_id}')


def false_positive(rule_id, reason, by, now, core=CORE):
    """A reviewer reports a false alarm, or a fix was taken back. by = arthur, review:<vendor>, reverted, ...
    The present episode becomes disputed: its further hits are no evidence, so a long episode cannot promote a rule."""
    with _lock():
        defs = definitions(core)
        st = state()
        _known(rule_id, defs, st)
        rs = _rs(st, rule_id)
        status = effective(defs.get(rule_id) or {'id': rule_id}, st)[0]
        rs['false_positives'] += 1
        log = rs.get('episode_log') or []
        if rs.get('in_hit') and log and 'end' not in log[-1]:
            log[-1]['disputed'] = True
        rs['history'].append({'ts': now, 'from': status, 'to': status, 'type': 'false_positive', 'by': by, 'reason': reason,
                              'numbers': {'false_positives': rs['false_positives']}})
        del rs['history'][:-max(1, int(lifecycle(st)['history_limit']))]
        save_state(st)
        return rs['false_positives']


def hit(rule_id, detail, by, now, core=CORE):
    """Design rules have no probe: a reviewer who sees the problem reports it here. Counts as an episode and as a confirmation."""
    with _lock():
        defs = definitions(core)
        st = state()
        _known(rule_id, defs, st)
        rs = _rs(st, rule_id)
        rs['hits'] += 1
        rs['episodes'] += 1
        rs['confirmations'] += 1
        rs['last_hit'] = now
        rs.setdefault('first_hit', now)
        rep = rs.setdefault('reports', [])
        rep.append({'ts': now, 'by': by, 'detail': detail})
        del rep[:-50]
        save_state(st)
        return rs['hits']


def confirm(rule_id, by, now, detail=None, core=CORE):
    """A reviewer or the owner confirms that a hit was a real problem. Returns the number of confirmations."""
    with _lock():
        defs = definitions(core)
        st = state()
        _known(rule_id, defs, st)
        rs = _rs(st, rule_id)
        status = effective(defs.get(rule_id) or {'id': rule_id}, st)[0]
        rs['confirmations'] += 1
        rs['history'].append({'ts': now, 'from': status, 'to': status, 'type': 'confirm', 'by': by, 'reason': detail or '',
                              'numbers': {'confirmations': rs['confirmations']}})
        del rs['history'][:-max(1, int(lifecycle(st)['history_limit']))]
        save_state(st)
        return rs['confirmations']


# ----- Tuning -----
def _self_tune(st, rid, rs, old, new, now, L):
    """A decision was soon reversed (promoted then demoted, or the other way): move its threshold one careful step, within bounds and cooldown."""
    last = _last_change(rs)
    if not last or last.get('to') != old or now - last.get('ts', 0) > L['reversal_days'] * DAY:
        return
    key = REVERSALS.get((last.get('from'), old, new))
    if not key:
        return
    lo, hi, step = bounds(st)[key]
    cur = L[key]
    nv = min(hi, max(lo, cur + step))
    if nv == cur:
        return
    for h in st['lifecycle_history']:
        if h.get('key') == key and now - h.get('ts', 0) < L['tune_cooldown_days'] * DAY:
            return
    st['lifecycle'][key] = nv
    L[key] = nv
    st['lifecycle_history'].append({
        'ts': now, 'key': key, 'from': cur, 'to': nv, 'rule': rid,
        'reason': f'{last.get("from")}→{old} at {_date(last["ts"])} was reversed ({old}→{new}) within {round((now - last["ts"]) / DAY, 1)} days; threshold made one step more conservative',
        'numbers': {'reversal_days': L['reversal_days'], 'bound': [lo, hi], 'step': step}})
    del st['lifecycle_history'][:-100]


def tune(now, core=CORE):
    """Change the status of rules by evidence; the history gets {ts, from, to, reason, numbers}. Returns the moves."""
    with _lock():
        defs = definitions(core)
        st = state()
        L = lifecycle(st)
        changes = []
        for rid, rule in sorted(defs.items()):
            status, _ = effective(rule, st)
            if status not in STATUSES or status == 'retired':
                continue  # retired rules do not come back by themselves
            rs = _rs(st, rid)
            since = _since(rule, rs, status, now)
            days = (now - since) / DAY
            c = _counts(rs)
            design, ev = _is_design(rule), _evidence(rule)
            d1 = round(days, 1)
            new = reason = None
            confirmed = _confirmed(rs, since, c)
            enough_runs = design or c['hit_runs'] >= L['promote_min_hit_runs']
            nums = {'days': d1, 'hits': c['hits'], 'hit_runs': c['hit_runs'], 'episodes': c['episodes'], 'false_positives': c['false_positives'],
                    'runs': c['runs'], 'confirmed': confirmed}
            if status == 'trial':
                observed = days >= L['trial_min_days'] and (design or c['runs'] >= L['trial_min_runs'])
                if c['hits'] >= L['promote_min_hits'] and enough_runs and c['false_positives'] <= L['promote_max_fp'] and observed and confirmed:
                    new, reason = 'active', (f'caught a confirmed real problem in trial ({c["hits"]} hits in {c["hit_runs"]} runs, {c["false_positives"]} false positives, '
                                             f'{d1} days, {c["runs"]} runs; hit cleared or confirmed)')
                elif (c['hits'] == 0 and days >= L['trial_retire_days'] and (design or c['runs'] >= L['trial_retire_min_runs'])
                      and c['false_positives'] <= L['promote_max_fp'] and not ev):
                    new, reason = 'retired', f'no hit in {d1} days of trial ({c["runs"]} runs) and no evidence value (no repro, not from the owner / missed-detection)'
            elif status == 'active':
                rate = c['false_positives'] / max(c['episodes'], 1)
                nums['fp_rate'] = round(rate, 2)
                if c['false_positives'] >= L['demote_min_fp'] and rate > L['demote_fp_rate']:
                    new, reason = 'demoted', f'false positive rate {round(rate, 2)} ({c["false_positives"]} false positives / {max(c["episodes"], 1)} hit events) over {d1} days'
            elif status == 'demoted':
                # Needs an episode that began after the demotion; more hits of a disputed one do not count
                if (days >= L['recover_days'] and c['hits'] >= L['recover_min_hits'] and c['episodes'] >= 1 and enough_runs
                        and c['false_positives'] == 0 and confirmed):
                    new, reason = 'active', f'new hit event after demotion was confirmed, no new false positive ({c["hits"]} hits, {c["episodes"]} new events, {d1} days)'
                elif days >= L['demoted_retire_days'] and (c['false_positives'] >= L['demoted_retire_fp'] or (c['hits'] == 0 and not ev)):
                    new, reason = 'retired', (f'false positives continued after demotion ({c["false_positives"]} in {d1} days)' if c['false_positives'] >= L['demoted_retire_fp']
                                              else f'no new undisputed hit in {d1} days since demotion and no evidence value')
            if new:
                _self_tune(st, rid, rs, status, new, now, L)
                changes.append(_change(rs, rid, status, new, reason, nums, now, L['history_limit']))
        save_state(st)
        return changes


# ----- Conflicts -----
def _overlap(a, b):
    return True if not a or not b else bool(set(a) & set(b))


def flapping(defs, st, now):
    """Rules that went hit, cleared, hit too often within the window: a false alarm or two rules against each other. Only reported."""
    L = lifecycle(st)
    out = []
    for rid, rule in sorted(defs.items()):
        rs = st['rules'].get(rid)
        if not rs or effective(rule, st)[0] == 'retired':
            continue
        w = effective(rule, st)[1].get('window_days', L['flap_window_days'])
        if not _num(w) or w <= 0:
            w = L['flap_window_days']
        cutoff = now - w * DAY
        rec = sum(1 for e in rs.get('episode_log') or [] if isinstance(e, dict) and e.get('start', 0) >= cutoff and e.get('after_clear'))
        if rec >= L['flap_min_recurrences']:
            out.append({'type': 'flapping', 'id': rid, 'recurrences': rec, 'window_days': w})
    return out


def conflicts(defs, st, now=None):
    """(a) same probe, pages and widths, but another value of a param; (b) same id, other content; (c) flapping (only with now). Only reported."""
    out = []
    live = [(rid, r, effective(r, st)) for rid, r in sorted(defs.items()) if effective(r, st)[0] != 'retired' and r.get('probe')]
    for i, (ia, ra, (_, pa)) in enumerate(live):
        for ib, rb, (_, pb) in live[i + 1:]:
            if ra['probe'] != rb['probe'] or not _overlap(ra.get('pages'), rb.get('pages')) or not _overlap(ra.get('viewports'), rb.get('viewports')):
                continue
            for k in sorted(set(pa) & set(pb)):
                if pa[k] != pb[k]:
                    out.append({'type': 'params', 'ids': [ia, ib], 'probe': ra['probe'], 'key': k, 'values': [pa[k], pb[k]]})
    for rid, r in sorted(defs.items()):
        if '_local_variant' in r:
            out.append({'type': 'duplicate-id', 'id': rid})
    if now is not None:
        out += flapping(defs, st, now)
    return out


# ----- New rules -----
def _norm(text):
    return re.sub(r'[\W_]+', ' ', unicodedata.normalize('NFKC', text or '').casefold()).strip()


def make_id(text, hash_len=6):
    n = _norm(text)
    words = re.findall(r'[a-z0-9]+', n)[:5]
    h = hashlib.sha1(n.encode('utf-8')).hexdigest()[:hash_len]
    return '-'.join(words + [h]) if words else f'rule-{h}'


def _free_id(text, defs):
    """(id, rule with the same text or None). Same slug, other text: a longer hash, then a number; never the id of another rule."""
    n = _norm(text)
    for r in defs.values():
        if _norm(r.get('text')) == n:
            return r['id'], r
    for rid in (make_id(text), make_id(text, 12), make_id(text, 40)):
        if rid not in defs:
            return rid, None
    base = make_id(text, 40)
    k = 2
    while f'{base}-{k}' in defs:
        k += 1
    return f'{base}-{k}', None


def _note_recovered(name, moved):
    st = state()
    st['state_recovered'] = {'ts': int(time.time()), 'file': name, 'moved_to': os.path.basename(moved)}
    save_state(st)


def propose(text, source_type, ref, now, quote=None, probe=None, params=None, pages=None, category=None, core=CORE):
    """Make a trial rule from a sentence and write it to rules-local.json. Without a usable probe it is kind=design.
    {'rule', 'created', 'needs'}. Only the same text (normalised) is a double; two texts with the same hash get two ids.
    A broken rules-local.json is kept as .corrupt-<ts>, never overwritten."""
    text = (text or '').strip()
    if not text:
        raise ValueError('text is required')
    if source_type not in SOURCE_TYPES:
        raise ValueError(f'source_type must be one of {", ".join(SOURCE_TYPES)}')
    with _lock():
        rid, existing = _free_id(text, definitions(core))
        if existing:
            return {'rule': existing, 'created': False, 'needs': _needs(existing)}
        src = {'type': source_type, 'ref': ref or ''}
        if quote:
            src['quote'] = quote
        rule = {'id': rid, 'kind': 'render' if probe else 'design', 'params': dict(params or {}), 'status': 'trial',
                'category': category or 'unclassified', 'source': src, 'created': _date(now), 'text': text}
        if probe:
            rule['probe'] = probe
        if pages:
            rule['pages'] = list(pages)
        path = f'{fq()}/rules-local.json'
        obj, status = _load(path)
        if status == 'corrupt' or (status == 'ok' and not (isinstance(obj, dict) and isinstance(obj.get('rules', []), list))):
            _note_recovered(os.path.basename(path), _quarantine(path))
            rules = []
        else:
            rules = _read_rules(path)
        rules.append(rule)
        _write_json(path, {'version': 1, 'rules': rules})
        return {'rule': rule, 'created': True, 'needs': _needs(rule)}


def _needs(rule):
    return (['probe'] if _is_design(rule) else []) + ([] if rule.get('repro') else ['repro'])


def _missed_rows(core):
    try:
        with open(f'{core}/memory/missed-detections.md', encoding='utf-8') as f:
            lines = f.read().split('\n')
    except OSError:
        return []
    rows = []
    for ln in lines:
        if not ln.startswith('|'):
            continue
        cells = [c.strip() for c in ln.strip().strip('|').split('|')]
        if len(cells) < 5 or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', cells[0]):
            continue
        if re.search(r'前端|front-?end', cells[4], re.I):
            rows.append((cells[0], cells[1]))
    return rows


def sync_missed(core, now):
    """Propose a rule for each frontend row of missed-detections.md that no rule covers (by date and the first characters of what was found)."""
    made = []
    n = max(1, int(lifecycle(state())['missed_key_chars']))
    for date, what in _missed_rows(core):
        key = what[:n]
        ref = f'memory/missed-detections.md#{date}|{key}'
        hit_ = False
        for r in definitions(core).values():
            src = r.get('source') if isinstance(r.get('source'), dict) else {}
            if src.get('ref') == ref or (date in str(src.get('ref') or '') and key in str(src.get('quote') or '')):
                hit_ = True
                break
        if not hit_:
            res = propose(what, 'missed-detection', ref, now, quote=what[:200], core=core)
            if res['created']:
                made.append(res['rule']['id'])
    return made


# ----- Weekly health report -----
def health(now, core=CORE, write_md=False, known_probes=None):
    """Health as a dict (with 'markdown'), also written to <FQ>/health.json; write_md also writes hub-web/reviews/<date>-frontend-rules-health.md."""
    with _lock():
        defs = definitions(core)
        st = state()
        st.pop('_just_recovered', None)
        L, clamped = _lifecycle(st)
        any_runs = any(v.get('runs', 0) > 0 for v in st['rules'].values())
        rules = {}
        for rid, rule in sorted(defs.items()):
            status, params = effective(rule, st)
            rs = _rs(st, rid, create=False)
            c = _counts(rs)
            age = (now - (_created_ts(rule) or rs.get('first_seen') or now)) / DAY
            since_hit = round((now - rs['last_hit']) / DAY, 1) if rs.get('last_hit') else None
            rate = c['false_positives'] / max(c['episodes'], 1)
            labels = []
            if status == 'retired':
                labels = ['retired']
            else:
                recent = rs.get('last_hit') and (now - rs['last_hit']) / DAY <= L['catching_days']
                if c['false_positives'] >= L['demote_min_fp'] and rate > L['demote_fp_rate']:
                    labels.append('noisy')
                elif rs.get('hits', 0) > 0 and recent:
                    labels.append('catching')
                if not recent and age >= L['quiet_days']:
                    labels.append('quiet' if _evidence(rule) else 'dead')
                if not rule.get('repro'):
                    labels.append('untested')
                if not _is_design(rule):
                    unseen = any_runs and rs.get('runs', 0) == 0 and age >= L['unknown_probe_days']
                    if unseen or (known_probes is not None and rule.get('probe') not in known_probes):
                        labels.append('unknown_probe')
                if status == 'trial' and recent and c['hits'] >= L['promote_min_hits'] and c['false_positives'] == 0:
                    since = _since(rule, rs, status, now)
                    if not _confirmed(rs, since, c) and now - (rs.get('first_hit') or since) >= L['unconfirmed_days'] * DAY:
                        labels.append('unconfirmed')
            rules[rid] = {'status': status, 'kind': rule.get('kind'), 'category': rule.get('category') or 'uncategorized', 'runs': rs.get('runs', 0),
                          'hits': rs.get('hits', 0), 'hit_runs': rs.get('hit_runs', 0), 'episodes': rs.get('episodes', 0),
                          'false_positives': rs.get('false_positives', 0), 'confirmations': rs.get('confirmations', 0),
                          'days_since_last_hit': since_hit, 'labels': labels}
        cf = conflicts(defs, st, now)
        cutoff = now - L['health_days'] * DAY
        changes = [{'id': rid, 'ts': e['ts'], 'from': e['from'], 'to': e['to'], 'reason': e.get('reason', '')}
                   for rid, rs in sorted(st['rules'].items()) for e in rs.get('history') or []
                   if isinstance(e, dict) and e.get('from') != e.get('to') and isinstance(e.get('ts'), (int, float)) and e['ts'] >= cutoff]
        lc = [h for h in st['lifecycle_history'] if isinstance(h, dict) and h.get('ts', 0) >= cutoff]
        # The owner is asked only whether a category is needed at all, with a suggestion
        arthur = []
        cats = {}
        for rid, v in rules.items():
            cats.setdefault(v['category'], []).append((rid, v))
        for cat, items in sorted(cats.items()):
            if len(items) < L['category_min_rules']:
                continue
            live = [(rid, v) for rid, v in items if v['status'] != 'retired']
            retired_now = any(ch['to'] == 'retired' and ch['id'] in dict(items) for ch in changes)
            if live and not any('catching' in v['labels'] for _, v in live) and all(set(v['labels']) & {'dead', 'noisy'} for _, v in live):
                arthur.append({'category': cat, 'question': f'Keep the "{cat}" rule category?', 'suggestion': 'retire the category (no rule caught anything real; all are dead or noisy)',
                               'numbers': {'rules': len(items), 'live': len(live)}})
            elif not live and retired_now:
                arthur.append({'category': cat, 'question': f'All {len(items)} rules in "{cat}" were retired. Keep the category?', 'suggestion': 'drop the category; propose again if a new problem appears',
                               'numbers': {'rules': len(items), 'live': 0}})
        noisy = [rid for rid, v in rules.items() if 'noisy' in v['labels']]
        unconfirmed = [rid for rid, v in rules.items() if 'unconfirmed' in v['labels']]
        rec = st.get('state_recovered') if isinstance(st.get('state_recovered'), dict) else None
        if rec and rec.get('ts', 0) < (st.get('last_health') or 0):
            rec = None  # was in the last report
        h = {'generated': now, 'date': _date(now), 'rules': rules, 'conflicts': [x for x in cf if x['type'] != 'flapping'],
             'flapping': [x for x in cf if x['type'] == 'flapping'], 'unconfirmed': unconfirmed,
             'suspect_runs': {'count': st.get('suspect_runs', 0), 'last': st.get('suspect_last')},
             'skipped_lines': st.get('skipped_lines', 0), 'state_recovered': rec,
             'proposed_without_probe': [rid for rid, r in sorted(defs.items()) if _is_design(r) and effective(r, st)[0] != 'retired'
                                        and rid in {x['id'] for x in _read_rules(f'{fq()}/rules-local.json')}],
             'changes': changes, 'lifecycle_changes': lc, 'lifecycle': {k: L[k] for k in bounds(st)}, 'lifecycle_clamped': clamped, 'arthur': arthur,
             'needs_attention': bool(cf or noisy or arthur or unconfirmed)}
        h['markdown'] = health_markdown(h)
        _write_json(f'{fq()}/health.json', h)
        st['last_health'] = now
        save_state(st)
        if write_md:
            p = f'{core}/hub-web/reviews/{h["date"]}-frontend-rules-health.md'
            os.makedirs(os.path.dirname(p), exist_ok=True)
            tmp = f'{p}.tmp{os.getpid()}'
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(h['markdown'])
            os.replace(tmp, p)
        return h


def _ids(ids, n=5):
    ids = list(ids)
    return ', '.join(ids[:n]) + (f' …(+{len(ids) - n})' if len(ids) > n else '') if ids else '無'


def health_markdown(h):
    """At most 20 lines, for a phone. Lines that need a decision come last and are never cut."""
    r = h['rules']
    by = lambda lab: [k for k, v in r.items() if lab in v['labels']]  # noqa: E731
    cnt = {s: sum(1 for v in r.values() if v['status'] == s) for s in STATUSES}
    L = [f'# 前端規則健康度 {h["date"]}',
         f'**{"需要處理" if h["needs_attention"] else "一切正常"}**;共 {len(r)} 條:生效 {cnt["active"]}、試行 {cnt["trial"]}、降級 {cnt["demoted"]}、退場 {cnt["retired"]}']
    if h['unconfirmed']:
        L.append(f'- 命中但沒人確認也沒人報誤報(unconfirmed):{_ids(h["unconfirmed"])}。needs triage: confirm or report false positive')
    if h['suspect_runs']['count']:
        L.append(f'- 疑似巡檢故障(整批規則同時命中,已不計入):{h["suspect_runs"]["count"]} 次')
    if h.get('state_recovered'):
        L.append(f'- 狀態檔壞了,已改名保留並從空白重來(state_recovered):{h["state_recovered"].get("moved_to", "")}')
    if h['lifecycle_clamped']:
        L.append(f'- 門檻覆寫超出範圍已夾回:{_ids(x["key"] for x in h["lifecycle_clamped"])}')
    L += [f'- 擋到真問題:{_ids(by("catching"))}',
          f'- 誤報多:{_ids(by("noisy"))}',
          f'- 久未命中(有證據價值,保留):{_ids(by("quiet"))}',
          f'- 久未命中(無證據價值):{_ids(by("dead"))}',
          f'- 沒有重現案例:{len(by("untested"))} 條;還沒有 probe(靠審查者判定):{_ids(h["proposed_without_probe"])}',
          f'- 巡檢沒跑到的 probe:{_ids(by("unknown_probe"))}',
          f'- 衝突:{len(h["conflicts"])};反覆命中又清除:{_ids(x["id"] for x in h["flapping"])}']
    for x in h['conflicts'][:2]:
        L.append('  · ' + (f'{x["ids"][0]} vs {x["ids"][1]}:{x["key"]} {x["values"][0]} / {x["values"][1]}' if x['type'] == 'params' else f'{x["id"]}:git 與 local 內容不同'))
    L.append(f'- 本週狀態變更 {len(h["changes"])} 筆')
    for ch in h['changes'][:3]:
        L.append(f'  · {ch["id"]} {ch["from"]}→{ch["to"]}:{ch["reason"][:60]}')
    for x in h['lifecycle_changes'][:2]:
        L.append(f'- 門檻自調:{x["key"]} {x["from"]}→{x["to"]}({x["numbers"]})')
    tail = [f'- 請主人決定:{a["question"]} 建議:{a["suggestion"]}' for a in h['arthur'][:2]] or ['- 需要主人決定的事:無(其餘由系統自己處理)']
    return '\n'.join(L[:20 - len(tail)] + tail) + '\n'


# ───── tick ─────
def tick(now, core=CORE):
    """Called every hour: ingest, sync_missed, tune, and health when it is due. Every error is caught and named in the result. No lock: nothing is
    written, `skipped: state locked`. Always a text of at most 240 characters."""
    parts, locked = [], False

    def step(name, fn):
        nonlocal locked
        if locked:
            return
        try:
            parts.append(fn())
        except LockTimeout:
            locked = True
            parts.append(f'{name} skipped: state locked')
        except Exception as e:  # noqa: BLE001
            parts.append(f'{name} failed: {type(e).__name__}: {e}')

    def do_ingest():
        r = ingest(now, core)
        s = f'ingest {r["live"]} live runs' + (' (recovered)' if r['recovered'] else '')
        if r['skipped']:
            s += f', {r["skipped"]} bad lines skipped'
        if r['suspect']:
            s += f', {r["suspect"]} suspect runs ignored'
        if r['state_recovered']:
            s += ', state_recovered'
        return s

    def do_tune():
        ch = tune(now, core)
        return f'tune {len(ch)} changes' + (' (' + ', '.join(f'{c["id"]} {c["from"]}→{c["to"]}' for c in ch[:3]) + ')' if ch else '')

    def do_health():
        st = state()
        if now - (st.get('last_health') if _num(st.get('last_health')) else 0) >= lifecycle(st)['health_days'] * DAY:
            h = health(now, core, write_md=True)
            return 'health written' + (' (needs attention)' if h['needs_attention'] else '')
        return None

    step('ingest', do_ingest)
    step('sync', lambda: f'sync {len(sync_missed(core, now))} proposed')
    step('tune', do_tune)
    step('health', do_health)
    out = '; '.join(p for p in parts if p)
    return out if len(out) <= 240 else out[:239] + '…'


# ───── CLI ─────
def main(argv=None, core=CORE):
    import argparse
    ap = argparse.ArgumentParser(description='frontend rules lifecycle')
    sub = ap.add_subparsers(dest='cmd', required=True)
    for name in ('tick', 'health', 'list', 'conflicts', 'fp', 'hit', 'confirm', 'propose'):
        p = sub.add_parser(name)
        p.add_argument('--json', action='store_true')
        if name == 'health':
            p.add_argument('--write', action='store_true')
        if name in ('fp', 'hit', 'confirm'):
            p.add_argument('id')
            p.add_argument('--by', default='arthur')
        if name == 'fp':
            p.add_argument('--reason', required=True)
        if name == 'hit':
            p.add_argument('--detail', required=True)
        if name == 'confirm':
            p.add_argument('--detail')
        if name == 'propose':
            p.add_argument('--text', required=True)
            p.add_argument('--source-type', required=True)
            p.add_argument('--ref', required=True)
            p.add_argument('--quote')
            p.add_argument('--probe')
            p.add_argument('--params')
            p.add_argument('--pages')
            p.add_argument('--category')
    a = ap.parse_args(argv)
    now = int(time.time())
    try:
        if a.cmd == 'tick':
            out = tick(now, core)
        elif a.cmd == 'health':
            h = health(now, core, write_md=a.write)
            out = h if a.json else h['markdown']
        elif a.cmd == 'list':
            defs, st = definitions(core), state()
            out = [{'id': k, 'status': effective(r, st)[0], 'kind': r.get('kind'), **{x: _rs(st, k, False).get(x, 0) for x in ('runs', 'hits', 'episodes', 'false_positives', 'confirmations')}} for k, r in sorted(defs.items())]
            if not a.json:
                out = '\n'.join(f'{o["id"]}  {o["status"]}  {o["kind"]}  runs={o["runs"]} hits={o["hits"]} ep={o["episodes"]} fp={o["false_positives"]} confirmed={o["confirmations"]}' for o in out) or '(no rules)'
        elif a.cmd == 'conflicts':
            out = conflicts(definitions(core), state(), now)
            if not a.json:
                out = '\n'.join(_canon(x) for x in out) or 'no conflicts'
        elif a.cmd == 'fp':
            n = false_positive(a.id, a.reason, a.by, now, core)
            out = {'id': a.id, 'false_positives': n} if a.json else f'{a.id}: false positives = {n}'
        elif a.cmd == 'hit':
            n = hit(a.id, a.detail, a.by, now, core)
            out = {'id': a.id, 'hits': n} if a.json else f'{a.id}: hits = {n} (counts as confirmation)'
        elif a.cmd == 'confirm':
            n = confirm(a.id, a.by, now, a.detail, core)
            out = {'id': a.id, 'confirmations': n} if a.json else f'{a.id}: confirmations = {n}'
        else:
            res = propose(a.text, a.source_type, a.ref, now, quote=a.quote, probe=a.probe, params=json.loads(a.params) if a.params else None,
                          pages=a.pages.split(',') if a.pages else None, category=a.category, core=core)
            out = res if a.json else f'{"created" if res["created"] else "exists"}: {res["rule"]["id"]} ({res["rule"]["kind"]}, {res["rule"]["status"]}); needs: {", ".join(res["needs"]) or "nothing"}'
    except (ValueError, OSError) as e:
        print(f'error: {e}', file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=1) if isinstance(out, (dict, list)) else out)
    return 0


if __name__ == '__main__':
    sys.exit(main())
