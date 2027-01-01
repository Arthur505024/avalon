#!/usr/bin/env python3
"""Tests that fail one day: run the whole suite with the clock 1, 7 and 31 days ahead, and open a P1 card for each test that passes today but not
then. See docs/clock-shift.md. avalon-clock-shift.timer runs it every night (python3 orchestration/clock_shift.py run)."""
import hashlib, json, os, re, subprocess, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cpu_queue, nightly, paths, quest_runner as qr, requests as reqs, scheduler  # noqa: E402

SHIFT_DAYS = (1, 7, 31)
WAIT_SLOT, POLL = 30 * 60, 30                   # no test slot for 30 minutes before a run: skip the runs that are left
RUN_S = 30 * 60                                  # time limit of one run
START_S = 9000 - 300 - RUN_S                     # no run starts later than this: the service is stopped after 9000 s (TimeoutStartSec)
ENV = 'CLOCKSHIFT_SECONDS'                       # not AVALON_...: tests/_util.py removes those, and the clock would be right again
CLOSED = ('done', 'cancelled', 'canceled', 'dropped', 'rejected')
TAG = '[clock-shift]'
SUITE, PARTS = 'tests/run.sh', ('tests', 'orchestration/tests')   # the suite runs these folders one after the other (see run.sh)
REAL_NAMES = 50                                  # so many names of tests that fail today go into the report (real_failures has the count)

# Becomes sitecustomize.py in a temporary folder on PYTHONPATH: every Python process, also those started by tests, moves its clock at the start
SHIM = r'''
import datetime as _dt, os as _os, time as _t
_S = float(_os.environ.get('%s') or 0)
if _S:
    _rt, _rtn, _lt, _gt = _t.time, _t.time_ns, _t.localtime, _t.gmtime
    _t.time = lambda: _rt() + _S
    _t.time_ns = lambda: _rtn() + int(_S * 1e9)
    _t.localtime = lambda s=None: _lt(_t.time() if s is None else s)
    _t.gmtime = lambda s=None: _gt(_t.time() if s is None else s)
    _RD, _RDT = _dt.date, _dt.datetime

    class _Meta(type):                           # 原生 C 物件(例 dt.date()、json 解出的)isinstance 照樣成立
        def __instancecheck__(c, o):
            return isinstance(o, c._real)

        def __subclasscheck__(c, s):
            return issubclass(s, c._real)

    class date(_RD, metaclass=_Meta):
        _real = _RD

        @classmethod
        def today(cls):
            return cls.fromtimestamp(_t.time())

    class datetime(_RDT, metaclass=_Meta):
        _real = _RDT

        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(_t.time(), tz)

        @classmethod
        def utcnow(cls):
            return cls.fromtimestamp(_t.time(), _dt.timezone.utc).replace(tzinfo=None)

        @classmethod
        def today(cls):
            return cls.fromtimestamp(_t.time())

    for _c in (date, datetime):
        _c.__module__ = 'datetime'
    date.__qualname__, datetime.__qualname__ = 'date', 'datetime'
    _dt.date, _dt.datetime = date, datetime
''' % ENV


def shim_env(seconds, base=None, shim_dir=None):
    """Environment with the shim. seconds=0 installs it too, so that the run with the real clock has the same environment."""
    d = shim_dir or tempfile.mkdtemp(prefix='clockshift-')
    with open(os.path.join(d, 'sitecustomize.py'), 'w') as f:
        f.write(SHIM)
    env = dict(base if base is not None else os.environ)
    env['PYTHONPATH'] = os.pathsep.join([d] + [p for p in (env.get('PYTHONPATH') or '').split(os.pathsep) if p])
    env[ENV], env['AVALON_TEST_SLOT'] = str(int(seconds)), 'held'   # this job already holds the CPU test slot (run.sh must not wait for it)
    return env


def real_time():
    """The real time, also inside a shifted process (when the nightly run tests this module)."""
    return time.time() - float(os.environ.get(ENV) or 0)


