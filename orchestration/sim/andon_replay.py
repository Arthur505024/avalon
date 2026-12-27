"""First-pass yield by step/cause/grade/vendor and 'stop the line' (andon) replay (read-only, stdlib only).
Usage: python3 orchestration/sim/andon_replay.py [--state DIR] [--runs DIR] [--events FILE] [--backlog FILE] [--repo DIR] [--fix-hours H] [--now EPOCH] [--sample] [--out FILE] [--json]"""
import argparse, ast, contextlib, datetime, fnmatch, json, os, re, statistics, sys, time
from collections import Counter, defaultdict

H, WINDOWS, STEPS = 3600, (2, 6, 24), ('test', 'review', 'scope', 'guard', 'merge', 'other')
WORK_STEPS = {'build', 'test', 'review', 'verify', 'deploy', 'plan'}
HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.realpath(os.path.join(HERE, '..', '..'))
sys.path.insert(0, os.path.dirname(HERE))
import paths, test_select as ts  # noqa: E402
try: from quest_runner import failure_cause as _fc
except Exception: _fc = None  # pragma: no cover

FAIL_RE = re.compile(r'^(?:FAIL|ERROR): (\S+) \(([^)\s]*)\)')
NOISE_RE = re.compile(r'lock busy|LockTimeout|test slot busy|waiting for a CPU slot|unit-test check skipped', re.I)
CHILD_RE = re.compile(r'^(?:parked at round \d+:\s*)?child \w+ was parked')
SCOPE_PAT = ('files outside allowed_paths', 'max_diff_lines', 'needs scope:', 'build produced no changes')
GUARD_PAT = ('寫死數增加', '引擎檔私有字詞增加', 'tests removed without contract', 'page_delete', '刪 / 改名網站頁面',
             'relaxed-zone change adds forbidden', 'files in a locked area', 'the api never allows', 'related_tests')
FILE_OWNER_TID = 'test_file_owners.FileOwnersTest.test_every_file_has_exactly_one_class'

def _rtxt(p):
    with open(p, encoding='utf-8', errors='replace') as f: return f.read()

def _rjson(p):
    with contextlib.suppress(OSError, ValueError):
        with open(p, encoding='utf-8') as f: return json.load(f)

def load_inputs(state_dir, runs_dir=None, events_path=None, backlog_path=None):
    runs_dir, events_path = runs_dir or os.path.join(state_dir, 'quest-runs'), events_path or os.path.join(state_dir, 'quest-events.jsonl')
    runs, ledgers = [], {}
    for sub in ('done', 'parked', ''):
        d = os.path.join(runs_dir, sub)
        for n in sorted(os.listdir(d)) if os.path.isdir(d) else ():
            if n.endswith('.json') and isinstance(r := _rjson(os.path.join(d, n)), dict):
                r.setdefault('id', n[:-5]); runs.append((sub or 'active', r))
    with contextlib.suppress(OSError):
        with open(events_path, encoding='utf-8') as f:
            for line in f:
                with contextlib.suppress(ValueError):
                    if isinstance(row := json.loads(line), dict) and row.get('field') == 'ledger' and isinstance(row.get('ledger'), dict) and row.get('id'):
                        ledgers[row['id']] = row['ledger']
    bl = _rjson(backlog_path) if backlog_path else None
    tasks = {t['id']: t for t in (bl.get('tasks') if isinstance(bl, dict) else bl) or [] if isinstance(t, dict) and t.get('id')}
    return runs, ledgers, tasks, runs_dir

def extract_test_ids(text):
    out = set()
    for line in str(text or '').splitlines():
        if not NOISE_RE.search(line) and (m := FAIL_RE.match(line.strip())):
            n, w = m.groups()
            tid = (n if '.' in n else f'{n}._FailedTest') if w.startswith('unittest.') else (w if w.endswith('.' + n) else f'{w}.{n}')
            if tid.split('.')[0].startswith('test_') and '.' in tid and not tid.endswith('.py'): out.add(tid)
    return out

def _tok(v):
    v = v[0] if isinstance(v, (list, tuple)) and v else v
    return v.strip().split()[0].split('/')[0].split(':')[0] if isinstance(v, str) and v.strip() else None

