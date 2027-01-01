"""Task board, design round 3 (hub-web/quest.html): the slot strip under the title, step records in the Timeline, a card that
waits for the test slot, stop feedback on the card, and the two parked groups. The page is rendered offline in a real browser
with a made-up board; the strip's sizes and colours are read from the approved prototype in the same browser and compared.
Skipped only when the browser cannot start here (see test_quest_board_layout.py)."""
import _util
import json, os, subprocess, tempfile, time, unittest

import test_quest_board_layout as L

PROTO = f'{_util.CORE}/design/proposals/task-strip/prototypes/review-slots-2026-12-06.html'
NOW, card = L.NOW, L.card
RAW = ['/srv/' + 'agents/x.log · exit 0', 'dispatch' + ' wt merge ok']       # raw summaries: shown only behind Log


def REJECT(row, **more):
    """A rejected review as the scheduler writes it (summary only), passed through the board's own conversion."""
    import quest_board
    return dict(quest_board._stage_row(row), **more)


def stage(step, ago, outcome='ok', **more):
    return dict({'step': step, 'round': 1, 'actor': 'scheduler', 'started': NOW - ago - 30, 'ended': NOW - ago, 'seconds': 30,
                 'outcome': outcome, 'summary': RAW[0]}, **more)


def board(parked=False):
    run = lambda **k: dict({'round': 1, 'agent': 'claude', 'started': NOW - 300}, **k)
    w1, w2 = card('w1aaaaaa', 'Waits for tests', state='running', step='test', run=run(waiting='cpu', wait_since=NOW - 90)), \
        card('s1aaaaaa', 'Stop me', 'P1', 'running', 'build', run=run())
    done = card('d1aaaaaa', 'Shipped', state='live', step='done', stages=[
        stage('build', 900, actor='claude sonnet'), stage('scope', 890), stage('test', 700, summary='312 tests OK (101.0s)'),
        REJECT(stage('review', 600, 'reject', actor='gemini pro', round=1, summary='BLOCKER: `' + RAW[0] + '`\n白話原因：退回的原因'), skipped=[{'who': 'codex', 'why': 'no quota'}]),
        stage('review', 300, actor='gemini pro', round=2, notes=['不擋合併的備註']), stage('merge', 200, summary=RAW[1]), stage('deploy', 100)])
    lanes = {'queued': [card('q1aaaaaa', 'Queued')], 'running': [w1, w2], 'review': [], 'deploy': [], 'live': [done], 'dropped': [],
             'parked': [card('p1aaaaaa', 'Needs you', state='parked', needs_owner=True, reason='Long reason', reason_short='needs your decision'),
                        card('p2aaaaaa', 'System has it', state='parked', reason='waiting for quota: codex', reason_short='waiting for quota')]}
    slots = {'capacity': 3, 'used': 2, 'occupants': [], 'model': {'used': 1, 'limit': 2}, 'deploy': {'busy': False, 'waiting': 2}}
    if parked:
        lanes['running'].remove(w2)
        lanes['parked'].insert(0, dict(w2, state='parked', step=None, reason='Paused by Arthur', reason_short='paused by you'))
        slots.update(cpu={'used': 1, 'limit': 1, 'waiting': 1}, deploy={'busy': True, 'waiting': 0})
    return {'updated_at': NOW - 3 + parked, 'lanes': lanes, 'slots': slots,
            'drain': {'active': False, 'unmerged': 0, 'threshold': 3, 'reason': None}, 'sky': {}}


