#!/usr/bin/env python3
"""Google Drive through rclone. Without rclone or a remote every call returns False; nothing is raised.
Directions are fixed: push only to context/ and jobs/, pull only from results/ and research/, ls only jobs/, results/ and research/.
drive_host.json (private values of one machine, may be missing) goes on top of drive.json; its shared folder may be sent, fetched and listed.
Allowed subcommands: listremotes, lsjson, copyto. Nothing in the cloud is ever deleted, moved or synchronised."""
import fcntl, json, os, shutil, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
CONF = os.path.join(HERE, 'drive.json')
SUBCMDS = ('listremotes', 'lsjson', 'copyto')
PUSH_OK, PULL_OK, LS_OK = ('context', 'jobs'), ('results', 'research'), ('jobs', 'results', 'research')


def cfg():
    with open(CONF) as f:
        c = json.load(f)
    try:
        with open(os.path.join(os.path.dirname(CONF), 'drive_host.json')) as f:
            host = json.load(f)
    except FileNotFoundError:
        return c
    c['context'] = {**c.get('context', {}), **host.pop('context', {})}
    c.update(host)
    c['folders'] = c['folders'] + [x for x in c.get('shared', []) if x not in c['folders']]
    return c


def _log(event, detail=''):
    d = os.path.join(os.path.expanduser('~'), '.local', 'state', 'avalon', 'drive')
    os.makedirs(d, mode=0o700, exist_ok=True)
    p = os.path.join(d, 'drive.log')
    day = time.strftime('%Y-%m-%d')
    line = f'{day} {time.strftime("%H:%M:%S")} {event} {detail}'.rstrip()
    lock = os.open(p + '.lock', os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)    # one lock for "is it there?" and adding, so it stays one line a day
        if event == 'unavailable':          # each reason once a day
            try:
                with open(p) as f:
                    if any(l.startswith(day) and l.rstrip().endswith(f'unavailable {detail}') for l in f):
                        return
            except OSError:
                pass
        fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, 'a') as f:
            f.write(line + '\n')
        os.chmod(p, 0o600)
    finally:
        os.close(lock)


def _check(rel, allowed):
    c = cfg()
    parts = rel.split('/') if isinstance(rel, str) else []
    if (not parts or not rel or rel.startswith('/') or '..' in parts or '\0' in rel
            or parts[0] not in c['folders'] or parts[0] not in (*allowed, *c.get('shared', []))):
        raise ValueError(f'bad drive path: {rel!r}')
    return c


def _run(c, sub, *args):
    """Run an rclone subcommand; None after a timeout or when it cannot start."""
    if sub not in SUBCMDS:
        raise ValueError(sub)
    exe = shutil.which('rclone')
    cmd = [exe, '--config', os.path.expanduser(c['config']), sub, *args]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=c['timeout_s'])
    except subprocess.TimeoutExpired:
        _log('timeout', sub)
    except OSError:
        _log('error', f'{sub} spawn')
    return None


def available():
    c = cfg()
    if not shutil.which('rclone'):
        reason = 'rclone not installed'
    else:
        r = _run(c, 'listremotes')
        if r is None:
            reason = 'listremotes failed'
        elif f'{c["remote"]}:' not in r.stdout.split():
            reason = f'remote {c["remote"]} not configured'
        else:
            return True, 'ok'
    _log('unavailable', reason)
    return False, reason


def _ls(c, rel):
    r = _run(c, 'lsjson', '--drive-export-formats', 'txt', f'{c["remote"]}:{rel}')
    if r is None or r.returncode != 0:
        return None
    try:
        return [{'name': e.get('Name'), 'size': e.get('Size', -1), 'mime': e.get('MimeType'), 'mod': e.get('ModTime')}
                for e in json.loads(r.stdout or '[]')]
    except (ValueError, AttributeError):
        return None


def push(local, rel):
    c = _check(rel, PUSH_OK)
    if not os.path.isfile(local) or not available()[0]:
        return False
    r = _run(c, 'copyto', local, f'{c["remote"]}:{rel}')
    ok = bool(r and r.returncode == 0)
    if r is not None:
        _log('push' if ok else 'push-fail', rel)
    return ok


def ls(rel):
    c = _check(rel, LS_OK)
    if not available()[0]:
        return False
    out = _ls(c, rel)
    return False if out is None else out


def pull(rel, local, max_bytes=None):
    c = _check(rel, PULL_OK)
    limit = max_bytes or c['max_bytes']
    if rel.endswith('/') or not available()[0]:
        return False
    parent, _, name = rel.rpartition('/')
    ent = _ls(c, parent + '/')
    hit = [e for e in (ent or []) if e['name'] == name]
    if not hit or hit[0]['size'] > limit:
        _log('pull-refused', rel)
        return False
    tmp = tempfile.mktemp(prefix='.drive-', dir=os.path.dirname(os.path.abspath(local)))
    try:
        r = _run(c, 'copyto', '--drive-export-formats', 'txt', f'{c["remote"]}:{rel}', tmp)
        if not r or r.returncode != 0 or not os.path.isfile(tmp):
            return False
        if os.path.getsize(tmp) > limit:
            _log('pull-refused', rel)
            return False
        os.replace(tmp, local)
        _log('pull', rel)
        return True
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


if __name__ == '__main__':
    if sys.argv[1:] == ['status']:
        ok, why = available()
        print(('available' if ok else 'unavailable') + f': {why}')
    else:
        print('usage: drive.py status')
        sys.exit(2)
