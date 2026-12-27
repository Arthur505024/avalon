#!/usr/bin/env python3
"""Rehearsal before a deploy: starts a test site from this code on a free local port; the real site restarts only if every page answers.
Why: two cards can each pass their tests and still break a page once both are merged. A test site would still write statistics and integrity.json
and purge the vault, so the child process uses a temporary folder and an audit hook blocks every write outside it.
Hard limits: /api/state answers within 15 seconds; 40 seconds for everything, with stopping the child (terminate, then kill).

  rehearse.py [--server PATH]     exit 0 all passed (one line) · exit 1 something failed (one line each)
"""
import os, pathlib, secrets, shutil, socket, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'orchestration'))
import checks  # noqa: E402  uses c_js, the same check as after a deploy

# page routes that server.py has → page file (c_js checks by file name)
PAGES = {'/': 'index.html', '/talk': 'talk.html', '/quests': 'quest.html',
         '/vault': 'vault.html', '/screen': 'screen.html'}
START_WAIT, TOTAL, STOP_RESERVE = 15, 40, 4     # stopping the child takes a bit over 3 seconds, so the work must end within TOTAL - STOP_RESERVE
BLOCKED = 'rehearsal blocked write: '
BOOT = r'''import errno, os, runpy, shutil, sys
server, scratch = sys.argv[1], os.path.realpath(sys.argv[2])
sys.argv, sys.dont_write_bytecode = [server], True
sys.path.insert(0, os.path.dirname(server))
try:
    from avalon import config, perf
    perf.PERF_FILE = f'{scratch}/perf.json'
    if os.path.isfile(config.INTEGRITY):
        shutil.copy(config.INTEGRITY, f'{scratch}/integrity.json')
    config.INTEGRITY = f'{scratch}/integrity.json'
    from avalon import security; security.INTEGRITY = config.INTEGRITY
except ImportError:
    pass
W = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
EV = dict.fromkeys('remove rmdir mkdir chmod chown truncate utime'.split(), 1) | dict.fromkeys(('rename', 'link', 'symlink'), 2)
def guard(ev, a):
    n = (1 if a[2] & W else 0) if ev == 'open' and isinstance(a[2], int) else EV.get(ev[3:], 0) if ev[:3] == 'os.' else ev == 'shutil.rmtree'
    for p in a[:n]:
        if not isinstance(p, (str, bytes)) or ev == 'os.mkdir' and os.path.isdir(p):
            continue
        full = os.path.realpath(os.fsdecode(p))
        if full != '/dev/null' and not (full + '/').startswith(scratch + '/'):
            sys.stderr.write(''' + repr(BLOCKED) + r''' + full + '\n')
            raise PermissionError(errno.EACCES, 'rehearsal: writes outside the scratch dir are blocked', full)
sys.addaudithook(guard)
runpy.run_path(server, run_name='__main__')
'''


def free_port():
    with socket.socket() as s:
        return s.bind(('127.0.0.1', 0)) or s.getsockname()[1]


def get(port, path, tok, timeout):
    """GET with a hard limit: TimeoutError if the whole answer is not here within `timeout` seconds (the timeout of urllib is only per read)."""
    box, timeout = {}, max(timeout, 0.05)
    def go():
        req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', headers={'X-Avalon-Test': tok})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                box['r'] = r.status, r.read()
        except urllib.error.HTTPError as e:
            box['r'] = e.code, b''
        except Exception as e:
            box['e'] = e
    (t := threading.Thread(target=go, daemon=True)).start()
    t.join(timeout)
    if 'r' in box:
        return box['r']
    raise box.get('e') or TimeoutError(f'no full answer within {timeout:.1f}s')


def stop(proc):
    proc.terminate()
    try:
        proc.wait(3)
    except subprocess.TimeoutExpired:
        proc.kill(), proc.wait()


