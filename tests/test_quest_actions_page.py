"""Card actions on the Quests page (hub-web/quest.html, docs/quest-actions.md), in a real browser with a made-up board.

The opened card shows the server's options under its status (default filled, each with what happens and what it costs);
Cancel asks once inside the card, then offers Undo; a mothership's Cancel asks about its children; every choice goes out
as a board request and the card shows the scheduler's answer. The slots column lists every card waiting for the owner
under 'Waiting for you', each with its reason in one line. Skipped only when the browser cannot start here.
Set QUEST_SHOTS=<dir> to also save the 390x844 and 1280x800 screenshots."""
import _util
import paths    # defaults for host paths are written only in paths.py
import i18n
import json, os, re, shutil, sys, tempfile, time, unittest

NODE = next((p for p in (os.path.join(os.path.expanduser(paths.DEFAULTS['OWNER_HOME']), '.local/node/bin/node'),) if os.path.exists(p)), None) or shutil.which('node')
TOOLS = os.path.join(paths.DEFAULTS['ROOT'], 'tools', 'browser')
PAGE = f'{_util.CORE}/hub-web/quest.html'
SKIP = ('sandbox', 'operation not permitted', 'eperm', 'eacces', 'namespace', 'permission denied', "executable doesn't exist",
        'cannot find module', 'requires node.js')
NOW = int(time.time())
STEPS = ('build', 'scope', 'test', 'review')     # the four steps that can send a card back to build
LANGS = ('en', 'zh-TW', 'zh-CN', 'ja')


def sent_back():
    """Four rounds, each sent back by the next one of STEPS."""
    return [{'step': s, 'round': i + 1, 'actor': 'claude', 'started': NOW - 900 + 9 * i, 'ended': NOW - 891 + 9 * i, 'seconds': 9,
             'outcome': 'reject' if s == 'review' else 'fail'} for i, s in enumerate(STEPS)]


def opt(code, consequence, default=False, cost=None, **params):
    return {'id': code + ''.join(f':{params[k]}' for k in sorted(params)), 'code': code, 'params': params, 'consequence': consequence,
            'est_cost_usd': cost, 'est_minutes': cost, 'default': default}


def card(id, title, state='parked', **more):
    return dict({'id': id, 'title': title, 'priority': 'P2', 'grade': 'dev', 'state': state, 'step': None, 'chain': None, 'after': [], 'excl': [],
                 'needs_owner': state == 'parked', 'failed': False, 'sealed': False, 'run': {}, 'options': []}, **more)


def owner_card():
    """The second review said no: the card waits outside the slots for the owner's choice. As the scheduler records it: no row for that review."""
    rows = [{'step': 'review', 'round': 1, 'actor': 'claude', 'started': NOW - 90, 'ended': NOW - 80, 'seconds': 10, 'outcome': 'reject'},
            {'step': 'test', 'round': 2, 'actor': 'scheduler', 'started': NOW - 80, 'ended': NOW - 70, 'seconds': 10, 'outcome': 'ok'}]
    return card('o1aaaaaa', 'Second review said no', 'review', step='owner', needs_owner=True, run={'started': NOW - 300, 'round': 2}, stages=rows,
                waiting_for={'kind': 'owner', 'step': 'owner'}, owner_question={'why': 'two rejections', 'blockers': ['The button is hidden'], 'since': NOW - 60})


