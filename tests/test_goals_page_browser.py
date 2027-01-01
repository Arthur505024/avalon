"""The goals page (hub-web/goals.html, docs/goals-page.md) in a real browser against the real server with a temporary home:
the list, a new goal, the switches, a planning run, an answer, drafts, a milestone change, refusals, fifty goals, no goal folder,
the public edition and demo mode; a talk from its start to its end, the memory, milestones, files and settings. Skipped only when the browser cannot start here. GOALS_SHOTS=<dir> also saves screenshots."""
import _util
import _api
import json, os, shutil, socket, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch

import estimate
import goals
import goals_plan
from test_quest_actions_page import NODE, SKIP, TOOLS

TOKEN = 'g' * 32
NOW = 1_800_000_000             # the browser's clock is pinned to this; the seeded planning run is two hours older
EVIL = '<img src=x onerror="window.pwned=1">'
DRAFT = {'kind': 'write', 'why': 'Readers wait', 'what': f'Cache the page {EVIL}', 'estimate': '$2', 'after': [], 'milestone': 1,
         'contract': {'done_when': 'It loads in one second', 'allowed_paths': ['docs/speed.md', 'docs/cache.md'], 'verify': 'tests/run.sh', 'not_doing': 'No redesign'}}
PLAN = {'questions': [{'text': f'Which page first? {EVIL}', 'options': ['Home', 'Search'], 'why': 'Only one fits this week'}, {'text': 'Who reads it?', 'options': ['Me', 'Everyone']}],
        'drafts': [{**DRAFT, 'title': 'Cache the home page'}, {**DRAFT, 'title': 'Cache the search page', 'after': ['draft:0']}, {**DRAFT, 'title': 'Drop the old images'}],
        'milestones': [{'action': 'add', 'name': 'Fast on a phone', 'short': 'phone', 'reason': 'Most readers use one'}]}

# The site as it is, but talks are answered by whoever writes the answer file: {"reply"} or {"error"}. It waits for the file, as for a slow model.
SITE = r'''
import json, os, runpy, sys, time
sys.path[:0] = [os.getcwd(), os.path.join(os.path.dirname(os.getcwd()), 'orchestration')]
import goals_talk
def model(prompt, gid, who):
    box = os.environ['ANSWERS']
    while not os.path.exists(box):
        time.sleep(0.05)
    with open(box) as f:
        got = json.load(f)
    os.remove(box)
    if 'error' in got:
        raise RuntimeError(got['error'])
    return got
send, finish = goals_talk.send, goals_talk.finish
goals_talk.send = lambda gid, sid, text, who, _, *a: send(gid, sid, text, who, model, *a)
goals_talk.finish = lambda gid, sid, who, _, *a, **k: finish(gid, sid, who, model, *a, **k)
runpy.run_path('server.py', run_name='__main__')
'''

