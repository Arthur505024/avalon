"""A cross-vendor recheck in a slot shows as a recheck, not as the closed card it checks (QUEST 450efc8b).

The board data marks the occupant (kind recheck, original card, merge, vendor, start); the page draws it tagged Recheck with
its lights at Review, and opening it shows the recheck with a link to the original card. Other work without a card is
kind system. RECHECK_SHOTS=<dir> also saves 390 and 1280 screenshots there."""
import _util
import paths    # defaults for host paths are written only in paths.py
import json, os, shutil, sys, tempfile, time, unittest
from pathlib import Path

import quest_board
import scheduler

NOW = int(time.time())
NODE = next((p for p in (os.path.join(os.path.expanduser(paths.DEFAULTS['OWNER_HOME']), '.local/node/bin/node'),) if os.path.exists(p)), None) or shutil.which('node')
TOOLS = os.path.join(paths.DEFAULTS['ROOT'], 'tools', 'browser')
PAGE = os.environ.get('RECHECK_PAGE') or f'{_util.CORE}/hub-web/quest.html'
SKIP = ('sandbox', 'operation not permitted', 'eperm', 'eacces', 'namespace', 'permission denied', "executable doesn't exist",
        'cannot find module', 'requires node.js')


def task(qid, title, status='done'):
    return {'id': qid, 'title': title, 'status': status, 'priority': 'P1', 'grade': 'simple',
            'contract': {'done_when': 'x', 'allowed_paths': ['f.py'], 'verify': ['t']}}


class RecheckOccupantData(unittest.TestCase):
    def occupants(self, running, cards, queue=False):      # queue False: no recheck-queue file at all
        with tempfile.TemporaryDirectory() as d:
            if queue is not False:
                (Path(d) / 'recheck-queue.json').write_text(json.dumps({'items': [], 'running': queue, 'sent': {}}))
            cfg = scheduler.load_config(_util.fixture_config('scheduler.json'))
            snap = {'now': NOW, 'running': running, 'data_at': NOW, 'taipei_hm': '11:00', 'quota_ok': {'claude': True},
                    'unmerged_count': 0, 'psi_cpu': 1, 'psi_mem': 1, 'quests': scheduler._quests(cards)}
            quest_board.publish(Path(d), {c['id']: c for c in cards}, snap, cfg, [], scheduler._board_queue)
            return json.loads((Path(d) / 'quest-board.json').read_text())['slots']['occupants']

    def test_recheck_occupant_names_card_merge_vendor_and_start(self):
        run = {'id': 'c1', 'merge_sha': '0232d20abcdef', 'vendor': 'grok', 'step_started': NOW - 600, 'title': 'old title'}
        got = self.occupants([{'id': 'dispatch:recheck:c1', 'chain': None}], [task('c1', 'Fix the thing')], run)
        self.assertEqual(got, [{'chain': None, 'quests': [{'id': 'dispatch:recheck:c1', 'title': 'Cross-vendor recheck · Fix the thing'}],
                                'kind': 'recheck', 'card': 'c1', 'card_title': 'Fix the thing', 'merge': '0232d20abcdef',
                                'vendor': 'grok', 'started': NOW - 600}])

    def test_recheck_without_queue_file_still_marked(self):
        got = self.occupants([{'id': 'dispatch:recheck:c1', 'chain': None}], [task('c1', 'Fix')])
        self.assertEqual((got[0]['kind'], got[0]['card'], got[0]['vendor'], got[0]['started']), ('recheck', 'c1', None, None))

    def test_recheck_that_ended_this_tick_frees_the_slot(self):
        # the scheduler read the job as running, then the recheck queue took the ACCEPT in the same tick
        got = self.occupants([{'id': 'dispatch:recheck:c1', 'chain': None}], [task('c1', 'Fix')], None)
        self.assertEqual(got, [])
        got = self.occupants([{'id': 'dispatch:recheck:c1', 'chain': None}], [task('c1', 'Fix'), task('c2', 'Next')],
                             {'id': 'c2', 'merge_sha': 'abc', 'vendor': 'grok', 'step_started': NOW})
        self.assertEqual(got, [])

    def test_other_work_without_a_card_is_system_and_a_card_has_no_kind(self):
        got = self.occupants([{'id': 'dispatch:final-check:m1', 'chain': None}], [task('m1', 'Mothership')])
        self.assertEqual((got[0]['kind'], got[0]['label'], got[0]['card'], got[0]['ref']), ('system', 'Final check', 'm1', None))
        got = self.occupants([{'id': 'dispatch:rule-proposal:0123456789ab', 'chain': None}], [])     # a proposal id is not a card
        self.assertEqual((got[0]['label'], got[0]['card'], got[0]['ref']), ('Rule proposal review', None, '0123456789ab'))
        got = self.occupants([{'id': 'dispatch:3f2a9c1e-77b0-4d1e-9a52-6c0d8e1f2a3b', 'chain': None}], [])   # weekly tidy: no request
        self.assertEqual((got[0]['label'], got[0]['card'], got[0]['ref']), ('Background job', None, None))
        got = self.occupants([{'id': 'r1', 'chain': None}], [task('r1', 'Running', 'running')])
        self.assertNotIn('kind', got[0])