RAN = re.compile(r'^Ran [1-9]\d* tests? in ', re.M)
WATCHDOG = re.compile(r'^Timeout \(\d+:\d\d:\d\d.*', re.M)      # tests/_util.py stopped a batch: exit code 1, like a failed test
HEAD = re.compile(r'^(FAIL|ERROR): (\S+) \(([\w.]+)\)', re.M)


def failures(out):
    """unittest output -> {test id: text of the failure}. id = module.class.method (before Python 3.11 the method has to be added)."""
    res, blocks = {}, re.split(r'^={50,}\n', out, flags=re.M)
    for b in blocks:
        m = HEAD.match(b)
        if m:
            tid = m.group(3) if m.group(3).endswith('.' + m.group(2)) else f'{m.group(3)}.{m.group(2)}'
            res.setdefault(tid, b.split('\n----------------------------------------------------------------------\nRan ')[0].strip())
    return res


def _no_result(why, out, bad):
    """The error of a run that has no complete result: the last line of its output, and in .bad the failures seen before it ended."""
    lines, cut = out.strip().splitlines() or ['no output'], WATCHDOG.search(out)
    last = lines[-1].strip()
    head = cut.group().strip()[:40] if cut else ''       # the last line after a watchdog is only a place in the code: name the timeout too
    e = ValueError(f'no {"complete " * bool(bad)}test result ({why}): {last[:180]}' + f' [{head}]' * bool(head and head != last))
    e.bad = bad
    return e


