"""Plugin declarations: reads <PLUGINS>/*/plugin.json, only JSON.
Code in the folder of a plugin is never imported. The one exception is
plugins/signin-auto/signin_auto.py of this repository (fixed folder and name; does not follow AVALON_PLUGINS, not open to other plugins).
A broken plugin (bad JSON, missing field, that program does not load) is marked error alone; other plugins and the core go on.
plugin.json: name, version, schedules (five fields each, as SCHEDULES in hub-web/avalon/schedules.py),
signins (id, label, command, open_in: host-screen|own-device, status_command; optional url, status_format: json|exit,
signed_in_field, expires_field, remind_days, signed_out_text), mode (optional: guided | auto = private automatic sign-in; default guided),
place_after (optional: the unit of the core list it comes after; missing or not found: last of its kind)."""
import datetime
import json
import os
import shlex
import subprocess
import tempfile
import threading

import paths

KINDS = ('timer', 'service')
OPEN_IN = ('host-screen', 'own-device')
SIGNIN_KEYS = ('id', 'label', 'command', 'open_in', 'status_command')
MODES = ('guided', 'auto')
STATUS_FORMATS = ('json', 'exit')


def _text(v):
    return isinstance(v, str) and v.strip() != ''


def _check_rows(rows):
    if not isinstance(rows, list):
        return '"schedules" is not a list'
    for i, row in enumerate(rows):
        if not (isinstance(row, list) and len(row) == 5 and all(_text(v) for v in row)):
            return f'schedules[{i}] needs 5 non-empty strings: kind, unit, owner, name, about'
        if row[0] not in KINDS:
            return f'schedules[{i}] kind must be one of {", ".join(KINDS)}'
    return None


def _check(d):
    """Why this plugin.json is not valid, or None."""
    if not isinstance(d, dict):
        return 'plugin.json is not a JSON object'
    for k in ('name', 'version'):
        if not _text(d.get(k)):
            return f'missing or empty "{k}"'
    if 'place_after' in d and not _text(d['place_after']):
        return '"place_after" must be a non-empty string'
    if d.get('mode', 'guided') not in MODES:
        return f'"mode" must be one of {", ".join(MODES)}'
    bad = _check_rows(d.get('schedules', []))
    if bad:
        return bad
    signins = d.get('signins', [])
    if not isinstance(signins, list):
        return '"signins" is not a list'
    for i, s in enumerate(signins):
        if not isinstance(s, dict):
            return f'signins[{i}] is not an object'
        missing = [k for k in SIGNIN_KEYS if not _text(s.get(k))]
        if missing:
            return f'signins[{i}] missing {", ".join(missing)}'
        if s['open_in'] not in OPEN_IN:
            return f'signins[{i}] open_in must be one of {", ".join(OPEN_IN)}'
        if s.get('status_format', 'exit') not in STATUS_FORMATS:
            return f'signins[{i}] status_format must be one of {", ".join(STATUS_FORMATS)}'
    return None


def load(root=None):
    """One entry per plugin, sorted by folder: {dir, name, version, schedules, signins, error}."""
    root = root or paths.PLUGINS
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    out = []
    for folder in names:
        path = os.path.join(root, folder, 'plugin.json')
        if not os.path.isfile(path):
            continue
        item = {'dir': folder, 'name': folder, 'version': '', 'schedules': [], 'signins': [], 'place_after': None, 'mode': 'guided', 'error': None}
        try:
            with open(path, encoding='utf-8') as f:
                d = json.load(f)
            item['error'] = _check(d)
        except (OSError, ValueError) as e:
            d, item['error'] = None, f'unreadable plugin.json: {e}'
        if item['error'] is None:
            item.update(name=d['name'], version=d['version'],
                        schedules=[tuple(r) for r in d.get('schedules', [])], signins=list(d.get('signins', [])),
                        place_after=d.get('place_after'), mode=d.get('mode', 'guided'))
        elif isinstance(d, dict) and _text(d.get('name')):
            item['name'] = d['name']
        out.append(item)
    return out