DRIVER = r'''
const { chromium } = require('playwright');
const [mode, base, token, now, shots, box, evil] = process.argv.slice(2);
(async () => {
  const out = {errors: []}, browser = await chromium.launch();
  const open = async (width, path) => {
    const page = await (await browser.newContext({viewport: {width, height: width < 500 ? 844 : 800}, extraHTTPHeaders: token ? {'X-Avalon-Test': token} : {}, reducedMotion: 'reduce'})).newPage();
    page.on('pageerror', e => out.errors.push(width + ' ' + e.message));
    await page.clock.setFixedTime(Number(now) * 1000); await page.goto(base + '/grail' + (path || '')); return page; };
  const text = (p, s) => p.locator(s).allInnerTexts(), wide = p => p.evaluate(() => document.documentElement.scrollWidth - innerWidth), shot = async (p, n) => { if (shots) await p.screenshot({path: `${shots}/${n}.png`, fullPage: true}); };
  const act = async (p, sel, words) => { await p.locator(sel).click(); await p.locator('.ack', {hasText: words}).waitFor(); return (await text(p, '.ack'))[0]; };
  try {
    if (mode === 'empty') {
      const p = await open(390); await p.locator('#f-new').waitFor();
      out.empty = [await text(p, '.ghead p'), await p.locator('.gp').count(), await p.locator('.sw').count(), await wide(p)];
      await p.locator('#f-new').fill('Answer mail within a day'); await p.reload(); out.typed = await p.locator('#f-new').inputValue();
      await p.locator('#f-new').fill('Rotate key AKIA' + 'IOSFODNN7EXAMPLA'); out.refused = await act(p, '[data-a="create"]', 'secret'); out.stays = await p.locator('#f-new').inputValue();
      await p.locator('#f-new').fill('Answer mail within a day'); out.created = await act(p, '[data-a="create"]', 'Goal created'); out.at = new URL(p.url()).hash; out.h1 = await text(p, 'h1'); out.never = await text(p, '#plan-state');
      await p.locator('.back').click(); await p.locator('.gp').waitFor(); out.left = await p.locator('#f-new').inputValue(); out.plates = await text(p, '.gn');
    } else if (mode === 'fifty') {
      for (const w of [390, 1280]) { const p = await open(w); await p.locator('.gp').nth(49).waitFor(); await shot(p, 'fifty-' + w);
        await p.locator('#f-find').pressSequentially('goal 37'); out[w] = [await wide(p), await text(p, '.gn'), await p.evaluate(() => document.activeElement.id)]; }
    } else if (mode === 'nocreate') {
      const p = await open(390); await p.locator('#f-new').fill('One more'); out.refused = await act(p, '[data-a="create"]', 'goals.create'); out.stays = await p.locator('#f-new').inputValue();
    } else if (mode === 'talk') {
      const fs = require('fs'), answer = a => { fs.writeFileSync(box + '.new', JSON.stringify(a)); fs.renameSync(box + '.new', box); };      // what the stand-in model says next
      const p = await open(390, '#goal/run-a-marathon/talk'), field = p.locator('textarea[data-keep^="msg."]'), lines = n => p.locator('.thr li').nth(n - 1).waitFor(), state = p.locator('#talk-state');
      out.start = await act(p, '.talkb', 'The talk is open');
      await field.fill('Run in the morning. No races abroad.'); await p.locator('[data-a="say"]').click(); await state.waitFor(); await p.reload(); await state.waitFor();
      out.pending = [await text(p, '.thr li'), await field.count()];
      answer({reply: `Noted. ${evil}\n` + '```memory\n' + JSON.stringify([{kind: 'decided', title: `Mornings ${evil}`, words: 'Run in the morning.'}, {kind: 'not_doing', title: 'Abroad', words: 'No races abroad.'}, {kind: 'decided', title: 'Shoes', words: 'Buy shoes.'},
        {kind: 'milestone', name: 'Run 10 km', short: '10 km'}, {kind: 'instructions', text: 'Plan by week.'}]) + '\n```'});
      await lines(2); out.first = await text(p, '.thr li'); out.empty = await field.inputValue(); await shot(p, 'talk-390');
      const big = await open(1280, '#goal/run-a-marathon/talk'); await big.locator('.thr li').nth(1).waitFor(); await shot(big, 'talk-1280'); out.wide = [await wide(p), await wide(big)];
      out.unsave = await act(p, '[data-a="unsave|1|0"]', 'taken back'); out.saved = await text(p, '.thr .keep');
      out.accept = await act(p, '[data-a="settle|0|accept"]', 'is accepted'); out.dismiss = await act(p, '[data-a="settle|1|dismiss"]', 'is dismissed'); out.props = await text(p, '[data-proposal]');
      // the connection is cut while the model works: no error, and the answer still arrives
      await p.route('**/messages', r => { r.fetch().catch(() => 0); setTimeout(() => r.abort(), 700); });
      await field.fill('How far this week?'); const cut = p.waitForEvent('requestfailed'); await p.locator('[data-a="say"]').click(); await cut; await state.waitFor();
      await p.waitForFunction(() => !asking); out.cut = [await state.count(), await p.locator('.ack.bad').count()]; await p.unroute('**/messages'); answer({reply: 'Ten.'}); await lines(4); out.after = [await field.inputValue(), await p.locator('.ack.bad').count()];
      // two tabs of one browser: the other one writes its own words while this one waits; the answer clears only what was sent
      const tab = await p.context().newPage(), theirs = tab.locator('textarea[data-keep^="msg."]'); tab.on('pageerror', e => out.errors.push('tab ' + e.message));
      await tab.goto(base + '/grail#goal/run-a-marathon/talk'); await theirs.waitFor(); await field.fill('Which shoes?'); await p.locator('[data-a="say"]').click(); await state.waitFor();
      await theirs.fill('Another thought'); answer({reply: 'Light ones.'}); await lines(6); out.tabs = [await field.inputValue()]; await p.reload(); await lines(6); out.tabs.push(await field.inputValue());
      await tab.reload(); await theirs.waitFor(); out.tabs.push(await theirs.inputValue()); await tab.close();
      // cut off right after it was sent, and the page cannot ask what became of it either; the site answers all the same
      let arrived; const there = new Promise(r => { arrived = r; }), gone = r => r.abort();
      await p.route('**/api/v1/goals**', gone); await p.route('**/messages', async r => { r.fetch().catch(() => 0); await there; await r.abort(); });
      await field.fill('And water?'); await p.locator('[data-a="say"]').click(); const peek = await open(390, '#goal/run-a-marathon/talk'); await peek.locator('#talk-state').waitFor(); arrived();
      await p.locator('.ack.bad').first().waitFor(); await p.waitForFunction(() => !asking && !busy); out.unknown = await field.inputValue();
      answer({reply: 'Plenty.'}); await peek.reload(); await peek.locator('.thr li').nth(7).waitFor(); await peek.close(); await p.unroute('**/messages'); await p.unroute('**/api/v1/goals**', gone);
      await p.locator('[data-a="finish"]').click(); await state.waitFor(); out.finishes = [await p.locator('.ack.bad').count(), await p.locator('.thr li').count()]; answer({reply: 'no JSON'}); await p.locator('.ack.bad', {hasText: 'stays open'}).waitFor(); out.finishes.push(await field.inputValue());
      await field.fill('And the shoes?'); await p.locator('[data-a="say"]').click(); await state.waitFor(); answer({error: `the run failed ${evil}`}); await p.locator('.ack.bad').waitFor(); out.failed = await text(p, '.ack');
      await p.reload(); await p.locator('#talk-failed').waitFor(); out.reloaded = [await text(p, '#talk-failed'), await field.inputValue()]; out.unsent = await act(p, '[data-a="finish"]', 'unsent');
      await field.fill('key AKIA' + 'IOSFODNN7EXAMPLA'); out.refused = await act(p, '[data-a="say"]', 'secret'); out.stays = await field.inputValue(); await field.fill('');
      await p.locator('[data-a="finish"]').click(); await state.waitFor(); answer({reply: 'no JSON'}); await p.locator('.ack.bad', {hasText: 'stays open'}).waitFor();
      await p.locator('[data-a="finish"]').click(); await state.waitFor(); answer({reply: JSON.stringify({summary: `Agreed on mornings ${evil}`, decisions: ['Mornings only'], background: {decided: [], not_doing: '', state: '', questions: '', discussion: ''}})});
      await p.locator('.ack', {hasText: 'is finished'}).waitFor(); await p.locator('.talkb').waitFor(); await p.locator('.li a').click(); await lines(8); await p.reload(); await lines(8);
      out.done = [await text(p, '.dq'), await text(p, '.li li'), await p.locator('main textarea, main [data-a^="settle"]').count(), await wide(p)]; out.pwned = await p.evaluate(() => [window.pwned || 0, document.querySelectorAll('main img').length]);
    } else if (mode === 'memory') {
      const at = '#goal/run-a-marathon/memory', p = await open(390, at), row = n => p.locator('#mem-decided > li').nth(n), title = p.locator('textarea[data-keep$=".title"]'), words = p.locator('textarea[data-keep$=".words"]'), names = () => text(p, '.li b'), undo = () => act(p, '[data-a="undo"]', 'taken back');
      await row(2).waitFor(); out.read = [await text(p, '.li > li'), await text(p, '#mem-instructions'), await p.evaluate(() => [window.pwned || 0, document.querySelectorAll('main img').length])];
      const other = await open(1280, at); await other.locator('#mem-decided > li').nth(2).waitFor(); out.wide = [await wide(p), await wide(other)]; await shot(p, 'memory-390'); await shot(other, 'memory-1280');
      await row(1).locator('[data-a^="edit|"]').click(); await title.fill('Rest'); await words.fill('Rest on Sunday.'); await p.reload(); await title.waitFor(); out.kept = [await title.inputValue(), await words.inputValue()];
      await other.locator('[data-a="remove|decided-0"]').click(); await other.locator('.ack', {hasText: 'Removed: Mornings'}).waitFor();      // every position moves by one under the open form
      out.change = await act(p, '[data-a="save"]', 'Changed: Rest'); out.changed = await names(); await p.reload(); await undo(); out.back = await names();
      await other.locator('[data-a="edit|decided-1"]').click(); await other.locator('textarea[data-keep$=".words"]').fill('Bread is fine.'); await p.locator('[data-a="edit|decided-1"]').click(); await words.fill('No bread.');
      await other.locator('[data-a="save"]').click(); await other.locator('.ack', {hasText: 'Changed: Food'}).waitFor(); out.stale = await act(p, '[data-a="save"]', 'nothing was saved'); out.stays = await words.inputValue(); await p.locator('[data-a="cancel"]').click();
      out.remove = await act(p, '[data-a="remove|not_doing-0"]', 'Removed: Abroad'); out.removed = await names(); await p.reload(); await undo(); out.restored = await names();
      const ins = () => text(p, '#mem-instructions'); await p.locator('[data-a="edit|instructions"]').click(); await words.fill('Plan by month.'); await act(p, '[data-a="save"]', 'Changed: Instructions'); out.ins = [await ins()]; await undo(); out.ins.push(await ins());
      await act(p, '[data-a="remove|instructions"]', 'Removed: Instructions'); out.ins.push(await ins()); await p.reload(); await undo(); out.ins.push(await ins());
      // another tab is faster by a moment: its change lands after this page has read the goal again and before its own change arrives
      const late = async (method, path, body, press) => {
        const url = '**/api/v1/goals/run-a-marathon/' + (method === 'PUT' ? 'instructions' : 'memory/*'); let first = true;
        await p.route(url, async r => { if (first) { first = false; await other.evaluate(([m, u, b]) => fetch('/api/v1/goals/run-a-marathon/' + u, {method: m, headers: {'Content-Type': 'application/json', 'X-Avalon': '1'}, body: JSON.stringify(b)}).then(x => { if (!x.ok) throw new Error('refused'); }), [method, path, body]); } await r.continue(); });
        const said = await press(); await p.unroute(url); return said; };
      out.race = [await late('DELETE', 'memory/decided-0', {}, () => act(p, '[data-a="remove|decided-1"]', 'nothing was saved')), await names()];
      await p.locator('[data-a="edit|instructions"]').click(); await words.fill('Plan by day.');
      out.race.push(await late('PUT', 'instructions', {text: 'Plan by year.'}, () => act(p, '[data-a="save"]', 'nothing was saved')), await words.inputValue()); await p.locator('[data-a="cancel"]').click(); out.race.push(await ins());
      // two entries that are the same in every word, with another between them: the one that was opened is the one that changes
      for (const e of [['Twin', 'Same words.'], ['Between', 'Other words.'], ['Twin', 'Same words.']]) await other.evaluate(([title, w]) => fetch('/api/v1/goals/run-a-marathon/memory', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Avalon': '1'}, body: JSON.stringify({kind: 'decided', title, words: w, source: 'talk x', date: '2027-01-01'})}), e);
      await p.reload(); await row(3).locator('[data-a^="edit|"]').click(); out.twin = [await row(3).locator('textarea').count()]; await title.fill('Second twin'); await act(p, '[data-a="save"]', 'Changed: Second twin'); out.twin.push(await names());
    } else if (mode === 'miles') {
      const p = await open(390, '#goal/run-a-marathon'), names = () => text(p, '.miles b'), focus = () => p.evaluate(() => document.activeElement.dataset.a || document.activeElement.className), f = x => p.locator(`[data-keep$="run-a-marathon.${x}"]`);
      const key = async (sel, words) => { await p.locator(sel).focus(); await p.keyboard.press('Enter'); await p.locator('.ack', {hasText: words}).waitFor(); await p.waitForFunction(() => !busy && ack.seen); };
      const put = (page, path, method, body) => page.evaluate(([u, m, b]) => fetch('/api/v1/goals/run-a-marathon/milestones' + u, {method: m, headers: {'Content-Type': 'application/json', 'X-Avalon': '1'}, body: JSON.stringify(b)}).then(r => r.status), [path, method, body]);
      await p.locator('.miles li').nth(3).waitFor(); await shot(p, 'milestones-390'); const big = await open(1280, '#goal/run-a-marathon'); await big.locator('.miles li').nth(3).waitFor(); await shot(big, 'milestones-1280'); out.wide = [await wide(p), await wide(big)];
      // from the last place two up with the keyboard alone: the focus stays on the milestone that moves
      await key('[data-a="move|3|-1"]', 'number 3 of 4'); out.moved = [await focus()]; await p.keyboard.press('Enter'); await p.locator('.ack', {hasText: 'number 2 of 4'}).waitFor(); await p.waitForFunction(() => !busy && ack.seen); out.moved.push(await focus(), await names());
      await key('[data-a="move|1|-1"]', 'number 1 of 4'); out.quests = [await names(), await p.locator('.miles > li').nth(1).locator('.card .t').allInnerTexts()]; await key('[data-a="move|0|1"]', 'number 2 of 4');      // past the one with a quest, and back
      await act(p, '[data-a^="accept|"]', 'milestones are changed'); out.marked = await text(p, '.miles .mh');
      await p.locator('[data-a="medit|"]').focus(); await p.keyboard.press('Enter'); await f('name').waitFor(); out.focus = await p.evaluate(() => document.activeElement.dataset.keep); await p.keyboard.type(`Rest well ${evil}`); await p.keyboard.press('Tab'); await p.keyboard.press('Tab'); await p.keyboard.press('n'); await p.reload(); await f('name').waitFor(); out.kept = [await f('name').inputValue(), await f('state').inputValue()];
      await key('[data-a="msave"]', 'Added:'); out.added = await text(p, '.miles .mh');
      await p.locator('[data-a="medit|1"]').click(); await f('name').fill('Run 30 km'); await f('state').selectOption('done');
      out.other = [await put(big, '/order', 'PUT', {order: [0, 2, 1, 3, 4]})]; await key('[data-a="msave"]', 'Changed: Run 30 km'); out.renamed = await text(p, '.miles .mh');      // it had moved meanwhile: the same one is changed
      await p.locator('[data-a="medit|3"]').click(); await f('name').fill('Mine'); out.other.push(await put(big, '/3', 'PATCH', {name: 'Theirs'})); out.stale = await act(p, '[data-a="msave"]', 'nothing was saved'); out.stays = await f('name').inputValue(); await p.locator('[data-a="mcancel"]').click();
      await p.locator('[data-a="medit|0"]').click(); await f('name').fill('key AKIA' + 'IOSFODNN7EXAMPLA'); out.refused = await act(p, '[data-a="msave"]', 'secret'); out.pwned = await p.evaluate(() => [window.pwned || 0, document.querySelectorAll('main img').length]); await p.locator('[data-a="mcancel"]').click();
      // another tab changes the order after this page has read the goal again and before its own change arrives
      const late = async press => { let first = true; const url = '**/api/v1/goals/run-a-marathon/milestones/*'; await p.route(url, async r => { if (first) { first = false; out.other.push(await put(big, '/order', 'PUT', {order: [0, 2, 1, 3, 4]})); } await r.continue(); }); await press(); await p.unroute(url); };
      await p.locator('[data-a="medit|1"]').click(); await f('state').selectOption('done'); await late(() => act(p, '[data-a="msave"]', 'nothing was saved')); await p.locator('[data-a="mcancel"]').click(); out.late = [await text(p, '.miles .mh')];
      await late(() => key('[data-a="move|2|1"]', 'nothing was saved')); out.late.push(await names());
      await p.locator('[data-a="medit|0"]').click(); await f('name').fill('Begin'); await act(p, '[data-a="msave"]', 'Changed: Begin'); out.open = await act(p, '[data-a^="open|"]', 'Opened as quest');      // the draft called it by its old name
    } else if (mode === 'twins') {
      const p = await open(390, '#goal/run-a-marathon'), li = n => p.locator('.miles > li').nth(n), state = p.locator('[data-keep$="run-a-marathon.state"]'), seen = async () => [await text(p, '.miles .mh'), await p.locator('.miles .card .t').allInnerTexts()];
      const swap = () => p.evaluate(() => fetch('/api/v1/goals/run-a-marathon/milestones/order', {method: 'PUT', headers: {'Content-Type': 'application/json', 'X-Avalon': '1'}, body: '{"order":[1,0]}'}).then(r => r.status));
      await li(1).waitFor(); await p.locator('[data-a="medit|0"]').click(); await state.selectOption('done'); out.swap = [await swap()]; await act(p, '[data-a="msave"]', 'Changed: Training'); out.marked = await seen();
      out.swap.push(await swap()); await p.locator('[data-a="move|0|1"]').focus(); await p.keyboard.press('Enter'); await p.locator('.ack', {hasText: 'nothing was saved'}).waitFor(); await p.waitForFunction(() => !busy && ack.seen); out.stale = await seen();
    } else if (mode === 'proposal') {
      const p = await open(390, '#goal/run-a-marathon'), key = async (sel, words) => { await p.locator(sel).focus(); await p.keyboard.press('Enter'); await p.locator('.ack', {hasText: words}).waitFor(); await p.waitForFunction(() => !busy && ack.seen); };
      await p.locator('[data-a="medit|"]').click(); await p.locator('[data-keep$="run-a-marathon.name"]').fill('Rest'); await key('[data-a="msave"]', 'Added: Rest'); await key('[data-a="move|2|-1"]', 'number 2 of 3'); await key('[data-a="move|1|-1"]', 'number 1 of 3');
      out.shown = await text(p, '.box.w .dq'); await act(p, '[data-a^="accept|"]', 'milestones are changed'); out.names = await text(p, '.miles b');
    } else if (mode === 'noorder') {
      const p = await open(390, '#goal/run-a-marathon'); await p.locator('[data-a="move|1|-1"]').focus(); await p.keyboard.press('Enter'); await p.locator('.ack.bad').waitFor(); await p.waitForFunction(() => !busy && ack.seen);
      out.refused = (await text(p, '.ack.bad'))[0]; out.names = await text(p, '.miles b');
    } else if (mode === 'files') {
      const p = await open(390, '#goal/run-a-marathon/files'), f = x => p.locator(`[data-keep="${x}"]`), own = () => text(p, '#files-own > li'), pick = (name, n) => p.locator('#f-file').setInputFiles({name, mimeType: 'text/plain', buffer: Buffer.alloc(n, 'a')});
      await p.locator('#picked').waitFor(); out.none = [await text(p, 'main .sect'), await p.locator('[data-a="upload"]').isDisabled()];
      await pick('big.txt', 47 * 1024 + 1); await p.locator('#picked', {hasText: 'big.txt'}).waitFor(); out.big = await act(p, '[data-a="upload"]', '47 KB');
      await pick(`plan ${evil}.txt`, 47 * 1024); await f('desc.run-a-marathon').fill('跑'.repeat(450)); out.long = await act(p, '[data-a="upload"]', '64 KB'); await f('desc.run-a-marathon').fill('Training plan'); out.added = await act(p, '[data-a="upload"]', 'Added:'); out.own = await own();
      await f('link.run-a-marathon.path').fill('/etc'); out.refused = await act(p, '[data-a="link"]', 'cannot link'); out.stays = await f('link.run-a-marathon.path').inputValue();
      await f('link.run-a-marathon.path').fill(box); await f('link.run-a-marathon.include').fill('*.md'); await f('link.run-a-marathon.exclude').fill('drafts/*, old*'); out.linked = await act(p, '[data-a="link"]', 'Linked:'); await p.locator('.fold summary').click(); out.inside = await text(p, '.fold b');
      const big = await open(1280, '#goal/run-a-marathon/files'); await big.locator('#files-links').waitFor(); out.wide = [await wide(p), await wide(big)]; await shot(p, 'files-390'); await shot(big, 'files-1280'); out.pwned = await p.evaluate(() => [window.pwned || 0, document.querySelectorAll('main img').length]);
      await p.locator('#files-own [data-a^="sure|"]').click(); out.sure = [await own(), await p.evaluate(() => document.activeElement.dataset.a)]; await p.keyboard.press('Enter'); out.cancel = await p.locator('[data-a^="drop|"]').count();
      await p.locator('#files-own [data-a^="sure|"]').click(); await act(p, '#files-own [data-a^="drop|"]', 'Removed:'); await p.locator('#files-links [data-a^="sure|"]').click(); out.unlinked = await act(p, '#files-links [data-a^="drop|"]', 'Removed:'); out.left = await p.locator('#files-own, #files-links').count();
      const link = async path => { await f('link.run-a-marathon.path').fill(path); await p.locator('[data-a="link"]').click(); await p.locator('.ack', {hasText: `Linked: ${path},`}).waitFor(); }, count = () => text(p, '#files-links > li > div:first-child small');
      await link(box); await link(box + '/drafts'); out.nested = [await count()]; await p.locator('#files-links [data-a^="sure|"]').first().click(); await act(p, '#files-links [data-a^="drop|"]', 'Removed:'); out.nested.push(await count()); await p.locator('.fold summary').click(); out.nested.push(await text(p, '.fold b'));
    } else if (mode === 'settings') {
      const p = await open(390, '#goal/run-a-marathon/settings'), row = k => p.locator(`[data-set="${k}"]`), val = async k => (await text(p, `[data-set="${k}"] .val`))[0];
      const save = async (k, words) => { await row(k).locator(`[data-a="set|${k}"]`).click(); await row(k).locator('.ack', {hasText: words}).waitFor(); await p.waitForFunction(() => !busy && ack.seen); return (await text(p, `[data-set="${k}"] .ack`))[0]; };
      await row('approval').waitFor(); out.values = await p.locator('[data-set]').evaluateAll(l => l.map(x => [x.dataset.set, x.querySelector('.val').innerText, x.querySelector('small').innerText.length > 20]));
      const big = await open(1280, '#goal/run-a-marathon/settings'); await big.locator('[data-set]').nth(13).waitFor(); out.wide = [await wide(p), await wide(big)]; await shot(p, 'settings-390'); await shot(big, 'settings-1280');
      const set = async (k, v) => { const f = row(k).locator('.edit'); if (await f.evaluate(x => x.tagName) === 'SELECT') await f.selectOption(v); else await f.fill(v); };
      await set('weekly_budget', '61'); out.refused = await save('weekly_budget', 'outside'); out.stays = [await val('weekly_budget'), await row('weekly_budget').locator('.edit').inputValue()]; await set('weekly_budget', 'ten'); out.word = await save('weekly_budget', 'weekly_budget');
      await set('project', 'nowhere'); out.project = await save('project', 'unknown project'); await set('vendors', ' , '); out.vendors = await save('vendors', 'at least one vendor');
      for (const [k, v] of [['approval', 'model'], ['every', 'month'], ['weekly_budget', '12.5'], ['vendors', 'claude, codex'], ['project', 'core'], ['background', '3500'], ['talk_idle_minutes', '45']]) { await set(k, v); await save(k, 'Saved.'); }
      await save('batch', 'Saved.'); await save('sched', 'Saved.'); await p.reload(); await row('approval').waitFor(); out.saved = await text(p, '.val');
      await row('vendors').locator('[data-a="set|vendors|unset"]').click(); await row('vendors').locator('.ack', {hasText: 'Every vendor'}).waitFor(); out.unset = await val('vendors');
    } else if (mode === 'budget') {
      const p = await open(390, '#goal/run-a-marathon'); await p.locator('#plan-state', {hasText: 'budget'}).waitFor(); out.why = await text(p, '#plan-state');
      out.refused = await act(p, '.gp .sw', 'stays off'); out.off = await p.locator('.gp .sw').getAttribute('aria-checked'); out.wide = await wide(p); await shot(p, 'budget-390');
      await p.goto(base + '/grail?lang=zh-TW#goal/run-a-marathon'); await p.locator('#plan-state', {hasText: '預算'}).waitFor(); out.zh = await act(p, '.gp .sw', '還不能打開'); await shot(p, 'budget-zh');
      await p.goto(base + '/grail?lang=en#goal/run-a-marathon/settings'); const row = p.locator('[data-set="weekly_budget"]'); await row.locator('.edit').fill('6'); await row.locator('[data-a^="set|"]').click(); await row.locator('.ack', {hasText: 'Saved.'}).waitFor();
      await p.waitForFunction(() => !busy && ack.seen); out.on = await act(p, '.gp .sw', 'is on');
      const q = await open(390, '#goal/paint-the-house'); await q.locator('#plan-state', {hasText: 'budget'}).waitFor(); out.highest = await text(q, '#plan-state');
    } else if (mode === 'closed') {
      for (const w of [390, 1280]) { const p = await open(w); await p.locator('#failed').waitFor(); await p.locator('#readonly').waitFor();
        out[w] = [await text(p, '#failed'), await p.locator('main button, main textarea').count(), await wide(p), await text(p, '.topnav .links a')]; }
    } else {
      let p; for (const w of [390, 1280]) {
        p = await open(w); await p.locator('.gp').nth(1).waitFor(); out['list' + w] = [await wide(p), await text(p, '.gn'), await text(p, '.rtxt'), await text(p, '.gcap')]; await shot(p, 'list-' + w);
        await p.locator('.gn a', {hasText: 'Pages load'}).click(); await p.locator('.gp.hero').waitFor(); await p.locator('[data-draft]').nth(2).waitFor(); out['goal' + w] = await wide(p); await shot(p, 'goal-' + w); }
      out.state = await text(p, '#plan-state'); out.sections = await text(p, '.sect'); out.draft = (await text(p, '[data-draft]'))[0]; out.miles = await text(p, '.miles > li');
      out.links = await p.locator('main a.card').evaluateAll(l => l.map(a => a.getAttribute('href'))); out.pwned = await p.evaluate(() => [window.pwned || 0, document.querySelectorAll('main img').length]);
      const field = p.locator('textarea[data-keep^="answer."]'); await p.locator('.op', {hasText: 'Search'}).click(); await field.fill('phones first');
      await p.reload(); await field.waitFor(); out.kept = [await field.inputValue(), await text(p, '.op[aria-pressed=true]')];
      out.answer = await act(p, '[data-a^="answer|"]', 'Received your answer'); out.next = await text(p, '.dq');
      await field.fill('key AKIA' + 'IOSFODNN7EXAMPLA'); out.refused = await act(p, '[data-a^="answer|"]', 'secret'); out.stays = await field.inputValue(); await field.fill('');
      out.held = await p.locator('[data-draft]').nth(1).locator('[data-a^="open|"]').isDisabled();
      out.open = await act(p, '[data-draft] [data-a^="open|"] >> nth=0', 'Opened as quest'); out.discard = await act(p, '[data-draft] [data-a^="discard|"] >> nth=1', 'Discarded');
      out.accept = await act(p, '[data-a^="accept|"]', 'milestones are changed'); out.after = await text(p, '.miles b'); out.drafts = await text(p, '[data-draft] .t');
      out.plan = await act(p, '[data-a="plan"]', 'planning run is on the board'); out.running = [await text(p, '#plan-state'), await p.locator('[data-a="plan"]').isDisabled()];
      const other = await open(1280, '#goal/pages-load-in-a-second'); await other.locator('[data-a="plan"]').waitFor();
      out.busy = await other.evaluate(async () => { const r = await fetch('/api/v1/goals/pages-load-in-a-second/plan', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Avalon': '1'}, body: '{}'}); return r.status; });
      out.off = await act(p, '.gp .sw', 'is off'); out.whyOff = [await text(p, '#plan-state'), await p.locator('[data-a="plan"]').isDisabled(), await p.locator('.gp .sw').getAttribute('aria-checked')];
      await other.locator('.back').click(); await other.locator('.master .sw').waitFor(); out.allOff = await act(other, '.master .sw', 'All goals are off'); out.caps = await text(other, '.gcap'); out.allOn = await act(other, '.master .sw', 'All goals are on');
      // refused by the server while the page still thinks the goal is on: the page shows the server's own sentence
      const late = await open(390, '#goal/quiet-inbox'); await late.locator('[data-a="plan"]:enabled').waitFor();
      await other.locator('[data-a="sw|quiet-inbox"]').click(); await other.locator('.ack', {hasText: 'is off'}).waitFor(); out.late = await act(late, '[data-a="plan"]', 'Switch the goal');
      // the owner goes back to the list before the answer has come (the change is held), and before the page has read again (the reads are held)
      const leave = async (method, on) => {
        let free, reached; const gate = new Promise(r => { free = r; }), held = new Promise(r => { reached = r; }), url = '**/api/v1/goals/quiet-inbox' + (method === 'PUT' ? '/switch' : '');
        await late.goto(base + '/grail#goal/quiet-inbox'); await late.reload(); await late.locator(`.gp.hero .sw[aria-checked="${!on}"]:enabled`).waitFor();
        await late.route(url, async r => { if (r.request().method() === method) { reached(); await gate; } await r.continue(); });
        await late.locator('.gp.hero .sw').click(); await held; await late.locator('.back').click(); await late.locator('.gp').nth(1).waitFor(); free();
        await late.locator('.ack', {hasText: on ? 'is on' : 'is off'}).waitFor(); await late.locator('#live', {hasText: on ? 'is on' : 'is off'}).waitFor({state: 'attached'});
        await late.unroute(url); return text(late, '.ack'); };
      out.left = [await leave('GET', true), await leave('PUT', false)];
    }
  } catch (e) { out.fail = String(e && e.stack || e); }
  console.log(JSON.stringify(out)); await browser.close();
})().catch(e => { console.log(JSON.stringify({fail: String(e && e.stack || e)})); process.exit(0); });
'''