def run_suite(cmd, cwd, seconds, timeout=RUN_S):
    """-> (exit code, failures). A run without a complete result raises ValueError (see _no_result)."""
    with tempfile.TemporaryDirectory(prefix='clockshift-', ignore_cleanup_errors=True) as d:
        try:
            p = subprocess.run(cmd, cwd=cwd, env=shim_env(seconds, shim_dir=d), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            out = e.output or ''
            out = out.decode(errors='replace') if isinstance(out, bytes) else out    # bytes, also with text=True
            raise _no_result(f'stopped after {timeout} s', out, failures(out)) from None
    bad = failures(p.stdout)
    # run.sh ends with the code of the last batch that failed: a batch that was killed before it shows only as a missing 'Ran' line.
    parts = sum(os.path.isdir(os.path.join(cwd, d)) for d in PARTS) if cmd[0] == SUITE else 1
    # It did not start, or a batch broke off (also after failures in an earlier batch): the tests that did not run have not passed.
    # A finished run ends with 0, or with 1 and at least one failure.
    if WATCHDOG.search(p.stdout) or p.returncode not in (0, 1) or (p.returncode and not bad) or len(RAN.findall(p.stdout)) < max(parts, 1):
        raise _no_result(f'exit {p.returncode}', p.stdout, bad)
    return p.returncode, bad


def bombs(cmd, cwd, shifts=SHIFT_DAYS, slot=None, errors=None):
    """First with the real clock, then shifted. What fails today is not counted: main is broken then. slot() takes a test slot for one run
    (fd, or None: this run and the later ones are skipped). A run without a result raises; with a list `errors` its text goes there instead
    and the search stops with what was found so far; tests that failed today before the run broke off are still named.
    -> (failures today, {id: {shift_days, text}}, days of the runs without a result)"""
    real, found, plan = {}, {}, (0, *shifts)
    for i, days in enumerate(plan):
        fd = slot() if slot else None
        if slot and fd is None:
            return real, found, list(plan[i:])
        try:
            _, bad = run_suite(cmd, cwd, days * 86400)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            if errors is None:
                raise
            real = real if days else getattr(e, 'bad', {})
            errors.append(f'{f"+{days}d" if days else "today"}: {type(e).__name__}: {e}'[:300])
            return real, found, list(plan[i:])
        finally:
            fd is None or os.close(fd)           # waiting cards go before the next run
        real = real if days else bad
        for tid, text in bad.items():
            if tid not in real and tid not in found:
                found[tid] = {'shift_days': days, 'text': text}
    return real, found, []


def _test_file(tid, root):
    mod = tid.split('.')[0]
    for d in ('tests', 'orchestration/tests'):
        if os.path.isfile(os.path.join(root, d, mod + '.py')):
            return f'{d}/{mod}.py'
    return None


def scope(tid, text, root):
    """allowed_paths: the test file, and the last module of the repository in the traceback that is no test."""
    test = _test_file(tid, root)
    root = os.path.realpath(root) + os.sep
    mods = [os.path.relpath(p, root) for p in re.findall(r'File "([^"]+)"', text) if os.path.realpath(p).startswith(root)]
    mods = [m for m in mods if m != test and not m.startswith('tests/')]
    return [p for p in dict.fromkeys([test, mods[-1] if mods else None]) if p]


def _open_card(mod, backlog):
    tasks = (nightly.rjson(backlog, {}) or {}).get('tasks') or []
    return next((t.get('id') for t in tasks if isinstance(t, dict) and t.get('status') not in CLOSED
                 and ((t.get('title') or '') + ' ').startswith((f'{TAG} {mod} ', f'{TAG} {mod}.'))), None)


def _listed(tid, note):
    """The card lists this exact test id (a '- id' line), not just a longer id that starts with it."""
    return re.search(r'(?m)^- ' + re.escape(tid) + r'(?=[: ]|$)', note or '') is not None


COUNT = re.compile(r' fails at \+(\d+)d \((\d+) test\(s\)\)')


def _append(backlog, bid, mod, items, root=None, day=None):
    """Add the tests an open module card does not list yet: the note lists them, allowed_paths gains their source
    modules, the title's shift and test count follow. Returns how many were added."""
    with reqs._lock(Path(f'{backlog}.lock'), mode=0o640):
        data = reqs._read(Path(backlog), {'tasks': []})
        t = next((x for x in data['tasks'] if x.get('id') == bid), None)
        add = [(tid, f) for tid, f in items if t and not _listed(tid, t.get('note'))]
        if add:
            t['note'] = (t.get('note') or '') + '\n\nAlso failing (' + (day or time.strftime('%Y-%m-%d')) + '):\n' + '\n'.join(
                f'- {tid} (+{f["shift_days"]}d)' for tid, f in add)
            c = t.get('contract')
            if root and isinstance(c, dict) and isinstance(c.get('allowed_paths'), list):
                c['allowed_paths'] = list(dict.fromkeys(c['allowed_paths'] + [p for tid, f in add for p in scope(tid, f['text'], root)]))
            m = COUNT.search(t.get('title') or '')
            if m:
                shift = min([int(m.group(1))] + [f['shift_days'] for _, f in add])
                t['title'] = t['title'][:m.start()] + f' fails at +{shift}d ({int(m.group(2)) + len(add)} test(s))' + t['title'][m.end():]
            reqs._write(Path(backlog), data, 0o640)
    return len(add)


def open_cards(found, root, backlog=None, state_dir=None, now=None):
    """One P1 card per test module per run, listing every failing test and the shift that broke it; a module that already has an
    open card gets the new tests appended instead. -> [(module, backlog_id, opened?)]"""
    backlog, out = backlog or nightly.BACKLOG, []
    day = time.strftime('%Y%m%d', time.localtime(now or time.time()))
    mods = {}
    for tid, f in sorted(found.items()):
        mods.setdefault(tid.split('.')[0], []).append((tid, f))
    for mod, items in mods.items():
        have = _open_card(mod, backlog)
        if have:
            _append(backlog, have, mod, items, root, time.strftime('%Y-%m-%d', time.localtime(now or time.time())))
            out.append((mod, have, False))
            continue
        shift = min(f['shift_days'] for _, f in items)
        lists = '\n'.join(f'- {tid}: fails with the clock moved +{f["shift_days"]} day(s)' for tid, f in items)
        first, lines = items[0], items[0][1]['text'].splitlines()
        note = (f'Time-bomb tests in {mod}: pass at the real clock, fail with the process clock moved forward '
                f'(nightly clock-shift job, docs/clock-shift.md). Pin the clock in the test (patch time.time / datetime) '
                f'instead of relying on today\'s date.\n\n{lists}\n\nFirst failure ({first[0]}):\n' + '\n'.join(lines[:40]))
        rid = f'clockshift-{hashlib.sha256(mod.encode()).hexdigest()[:12]}-{day}'
        allowed = list(dict.fromkeys(p for tid, f in items for p in scope(tid, f['text'], root))) or ['tests']
        rec = reqs.submit(rid, f'{TAG} {mod} fails at +{shift}d ({len(items)} test(s))', note, 'clock-shift', region='hub',
                          backlog_path=backlog, state_dir=state_dir, priority='P1', verify='tests/run.sh', allowed_paths=allowed,
                          done_when=f'Every test listed in the card passes with the clock at real time and moved +1, +7 and +31 days; tests/run.sh passes')
        out.append((mod, rec['backlog_id'], True))
    return out


def take_slot(limit, wait=WAIT_SLOT, poll=POLL, sleep=time.sleep):
    """Take one of the scheduler's test slots (same lock files as cards) when nobody else waits for one; None after wait seconds without."""
    end = time.monotonic() + wait
    while True:
        fd = qr.cpu_take(limit) if cpu_queue.may_take('clock-shift') and (wait <= 0 or time.monotonic() < end) else None   # wait 0: one try
        if fd is not None or time.monotonic() >= end:
            fd is None and qr.test_loops.drop()  # out of the queue
            return fd
        sleep(poll)


def _report(result, now):
    os.makedirs(paths.STATE, exist_ok=True)
    p = os.path.join(paths.STATE, 'clock-shift.json')
    with open(p + '.tmp', 'w') as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    os.replace(p + '.tmp', p)
    n = len(result.get('bombs') or {})
    why = f'{n} time-bomb test(s), {len(result["opened"])} card(s) opened'
    why = why if result['status'] == 'ok' else result['status'] + f'; {why}' * bool(n)
    scheduler._append(os.path.join(paths.STATE, 'scheduler-actions.jsonl'),
                      {'ts': time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(now)), 'id': 'clock-shift',
                       'action': 'clock-shift', 'step': 'nightly', 'reason': why})


