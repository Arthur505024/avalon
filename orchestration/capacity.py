"""Sample host capacity and forecast disk growth from the last seven days."""
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import statistics
import subprocess
import tempfile
import time

import paths

STATE = Path(paths.STATE)
WORKTREES = Path(paths.WORKTREES)
HISTORY = STATE / 'capacity.jsonl'
DAY = 86400
GB = 10**9
MIB = 2**20
GIB = 1024 * MIB


def _directory_bytes(path, deadline, skip=(), uid=None):
    """Bytes of regular files under path; skip lists directories to leave out.

    uid counts only that owner's files and only descends into that owner's directories, so a shared /tmp
    with tens of thousands of other users' directories stays cheap."""
    total = 0
    pending = [path]
    skip = {os.path.realpath(entry) for entry in skip}
    while pending:
        if time.monotonic() >= deadline:
            return None
        current = pending.pop()
        if skip and os.path.realpath(current) in skip:
            continue
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if time.monotonic() >= deadline:
                        return None
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        if uid is None or info.st_uid == uid:
                            pending.append(entry.path)
                    elif stat.S_ISREG(info.st_mode) and (uid is None or info.st_uid == uid):
                        total += info.st_size
        except OSError:
            continue
    return total if time.monotonic() < deadline else None


def _journal_bytes(deadline):
    """Size of the journals this account can read (journalctl --disk-usage); None when out of time or unreadable."""
    left = deadline - time.monotonic()
    if left <= 0:
        return None
    try:
        out = subprocess.run(['journalctl', '--disk-usage', '-q'], capture_output=True, text=True, timeout=left).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    size = re.search(r'take up ([\d.]+)([BKMGT])\b', out)
    return int(float(size[1]) * 1024 ** 'BKMGT'.index(size[2])) if size else None


# (key, label, cleanable by hub without root); the directories do not overlap. The first three are cheap and
# always run first; the rest take turns going first (see _probe_order) so a slow one cannot starve the others.
SOURCES = (
    ('state', 'state', False),
    ('observability', 'observability data', True),
    ('journal', 'systemd journal', False),
    ('tmp', 'hub /tmp', True),
    ('claude', '~/.claude', False),
    ('local_share', '~/.local/share', False),
    ('cache', '~/.cache', True),
    ('worktrees', 'worktrees', True),
)
LABELS = {key: label for key, label, _ in SOURCES}
CLEANABLE = {key for key, _, clean in SOURCES if clean}


ALWAYS_FIRST = 3