def _first_vendor(r, lg):
    hs, stgs, steps = [h for h in r.get('history') or [] if isinstance(h, dict)], [s for s in r.get('stages') or [] if isinstance(s, dict)], [s for s in (lg or {}).get('steps') or [] if isinstance(s, dict)]
    for v in (next((_tok(h.get('agent') or h.get('detail')) for h in hs if h.get('event') == 'launch' and _tok(h.get('agent') or h.get('detail'))), None),
              next((_tok(s.get('actor')) for s in stgs if s.get('step') == 'build' and _tok(s.get('actor'))), None),
              next((_tok(s.get('provider')) for s in steps if s.get('step') == 'build' and _tok(s.get('provider'))), None), _tok(r.get('crew')), _tok(r.get('agent'))):
        if v: return v
    return 'mothership' if any(h.get('event') == 'plan-launch' for h in hs) or r.get('children') else 'unknown'

def _classify_first_failure(r):
    hs = [h for h in r.get('history') or [] if isinstance(h, dict)]
    if not (fails := [h for h in hs if h.get('event') in ('retry', 'park', 'escalate', 'refresh-fix')]): return 'other', 'unknown'
    f0 = fails[0]; prev = hs[hs.index(f0) - 1] if hs.index(f0) > 0 else {}
    det, raw = str(f0.get('detail') or ''), f0.get('step'); low = det.lower()
    stg = next((s for s in r.get('stages') or [] if isinstance(s, dict) and s.get('outcome') in ('fail', 'reject')), {})
    c = f0.get('cause') or (_fc(det)[0] if _fc and det.strip() else None)
    if (not c or c == 'other') and stg.get('summary') and _fc: c = _fc(stg['summary'])[0]
    if raw == 'build' and (not c or c == 'other') and 'timed out' in str(stg.get('summary') or '').lower(): c = 'timeout'
    if raw == 'parked':
        raw = ('children' if CHILD_RE.match(det) else 'deploy' if 'deploy failed' in low
               else 'merge' if 'merge failed:' in low or (c == 'merge_conflict' and 'could not attach worktree' not in low)
               else 'test' if any(p in low for p in ('tests on main after merge failed', 'refresh failed', 'refresh fix')) or prev.get('step') in ('test', 'verify')
               else 'scope' if 'scope check failed' in low or 'needs scope:' in low or prev.get('step') == 'scope'
               else 'review' if 'reviewer failed' in low or 'review' in low or prev.get('step') == 'review' else prev.get('step') or 'other')
    is_scope = any(p in low for p in SCOPE_PAT)
    if not is_scope and (c == 'guard' or any(p in low for p in GUARD_PAT)): return 'guard', 'guard'
    if is_scope or raw == 'scope': return 'scope', 'scope' if c in (None, 'other', 'guard') else c
    return (('test', c or 'test_fail') if raw in ('test', 'verify') else ('review', c or 'review_reject') if raw == 'review'
            else ('merge', c or 'merge_conflict') if raw == 'merge' else ('other', c or 'other'))