def board():
    cancel = opt('cancel', 'card_cancelled', cost=0)
    queued_child = card('k1aaaaaa', 'Queued child', 'queued', parent='m1aaaaaa', options=[cancel], cancel_children=[])
    live_options = [opt('confirm', 'marks_confirmed', True, cost=0, confirmation='live'),
                    opt('send_back', 'requeued_with_words', confirmation='live')]
    live_wait = {'kind': 'confirm', 'step': 'live'}
    live_child = card('k2aaaaaa', 'Child awaiting confirmation', 'awaiting_confirmation', parent='m1aaaaaa', step='done',
                      waiting_for=live_wait, options=live_options)
    old_child = card('k3aaaaaa', 'Previously deployed child', 'live', parent='m1aaaaaa', step='done',
                     waiting_for=live_wait, options=live_options)
    kids = [{k: c[k] for k in ('id', 'title', 'state', 'step', 'after')} for c in (queued_child, live_child, old_child)]
    parked = [card('p1aaaaaa', 'Tests broke', reason='Tests failed twice', reason_short='tests failed',
                   options=[opt('resume', 'reruns_from_step', True, step='scope', cause='flaky_check'), opt('edit_contract', 'opens_talk', cost=0), cancel],
                   cancel_children=[]),
              card('p2aaaaaa', 'Paused by me', reason_short='paused by you', options=[opt('resume', 'back_to_queue', True, cost=0), cancel], cancel_children=[]),
              card('m1aaaaaa', 'A mothership', reason_short='paused by you', fleet={'color': 'amber', 'final': 'waiting', 'children': kids},
                   options=[opt('resume', 'back_to_queue', True, cost=0), cancel], cancel_children=['cancel', 'detach']),
              card('p3aaaaaa', 'Retrying', needs_owner=False, reason='Crashed', holder={'who': 'scheduler', 'used': 1, 'limit': 3}),
              # rejected by the owner: the scheduler paused it, so the owner decides next even with a holder recorded
              card('p4aaaaaa', 'Rejected', needs_owner=False, reason_short='rejected by you', holder={'who': 'scheduler'}, waiting_for={'kind': 'paused', 'by': 'owner'},
                   options=[opt('resume', 'back_to_queue', True, cost=0), cancel])]
    r1 = card('r1aaaaaa', 'Looks different', 'running', step='confirm', needs_owner=False, run={'started': NOW - 300, 'round': 1},
              options=[opt('confirm', 'deploys', True, confirmation='deploy'), opt('reject', 'reverts_merge', confirmation='deploy'), opt('send_back', 'reverts_merge', confirmation='deploy')])
    # answered: the confirmation is recorded, the card stays in confirm until the next tick and offers nothing
    r2 = card('r2aaaaaa', 'Answered', 'running', step='confirm', needs_owner=False, run={'started': NOW - 200, 'round': 1}, waiting_for=None)
    gone = {'by': 'owner', 'at': NOW - 700, 'reason': 'old', 'undo_until': NOW - 100, 'parent': None}
    dropped = [card('d1aaaaaa', 'Cancelled long ago', 'cancelled', needs_owner=False, cancellation=gone, options=[opt('undo_cancel', 'restores_card', cost=0)]),
               card('d2aaaaaa', 'Cancelled just now', 'cancelled', needs_owner=False, cancellation=dict(gone, at=NOW, undo_until=NOW + 600),
                    options=[opt('undo_cancel', 'restores_card', cost=0)])]
    live = [live_child, old_child,
            card('l2aaaaaa', 'Previously deployed', 'live', step='done', waiting_for=live_wait, options=live_options),
            card('l3aaaaaa', 'Previously closed without a deploy', 'closed', step='done', waiting_for=live_wait, options=live_options),
            card('l4aaaaaa', 'Deployed on an older board', 'live', step='confirm'),
            card('l1aaaaaa', 'Shipped, waiting for confirmation', 'awaiting_confirmation', step='done', options=live_options),
            card('l5aaaaaa', 'Ready for acceptance', 'awaiting_confirmation', step='done', waiting_for={'kind': 'confirm', 'step': 'owner'}),
            card('l6aaaaaa', 'Confirmation answered', 'awaiting_confirmation', step='done', waiting_for=None),
            card('l7aaaaaa', 'Every kind of new round', 'live', step='done', run={'round': 5}, stages=sent_back())]
    lanes = {'queued': [card('q1aaaaaa', 'Queued', 'queued', needs_owner=False), queued_child], 'running': [r1, r2], 'review': [], 'deploy': [], 'live': live, 'parked': parked, 'dropped': dropped}
    return {'updated_at': NOW - 3, 'lanes': lanes, 'slots': {'capacity': 2, 'used': 2, 'occupants': [{'chain': None, 'quests': [{'id': c['id'], 'title': c['title']}]} for c in (r1, r2)]},
            'drain': {'active': False, 'unmerged': 0, 'threshold': 3, 'reason': None}, 'sky': {}}