def check_scripts(pages, end):
    """Write the pages to a temporary hub-web/ and let checks.c_js check them, instead of a second check. No node run lasts past `end`."""
    tmp, run = tempfile.mkdtemp(prefix='avalon-rehearse-'), checks.run
    def capped(args, timeout=30, **kw):
        if (left := end - time.monotonic()) <= 0:
            raise subprocess.TimeoutExpired(args, 0)
        return run(args, timeout=min(timeout, left), **kw)
    try:
        os.makedirs(f'{tmp}/hub-web')
        for name, body in pages.items():
            pathlib.Path(f'{tmp}/hub-web/{name}').write_bytes(body)
        with mock.patch.object(checks, 'CORE', tmp), mock.patch.object(checks, 'run', capped):
            ok, detail = checks.c_js()
        return [] if ok else detail.split('; ')
    except subprocess.TimeoutExpired:
        return [f'scripts: syntax check not finished, rehearsal hit its {TOTAL}s limit']
    finally:
        shutil.rmtree(tmp, True)


def rehearse(server):
    t0, port, tok = time.monotonic(), free_port(), secrets.token_hex(16)
    up_by, end = t0 + START_WAIT, t0 + TOTAL - STOP_RESERVE
    env = dict(os.environ, AVALON_TEST_OWNER=tok, HUB_WEB_PORT=str(port), PYTHONDONTWRITEBYTECODE='1')
    scratch, err = tempfile.mkdtemp(prefix='avalon-rehearse-run-'), tempfile.TemporaryFile()
    proc = subprocess.Popen([sys.executable, '-c', BOOT, server, scratch], cwd=os.path.dirname(server), env=env,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
    fails = []
    try:
        up = False
        while not up and proc.poll() is None and (now := time.monotonic()) < up_by:
            try:   # the whole answer must be here in time; a 200 that comes later does not count
                up = get(port, '/api/state', tok, up_by - now)[0] == 200 and time.monotonic() <= up_by
            except OSError:
                time.sleep(0.3)
        if not up:
            err.seek(0)
            tail = [l[:200] for l in err.read().decode(errors='replace').splitlines() if l.strip() and not l.startswith(BLOCKED)][-1:]
            why = f'exited with {proc.returncode}' if proc.poll() is not None else f'no 200 within {START_WAIT}s'
            return [f'/api/state: test server did not come up ({"; ".join([why] + tail)})']
        got = {}
        for path in (*PAGES, '/api/state'):
            if (left := end - time.monotonic()) <= 0:
                fails.append(f'{path}: not checked, rehearsal hit its {TOTAL}s limit')
                continue
            try:
                code, body = get(port, path, tok, min(10, left))
                bad = f'HTTP {code}' if code != 200 else None if body.strip() else 'empty body'
            except OSError as e:
                bad = f'{type(e).__name__}: {e}'
            if bad:
                fails.append(f'{path}: {bad}')
            elif path in PAGES:
                got[PAGES[path]] = body
        by_name = {n: p for p, n in PAGES.items()}
        fails += [f'{by_name.get(msg.split(":")[0], "script")}: {msg}' for msg in check_scripts(got, end)]
        return fails
    except Exception as e:      # an error in the rehearsal itself also stops the deploy
        return fails + [f'rehearsal error: {type(e).__name__}: {e}']
    finally:
        stop(proc)
        err.seek(0)
        rehearse.blocked = {l for l in err.read().decode(errors='replace').splitlines() if l.startswith(BLOCKED)}
        err.close()
        shutil.rmtree(scratch, True)


def main(argv):
    server = os.path.realpath(argv[argv.index('--server') + 1]) if '--server' in argv else os.path.join(HERE, 'server.py')
    t0 = time.monotonic()
    fails = rehearse(server)
    print('\n'.join(fails) or f'rehearsal ok: {len(PAGES)} pages + /api/state answered 200 with parsing scripts '
          f'({time.monotonic() - t0:.1f}s; {len(rehearse.blocked)} write target(s) outside the scratch dir blocked)')
    return 1 if fails else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
