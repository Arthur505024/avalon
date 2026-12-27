#!/usr/bin/env python3
"""Tests that fail one day: run the whole suite with the clock 1, 7 and 31 days ahead, and open a P1 card for each test that passes today but not
then. See docs/clock-shift.md. avalon-clock-shift.timer runs it every night (python3 orchestration/clock_shift.py run)."""
import hashlib, json, os, re, subprocess, sys, tempfile, time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nightly, paths, quest_runner as qr, requests as reqs, scheduler  # noqa: E402

SHIFT_DAYS = (1, 7, 31)
WAIT_SLOT, POLL = 30 * 60, 30                   # no test slot for 30 minutes: skip this night
ENV = 'CLOCKSHIFT_SECONDS'                       # not AVALON_...: tests/_util.py removes those, and the clock would be right again
CLOSED = ('done', 'cancelled', 'canceled', 'dropped', 'rejected')
TAG = '[clock-shift]'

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


def run_suite(cmd, cwd, seconds, timeout=1800):
    p = subprocess.run(cmd, cwd=cwd, env=shim_env(seconds), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       text=True, timeout=timeout)
    return p.returncode, failures(p.stdout)


def bombs(cmd, cwd, shifts=SHIFT_DAYS):
    """First with the real clock, then shifted. What fails today is not counted: main is broken then. -> {id: {shift_days, text}}"""
    _, real = run_suite(cmd, cwd, 0)
    found = {}
    for days in shifts:
        _, bad = run_suite(cmd, cwd, days * 86400)
        for tid, text in bad.items():
            if tid not in real and tid not in found:
                found[tid] = {'shift_days': days, 'text': text}
    return real, found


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
    """Take one of the scheduler's test slots (same lock files as cards); None when none was free for wait seconds."""
    end = time.monotonic() + wait
    while True:
        fd = qr.cpu_take(limit)
        if fd is not None or time.monotonic() >= end:
            return fd
        sleep(poll)


def _report(result, now):
    os.makedirs(paths.STATE, exist_ok=True)
    p = os.path.join(paths.STATE, 'clock-shift.json')
    with open(p + '.tmp', 'w') as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    os.replace(p + '.tmp', p)
    n = len(result.get('bombs') or {})
    why = result['status'] if result['status'] != 'ok' else f'{n} time-bomb test(s), {len(result["opened"])} card(s) opened'
    scheduler._append(os.path.join(paths.STATE, 'scheduler-actions.jsonl'),
                      {'ts': time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(now)), 'id': 'clock-shift',
                       'action': 'clock-shift', 'step': 'nightly', 'reason': why})


def run(cmd=None, cwd=None, limit=None, wait=WAIT_SLOT, backlog=None, state_dir=None, sleep=time.sleep):
    cwd = cwd or paths.CORE
    cmd = cmd or ['tests/run.sh']
    now = time.time()
    limit = limit or qr.cpu_limit(scheduler.load_config())
    slot = take_slot(limit, wait, sleep=sleep)
    result = {'at': int(now), 'shifts': list(SHIFT_DAYS), 'bombs': {}, 'opened': [], 'real_failures': 0}
    if slot is None:
        result['status'] = f'skipped: CPU slot busy for {wait // 60} min'
    else:
        try:
            real, found = bombs(cmd, cwd)
            result.update(status='ok', real_failures=len(real), bombs={k: v['shift_days'] for k, v in found.items()},
                          opened=[b for t, b, new in open_cards(found, cwd, backlog, state_dir, now) if new])
        except (OSError, ValueError, subprocess.SubprocessError) as e:   # timeout or no card opened: note it, try tomorrow
            result['status'] = f'error: {type(e).__name__}: {e}'[:300]
        finally:
            os.close(slot)
    _report(result, now)
    return result


if __name__ == '__main__':
    if sys.argv[1:] != ['run']:
        sys.exit('usage: clock_shift.py run')
    print(json.dumps(run(), ensure_ascii=False))