DRIVER = r'''
const { chromium } = require('playwright');
const fs = require('fs');
const [pagePath, dataPath, shots] = process.argv.slice(2);
const DATA = JSON.parse(fs.readFileSync(dataPath, 'utf8'));
const OFF = DATA.now * 1000 - Date.now();   // the page clock follows the test's clock (pinned, or shifted by the nightly clock-shift)
async function open(browser, size, lang) {
  const page = await (await browser.newContext({viewport: size})).newPage(), st = {errors: [], posts: [], dialogs: 0, reads: 0, down: false, answer: {pending: true}};
  page.on('pageerror', e => st.errors.push(e.message)); page.on('dialog', d => { st.dialogs++; d.dismiss(); });
  await page.route('**/*', route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname, json = o => route.fulfill({contentType: 'application/json', body: JSON.stringify(o)});
    if (path === '/talk') return route.fulfill({contentType: 'text/html', body: '<title>Talk</title>'});
    if (path === '/quests') return route.fulfill({contentType: 'text/html', body: DATA.pages[url.searchParams.get('lang')] || fs.readFileSync(pagePath, 'utf8')});
    if (st.down && path.startsWith('/api/')) return route.abort();
    if (path === '/api/quest-board') return json(DATA.board);
    if (path === '/api/quest-request') { st.posts.push(JSON.parse(req.postData())); return json({ok: true, id: 'r1'}); }
    if (path.startsWith('/api/quest-request/')) { st.reads++; return json(st.answer); }
    if (path.startsWith('/api/quest/')) { const id = path.split('/').pop(), c = Object.values(DATA.board.lanes).flat().find(x => x.id === id) || {};
      const more = {}; for (const k of ['waiting_for', 'cancellation']) if (k in c) more[k] = c[k];
      return json(Object.assign({id, contract: {}, rounds: [], options: c.options || [], cancel_children: c.cancel_children || []}, more)); }
    if (path === '/api/quest-owner') { st.posts.push(JSON.parse(req.postData()));
      if (st.hold) return st.hold.then(() => route.fulfill({status: 202, contentType: 'application/json', body: '{"ok": true}'}));
      return route.fulfill({status: 409, contentType: 'application/json', body: JSON.stringify({ok: false, msg: 'This card is not waiting for your answer.'})}); }
    if (path === '/api/me') return json({user: 'owner', can_write: true});
    if (path.startsWith('/api/')) return json({});
    return route.fulfill({status: 404, body: ''});
  });
  await page.clock.install({time: Date.now() + OFF});
  await page.goto('http://quest.test/quests' + (lang ? '?lang=' + lang : '')); await page.waitForSelector('#board .card[data-id]');
  // only the request's polling waits are shortened: answers come at once, and a test can read more than 50 times
  await page.evaluate(() => { const later = window.setTimeout; window.setTimeout = (fn, ms, ...args) => later(fn, ms === 3000 || ms === 10000 ? 20 : ms, ...args); });
  return {page, st};
}
// a wait that runs out fails the run and says what it waited for
const until = async (read, ok, what = '') => { const end = Date.now() + 9000; for (;;) { const v = await read(); if (ok(v)) return v;
  if (Date.now() > end) throw new Error(`wait ran out ${what}: ${read} until ${ok}; last value ${JSON.stringify(v)}`); await new Promise(r => setTimeout(r, 50)); } };
// a click returns before its request has gone out: wait for the post of this action and card, then return the newest one
const posted = async (st, quest, action) => { const last = () => st.posts[st.posts.length - 1]; await until(last, p => p && p.quest === quest && p.action === action); return last(); };
const pop = page => page.evaluate(() => { const p = document.getElementById('pop'), a = p.querySelector('.cact');
  return {hidden: p.hidden, underStatus: !!p.querySelector('.st + .cact'), main: [...p.querySelectorAll('.cact .opt .btn.main')].map(b => b.textContent),
    opts: [...p.querySelectorAll('.cact .opt')].map(o => o.querySelector('.btn').textContent + ' | ' + o.querySelector('p').textContent),
    apart: [...p.querySelectorAll('.cact .cx .btn, .cact .cx .lnk')].map(b => b.textContent), ask: a && a.querySelector('.ask') ? a.querySelector('.ask').textContent : '',
    said: a && a.querySelector('.said') ? a.querySelector('.said').textContent : '', old: [...p.querySelectorAll('.acts .btn')].map(b => b.textContent),
    st: (p.querySelector('.st') || {}).textContent}; });
const openCard = async (page, id, ready = v => v.underStatus) => { await page.evaluate(i => window.__tower.openPop(i), id); await until(() => pop(page), v => !v.hidden && ready(v), 'for card ' + id); };
// a card that offers nothing: wait until the page has the full record, which could still have brought options
const openBare = async (page, id) => { const read = page.waitForResponse('**/api/quest/' + id), opened = openCard(page, id, v => v.st);
  await (await read).finished(); await page.evaluate(() => fetch('/api/me').then(r => r.json())); await opened; };
const shut = async page => { await page.evaluate(() => window.__tower.closePop(true)); };
const markCancelled = (id, at) => {
  const {parked, dropped} = DATA.board.lanes, i = parked.findIndex(c => c.id === id), card = parked.splice(i, 1)[0];
  dropped.push({...card, state: 'cancelled', needs_owner: false, waiting_for: null,
    cancellation: {by: 'owner', reason: 'not needed', at, undo_until: at + 600, parent: null}, options: [{code: 'undo_cancel'}]});
  return () => { dropped.pop(); parked.splice(i, 0, card); };
};
(async () => {
  const out = {}, browser = await chromium.launch();
  const {page, st} = await open(browser, {width: 1280, height: 800});
  await page.locator('.lane.build [data-more="p"]').click();
  out.waiting = await page.evaluate(() => [...document.querySelectorAll('.lane.build > .cap.sub, .lane.build > .card.held')].map(e => e.classList.contains('cap') ? '# ' + e.textContent : (e.dataset.id || e.dataset.wid) + ' ' + e.querySelector('.m').textContent));
  if (shots) { await shut(page); await page.screenshot({path: shots + '/board-1280.png'}); }
  await page.locator('.lane.build [data-wid="k2aaaaaa"]').click();
  out.liveChild = (await until(() => pop(page), v => !v.hidden && v.underStatus)).main;
  await shut(page); await openCard(page, 'l2aaaaaa'); out.oldLive = await pop(page);
  await shut(page);
  await openCard(page, 'p1aaaaaa'); out.p1 = await pop(page);
  if (shots) { await new Promise(r => setTimeout(r, 800)); await page.screenshot({path: shots + '/card-1280.png'}); }
  await page.locator('#pop .cact .btn.main').click(); out.sent = [await posted(st, 'p1aaaaaa', 'choose'), (await pop(page)).said];
  st.answer = {ok: true, msg: 'Resumed at scope'}; out.answer = (await until(() => pop(page), v => v.said.includes('Resumed'))).said;
  await shut(page); await openCard(page, 'p2aaaaaa');
  const sentAt = await page.evaluate(() => Date.now() / 1000);
  await page.locator('#pop [data-act="cancel"]').click(); out.ask = await pop(page);
  st.answer = {pending: true}; await page.locator('#pop .cact .why').fill('not needed');
  await page.locator('#pop [data-act="cancelgo"]').click(); const cancelPost = await posted(st, 'p2aaaaaa', 'cancel');
  const appliedAt = sentAt + 60;
  await page.clock.setSystemTime(appliedAt * 1000);
  const restore = markCancelled('p2aaaaaa', appliedAt);
  st.answer = {ok: true, msg: 'Cancelled', at: Math.floor(appliedAt), undo_s: 600};
  out.cancel = [cancelPost, (await until(() => pop(page), v => v.said.includes('Cancelled') && v.apart.includes('Undo'))).apart];
  await page.clock.setSystemTime((appliedAt + 541) * 1000);
  await shut(page); await openCard(page, 'p2aaaaaa'); out.lateUndo = (await pop(page)).apart;
  st.answer = {ok: true, msg: 'Restored'}; await page.locator('#pop [data-act="undo"]').click();
  const undoPost = await posted(st, 'p2aaaaaa', 'undo_cancel'); restore(); out.undo = [undoPost, (await until(() => pop(page), v => v.said.includes('Restored') && v.apart.includes('Cancel this card'))).apart];

  st.answer = {pending: true}; st.reads = 0;
  const sentAgain = await page.evaluate(() => Date.now() / 1000);
  await page.locator('#pop [data-act="cancel"]').click(); await page.locator('#pop [data-act="cancelgo"]').click();
  await until(() => st.reads, n => n > 50);
  out.stillPending = (await pop(page)).said;
  const lateAppliedAt = sentAgain + 180;
  await page.clock.setSystemTime(lateAppliedAt * 1000);
  const restoreLate = markCancelled('p2aaaaaa', lateAppliedAt);
  st.answer = {ok: true, msg: 'Cancelled after 3 minutes', at: Math.floor(lateAppliedAt), undo_s: 600};
  const late = await until(() => pop(page), v => v.said.includes('after 3 minutes') && v.apart.includes('Undo'));
  out.lateCancel = [late.said, late.apart]; restoreLate();

  await shut(page); await openCard(page, 'k1aaaaaa');
  out.queuedChild = await page.locator('#pop .cact .cx').textContent(); out.childActions = await pop(page);
  await shut(page); await openCard(page, 'm1aaaaaa'); await page.locator('#pop [data-act="cancel"]').click(); out.mom = await pop(page);
  st.answer = {pending: true}; await page.locator('#pop [data-act="cancelgo"][data-kids="detach"]').click(); out.momPost = await posted(st, 'm1aaaaaa', 'cancel');
  await shut(page); await openCard(page, 'r1aaaaaa'); out.r1 = await pop(page);
  await page.locator('#pop .cact .opt .btn', {hasText: 'Send back'}).click(); out.sendBack = await pop(page);
  // two refreshes, each with a changed board, while the owner writes: the text and the place of the cursor stay
  const words = page.locator('#pop .cact .why'), queued = DATA.board.lanes.queued[0];
  const tenSeconds = async title => { queued.title = title; const read = page.waitForResponse('**/api/quest/r1aaaaaa');
    await page.clock.runFor(10500); await (await read).finished(); await page.evaluate(() => fetch('/api/me').then(r => r.json()));
    return until(() => page.evaluate(t => document.getElementById('board').textContent.includes(t), title), v => v); };
  await words.click(); await page.keyboard.type('The buton'); await page.keyboard.press('ArrowLeft'); await page.keyboard.press('ArrowLeft');
  out.typed = [await tenSeconds('Refreshed once')]; await page.keyboard.type('t'); await page.keyboard.press('End');
  out.typed.push(await tenSeconds('Refreshed twice')); await page.keyboard.type(' is too small'); out.typed.push(await words.inputValue());
  // an answer that was refused, then one that was not sent: the words stay in the box
  const answered = async text => [(await until(() => pop(page), v => v.said.includes(text))).said, await words.count() ? await words.inputValue() : null];
  st.answer = {ok: false, msg: 'Not taken'}; await page.locator('#pop [data-act="sendback"]').click(); out.refused = await answered('Not taken');
  st.down = true; await page.locator('#pop [data-act="sendback"]').click(); out.notSent = await answered('could not be sent');
  // the notice about a failed refresh goes away with the next good read
  const status = () => page.evaluate(() => { const s = document.getElementById('status'); return [s.textContent, s.className]; });
  await page.evaluate(() => window.__tower.refresh()); out.status = [await until(status, v => v[1] === 'bad')];
  st.down = false; await page.evaluate(() => window.__tower.refresh()); out.status.push(await until(status, v => !v[0]));
  await shut(page); await openBare(page, 'r2aaaaaa'); out.r2 = await pop(page);
  await shut(page); await openBare(page, 'd1aaaaaa'); out.d1 = await pop(page);
  // the Undo goes away at the deadline on its own, with the card still open
  DATA.board.lanes.dropped[1].cancellation.undo_until = await page.evaluate(() => Date.now() / 1000 + 2);
  await shut(page); await openCard(page, 'd2aaaaaa'); out.d2 = [(await pop(page)).apart]; await page.clock.fastForward(2000);
  out.d2.push((await until(() => pop(page), v => !v.apart.includes('Undo'))).apart);
  out.errors = st.errors; out.dialogs = st.dialogs;
  const phone = await open(browser, {width: 390, height: 844});
  out.phone = await phone.page.evaluate(() => [document.documentElement.scrollWidth - innerWidth, !!document.querySelector('.lane.build > .card.held.warm')]);
  if (shots) await phone.page.screenshot({path: shots + '/board-390.png'});
  await openCard(phone.page, 'p1aaaaaa'); out.phonePop = await phone.page.evaluate(() => [...document.querySelectorAll('#pop .cact .btn')].map(b => Math.round(b.getBoundingClientRect().right) <= innerWidth));
  if (shots) { await new Promise(r => setTimeout(r, 800)); await phone.page.screenshot({path: shots + '/card-390.png'}); }
  phone.st.answer = {ok: true, msg: 'Open Talk to edit the contract'}; await phone.page.locator('#pop .cact .opt .btn', {hasText: 'Edit the contract'}).click();
  await phone.page.waitForURL('**/talk', {timeout: 9000}); out.talk = [new URL(phone.page.url()).pathname, await posted(phone.st, 'p1aaaaaa', 'choose')];
  out.errors = out.errors.concat(phone.st.errors);
  // every new round names what sent the card back, in each language
  const slot = DATA.board.lanes.running[1], rows = DATA.board.lanes.live.find(c => c.id === 'l7aaaaaa').stages; out.rounds = {}; slot.step = 'build';
  for (const lang of Object.keys(DATA.pages)) {
    slot.run.round = 1; slot.stages = []; const {page, st} = await open(browser, {width: 1280, height: 800}, lang), said = [];
    for (let n = 2; n <= 5; n++) { slot.run.round = n; slot.stages = rows.slice(0, n - 1); await page.evaluate(() => window.__tower.refresh());
      said.push(await page.evaluate(() => document.getElementById('status').textContent)); }
    await page.evaluate(() => window.__tower.openPop('l7aaaaaa'));
    const line = () => page.evaluate(() => { const d = [...document.querySelectorAll('#pop dt')].find(x => x.textContent === tr('fact.rounds')); return d ? d.nextElementSibling.textContent : ''; });
    out.rounds[lang] = [said, await until(line, v => v)]; out.errors = out.errors.concat(st.errors); await page.close(); }
  // the owner's question runs out of time while he writes: the next round names its cause, and the words stay in the open card
  const lanes = DATA.board.lanes, nextRound = {...DATA.owner, state: 'running', step: 'build', needs_owner: false, waiting_for: null, run: {...DATA.owner.run, round: 3},
    stages: [...DATA.owner.stages, {step: 'owner', round: 2, actor: 'scheduler', started: DATA.now - 60, ended: DATA.now - 5, seconds: 55, outcome: 'fail', summary: 'round 3: owner (default) chose one more round'}]};
  delete nextRound.owner_question; out.timeout = {};
  for (const lang of Object.keys(DATA.pages)) {
    lanes.review = [DATA.owner]; const {page, st} = await open(browser, {width: 1280, height: 800}, lang), box = page.locator('#pop .cact .why');
    const text = async () => await box.count() ? await box.inputValue() : null, status = () => page.evaluate(() => document.getElementById('status').textContent);
    await openCard(page, 'o1aaaaaa'); await box.click(); await page.keyboard.type('Keep the button');
    lanes.review = []; lanes.running.push(nextRound); await page.evaluate(() => window.__tower.refresh()); const said = await status();
    await page.locator('#pop [data-act="owner"][data-choice="round"]').click();
    const refused = await until(() => pop(page), v => v.said.includes('not waiting')), left = [await text()];
    await page.evaluate(() => window.__tower.refresh()); await shut(page); await openCard(page, 'o1aaaaaa'); left.push(await text());
    out.timeout[lang] = {said, refused: refused.said, left, post: st.posts.slice(-1)[0]};
    out.errors = out.errors.concat(st.errors); lanes.running.pop(); await page.close(); }
  // the same, but the new build waits for quota first: the scheduler then closes the owner step as skipped, and the card goes through the queue
  const held = {...nextRound, stages: [...DATA.owner.stages, {...nextRound.stages.slice(-1)[0], outcome: 'skipped', summary: 'stopped: vendor out of quota'}]}; out.quota = {};
  for (const lang of Object.keys(DATA.pages)) {
    lanes.review = [DATA.owner]; const {page, st} = await open(browser, {width: 1280, height: 800}, lang), refresh = () => page.evaluate(() => window.__tower.refresh());
    lanes.review = []; lanes.queued.push({...held, state: 'queued', blocked_by: {code: 'quota', params: {vendor: 'claude'}, since: DATA.now - 5}}); await refresh();
    lanes.queued.pop(); lanes.running.push(held); await refresh();
    out.quota[lang] = await page.evaluate(() => document.getElementById('status').textContent);
    out.errors = out.errors.concat(st.errors); lanes.running.pop(); await page.close(); }
  // the same as the first, but the cursor has left the box before the refresh
  lanes.review = [DATA.owner]; const left = await open(browser, {width: 1280, height: 800}); await openCard(left.page, 'o1aaaaaa');
  await left.page.locator('#pop .cact .why').fill('Not sent yet'); await left.page.evaluate(() => document.activeElement.blur());
  lanes.review = []; lanes.running.push(nextRound); await left.page.evaluate(() => window.__tower.refresh());
  await until(() => left.page.locator('#pop [data-act="owner"]').count(), n => !n);
  out.unsent = await left.page.locator('#pop .cact .why').count() ? await left.page.locator('#pop .cact .why').inputValue() : null; out.errors = out.errors.concat(left.st.errors);
  // the answer is taken while he writes on: what was sent leaves the box, what came after it stays, also when the question is gone
  out.taken = {};
  for (const more of ['', ' and its label']) {
    lanes.running.pop(); lanes.review = [DATA.owner]; const {page, st} = await open(browser, {width: 1280, height: 800}), box = page.locator('#pop .cact .why');
    let release; st.hold = new Promise(r => { release = r; });
    await openCard(page, 'o1aaaaaa'); await box.fill('Keep the button'); await page.locator('#pop [data-act="owner"][data-choice="round"]').click();
    await until(() => st.posts.length, n => n); await box.click(); await page.keyboard.press('End'); if (more) await page.keyboard.type(more);
    const answer = page.waitForResponse('**/api/quest-owner'), board = page.waitForResponse('**/api/quest-board'); release(); await (await answer).finished(); await (await board).finished();
    const seen = [await until(() => box.inputValue(), v => v === (more ? 'Keep the button' + more : ''))]; if (more) { await page.keyboard.type(' too'); seen.push(await box.inputValue()); }
    await page.evaluate(() => document.activeElement.blur()); lanes.review = []; lanes.running.push(nextRound); await page.evaluate(() => window.__tower.refresh());
    await until(() => page.locator('#pop [data-act="owner"]').count(), n => !n);
    seen.push(await box.count() ? await box.inputValue() : null); out.taken[more] = [st.posts.map(p => p.reason), seen]; out.errors = out.errors.concat(st.errors); await page.close(); }
  await browser.close(); console.log(JSON.stringify(out));
})().catch(error => { console.log(JSON.stringify({fail: String(error.stack || error.message || error)})); process.exit(0); });
'''