def compute_fpy(runs, ledgers, tasks):
    closed = [(sub, r) for sub, r in runs if sub in ('done', 'parked')]
    by_step, by_cause, by_grade, by_vendor = Counter(), Counter(), defaultdict(lambda: [0, 0]), defaultdict(lambda: [0, 0])
    passed, usd_pass, usd_fail = 0, 0.0, 0.0
    for sub, r in closed:
        qid, lg = r['id'], r.get('ledger') or ledgers.get(r['id']) or {}
        usd = lg.get('equiv_usd_total') if isinstance(lg.get('equiv_usd_total'), (int, float)) else 0.0
        grade, vendor = (tasks.get(qid) or {}).get('grade') or r.get('grade') or 'unknown', _first_vendor(r, lg)
        ok = sub == 'done' and not any(isinstance(h, dict) and h.get('event') in ('retry', 'park', 'escalate', 'refresh-fix') for h in r.get('history') or [])
        by_grade[grade][1] += 1; by_vendor[vendor][1] += 1
        if ok: passed += 1; usd_pass += usd; by_grade[grade][0] += 1; by_vendor[vendor][0] += 1
        else: usd_fail += usd; st, cs = _classify_first_failure(r); by_step[st] += 1; by_cause[cs] += 1
    tot, fmt = len(closed), lambda d: {k: {'passed': p, 'total': n, 'rate': round(p / n, 4) if n else 0.0} for k, (p, n) in d.items()}
    gs = [g for g in ('simple', 'dev', 'heavy', 'long') if g in by_grade] + sorted(k for k in by_grade if k not in ('simple', 'dev', 'heavy', 'long'))
    return {'passed': passed, 'total': tot, 'failed': tot - passed, 'rate': round(passed / tot, 4) if tot else 0.0,
            'usd_first_pass': round(usd_pass, 2), 'usd_reworked': round(usd_fail, 2), 'by_step': {s: by_step[s] for s in STEPS},
            'by_cause': dict(by_cause.most_common()), 'by_grade': fmt({g: by_grade[g] for g in gs}),
            'by_vendor': fmt(dict(sorted(by_vendor.items(), key=lambda kv: (-kv[1][1], kv[0]))))}

class CoverageMap:
    def __init__(self, repo_root=None, explicit=None):
        self.explicit, self.root = {k: set(v) for k, v in (explicit or {}).items()}, repo_root
        self.graph, _ = ts.build(repo_root) if repo_root and os.path.isdir(repo_root) else ({}, set())
        self.by_mod, self.by_base = {os.path.basename(f)[:-3]: f for f in self.graph if ts.is_test(f)}, defaultdict(list)
        for p in self.graph: self.by_base[os.path.basename(p)].append(p)
        self.ref_files = [os.path.relpath(os.path.join(dp, fn), repo_root) for top in ('orchestration', 'hub-web')
                          for dp, _, fns in (os.walk(os.path.join(repo_root, top)) if repo_root and os.path.isdir(os.path.join(repo_root, top)) else ())
                          for fn in fns if not fn.endswith('.py') and any(fnmatch.fnmatch(os.path.relpath(os.path.join(dp, fn), repo_root), pat) for pat in ts.BY_REFERENCE)]
        self.known, self._strs, self._cov = set(self.graph) | set(self.ref_files), {}, {}

    def covered(self, tid):
        mod = tid.split('.')[0]; tf = self.by_mod.get(mod)
        for k in (tid, mod, tf):
            if k and k in self.explicit: return self.explicit[k], k
        if not tf: return set(), None
        if tf not in self._cov:
            mods = {m for m, tfs in self.graph.items() if tf in tfs}; cov = set(mods)
            for m in mods:
                if m not in self._strs:
                    with contextlib.suppress(Exception): self._strs[m] = ts._strings(ast.parse(_rtxt(os.path.join(self.root, m))))
                ss, helper = self._strs.get(m, ()), m.startswith(('tests/', 'orchestration/tests/')) and not ts.is_test(m)
                for s in ss:
                    if '.py' in s:
                        for b, ps in self.by_base.items():
                            if b in s: cov.update(p for p in ps if p != m)
                cov.update(rf for rf in self.ref_files if not (helper and os.path.isfile(os.path.join(self.root, 'tests', 'fixtures', os.path.basename(rf)))) and ts._mentions(rf, ss))
            self._cov[tf] = cov
        return self._cov[tf], tf

    def touches(self, paths_list, tid):
        cov, tf = self.covered(tid)
        if not paths_list: return True
        if self.explicit and any(k in self.explicit for k in (tid, tid.split('.')[0], tf)):
            return any(p.rstrip('/') in cov or any(c.startswith(p) for c in cov if p.endswith('/')) for p in paths_list)
        for p in paths_list:
            pn = p.rstrip('/')
            if pn in ('docs', 'design') or p.startswith(('docs/', 'design/')) or p.endswith(ts.NON_CODE_EXT): continue
            if pn in ts.RUN_ALL or pn in cov or (p.endswith('/') and any(c.startswith(p) for c in cov)) or (not p.endswith('/') and self.known and pn not in self.known): return True
        return False

