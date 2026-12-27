#!/usr/bin/env python3
"""How long the full suite of unit tests takes: from the scheduler's own records (test / verify steps in quest-runs/logs), no extra timing.
Each entry = from the start in the file name (<id>.<step>.r<n>.<start second>.log) to the time of <log>.rc; only 5-3600 seconds count.
Fallback limit: AVALON_TEST_TIMEOUT_S in tests/run.sh (else 300); limit of a card: resolve(). checks.py uses check() here.

Branch tests of selected files only (mode list in .select.json) are counted apart from the full suite. Old records without it: full.

  test_duration.py show [--json]   median, p90, maximum, number for 1 and 7 days, and "branch selection": share and time of selected runs
  test_duration.py slowest         runs the full suite once with unittest and lists the 10 slowest test files (report only)
"""
import glob, json, math, os, re, subprocess, sys, tempfile, time
import paths

HERE = os.path.dirname(os.path.abspath(__file__))
RUN_SH = os.path.join(os.path.dirname(HERE), 'tests', 'run.sh')
DEFAULT_LIMIT, DEFAULT_RATIO, MIN_SAMPLES = 300, 0.67, 5
STARTUP_S = 5          # seconds that every run needs (start of Python, finding files), however few tests it has
REAL_S = 5             # shorter ones did not run here (GitHub, or a tree that had passed: 0-2 s); with them the limit would drop to 600 s
WRITTEN = ('OK\n', 'FAIL: ', 'ERROR: ', 'verified pre-merge')     # first line of such records (_write_ci_log, SAME_TREE); real runs print progress
NAME = re.compile(r'\.(?:test|verify)\.r\d+\.(\d+)\.log\.rc$')


def logs_dir():
    return os.path.join(paths.STATE, 'quest-runs', 'logs')


def _ran(p, dur):
    """This .rc is from a real run on this host. Seconds are not enough: a GitHub result counts from the start of the tick, so it can look long."""
    if not REAL_S <= dur <= 3600:
        return False
    try:
        with open(p[:-len('.rc')], encoding='utf-8', errors='replace') as f:
            return not f.readline(200).startswith(WRITTEN)
    except OSError:
        return True


def runs(logs=None):
    """[(start, seconds, files selected or None, all files or None)]; None = the whole suite (verify, mode all, no select.json)."""
    out, d = [], logs or logs_dir()
    for p in glob.glob(os.path.join(d, '*.test.*.log.rc')) + glob.glob(os.path.join(d, '*.verify.*.log.rc')):
        m = NAME.search(os.path.basename(p))
        try:
            dur = os.path.getmtime(p) - int(m.group(1)) if m else -1
        except OSError:
            continue
        if not _ran(p, dur):
            continue
        sel = total = None
        try:
            with open(p[:-len('.log.rc')] + '.select.json') as f:
                rec = json.load(f)
            if rec.get('mode') == 'list':
                sel, total = len(rec.get('selected') or []) or 1, rec.get('total')   # an empty list still runs a quick test
        except (OSError, ValueError, AttributeError, TypeError):
            pass
        out.append((int(m.group(1)), dur, sel, total))
    return sorted(out)


def samples(logs=None):
    """Whole suites only: [(start, seconds)]. Selected runs would pull the time down."""
    return [(t, x) for t, x, sel, _ in runs(logs) if sel is None]


def _q(xs, q):
    """Quantile with linear interpolation; xs is sorted."""
    i = (len(xs) - 1) * q
    lo = int(i)
    return xs[lo] + (xs[min(lo + 1, len(xs) - 1)] - xs[lo]) * (i - lo)


def stats(durs):
    xs = sorted(durs)
    if not xs:
        return {'n': 0, 'median': None, 'p90': None, 'max': None}
    return {'n': len(xs), 'median': round(_q(xs, 0.5), 1), 'p90': round(_q(xs, 0.9), 1), 'max': round(xs[-1], 1)}


def summary(logs=None, now=None):
    now = now or time.time()
    s = samples(logs)
    return {f'{d}d': stats([x for t, x in s if t >= now - d * 86400]) for d in (1, 7)}


