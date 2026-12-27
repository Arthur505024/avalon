"""Measuring: reads afterwards what the engine has written. No model calls, no network.

A module in orchestration/measure/ with these three names is run by run(now); a new collector is a new file:
  name    text
  every   how often (seconds, or a timedelta)
  collect collect(now) -> number of rows (int or list/tuple); an exception is noted and does not stop the others
One run at a time; after 60 seconds no further collector starts. Each collector adds one line per run to
<STATE>/measure/heartbeat.jsonl (kept for 35 days).
"""
import fcntl, importlib.util, json, os, tempfile, time
from datetime import datetime, timedelta, timezone

import paths

HEARTBEAT = 'heartbeat.jsonl'
KEEP = timedelta(days=35)
BUDGET_S = 60
_DIR = os.path.dirname(os.path.abspath(__file__))


def _folder(folder):
    return folder or _DIR


def _span(every):
    if isinstance(every, timedelta):
        return every
    if isinstance(every, bool) or not isinstance(every, (int, float)):
        return None
    return timedelta(seconds=every)


class _Broken:
    def __init__(self, name, exc):
        self.name, self.every, self._exc = name, None, exc

    def collect(self, now):
        raise self._exc


def discover(folder=None):
    """Modules in this folder with name, every and collect; one that does not load counts too, under its file name."""
    folder, out = _folder(folder), []
    try:
        names = sorted(os.listdir(folder))
    except FileNotFoundError:
        return []
    for fn in names:
        if not fn.endswith('.py') or fn.startswith('_'):
            continue
        path = os.path.join(folder, fn)
        if not os.path.isfile(path):
            continue
        spec = importlib.util.spec_from_file_location(f'avalon_measure_{fn[:-3]}', path)
        if spec is None or spec.loader is None:
            continue
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except Exception as e:
            out.append(_Broken(fn[:-3], e))
            continue
        name, every, fnc = getattr(mod, 'name', None), getattr(mod, 'every', None), getattr(mod, 'collect', None)
        if isinstance(name, str) and name and _span(every) is not None and callable(fnc):
            out.append(mod)
    return out


def _count(value):
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, (list, tuple)):
        return len(value)
    return 0


def _iso(t):
    return t.isoformat(timespec='seconds')


def _call(mod, now, clock, t0):
    ok, rows, err = True, 0, None
    try:
        rows = _count(mod.collect(now))
    except Exception as e:
        ok, err = False, type(e).__name__
    return {'ts': _iso(now), 'collector': mod.name, 'ok': ok, 'rows': rows,
            'seconds': round(clock() - t0, 3), 'error_class': err}


def _load(path):
    try:
        with open(path, encoding='utf-8') as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return [], []
    rows = []
    for line in lines:
        try:
            rows.append(json.loads(line))
        except ValueError:
            rows.append(None)
    return lines, rows


def _stamp(row):
    try:
        t = datetime.fromisoformat(row['ts'])
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def _atomic(path, rows):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.heartbeat.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(''.join(json.dumps(r, ensure_ascii=False) + '\n' for r in rows))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _save(sd, new, now):
    path = os.path.join(sd, HEARTBEAT)
    lines, parsed = _load(path)
    cutoff, kept = now - KEEP, []
    for row in parsed:
        t = _stamp(row) if row else None
        if t is not None and t >= cutoff:
            kept.append(row)
    if not new and len(kept) == len(lines):
        return
    _atomic(path, kept + new)


def run(now=None, state_dir=None, folder=None, clock=None, budget_s=BUDGET_S):
    """One run. Returns [] at once if another one is going on, else the heartbeats it has written."""
    now = now or datetime.now().astimezone()
    clock = clock or time.monotonic
    sd = os.path.join(state_dir or paths.STATE, 'measure')
    os.makedirs(sd, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(sd, '.lock'), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return []
    try:
        start, rows = clock(), []
        for mod in discover(folder):
            t0 = clock()
            if t0 - start >= budget_s:
                break
            rows.append(_call(mod, now, clock, t0))
        _save(sd, rows, now)
        return rows
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _every(name, folder):
    for mod in discover(folder):
        if getattr(mod, 'name', None) == name:
            got = _span(getattr(mod, 'every', None))
            if got is not None:
                return got
    return None


def _aware(t):
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def gaps(collector, since, now=None, state_dir=None, folder=None):
    """Gaps after since without a successful run that are longer than three times the interval of this collector: [{start, end}]."""
    now, since = _aware(now or datetime.now().astimezone()), _aware(since)
    every = _every(collector, _folder(folder))
    if every is None or now <= since:
        return []
    path = os.path.join(state_dir or paths.STATE, 'measure', HEARTBEAT)
    goods = []
    for row in _load(path)[1]:
        if not row or row.get('collector') != collector or not row.get('ok'):
            continue
        t = _stamp(row)
        if t is not None:
            goods.append(t)
    marks = [since, *sorted(t for t in goods if since < t <= now)]
    if marks[-1] != now:
        marks.append(now)
    return [{'start': _iso(a), 'end': _iso(b)} for a, b in zip(marks, marks[1:]) if b - a > every * 3]