def _attempts_and_failures(runs, tasks, logs_dir):
    logs_by_q = defaultdict(list)
    for fn in sorted(os.listdir(logs_dir)) if logs_dir and os.path.isdir(logs_dir) else ():
        parts = fn[:-4].split('.') if fn.endswith('.log') and ('.test.' in fn or '.verify.' in fn) else []
        if len(parts) >= 4 and parts[3].isdigit():
            p = os.path.join(logs_dir, fn)
            with contextlib.suppress(OSError):
                if not (os.path.exists(p + '.rc') and _rtxt(p + '.rc').strip() == '0'):
                    logs_by_q[parts[0]].append((int(parts[3]), parts[1], parts[2], extract_test_ids(_rtxt(p))))
    attempts, failures, fix_durs = [], [], []
    for sub, r in runs:
        qid, t = r['id'], tasks.get(r['id']) or {}
        paths_l, fix_tids = list(r.get('files') or []) or list((t.get('contract') or {}).get('allowed_paths') or []), set(str(t.get('test_fix') or '').split())
        hs = [h for h in r.get('history') or [] if isinstance(h, dict) and isinstance(h.get('ts'), (int, float))]
        if sub == 'done' and len(hs) >= 2 and hs[-1]['ts'] > hs[0]['ts'] and (fix_tids or (t.get('priority') == 'P0' and (t.get('grade') or r.get('grade')) == 'simple')):
            fix_durs.append(hs[-1]['ts'] - hs[0]['ts'])
        resumes, stgs = sorted(h['ts'] for h in hs if h.get('event') in ('resume', 'rescue')), [s for s in r.get('stages') or [] if isinstance(s, dict) and isinstance(s.get('started'), (int, float))]
        q_atts, cur, prev_r = [], None, 0
        for s in stgs:
            rnd, end_s = s.get('round') or 1, s.get('ended') or s['started']
            crossed = cur and any(cur['end'] <= rt <= end_s for rt in resumes)
            if cur is None or s.get('step') == 'build' or rnd < prev_r or crossed:
                if cur: q_atts.append(cur)
                st0 = max(s['started'], max((rt for rt in resumes if rt <= end_s), default=s['started'])) if crossed else s['started']
                cur = {'qid': qid, 'start': st0, 'end': max(end_s, st0), 'work_s': 0.0, 'tids': set(), 'paths': paths_l, 'fix_tids': fix_tids}
            prev_r, cur['end'] = rnd, max(cur['end'], end_s)
            sec = s.get('seconds') if isinstance(s.get('seconds'), (int, float)) else 0
            if s.get('step') in WORK_STEPS or (s.get('step') == 'scope' and 0 < sec <= 120): cur['work_s'] += max(0.0, float(sec))
        if stgs and cur: q_atts.append(cur)
        for h in (() if stgs else hs):
            if (ev := h.get('event')) in ('launch', 'plan-launch'):
                if cur: q_atts.append(cur)
                cur = {'qid': qid, 'start': h['ts'], 'end': h['ts'], 'work_s': 0.0, 'tids': set(), 'paths': paths_l, 'fix_tids': fix_tids}
            elif cur and ev in ('built', 'scope-ok', 'tests-ok', 'retry', 'park', 'escalate', 'merged', 'verified', 'done'):
                cur['end'] = max(cur['end'], h['ts']); cur['work_s'] = max(0.0, float(cur['end'] - cur['start']))
                if ev in ('retry', 'park', 'escalate', 'done'): q_atts.append(cur); cur = None
        if not stgs and cur: q_atts.append(cur)
        dedup = []
        for ts_v, step, rnd, tids in sorted(logs_by_q.get(qid, [])):
            if dedup and dedup[-1][1] == step == 'verify' and dedup[-1][2] == rnd and ts_v - dedup[-1][0] <= 900: dedup[-1][3] |= tids
            else: dedup.append([ts_v, step, rnd, set(tids)])
        for h in (() if dedup else hs):
            det = str(h.get('detail') or '')
            if h.get('event') in ('retry', 'park') and not CHILD_RE.match(det) and (h.get('cause') or (_fc(det)[0] if _fc and det.strip() else None)) == 'test_fail':
                dedup.append([int(h['ts']), h.get('step') or 'test', f'r{h.get("round") or 1}', extract_test_ids(det)])
        for ts_v, step, _, tids in dedup:
            failures.append({'id': len(failures), 'ts': ts_v, 'qid': qid, 'step': step, 'tids': tids})
            if cand := ([a for a in q_atts if a['start'] - 60 <= ts_v <= a['end'] + 600] or [a for a in q_atts if a['start'] <= ts_v]): cand[-1]['tids'] |= tids
        attempts.extend(q_atts)
    return attempts, failures, (statistics.median(fix_durs) / H if fix_durs else 0.5)

