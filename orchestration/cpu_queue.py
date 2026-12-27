"""Ranked claim files for the CPU test slot: who waits for a slot, and who goes first.

One JSON file per waiting key in <slot_dir>/claims/ (step, rank, priority, since, pid, refreshed). Order: rank
(0 verify/deploy/post on main > 1 merge and its refresh > 2 final > 3 test after scope > 4 builder run.sh), then P0
first, then oldest 'since'. A claim waiting longer than scheduler.json cpu_starve_min counts as rank 0. Claims not
refreshed within STALE_S are ignored; so is a claim whose pid is gone, but only when checked from the host and written
from the host's pid namespace (a sandbox can't see host pids, and vice versa). Pure module."""
import json
import os
import re
import tempfile
import time

import test_select

RANKS = {'verify': 0, 'deploy': 0, 'post': 0, 'merge': 1, 'refresh': 1, 'final': 2, 'test': 3, 'build': 4}
LOWEST = max(RANKS.values())
RANK_ENV = 'AVALON_CPU_RANK'           # set by hub-web/deploy.sh around its tests/run.sh
STALE_S = 300                       # a claim not refreshed for 5 minutes is dead even if its pid was reused
STARVE_MIN = 30


def _dir(d=None):
    d = os.path.join(d or test_select.slot_dir(), 'claims')
    os.makedirs(d, exist_ok=True)
    return d


def _path(d, key):
    return os.path.join(d, re.sub(r'[^A-Za-z0-9_.-]', '_', str(key)) + '.json')


def starve_min(cfg=None):
    if cfg is None:
        try:
            with open(os.path.join(test_select.REPO, 'orchestration', 'scheduler.json')) as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = {}
    v = (cfg or {}).get('cpu_starve_min', STARVE_MIN)
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else STARVE_MIN


def _pidns():
    try:
        return os.readlink('/proc/self/ns/pid')
    except OSError:
        return None


def _read(p):
    try:
        with open(p) as f:
            c = json.load(f)
        return c if isinstance(c, dict) else None
    except (OSError, ValueError):
        return None


def claim(dir, key, rank, priority, pid, now=None):
    """Write or refresh key's claim; rank is 0-4 or a step name from RANKS. Keeps the first 'since'. Atomic.
    pid None = a short-lived writer (one scheduler tick): judged by its refresh time only."""
    d = _dir(dir)
    now = time.time() if now is None else now
    if rank == 'build' and os.environ.get(RANK_ENV) in ('deploy',):    # deploy.sh's run.sh: the deploy rank, not a builder's
        rank = os.environ[RANK_ENV]
    step = rank if isinstance(rank, str) else None
    rank = RANKS.get(rank, LOWEST) if isinstance(rank, str) else int(rank)
    p = _path(d, key)
    old = _read(p) or {}
    c = {'key': str(key), 'step': step or old.get('step'), 'rank': rank, 'priority': priority,
         'since': old.get('since', now), 'pid': None if pid is None else int(pid),
         'pidns': None if pid is None else _pidns(), 'refreshed': now}
    fd, tmp = tempfile.mkstemp(dir=d, prefix='.tmp-')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(c, f)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return c


def drop(key, dir=None):
    try:
        os.unlink(_path(_dir(dir), key))
    except FileNotFoundError:
        pass


def _alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False
    return True


def _order(c, now, starve_s):
    rank = 0 if now - c['since'] >= starve_s else c['rank']
    p0 = str(c.get('priority')).upper() in ('P0', '0')
    return (rank, 0 if p0 else 1, c['since'], c['key'])


def live_claims(dir=None, now=None, cfg=None):
    """Live claims in line order (first = next to go)."""
    d = _dir(dir)
    now = time.time() if now is None else now
    ns = None if os.environ.get('AVALON_SANDBOX') else _pidns()     # inside a sandbox: trust refresh time only
    out = []
    for n in os.listdir(d):
        if not n.endswith('.json') or n.startswith('.'):
            continue
        c = _read(os.path.join(d, n))
        try:
            c['since'], c['rank'] = float(c['since']), int(c['rank'])
            check = ns is not None and c.get('pidns') == ns       # other namespace: its pid means nothing here
            if now - float(c['refreshed']) <= STALE_S and (not check or _alive(c['pid'])):
                out.append(c)
        except (KeyError, TypeError, ValueError):
            pass
    starve_s = starve_min(cfg) * 60
    return sorted(out, key=lambda c: _order(c, now, starve_s))


def position(key, dir=None, now=None, cfg=None):
    """1-based place in line, or None without a live claim."""
    for i, c in enumerate(live_claims(dir, now, cfg), 1):
        if c['key'] == str(key):
            return i
    return None


def may_take(key, dir=None, now=None, cfg=None):
    """True only if no live claim ranks above key's (without a live claim of its own: only if nobody waits)."""
    pos = position(key, dir, now, cfg)
    return pos == 1 if pos is not None else not live_claims(dir, now, cfg)


_TOUCHED = set()                    # cards whose step asked for the slot during this tick


def priority(key, backlog=None):
    """The card's Backlog priority (read like quest_runner reads the card); unknown -> 'P2'."""
    import nightly
    by = {t.get('id'): t for t in (nightly.rjson(backlog or nightly.BACKLOG) or {}).get('tasks', []) if isinstance(t, dict)}
    return (by.get(key) or {}).get('priority') or 'P2'


def _nth(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def step_take(st, name, n, now, take_free, backlog=None, dir=None):
    """A scheduler step waiting for the slot -> (fd, ('', '')) or (None, ('; 2nd in line', '; held by wt-…')). Its claim (keyed by the card,
    rank of the step) is refreshed every tick without a pid: each tick is a short-lived process. Takes a free slot only
    when first in line; the test_loops step marker stays so builders keep waiting behind scheduler steps."""
    import test_loops
    key = str(st['id'])
    _TOUCHED.add(key)
    claim(dir, key, RANKS.get(name.split('-')[0], LOWEST), priority(key, backlog), None, now)
    fd = take_free(n) if may_take(key, dir, now) else None
    if fd is not None:
        drop(key, dir)
        test_loops.unqueue(st)
        return fd, ('', '')
    test_loops._enqueue(st, st.get('cpu_wait') or now or time.time())
    pos = position(key, dir, now)
    who = test_loops.holders()
    return None, (f'; {_nth(pos)} in line' if pos and pos > 1 else '', f'; held by {who}' if who else '')


def settle(key, dir=None):
    """End of a card's turn in the tick: drop its claim and slot-queue marker unless its step waited for the slot this tick."""
    key = str(key)
    if key not in _TOUCHED:
        import test_loops
        drop(key, dir)
        test_loops.unqueue({'id': key})
    _TOUCHED.discard(key)
