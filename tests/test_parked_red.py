"""System-parked cards glow red. Cards that wait for the owner use the board's static warm treatment
under 'Parked · waiting for you', in the mothership map, and when opened.

First half: quest_board's classification for the seven cards parked on 12-09, and for the system's own parks. Second half:
the page rendered offline in a real browser (skipped only when the browser cannot start here). Set PARKED_RED_SHOTS to a
folder to also save the board, an opened parked card, and the mothership map at 390x844 / 1280x800."""
import _util
import json, os, tempfile, unittest

import quest_board
import test_quest_board as QB
import test_quest_board_layout as L
from test_quest_mothership import board as fleet_board, card

OWNER = {'owner': 'arthur', 'text': 'Visual front-end: design loop with Arthur (12-04 decision).'}
# The seven cards parked on 12-09, as their Backlog entries are written (texts shortened), with the expected reason code.
OWNER_CASES = {
    'design-a': ({'paused_reason': dict(OWNER)}, 'owner-hold'),
    'design-b': ({'paused_reason': dict(OWNER)}, 'owner-hold'),
    'design-c': ({'paused_reason': dict(OWNER)}, 'owner-hold'),
    'micro-hosts': ({'paused': True, 'paused_reason': {'owner': 'arthur', 'text': 'Micro hosts: step-by-step with Arthur'}}, 'owner-hold'),
    'sign-ins': ({'paused': True, 'paused_reason': {'owner': 'Arthur', 'text': 'Needs Arthur present: account sign-ins'}}, 'owner-hold'),
    'by-arthur': ({'paused_reason': 'paused by Arthur'}, 'owner-paused'),
    'work-machine': ({'blocked_on': {'owner': 'arthur', 'text': 'he says when to start'}}, 'owner-hold'),
}
SYSTEM_CASES = {
    'tests': {'paused_reason': 'test still failing after 2 round(s): (failures=1)'},
    'chain': {'paused_reason': 'chain predecessor abc parked'},
    'quota': {'paused_reason': 'waiting for quota: codex has no quota to dispatch'},
    'bare': {},
}


class ParkedBoardTests(unittest.TestCase):
    setUp, write, card, board = QB.QuestBoardTest.setUp, QB.QuestBoardTest.write, QB.QuestBoardTest.card, QB.QuestBoardTest.board

    def test_reason_code_for_each_owner_case_and_none_for_the_system(self):
        for qid, (fields, code) in OWNER_CASES.items():
            self.assertEqual(quest_board._owner_wait(dict(fields, id=qid, status='paused')), code, qid)
        self.assertEqual(quest_board._owner_wait({'paused_reason': 'Paused on the board 12-09'}), 'owner-paused')
        self.assertEqual(quest_board._owner_wait({'needs_arthur': {'category': 'design', 'because': 'pick a look'}}), 'owner-decision')
        self.assertIsNone(quest_board._owner_wait({'paused_reason': {'owner': 'scheduler', 'text': 'x'}}))
        for qid, fields in SYSTEM_CASES.items():
            self.assertIsNone(quest_board._owner_wait(dict(fields, id=qid, status='paused')), qid)

    def test_board_lists_owner_cards_under_waiting_for_you(self):
        cases = {**OWNER_CASES,
                 'board-pause': ({'paused_reason': 'Paused on the board', 'children': ['child']}, 'owner-paused'),
                 'other-category': ({'needs_arthur': {'category': 'design'}}, 'owner-decision')}
        cards = [self.card(qid, status='paused', **fields) for qid, (fields, _) in cases.items()]
        cards += [self.card(qid, status='paused', **fields) for qid, fields in SYSTEM_CASES.items()]
        cards.append(self.card('child', parent='board-pause'))
        board = self.board(cards)
        parked = {c['id']: c for c in board['lanes']['parked']}
        owner = {qid: c['needs_owner'] for qid, c in parked.items()}
        self.assertEqual(owner, {**dict.fromkeys(cases, True), **dict.fromkeys(SYSTEM_CASES, False)})
        self.assertEqual(parked['board-pause']['reason_short'], 'paused by you')
        # the reason code is published next to the board by id (the board schema is closed), only for owner cards
        with open(self.path / 'quest-board-causes.json', encoding='utf-8') as f:
            codes = json.load(f)['owner_wait']
        self.assertEqual(codes, {qid: code for qid, (_, code) in cases.items()})
        self.assertEqual(board['sky']['needs_owner'], 0)      # the home page's lighthouse still counts decisions only

    def test_one_class_carries_the_colours(self):
        with open(L.PAGE, encoding='utf-8') as f:
            html = f.read()
        self.assertEqual(html.count('.card.err .f,.pop.err .pf{background:var(--bad)}'), 1)
        self.assertIn('.card.warm .m b,.pop.warm .st b{color:var(--warm)}', html)   # the existing token, no new colour


