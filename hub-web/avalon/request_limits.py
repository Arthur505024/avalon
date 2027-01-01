"""One deadline per request and one cap on open connections. Both limits live here.

A connection has HEADER_S to send its complete headers, and a request DEADLINE_S from the start through the
response. Only after its identity was accepted do long-lived routes (/screen, POST /api/action, goal-talk POST
routes) get LONG_DEADLINE_S and an upload UPLOAD_DEADLINE_S. When MAX_OPEN connections are open, the oldest one
without an accepted identity makes room, so other accounts of this host cannot fill the site by holding connections.
One whose identity is being checked (the sign-in keys may have to be fetched) is spared, for at most half of the places.
A request that lost its connection before its identity was accepted, or whose body is incomplete, is dropped and does nothing.
A non-numeric or duplicate Content-Length answers 400 before any credential check.
"""
import functools, socket, threading, time, weakref
from http.server import ThreadingHTTPServer

from avalon import api_tokens

MAX_OPEN = 48
HEADER_S = 10
DEADLINE_S = 60
UPLOAD_DEADLINE_S = 600
LONG_DEADLINE_S = 8 * 3600
NEW, CHECKING, ACCEPTED = 'new', 'checking', 'accepted'
_OPEN = {}                      # connection -> how far its identity is; oldest first
_GONE = weakref.WeakSet()       # connections closed from here: nobody would read an answer
_LOCK = threading.Lock()
_HERE = threading.local()       # .handler: the one whose request this thread answers


class Gone(ConnectionError):
    """The client cannot get an answer, or did not send the whole body: the request must not be carried out."""


class _WholeBody:
    """rfile whose read(n) never passes on a part of the n bytes as if it were all."""

    def __init__(self, rfile):
        self._rfile = rfile

    def __getattr__(self, name):
        return getattr(self._rfile, name)

    def read(self, n=-1):
        data = self._rfile.read(n)
        if n is not None and len(data) < n:
            raise Gone('the connection ended inside the body')
        return data


def long_lived(command, path):
    p = (path or '').split('?', 1)[0]
    if p == '/screen' or p.startswith('/screen/'):
        return True
    return (command or '').upper() == 'POST' and (
        p == '/api/action' or (p.startswith('/api/v1/goals/') and (p.endswith('/talks') or p.endswith('/messages'))))


def seconds_for(command, path):
    if long_lived(command, path):
        return LONG_DEADLINE_S
    upload = (command or '').upper() == 'POST' and (path or '').split('?', 1)[0] == '/api/upload'
    return UPLOAD_DEADLINE_S if upload else DEADLINE_S


def length_ok(headers):
    if headers is None:
        return True
    vals = headers.get_all('Content-Length') if hasattr(headers, 'get_all') else (
        [headers['Content-Length']] if 'Content-Length' in headers else [])
    if not vals:
        return True
    if len(vals) != 1 or not isinstance(vals[0], str):
        return False
    v = vals[0].strip()
    return bool(v) and v.isascii() and v.isdigit()


def arm(handler, now=None, seconds=None):
    """Start this request's single deadline. now is injectable so tests do not read the clock."""
    finish(handler)
    now = time.monotonic() if now is None else now
    sec = seconds_for(getattr(handler, 'command', ''), getattr(handler, 'path', '')) if seconds is None else seconds
    handler._avalon_deadline = now + sec
    conn = getattr(handler, 'connection', None)
    if not hasattr(conn, 'shutdown'):
        handler._avalon_timer = None
        return
    timer = threading.Timer(sec, _cut, args=(conn,))
    timer.daemon = True
    timer.start()
    handler._avalon_timer = timer


def finish(handler):
    timer = getattr(handler, '_avalon_timer', None)
    if timer is not None:
        timer.cancel()
        handler._avalon_timer = None