def replay_window(window_h, attempts, failures, cov_map, fix_h):
    w_s, fix_s, by_tid = window_h * H, fix_h * H, defaultdict(list)
    for f in failures:
        for tid in f['tids']: by_tid[tid].append((f['ts'], f['qid'], f['id']))
    clusters, clustered_fids, post_fids = [], set(), set()
    for tid, occ in sorted(by_tid.items()):
        occ.sort(); floor = k = 0
        while k < len(occ):
            in_w = [occ[m] for m in range(floor, k + 1) if occ[k][0] - occ[m][0] <= w_s]
            if len({q for _, q, _ in in_w}) < 3: k += 1; continue
            start_ts, trig_ts, end_k = in_w[0][0], occ[k][0], k
            while end_k + 1 < len(occ) and occ[end_k + 1][0] - occ[end_k][0] <= w_s: end_k += 1
            last_ts = occ[end_k][0]; sl = [occ[m] for m in range(floor, end_k + 1) if occ[m][0] >= start_ts]
            qs = list(dict.fromkeys(q for _, q, _ in sl)); qs_set = set(qs)
            clustered_fids.update(fid for _, _, fid in sl); post_fids.update(fid for t_v, _, fid in sl if t_v > trig_ts)
            _, tf = cov_map.covered(tid); p_fix, p_span = trig_ts + fix_s, max(last_ts, trig_ts + fix_s)
            saved = wasted_fix = wasted_span = 0.0
            for a in attempts:
                if tid in a['fix_tids'] or (tf and a['paths'] and set(a['paths']) <= {tf, 'orchestration/file-owners.json'}): continue
                if not (trig_ts < a['start'] <= p_span) or not cov_map.touches(a['paths'], tid): continue
                if tid in a['tids']: saved += a['work_s'] / H
                elif a['qid'] not in qs_set:
                    wasted_span += a['work_s'] / H
                    if a['start'] <= p_fix: wasted_fix += a['work_s'] / H
            clusters.append({'test_id': tid, 'start_ts': start_ts, 'trigger_ts': trig_ts, 'last_ts': last_ts, 'quests': qs,
                             'quest_count': len(qs), 'failures': len(sl), 'saved_h': round(saved, 2),
                             'wasted_h': round(wasted_fix, 2), 'wasted_span_h': round(wasted_span, 2), 'p0_fix_h': round(fix_h, 2)})
            floor = k = end_k + 1
    clusters.sort(key=lambda c: (-c['quest_count'], -c['saved_h'], c['start_ts'], c['test_id']))
    tot_f = len(failures); share = round(len(clustered_fids) / tot_f, 4) if tot_f else 0.0; under = (len(clustered_fids) * 5 < tot_f) if tot_f else True
    rec = ("no andon — only 'run the card's selected tests before build'" if under
           else "clustered share >= 1/5 (passes 20% research gate); bound any pause to one P0 fix window and run the card's selected tests before build")
    return {'window_h': window_h, 'clusters': clusters, 'test_failures': tot_f, 'clustered_failures': len(clustered_fids),
            'post_trigger_failures': len(post_fids), 'clustered_share': share, 'gate_under_fifth': under, 'recommendation': rec,
            'saved_h': round(sum(c['saved_h'] for c in clusters), 2), 'wasted_h': round(sum(c['wasted_h'] for c in clusters), 2),
            'wasted_span_h': round(sum(c['wasted_span_h'] for c in clusters), 2)}

