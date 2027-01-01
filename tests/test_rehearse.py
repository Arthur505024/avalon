"""hub-web/rehearse.py checks every page on a free port before a deploy. A fake server.py here: no real site, the live port is not used."""
import _util
import contextlib, io, os, shutil, subprocess, sys, tempfile, time, types, unittest
from unittest import mock

sys.path.insert(0, f'{_util.CORE}/hub-web')
import checks
import rehearse

FAKE = r'''import contextlib, os, signal, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
mode = os.environ['FAKE_MODE']
with contextlib.suppress(PermissionError):  # 預演的稽核掛鉤要擋下暫存資料夾以外的寫入
    open(os.environ['FAKE_PROBE'], 'w').close()
assert os.environ['HUB_WEB_PORT'] != '8790' and len(os.environ['AVALON_TEST_OWNER']) >= 24
if mode == 'never':                       # 起不來,而且不理 SIGTERM:要靠 kill 收掉
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    while True:
        time.sleep(1)
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if mode == 'late' and self.path == '/api/state':   # 開始回應了,但第 3 秒才回完(期限 1.2 秒)
            time.sleep(3)
        if mode == '500' and self.path == '/talk':
            self.send_response(500); self.end_headers(); return
        js = 'let a = ;' if mode == 'badjs' and self.path == '/quests' else 'let a = 1;'
        body = (b'{"agents": []}' if self.path == '/api/state' else f'<html><script>{js}</script></html>'.encode())
        self.send_response(200); self.end_headers(); self.wfile.write(body)
    log_message = lambda *a: None
HTTPServer(('127.0.0.1', int(os.environ['HUB_WEB_PORT'])), H).serve_forever()
'''


class Rehearse(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.server, self.probe = f'{self.tmp}/server.py', f'{self.tmp}/probe'
        open(self.server, 'w').write(FAKE)

    def run_mode(self, mode, want, total=40, start_wait=2):
        out, procs = io.StringIO(), []

        class Spy(subprocess.Popen):      # the test server: its 3 s grace after SIGTERM shortened to 0.3 s; the kill is still required
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                procs.append(self)

            def wait(self, timeout=None):
                short = self is procs[0] and timeout is not None      # only the server; node syntax checks keep their own limits
                return super().wait(min(timeout, 0.3) if short else timeout)

        # ask the starting server every 0.03 s instead of every 0.3 s; the deadlines use the real clock
        clock = types.SimpleNamespace(monotonic=time.monotonic, sleep=lambda s: time.sleep(min(s, 0.03)))
        with mock.patch.object(rehearse, 'time', clock), mock.patch.dict(os.environ, FAKE_MODE=mode, FAKE_PROBE=self.probe), mock.patch.object(rehearse, 'TOTAL', total), \
                mock.patch.object(subprocess, 'Popen', Spy), mock.patch.object(rehearse, 'START_WAIT', start_wait), contextlib.redirect_stdout(out):
            code = rehearse.main(['--server', self.server])
        with self.assertRaises(ProcessLookupError, msg='test server still running'):
            os.kill(procs[0].pid, 0)
        self.assertEqual(code, want, out.getvalue())
        return out.getvalue()

    @unittest.skipUnless(shutil.which(checks.NODE) or shutil.which('node'), 'node is not installed')
    def test_all_pages_ok(self):
        out = self.run_mode('ok', 0)
        self.assertIn('rehearsal ok', out)
        self.assertFalse(os.path.exists(self.probe))
        self.assertIn('1 write target(s)', out)

    @unittest.skipUnless(shutil.which(checks.NODE) or shutil.which('node'), 'node is not installed')
    def test_page_500_names_the_page(self):
        out = self.run_mode('500', 1)
        self.assertEqual(out.strip().splitlines(), ['/talk: HTTP 500'])

    @unittest.skipUnless(shutil.which(checks.NODE) or shutil.which('node'), 'node is not installed')
    def test_broken_inline_script(self):
        out = self.run_mode('badjs', 1)
        self.assertIn('/quests: quest.html', out)

    def test_server_never_up(self):
        t0 = time.monotonic()
        out = self.run_mode('never', 1, start_wait=1)    # it never answers: one second of waiting shows it as well as two
        self.assertIn('did not come up', out)
        self.assertLess(time.monotonic() - t0, 8)

    def test_late_answer_does_not_count(self):
        out = self.run_mode('late', 1, start_wait=1.2)
        self.assertIn('did not come up', out)

    def test_slow_syntax_check_stays_inside_total_limit(self):
        open(node := f'{self.tmp}/node', 'w').write('#!/bin/sh\nsleep 60\n')
        os.chmod(node, 0o755)
        t0 = time.monotonic()
        with mock.patch.object(checks, 'NODE', node):
            out = self.run_mode('ok', 1, total=5.5)
        self.assertIn('limit', out)
        self.assertLess(time.monotonic() - t0, 6)

    def test_pages_match_server_routes(self):
        src = open(f'{_util.CORE}/hub-web/server.py', encoding='utf-8').read()
        for path, name in rehearse.PAGES.items():
            self.assertIn(f"'{name}'", src, path)
        self.assertNotIn('/tasks', rehearse.PAGES)      # the old Tasks page is gone; /tasks only redirects


if __name__ == '__main__':
    unittest.main()