def _probe_order(ts):
    """The cheap probes, then the slower ones rotated by the hour, so each gets the full budget now and then."""
    keys = [key for key, _, _ in SOURCES]
    head, rest = keys[:ALWAYS_FIRST], keys[ALWAYS_FIRST:]
    turn = int(ts // 3600) % len(rest)
    return head + rest[turn:] + rest[:turn]


def _source_bytes(deadline, ts=0):
    home = Path.home()
    observability = [STATE / 'observability', home / '.local/share/avalon/observability']
    probes = {
        'state': lambda: _directory_bytes(STATE, deadline, skip=observability),
        'observability': lambda: _sum(_directory_bytes(path, deadline) for path in observability),
        'journal': lambda: _journal_bytes(deadline),
        'tmp': lambda: _directory_bytes(Path(tempfile.gettempdir()), deadline, uid=os.getuid()),
        'claude': lambda: _directory_bytes(home / '.claude', deadline),
        'local_share': lambda: _directory_bytes(home / '.local/share', deadline, skip=observability),
        'cache': lambda: _directory_bytes(home / '.cache', deadline, skip=[WORKTREES]),
        'worktrees': lambda: _directory_bytes(WORKTREES, deadline),
    }
    # Each probe is skipped (None) once the shared deadline has passed; a skipped probe is not a failure.
    found = {key: probes[key]() if time.monotonic() < deadline else None for key in _probe_order(ts)}
    return {f'{key}_bytes': found[key] for key, _, _ in SOURCES}


def _sum(values):
    values = list(values)
    return None if any(value is None for value in values) else sum(values)


def _cpu_pressure(proc):
    """(avg60, avg300) of the line some in /proc/pressure/cpu; None when it cannot be read."""
    try:
        with open(f'{proc}/pressure/cpu', encoding='ascii') as pressure:
            some = next((line.split()[1:] for line in pressure if line.startswith('some ')), [])
        fields = dict(item.split('=', 1) for item in some if '=' in item)
        return tuple(float(fields[key]) if key in fields else None for key in ('avg60', 'avg300'))
    except (OSError, ValueError):
        return None, None


def sample(now=None, proc='/proc'):
    ts = time.time() if now is None else now
    disk = shutil.disk_usage('/')
    with open(f'{proc}/meminfo', encoding='ascii') as meminfo:
        available = next(line for line in meminfo if line.startswith('MemAvailable:'))
    cpu60, cpu300 = _cpu_pressure(proc)
    deadline = time.monotonic() + 2
    return {
        'ts': ts,
        'disk_used': disk.used,
        'disk_total': disk.total,
        'mem_avail': int(available.split()[1]) * 1024,
        **_source_bytes(deadline, ts),
        'cpu_some_avg60': cpu60,
        'cpu_some_avg300': cpu300,
    }


def _is_number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _read_rows(path):
    try:
        with path.open('rb') as history:
            rows = []
            for line in history:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(row, dict) and _is_number(row.get('ts')):
                    rows.append(row)
            return rows
    except FileNotFoundError:
        return []


def _write_rows(history, rows):
    for row in rows:
        history.write(json.dumps(row, separators=(',', ':')) + '\n')


def record(now=None, path=None, *, sample_row=None):
    """Record one sample if due and return the history used for forecasting."""
    now = time.time() if now is None else now
    path = Path(HISTORY if path is None else path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Lock the directory so replacing the history does not change the lock inode.
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        rows = _read_rows(path)
        latest = max((row['ts'] for row in rows if row['ts'] <= now), default=None)
        due = latest is None or now - latest >= 50 * 60
        if due:
            row = sample(now) if sample_row is None else dict(sample_row, ts=now)
            rows.append(row)
        if due and len(rows) > 4000:
            rows = [row for row in rows if row['ts'] >= now - 90 * DAY]
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent,
                                             delete_on_close=False) as compacted:
                _write_rows(compacted, rows)
                compacted.close()
                os.replace(compacted.name, path)
        elif due:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, 'a', encoding='utf-8') as history:
                os.fchmod(history.fileno(), 0o600)
                size = os.fstat(history.fileno()).st_size
                if size and os.pread(history.fileno(), 1, size - 1) != b'\n':
                    history.write('\n')
                _write_rows(history, [row])
        return rows
    finally:
        os.close(directory)


def _bytes_per_day(rows, key):
    points = [(row['ts'], row[key]) for row in rows if _is_number(row.get(key))]
    if len(points) < 2 or points[0][0] == points[-1][0]:
        return None
    origin = points[0][0]
    days = [(ts - origin) / DAY for ts, _ in points]
    return statistics.linear_regression(days, [value for _, value in points]).slope


def forecast(rows, now):
    rows = sorted((row for row in rows if now - 7 * DAY <= row['ts'] <= now),
                  key=lambda row: row['ts'])
    span_hours = (rows[-1]['ts'] - rows[0]['ts']) / 3600 if rows else 0
    latest_disk = next((row for row in reversed(rows)
                        if _is_number(row.get('disk_used'))
                        and _is_number(row.get('disk_total')) and row['disk_total'] > 0), None)
    thin = len(rows) < 12 or span_hours < 24 or latest_disk is None
    disk_pct = None
    days_to_full = None
    growth = _bytes_per_day(rows, 'disk_used')
    if latest_disk is not None:
        used, total = latest_disk['disk_used'], latest_disk['disk_total']
        disk_pct = 100 * used / total
        if not thin and growth is not None and growth > 0:
            days_to_full = max(0, total - used) / growth
    memory = [row['mem_avail'] for row in rows if _is_number(row.get('mem_avail'))]
    p10 = statistics.quantiles(memory, n=10, method='inclusive')[0] if len(memory) >= 2 else (
        memory[0] if memory else None)
    return {
        'span_hours': span_hours,
        'n': len(rows),
        'disk_pct': disk_pct,
        'bytes_per_day': growth,
        'days_to_full': days_to_full,
        'mem_p10_avail': p10,
        **{f'{key}_bytes_per_day': _bytes_per_day(rows, f'{key}_bytes') for key, _, _ in SOURCES},
        'thin': thin,
    }