def analyse(runs, ledgers, tasks, logs_dir=None, repo_root=REPO, fix_hours=None, coverage=None):
    fpy, (attempts, failures, med_fix_h) = compute_fpy(runs, ledgers, tasks), _attempts_and_failures(runs, tasks, logs_dir)
    fh, cov_map = (fix_hours if fix_hours is not None else round(med_fix_h, 2)), CoverageMap(repo_root, coverage)
    return {'run_counts': {k: sum(1 for s, _ in runs if s == k) for k in ('done', 'parked', 'active')},
            'fix_hours': fh, 'fpy': fpy, 'test_failures_total': len(failures),
            'test_failures_with_id': sum(1 for f in failures if f['tids']),
            'windows': {str(w): replay_window(w, attempts, failures, cov_map, fh) for w in WINDOWS}}

def _utc(t): return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime('%Y-%m-%d %H:%M')

def render(res, source, sample=False):
    f, w6 = res['fpy'], res['windows']['6']
    L = (['SAMPLE: generated from fixtures', ''] if sample else []) + [
        '# First-pass yield and stop-the-line (andon) replay (2026-12)', '', f'Source: {source}',
        'Command: `python3 orchestration/sim/andon_replay.py --out docs/reports/andon-replay-2026-12.md`', '',
        f'In plain words: **{f["passed"]} of {f["total"]}** closed quests passed first time (**{f["rate"]*100:.1f}%**; '
        f'${f["usd_first_pass"]:.2f} API-equiv first-pass vs ${f["usd_reworked"]:.2f} reworked). '
        f'Across {res["test_failures_total"]} failed test/verify runs ({res["test_failures_with_id"]} with `FAIL`/`ERROR` test IDs), '
        f'a 6 h window finds **{len(w6["clusters"])} clusters** ({w6["clustered_failures"]}/{w6["test_failures"]} = **{w6["clustered_share"]*100:.1f}%**): '
        f'pausing covered builds for one P0 fix card ({res["fix_hours"]:.2f} h) would avoid **{w6["saved_h"]:.2f} h** of rework vs '
        f'**{w6["wasted_h"]:.2f} h** of non-failing work paused (**{w6["wasted_span_h"]:.2f} h** if held across the full unfixed span). '
        f'Gate check (6 h): **{w6["recommendation"]}**.', '',
        '## First-pass yield', '| split | bucket | count | share |', '|---|---|---|---|',
        f'| overall | all closed quests | {f["passed"]} / {f["total"]} | {f["rate"]*100:.1f}% FPY |',
        *[f'| first-failure step | {s} | {n} failed | {(100*n/f["failed"] if f["failed"] else 0):.1f}% of fails |' for s, n in f['by_step'].items()],
        *[f'| first-failure cause | {c} | {n} failed | {(100*n/f["failed"] if f["failed"] else 0):.1f}% of fails |' for c, n in f['by_cause'].items()],
        *[f'| grade | {g} | {v["passed"]} / {v["total"]} | {v["rate"]*100:.1f}% FPY |' for g, v in f['by_grade'].items()],
        *[f'| builder vendor | {k} | {v["passed"]} / {v["total"]} | {v["rate"]*100:.1f}% FPY |' for k, v in f['by_vendor'].items()], '',
        '## Stop-the-line replay (N = 2, 6, 24 h)',
        '| window | clusters | clustered / test fails | gate | avoided rework h | paused clean h (P0 fix / span) | recommendation |', '|---|---|---|---|---|---|---|',
        *[f'| {k} h | {len(w["clusters"])} | {w["clustered_failures"]}/{w["test_failures"]} ({w["clustered_share"]*100:.1f}%) | '
          f'{"<20%" if w["gate_under_fifth"] else ">=20%"} | {w["saved_h"]:.2f} | {w["wasted_h"]:.2f} / {w["wasted_span_h"]:.2f} | {w["recommendation"]} |'
          for k in ('2', '6', '24') for w in [res['windows'][k]]]]
    if fo := [c for c in w6['clusters'] if c['test_id'] == FILE_OWNER_TID]:
        c0 = min(fo, key=lambda c: c['start_ts'])
        L += ['', f'2026-12-08 file-owner case (`{FILE_OWNER_TID}`): clustered `{_utc(c0["start_ts"])} .. {_utc(c0["last_ts"])}` UTC '
                  f'(triggered `{_utc(c0["trigger_ts"])}` on 3rd quest; {c0["quest_count"]} quests: {", ".join(c0["quests"][:5])}), '
                  f'avoiding **{c0["saved_h"]:.2f} h** rework vs **{c0["wasted_h"]:.2f} h** paused during a P0 fix ({c0["wasted_span_h"]:.2f} h full span).']
    L += ['', '## Clusters by window', '| window | test id | span (UTC) | quests | fails | avoided h | paused h (fix / span) | examples |', '|---|---|---|---|---|---|---|---|']
    for k in ('2', '6', '24'):
        cs = res['windows'][k]['clusters']
        L += ([f'| {k} h | `{c["test_id"]}` | {_utc(c["start_ts"])}..{_utc(c["last_ts"])} | {c["quest_count"]} | {c["failures"]} | '
               f'{c["saved_h"]:.2f} | {c["wasted_h"]:.2f} / {c["wasted_span_h"]:.2f} | {", ".join(c["quests"][:3])} |' for c in cs]
              or [f'| {k} h | (none) | - | 0 | 0 | 0.00 | 0.00 / 0.00 | - |'])
    L += ['', '## Rules and unknowns',
          '- FPY: closed runs (`done` + `parked`) reaching `done` with no `retry`, `park`, `escalate`, or `refresh-fix`. Grade = initial Backlog `grade`; vendor = round-1 builder (`mothership` for plan-only parents). `scope` = boundary/size overruns; `guard` = hardcode/privacy/forbidden-content/locked-area/removed-test checks.',
          f'- Test IDs & clusters: `FAIL:`/`ERROR:` lines from non-zero `test`/`verify` logs (`verify` `-k` reruns within 15 min collapsed; lock/slot-busy noise excluded; history fallback when logs missing). Cluster = >=3 quests failing one test within N h (in-flight builds at trigger are not retroactively paused). Avoided rework = post-trigger covered attempts failing that test (passing retries are not counted as saved or as clean paused work). Coverage uses `test_select`; P0 fix window = {res["fix_hours"]:.2f} h (median closed P0/`test_fix` run).',
          '- Unknowns: timeouts/crashes without `FAIL`/`ERROR` lines carry no test ID; today\'s `test_select` map already knows files added earlier in December; if a P0 fix card stalls or parks on a flaky/repo-wide test, paused clean work shifts from the P0-fix figure toward the full-span figure.']
    return '\n'.join(L) + '\n'

