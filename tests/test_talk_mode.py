"""Talk (hub-web/talk.html) in a real browser with made-up sessions: "Can edit files" belongs to the session it was chosen for.
Looking at such a session does not hand the right on to the next new one, and a reload keeps the mode of the open session.
The list of sessions can be older than the session: it does not decide the mode, and nothing is sent before the mode is known."""
import _util
import json, os, shutil, tempfile, unittest

import paths

NODE = next((p for p in (os.path.join(os.path.expanduser(paths.DEFAULTS['OWNER_HOME']), '.local/node/bin/node'),) if os.path.exists(p)), None) or shutil.which('node')
TOOLS = os.path.join(paths.DEFAULTS['ROOT'], 'tools', 'browser')
SKIP = ('sandbox', 'operation not permitted', 'eperm', 'eacces', 'namespace', 'permission denied', "executable doesn't exist",
        'cannot find module', 'requires node.js')
DRIVER = r'''
const { chromium } = require('playwright'), fs = require('fs');
const html = fs.readFileSync(process.argv[2], 'utf8'), now = 1800000000, posts = [], errors = []; let holdState = null, holdThread = null, accept = false;
const state = {now, site_host: 'site.test', core_dir: '/core', agents: [{account: 'hub', agent: 'hub', label: 'avalon', project: '/core', providers: []}],
  roster: {agents: [{agent: 'claude', label: 'Claude', ready: true, models: []}]}};
const session = {thread: 'edit0001', env: 'hub', env_name: 'avalon', status: 'done', ts: now - 60, title: 'An old edit', provider: 'claude', origin: 'you', archived: false, mode: 'work', can_continue: true};
const message = {id: 'm1', thread: 'edit0001', provider: 'claude', model: '', mode: 'work', status: 'done', ts: now - 60, seconds: 3, prompt: 'q', reply: 'done', env: 'hub', conv: 'c'};
(async () => {
  const browser = await chromium.launch(), page = await browser.newPage(), out = {}; await page.clock.setFixedTime(now * 1000);
  page.on('pageerror', e => errors.push(e.message));
  await page.route('**/*', async route => {
    const req = route.request(), u = new URL(req.url()), json = o => route.fulfill({contentType: 'application/json', body: JSON.stringify(o)});
    if (u.pathname === '/talk') return route.fulfill({contentType: 'text/html', body: html});
    if (u.pathname === '/api/state') { await holdState; return json(state); }
    if (u.pathname === '/api/me') return json({user: 'owner', can_write: true});
    if (u.pathname === '/api/talk' && u.searchParams.get('thread')) await holdThread;
    if (u.pathname === '/api/talk') return json(u.searchParams.get('thread') ? {messages: [message]} : {sessions: [session]});
    if (u.pathname === '/api/action') { posts.push(JSON.parse(req.postData())); return json(accept ? {ok: true, msg: '', detail: {thread: 'edit0001'}} : {ok: false, msg: 'not now'}); }
    return route.fulfill({status: 404, body: ''});
  });
  const mode = () => page.locator('#seg-mode .on').getAttribute('data-mode');
  await page.goto('http://site.test/talk'); await page.locator('[data-thread="edit0001"]').click(); await page.waitForSelector('.turn');
  out.opened = await mode();
  await page.reload(); await page.waitForSelector('.turn'); out.reloaded = await mode();
  await page.locator('#btn-new').click(); out.fresh = await mode();
  await page.locator('#tk-msg').fill('What does this do?'); await page.locator('#tk-send').click(); await page.waitForFunction(() => document.getElementById('toast').textContent);
  out.sent = posts[0].mode;
  await page.locator('#seg-mode [data-mode="work"]').click(); out.chosen = await mode();
  // Reload while the start page state is still on its way: nothing can go out in the wrong mode
  let release, releaseThread; holdState = new Promise(r => { release = r; }); holdThread = new Promise(r => { releaseThread = r; });
  await page.evaluate(() => { location.hash = '#t=edit0001'; }); await page.reload(); await page.waitForFunction(() => meReady && sessions.length);
  out.early = [await page.locator('#tk-msg').isDisabled(), await page.locator('#tk-send').isDisabled()];
  release(); await page.waitForFunction(() => stateReady); out.waiting = await page.locator('#tk-send').isDisabled();
  releaseThread(); await page.waitForSelector('.turn'); out.ready = [await mode(), await page.locator('#tk-send').isDisabled()];
  // Switched to read only and sent: the list still says "work" (session.mode is not changed here)
  accept = true; message.mode = 'read'; await page.locator('#seg-mode [data-mode="read"]').click();
  for (const text of ['one', 'two']) { const n = posts.length; await page.locator('#tk-msg').fill(text); await page.locator('#tk-send').click();
    await page.waitForFunction(() => !sending && messages.length && !document.getElementById('tk-msg').value); out['after_' + text] = [posts[n].mode, await mode()]; }
  await page.reload(); await page.waitForSelector('.turn'); out.later = await mode(); out.errors = errors;
  await browser.close(); console.log(JSON.stringify(out));
})().catch(e => { console.log(JSON.stringify({fail: String(e.stack || e)})); process.exit(0); });
'''


@unittest.skipUnless(NODE, 'node is not installed')
class TalkMode(unittest.TestCase):
    def test_edit_rights_stay_with_their_session(self):
        temp = tempfile.mkdtemp(prefix='talk-mode-')
        self.addCleanup(shutil.rmtree, temp, True)
        driver = os.path.join(temp, 'driver.js')
        with open(driver, 'w') as f:
            f.write(DRIVER)
        env = dict(os.environ, NODE_PATH=os.environ.get('NODE_PATH', f'{TOOLS}/node_modules'),
                   PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH', f'{TOOLS}/ms-playwright'))
        stdout, stderr = _util.browser_output(_util.browser_popen([NODE, driver, f'{_util.CORE}/hub-web/talk.html'], env=env))
        try:
            out = json.loads(stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            out = {'fail': stderr or stdout}
        if any(mark in out.get('fail', '').lower() for mark in SKIP):
            self.skipTest('browser cannot start here: ' + out['fail'][:200])
        self.assertEqual(out, {'opened': 'work', 'reloaded': 'work', 'fresh': 'read', 'sent': 'read', 'chosen': 'work', 'early': [True, True], 'waiting': True, 'ready': ['work', False],
                               'after_one': ['read', 'read'], 'after_two': ['read', 'read'], 'later': 'read', 'errors': []})


if __name__ == '__main__':
    unittest.main()