OUTSIDE = 'outside hub (not visible without root)'
HUB_CLEANABLE = 'hub can clean it: '        # heal reads these three markers
HUB_OWNED = 'hub-owned, for the system to look at: '
NEEDS_ARTHUR = 'needs the owner: '
OWNER_MARKS = (NEEDS_ARTHUR, 'needs Arthur: ')      # the second: incidents opened before 2026-12-25 that are still open
ROOT_ONLY = {'journal'}


def owner_words(value):
    """Text from an incident opened before 2026-12-25, as it is said today; a dict value by value. The incident itself keeps its text."""
    if isinstance(value, dict):
        return {k: owner_words(v) for k, v in value.items()}
    return re.sub(r'\bArthur\b', 'the owner', value) if isinstance(value, str) else value


def _growth_detail(result):
    growth = result['bytes_per_day']
    named = {key: result.get(f'{key}_bytes_per_day') for key, _, _ in SOURCES}
    named = {key: rate for key, rate in named.items() if rate is not None}
    unmeasured = [LABELS[key] for key, _, _ in SOURCES if key not in named and key not in ROOT_ONLY]
    outside = growth - sum(named.values())
    top = sorted(named, key=named.get, reverse=True)[:2]
    shown = ', '.join(f'{LABELS[key]} {named[key] / GB:+.2f} GB/day' for key in top) or 'no hub source measured'
    # A hub source with no rate yet (its probe kept running out of time) may hold the remainder: not "outside hub".
    remainder = f"not attributed yet (not measured: {', '.join(unmeasured)})" if unmeasured else OUTSIDE
    detail = (f"disk full in ~{result['days_to_full']:.1f} days at {growth / GB:+.2f} GB/day "
              f"(now {result['disk_pct']:.0f}% used); fastest growing: {shown}; "
              f'{remainder} {outside / GB:+.2f} GB/day; ')
    fastest = top[0] if top and named[top[0]] >= outside else None
    if fastest is None and unmeasured:
        return detail + f'{HUB_OWNED}hub sources still being measured; the system finishes attribution first'
    if fastest in CLEANABLE:
        return detail + f'{HUB_CLEANABLE}{LABELS[fastest]} is hub-owned and cleanable without root'
    if fastest and fastest not in ROOT_ONLY:
        return detail + f'{HUB_OWNED}{LABELS[fastest]} is not a cache; no root needed'
    where = f'{LABELS[fastest]} needs root to trim' if fastest else 'most growth is outside hub'
    return detail + f'{NEEDS_ARTHUR}{where}'


def check(now=None, path=None, *, sample_row=None):
    now = time.time() if now is None else now
    result = forecast(record(now, path, sample_row=sample_row), now)
    if result['thin']:
        return True, f"collecting: {result['n']} samples over {result['span_hours']:.1f} h"

    days = result['days_to_full']
    growth = result['bytes_per_day']
    percent = result['disk_pct']
    if days is not None and days < 14:
        return False, _growth_detail(result)

    memory = result['mem_p10_avail']
    if memory is not None and memory < GIB:
        return False, f'memory: 10th percentile of available memory over 7 days is {memory / MIB:.0f} MiB'
    detail = f'disk {percent:.0f}% used'
    if days is not None:
        detail += f', {growth / GB:+.2f} GB/day, full in ~{days:.1f} days'
    elif growth is not None:
        detail += ', not growing'
    if memory is not None:
        detail += f'; memory p10 {memory / MIB:.0f} MiB'
    return True, detail


if __name__ == '__main__':
    print(json.dumps(forecast(_read_rows(HISTORY), time.time())))