def run(cmd=None, cwd=None, limit=None, wait=WAIT_SLOT, backlog=None, state_dir=None, sleep=time.sleep):
    cwd = cwd or paths.CORE
    cmd = cmd or [SUITE]
    now = time.time()
    limit = limit or qr.cpu_limit(scheduler.load_config())
    last = time.monotonic() + START_S
    slot = lambda: take_slot(limit, min(wait, last - time.monotonic()), sleep=sleep) if time.monotonic() < last else None  # noqa: E731
    result = {'at': int(now), 'shifts': [], 'skipped': [], 'bombs': {}, 'opened': [], 'real_failures': 0, 'real': []}
    st = {'id': 'clock-shift', 'repo': cwd}
    try:
        copy, err = qr.main_copy(st, 'HEAD')     # one commit for all runs of the night: main can move in between
        if err:
            raise OSError(err)
        errors = []
        real, found, skipped = bombs(cmd, copy, slot=slot, errors=errors)
        names = ', '.join(f'+{d}d' if d else 'today' for d in skipped)
        status = f'error: {errors[0]}' if errors else f'skipped: {names} (no test slot in time)' if skipped else 'ok'
        result.update(status=status, skipped=skipped, real=sorted(real)[:REAL_NAMES],
                      shifts=[d for d in SHIFT_DAYS if d not in skipped], real_failures=len(real),
                      bombs={k: v['shift_days'] for k, v in found.items()})
        result['opened'] = [b for t, b, new in open_cards(found, copy, backlog, state_dir, now) if new]
    except (OSError, ValueError, subprocess.SubprocessError) as e:   # timeout or no card opened: note it, try tomorrow
        result['status'] = f'error: {type(e).__name__}: {e}'[:300]
    finally:
        qr.drop_main_copy(st)
    _report(result, now)
    return result


if __name__ == '__main__':
    if sys.argv[1:] != ['run']:
        sys.exit('usage: clock_shift.py run')
    print(json.dumps(run(), ensure_ascii=False))