DRIVER = L.QUICK + r'''
const { chromium } = require('playwright');
const fs = require('fs');
const [pagePath, protoPath, dataPath] = process.argv.slice(2), DATA = JSON.parse(fs.readFileSync(dataPath, 'utf8'));
async function open(browser, width) {
  const page = await (await browser.newContext({viewport: {width, height: 900}})).newPage();
  await page.addInitScript(QUICK);
  const st = {phase: 'a', errors: [], posts: [], answer: {pending: true}, answered: 0};
  page.on('pageerror', e => st.errors.push(e.message));
  await page.route('**/*', route => {
    const req = route.request(), path = new URL(req.url()).pathname, json = o => route.fulfill({contentType: 'application/json', body: JSON.stringify(o)});
    if (path === '/quests' || path === '/proto') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(path === '/proto' ? protoPath : pagePath, 'utf8')});
    if (path === '/api/quest-board') return json(DATA.boards[st.phase]);
    if (path === '/api/quest-request') { st.posts.push(JSON.parse(req.postData())); return json({ok: true, id: 'r1'}); }
    if (path.startsWith('/api/quest-request/')) { st.answered += st.answer.pending ? 0 : 1; return json(st.answer); }
    if (path.startsWith('/api/quest/')) return json(DATA.detail);
    if (path === '/api/me') return json({user: 'owner', can_write: true});
    return route.fulfill({status: 404, body: ''});
  });
  return {page, st};
}
const until = async (read, ok) => { const end = Date.now() + 9000; for (;;) { const v = await read(); if (ok(v) || Date.now() > end) return v; await new Promise(r => setTimeout(r, 50)); } };
// every finite glide, zoom and transition has ended; a state, never a fixed delay
const settle = page => page.waitForFunction(() => !document.getAnimations().some(a => a.playState === 'running' &&
  a.effect && a.effect.getComputedTiming().iterations !== Infinity), null, {timeout: 5000}).catch(() => {});
const when = (page, fn, arg) => page.waitForFunction(fn, arg, {timeout: 8000}).catch(() => {});
const tele = page => page.evaluate(() => { const css = (el, keys) => { const s = getComputedStyle(el); return keys.map(k => s[k]); }, t = document.getElementById('tele');
  return {box: css(t, ['fontSize', 'letterSpacing', 'color', 'fontWeight', 'textTransform', 'borderBottomColor', 'paddingBottom']), b: css(t.querySelector('b'), ['fontSize', 'letterSpacing', 'color', 'fontWeight']),
    items: [...t.children].map(x => x.textContent)}; });
const face = (page, id) => page.evaluate(id => { const c = document.querySelector('#board .card[data-id="' + id + '"]'), m = c.querySelector('.m'), seg = c.querySelector('.pbL .wait i');
  return {cls: c.className, lane: (c.previousElementSibling || {}).textContent, m: m.textContent, color: getComputedStyle(m).color, glow: getComputedStyle(c).animationName,
    seg: seg && getComputedStyle(seg).backgroundColor + ' ' + getComputedStyle(seg).animationName, now: c.querySelectorAll('.pbL .now').length}; }, id);
(async () => {
  const out = {}, browser = await chromium.launch();
  const strips = Promise.all([1280, 390].map(async w => { const has = fs.existsSync(protoPath), p = has && await open(browser, w);
    if (has) { await p.page.goto('http://quest.test/proto'); await p.page.waitForSelector('#tele b'); }      // the public copy has no prototype
    const q = await open(browser, w); await q.page.goto('http://quest.test/quests'); await q.page.waitForSelector('#tele b');
    out['tele' + w] = [has ? await tele(p.page) : null, await tele(q.page)]; if (w === 390) out.phoneErrors = q.st.errors; }));
  strips.catch(() => {});                // a failure is reported by the await below
  const {page, st} = await open(browser, 1280); await page.goto('http://quest.test/quests'); await page.waitForSelector('#board .card[data-id]');
  out.status = await page.evaluate(() => [document.getElementById('status').textContent, getComputedStyle(document.getElementById('status')).display, /slot is open|slots are in use/i.test(document.body.innerText)]);
  out.waiting = await face(page, 'w1aaaaaa');
  out.parked = await page.evaluate(() => [...document.querySelectorAll('.lane.build > .cap.sub, .lane.build > .card')].map(el => el.classList.contains('cap') ? el.textContent : el.dataset.id + ':' + el.className.replace(/ (fixed|iron|silver)/g, '') + ':' + el.querySelector('.m').textContent));
  await page.locator('#board .card[data-id="w1aaaaaa"]').click(); await page.waitForSelector('#pop .st');
  out.waitPop = await page.evaluate(() => [document.getElementById('pop').className, document.querySelector('#pop .st').textContent, document.querySelector('#pop .box p').textContent]);
  await page.keyboard.press('Escape'); await when(page, () => document.getElementById('pop').hidden); await settle(page);
  await page.locator('#board .card[data-id="p2aaaaaa"]').click(); await page.waitForSelector('#pop .st');
  out.parkedPop = await page.locator('#pop .st').textContent();
  await page.keyboard.press('Escape'); await when(page, () => document.getElementById('pop').hidden); await settle(page);
  // the timeline of a card that went live: newest step first, raw summaries only behind Log
  await page.locator('#board .card[data-id="d1aaaaaa"]').click(); await page.waitForSelector('#pop ol.tl li');
  const tl = () => page.evaluate(() => ({rows: [...document.querySelectorAll('#pop ol.tl > li')].map(li => li.firstChild.textContent + '|' + li.childNodes[1].textContent + '|' + [...li.querySelectorAll(':scope > div')].map(d => d.className + '=' + d.textContent).join('|')),
    text: document.getElementById('pop').textContent}));
  out.timeline = await tl();
  await page.locator('#pop [data-act="log"]').first().click(); await page.locator('#pop [data-act="log"]').nth(1).click();
  out.logged = await tl();
  out.foldBtn = await page.evaluate(() => { const b = document.querySelector('#pop ol.tl button.fold'), cs = getComputedStyle(b); return [b.getAttribute('aria-expanded'), cs.textDecorationLine, cs.textUnderlineOffset, cs.color]; });
  for (const b of await page.locator('#pop ol.tl button.fold').all()) await b.click();
  out.folded = await tl();
  out.foldOpen = await page.locator('#pop ol.tl button.fold').first().getAttribute('aria-expanded');
  await page.keyboard.press('Escape'); await when(page, () => document.getElementById('pop').hidden); await settle(page);
  // stop: back on the board at once, the card says stopping…; the scheduler refuses, then (second try) confirms
  const stop = async () => { await page.locator('#board .card[data-id="s1aaaaaa"]').click(); await page.waitForSelector('#pop [data-act="stop"]');
    const label = await page.locator('#pop [data-act="stop"]').textContent(), n = st.answered; await page.locator('#pop [data-act="stop"]').click();
    const f = await until(() => face(page, 's1aaaaaa'), v => v.m.includes('stopping…')); return [label, st.answered === n, f]; };   // said before the scheduler answered: counted, not timed (a loaded host)
  out.stop = await stop(); out.before = await face(page, 's1aaaaaa') && await page.evaluate(() => document.querySelector('.lane.build .card.run') === null);
  st.answer = {ok: false, msg: 'The scheduler did not confirm in time.'};
  out.failed = await until(() => face(page, 's1aaaaaa'), v => v.m.includes('not stopped'));
  out.failedStatus = await page.evaluate(() => [document.getElementById('status').textContent, document.getElementById('status').className]);
  st.answer = {pending: true}; out.again = await stop();
  st.answer = {ok: true, msg: 'Paused'};
  out.moved = await until(() => face(page, 's1aaaaaa'), v => v.cls.includes('held'));
  out.said = [await page.locator('#status').textContent(), await page.locator('#feed li').first().textContent(), st.posts];
  st.phase = 'b'; await page.evaluate(() => window.__tower.refresh()); await until(() => tele(page), v => v.items.includes('Test 1 / 1'));
  out.after = [await face(page, 's1aaaaaa'), (await tele(page)).items];
  out.errors = st.errors;
  await strips;
  await browser.close();
  console.log(JSON.stringify(out));
})().catch(error => { console.log(JSON.stringify({fail: String(error.stack || error.message || error)})); process.exit(0); });
'''


