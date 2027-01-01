"""API of the vendor × grade matrix on the rules page (/api/quest-matrix).

All data comes from orchestration/model_matrix.py and model_catalogue.py; this only puts it together and checks the input.
On a test site (test_mode) the `mine` layer is written to <state_dir>/quest-test/, never to the real one; tuned and shipped are read as usual.
"""
import bisect
from contextlib import contextmanager
import json
import os
from pathlib import Path
import threading

import conductor_ledgers
import model_catalogue
import model_matrix

LOG_TAIL = 5000      # how many lines to look back for the version that ran last
MATCH_S = 15         # seconds by which the end of one job may differ between the two logs
_lock = threading.Lock()
_real_state_path = model_matrix._state_path


@contextmanager
def _layers(state_dir, test_mode, mine=True):
    """Inside the lock, use the right file for the `mine` layer; with mine=False an empty file (to compute the defaults without that layer)."""
    def path(layer):
        if layer != 'mine':
            return _real_state_path(layer)
        if not mine:
            return Path(os.devnull)          # not JSON, so `optional` treats it as an empty layer
        return Path(state_dir) / 'quest-test/model-matrix.mine.json' if test_mode else _real_state_path(layer)

    with _lock:
        model_matrix._state_path = path
        try:
            yield
        finally:
            model_matrix._state_path = _real_state_path


def _rows(state_dir, name, needles):
    """Lines of a log that contain one of the needles, newest first; nothing if the log cannot be read."""
    try:
        lines = conductor_ledgers.read_lines(state_dir, name, tail=LOG_TAIL)
    except OSError:
        return
    for line in reversed(lines):
        if any(n in line for n in needles):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get('ts'), (int, float)):
                yield row


def _asked(state_dir, vendor):
    """(end time, seconds, mode, requested model), sorted by end time. The ledger has the name that was asked for, not what the CLI reported."""
    rows = _rows(state_dir, conductor_ledgers.LEDGER_FILE, [f'"to": "{vendor}"'])
    return sorted(((r['ts'], r.get('seconds') or 0, r.get('mode'), r.get('model') or '') for r in rows if r.get('to') == vendor),
                  key=lambda x: x[0])


def _asked_name(asked, run):
    """The requested model of a job: the ledger line that ended within MATCH_S, same mode, closest duration. None if missing or not clear."""
    seconds = run.get('seconds') or 0
    end = run['ts'] + seconds
    lo = bisect.bisect_left(asked, end - MATCH_S, key=lambda x: x[0])
    hi = bisect.bisect_right(asked, end + MATCH_S, key=lambda x: x[0])
    near = [(abs(s - seconds), name) for _, s, mode, name in asked[lo:hi]
            if mode == run.get('mode') and abs(s - seconds) <= MATCH_S]
    names = {name for gap, name in near if gap == min(near)[0]}
    return names.pop() if len(names) == 1 else None


def last_runs(state_dir, vendor, aliases):
    """{alias: {'version', 'model', 'ts'} or None}: the version that really ran, as the CLI reported it, not from the catalogue.
    Only jobs where the ledger shows that this alias was asked for, not an exact version or another model.
    That leaves out jobs without a report: they are recorded under the requested name, and an alias has no version in it."""
    out = dict.fromkeys(aliases)
    if not out:
        return out
    needles = [f'"model": "{model_matrix._alias_prefix(vendor)}{a}-' for a in out]
    asked = _asked(state_dir, vendor)
    for r in _rows(state_dir, conductor_ledgers.DISPATCH_FILE, needles):
        got = model_matrix.family_version(vendor, r.get('model')) if r.get('to') == vendor else None
        if not got or got[0] not in out or out[got[0]] or _asked_name(asked, r) != got[0]:
            continue
        out[got[0]] = {'version': got[1], 'model': r['model'], 'ts': int(r['ts'])}
        if all(out.values()):
            break
    return out


def read(state_dir, test_mode=False):
    with _layers(state_dir, test_mode):
        cells = model_matrix.matrix(chosen=True)
    with _layers(state_dir, test_mode, mine=False):
        base = model_matrix.matrix(chosen=True)
    catalogue, gone = model_catalogue.resolve()['vendors'], model_matrix.connections()[1]
    vendor_ids = list(dict.fromkeys(v for row in cells.values() for v in row))
    vendors, as_of = [], [v.get('as_of') for v in catalogue.values() if v.get('as_of')]
    for vid in vendor_ids:
        # no public list yet: the models that the connected tool lists itself can be chosen, without an order
        info = catalogue.get(vid) or {'unranked': [] if vid in gone else model_matrix._own_names(vid)[0]}
        roles, unranked = info.get('roles') or {}, info.get('unranked') or []
        vendors.append({'id': vid, 'connected': bool(roles or unranked), 'roles': roles, 'unranked': unranked,
                        'efforts': info.get('efforts') or [], 'source': info.get('source'),
                        'aliases': last_runs(state_dir, vid, model_matrix.aliases(vid, info)),
                        'versions': model_matrix.versions(vid, info)})
    for grade, row in cells.items():
        for vendor, cell in row.items():
            d = base[grade][vendor]
            cell['default'] = {'value': d['value'], 'effort': d['effort'], 'layer': d['layer']}
    return {'grades': list(cells), 'vendors': vendors, 'cells': cells,
            'mine_count': sum(c['layer'] == 'mine' for row in cells.values() for c in row.values()),
            'catalogue_as_of': max(as_of) if as_of else None}


def set_square(state_dir, body, test_mode=False):
    """body = {grade, vendor, value, effort}. value: the name of a role, {"model": id}, null (choose nothing) or "default" (remove the owner's own
    choice). Raises ValueError(reason) for bad input and writes nothing."""
    if not isinstance(body, dict) or not {'grade', 'vendor', 'value'} <= body.keys():
        raise ValueError('Expected grade, vendor and value')
    grade, vendor, value, effort = body['grade'], body['vendor'], body['value'], body.get('effort')
    if effort is not None and not isinstance(effort, str):
        raise ValueError('effort must be a string or null')
    with _layers(state_dir, test_mode):
        if value == 'default':
            model_matrix.clear_cell(grade, vendor)
        else:
            model_matrix.set_cell(grade, vendor, value, effort)
        return model_matrix.cell(grade, vendor)


def reset(state_dir, test_mode=False):
    with _layers(state_dir, test_mode):
        return model_matrix.reset_mine()