def estimate(selected=None, total=None, logs=None, now=None):
    """Seconds expected: (7-day median of the suite - STARTUP_S) * selected/total + STARTUP_S. Share unknown: the median. No data: None."""
    now = now or time.time()
    med = stats([x for t, x in samples(logs) if t >= now - 7 * 86400])['median']
    if med is None or not selected or not total or selected >= total:
        return med
    return round(max(med - STARTUP_S, 0) * selected / total + STARTUP_S, 1)


def file_seconds(logs=None, now=None, days=30):
    """{entry of a selected list ('tests/test_a.py' or '…py::Class'): median seconds}, from the runs of lists: tests/run.sh runs the
    entries one after the other, so the n-th 'Ran … in X s' is the n-th entry's. A log without exactly one line per entry is skipped."""
    d, since, out = logs or logs_dir(), (now or time.time()) - days * 86400, {}
    for p in glob.glob(os.path.join(d, '*.test.r*.log.rc')):
        m = NAME.search(os.path.basename(p))
        if not m or int(m.group(1)) < since:
            continue
        try:
            with open(p[:-len('.log.rc')] + '.select.json') as f:
                rec = json.load(f)
            names = rec['selected'] if rec['mode'] == 'list' else None
            if names:
                with open(p[:-len('.rc')], errors='replace') as f:
                    took = re.findall(r'^Ran \d+ tests? in ([\d.]+)s$', f.read(), re.M)
                for name, s in zip(names, took) if len(names) == len(took) else ():
                    out.setdefault(name, []).append(float(s))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return {name: _q(sorted(xs), 0.5) for name, xs in out.items()}


def list_seconds(files, total=None, logs=None, now=None):
    """Seconds a selected list takes by the recorded times; a file never timed counts as an average one. Nothing to go by -> None."""
    known, per = file_seconds(logs, now), estimate(1, total, logs, now)
    got = [known.get(f, known.get(f.split('::')[0], per and per - STARTUP_S)) for f in files]
    return None if None in got else round(sum(got) + STARTUP_S, 1)


def branch(logs=None, now=None):
    """Selected runs of the last 7 days: number, median share, median seconds; and the seconds of the last whole suite."""
    now = now or time.time()
    rs = [r for r in runs(logs) if r[0] >= now - 7 * 86400]
    sel = [(x, s / t) for _, x, s, t in rs if s is not None and t]
    full = [x for _, x, s, _ in rs if s is None]
    return {'n': len(sel), 'share': round(_q(sorted(r for _, r in sel), 0.5), 3) if sel else None,
            'median': stats([x for x, _ in sel])['median'], 'last_full': round(full[-1], 1) if full else None}


def limit(run_sh=None):
    try:
        with open(run_sh or RUN_SH) as f:
            m = re.search(r'AVALON_TEST_TIMEOUT_S:-(\d+)|\btimeout\s+(\d+)\b', f.read())
        return int(m.group(1) or m.group(2)) if m else DEFAULT_LIMIT
    except OSError:
        return DEFAULT_LIMIT


ENV, CONTRACT_MIN, CONTRACT_MAX, AUTO_MIN, AUTO_X = 'AVALON_TEST_TIMEOUT_S', 60, 3600, 600, 3


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else None


def _card_project(qdir, qid, cache, default):
    """Project of a card, from its state file (quest-runs/[done|parked/]<id>.json), else the default one."""
    if qid not in cache:
        cache[qid] = default
        for sub in ('', 'done', 'parked'):
            try:
                with open(os.path.join(qdir, sub, f'{qid}.json')) as f:
                    cache[qid] = json.load(f).get('project') or default
                break
            except (OSError, ValueError, AttributeError):
                continue
    return cache[qid]


def step_durations(project, logs=None, now=None, days=7, default='core'):
    """Seconds of the test steps of this project in the last days (branch tests, not verify)."""
    d, now, cache, out = logs or logs_dir(), now or time.time(), {}, []
    for p in glob.glob(os.path.join(d, '*.test.r*.log.rc')):
        b = os.path.basename(p)
        m = NAME.search(b)
        try:
            dur = os.path.getmtime(p) - int(m.group(1))
        except (OSError, AttributeError):
            continue
        if int(m.group(1)) >= now - days * 86400 and _ran(p, dur) and \
                _card_project(os.path.dirname(os.path.abspath(d)), b.split('.test.r')[0], cache, default) == project:
            out.append(dur)
    return out


