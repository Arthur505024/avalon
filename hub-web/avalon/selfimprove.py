"""Self-improvement: proposals, state of the planning process, and starting it by hand."""
import json
import os
import subprocess
import time

from avalon.config import CORE, IMPROVE, PROPOSALS_FILE, PROPOSALS_HISTORY, STATE_DIR
from avalon.util import Bad, _text, read_json


# ── Self-improvement: orchestration/improve.py writes proposals and the owner chooses here; nothing is done without that ──
_improve_proc = {'p': None}


_improve_cache = {'mtime': None, 'mod': None}


def _improve_mod():
    """Load improve.py again only when the file has changed, because /api/state needs it on every request."""
    import importlib.util
    mt = os.path.getmtime(IMPROVE)
    if _improve_cache['mod'] is None or _improve_cache['mtime'] != mt:
        spec = importlib.util.spec_from_file_location('avalon_improve', IMPROVE)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        _improve_cache.update(mtime=mt, mod=m)
    return _improve_cache['mod']


def _proposal_set(pid, status, before=None):
    m = _improve_mod()
    lk = m._lock(m.FILE_LOCK)             # the same lock that improve.py takes when it finishes, so that neither overwrites the other
    try:
        P = read_json(PROPOSALS_FILE) or {}
        for x in P.get('items', []):
            if x.get('id') == pid and x.get('status') == 'new':
                if before is not None:
                    before(x)
                x['status'] = status
                m.wjson(PROPOSALS_FILE, P)
                return x
    finally:
        lk.close()
    raise Bad('That proposal is not waiting any more')


def _proposal_log(x, outcome, reason=''):
    with open(PROPOSALS_HISTORY, 'a') as f:
        f.write(json.dumps({'ts': int(time.time()), 'id': x.get('id'), 'title': x.get('title'), 'category': x.get('category'),
                            'outcome': outcome, 'reason': reason}, ensure_ascii=False) + '\n')


def act_improve_dismiss(who, b):
    reason = _text(b.get('reason'), 'Reason', 300, required=False)
    x = _proposal_set(b.get('id'), 'dismissed')
    _proposal_log(x, 'dismissed', reason)
    return 'Dismissed. The planner will see this' + (' and your reason' if reason else ''), {}


def act_checks_run(who, b):
    t0 = int(time.time())
    r = subprocess.run(['python3', f'{CORE}/orchestration/checks.py'], capture_output=True, text=True, timeout=200, cwd=CORE)
    d = read_json(f'{STATE_DIR}/checks.json') or {}
    if (d.get('ts') or 0) < t0:
        raise Bad(f'Checks did not finish (exit {r.returncode})')
    return f'Checks: {d.get("passed", "?")} / {d.get("total", "?")} passed', {}