def _disp(p):
    rp = os.path.realpath(p)
    return os.path.relpath(rp, REPO) if rp == REPO or rp.startswith(REPO + os.sep) else paths.short(p)

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for flag, dflt in (('--state', None), ('--runs', None), ('--events', None),
                       ('--backlog', os.path.join(REPO, 'backlog', 'tasks.json')), ('--repo', REPO), ('--source', None), ('--out', None)):
        ap.add_argument(flag, default=dflt)
    ap.add_argument('--fix-hours', type=float, default=None); ap.add_argument('--now', type=float, default=None)
    ap.add_argument('--sample', action='store_true'); ap.add_argument('--json', action='store_true')
    a = ap.parse_args(argv)
    runs, ledgers, tasks, runs_dir = load_inputs(a.state or paths.get('STATE'), a.runs, a.events, a.backlog)
    res = analyse(runs, ledgers, tasks, os.path.join(runs_dir, 'logs'), a.repo, a.fix_hours)
    rc, ts_s = res['run_counts'], datetime.datetime.fromtimestamp(a.now if a.now is not None else time.time(), datetime.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    src = a.source or f'{len(runs)} quest run records ({rc["done"]} done, {rc["parked"]} parked, {rc["active"]} active) from {_disp(runs_dir)}, quest-events.jsonl, and {_disp(a.backlog)} (measured {ts_s}).'
    txt = json.dumps(res, indent=1) if a.json else render(res, src, a.sample)
    if a.out:
        with open(a.out, 'w', encoding='utf-8') as f: f.write(txt)
    else: sys.stdout.write(txt)

if __name__ == '__main__':
    main()