def auto_limit(project='core', logs=None, now=None, default='core'):
    """auto = max(600, 3 * the 7-day p90 of the project's test steps, up to a full minute). None without data."""
    p90 = stats(step_durations(project, logs, now, default=default))['p90']
    return None if p90 is None else max(AUTO_MIN, math.ceil(AUTO_X * p90 / 60) * 60)


def resolve(contract=None, project=None, logs=None, now=None, run_sh=None, name='core', default='core'):
    """(seconds, source): verify_timeout_s of the contract (60-3600), else test_timeout_s of project name (number or 'auto'), else the fallback."""
    c = _num((contract or {}).get('verify_timeout_s'))
    if c is not None and CONTRACT_MIN <= c <= CONTRACT_MAX:
        return int(c), 'contract'
    v = (project or {}).get('test_timeout_s')
    if _num(v) is not None:
        return int(v), 'project'
    if v == 'auto' and (a := auto_limit(name, logs, now, default)) is not None:
        return a, 'project auto'
    return limit(run_sh), 'fallback'


# ---------- For quest_runner: limit of a run, text for the board, watchdog, wrapper for old branches ----------
def safe_estimate(selected=None, total=None):
    """estimate(), or None after an error: a failed estimate must not stop the scheduler."""
    try:
        return estimate(selected, total)
    except Exception:
        return None


def runner_limit(st, proj, default='core', now=None):
    """At the start of test / verify: limit from contract, project or fallback. Kept in st['test_limit'], returned as text for the environment."""
    try:
        lim, src = resolve({'verify_timeout_s': st.get('contract_timeout_s')}, proj, now=now, name=st.get('project') or default, default=default)
    except Exception:
        lim, src = 900, 'fallback'
    st['test_limit'] = {'s': lim, 'from': src}
    return str(lim)


def limit_fields(st):
    """limit_s and limit_from for the log of a step; empty when no limit is noted."""
    lim = st.get('test_limit') or {}
    return {'limit_s': lim['s'], 'limit_from': lim.get('from')} if lim.get('s') else {}


def limit_text(st, sep=''):
    """Text for the board: the limit and where it comes from (contract, project, project auto, fallback)."""
    lim = st.get('test_limit') or {}
    return f'{sep}limit {lim["s"]} s ({lim["from"]})' if lim.get('s') else ''


def poll_s(st, default):
    """Watchdog of a test step = the limit of this run, also for old branches; default when none is noted."""
    return int((st.get('test_limit') or {}).get('s') or default)


# Old branches have fixed seconds in run.sh / _util.py. Run a changed temporary copy, where faulthandler fires 20 s before the limit
_SITE = ("import faulthandler, os\n_o, _v = faulthandler.dump_traceback_later, os.environ.get('AVALON_TEST_TIMEOUT_S', '')\n"
         "if _v.isdigit() and int(_v) > 0:\n"
         "    faulthandler.dump_traceback_later = lambda t, *a, **k: _o(max(int(_v) - 20, int(_v) // 2, 1), *a, **k)\n")


def harness(cmd, wt, make_dir):
    """cmd is tests/run.sh, but the version in wt does not read AVALON_TEST_TIMEOUT_S: use a temporary copy that does (folder from make_dir())."""
    import shlex
    try:
        with open(os.path.join(wt, 'tests', 'run.sh')) as f:
            body = f.read()
    except (OSError, TypeError):
        return cmd
    if not cmd.startswith('tests/run.sh') or ENV in body:
        return cmd
    d = make_dir()
    body = body.replace('cd "$(dirname "$0")"', f'cd {shlex.quote(os.path.join(wt, "tests"))}', 1)
    body = re.sub(r'\btimeout \d+ ', 'timeout "$AVALON_TEST_TIMEOUT_S" ', body)
    for name, text in (('run.sh', body), ('sitecustomize.py', _SITE)):
        with open(os.path.join(d, name), 'w') as f:
            f.write(text)
    return f'PYTHONPATH={shlex.quote(d)} bash {shlex.quote(os.path.join(d, "run.sh"))}' + cmd[len('tests/run.sh'):]