def _healthy(root=None):
    """Plugins without an error. Also remembers their units; called for schedules only, so that sign-ins never touch the state."""
    ok = [p for p in load(root) if not p['error']]
    _remember({row[1] for p in ok for row in p['schedules']})
    return ok


def _units_file():
    return os.path.join(paths.STATE, 'plugin-units.json')


# Units that moved from the core list into a plugin: a machine that removed the plugin before the update has no record, so count them as known
MOVED_FROM_CORE = frozenset({'avalon-drive.timer'})


def _file_units():
    try:
        with open(_units_file(), encoding='utf-8') as f:
            v = json.load(f)
        return {u for u in v if isinstance(u, str)} if isinstance(v, list) else set()
    except (OSError, ValueError):
        return set()


def _recorded():
    return _file_units() | MOVED_FROM_CORE


_WRITE_LOCK = threading.Lock()     # several requests in the site's process: read, merge and write as one step


def _remember(units):
    """Add the units of plugins to <STATE>/plugin-units.json. If it cannot be written: never mind, loading goes on."""
    try:
        with _WRITE_LOCK:
            _write_merged(units)
    except Exception:
        pass


def _write_merged(units):
    have = _file_units()
    if units <= have:
        return
    os.makedirs(paths.STATE, exist_ok=True)
    # Each write has a temporary file of its own (other processes may write too), then replaces the old one in one step
    fd, tmp = tempfile.mkstemp(prefix='.plugin-units.', suffix='.tmp', dir=paths.STATE)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(sorted(have | units), f)
        os.replace(tmp, _units_file())
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def retired_units(root=None):
    """Units known from before that no working plugin declares now: timers left by a removed plugin, not unknown ones."""
    return _recorded() - {row[1] for p in _healthy(root) for row in p['schedules']}


def schedules(root=None):
    """Schedule rows of the plugins without an error."""
    return [row for p in _healthy(root) for row in p['schedules']]


HOST_ROWS = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'schedules_host.json')


def core_rows(public):
    """This host's own list (schedules_host.json, private: {"schedules": [rows as in plugin.json]}) in place of the public
    rows; file missing, unreadable or with a bad row → the public rows. Read again on every call."""
    try:
        with open(HOST_ROWS, encoding='utf-8') as f:
            rows = json.load(f)['schedules']
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return list(public)
    return list(public) if _check_rows(rows) else [tuple(r) for r in rows]


def merge(core, root=None):
    """Core list (core_rows: the host's own if any) + plugin schedules, each unit once (core first); after place_after, else last of its kind."""
    out = core_rows(core) if core else []       # an empty list = the caller could not read schedules.py: no host rows either
    seen = {row[1] for row in out}
    for p in _healthy(root):
        for row in (r for r in p['schedules'] if r[1] not in seen):    # one by one: also doubles within one plugin
            seen.add(row[1])
            units = [r[1] for r in out]
            same = [i for i, r in enumerate(out) if r[0] == row[0]]
            at = units.index(p['place_after']) + 1 if p['place_after'] in units else (same[-1] + 1 if same else len(out))
            out.insert(at, row)
            p['place_after'] = row[1]
    return out


_FIXED_NAME = 'avalon_plugin_signin_auto'


def _fixed_path():
    """plugins/signin-auto/signin_auto.py of this repository; None if a link leads out of the folder."""
    root = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'plugins'))
    folder = os.path.realpath(os.path.join(root, 'signin-auto'))
    path = os.path.realpath(os.path.join(folder, 'signin_auto.py'))
    try:
        inside = os.path.commonpath([path, folder]) == folder and os.path.commonpath([folder, root]) == root
    except ValueError:
        inside = False
    if not inside or os.path.basename(path) != 'signin_auto.py':
        return None
    return path


def _exec_fixed(path):
    import importlib.util
    import sys
    spec = importlib.util.spec_from_file_location(_FIXED_NAME, path)
    if spec is None or spec.loader is None:
        raise ImportError('no loader')
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_FIXED_NAME] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(_FIXED_NAME, None)
        raise
    return mod


