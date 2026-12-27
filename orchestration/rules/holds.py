"""Which card the engine held in which tick, and by which rule: <STATE>/rule-holds.jsonl, {ts, card, rule_id, reason}, one line per card and tick.
Kept for 7 days. The file is rewritten only when its oldest line is an hour older than that, so about once an hour."""
import json, os, time
from datetime import datetime

import paths

LOG = 'rule-holds.jsonl'
KEEP_S = 7 * 86400
TS = '%Y-%m-%dT%H:%M:%S%z'


def path(state=None):
    return os.path.join(state or paths.STATE, LOG)


def epoch(ts):
    try:
        return datetime.strptime(ts, TS).timestamp()
    except (TypeError, ValueError):
        return None


def append(row, now, state=None):
    p = path(state)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    prune(p, now)
    with open(p, 'a') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')


def prune(p, now):
    try:
        with open(p) as f:
            first = epoch((json.loads(f.readline() or '{}') or {}).get('ts'))
        if first is None or first >= now - KEEP_S - 3600:
            return
        keep = [r for r in read(p) if (epoch(r.get('ts')) or 0) >= now - KEEP_S]
        tmp = p + '.tmp'
        with open(tmp, 'w') as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + '\n' for r in keep)
        os.replace(tmp, p)
    except (OSError, ValueError, AttributeError):
        pass


def read(p):
    """Rows of a .jsonl file. Broken lines are skipped; no file = no rows."""
    rows = []
    try:
        with open(p) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    rows.append(r)
    except OSError:
        pass
    return rows


def stamp(now):
    return time.strftime(TS, time.localtime(now))