def card(qid, title, state, step, **more):
    return dict({'id': qid, 'title': title, 'priority': 'P1', 'grade': 'dev', 'state': state, 'step': step, 'chain': None, 'after': [], 'excl': [],
                 'needs_owner': False, 'failed': False, 'sealed': False, 'run': {'round': 1, 'started': NOW - 300, 'ended': NOW - 4000}}, **more)


def board(now):
    r1 = card('r1aaaaaa', 'Normal running card', 'running', 'test')
    orig = card('d50925ba', 'Board: original card', 'closed', 'done')
    recheck = {'chain': None, 'quests': [{'id': 'dispatch:recheck:d50925ba', 'title': 'Cross-vendor recheck · Board: original card'}],
               'kind': 'recheck', 'card': 'd50925ba', 'card_title': 'Board: original card', 'merge': '0232d20ffff', 'vendor': 'grok', 'started': now - 720}
    rule = {'chain': None, 'quests': [{'id': 'dispatch:rule-proposal:0123456789ab', 'title': 'Other scheduler work · dispatch:rule-proposal:0123456789ab'}],
            'kind': 'system', 'label': 'Rule proposal review', 'card': None, 'ref': '0123456789ab'}
    return {'updated_at': now - 3, 'lanes': {'queued': [], 'running': [r1], 'review': [], 'deploy': [], 'live': [orig], 'parked': []},
            'slots': {'capacity': 3, 'used': 3, 'occupants': [{'chain': None, 'quests': [{'id': r1['id'], 'title': r1['title']}]}, recheck, rule]},
            'drain': {'active': False, 'unmerged': 0, 'threshold': 3, 'reason': None}, 'sky': {}}


DRIVER = r'''
const { chromium } = require('playwright');
const fs = require('fs');
const [pagePath, dataPath, shots] = process.argv.slice(2);
const DATA = JSON.parse(fs.readFileSync(dataPath, 'utf8'));
const OFF = DATA.now * 1000 - Date.now();   // the page clock follows the test's clock (pinned, or shifted by the nightly clock-shift)
const popText = page => page.evaluate(() => { const p = document.getElementById('pop'), h = p.querySelector('h2'); return p.hidden || !h ? null : {h: h.textContent, st: p.querySelector('.st').textContent, t: p.textContent, now: (p.querySelector('.pbL .now span') || {}).textContent, at: Date.now() / 1000}; });
async function until(read, ok) { const end = Date.now() + 5000; for (;;) { const v = await read(); if ((v && ok(v)) || Date.now() > end) return v; await new Promise(r => setTimeout(r, 50)); } }
(async () => {
  const out = {errors: []}, browser = await chromium.launch();
  for (const [name, opts] of [['wide', {viewport: {width: 1280, height: 900}}], ['phone', {viewport: {width: 390, height: 844}, hasTouch: true, isMobile: true}]]) {
    const ctx = await browser.newContext(opts), page = await ctx.newPage();
    await ctx.addInitScript(off => { const real = Date.now.bind(Date); Date.now = () => real() + off; }, OFF);
    page.on('pageerror', e => out.errors.push(e.message));
    await page.route('**/*', route => { const path = new URL(route.request().url()).pathname, json = o => route.fulfill({contentType: 'application/json', body: JSON.stringify(o)});
      if (path === '/quests') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(pagePath, 'utf8')});
      if (path === '/api/quest-board') return json(DATA.board);
      if (path.startsWith('/api/quest/')) return json(DATA.detail);
      if (path === '/api/me') return json({user: 'owner', can_write: true});
      return route.fulfill({status: 404, body: ''}); });
    await page.goto('http://quest.test/quests'); await page.waitForSelector('#board .lane.build .card[data-id]');
    const slot = id => page.evaluate(i => { const el = document.querySelector('.lane.build .card[data-id="' + i + '"]'); if (!el) return null; const tag = el.querySelector('.tag');
      return {tag: tag ? tag.textContent : null, now: (el.querySelector('.pbL .now span') || {}).textContent, meta: el.querySelector('.m').textContent, title: el.querySelector('.t').textContent, pop: el.dataset.pop || null, at: Date.now() / 1000}; }, id);
    const r = {recheck: await slot('dispatch:recheck:d50925ba'), normal: await slot('r1aaaaaa'), system: await slot('dispatch:rule-proposal:0123456789ab')};
    if (shots) await page.screenshot({path: shots + '/board-' + opts.viewport.width + '.png'});
    await page.locator('.lane.build .card[data-id="dispatch:recheck:d50925ba"]').click();
    r.opened = await until(() => popText(page), v => v.st.includes('Rechecking') || v.st.includes('Closed'));
    if (shots) { await page.waitForFunction(() => !document.getAnimations().some(a => a.playState === 'running' && a.effect && a.effect.getComputedTiming().iterations !== Infinity), null, {timeout: 5000}).catch(() => {}); await page.screenshot({path: shots + '/opened-' + opts.viewport.width + '.png'}); }
    const link = page.locator('#pop [data-act="orig"]');
    if (await link.count()) { await link.click(); r.orig = await until(() => popText(page), v => v.h === 'Board: original card'); }
    await page.evaluate(() => window.__tower.closePop(true));
    await page.locator('.lane.build .card[data-id="dispatch:rule-proposal:0123456789ab"]').click();
    r.sysOpened = await until(() => popText(page), v => v.h.includes('Rule proposal'));
    await page.evaluate(() => window.__tower.closePop(true));
    // the same snapshot two minutes later (only the page clock moves): the slot's minutes follow
    await page.evaluate(() => { const real = Date.now.bind(Date); Date.now = () => real() + 120000; });
    await new Promise(res => setTimeout(res, 1500)); r.later = await slot('dispatch:recheck:d50925ba');
    out[name] = r; await page.context().close();
  }
  await browser.close(); console.log(JSON.stringify(out));
})().catch(error => { console.log(JSON.stringify({fail: String(error.stack || error.message || error)})); process.exit(0); });
'''


