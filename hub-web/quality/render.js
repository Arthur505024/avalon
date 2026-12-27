#!/usr/bin/env node
// Looks at rendered pages: opens them with Playwright and only collects facts (nodes, lights, errors, sizes); it judges nothing.
// The judging is in orchestration/frontend_quality.py (rules in rules.json).
//
// Usage:
//   render.js --base http://127.0.0.1:8790 [--pages index,talk] [--viewports 390x844,1440x900]
//   render.js --offline --web <hub-web folder> --state <state.json> [--me <me.json>] ...
//   --api-dir <folder> (offline: /api/<name> returns <name>.json, or <name>.thread.json for a thread; other /api/* return 404)
//   --shots <folder> (a full-page PNG per page and width, not counted in --timeout)  --timeout <seconds> (for everything, default 60)
//        --clip-height <px> (with --shots: also save only the top N px as <page>-<width>-top.png)
//        --stamps <json file> (or SHOTS_STAMPS; {"<page>-<width>": short code}): draw the code in the top left corner of the screenshot
//        --settle <ms> (wait after the page has loaded, default 400)
//   One context per viewport, one new tab per view.
// Environment: PLAYWRIGHT_BROWSERS_PATH=<ROOT>/tools/browser/ms-playwright NODE_PATH=<ROOT>/tools/browser/node_modules (ROOT: see paths.py)
// stdout is exactly one JSON. If the browser does not start: {"ok":false,"error":…} and exit code 3.
'use strict';
const fs = require('fs');
const path = require('path');

function parseArgs(argv) {
  const a = { pages: 'index,talk', viewports: '390x844', timeout: 60, settle: 400 };
  for (let i = 0; i < argv.length; i++) {
    const k = argv[i];
    if (k === '--offline') a.offline = true;
    else if (k.startsWith('--')) a[k.slice(2)] = argv[++i];
  }
  return a;
}

const PAGE_PATH = { index: '/', talk: '/talk' };
const PAGE_FILE = { index: 'index.html', talk: 'talk.html' };
const MIME = {
  '.html': 'text/html; charset=utf-8', '.js': 'application/javascript; charset=utf-8', '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8', '.svg': 'image/svg+xml', '.png': 'image/png', '.woff2': 'font/woff2',
  '.webmanifest': 'application/manifest+json',
};

function fail(msg, code) {
  process.stdout.write(JSON.stringify({ ok: false, error: String(msg).slice(0, 500) }) + '\n');
  process.exit(code === undefined ? 3 : code);
}

// Serves files offline: after following symlinks a file must still be inside root, so a link in web / api-dir cannot lead elsewhere
function insideReal(file, root) {
  try {
    const r = fs.realpathSync(root), f = fs.realpathSync(file);
    return f === r || f.startsWith(r + path.sep);
  } catch (e) { return false; }
}

function loadPlaywright() {
  for (const name of ['playwright', 'playwright-core']) {
    try { return require(name); } catch (e) { /* try the next one */ }
  }
  return null;
}

// Runs inside the page: collects nodes, dots and the smallest font size (returns only facts)
function collectInPage() {
  const cls = (el) => String(el.getAttribute('class') || '').split(/\s+/).filter(Boolean);
  const nodes = [...document.querySelectorAll('.node')].map((el) => {
    const lamp = el.querySelector('i.lamp');
    const lc = lamp ? cls(lamp) : [];
    const level = ['good', 'warn', 'bad'].find((x) => lc.includes(x)) || '';
    return {
      id: el.getAttribute('data-id') || '',
      lamp: level,
      has_lamp: !!lamp,
      busy: lc.includes('busy'),
      off: cls(el).includes('off'),
      text: String(el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 120),
    };
  });
  const dots = [];
  for (const el of document.querySelectorAll('.node.agent')) {
    const agent = (el.getAttribute('data-id') || '').replace(/^agent:/, '');
    for (const prov of el.querySelectorAll('.prov')) {
      const dot = prov.querySelector('i.dot');
      if (!dot) continue;
      const dc = cls(dot);
      dots.push({
        agent,
        provider: String(prov.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40),
        level: ['good', 'warn', 'bad'].find((x) => dc.includes(x)) || '',
        busy: dc.includes('busy'),
        title: String(dot.getAttribute('title') || '').slice(0, 200),
      });
    }
  }
  let minFont = null;
  try {
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let t;
    while ((t = walker.nextNode())) {
      if (!t.nodeValue || !t.nodeValue.trim()) continue;
      const p = t.parentElement;
      if (!p || ['SCRIPT', 'STYLE', 'NOSCRIPT'].includes(p.tagName)) continue;
      if (!p.getClientRects().length) continue;
      const cs = getComputedStyle(p);
      if (cs.visibility === 'hidden' || cs.display === 'none' || cs.opacity === '0') continue;
      const px = parseFloat(cs.fontSize);
      if (Number.isFinite(px) && px > 0 && (minFont === null || px < minFont)) minFont = px;
    }
  } catch (e) { /* leave null if it cannot be read */ }
  let textSample = '';
  try {
    const w2 = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const parts = [];
    let t2, total = 0;
    while ((t2 = w2.nextNode()) && total < 4000) {
      const p2 = t2.parentElement;
      if (!p2 || ['SCRIPT', 'STYLE', 'NOSCRIPT'].includes(p2.tagName)) continue;
      const v = (t2.nodeValue || '').replace(/\s+/g, ' ').trim();
      if (v) { parts.push(v); total += v.length + 1; }
    }
    textSample = parts.join(' ').slice(0, 4000);
  } catch (e) { /* leave it empty */ }
  const de = document.documentElement;
  return {
    text_sample: textSample,
    scroll_width: Math.max(de.scrollWidth, document.body ? document.body.scrollWidth : 0),
    height: Math.max(de.scrollHeight, document.body ? document.body.scrollHeight : 0),
    nodes, dots, min_font_px: minFont,
    text_len: String((document.body && document.body.innerText) || '').trim().length,
  };
}

