"""Browser sign-in of a local install (docs/security-model.md, "The site").

`avalon open` (orchestration/avalon_cli.py) stores a code here and prints a link with it; GET /open swaps the code, once and within CODE_S
seconds, for a cookie. The file holds only keyed hashes. The key is the local token, so a code or a cookie is worth nothing at another install.
Off (enabled()) in demo mode, in the private edition and behind a sign-in service."""
import contextlib
import fcntl
import hashlib
import hmac
import os
import secrets
import time
from urllib.parse import parse_qs, urlsplit

import paths
from avalon import edition
from avalon.config import PORT
from avalon.util import _write_json_atomic, read_json

CODE_S = 120
SESSION_S = 30 * 86400
COOKIE = 'avalon_session_'          # + port: browsers share cookies between the ports of one host
USER = 'owner@local'
PROXY = ('Cf-Ray', 'Cf-Connecting-Ip', 'Cdn-Loop', 'Cf-Access-Jwt-Assertion', 'X-Forwarded-For', 'X-Real-Ip', 'Forwarded')
PAGE = '''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Avalon</title><style>:root{color-scheme:dark}
body{margin:0;background:#000;color:#f0f0fa;font:15px/1.5 Barlow,"D-DIN",-apple-system,BlinkMacSystemFont,"Helvetica Neue",Arial,sans-serif}
main{max-width:62ch;margin:0 auto;padding:36px 16px}h1{margin:0 0 10px;font-size:clamp(30px,5vw,44px);line-height:1.02;text-transform:uppercase}
p{color:#a9a9b2}code{display:inline-block;padding:10px 14px;border:1px solid #2c2c2e;color:#f0f0fa;font-size:16px}</style></head>
<body><main><h1>%s</h1><p>%s Type this in a terminal on this machine:</p><p><code>avalon open%s</code></p>
<p>It opens the board with a new link. A link works once, for two minutes.</p></main></body></html>'''


def enabled():
    return (edition.INSTALLED and not edition.DEMO and not (paths.get('ACCESS_TEAM') or paths.get('ACCESS_AUD'))
            and urlsplit(paths.get('ORIGIN')).hostname in (None, '127.0.0.1', 'localhost'))


# ---------- codes and sessions ----------

def _file():
    return os.path.join(paths.get('STATE'), 'browser-sessions.json')


def _hash(value):
    return hmac.new(paths.local_token(check=False).encode(), value.encode(), hashlib.sha256).hexdigest()


def _load(now):
    """{kind: {hash: end}}, without what is over (or, after a change of the clock, lies too far ahead)."""
    d = read_json(_file())
    return {kind: {h: end for h, end in ((d or {}).get(kind) or {}).items() if now < end <= now + most}
            for kind, most in (('codes', CODE_S), ('sessions', SESSION_S))}


@contextlib.contextmanager
def _change(now=None):
    """The stored state and the time, to change under the lock. The clock is read after the wait for the lock: with an earlier time, _load would
    drop what another process stored meanwhile as too far ahead."""
    os.makedirs(paths.get('STATE'), mode=0o700, exist_ok=True)
    with open(os.open(_file() + '.lock', os.O_WRONLY | os.O_CREAT, 0o600), 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = time.time() if now is None else now
        d = _load(now)
        yield d, now
        _write_json_atomic(_file(), d)


def new_code(now=None):
    code = secrets.token_urlsafe(32)
    with _change(now) as (d, now):
        d['codes'][_hash(code)] = now + CODE_S
    return code


def redeem(code, now=None):
    """The value for the cookie, or None when the code is unknown, used or too old."""
    value = secrets.token_urlsafe(32)
    with _change(now) as (d, now):
        if d['codes'].pop(_hash(code), None) is None:
            return None
        d['sessions'][_hash(value)] = now + SESSION_S
    return value


def revoke():
    with _change() as (d, _):
        d['codes'], d['sessions'] = {}, {}


# ---------- requests ----------

def _direct(handler):
    """From this machine, not through a proxy, and to a name of this machine (a foreign page can point its own name here)."""
    return (handler.client_address[0] == '127.0.0.1' and not any(handler.headers.get(h) for h in PROXY)
            and (handler.headers.get('Host') or '').lower() in (f'127.0.0.1:{PORT}', f'localhost:{PORT}'))


def _same_account(handler):
    """False when Linux says that the program at the other end is not of this account or root: other accounts can see a link on the command
    line of the browser, and get the cookie if the owner opens a port of theirs. True where the system does not tell (macOS)."""
    ends = [f':{handler.client_address[1]:04X}', f':{PORT:04X}']
    for table in ('/proc/net/tcp', '/proc/net/tcp6'):
        try:
            with open(table) as f:
                rows = [line.split() for line in f][1:]
        except OSError:
            continue
        for r in rows:
            if [r[1][-5:], r[2][-5:]] == ends:
                return r[3] == '01' and int(r[7]) in (os.getuid(), 0)      # 01 = connected; a closed one no longer names its account
    return True


def signed_in(handler):
    cookies = (c.strip().partition('=') for c in (handler.headers.get('Cookie') or '').split(';'))
    values = [v for name, _, v in cookies if name.startswith(COOKIE)]
    if not values or not enabled() or not _direct(handler):
        return False
    try:
        known = _load(time.time())['sessions']
        return any(_hash(v) in known for v in values) and _same_account(handler)
    except (OSError, ValueError):
        return False


def wants_page(handler):
    return 'text/html' in (handler.headers.get('Accept') or '') and handler.command == 'GET' and enabled()


def page(handler, title='Open the board', text='This browser is not signed in to Avalon.'):
    handler.send_response(401)
    for name, value in (('Content-Type', 'text/html; charset=utf-8'), ('Cache-Control', 'no-store'), ('X-Content-Type-Options', 'nosniff'),
                        ('Referrer-Policy', 'no-referrer'), ('X-Frame-Options', 'DENY'),
                        ('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'")):
        handler.send_header(name, value)
    handler.end_headers()
    handler.wfile.write((PAGE % (title, text, '' if PORT == 8790 else f' --port {PORT}')).encode())


def open_link(handler, query):
    """GET /open?code=…: the cookie and the way to the board, so the code leaves the address bar at once."""
    if not _direct(handler):
        return handler._send(403, b'forbidden', 'text/plain')
    code = parse_qs(query).get('code', [''])[0]
    value = redeem(code) if code and _same_account(handler) else None
    if not value and not signed_in(handler):
        return page(handler, 'This link is over', 'It was used already, or it is older than two minutes.') if code else page(handler)
    handler.send_response(303)
    handler.send_header('Location', '/quests')
    if value:
        handler.send_header('Set-Cookie', f'{COOKIE}{PORT}={value}; Path=/; HttpOnly; SameSite=Strict')
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('Referrer-Policy', 'no-referrer')
    handler.send_header('Content-Length', '0')
    handler.end_headers()