@unittest.skipUnless(NODE, 'node is not installed')
class RecheckSlotInBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp, cls.now = tempfile.mkdtemp(prefix='recheck-slot-'), int(time.time())
        detail = {'id': 'd50925ba', 'title': 'Board: original card', 'priority': 'P1', 'grade': 'dev', 'added': NOW - 9000, 'contract': {}, 'rounds': []}
        paths = [os.path.join(temp, n) for n in ('driver.js', 'data.json')]
        for path, text in zip(paths, (DRIVER, json.dumps({'board': board(cls.now), 'detail': detail, 'now': time.time()}))):
            Path(path).write_text(text)
        env = dict(os.environ, NODE_PATH=os.environ.get('NODE_PATH', f'{TOOLS}/node_modules'),
                   PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH', f'{TOOLS}/ms-playwright'))
        proc = _util.browser_popen([NODE, paths[0], PAGE, paths[1]] + ([os.environ['RECHECK_SHOTS']] if os.environ.get('RECHECK_SHOTS') else []), env=env)
        stdout, stderr = _util.browser_output(proc)
        shutil.rmtree(temp, True)
        try:
            cls.out = json.loads(stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            cls.out = {'fail': stderr or stdout}
        fail = cls.out.get('fail')
        if fail and any(mark in fail.lower() for mark in SKIP):
            raise unittest.SkipTest('browser cannot start here: ' + fail[:200])
        assert not fail, fail

    def test_no_script_errors(self):
        self.assertEqual(self.out['errors'], [])

    def test_recheck_slot_is_tagged_with_lights_at_review(self):
        for name in ('wide', 'phone'):
            got = self.out[name]['recheck']
            self.assertEqual((got['tag'], got['now'], got['pop']), ('Recheck', 'review', 'dispatch:recheck:d50925ba'), name)
            self.assertEqual(got['meta'], f'Rechecking merge 0232d20 · grok · {self.mins(got)} min', name)
            later = self.out[name]['later']                 # no new snapshot, two minutes on: the minutes still count
            self.assertEqual(later['meta'], f'Rechecking merge 0232d20 · grok · {self.mins(later)} min', name)
            self.assertGreaterEqual(self.mins(later), self.mins(got) + 2, name)

    def mins(self, read):
        """Minutes as the page shows them at that read, however late the browser ran. The page recounts once a second, so a read
        right after a minute turned may still show the minute before; the text decides which of the two it is."""
        m = int((read['at'] - (self.now - 720)) // 60)
        return m - 1 if f' {m - 1} min' in (read.get('meta') or read.get('t') or '') and f' {m} min' not in (read.get('meta') or read.get('t') or '') else m

    def test_system_work_has_its_own_label_and_no_original_card(self):
        for name in ('wide', 'phone'):
            got, opened = self.out[name]['system'], self.out[name]['sysOpened']
            self.assertEqual((got['tag'], got['title'], got['meta']), ('System work', 'Rule proposal review', 'For 0123456789ab'), name)
            self.assertEqual(opened['h'], 'System work · Rule proposal review', name)
            self.assertNotIn('Original card', opened['t'], name)
            self.assertNotIn('no longer on the board', opened['t'], name)

    def test_normal_card_keeps_its_own_face(self):
        got = self.out['wide']['normal']
        self.assertEqual((got['tag'], got['now']), (None, 'test'))
        self.assertTrue(got['meta'].startswith('R1AA · dev · test'), got['meta'])

    def test_opening_shows_the_recheck_and_links_the_original(self):
        for name in ('wide', 'phone'):
            r = self.out[name]
            opened = r['opened']
            self.assertEqual(opened['h'], 'Recheck · Board: original card', name)
            self.assertIn('Rechecking a merged change', opened['st'])
            self.assertNotIn('Closed · finished without a deploy', opened['t'])
            self.assertEqual(opened['now'], 'review')
            for want in ('0232d20', 'grok', f'{self.mins(opened)} min ago', 'Original card D509 · Board: original card'):
                self.assertIn(want, opened['t'], name)
            self.assertEqual(r['orig']['h'], 'Board: original card', name)       # the link opens the card it rechecks


if __name__ == '__main__':
    unittest.main()