def red_board():
    b = fleet_board('fleet')
    queued = b['lanes']['queued']
    kids = queued[0]['fleet']['children']
    kids[3].update(state='running', step='test', title='Brief API scope check')  # Exercise a stale map row after a stop.
    # The current API omits needs_owner from fleet rows. Only the full parked card has it.
    kids[4].update(state='parked', title='Pause the brief backfill')
    k4, k5 = (next(c for c in queued if c['id'] == kid['id']) for kid in kids[3:5])
    queued.remove(k4)
    queued.remove(k5)
    b['lanes']['parked'] = [
        card('p1aaaaaa', 'Paused by you', state='parked', needs_owner=True, reason='paused by Arthur', reason_short='paused by you'),
        card('p2aaaaaa', 'Tests failed', state='parked', reason='test still failing', reason_short='tests failed'),
        dict(k4, state='parked', title=kids[3]['title'], reason='scope check failed', reason_short='scope check failed'),
        dict(k5, state='parked', title=kids[4]['title'], needs_owner=True, reason='Paused on the board', reason_short='paused by you')]
    # A paused mothership is listed with the other owner-paused cards and still opens its map.
    mom = json.loads(json.dumps(b['lanes']['queued'][0]))
    mom.update(id='m2aaaaaa', title='Parked mothership', state='parked', needs_owner=True, reason='Paused on the board')
    for n, kid in enumerate(mom['fleet']['children']):
        kid.update(id='j%daaaaaa' % (n + 1), state='parked')
    b['lanes']['parked'].append(mom)
    # A mothership the system parked stays an error: red on the board and when opened.
    sys_mom = json.loads(json.dumps(mom))
    sys_mom.update(id='m3aaaaaa', title='System-parked mothership', needs_owner=False, reason='review failed twice')
    for n, kid in enumerate(sys_mom['fleet']['children']):
        kid.update(id='h%daaaaaa' % (n + 1))
    b['lanes']['parked'].append(sys_mom)
    return b


