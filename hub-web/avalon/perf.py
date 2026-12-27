"""Measures how fast the site is, so that the self-improvement can find slow parts by itself.

Cheap: each request adds only (time, milliseconds) in memory; at most once a minute, the last 24 hours go to perf.json in the state folder.
Only the path is kept (no query; long parts and ids become *), never the body, headers or identity.
Internal parts too: '@build_state' (computing the home page state) and '@housekeeper' (one round of the background work).

perf.json: {"ts": time written, "window_h": 24, "routes": {path: {"count", "p50", "p95", "max"}}} (milliseconds)
orchestration/improve.py reads it for hints about speed.
"""
import json
import os
import re
import threading
import time
from collections import deque

from avalon.config import STATE_DIR  # state folder (set in orchestration/paths.py)

PERF_FILE = f'{STATE_DIR}/perf.json'
WINDOW = 24 * 3600
FLUSH_EVERY = 60
MAX_KEYS = 80              # limit on different paths, so that random addresses cannot fill the memory
MAX_SAMPLES = 5000         # samples kept per path
SKIP = ('/screen/ws',)     # long connections: their time is how long they stay open, not how long the work takes

_lock = threading.Lock()
_samples = {}
_last_flush = {'t': 0.0}


def route_key(path):
    """/api/doc?id=x → /api/doc; /uploads/3fa9c0.png → /uploads/*; only the first three parts of a longer path."""
    p = (path or '').split('?', 1)[0] or '/'
    segs = [s for s in p.split('/') if s][:3]
    segs = ['*' if len(s) > 24 or re.search(r'[0-9a-f]{6,}|\.', s) else s for s in segs]
    return '/' + '/'.join(segs)


def record(key, ms, now=None, path=None):
    """Add one sample. key is route_key() or '@name'. path=None writes to PERF_FILE (tests pass a temporary path)."""
    if not key or any(key.startswith(s) for s in SKIP):
        return
    now = now or time.time()
    with _lock:
        q = _samples.get(key)
        if q is None:
            if len(_samples) >= MAX_KEYS:
                return
            q = _samples[key] = deque(maxlen=MAX_SAMPLES)
        q.append((now, float(ms)))
        due = now - _last_flush['t'] >= FLUSH_EVERY
        if due:
            _last_flush['t'] = now
    if due:
        flush(now, path)


def _pct(vals, p):
    if not vals:
        return None
    vals = sorted(vals)
    return round(vals[min(len(vals) - 1, int(round(p / 100 * (len(vals) - 1))))], 1)


def summary(now=None):
    now = now or time.time()
    out = {}
    with _lock:
        for k, q in _samples.items():
            while q and q[0][0] < now - WINDOW:
                q.popleft()
            v = [ms for _, ms in q]
            if v:
                out[k] = {'count': len(v), 'p50': _pct(v, 50), 'p95': _pct(v, 95), 'max': round(max(v), 1)}
    return out


def flush(now=None, path=None):
    now = now or time.time()
    path = path or PERF_FILE
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = f'{path}.{os.getpid()}.tmp'
        with open(tmp, 'w') as f:
            json.dump({'ts': int(now), 'window_h': WINDOW // 3600, 'routes': summary(now)}, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        pass


class timed:
    """with perf.timed('@build_state'): ...  measures how long a piece of code takes."""

    def __init__(self, key):
        self.key = key

    def __enter__(self):
        self.t0 = time.monotonic()
        return self

    def __exit__(self, *exc):
        record(self.key, (time.monotonic() - self.t0) * 1000)
        return False