async function main() {
  const a = parseArgs(process.argv.slice(2));
  const t0 = Date.now();
  let deadline = t0 + Math.max(5, Number(a.timeout) || 60) * 1000;      // time for screenshots is added back below, it does not use up this limit
  const left = () => Math.max(1000, deadline - Date.now());
  const settleMs = Math.max(0, Number(a.settle) >= 0 ? Number(a.settle) : 400);
  let stamps = null;
  const stampFile = a.stamps || process.env.SHOTS_STAMPS;
  if (stampFile) { try { stamps = JSON.parse(fs.readFileSync(stampFile, 'utf8')); } catch (e) { return fail('cannot read --stamps: ' + e.message, 2); } }
  const apiDir = a['api-dir'] ? path.resolve(a['api-dir']) : null;
  if (!a.offline && !a.base) return fail('need --base URL or --offline', 2);
  let fixtureState = null;
  let fixtureMe = { user: 'local', can_write: false, audit: [], signin: [] };      // same shape as the anonymous answer of /api/me in server.py
  if (a.offline) {
    if (!a.web || !a.state) return fail('--offline needs --web and --state', 2);
    try { fixtureState = JSON.parse(fs.readFileSync(a.state, 'utf8')); }
    catch (e) { return fail('cannot read --state: ' + e.message, 2); }
    if (a.me) { try { fixtureMe = JSON.parse(fs.readFileSync(a.me, 'utf8')); } catch (e) { return fail('cannot read --me: ' + e.message, 2); } }
  }
  const pw = loadPlaywright();
  if (!pw) return fail('playwright module not found (NODE_PATH?)');
  let browser;
  try {
    browser = await pw.chromium.launch({ timeout: Math.min(30000, left()) });
  } catch (e) {
    const lines = e.message.split('\n');
    const fatal = lines.find(line => line.includes('FATAL:'));
    return fail('browser did not start: ' + (fatal ? `${lines[0]}\n${fatal.trim()}` : e.message));
  }
  const pages = String(a.pages).split(',').map((s) => s.trim()).filter(Boolean);
  const viewports = String(a.viewports).split(',').map((s) => s.trim()).filter(Boolean);
  const base = a.offline ? 'http://avalon.test' : String(a.base).replace(/\/+$/, '');
  const views = [];
  let stateSeen = a.offline ? fixtureState : null;
  if (a.shots) { try { fs.mkdirSync(a.shots, { recursive: true }); } catch (e) { /* a failed screenshot does not change the facts */ } }

  const offlineHandler = async (route) => {
    const url = new URL(route.request().url());
    const p = url.pathname;
    const json = (o) => route.fulfill({ status: 200, contentType: MIME['.json'], body: JSON.stringify(o) });
    if (p === '/api/state') return json(fixtureState);
    if (p === '/api/me') return json(fixtureMe);
    if (p.startsWith('/api/')) {
      const name = p.slice(5);
      if (apiDir && /^[A-Za-z0-9_-]+$/.test(name)) {
        const f = path.join(apiDir, name + (url.searchParams.has('thread') ? '.thread' : '') + '.json');
        if (fs.existsSync(f) && insideReal(f, apiDir)) {
          return route.fulfill({ status: 200, contentType: MIME['.json'], body: fs.readFileSync(f) });
        }
      }
      return route.fulfill({ status: 404, contentType: MIME['.json'], body: '{"error":"not mocked"}' });
    }
    let file = null;
    if (p === '/' || p === '/index.html') file = PAGE_FILE.index;
    else if (p === '/talk' || p === '/talk/') file = PAGE_FILE.talk;
    else file = decodeURIComponent(p).replace(/^\/+/, '');
    const full = path.resolve(a.web, file);
    if (!full.startsWith(path.resolve(a.web) + path.sep) || !fs.existsSync(full) || !fs.statSync(full).isFile() || !insideReal(full, a.web)) {
      return route.fulfill({ status: 404, body: 'not found' });
    }
    return route.fulfill({ status: 200, contentType: MIME[path.extname(full)] || 'application/octet-stream', body: fs.readFileSync(full) });
  };

  try {
    for (const vp of viewports) {
      const m = /^(\d+)x(\d+)$/.exec(vp);
      if (!m) { views.push({ page: '*', viewport: vp, error: 'bad viewport' }); continue; }
      let ctx = null, ctxError = '';
      try {
        const local = !a.offline && process.env.AVALON_LOCAL_TOKEN ? { extraHTTPHeaders: { 'X-Avalon-Local': process.env.AVALON_LOCAL_TOKEN } } : {};
        ctx = await browser.newContext({ viewport: { width: Number(m[1]), height: Number(m[2]) }, deviceScaleFactor: 1, ...local });
        if (a.offline) await ctx.route('**/*', offlineHandler);
      } catch (e) { ctxError = String(e && e.message || e).slice(0, 300); }
      for (const pg of pages) {
        const view = { page: pg, viewport: vp, url: base + (PAGE_PATH[pg] || '/' + pg), pageerrors: [], console_errors: [], failed_requests: [] };
        views.push(view);
        if (ctxError) { view.error = ctxError; continue; }
        if (Date.now() >= deadline) { view.error = 'overall time limit reached before this view'; continue; }
        let page = null;
        try {
          page = await ctx.newPage();
          page.setDefaultTimeout(Math.min(20000, left()));
          page.on('pageerror', (e) => {
            const msg = String((e && e.message) || e);
            const stack = String((e && e.stack) || '');
            view.pageerrors.push((stack.includes(msg) ? stack : msg + '\n' + stack).slice(0, 400));   // first 400 characters of message + stack
          });
          page.on('console', (msg) => {
            if (msg.type() !== 'error') return;
            let u = '';
            try { u = msg.location().url || ''; } catch (e) { /* no location */ }
            view.console_errors.push((msg.text() + (u ? ' (' + u + ')' : '')).slice(0, 300));
          });
          page.on('requestfailed', (r) => view.failed_requests.push((r.method() + ' ' + r.url() + ' ' + ((r.failure() || {}).errorText || '')).slice(0, 200)));
          if (!a.offline) {
            page.on('response', async (resp) => {
              try {
                if (new URL(resp.url()).pathname === '/api/state' && resp.ok() && !stateSeen) stateSeen = await resp.json();
              } catch (e) { /* the body may be gone */ }
            });
          }
          await page.goto(view.url, { waitUntil: 'load', timeout: Math.min(30000, left()) });
          let readyInfo = null;
          if (pg === 'index') {
            const w0 = Date.now();
            try { await page.waitForSelector('.node', { timeout: Math.min(20000, left()) }); readyInfo = { ready: true }; }
            catch (e) { readyInfo = { ready: false, ready_waited_ms: Date.now() - w0 }; }      // no node at all is a fact, not an error
          }
          if (settleMs) await page.waitForTimeout(Math.min(settleMs, left()));
          Object.assign(view, await page.evaluate(collectInPage), readyInfo || {});
          view.width = Number(m[1]);
          if (a.shots) {
            const ts = Date.now();
            const stamp = stamps && stamps[`${pg}-${m[1]}`];
            if (stamp) {      // added after the facts are collected, so it does not change them; visible in the full and the -top picture
              try {
                await page.evaluate((t) => {
                  const d = document.createElement('div');
                  d.textContent = t;
                  d.style.cssText = 'position:fixed;top:0;left:0;z-index:2147483647;background:#fff;color:#000;font:14px monospace;padding:2px 4px;margin:0;pointer-events:none';
                  document.body.appendChild(d);
                }, String(stamp));
              } catch (e) { view.shot_error = 'stamp: ' + String(e.message).slice(0, 100); }
            }
            try { await page.screenshot({ path: path.join(a.shots, `${pg}-${m[1]}.png`), fullPage: true, timeout: 20000 }); }
            catch (e) { view.shot_error = String(e.message).slice(0, 200); }      // a failed screenshot is only recorded, the facts stay
            const clipH = Number(a['clip-height']) || 0;                          // optional: also the top N px, for models that cannot read a page
            if (clipH > 0 && Number(view.height) > clipH) {                       // skip it if the page is not taller: it would be the same picture
              try {
                const h = clipH;
                await page.screenshot({ path: path.join(a.shots, `${pg}-${m[1]}-top.png`), fullPage: true, clip: { x: 0, y: 0, width: Number(m[1]), height: h }, timeout: 20000 });
              } catch (e) { view.shot_error = ((view.shot_error || '') + ' top: ' + String(e.message).slice(0, 150)).trim(); }
            }
            deadline += Date.now() - ts;                                          // screenshots do not count for the limit
          }
        } catch (e) {
          view.error = String(e && e.message || e).slice(0, 300);
        } finally {
          if (page) { try { await page.close(); } catch (e) { /* ignore */ } }
        }
      }
      if (ctx) { try { await ctx.close(); } catch (e) { /* ignore */ } }
    }
  } finally {
    try { await browser.close(); } catch (e) { /* ignore */ }
  }
  // state_seen: whether a good answer of /api/state was seen on a live site (no = the page never got its data); always true offline
  process.stdout.write(JSON.stringify({ ok: true, ms: Date.now() - t0, state: stateSeen, state_seen: !!stateSeen, views }) + '\n');
}

main().catch((e) => fail(e && e.message || e));
