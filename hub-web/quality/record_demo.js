#!/usr/bin/env node
// Records the board in demo mode (docs/demo-mode.md): seeds a demo state, starts the site on a free local port, plays a
// fixed scenario at 1280x800 and 390x844, writes WebM (and GIF when ffmpeg exists) into --out.
//   record_demo.js --out <dir> [--seconds 30]      stdout: one JSON {ok, files[], errors[], overflow[]}; exit 1 when a JS error or horizontal scroll was seen
// The board answer is fixed here (the site is read-only); every other API answer comes from the seeded demo state.
'use strict';
const fs = require('fs'), os = require('os'), path = require('path'), net = require('net'), http = require('http');
const { spawn, spawnSync } = require('child_process');
const REPO = path.resolve(__dirname, '..', '..');
const a = { seconds: 30 };
for (let i = 2; i < process.argv.length; i += 2) a[process.argv[i].replace(/^--/, '')] = process.argv[i + 1];
if (!a.out) { console.error('usage: record_demo.js --out <dir> [--seconds N]'); process.exit(2); }
const SECONDS = Math.min(30, Math.max(2, Number(a.seconds) || 30));
const VIEWPORTS = [[1280, 800], [390, 844]];
const sleep = ms => new Promise(r => setTimeout(r, ms));

function freePort() {
  return new Promise(res => { const s = net.createServer().listen(0, '127.0.0.1', () => { const p = s.address().port; s.close(() => res(p)); }); });
}
function get(url) {
  return new Promise(res => http.get(url, r => { r.resume(); res(r.statusCode); }).on('error', () => res(0)));
}
// Fixed board frames: each step is a pure change of the seeded snapshot (same input -> same video).
function frames(base) {
  const copy = o => JSON.parse(JSON.stringify(o)), L = b => b.lanes;
  const take = (b, lane, i) => L(b)[lane].splice(i, 1)[0];
  const f = [copy(base)];
  let b = copy(f[0]);                                   // 1. a running card is merged and leaves its slot
  const done = take(b, 'running', 0); done.state = 'live'; done.step = 'done'; done.run.event = 'done'; L(b).live.unshift(done);
  b.slots.occupants = b.slots.occupants.filter(o => !o.quests.some(q => q.id === done.id)); b.slots.used -= 1;
  f.push(b);
  b = copy(b);                                          // 2. the first queued card moves to the free slot
  const card = take(b, 'queued', 0); card.state = 'running'; card.step = 'build'; card.reason = null;
  card.run.agent = 'claude'; card.run.event = 'launch'; card.run.started = card.run.step_started = base.updated_at - 60; L(b).running.push(card);
  b.slots.occupants.push({ chain: null, quests: [{ id: card.id, title: card.title }] }); b.slots.used += 1;
  f.push(b);
  b = copy(b);                                          // 3. its bar advances: build -> test
  const run = L(b).running.find(x => x.id === card.id); run.step = 'test'; run.run.step_started = base.updated_at;
  f.push(b);
  b = copy(b);                                          // 4. the mothership's first child is merged and it sends the next one into that slot
  const mom = L(b).queued.find(x => x.fleet), kids = mom.fleet.children;
  const first = kids.find(k => k.state === 'running'), next = kids.find(k => k.state === 'queued');
  const fin = take(b, 'running', L(b).running.findIndex(x => x.id === first.id)); fin.state = 'live'; fin.step = 'done'; L(b).live.unshift(fin);
  const kid = take(b, 'queued', L(b).queued.findIndex(x => x.id === next.id)); kid.state = 'running'; kid.step = 'build'; kid.reason = null;
  kid.run = Object.assign(kid.run || {}, { agent: 'claude', event: 'launch', started: base.updated_at, step_started: base.updated_at }); L(b).running.push(kid);
  Object.assign(first, { state: 'live', step: 'done' }); Object.assign(next, { state: 'running', step: 'build' }); mom.fleet.done = 1;
  const occ = b.slots.occupants.find(o => o.quests.some(q => q.id === first.id)); occ.quests = [{ id: kid.id, title: kid.title }];
  f.push(b);
  return f;
}

(async () => {
  let chromium; try { ({ chromium } = require('playwright')); } catch (e) { try { ({ chromium } = require('playwright-core')); } catch (e2) { console.log(JSON.stringify({ ok: false, error: 'playwright not found' })); process.exit(3); } }
  const out = path.resolve(a.out); fs.mkdirSync(out, { recursive: true });
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'record-demo-')), demo = path.join(tmp, 'demo');
  const seed = spawnSync('python3', [path.join(REPO, 'orchestration', 'demo.py'), 'seed', demo], { encoding: 'utf8' });
  if (seed.status !== 0) { console.log(JSON.stringify({ ok: false, error: 'seed failed: ' + seed.stderr.slice(-300) })); process.exit(3); }
  const base = JSON.parse(fs.readFileSync(path.join(demo, 'state', 'quest-board.json'), 'utf8'));
  const seq = frames(base);
  const port = await freePort();
  const srv = spawn('python3', [path.join(REPO, 'hub-web', 'server.py')], { env: { ...process.env, AVALON_DEMO: demo, HUB_WEB_PORT: String(port) }, stdio: 'ignore' });
  const errors = [], overflow = [], files = [];
  try {
    for (let i = 0; i < 60 && (await get(`http://127.0.0.1:${port}/quests`)) !== 200; i++) await sleep(250);
    const browser = await chromium.launch();
    const step = SECONDS * 1000 / 6;                    // 4 board frames + rules page (#engine) + the opening frame
    for (const [w, h] of VIEWPORTS) {
      const ctx = await browser.newContext({ viewport: { width: w, height: h }, recordVideo: { dir: path.join(tmp, 'vid'), size: { width: w, height: h } } });
      const page = await ctx.newPage();
      let cur = 0;
      page.on('pageerror', e => errors.push(`${w}x${h}: ${e.message}`));
      await page.route('**/api/quest-board*', r => r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(seq[cur]) }));
      const url = `http://127.0.0.1:${port}/quests`;
      const check = async () => { if (await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth)) overflow.push(`${w}x${h}`); };
      await page.goto(url); await sleep(step); await check();
      for (cur = 1; cur < seq.length; cur++) { await page.reload(); await sleep(step); await check(); }
      await page.goto(url + '#engine'); await page.reload(); await sleep(step); await check();
      const v = page.video(); await ctx.close();
      const dest = path.join(out, `demo-${w}x${h}.webm`); await v.saveAs(dest); files.push(dest);
    }
    await browser.close();
  } finally { srv.kill(); fs.rmSync(tmp, { recursive: true, force: true }); }
  const ff = spawnSync('ffmpeg', ['-version']).status === 0;      // GIF only when a converter exists (none is installed on every host)
  if (ff) for (const f of files.filter(f => f.endsWith('.webm'))) {
    const g = f.replace(/\.webm$/, '.gif');
    if (spawnSync('ffmpeg', ['-y', '-i', f, '-vf', 'fps=10,scale=640:-1:flags=lanczos', g]).status === 0) files.push(g);
  }
  const ok = !errors.length && !overflow.length;
  console.log(JSON.stringify({ ok, files, errors: [...new Set(errors)], overflow }));
  process.exit(ok ? 0 : 1);
})().catch(e => { console.log(JSON.stringify({ ok: false, error: String(e).slice(0, 400) })); process.exit(3); });