def warn_ratio(cfg=None):
    try:
        with open(cfg or os.path.join(HERE, 'scheduler.json')) as f:
            v = (json.load(f).get('test_duration') or {}).get('warn_ratio', DEFAULT_RATIO)
        return float(v) if 0 < float(v) <= 1 else DEFAULT_RATIO
    except (OSError, ValueError, TypeError, AttributeError):
        return DEFAULT_RATIO


def check(logs=None, run_sh=None, cfg=None, now=None):
    """(ok, detail): fails when the 7-day p90 is above limit * warn_ratio. Fewer than 5 runs: passes, and says so."""
    s, lim, r = summary(logs, now)['7d'], limit(run_sh), warn_ratio(cfg)
    if s['n'] < MIN_SAMPLES:
        return True, f'not enough data: {s["n"]} test runs in 7 days (need {MIN_SAMPLES}); limit {lim} s'
    msg = f'7-day median {s["median"]:.0f} s, p90 {s["p90"]:.0f} s, max {s["max"]:.0f} s, limit {lim} s, {s["n"]} runs'
    if s['p90'] > lim * r:
        return False, f'{msg}; p90 is above {r:.0%} of the limit. Root fix: speed up the slowest test files (test_duration.py slowest)'
    return True, msg


def _time_files():
    """Runs in tests/ in a child process with another HOME: run each test file once and print JSON [[file, seconds, all passed]]."""
    import unittest
    sys.path.insert(0, os.getcwd())
    res = []
    for suite in unittest.defaultTestLoader.discover('.', pattern='test_*.py'):
        ids = [t.id() for t in _flat(suite)]
        if not ids:
            continue
        t0 = time.time()
        with open(os.devnull, 'w') as dn:
            ok = unittest.TextTestRunner(stream=dn, verbosity=0).run(suite).wasSuccessful()
        res.append([ids[0].split('.')[0] + '.py', round(time.time() - t0, 2), ok])
    print('@@' + json.dumps(res))


def _flat(s):
    for t in s:
        yield from (_flat(t) if hasattr(t, '__iter__') else [t])


def slowest(n=10):
    tests = os.path.dirname(RUN_SH)
    with tempfile.TemporaryDirectory(prefix='avalon-slowest-') as home:
        env = dict(os.environ, HOME=home, AVALON_TESTS_RUNNING='1')
        r = subprocess.run([sys.executable, '-W', 'ignore::ResourceWarning', os.path.abspath(__file__), '_time-files'],
                           cwd=tests, env=env, capture_output=True, text=True, timeout=900)
    line = next((l for l in r.stdout.splitlines() if l.startswith('@@')), None)
    if not line:
        raise SystemExit(f'test run produced no timings: {(r.stderr.strip().splitlines() or ["no output"])[-1]}')
    rows = sorted(json.loads(line[2:]), key=lambda x: -x[1])
    return {'total_s': round(sum(x[1] for x in rows), 1), 'files': len(rows), 'slowest': rows[:n]}


def main(argv):
    cmd = argv[0] if argv else 'show'
    if cmd == '_time-files':
        return _time_files()
    if cmd == 'slowest':
        r = slowest()
        print(f'{r["files"]} test files, {r["total_s"]} s total; slowest {len(r["slowest"])}:')
        for name, sec, ok in r['slowest']:
            print(f'  {sec:7.1f} s  {name}' + ('' if ok else '  (has failures)'))
        return
    if cmd != 'show':
        raise SystemExit(__doc__)
    s, lim, b = summary(), limit(), branch()
    if '--json' in argv:
        print(json.dumps({**s, 'branch_selection': b, 'limit_s': lim, 'warn_ratio': warn_ratio()}, indent=1))
        return
    for k, v in s.items():
        print(f'{k}: {v["n"]} full-suite runs' + (f', median {v["median"]} s, p90 {v["p90"]} s, max {v["max"]} s' if v['n'] else ''))
    print(f'limit {lim} s, warn above {warn_ratio():.0%} of it')
    print('branch selection (7d): ' + (f'{b["n"]} runs, median share {b["share"]:.0%} of test files, median {b["median"]} s'
          if b['n'] else '0 runs') + f'; last full suite {b["last_full"] if b["last_full"] is not None else "n/a"} s')


if __name__ == '__main__':
    main(sys.argv[1:])
