#!/usr/bin/env python3
"""Record of what happens to cards: compares backlog/tasks.json with the last snapshot at regular times and logs every change.

No writer of tasks.json has to know about it. sync compares status, priority and grade of each card and adds
a line per change to quest-events.jsonl. An event has id, title, field and values, never the note.
by is always "observed": a comparison cannot tell who made the change.

Command line: quest_events.py sync | stats [days]
"""
import json, os, statistics, subprocess, sys, tempfile
from datetime import datetime, timedelta

import paths

CORE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
BACKLOG = f'{CORE}/backlog/tasks.json'
FIELDS = ('status', 'priority', 'grade')
SNAPSHOT, EVENTS = 'quest-snapshot.json', 'quest-events.jsonl'


def _state_dir(state_dir):
    return state_dir or paths.STATE


def _read_json(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def _safe(fn, *args):
    """One source of stats(): any error (permission, broken JSON, ...) gives None, and the other fields are still computed."""
    try:
        return fn(*args)
    except Exception:
        return None


def _cards(backlog_path):
    """{id: {title, status, priority, grade}}, read-only. Some writers rewrite the file in place (weekly-tidy.sh):
    a half-written file gives None, and this round is skipped."""
    try:
        data = _read_json(backlog_path or BACKLOG)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if data is None:
        raise FileNotFoundError(backlog_path or BACKLOG)
    tasks = data.get('tasks', []) if isinstance(data, dict) else data
    return {str(t['id']): {'title': t.get('title', ''), **{k: t.get(k) for k in FIELDS}}
            for t in tasks if isinstance(t, dict) and t.get('id')}


def _write_atomic(path, obj):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix='.quest-snapshot.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def sync(backlog_path=None, state_dir=None, now=None):
    """Compare once and return the new events. The first time (no snapshot) only writes a snapshot and returns []."""
    sd = _state_dir(state_dir)
    os.makedirs(sd, exist_ok=True)
    ts = (now or datetime.now().astimezone()).isoformat(timespec='seconds')
    cur = _cards(backlog_path)
    if cur is None:                      # being rewritten: keep the snapshot, log nothing
        return []
    prev = _read_json(os.path.join(sd, SNAPSHOT))
    events = []
    if prev is not None:
        prev = prev.get('cards', {})
        for cid in list(prev) + [c for c in cur if c not in prev]:
            old, new = prev.get(cid), cur.get(cid)
            title = (new or old).get('title', '')
            # A new or vanished card gets one row for status (from or to null); others are compared field by field
            for k in (FIELDS if old and new else ('status',)):
                a, b = (old or {}).get(k), (new or {}).get(k)
                if a != b or not (old and new):
                    events.append({'ts': ts, 'id': cid, 'field': k, 'from': a, 'to': b,
                                   'by': 'observed', 'title': title})
        if events:
            with open(os.path.join(sd, EVENTS), 'a', encoding='utf-8') as f:
                f.write(''.join(json.dumps(e, ensure_ascii=False) + '\n' for e in events))
    _write_atomic(os.path.join(sd, SNAPSHOT), {'ts': ts, 'cards': cur})
    return events


def _events(sd):
    try:
        with open(os.path.join(sd, EVENTS), encoding='utf-8') as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue                                  # skip a broken line (power cut while writing)
    return out


AGE_BUCKETS = (('<1d', 24), ('1-3d', 72), ('3-7d', 168), ('>7d', None))


def _git(args):
    return subprocess.run(['git', *args], cwd=CORE, capture_output=True, text=True, timeout=30, check=True).stdout


def unmerged_branches(now, run=None):
    """Branches avalon/wt-* not in main: {count, oldest_hours}, by the time of the last commit. None when git fails."""
    try:
        out = (run or _git)(['for-each-ref', '--no-merged', 'main', '--format=%(refname:short) %(committerdate:unix)',
                             'refs/heads/avalon/wt-*'])
        ages = [(now.timestamp() - int(line.split()[-1])) / 3600 for line in out.splitlines() if line.strip()]
    except Exception:
        return None
    return {'count': len(ages), 'oldest_hours': round(max(ages), 1) if ages else None}


def _todo_age(snap, first_seen, now):
    """Open cards by age, from the first event of each; without one: unknown, no guess."""
    out = dict.fromkeys([k for k, _ in AGE_BUCKETS] + ['unknown'], 0)
    for cid, c in snap.items():
        if c.get('status') != 'todo':
            continue
        t = first_seen.get(cid)
        if t is None:
            out['unknown'] += 1
            continue
        h = (now - t).total_seconds() / 3600
        out[next(k for k, lim in AGE_BUCKETS if lim is None or h < lim)] += 1
    return out


def stats(days=7, state_dir=None, now=None, run=None):
    """For the last days days: cards opened and finished per day, present counts by state, median hours from new to finished,
    age of open cards, and unmerged avalon/wt-* branches with the age of the oldest. run = replacement for git in tests."""
    sd = _state_dir(state_dir)
    now = now or datetime.now().astimezone()
    dates = [(now - timedelta(days=i)).date().isoformat() for i in range(days - 1, -1, -1)]
    opened, done = dict.fromkeys(dates, 0), dict.fromkeys(dates, 0)
    first_seen, hours, first_any = {}, [], {}
    events = _safe(_events, sd)                 # a source that cannot be read: None for its fields
    for e in events or []:
        try:
            t = datetime.fromisoformat(e['ts'])
        except (KeyError, TypeError, ValueError):
            continue
        if e.get('id') is not None and (e['id'] not in first_any or t < first_any[e['id']]):
            first_any[e['id']] = t
        if e.get('field') != 'status':
            continue
        day = t.date().isoformat()
        if e.get('from') is None and e.get('to') is not None:
            first_seen.setdefault(e['id'], t)
            if day in opened:
                opened[day] += 1
        if e.get('to') == 'done' and e.get('from') != 'done':
            if day in done:
                done[day] += 1
            if e['id'] in first_seen:
                hours.append((t - first_seen[e['id']]).total_seconds() / 3600)
    try:
        snap_doc = _read_json(os.path.join(sd, SNAPSHOT))
        snap = dict((snap_doc or {}).get('cards', {}))
    except Exception:
        snap_doc = snap = None
    by_status = None
    if snap is not None:
        by_status = {}
        for c in snap.values():
            by_status[str(c.get('status'))] = by_status.get(str(c.get('status')), 0) + 1
    ok = events is not None
    return {'days': days, 'opened_per_day': opened if ok else None, 'done_per_day': done if ok else None, 'by_status': by_status,
            'median_hours_to_done': round(statistics.median(hours), 2) if hours else None,
            'done_with_known_open': len(hours) if ok else None,
            'todo_age': _safe(_todo_age, snap, first_any, now) if snap_doc and ok else None,   # no events, no age
            'unmerged_branches': _safe(unmerged_branches, now, run)}


def main(argv):
    if argv[:1] == ['sync']:
        print(json.dumps({'events': len(sync())}))
        here = os.path.dirname(os.path.realpath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        try:        # once a day: did merges survive 7 days? No unit of its own: a new unit in the repository is not installed by itself
            import quest_survival
            quest_survival.run_daily()
        except Exception:
            pass
        try:        # once a day: self-check for maintainers, read-only; writes <STATE>/conservation/
            import nightly
            nightly.conservation()
        except Exception:
            pass
        try:        # measuring comes last; a failed collector shows only in the heartbeat, not in output or exit code
            import measure
            measure.run()
        except Exception:
            pass
    elif argv[:1] == ['stats']:
        print(json.dumps(stats(int(argv[1]) if len(argv) > 1 else 7), ensure_ascii=False, indent=1))
    else:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
