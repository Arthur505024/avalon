"""One deadline per request and one cap on open connections. Both limits live here.

Long-lived routes (/screen, POST /api/action, goal-talk POST routes) use LONG_DEADLINE_S; other
requests use DEADLINE_S from the first byte through the response. A non-numeric or duplicate
Content-Length answers 400 before any credential check.
"""
import socket, threading, time
from http.server import ThreadingHTTPServer

MAX_OPEN = 48
DEADLINE_S = 60
LONG_DEADLINE_S = 8 * 3600
_OPEN = 0
_LOCK = threading.Lock()


def long_lived(command, path):
    p = (path or '').split('?', 1)[0]
    if p == '/screen' or p.startswith('/screen/'):
        return True
    return (command or '').upper() == 'POST' and (
        p == '/api/action' or (p.startswith('/api/v1/goals/') and (p.endswith('/talks') or p.endswith('/messages'))))


def seconds_for(command, path):
    return LONG_DEADLINE_S if long_lived(command, path) else DEADLINE_S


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
    try:
        conn.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def try_enter():
    global _OPEN
    with _LOCK:
        if _OPEN >= MAX_OPEN:
            return False
        _OPEN += 1
        return True


def leave():
    global _OPEN
    with _LOCK:
        _OPEN = max(0, _OPEN - 1)


def open_count():
    with _LOCK:
        return _OPEN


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
        if not try_enter():
            return _refuse(self, request)
        try:
            super().process_request(request, client_address)
        except Exception:
            leave()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            leave()


def install(handler_cls):
    """Length check and the one deadline, attached here so the handler file stays under its line cap."""
    orig_parse, orig_handle = handler_cls.parse_request, handler_cls.handle_one_request

    def parse_request(self):
        if not orig_parse(self):
            return False
        if not length_ok(self.headers):
            self.close_connection = True
            return self._send(400, b'bad content-length', 'text/plain') or False
        if long_lived(self.command, self.path):
            arm(self)
        return True

    def handle_one_request(self):
        arm(self, seconds=DEADLINE_S)
        try:
            return orig_handle(self)
        finally:
            finish(self)

    handler_cls.parse_request = parse_request
    handler_cls.handle_one_request = handle_one_request