DRIVER = L.QUICK + r'''
const { chromium } = require('playwright');
const fs = require('fs');
const [pagePath, dataPath, shots] = process.argv.slice(2), DATA = JSON.parse(fs.readFileSync(dataPath, 'utf8'));
const look = el => {
  const opened = el.classList.contains('pop');
  const frame = el.querySelector(opened ? '.pf' : '.f');
  const meta = el.querySelector(opened ? '.st' : '.m');
  const emphasis = meta.querySelector('b');
  return {cls: el.className, frame: getComputedStyle(frame).backgroundColor, glow: getComputedStyle(el).filter,
    meta: getComputedStyle(meta).color, emphasis: emphasis && getComputedStyle(emphasis).color, text: meta.textContent};
};
// every finite glide and zoom has ended: a state, never a fixed delay
const settle = page => page.waitForFunction(() => !document.getAnimations().some(a => a.playState === 'running' &&
  a.effect && a.effect.getComputedTiming().iterations !== Infinity), null, {timeout: 5000}).catch(() => {});
(async () => {
  const out = {errors: []}, browser = await chromium.launch();
  await Promise.all([[1280, 800], [390, 844]].map(async ([w, h]) => {      // both sizes at once
    const page = await (await browser.newContext({viewport: {width: w, height: h}})).newPage();
    page.on('pageerror', e => out.errors.push(e.message));
    await page.addInitScript(QUICK);
    await page.route('**/*', route => { const path = new URL(route.request().url()).pathname, json = o => route.fulfill({contentType: 'application/json', body: JSON.stringify(o)});
      if (path === '/quests') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(pagePath, 'utf8')});
      if (path === '/api/quest-board') return json(DATA.board);
      if (path.startsWith('/api/quest/')) return json(DATA.detail);
      if (path === '/api/me') return json({user: 'owner', can_write: true});
      return route.fulfill({status: 404, body: ''}); });
    await page.goto('http://quest.test/quests'); await page.waitForSelector('#board .card[data-id="p1aaaaaa"]');
    await page.addStyleTag({content: '*{animation:none!important;transition:none!important}'});
    const more = page.locator('.lane.build .lnk.more[data-more="p"]');
    if (await more.count()) { await more.click(); await page.waitForSelector('#board .card[data-id="m3aaaaaa"]'); }
    const entries = await page.locator('.lane.build > .cap.sub, .lane.build > .card').all();
    const cards = await Promise.all(entries.map(async el => {
      const id = await el.getAttribute('data-id');
      return id ? [id, await el.evaluate(look)] : await el.textContent();
    }));
    if (shots) {
      await page.locator('.lane.build > .nm').evaluate(el => el.scrollIntoView({block: 'start'}));
      await page.screenshot({path: shots + '/board-' + w + '.png'});
    }
    await page.locator('#board .card[data-id="p1aaaaaa"]').click(); await page.waitForSelector('#pop .st');
    const pop = await page.locator('#pop').evaluate(look);
    if (shots) { await settle(page); await page.screenshot({path: shots + '/opened-' + w + '.png'}); }
    await page.keyboard.press('Escape'); await page.waitForFunction(() => document.getElementById('pop').hidden);
    await page.locator('#board .card[data-id="p2aaaaaa"]').click(); await page.waitForSelector('#pop .st');
    const sysPop = await page.locator('#pop').evaluate(look);
    await page.keyboard.press('Escape'); await page.waitForFunction(() => document.getElementById('pop').hidden);
    await page.locator('#board .card[data-id="m1aaaaaa"]').click(); await page.waitForSelector('#pop .map .node .card[data-id="k4aaaaaa"]');
    const mapCard = id => page.locator('#pop .map .node .card[data-id="' + id + '"]');
    const nodes = await Promise.all(['k3aaaaaa', 'k4aaaaaa', 'k5aaaaaa'].map(id => mapCard(id).evaluate(look)));
    if (shots) {
      await settle(page);
      if (w === 390) await page.locator('#pop .map .card[data-id="k4aaaaaa"]').evaluate(el => el.scrollIntoView({block: 'center'}));
      await page.screenshot({path: shots + '/mothership-' + w + '.png'});
    }
    await mapCard('k5aaaaaa').click(); await page.waitForSelector('#pop .st');
    const kidPop = await page.locator('#pop').evaluate(look);
    const mom = await page.locator('#board .card[data-id="m2aaaaaa"]').evaluate(look);
    await page.keyboard.press('Escape'); await page.waitForFunction(() => document.getElementById('pop').hidden);
    await page.locator('#board .card[data-id="m2aaaaaa"]').click(); await page.waitForSelector('#pop .st');
    const momPop = await page.locator('#pop').evaluate(look);
    await page.keyboard.press('Escape'); await page.waitForFunction(() => document.getElementById('pop').hidden);
    const sysMom = await page.locator('#board .card[data-id="m3aaaaaa"]').evaluate(look);
    await page.locator('#board .card[data-id="m3aaaaaa"]').click(); await page.waitForSelector('#pop .st');
    const sysMomPop = await page.locator('#pop').evaluate(look);
    out[w] = {cards, pop, sysPop, nodes, kidPop, mom, momPop, sysMom, sysMomPop};
  }));
  await browser.close();
  console.log(JSON.stringify(out));
})().catch(error => { console.log(JSON.stringify({fail: String(error.stack || error.message || error)})); process.exit(0); });
'''
RED = 'rgb(255, 69, 58)'                                                   # --bad
WARM = 'rgb(255, 244, 214)'                                                # --warm