def load_fixed_code():
    """Load the one fixed program. No file: (None, None); it does not load: (None, reason); never raises.
    Ignores AVALON_PLUGINS and the root of the caller. This is not a loader for other plugins."""
    path = _fixed_path()
    if path is None:
        return None, 'signin-auto program is outside its folder'
    if not os.path.isfile(path):
        return None, None
    try:
        return _exec_fixed(path), None
    except Exception as e:
        return None, f'signin-auto program could not be loaded ({type(e).__name__})'


def plugin_errors(root=None):
    """Broken plugins, [{plugin, error}], for the pages. A program that does not load is included only for the plugins of this repository itself."""
    rows = [{'plugin': p['name'], 'error': p['error']} for p in load(root) if p['error']]
    if root is None:
        err = load_fixed_code()[1]
        if err:
            rows.append({'plugin': 'signin-auto', 'error': err})
    return rows


# -- Guided sign-in: only runs the status command of the vendor's tool and takes two values: signed in?, and until when.
#    It never reads, copies, stores or sends a credential file (tests/test_signin_plugin.py checks this part) --
def guided_signins(root=None):
    """Sign-ins of working plugins with mode=guided (the site itself handles those with auto)."""
    return [dict(s, plugin=p['name']) for p in load(root) if not p['error'] and p['mode'] == 'guided' for s in p['signins']]


def _days_left(exp, now):
    try:
        t = datetime.datetime.fromisoformat(str(exp).replace('Z', '+00:00'))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=datetime.timezone.utc)
    return (t.timestamp() - now) / 86400


def cli_path():
    """PATH with ~/.local/bin, where the tools often are; the service of the site does not have it. Used for status and sign-in."""
    have = os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin').split(os.pathsep)
    return os.pathsep.join(have + [d for d in map(os.path.expanduser, ('~/.local/bin', '~/bin')) if d not in have])


def signin_status(s, run=subprocess.run, now=None):
    """Run status_command without a shell -> {id, label, signed_in, expires_at, days_left, remind, error}.
    json: takes only signed_in_field and expires_field and drops the rest (address, organisation). exit: code 0 = signed in,
    unless the output contains signed_out_text (ignoring case), because some tools give 0 without a sign-in."""
    import time
    now = time.time() if now is None else now
    out = {k: s.get(k) for k in ('plugin', 'id', 'label', 'command', 'open_in', 'url')}
    out.update(signed_in=None, expires_at=None, days_left=None, remind=False, error=None, checked_at=int(now))
    try:
        r = run(shlex.split(s['status_command']), capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
                env=dict(os.environ, PATH=cli_path()))
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        out['error'] = f'status check failed ({type(e).__name__})'
        return out
    if s.get('status_format', 'exit') == 'json':
        try:
            j = json.loads(r.stdout)
        except ValueError:
            j = None
        if not isinstance(j, dict):
            out['error'] = 'status output unreadable'
            return out
        out['signed_in'] = bool(j.get(s.get('signed_in_field', 'loggedIn')))
        exp = j.get(s['expires_field']) if s.get('expires_field') else None
        if isinstance(exp, str) and exp:
            out['expires_at'] = exp[:40]
            d = _days_left(exp, now)
            out['days_left'] = None if d is None else round(d, 1)
    else:
        bad = (s.get('signed_out_text') or '').lower()
        out['signed_in'] = r.returncode == 0 and not (bad and bad in f'{r.stdout}\n{r.stderr}'.lower())
    remind = s.get('remind_days', 7)
    out['remind'] = out['signed_in'] is False or (out['days_left'] is not None and out['days_left'] <= remind)
    return out


def signin_action(s):
    """What "Sign in" does: the vendor's own command. host-screen = the site runs it here in a terminal; own-device = only show it."""
    return {'id': s['id'], 'command': s['command'], 'open_in': s['open_in'], 'url': s.get('url'),
            'run_on_host': s['open_in'] == 'host-screen'}