def _cut(conn):
    with _LOCK:
        _GONE.add(conn)
    try:
        conn.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def try_enter(conn):
    """Count conn in. At the cap the oldest connection without an accepted identity is closed for it; False when there is none.
    Those being checked come last, and the first MAX_OPEN // 2 of them stay: made-up credentials cannot hold every place."""
    with _LOCK:
        oldest = None
        if len(_OPEN) >= MAX_OPEN:
            checking = [c for c, state in _OPEN.items() if state == CHECKING]
            oldest = next((c for c, state in _OPEN.items() if state == NEW), None) or next(iter(checking[MAX_OPEN // 2:]), None)
            if oldest is None:
                return False
            del _OPEN[oldest]
            _GONE.add(oldest)
        _OPEN[conn] = NEW
    if oldest is not None:
        _cut(oldest)            # its thread reads the end of the connection and stops
    return True


def leave(conn):
    with _LOCK:
        _OPEN.pop(conn, None)


def open_count():
    with _LOCK:
        return len(_OPEN)


def _move(old, new):
    conn = getattr(getattr(_HERE, 'handler', None), 'connection', None)
    with _LOCK:
        if _OPEN.get(conn) == old:
            _OPEN[conn] = new


def _checks(fn, good):
    """fn checks an identity: its connection is CHECKING meanwhile, and goes on as accepted when good(result)."""
    @functools.wraps(fn)
    def run(*args, **kwargs):
        _move(NEW, CHECKING)
        ok = False
        try:
            got = fn(*args, **kwargs)
            ok = good(got)
        finally:
            if not ok:
                _move(CHECKING, NEW)
        if ok:
            accepted()
        return got
    return run


def accepted():
    """The identity of the request that this thread answers was accepted: it keeps its place, and a long route gets its time from now.
    Raises Gone when the connection was closed meanwhile, so that nothing is done that the client never hears of."""
    handler = getattr(_HERE, 'handler', None)
    if handler is None:
        return
    with _LOCK:
        conn = getattr(handler, 'connection', None)
        if conn is not None and conn in _GONE:
            raise Gone('closed before the identity was accepted')
        if conn in _OPEN:
            _OPEN[conn] = ACCEPTED
    seconds = seconds_for(handler.command, handler.path)
    if seconds != DEADLINE_S:
        arm(handler)
    if seconds == UPLOAD_DEADLINE_S and hasattr(conn, 'settimeout'):
        conn.settimeout(seconds)        # a pause of a slow phone is no end: only the deadline ends an upload


def _refuse(server, request):
    try:
        request.settimeout(1)
        request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nContent-Length: 8\r\nConnection: close\r\n\r\ntoo many')
    except OSError:
        pass
    server.shutdown_request(request)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def process_request(self, request, client_address):
        if not try_enter(request):
            return _refuse(self, request)
        try:
            super().process_request(request, client_address)
        except Exception:
            leave(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            leave(request)


def install(handler_cls):
    """Length check, deadlines and the mark for an accepted identity, attached here so the handler file stays under its line cap."""
    orig_parse, orig_handle = handler_cls.parse_request, handler_cls.handle_one_request

    def parse_request(self):
        good, spent = orig_parse(self), time.monotonic() - self._avalon_start
        if not good:
            return False
        if spent >= min(HEADER_S, DEADLINE_S):      # cut while reading: the headers may be only a part of what was sent
            self.close_connection = True
            return False
        if not length_ok(self.headers):
            self.close_connection = True
            return self._send(400, b'bad content-length', 'text/plain') or False
        arm(self, seconds=DEADLINE_S - spent)
        if not isinstance(self.rfile, _WholeBody):
            self.rfile = _WholeBody(self.rfile)
        return True

    def handle_one_request(self):
        self._avalon_start, _HERE.handler = time.monotonic(), self
        arm(self, seconds=min(HEADER_S, DEADLINE_S))
        try:
            return orig_handle(self)
        except Gone:
            self.close_connection = True
        finally:
            _HERE.handler = None
            finish(self)

    handler_cls.parse_request = parse_request
    handler_cls.handle_one_request = handle_one_request
    handler_cls.who = _checks(handler_cls.who, lambda got: got[1])
    api_tokens.use = _checks(api_tokens.use, lambda got: got[0])      # an API token is the other way to prove who asks
