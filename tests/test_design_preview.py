import _util  # noqa: F401  replaces HOME first
import io
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import server
from avalon import design_preview, request_limits

PROTO = (b'<!doctype html><html><head>\n'
         b'<link rel="preconnect" href="https://fonts.googleapis.com">\n'
         b'<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Barlow:wght@400;700&display=swap">\n'
         b'<style>body{font-family:Barlow}</style></head><body><script>console.log(1)</script></body></html>')


class DesignPreviewTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = os.path.realpath(tmp.name)
        self.root = os.path.join(self.base, 'design', 'proposals')
        for sub in ('topic/prototypes/history', 'topic/reviews'):
            os.makedirs(os.path.join(self.root, sub))
        self.write('topic/prototypes/a.html', b'<html><head></head><body><script>x()</script></body></html>')
        self.write('topic/prototypes/a.txt', b'nope')
        self.write('topic/prototypes/history/old.html', b'<p>old</p>')
        self.write('topic/reviews/r.html', PROTO)
        with open(os.path.join(self.base, 'secret.html'), 'w') as f:
            f.write('outside')
        os.symlink(os.path.join(self.base, 'secret.html'), os.path.join(self.root, 'topic/prototypes/link.html'))
        p = patch.object(design_preview, 'ROOT', self.root)
        p.start()
        self.addCleanup(p.stop)

    def write(self, rel, data):
        with open(os.path.join(self.root, rel), 'wb') as f:
            f.write(data)

    def get(self, path, user='owner@example.com'):
        h = object.__new__(server.Handler)
        h.request_version, h.close_connection, h.path, h.headers = 'HTTP/1.1', False, path, {}
        h.log_request = Mock()
        h.wfile = io.BytesIO()
        h.who = lambda: (user, user is not None)
        h.do_GET()
        head, body = h.wfile.getvalue().split(b'\r\n\r\n', 1)
        return int(head.split(b' ')[1]), head, body

    def test_index_lists_prototypes_history_last(self):
        os.utime(os.path.join(self.root, 'topic/prototypes/history/old.html'), (2e9, 2e9))
        code, head, body = self.get('/design')
        self.assertEqual(code, 200)
        self.assert_sandboxed(head)
        self.assertIn(b'system-ui', body)
        self.assertNotIn(b'woff', body)
        self.assertIn(b'href="/design/topic/prototypes/a.html"', body)
        self.assertIn(b'href="/design/topic/reviews/r.html"', body)
        self.assertNotIn(b'a.txt', body)
        self.assertNotIn(b'link.html', body)
        self.assertGreater(body.index(b'history/old.html'), body.index(b'prototypes/a.html'))

    def assert_sandboxed(self, head):
        lines = [ln for ln in head.split(b'\r\n') if ln.lower().startswith(b'content-security-policy:')]
        self.assertEqual(lines, [b'Content-Security-Policy: ' + design_preview.CSP.encode()])
        self.assertNotIn(b'allow-same-origin', head)
        self.assertNotIn(b"script-src", head)
        self.assertNotIn(b'nonce-', head)
        self.assertIn(b'X-Content-Type-Options: nosniff', head)

    def test_serves_file_with_nonce(self):
        """The site's nonce is no longer added: the sandbox replaces it, and the file is sent unchanged."""
        raw = b'<html><head></head><body><script>x()</script></body></html>'
        code, head, body = self.get('/design/topic/prototypes/a.html')
        self.assertEqual(code, 200)
        self.assert_sandboxed(head)
        self.assertEqual(body, raw)
        self.assertEqual(self.get('/design/topic/prototypes/history/old.html')[2], b'<p>old</p>')

    def test_google_fonts_swapped_for_site_barlow(self):
        """The swap is now to a system font: a sandboxed page cannot load the site's Barlow."""
        code, head, body = self.get('/design/topic/reviews/r.html')
        self.assertEqual(code, 200)
        self.assert_sandboxed(head)
        self.assertNotIn(b'googleapis', body)
        self.assertNotIn(b'gstatic', body)
        self.assertNotIn(b'woff', body)
        self.assertIn(b'<style>body{font-family:system-ui,sans-serif}</style>', body)
        self.assertIn(b'<style>body{font-family:Barlow}</style>', body)
        self.assertIn(b'<script>console.log(1)</script>', body)

    def test_local_and_signed_out_refused(self):
        self.assertEqual(self.get('/design', user='local')[0], 403)
        self.assertEqual(self.get('/design/topic/prototypes/a.html', user=None)[0], 403)

    def test_escapes_are_404(self):
        for p in ('/design/../../orchestration/policy.json', '/design/x/prototypes/a.txt', '/design/topic/prototypes/a.txt',
                  '/design/topic/prototypes/link.html', '/design/topic/prototypes/%2e%2e/%2e%2e/%2e%2e/secret.html',
                  '/design/topic/other/a.html', '/design/topic/prototypes/missing.html', '/design/topic//prototypes/a.html'):
            self.assertEqual(self.get(p)[0], 404, p)

    def wire(self, path):
        """One real HTTP response: the headers a browser would enforce."""
        srv = request_limits.Server(('127.0.0.1', 0), server.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        raw = f'GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n'.encode()
        with patch.object(server.Handler, 'who', lambda self: ('owner@example.com', True)):
            with socket.create_connection(('127.0.0.1', port), 5) as s:
                s.settimeout(5)
                s.sendall(raw)
                data = b''
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    data += chunk
        head, body = data.split(b'\r\n\r\n', 1)
        return int(head.split()[1]), head, body

    def test_owner_action_in_a_mockup_is_stopped_by_the_response_headers(self):
        attack = (
            b'<!doctype html><html><head><title>m</title></head><body>\n'
            b'<a href="#part">here</a>\n'
            b'<a href="/design/topic/prototypes/a.html">other</a>\n'
            b'<script>\n'
            b'try { localStorage.setItem("k","1"); } catch (e) {}\n'
            b'fetch("/api/action", {method:"POST"});\n'
            b'</script>\n</body></html>'
        )
        self.write('topic/prototypes/attack.html', attack)
        code, head, body = self.wire('/design/topic/prototypes/attack.html')
        self.assertEqual(code, 200)
        self.assert_sandboxed(head)
        self.assertEqual(body, attack)   # the call stays in the page; the sandbox is what refuses it
        self.assertIn(b'fetch("/api/action"', body)
        self.assertIn(b'href="#part"', body)
        self.assertIn(b'href="/design/topic/prototypes/a.html"', body)
        self.assertIn(b'localStorage', body)
        self.assertIn(b'catch', body)
        code, head, body = self.wire('/design/')
        self.assertEqual(code, 200)
        self.assert_sandboxed(head)
        self.assertIn(b'href="/design/topic/prototypes/a.html"', body)

    @_util.skipUnless('design/proposals')
    def test_current_mockups_keep_scripts_links_and_a_soft_storage_failure(self):
        real = os.path.join(_util.CORE, 'design', 'proposals')
        with patch.object(design_preview, 'ROOT', real):
            store = link = hashed = None
            for topic, sub, name, _mtime in design_preview.entries(real):
                rel = f'{topic}/{sub}/{name}'
                fp = design_preview.resolve(rel)
                if not fp:
                    continue
                raw = Path(fp).read_bytes()
                if store is None and b'localStorage' in raw and b'catch' in raw:
                    store = (rel, raw)
                if link is None and b'href="/design/' in raw and b'<script' in raw.lower():
                    link = (rel, raw)
                if hashed is None and b'href="#' in raw:
                    hashed = (rel, raw)
                if store and link and hashed:
                    break
            self.assertIsNotNone(store)
            self.assertIsNotNone(link)
            for item in (store, link, hashed):
                if not item:
                    continue
                rel, raw = item
                code, head, body = self.wire('/design/' + rel)
                self.assertEqual(code, 200, rel)
                self.assert_sandboxed(head)
                if b'fonts.googleapis.com' in raw or b'fonts.gstatic.com' in raw:
                    self.assertNotIn(b'fonts.googleapis.com', body)
                    self.assertNotIn(b'fonts.gstatic.com', body)
                    self.assertIn(b'font-family:system-ui,sans-serif', body)
                else:
                    self.assertEqual(body, raw)
                self.assertGreaterEqual(body.lower().count(b'<script'), raw.lower().count(b'<script'))
                if b'href="/design/' in raw:
                    self.assertIn(b'href="/design/', body)
                if b'href="#' in raw:
                    self.assertIn(b'href="#', body)
                if b'localStorage' in raw:
                    self.assertIn(b'localStorage', body)
                    self.assertIn(b'catch', body)


class TestQuestMarkup(unittest.TestCase):
    """Stage text is escaped, and a confirm link is a link only for http, https, and /design/."""

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_stage_label_and_confirm_links(self):
        page = Path(_util.CORE, 'hub-web/quest.html').read_bytes()
        self.assertLessEqual(len(page.splitlines()), 1865)
        text = page.decode()
        stage = next(row for row in text.splitlines() if 'stageWord =' in row)
        row = next(row for row in text.splitlines() if 'shotList = ' in row)
        shot = row[row.index('shotList = ') + len('shotList = '):row.index(', screenshotsOf')]
        js = r"""
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, ch => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[ch]));
""" + stage + '\nconst shotList = ' + shot + r""";
const nasty = stageLabel('test', {reason: 'test \u00b7 <img src=x onerror=alert(1)>'});
if (nasty.indexOf('<') !== -1 || nasty.indexOf('&lt;img') === -1) { console.error('stage', nasty); process.exit(1); }
if (stageLabel('test', {reason: 'test \u00b7 CI'}) !== 'test \u00b7 CI') { console.error('plain'); process.exit(1); }
const html = shotList(['/design/look.html', 'https://example.test/a.png', 'http://example.test/b.png', 'javascript:alert(1)', 'data:text/html,hi', 'HTTPS://example.test/a', '/quests']);
const want = ['href="/design/look.html"', 'href="https://example.test/a.png"', 'href="http://example.test/b.png"'];
for (const w of want) if (!html.includes(w)) { console.error('missing', w, html); process.exit(1); }
for (const bad of ['javascript:', 'data:', 'HTTPS:', '/quests']) {
  if (html.includes('href="' + bad)) { console.error('linked', bad, html); process.exit(1); }
}
if (!html.includes('>javascript:alert(1)<') || !html.includes('>HTTPS://example.test/a<')) { console.error(html); process.exit(1); }
console.log('ok');
"""
        got = subprocess.run(['node', '-e', js], capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(got.stdout.strip(), 'ok')


BROWSER_DRIVER = r"""
const { chromium } = require('playwright');
const [base, attackUrl, realJson] = process.argv.slice(2);
const realUrls = JSON.parse(realJson);
(async () => {
  const browser = await chromium.launch();
  const ctx = await browser.newContext();
  await ctx.addCookies([{ name: 'CF_Authorization', value: 'ok', url: base }]);
  const page = await ctx.newPage();
  const errors = [];
  page.on('pageerror', e => errors.push(e.message));

  await page.goto(base + attackUrl);
  const attack = await page.evaluate(async () => {
    let storageDenied = false;
    try { localStorage.setItem('k', '1'); } catch (e) { storageDenied = true; }
    let preflightErr = null;
    try {
      const r = await fetch('/api/action', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Avalon': '1' },
        body: JSON.stringify({ action: 'api.toggle' }),
      });
      preflightErr = 'status:' + r.status;
    } catch (e) { preflightErr = e.name; }
    let simpleStatus = null;
    try {
      const r = await fetch('/api/action', { method: 'POST', body: JSON.stringify({ action: 'api.toggle' }) });
      simpleStatus = r.status;
    } catch (e) { simpleStatus = e.name; }
    location.hash = '#part';
    return { origin: window.origin, storageDenied, preflightErr, simpleStatus, hash: location.hash, ran: !!window.__ran };
  });
  await page.locator('a[href="/design/topic/prototypes/a.html"]').click();
  await page.waitForLoadState('load');
  const linked = new URL(page.url()).pathname;

  const realErrors = {};
  for (const u of realUrls) {
    errors.length = 0;
    await page.goto(base + u);
    const hasText = await page.evaluate(() => (document.body ? document.body.innerText.trim().length : 0) > 0);
    if (errors.length || !hasText) realErrors[u] = { errors: [...errors], hasText };
  }
  await browser.close();
  console.log(JSON.stringify({ attack, linked, realErrors }));
})().catch(e => { console.log(JSON.stringify({ fail: String(e.stack || e.message || e) })); process.exit(0); });
"""


class DesignPreviewInBrowser(unittest.TestCase):
    """Real browser proof: sandboxed mockups cannot call owner actions, and present mockups still work."""

    def test_browser_refuses_owner_action_and_opens_real_mockups(self):
        import json
        import test_quest_board_layout as qb
        if not qb.NODE:
            self.skipTest('node is not installed')
        tmp = tempfile.mkdtemp(prefix='design-preview-')
        self.addCleanup(shutil.rmtree, tmp, True)
        root = os.path.join(tmp, 'proposals')
        os.makedirs(os.path.join(root, 'topic/prototypes'), exist_ok=True)
        with open(os.path.join(root, 'topic/prototypes/a.html'), 'wb') as f:
            f.write(b'<!doctype html><html><body><p>target</p></body></html>')
        with open(os.path.join(root, 'topic/prototypes/attack.html'), 'wb') as f:
            f.write(b'<!doctype html><html><body><a href="#part">h</a>'
                    b'<a href="/design/topic/prototypes/a.html">next</a>'
                    b'<script>window.__ran = 1;</script></body></html>')
        driver = os.path.join(tmp, 'driver.js')
        with open(driver, 'w') as f:
            f.write(BROWSER_DRIVER)

        real_root = os.path.join(_util.CORE, 'design', 'proposals')
        picked = []
        for topic, sub, name, _m in design_preview.entries(real_root):
            rel = f'{topic}/{sub}/{name}'
            fp = design_preview.resolve(rel, real_root)
            raw = Path(fp).read_bytes() if fp else b''
            if any(k in raw for k in (b'localStorage', b'sessionStorage', b'href="/design/', b'href="#')):
                picked.append('/design/' + rel)
                if len(picked) >= 3:
                    break

        actions_called = []
        orig_resolve = design_preview.resolve

        def resolve_both(rel, r=None):
            return orig_resolve(rel, root) or orig_resolve(rel, real_root)

        def cookie_who(handler):
            if 'CF_Authorization=ok' in (handler.headers.get('Cookie') or ''):
                return ('owner@example.com', True)
            return (server.NEED_LOCAL_TOKEN, False)

        srv = request_limits.Server(('127.0.0.1', 0), server.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        base = f'http://127.0.0.1:{port}'
        env = dict(os.environ, NODE_PATH=os.environ.get('NODE_PATH', f'{qb.TOOLS}/node_modules'),
                   PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH', f'{qb.TOOLS}/ms-playwright'))
        with patch.object(server, 'PORT', port), \
             patch.object(server.Handler, 'who', cookie_who), \
             patch.object(design_preview, 'resolve', resolve_both), \
             patch.dict(server.ACTIONS, {'api.toggle': lambda u, b: actions_called.append((u, b)) or ('ok', {})}):
            stdout, stderr = _util.browser_output(_util.browser_popen(
                [qb.NODE, driver, base, '/design/topic/prototypes/attack.html', json.dumps(picked)], env=env))
        try:
            out = json.loads(stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            out = {'fail': stderr or stdout}
        if out.get('fail') and any(m in out['fail'].lower() for m in qb.SKIP):
            self.skipTest('browser cannot start here: ' + out['fail'][:200])
        self.assertNotIn('fail', out, out.get('fail'))
        self.assertEqual(actions_called, [])
        self.assertEqual(out['attack']['origin'], 'null')
        self.assertTrue(out['attack']['storageDenied'])
        self.assertTrue(out['attack']['ran'])
        self.assertEqual(out['attack']['hash'], '#part')
        self.assertEqual(out['attack']['preflightErr'], 'TypeError')
        self.assertNotEqual(out['attack']['simpleStatus'], 200)
        self.assertEqual(out['linked'], '/design/topic/prototypes/a.html')
        self.assertEqual(out['realErrors'], {})


if __name__ == '__main__':
    unittest.main()