@unittest.skipUnless(NODE and shutil.which('git'), 'node or git is not installed')
class GoalsPageInBrowser(unittest.TestCase):
    def home(self, api=True):
        tmp = tempfile.mkdtemp(prefix='avalon-goals-page-')
        self.addCleanup(shutil.rmtree, tmp, True)
        for d in ('home', 'state', 'root/status', 'core/backlog', 'core/reference'):
            os.makedirs(os.path.join(tmp, d))
        Path(tmp, 'core/backlog/tasks.json').write_text('{"tasks": []}')
        Path(tmp, 'core/reference/agents.json').write_text('[]')
        self.enterContext(patch.dict(os.environ, {'AVALON_PRIVATE': os.path.join(tmp, 'private')}))
        if api:
            _api.switch_all()
        return tmp

    def serve(self, tmp, **env):
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            port = s.getsockname()[1]
        where = {} if 'AVALON_DEMO' in env else dict(
            AVALON_CORE=f'{tmp}/core', AVALON_STATE=f'{tmp}/state', AVALON_ROOT=f'{tmp}/root', AVALON_STATUS=f'{tmp}/root/status', AVALON_PRIVATE=f'{tmp}/private', AVALON_TEST_OWNER=TOKEN)
        log = open(os.path.join(tmp, 'site.log'), 'w+')
        proc = subprocess.Popen([sys.executable, *(['-c', SITE] if 'ANSWERS' in env else ['server.py'])], cwd=f'{_util.CORE}/hub-web', stdout=log, stderr=log,
                                env=_util.safe_env(f'{tmp}/home', AVALON_TESTS_RUNNING='1', HUB_WEB_PORT=str(port), **where, **env))
        self.addCleanup(log.close)
        self.addCleanup(proc.wait, 10)
        self.addCleanup(proc.kill)
        for _ in range(150):
            try:
                socket.create_connection(('127.0.0.1', port), 0.2).close()
                return f'http://127.0.0.1:{port}'
            except OSError:
                time.sleep(0.1)
        self.fail('site did not start: ' + Path(tmp, 'site.log').read_text()[-800:])

    def drive(self, mode, base, token=TOKEN, box=''):
        path = os.path.join(tempfile.mkdtemp(prefix='goals-driver-'), 'driver.js')
        self.addCleanup(shutil.rmtree, os.path.dirname(path), True)
        Path(path).write_text(DRIVER)
        env = dict(os.environ, NODE_PATH=os.environ.get('NODE_PATH', f'{TOOLS}/node_modules'), PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH', f'{TOOLS}/ms-playwright'))
        stdout, stderr = _util.browser_output(_util.browser_popen([NODE, path, mode, base, token, str(NOW), os.environ.get('GOALS_SHOTS', ''), box, EVIL], env=env))
        out = json.loads(stdout.strip().splitlines()[-1]) if stdout.strip() else {'fail': stderr}
        fail = out.get('fail', '')
        if any(m in fail.lower() for m in SKIP) and 'errors' not in out:
            self.skipTest('browser cannot start here: ' + fail[:200])
        self.assertEqual((fail, out.get('errors')), ('', []))
        return out

    def test_a_public_install_without_a_goal_then_fifty(self):
        tmp = self.home()
        base = self.serve(tmp, AVALON_EDITION='public')
        out = self.drive('empty', base)
        self.assertEqual(out['empty'], [['There is no goal yet. Say in one sentence what you want to reach.'], 0, 0, 0])
        self.assertEqual((out['typed'], out['left']), ('Answer mail within a day', ''))            # kept over a refresh, gone once sent
        self.assertIn('looks like a secret', out['refused'])                                        # said on the list, where the sentence was typed
        self.assertTrue(out['stays'].startswith('Rotate key '))
        self.assertEqual((out['created'], out['at']), ('Goal created: Answer mail within a day', '#goal/answer-mail-within-a-day'))
        self.assertEqual((out['h1'], out['plates'], out['never']), (['Answer mail within a day'], ['Answer mail within a day'], ['Not planned yet.']))
        first = Path(tmp, 'private/goals/answer-mail-within-a-day')
        for i in range(1, 50):
            other = shutil.copytree(first, first.with_name(f'goal-{i}'))
            g = json.loads((other / 'goal.json').read_text())
            (other / 'goal.json').write_text(json.dumps({**g, 'id': f'goal-{i}', 'name': f'Goal {i} with a name that is long enough to need two lines'}))
        out = self.drive('fifty', base)
        for w in ('390', '1280'):
            self.assertEqual(out[w], [0, ['Goal 37 with a name that is long enough to need two lines'], 'f-find'])
        _api.switch_all(off=('goals.create',))
        out = self.drive('nocreate', base)
        self.assertIn('goals.create', out['refused'])
        self.assertEqual(out['stays'], 'One more')

    def test_demo_mode_and_a_switched_off_api_say_so_and_offer_no_change(self):
        tmp = self.home(api=False)
        subprocess.run([sys.executable, f'{_util.CORE}/orchestration/demo.py', 'seed', f'{tmp}/demo'], check=True, capture_output=True, env=dict(os.environ))
        out = self.drive('closed', self.serve(tmp, AVALON_DEMO=f'{tmp}/demo'), token='')
        for w in ('390', '1280'):
            self.assertEqual(out[w][:3], [['The API is switched off on this install; the owner can switch it on.'], 0, 0])
            self.assertIn('GRAIL', [x.upper() for x in out[w][3]])

    def test_the_owner_works_through_a_goal(self):
        tmp = self.home()
        with patch('nightly.BACKLOG', f'{tmp}/core/backlog/tasks.json'):
            g = goals.create('Pages load in a second', 'test')['id']
            goals.create('Quiet inbox', 'test')
            for name, state in (('Measure it', 'done'), (f'Cache it {EVIL}', 'now')):
                goals.add_milestone(g, {'name': name, 'short': 'm', 'state': state, 'needs': []}, 'test', 'setup')
            Path(tmp, 'core/backlog/tasks.json').write_text(json.dumps({'tasks': [
                {'id': 'aaaaaaaaaaaaaaaa', 'title': f'Write the timer {EVIL}', 'status': 'done', 'goal': g, 'milestone': 0},
                {'id': 'bbbbbbbbbbbbbbbb', 'title': 'Pick a cache', 'status': 'paused', 'goal': g, 'milestone': 1}]}))
            goals_plan.record(g, PLAN, 'manual', {}, 0, 'planner', 'plan', now=NOW - 7200)
        out = self.drive('owner', self.serve(tmp))
        for w in ('390', '1280'):
            self.assertEqual(out['list' + w], [0, ['Pages load in a second', 'Quiet inbox'], ['1 of 2 milestones finished', 'No milestones yet'], ['1 quest waits for someone', 'On']])
            self.assertEqual(out['goal' + w], 0)
        self.assertEqual(out['state'], ['Last planned 2 hours ago: 6 proposals.'])
        self.assertEqual([s.replace('\n', '') for s in out['sections']], ['Questions for you2', 'Drafts of quests3', 'Changes to the milestones1', 'Milestones2'])
        for words in ('Readers wait', EVIL, 'It loads in one second', 'docs/speed.md\ndocs/cache.md', 'No redesign', f'Cache it {EVIL}', 'Estimate: $2'):
            self.assertIn(words, out['draft'])
        self.assertIn('Paused', out['miles'][1])
        self.assertEqual(out['links'], ['/quests#task-aaaaaaaaaaaaaaaa', '/quests#task-bbbbbbbbbbbbbbbb'])
        self.assertEqual(out['pwned'], [0, 0])                                                      # shown as text, never run
        self.assertEqual(out['kept'], ['phones first', ['Search']])
        self.assertEqual((out['answer'], out['next'][0]), ('Received your answer: Search — phones first', 'Who reads it?'))
        self.assertIn('looks like a secret', out['refused'])
        self.assertTrue(out['stays'].startswith('key '))                                            # a refusal keeps the words
        self.assertTrue(out['held'])                                                                # its first draft is not open yet
        self.assertIn(': Cache the home page', out['open'])
        self.assertEqual((out['discard'], out['drafts']), ('Discarded: Drop the old images', ['Cache the search page']))
        self.assertEqual(out['after'], ['Measure it', f'Cache it {EVIL}', 'Fast on a phone'])
        self.assertEqual((out['running'][1], out['busy']), (True, 409))
        self.assertIn('A planning run is waiting to start.', out['running'][0][0])
        self.assertIn('Cannot start: this goal is switched off.', out['whyOff'][0][0])
        self.assertEqual(out['whyOff'][1:], [True, 'false'])
        for said in (out['off'], out['allOff']):
            self.assertIn('Builds and reviews at work are stopped and go on when', said)
        self.assertEqual(set(out['caps']), {'Paused with all goals'})
        self.assertIn('Switch the goal (and all goals) on, then start again.', out['late'])
        self.assertEqual([len(x) for x in out['left']], [1, 1])                                     # one answer each, and no script error (drive)
        tasks = json.loads(Path(tmp, 'core/backlog/tasks.json').read_text())['tasks']
        self.assertEqual([(t['title'], t.get('milestone')) for t in tasks[2:]], [('Cache the home page', 1), ('Plan the next steps of goal Pages load in a second', None)])
        self.assertEqual([m['words'] for m in goals.read(g)['memory']['decided']], ['Search — phones first'])

    def test_a_talk_from_start_to_finish(self):
        tmp = self.home()
        g = goals.create('Run a marathon', 'test')['id']
        out = self.drive('talk', self.serve(tmp, ANSWERS=f'{tmp}/answer.json'), box=f'{tmp}/answer.json')
        self.assertEqual(out['pending'], [['You\nRun in the morning. No races abroad.'], 0])              # said again after a reload, and no second one can be sent
        self.assertEqual(out['empty'], '')
        self.assertEqual(out['first'][1].split('\n'), ['Avalon', f'Noted. {EVIL}', f'Saved to Memory, Decided: Mornings {EVIL}', 'Undo', 'Saved to Memory, Not doing: Abroad', 'Undo',
                                                       "Not saved: Buy shoes. (not the owner's exact words in this talk)"])
        self.assertEqual((out['wide'], out['pwned']), ([0, 0], [0, 0]))
        self.assertEqual([x.split(',')[0] for x in out['saved'][:2]], ['Changed or no longer in Memory', 'Saved to Memory'])
        self.assertEqual([x.split('\n')[-1] for x in out['props']], ['Accepted', 'Dismissed'])
        self.assertEqual((out['cut'], out['after']), ([1, 0], ['', 0]))
        self.assertEqual(out['tabs'], ['', '', 'Another thought'])                                   # the other tab's words outlive the answer and a reload
        self.assertEqual((out['unknown'], out['finishes']), ('And water?', [0, 8, '']))              # nobody knew if it arrived; it had, so it does not block the finish
        self.assertIn(f'the run failed {EVIL}', out['failed'][0])
        self.assertEqual(out['reloaded'], [[f'No answer came: the run failed {EVIL}'], 'And the shoes?'])   # the reason and the words are still there
        self.assertIn('looks like a secret', out['refused'])
        self.assertTrue(out['stays'].startswith('key '))
        self.assertEqual((out['done'][0], out['done'][1][0], out['done'][2:]), ([f'Agreed on mornings {EVIL}'], 'Mornings only', [0, 0]))
        saved = goals.read(g)
        self.assertEqual(([m['name'] for m in saved['milestones']], saved['instructions']), (['Run 10 km'], ''))
        self.assertEqual((saved['memory']['decided'], [m['words'] for m in saved['memory']['not_doing']]), ([], ['No races abroad.']))

    def test_memory_is_read_corrected_removed_and_taken_back(self):
        tmp = self.home()
        g = goals.create('Run a marathon', 'test')['id']
        for kind, title, words in (('decided', 'Mornings', 'Run in the morning.'), ('decided', f'Sleep {EVIL}', 'Eight hours.'), ('decided', 'Food', 'No sugar.'), ('not_doing', 'Abroad', 'No races abroad.')):
            goals.add_memory(g, kind, title, words, 'chat', 'test', 'setup', '2027-01-01')
        goals.put_instructions(g, 'Plan by week.', 'test', 'setup')
        out = self.drive('memory', self.serve(tmp))
        self.assertEqual(out['read'][0][1].split('\n')[:3], [f'Sleep {EVIL}', 'Eight hours.', '2027-01-01 · chat'])
        self.assertEqual((len(out['read'][0]), out['read'][1:], out['wide']), (4, [['Plan by week.'], [0, 0]], [0, 0]))
        self.assertEqual(out['kept'], ['Rest', 'Rest on Sunday.'])
        self.assertEqual((out['changed'], out['back']), (['Rest', 'Food', 'Abroad'], [f'Sleep {EVIL}', 'Food', 'Abroad']))      # the entry that was open, not the one at its old position
        self.assertEqual(out['stays'], 'No bread.')
        self.assertEqual((out['removed'], out['restored']), ([f'Sleep {EVIL}', 'Food'], [f'Sleep {EVIL}', 'Food', 'Abroad']))
        self.assertEqual(out['ins'], [['Plan by month.'], ['Plan by week.'], ['No instructions yet.'], ['Plan by week.']])
        self.assertEqual((out['race'][1], out['race'][3:]), (['Food', 'Abroad'], ['Plan by day.', ['Plan by year.']]))     # Food moved while it was being removed: it stays
        self.assertEqual(out['twin'], [2, ['Food', 'Twin', 'Between', 'Second twin', 'Abroad']])
        saved = goals.read(g)
        self.assertEqual(([m['words'] for m in saved['memory']['decided']], saved['instructions']), (['Bread is fine.', 'Same words.', 'Other words.', 'Same words.'], 'Plan by year.'))


    def test_milestones_are_added_renamed_marked_and_ordered(self):
        tmp = self.home()
        with patch('nightly.BACKLOG', f'{tmp}/core/backlog/tasks.json'):
            g = goals.create('Run a marathon', 'test')['id']
            for name in ('Start', f'Run 10 km {EVIL}', 'Run 20 km', 'Race'):
                goals.add_milestone(g, {'name': name, 'short': 'm', 'state': 'later', 'needs': []}, 'test', 'setup')
            Path(tmp, 'core/backlog/tasks.json').write_text(json.dumps({'tasks': [{'id': 'aaaaaaaaaaaaaaaa', 'title': 'Buy shoes', 'status': 'done', 'goal': g, 'milestone': 0}]}))
            goals.add_milestone(goals.create('Recover', 'test')['id'], {'name': 'Rest', 'short': 'r', 'state': 'later', 'needs': [f'{g} · 4']}, 'test', 'setup')
            goals_plan.record(g, {'drafts': [{**DRAFT, 'title': 'Pick a date', 'milestone': 'Start'}], 'milestones': [{'action': 'mark', 'index': 3, 'state': 'now', 'reason': 'r'}]}, 'manual', {}, 0, 'planner', 'plan', now=NOW - 7200)
        out = self.drive('miles', self.serve(tmp))
        ten = f'Run 10 km {EVIL}'
        self.assertEqual(out['moved'], ['move|2|-1', 'move|1|-1', ['Start', 'Race', ten, 'Run 20 km']])
        self.assertEqual(out['quests'], [['Race', 'Start', ten, 'Run 20 km'], ['Buy shoes']])          # the quest moved along
        self.assertEqual([x.split('\n')[2] for x in out['marked']], ['Later', 'At work', 'Later', 'Later'])   # and the waiting change still means the race
        self.assertEqual((out['focus'], out['kept']), ('mile.run-a-marathon.name', [f'Rest well {EVIL}', 'next']))
        self.assertEqual(out['added'][4].split('\n'), ['5', f'Rest well {EVIL}', 'Next'])
        self.assertEqual((out['other'][:2], [x.split('\n')[1:] for x in out['renamed'][1:3]]), ([200, 200], [[ten, 'Later'], ['Run 30 km', 'Done']]))
        self.assertEqual((out['stays'], out['pwned']), ('Mine', [0, 0]))
        self.assertIn('looks like a secret', out['refused'])
        self.assertEqual((out['other'][2:], [x.split('\n')[1:] for x in out['late'][0][1:3]]), ([200, 200], [['Run 30 km', 'Done'], [ten, 'Later']]))      # not the one that took its place
        self.assertEqual(out['late'][1], ['Start', ten, 'Run 30 km', 'Theirs', f'Rest well {EVIL}'])
        self.assertEqual([(t['title'], t['milestone']) for t in json.loads(Path(tmp, 'core/backlog/tasks.json').read_text())['tasks']], [('Buy shoes', 0), ('Pick a date', 0)])
        self.assertEqual(goals.read('recover')['milestones'][0]['needs'], [f'{g} · 3'])                # the race, wherever it went
        self.assertEqual([(m['name'], m['short'], m['state']) for m in goals.read(g)['milestones']],
                         [('Begin', 'm', 'later'), (ten, 'm', 'later'), ('Run 30 km', 'm', 'done'), ('Theirs', 'm', 'later'), (f'Rest well {EVIL}', f'Rest well {EVIL}', 'next')])

    def test_twin_milestones_a_waiting_order_and_the_order_switch(self):
        tmp = self.home()
        backlog = Path(tmp, 'core/backlog/tasks.json')
        g = goals.create('Run a marathon', 'test')['id']
        for _ in range(2):
            goals.add_milestone(g, {'name': 'Training', 'short': 't', 'state': 'later', 'needs': []}, 'test', 'setup')
        backlog.write_text(json.dumps({'tasks': [{'id': c * 16, 'title': title, 'status': 'done', 'goal': g, 'milestone': i} for i, (c, title) in enumerate((('a', 'Buy shoes'), ('b', 'Find a coach')))]}))
        base = self.serve(tmp)
        out = self.drive('twins', base)
        self.assertEqual((out['swap'], out['marked'][1], [x.split('\n')[2] for x in out['marked'][0]]), ([200, 200], ['Find a coach', 'Buy shoes'], ['Later', 'Done']))     # the one that was opened
        self.assertEqual((out['stale'][1], [x.split('\n')[2] for x in out['stale'][0]]), (['Buy shoes', 'Find a coach'], ['Done', 'Later']))
        for i, name in enumerate(('Warm-up', 'Race')):
            goals.edit_milestone(g, i, {'name': name, 'short': name}, 'test', 'setup')
        goals_plan.record(g, {'milestones': [{'action': 'reorder', 'order': [1, 0], 'reason': 'r'}]}, 'manual', {}, 0, 'planner', 'plan', now=NOW - 7200)
        out = self.drive('proposal', base)
        self.assertEqual(out['names'], ['Rest', 'Race', 'Warm-up'])
        self.assertIn('1. Rest 2. Race 3. Warm-up', ' '.join(out['shown'][0].split()))                # shown before it is accepted
        _api.switch_all(off=('goals.milestones.order',))
        out = self.drive('noorder', base)
        self.assertIn('goals.milestones.order', out['refused'])
        self.assertEqual((out['names'], [m['name'] for m in goals.milestones_of(g)]), (['Rest', 'Race', 'Warm-up'],) * 2)

    def test_files_are_added_linked_and_removed(self):
        tmp = self.home()
        g, notes = goals.create('Run a marathon', 'test')['id'], Path(tmp, 'notes')
        (notes / 'drafts').mkdir(parents=True)
        for name in ('week.md', 'old.md', 'photo.png', 'drafts/idea.md'):
            (notes / name).write_text(name)
        out = self.drive('files', self.serve(tmp, GOAL_DATA=f'{tmp}/data'), box=str(notes))
        self.assertEqual(([x.replace('\n', '') for x in out['none'][0]], out['none'][1]), (['Uploaded files0', 'Linked folders0'], True))
        self.assertIn('Not added: big.txt (47 kB) is over the limit of 47 KB', out['big'])
        self.assertIn('over 64 KB', out['long'])
        self.assertEqual(out['nested'], [['Read only, files: 4', 'Read only, files: 1'], ['Read only, files: 1'], ['idea.md']])
        self.assertEqual(out['added'], f'Added: plan {EVIL}.txt')                                    # the largest one that is let through also arrives
        self.assertEqual((len(out['own']), out['own'][0].split('\n')[0]), (1, f'plan {EVIL}.txt'))
        self.assertIn('Training plan · 47 kB', out['own'][0])
        self.assertEqual((out['stays'], out['linked'], out['inside']), ('/etc', f'Linked: {notes}, files: 1', ['week.md']))
        self.assertEqual((out['wide'], out['pwned']), ([0, 0], [0, 0]))
        self.assertIn('The uploaded copy is deleted', out['sure'][0][0])
        self.assertEqual((out['sure'][1], out['cancel'], out['unlinked'], out['left']), ('sure|', 0, f'Removed: {notes}', 0))
        self.assertTrue((notes / 'week.md').is_file())
        self.assertEqual(json.loads(Path(tmp, 'private/goals', g, 'files.json').read_text())['links'][0]['path'], f'{notes}/drafts')

    def test_every_setting_shows_its_value_and_is_saved_on_its_own(self):
        tmp = self.home()
        g = goals.create('Run a marathon', 'test')['id']
        file = Path(tmp, 'private/goals', g, 'goal.json')
        old = json.loads(file.read_text())
        old['limits'].pop('talk_idle_minutes', None)                                                 # an older goal
        goals.write(g, 'goal.json', old, 'test', 'setup')
        log = lambda: subprocess.run(['git', '-C', f'{tmp}/private', 'log', '--format=%s', '--', f'goals/{g}'], capture_output=True, text=True, check=True).stdout.splitlines()  # noqa: E731
        before = len(log())
        out = self.drive('settings', self.serve(tmp))
        self.assertEqual([v[:2] for v in out['values']], [['approval', 'I decide'], ['batch', 'On'], ['sched', 'Off'], ['every', 'Every week'], ['weekly_budget', '$2'], ['vendors', 'Every vendor'],
            ['project', "Avalon's own code"], ['background', '3000'], ['instructions', '800'], ['file_list', '2000'], ['summary', '400'], ['per_talk', '6000'], ['files_per_quest', '3'], ['talk_idle_minutes', '30']])
        self.assertTrue(all(v[2] for v in out['values']))
        self.assertEqual((out['wide'], out['stays']), ([0, 0], ['$2', '61']))                        # a refusal keeps what was typed and what was stored
        self.assertIn('use one of: core', out['project'])
        self.assertEqual(out['saved'], ['A model of another vendor; the rest waits for me', 'Off', 'On', 'Every 30 days', '$12.5', 'claude, codex', 'core', '3500', '800', '2000', '400', '6000', '3', '45'])
        self.assertEqual(out['unset'], 'Every vendor')
        now = goals.read(g)['goal']
        self.assertEqual((now['approval'], now['automation'], now['weekly_budget'], now['vendors'], now['project']), ('model', {'batch': False, 'sched': True, 'every': 'month'}, 12.5, None, 'core'))
        self.assertEqual(now['limits'], {**old['limits'], 'background': 3500, 'talk_idle_minutes': 45})
        self.assertEqual(len(log()) - before, 10)                                                    # one commit of this goal for each saved change: none for a refusal or for reading (the server's own start-up commits are not counted)

    def test_a_used_up_budget_keeps_the_goal_off_until_it_is_raised(self):
        tmp = self.home()
        g = goals.create('Run a marathon', 'test')['id']
        goals.patch_settings(g, {'weekly_budget': 5}, 'test', 'setup')
        name, price = next((n, p['output']) for n, p in estimate.prices()['models'].items() if p.get('verified') and p.get('output') and not p.get('long'))
        card, at = {'id': 'aaaaaaaaaaaaaaaa', 'title': 'Buy shoes', 'status': 'paused', 'goal': g}, time.time()
        used = {'request': card['id'], 'ts': at, 'to': 'x', 'model': name, 'usage': {'output': round(5.5e6 / price)}}
        house = goals.create('Paint the house', 'test')['id']                                       # it used more than the highest budget
        goals.patch_settings(house, {'weekly_budget': 60}, 'test', 'setup')
        cards = [card, {**card, 'id': 'b' * 16, 'title': 'Buy paint', 'goal': house}]
        rows = [used, {**used, 'request': 'b' * 16, 'usage': {'output': round(62e6 / price)}}]
        Path(tmp, 'core/backlog/tasks.json').write_text(json.dumps({'tasks': cards}))
        Path(tmp, 'state/dispatch.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))
        self.assertEqual(len(goals.check_budgets(cards, at, rows, state_dir=f'{tmp}/state')), 2)
        out = self.drive('budget', self.serve(tmp))
        monday = goals.next_week(at)
        self.assertIn('raising the budget above that, or once a new week has begun', out['why'][0])
        self.assertIn('($62.00 spent), so this goal was switched off. $60 is the highest budget, so you can switch it on again once a new week has begun', out['highest'][0])
        self.assertNotIn('raising the budget', out['highest'][0])
        self.assertEqual(out['refused'], 'Run a marathon stays off: it has used $5.50 of its weekly budget of $5 since Monday. '
                                         f'Raise the budget above $5.50 or wait until Monday, {monday} (Asia/Taipei), then switch it on.')
        self.assertEqual((out['off'], out['wide']), ('false', 0))
        for words in ('$5.50', '$5。', monday, '調到高於'):
            self.assertIn(words, out['zh'])
        self.assertEqual((out['on'], goals.read(g)['goal']['on']), ('Received. Run a marathon is on.', True))


if __name__ == '__main__':
    unittest.main()
