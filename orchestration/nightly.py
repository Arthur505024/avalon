#!/usr/bin/env python3
"""Helpers for the work list and the list of helpers. The name is historic: nothing nightly is left, since only the scheduler starts work.

  taipei(now)                           time in Taipei (UTC+8, no summer time)
  rjson / wjson                         read / replace a JSON file (quest_runner, quest_requests, requests)
  backlog_read / backlog_edit           read the work list safely (a broken file raises, it is not empty) / change it under its lock
  helper(action, name, ...)             note running / done in session-helpers.json ("Working now" on the site; models.py)
  update_task(id, ...)                  change status / last_run / blocked_on of a card (quest_runner at the end of a card)
  queue(path)                           cards that could start (not blocked, not running), by priority
  BACKLOG, HELPERS, STATE, GRADES, PRIORITY_RANK

Command line, for people and old scripts:
  nightly.py helper start <name> [conductor]    note running; prints its start time
  nightly.py helper done <name> <started>
  nightly.py task <id> [--status todo|review|done] [--ok 0|1] [--summary TEXT] [--blocked TEXT] [--unblock]
  nightly.py queue                            JSON
  nightly.py conservation                     daily self-check for maintainers: read-only, writes <STATE>/conservation/ (docs/conservation.md)
"""
import datetime
import json
import os
import sys
import time

import paths

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo('Asia/Taipei')
except Exception:                       # no time zone data: Taipei is always +8
    TZ = datetime.timezone(datetime.timedelta(hours=8))

CORE = paths.CORE
HERE = f'{CORE}/orchestration'
STATE = paths.STATE
HELPERS = f'{STATE}/session-helpers.json'
BACKLOG = f'{CORE}/backlog/tasks.json'


def taipei(now=None):
    return datetime.datetime.fromtimestamp(now if now is not None else time.time(), TZ)


def rjson(p, d=None):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return d


def wjson(p, d):
    tmp = f'{p}.{os.getpid()}.tmp'
    with open(tmp, 'w') as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
        f.write('\n')
    os.replace(tmp, p)


def backlog_read(path):
    """The Backlog for a writer that holds its lock: a missing file starts empty; one that exists but cannot be parsed,
    or is not an object with a task list, raises (a half-written file must never be written back as empty)."""
    if not os.path.exists(path):
        return {'tasks': []}
    d = rjson(path)
    if not isinstance(d, dict) or not isinstance(d.get('tasks'), list):
        raise ValueError(f'cannot read the Backlog, left untouched: {path}')
    return d


def backlog_edit(path, fn):
    """Change the Backlog under the shared .lock with an atomic replace; fn gets the task list, its result is returned."""
    import fcntl
    with open(f'{path}.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        data = backlog_read(path)
        out = fn(data['tasks'])
        wjson(path, data)
        return out


def helper(action, name, started=None, path=None, now=None, provider=None, round_id=None):
    path = path or HELPERS
    d = rjson(path) or {'helpers': []}
    d.setdefault('helpers', [])
    if action == 'start':
        started = int(now or time.time())
        d['helpers'].append(dict({'task': name, 'started': started, 'status': 'running'}, **({'provider': provider} if provider else {})))
        if round_id:
            d['helpers'][-1]['round'] = round_id
        d['helpers'] = d['helpers'][-40:]
    else:
        for h in d['helpers']:
            if h.get('task') == name and int(h.get('started') or 0) == int(started) and h.get('status') == 'running':
                h['status'] = 'done'
                h['finished'] = int(now or time.time())
    wjson(path, d)
    return started


def update_task(tid, status=None, ok=None, summary=None, blocked=None, unblock=False, path=None, now=None):
    path = path or BACKLOG
    d = rjson(path)
    if not d:
        return False
    for t in d.get('tasks', []):
        if t.get('id') == tid:
            if status:
                if status not in ('todo', 'review', 'done'):
                    raise ValueError('status must be todo, review or done')
                t['status'] = status
            if ok is not None or summary is not None:
                t['last_run'] = {'ts': int(now or time.time()), 'provider': 'nightly', 'model': os.environ.get('AVALON_NIGHTLY_MODEL') or 'sonnet', 'ok': bool(ok),
                                 'seconds': 0, 'summary': (summary or '')[:400], 'nightly': True}
            if blocked:
                t['blocked_on'] = blocked[:300]
            if unblock:
                t.pop('blocked_on', None)
            wjson(path, d)
            return True
    return False


def queue(path=None):
    d = rjson(path or BACKLOG) or {}
    out = []
    for t in d.get('tasks', []):
        if t.get('status') == 'todo' and not t.get('blocked_on') and not t.get('running') and not t.get('paused'):
            out.append({k: t.get(k) for k in ('id', 'title', 'kind', 'source', 'note', 'grade', 'priority')})
    # By priority (none = P2), then by source. The grade does not count here: it decides how a card is done
    order = {'anti-whip': 0, 'improve': 1}
    return sorted(out, key=lambda t: (PRIORITY_RANK.get(t.get('priority'), 2), order.get(t.get('source'), 2)))


# The grade decides how a card is done, the priority decides when
PRIORITY_RANK = {'P0': 0, 'P1': 1, 'P2': 2, 'P3': 3}
GRADES = ('simple', 'dev', 'heavy', 'long')


def conservation(now=None, state=None, backlog=None):
    """Self-check of yesterday (Taipei), once a day; None after an error. Loaded by its path, because sim/metrics.py would hide our metrics.py."""
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location('sim_conservation', os.path.join(os.path.dirname(os.path.realpath(__file__)), 'sim', 'conservation.py'))
        spec.loader.exec_module(c := importlib.util.module_from_spec(spec))
        return c.daily(now, state, backlog)
    except Exception:
        return None


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    cmd = argv[0]
    if cmd == 'helper' and len(argv) >= 3:
        if argv[1] == 'start':      # third argument = conductor, for the map on the site
            print(helper('start', argv[2], provider=argv[3] if len(argv) > 3 else None,
                         round_id=os.environ.get('AVALON_ROUND_ID')))
        else:
            print(helper(argv[1], argv[2], argv[3] if len(argv) > 3 else None))
    elif cmd == 'task' and len(argv) >= 2:
        a, kw = argv[2:], {}
        i = 0
        while i < len(a):
            if a[i] == '--unblock':
                kw['unblock'] = True
                i += 1
                continue
            k, v = a[i].lstrip('-'), a[i + 1]
            kw[{'status': 'status', 'ok': 'ok', 'summary': 'summary', 'blocked': 'blocked'}[k]] = (v == '1') if k == 'ok' else v
            i += 2
        ok = update_task(argv[1], **kw)
        print('updated' if ok else 'no such task')
        return 0 if ok else 1
    elif cmd == 'queue':
        print(json.dumps(queue(), ensure_ascii=False, indent=1))
    elif cmd == 'conservation':
        print(conservation() or 'already done today')
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