@unittest.skipUnless(L.NODE, 'node is not installed')
class ParkedGlowsRed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        data = {'board': red_board(), 'detail': dict(L.detail(False), stages=[])}
        with tempfile.TemporaryDirectory(prefix='parked-red-') as temp:
            paths = [os.path.join(temp, name) for name in ('driver.js', 'data.json')]
            for path, text in zip(paths, (DRIVER, json.dumps(data))):
                with open(path, 'w') as f:
                    f.write(text)
            env = dict(os.environ, NODE_PATH=os.environ.get('NODE_PATH', f'{L.TOOLS}/node_modules'),
                       PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH', f'{L.TOOLS}/ms-playwright'))
            args = [L.NODE, paths[0], os.environ.get('PARKED_RED_PAGE', L.PAGE), paths[1]] + [p for p in [os.environ.get('PARKED_RED_SHOTS')] if p]
            stdout, stderr = _util.browser_output(_util.browser_popen(args, env=env))
        try:
            cls.out = json.loads(stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            cls.out = {'fail': stderr or stdout}
        fail = cls.out.get('fail')
        if fail and any(mark in fail.lower() for mark in L.SKIP):
            raise unittest.SkipTest('browser cannot start here: ' + fail[:200])
        assert not fail, fail

    def assertRed(self, look, what):
        self.assertIn('err', look['cls'].split(), what)
        self.assertEqual(look['frame'], RED, what)
        self.assertIn('drop-shadow', look['glow'], what)
        self.assertIn('srgb 1 0.270588 0.227451', look['glow'], what)          # --bad mixed toward transparent

    def assertWarm(self, look, what):
        self.assertIn('warm', look['cls'].split(), what)
        self.assertNotIn('err', look['cls'].split(), what)
        self.assertNotEqual(look['frame'], RED, what)
        self.assertEqual(look['glow'], 'none', what)
        self.assertNotIn(RED, (look['meta'], look['emphasis']), what)        # no red text

    def test_every_parked_card_in_the_slots_column_uses_its_group_treatment(self):
        for w in ('1280', '390'):
            cards = self.out[w]['cards']
            heads = [c for c in cards if isinstance(c, str)]
            self.assertEqual(heads, ['Parked · waiting for you', 'Parked · the system is on it'], w)
            group, ids = None, {}
            for c in cards:
                if isinstance(c, str):
                    group = c
                else:
                    qid, look = c
                    ids.setdefault(group, []).append(qid)
                    if group == heads[0]:
                        self.assertWarm(look, f'{w} {qid}')
                        self.assertEqual(look['meta'], WARM, f'{w} {qid}')
                    else:
                        self.assertRed(look, f'{w} {qid}')
                        self.assertEqual(look['meta'], RED, f'{w} {qid}')
                        self.assertNotIn('warm', look['cls'].split(), f'{w} {qid}')
            self.assertEqual(ids, {heads[0]: ['p1aaaaaa', 'k5aaaaaa', 'm2aaaaaa'],
                                   heads[1]: ['p2aaaaaa', 'k4aaaaaa', 'm3aaaaaa']}, w)

    def test_opened_parked_card_has_a_red_frame(self):
        for w in ('1280', '390'):
            pop = self.out[w]['sysPop']
            self.assertRed(pop, w)
            self.assertTrue(pop['text'].startswith('Parked · the system is on it'), w)
            self.assertEqual(pop['meta'], RED, w)
            self.assertNotEqual(pop['frame'], self.out[w]['pop']['frame'], w)   # the owner's card opens warm

    def test_parked_mothership_is_red_on_the_board_and_when_opened(self):
        for w in ('1280', '390'):
            self.assertRed(self.out[w]['sysMom'], w)
            self.assertEqual(self.out[w]['sysMom']['meta'], RED, w)
            self.assertRed(self.out[w]['sysMomPop'], w)
            self.assertTrue(self.out[w]['sysMomPop']['text'].startswith('Parked · the system is on it'), w)
            self.assertEqual(self.out[w]['sysMomPop']['meta'], RED, w)

    def test_system_parked_cards_are_red_and_owner_cards_are_warm(self):
        for w in ('1280', '390'):
            cards = self.out[w]['cards']
            heads = [c for c in cards if isinstance(c, str)]
            self.assertEqual(heads, ['Parked · waiting for you', 'Parked · the system is on it'], w)
            parked = {c[0]: c[1] for c in cards if not isinstance(c, str) and c[0] in ('p1aaaaaa', 'p2aaaaaa', 'k4aaaaaa')}
            self.assertEqual(set(parked), {'p1aaaaaa', 'p2aaaaaa', 'k4aaaaaa'}, w)
            for qid in ('p2aaaaaa', 'k4aaaaaa'):
                self.assertRed(parked[qid], f'{w} {qid}')
                self.assertEqual(parked[qid]['meta'], RED, f'{w} {qid}')
                self.assertNotIn('warm', parked[qid]['cls'].split(), f'{w} {qid}')
            yours = parked['p1aaaaaa']
            self.assertWarm(yours, w)
            self.assertEqual(yours['meta'], WARM, w)
            # the two groups look different: frame, glow and meta colour
            for key in ('frame', 'glow', 'meta'):
                self.assertNotEqual(yours[key], parked['p2aaaaaa'][key], f'{w} {key}')

    def test_opened_owner_card_is_warm_not_red(self):
        for w in ('1280', '390'):
            pop = self.out[w]['pop']
            self.assertWarm(pop, w)
            self.assertTrue(pop['text'].startswith('Parked · waiting for you'), w)
            self.assertEqual(pop['emphasis'], WARM, w)

    def test_owner_paused_mothership_is_warm_on_the_board_and_when_opened(self):
        for w in ('1280', '390'):
            self.assertWarm(self.out[w]['mom'], w)
            self.assertWarm(self.out[w]['momPop'], w)
            self.assertTrue(self.out[w]['momPop']['text'].startswith('Parked · waiting for you'), w)

    def test_parked_child_in_the_mothership_map_is_red_and_others_are_not(self):
        for w in ('1280', '390'):
            running, system, _ = self.out[w]['nodes']
            self.assertRed(system, w)
            self.assertEqual(system['meta'], RED, w)
            self.assertTrue(system['text'].endswith(' · parked'), w)
            self.assertNotIn('flt', system['cls'].split(), w)
            self.assertNotIn('err', running['cls'].split(), w)
            self.assertNotEqual(running['frame'], RED, w)
        self.assertEqual(self.out['errors'], [])

    def test_mothership_map_and_opened_child_use_the_full_parked_card_status(self):
        for w in ('1280', '390'):
            owner = self.out[w]['nodes'][2]
            self.assertWarm(owner, w)
            self.assertEqual(owner['meta'], WARM, w)
            self.assertTrue(owner['text'].endswith(' · paused by you'), w)
            self.assertNotIn('flt', owner['cls'].split(), w)
            pop = self.out[w]['kidPop']
            self.assertWarm(pop, w)
            self.assertEqual(pop['emphasis'], WARM, w)
            self.assertTrue(pop['text'].startswith('Parked · waiting for you · paused by you'), w)

if __name__ == '__main__':
    unittest.main()
