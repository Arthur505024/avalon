"""Guided sign-in to AI accounts (plugin signin-guided, the default of the public version): state, a reminder before a sign-in expires, "Sign in"
runs or shows the vendor's own command, then a check. Only calls guided_signins / signin_status / signin_action of orchestration/plugins.py:
never reads, copies, stores or sends any part of a credential. Reminders appear only in the sign-in section (remind), not in "Needs you"."""
import os
import subprocess
import threading
import time

import plugins
from avalon import edition
from avalon.util import Bad

STALE = 900          # check the state again after this many seconds
RECHECK_EVERY, RECHECK_FOR = 20, 900
_cache, _lock, _busy = {}, threading.Lock(), set()


def _check(s):
    st = plugins.signin_status(s)
    with _lock:
        _cache[s['id']] = st
    return st


def _refresh():
    try:
        for s in plugins.guided_signins():
            _check(s)
    finally:
        with _lock:
            _busy.discard('refresh')


def public():
    """The list for the sign-in section. Old states are checked again in the background, so the request does not wait."""
    items = plugins.guided_signins()
    now = time.time()
    if edition.DEMO:        # sample rows: no sign-in tool is run
        return [{'id': s['id'], 'label': s['label'], 'signed_in': True, 'remind': False, 'checked_at': int(now) - 300} for s in items]
    with _lock:
        out = [_cache.get(s['id']) or {'id': s['id'], 'label': s['label'], 'signed_in': None, 'remind': False, 'checked_at': None} for s in items]
        start = any(now - (o.get('checked_at') or 0) > STALE for o in out) and 'refresh' not in _busy
        if start:
            _busy.add('refresh')
    if start:
        threading.Thread(target=_refresh, daemon=True).start()
    return out


def _find(sid):
    s = next((s for s in plugins.guided_signins() if s['id'] == sid), None)
    if s is None:
        raise Bad('Unknown sign-in')
    return s


def _recheck_until_signed_in(s):
    t0 = time.time()
    try:
        while time.time() - t0 < RECHECK_FOR:
            time.sleep(RECHECK_EVERY)
            if _check(s).get('signed_in'):
                return
    finally:
        with _lock:
            _busy.discard(s['id'])


def act_start(who, b):
    """host-screen: run the vendor's command in tmux on the host. own-device: return command and address to show. Both are checked again later."""
    s = _find(b.get('id'))
    a = plugins.signin_action(s)
    if a['run_on_host']:
        name = f'avalon-guided-{s["id"]}'
        subprocess.run(['tmux', 'kill-session', '-t', name], capture_output=True, timeout=10)
        r = subprocess.run(['tmux', 'new-session', '-d', '-s', name, '-x', '200', '-y', '50', '-e', f'PATH={plugins.cli_path()}', '-c', os.path.expanduser('~'),
                            f'{s["command"]}; echo; echo AVALON_EXIT_$?; sleep 900'], capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            raise Bad('Could not start the sign-in')
        a['tmux'] = name
    with _lock:
        start = s['id'] not in _busy
        if start:
            _busy.add(s['id'])
    if start:
        threading.Thread(target=_recheck_until_signed_in, args=(s,), daemon=True).start()
    return f'Follow {s["label"]}\'s own sign-in' + (' on the host screen' if a['run_on_host'] else f': run {s["command"]}'), a


def act_check(who, b):
    st = _check(_find(b.get('id')))
    return f'{st["label"]}: ' + ('signed in' if st['signed_in'] else 'not signed in' if st['signed_in'] is False else st.get('error') or 'unknown'), st