def run_driver(page=PAGE, shots=''):
    temp = tempfile.mkdtemp(prefix='quest-actions-')
    with open(page, 'rb') as f:
        source = f.read()
    pages = {lang: i18n.serve_page('quest.html', source, f'/quests?lang={lang}').decode() for lang in LANGS}
    try:
        paths = [os.path.join(temp, n) for n in ('driver.js', 'data.json')]
        for path, text in zip(paths, (DRIVER, json.dumps({'board': board(), 'owner': owner_card(), 'now': time.time(), 'pages': pages}))):
            with open(path, 'w') as f:
                f.write(text)
        env = dict(os.environ, NODE_PATH=os.environ.get('NODE_PATH', f'{TOOLS}/node_modules'),
                   PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH', f'{TOOLS}/ms-playwright'))
        stdout, stderr = _util.browser_output(_util.browser_popen([NODE, paths[0], page, paths[1], shots], env=env))
    finally:
        shutil.rmtree(temp, True)
    try:
        return json.loads(stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {'fail': stderr or stdout}


@unittest.skipUnless(NODE, 'node is not installed')
class CardActionsInBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = run_driver(shots=os.environ.get('QUEST_SHOTS', ''))
        fail = cls.out.get('fail')
        if fail and any(mark in fail.lower() for mark in SKIP):
            raise unittest.SkipTest('browser cannot start here: ' + fail[:200])
        assert not fail, fail

    def test_no_script_errors_and_no_browser_dialogs(self):
        self.assertEqual(self.out['errors'], [])
        self.assertEqual(self.out['dialogs'], 0)

    def test_waiting_for_you_lists_every_card_waiting_for_the_owner(self):
        self.assertEqual(self.out['waiting'], [
            '# Parked · waiting for you', 'p1aaaaaa P1AA · dev · parked · tests failed', 'p2aaaaaa P2AA · dev · paused by you',
            'm1aaaaaa M1AA · dev · paused by you', 'p4aaaaaa P4AA · dev · paused · rejected by you', 'r1aaaaaa R1AA · dev · confirm before deploy',
            'l1aaaaaa L1AA · dev · confirm it looks right', 'l5aaaaaa L5AA · dev · confirm it is done', 'k2aaaaaa K2AA · dev · confirm it looks right',
            '# Parked · the system is retrying', 'p3aaaaaa P3AA · dev · parked · retry 1/3 · crashed'])
        self.assertEqual(self.out['liveChild'], ['Confirm'])

    def test_old_live_card_keeps_optional_confirm_without_waiting_status(self):
        self.assertEqual(self.out['oldLive']['main'], ['Confirm'])
        self.assertEqual(self.out['oldLive']['st'], 'Live · merged and deployed')

    def test_options_under_the_status_with_consequence_and_cost(self):
        p1 = self.out['p1']
        self.assertTrue(p1['underStatus'])
        self.assertEqual(p1['main'], ['Resume'])
        self.assertEqual(p1['opts'], ['Resume | Runs again from scope. Scope, tests and review run again. · Cost not known until it runs',
                                      'Edit the contract | Opens Talk to change what it should do. · No model cost · on the next tick'])
        self.assertEqual(p1['apart'], ['Cancel this card'])

    def test_choosing_an_option_sends_a_board_request_and_shows_the_answer(self):
        post, said = self.out['sent']
        self.assertEqual(post, {'quest': 'p1aaaaaa', 'action': 'choose', 'option': 'resume:flaky_check:scope'})
        self.assertIn('Sent', said)
        self.assertEqual(self.out['answer'], 'Scheduler: Resumed at scope')

    def test_cancel_asks_inside_the_card_then_offers_undo(self):
        self.assertIn('You can undo for 10 minutes', self.out['ask']['ask'])
        self.assertNotIn('child cards', self.out['ask']['ask'])
        post, apart = self.out['cancel']
        self.assertEqual(post, {'quest': 'p2aaaaaa', 'action': 'cancel', 'words': 'not needed'})
        self.assertEqual(apart, ['Undo'])
        self.assertEqual(self.out['lateUndo'], ['Undo'])
        post, apart = self.out['undo']
        self.assertEqual(post, {'quest': 'p2aaaaaa', 'action': 'undo_cancel'})
        self.assertEqual(apart, ['Cancel this card'])

    def test_cancel_shows_an_answer_that_takes_three_minutes(self):
        self.assertIn('waiting for the scheduler', self.out['stillPending'])
        self.assertEqual(self.out['lateCancel'], ['Scheduler: Cancelled after 3 minutes', ['Undo']])

    def test_an_open_motherships_queued_child_cannot_be_cancelled_individually(self):
        self.assertEqual(self.out['childActions']['apart'], [])
        self.assertIn('mothership', self.out['queuedChild'])

    def test_mothership_cancel_asks_about_its_children(self):
        self.assertIn('It has child cards. What happens to them?', self.out['mom']['ask'])
        self.assertIn('Detach them (they stay on the board)', self.out['mom']['ask'])
        self.assertEqual(self.out['momPost'], {'quest': 'm1aaaaaa', 'action': 'cancel', 'words': '', 'children': 'detach'})

    def test_deploy_confirmation_comes_from_the_options_and_send_back_asks_for_words(self):
        self.assertEqual(self.out['r1']['main'], ['Confirm'])
        self.assertNotIn('Confirm and deploy', self.out['r1']['old'])
        self.assertIn('Send', self.out['sendBack']['ask'])
        self.assertEqual(self.out['sendBack']['opts'], [])

    def test_the_owners_words_and_cursor_survive_two_refreshes(self):
        self.assertEqual(self.out['typed'], [True, True, 'The button is too small'])

    def test_an_answer_that_was_refused_or_not_sent_stays_in_the_box(self):
        self.assertEqual(self.out['refused'], ['Scheduler: Not taken', 'The button is too small'])
        self.assertEqual(self.out['notSent'], ['Scheduler: The change could not be sent.', 'The button is too small'])

    def test_the_notice_about_a_failed_refresh_ends_with_the_next_good_read(self):
        self.assertEqual(self.out['status'], [['Unable to refresh. Showing the last snapshot.', 'bad'], ['', '']])

    def test_a_new_round_names_what_sent_the_card_back_in_every_language(self):
        causes = {'en': ('Build failed', 'Scope check failed', 'Tests failed', 'Review asked for changes'),
                  'zh-TW': ('建置失敗', '範圍檢查沒過', '測試沒過', '審查要求修改'),
                  'zh-CN': ('构建失败', '范围检查没过', '测试没过', '审查要求修改'),
                  'ja': ('ビルド失敗', '範囲チェック不合格', 'テスト不合格', 'レビューで修正依頼')}
        for lang, words in causes.items():
            said, line = self.out['rounds'][lang]
            self.assertEqual(line, ' · '.join(('5',) + words), lang)
            for i, text in enumerate(said):
                self.assertEqual([w for w in words if w.lower() in text.lower()], [words[i]], (lang, text))
                self.assertIn(str(i + 2), text)
        self.assertEqual(self.out['rounds']['en'][0][2], 'R2AA: tests failed. Back to build, round 4. It keeps its slot.')

    REVIEW_ROUND = {'en': 'O1AA: review asked for changes. Back to build, round 3.', 'zh-TW': 'O1AA：審查要求修改，回到建置，第 3 輪。',
                    'zh-CN': 'O1AA：审查要求修改，回到构建，第 3 轮。', 'ja': 'O1AA: レビューで修正依頼。ビルドに戻り、ラウンド 3 です。'}

    def test_a_round_that_starts_after_the_owners_time_ran_out_names_the_review(self):
        self.assertEqual({lang: v['said'] for lang, v in self.out['timeout'].items()}, self.REVIEW_ROUND)

    def test_a_round_that_waited_for_quota_after_the_owners_time_ran_out_still_names_the_review(self):
        self.assertEqual(self.out['quota'], self.REVIEW_ROUND)

    def test_an_answer_sent_after_the_question_ended_stays_in_the_box(self):
        for lang, v in self.out['timeout'].items():
            self.assertEqual(v['post'], {'quest': 'o1aaaaaa', 'choice': 'round', 'reason': 'Keep the button'}, lang)
            self.assertIn('not waiting for your answer', v['refused'], lang)
            self.assertEqual(v['left'], ['Keep the button'] * 2, lang)
        self.assertEqual(self.out['unsent'], 'Not sent yet')

    def test_words_written_while_the_answer_is_on_its_way_stay_in_the_box(self):
        self.assertEqual(self.out['taken'], {
            '': [['Keep the button'], ['', None]],
            ' and its label': [['Keep the button'], ['Keep the button and its label', 'Keep the button and its label too', 'Keep the button and its label too']]})

    def test_answered_confirmation_offers_nothing_and_is_not_waiting(self):
        self.assertEqual((self.out['r2']['opts'], self.out['r2']['apart'], self.out['r2']['old']), ([], [], []))
        self.assertIn('Answer recorded', self.out['r2']['st'])

    def test_undo_follows_the_server_deadline(self):
        self.assertEqual(self.out['d1']['apart'], [])
        self.assertEqual(self.out['d2'], [['Undo'], []])

    def test_edit_the_contract_opens_talk_after_the_answer(self):
        self.assertEqual(self.out['talk'], ['/talk', {'quest': 'p1aaaaaa', 'action': 'choose', 'option': 'edit_contract'}])

    def test_phone_fits(self):
        self.assertEqual(self.out['phone'], [0, True])
        self.assertTrue(self.out['phonePop'] and all(self.out['phonePop']))


class Words(unittest.TestCase):
    def test_the_english_page_is_in_english_and_no_language_speaks_of_the_striped_cell(self):
        tables = {lang: i18n.load_strings(f'{_util.CORE}/hub-web/i18n/quest', lang) for lang in LANGS}
        self.assertEqual([k for k, v in tables['en'].items() if re.search('[\u3040-\u30ff\u4e00-\u9fff]', str(v))], [])
        self.assertEqual([lang for lang, t in tables.items() if re.search('斜紋|斜纹|斜線|stripe', t['zh.final.failed'])], [])


if __name__ == '__main__':
    unittest.main()