@unittest.skipUnless(L.NODE, 'node is not installed')
class RoundThreeInBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        data = {'boards': {'a': board(), 'b': board(True)}, 'detail': dict(L.detail(False), stages=[])}
        with tempfile.TemporaryDirectory(prefix='quest-round3-') as temp:
            paths = [os.path.join(temp, name) for name in ('driver.js', 'data.json')]
            for path, text in zip(paths, (DRIVER, json.dumps(data))):
                with open(path, 'w') as f:
                    f.write(text)
            env = dict(os.environ, NODE_PATH=os.environ.get('NODE_PATH', f'{L.TOOLS}/node_modules'),
                       PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH', f'{L.TOOLS}/ms-playwright'))
            proc = _util.browser_popen([L.NODE, paths[0], L.PAGE, PROTO, paths[1]], env=env)
            stdout, stderr = _util.browser_output(proc)
        try:
            cls.out = json.loads(stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            cls.out = {'fail': stderr or stdout}
        fail = cls.out.get('fail')
        if fail and any(mark in fail.lower() for mark in L.SKIP):
            raise unittest.SkipTest('browser cannot start here: ' + fail[:200])
        assert not fail, fail

    def test_slot_strip_has_the_prototype_s_values_and_shows_only_what_the_board_sends(self):
        for width, size in ((1280, '14.5px'), (390, '14.5px')):                  # larger type, Arthur 12-09: 14 / 13 px before
            proto, page = self.out[f'tele{width}']
            if proto or os.path.isdir(f'{_util.CORE}/design/proposals'):           # the public copy has no such folder; here a missing prototype is a failure
                self.assertEqual((page['box'], page['b']), (proto['box'], proto['b']), width)
            self.assertEqual(page['box'][:3], [size, '1.45px', 'rgb(161, 161, 166)'])
        self.assertEqual(self.out['tele1280'][1]['items'], ['Model 1 / 2', 'Deploy free', 'Waiting for deploy 2'])     # no test-slot data yet: no TEST item
        self.assertEqual(self.out['after'][1], ['Model 1 / 2', 'Test 1 / 1', 'Deploy busy', 'Waiting for test 1'])
        self.assertEqual(self.out['status'], ['', 'none', False])                  # #status only appears with an event message
        with open(L.PAGE, encoding='utf-8') as f:
            self.assertNotRegex(f.read(), '(?i)slot is open|slots are in use')
        self.assertEqual(self.out['errors'] + self.out['phoneErrors'], [])

    def test_timeline_is_one_row_per_step_newest_first_with_the_raw_text_behind_log(self):
        rows, text = self.out['timeline']['rows'], self.out['timeline']['text']
        self.assertEqual([r.split('|')[1].strip() for r in rows[:7]], [
            'Deployed · checks on the live site passed · 30 s', 'Waited for the deploy gate · 70 s', 'Merged · 30 s',
            'Review accepted (round 2) · gemini pro · 30 s', 'Review asked for changes · gemini pro · 30 s · skipped codex (no quota) · 1 blocker',
            'Tests passed · 312 passed · 30 s', 'Waited for the test slot · 2 min 40 s'])
        self.assertEqual(rows[7].split('|')[1].strip(), 'Build finished · claude sonnet · 30 s')          # a passed scope check is not a row
        self.assertNotIn('rv', rows[3].split('|', 2)[2].replace('foldrow', ''))          # collapsed by default: the boxes are not there yet
        self.assertNotIn('rv', rows[4].split('|', 2)[2])
        self.assertIn('foldrow=Notes · not blocking · 1 note', rows[3])
        self.assertEqual(self.out['foldBtn'][:3], ['false', 'underline', '3px'])
        folded = self.out['folded']['rows']
        self.assertIn('rv note zh=Notes · not blocking不擋合併的備註', folded[3])
        self.assertIn('rv zh=The review asked for changes退回的原因', folded[4])
        self.assertEqual(self.out['foldOpen'], 'true')
        for raw in RAW:
            self.assertNotIn(raw[:8], text)
            self.assertIn(raw, self.out['logged']['text'])
        self.assertIn('|tech=' + RAW[0], self.out['logged']['rows'][0])

    def test_a_card_waiting_for_the_test_slot_stays_in_its_slot_grey_and_dark(self):
        w = self.out['waiting']
        self.assertNotIn('run', w['cls'].split())
        self.assertEqual((w['glow'], w['seg'], w['now']), ('none', 'rgb(110, 110, 115) none', 0))        # grey, not ice blue, no breath
        self.assertIn('· test · waiting for the test slot', w['m'])
        self.assertEqual(self.out['waitPop'], ['pop iron', 'Waiting for the test slot · next in line · round 1',
                                               'The change is built. Tests run one at a time on this host, so it waits for its turn.'])

    def test_stop_goes_back_to_the_board_and_the_card_tells_what_happened(self):
        label, fast, face = self.out['stop']
        self.assertEqual((label, fast), ('Stop and pause', True))
        self.assertIn('· stopping…', face['m'])
        self.assertEqual((face['glow'], face['seg']), ('none', 'rgb(110, 110, 115) none'))
        self.assertTrue(self.out['before'])
        self.assertIn('· not stopped', self.out['failed']['m'])
        self.assertEqual((self.out['failed']['color'], self.out['failedStatus'][1]), ('rgb(255, 69, 58)', 'bad'))   # --bad
        self.assertEqual(self.out['again'][0], 'Try stopping again')
        # stopped by Arthur: it waits on him, so it lists under 'waiting for you' until the snapshot catches up
        self.assertEqual((self.out['moved']['lane'], self.out['moved']['m']), ('Parked · waiting for you', 'S1AA · dev · parked · stopped by you'))
        said, feed, posts = self.out['said']
        self.assertEqual((said, feed[5:]), ('S1AA is parked · stopped by you.',) * 2)
        self.assertEqual(posts, [{'action': 'pause', 'quest': 's1aaaaaa'}] * 2)                          # the existing request, no new API
        self.assertIn('parked · paused by you', self.out['after'][0]['m'])                                # the snapshot caught up

    def test_parked_is_two_groups_and_only_waiting_for_you_is_warm(self):
        # Arthur 12-09: waiting for the owner is not an error. Those cards take the board's warm waiting-for-you light, not red;
        # only cards the system parked glow red.
        self.assertEqual([x for x in self.out['parked'][:4] if x.startswith('Parked')], ['Parked · waiting for you', 'Parked · the system is on it'])
        you, sys_ = self.out['parked'][1], self.out['parked'][3]
        self.assertIn(' warm ', ' ' + you.split(':')[1] + ' '); self.assertNotIn(' err ', ' ' + you.split(':')[1] + ' ')
        self.assertIn(' err ', ' ' + sys_.split(':')[1] + ' '); self.assertNotIn(' warm ', ' ' + sys_.split(':')[1] + ' ')

    def test_parked_groups_explain_why_the_cards_wait(self):
        self.assertEqual(self.out['parked'][:4], ['Parked · waiting for you', 'p1aaaaaa:card warm held:P1AA · dev · parked · needs your decision',
                                                   'Parked · the system is on it', 'p2aaaaaa:card err held:P2AA · dev · parked · waiting for quota'])
        self.assertEqual(self.out['parkedPop'], 'Parked · the system is on it · waiting for quota')


class HungBrowserSubprocess(unittest.TestCase):
    def test_a_hung_subprocess_fails_alone_with_a_clear_message_and_is_killed(self):
        proc = subprocess.Popen(['sleep', '30'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        with self.assertRaises(AssertionError) as caught:
            _util.browser_output(proc, timeout=1)
        self.assertIn('browser subprocess hung', str(caught.exception))
        self.assertIsNotNone(proc.poll())
        self.assertLessEqual(_util.BROWSER_TIMEOUT, 90)

    def test_a_subprocess_started_at_import_counts_its_limit_from_its_start(self):
        from unittest import mock
        self.assertLessEqual(_util.BROWSER_GRACE, 5)
        proc = _util.browser_popen(['sleep', '30'])
        proc.started -= 89.5    # launched at import, the class reaches it 89.5 s later: the wait is the short grace, not 90 s more
        began = time.monotonic()
        with mock.patch.object(_util, 'BROWSER_GRACE', 1), \
                self.assertRaisesRegex(AssertionError, 'within 90 s of its start'):    # 1 s grace: same rule, 4 s less waiting
            _util.browser_output(proc)
        self.assertLess(time.monotonic() - began, 1 + 2)
        self.assertIsNotNone(proc.poll())


if __name__ == '__main__':
    unittest.main()

