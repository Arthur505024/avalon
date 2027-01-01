"""Rules page on /quests (#engine): the approved template design/proposals/rule-engine/prototypes/rules-engine-2026-12-08.html,
read-only, data from GET /api/rule-engine. Locks the template's CSS into the page, the Changes list from the settings repo,
and in a real browser: the three tabs, rules in checking order, paging, the core lock, no codes on screen, no sideways scroll at 390 px."""
import _util
import json, os, re, shutil, subprocess, tempfile, time, unittest
from unittest import mock

import test_quest_board_layout as qb
from rules import readout

PROTO = f'{_util.CORE}/design/proposals/rule-engine/prototypes/rules-engine-2026-12-08.html'
NOW = int(time.time())
# template rules for sections that are a later card (Proposals, Candidates, the replay trail) are not carried over
LATER = ('#props', '#cands', '#approve-row', '.trail', '.pick', '.cand', '.cmp', '.tag', '.grp', '.pbL', '.simw', '.rng', 'summaryb.n')   # rules are compared squashed


class TemplateValues(unittest.TestCase):
    @_util.skipUnless('design/proposals')
    def test_prototype_additions_are_in_the_page_as_they_are(self):
        added = qb.style(qb.read(PROTO)).split('Prototype additions', 1)[1]
        page = {r.replace('#rules#enginesummary', '#rulessummary') for r in qb.rules(qb.style(qb.read(qb.PAGE)))}  # phone stacking scoped off the matrix
        missing = [r[:90] for r in qb.rules('/*' + added) if not any(x in r.split('{', 1)[0] for x in LATER) and r not in page]
        self.assertEqual(missing, [])

    def test_one_string_table_at_the_top_and_no_later_sections(self):
        html = qb.read(qb.PAGE)
        script = re.search(r'<script>(.*?)</script>', html, re.S).group(1)
        self.assertLess(script.index('const T = {'), script.index('const AV = {'))
        engine = re.search(r'<div id="engine" hidden>(.*?)\n   </div>', html, re.S).group(1)
        self.assertEqual(re.sub(r'<[^>]+>|\s', '', engine), '')                 # every word comes from the table
        for word in ('Proposals', 'Candidates', 'why is this card waiting'):
            self.assertNotIn(word, engine)


class SettingsChanges(unittest.TestCase):
    def test_commits_of_the_settings_folder_newest_first(self):
        server = _util.load('rules_page_server', f'{_util.CORE}/hub-web/server.py')
        with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {'AVALON_PRIVATE': root}):
            self.assertEqual(server.settings_changes(), [])                    # no repo: nothing, and none is created
            self.assertFalse(os.path.exists(os.path.join(root, '.git')))
            git = lambda *a: subprocess.run(['git', '-C', root, '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'commit.gpgsign=false', *a],
                                            check=True, capture_output=True, env={k: v for k, v in os.environ.items() if not k.startswith('GIT_')})
            git('init', '-q')
            os.makedirs(os.path.join(root, 'settings'))
            for i, msg in enumerate(('avalon: migrate engine defaults', 'owner: slots 2 → 3', 'no prefix')):
                with open(os.path.join(root, 'settings', 'a.json'), 'w') as f: f.write(str(i))   # noqa: E701
                git('add', '-A'); git('commit', '-q', '-m', msg)
            with open(os.path.join(root, 'other.txt'), 'w') as f: f.write('x')   # noqa: E701
            git('add', '-A'); git('commit', '-q', '-m', 'avalon: not a setting')
            got = server.settings_changes()
        self.assertEqual([(c['who'], c['why']) for c in got], [(None, 'no prefix'), ('owner', 'slots 2 → 3'), ('avalon', 'migrate engine defaults')])
        self.assertTrue(all(isinstance(c['at'], int) for c in got))


def engine_data():
    with tempfile.TemporaryDirectory() as d:
        body = readout.build(d, {'wip': 2}, NOW)
    for r in body['rules']:
        if r['id'] == 'slots':
            r.update(held_24h=5, last_hold={'card': '128889b0aaaaaaaa', 'reason': 'Slots full: 2/2 in use'})
            r['params'][0]['source'] = 'mine'
    body['changes'] = [{'at': NOW - 600, 'who': 'avalon', 'why': 'Engine defaults moved into the settings repo'}]
    return body


DRIVER = qb.QUICK + r'''
const { chromium } = require('playwright'), fs = require('fs'), [pagePath, dataPath, shots] = process.argv.slice(2);
const DATA = JSON.parse(fs.readFileSync(dataPath, 'utf8'));
async function open(browser, width, hash) {
  const page = await (await browser.newContext({viewport: {width, height: 900}})).newPage(), errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.addInitScript(QUICK);
  await page.route('**/*', route => {
    const path = new URL(route.request().url()).pathname, json = o => route.fulfill({contentType: 'application/json', body: JSON.stringify(o)});
    if (path === '/quests') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(pagePath, 'utf8')});
    const api = {'/api/quest-board': DATA.board, '/api/rule-engine': DATA.engine, '/api/quest-matrix': DATA.matrix, '/api/quest-rules': DATA.rules,
                 '/api/quest-matrix/auto': {auto: false}, '/api/me': {user: 'owner', can_write: true}}[path];
    return api ? json(api) : route.fulfill({status: 404, body: ''});
  });
  await page.goto('http://quest.test/quests' + hash);
  return {page, errors};
}
const rows = page => page.evaluate(() => [...document.querySelectorAll('#list details')].map(d => d.querySelector('.n').textContent + ' ' + d.querySelector('b').textContent));
const pager = page => page.locator('#re-pager .where').textContent();
(async () => {
  const out = {}, browser = await chromium.launch();
  const {page, errors} = await open(browser, 1280, '');
  await page.waitForSelector('#board-head .seg a');
  out.tabs = await page.evaluate(() => [...document.querySelectorAll('.seg[role=tablist] a')].map(a => a.textContent + a.getAttribute('href')));
  await page.locator('#board-head .seg a[href="#engine"]').click(); await page.waitForSelector('#list details');
  const vis = () => page.evaluate(() => ['board', 'mx', 'engine'].map(id => !document.getElementById(id).hidden && !!document.getElementById(id).offsetParent));
  out.engineVis = await vis();
  out.text = await page.evaluate(() => ({h1: document.querySelector('#engine h1').textContent, tele: document.getElementById('re-tele').innerText.replace(/\s+/g, ' '),
    pts: [...document.querySelectorAll('#re-pts a')].map(a => a.textContent), note: document.getElementById('re-ptnote').textContent, ro: document.getElementById('re-ro').textContent,
    all: document.getElementById('engine').innerText}));
  out.page1 = await rows(page); out.pager1 = await pager(page);
  out.lock = await page.evaluate(() => [...document.querySelectorAll('#list details')].map(d => [d.dataset.id, d.querySelector('.switch').disabled, d.querySelector('.switch').getAttribute('aria-checked'), d.querySelector('.ly').textContent, getComputedStyle(d.querySelector('.ly')).color]));
  await page.locator('#list details[data-id="slots"] summary b').click();
  out.slots = await page.evaluate(() => { const d = document.querySelector('#list details[data-id="slots"]');
    return {open: d.open, small: d.querySelector('.meta').textContent, dt: [...d.querySelectorAll('dt')].map(x => x.textContent), dd: [...d.querySelectorAll('dd')].map(x => x.textContent),
      last: d.querySelector('.tuned').textContent, buttons: [...d.querySelectorAll('.acts .btn')].map(b => b.textContent + (b.disabled ? ':off' : ':on'))}; });
  if (shots) await page.screenshot({path: shots + '/after-1280.png', fullPage: true});
  await page.locator('#re-pager [data-pg="1"]').click(); out.page2 = (await rows(page))[0]; out.pager2 = await pager(page);
  await page.locator('#re-pager [data-pg="1"]').click(); out.pager3 = [await pager(page), await page.locator('#re-pager [data-pg="1"]').isDisabled()];
  await page.locator('#re-pager [data-per="25"]').click(); out.pager25 = [await pager(page), (await rows(page)).length];
  await page.locator('#re-pager [data-per="0"]').click(); out.pagerAll = await pager(page);
  await page.locator('#re-pts a[data-p="crew"]').click(); out.crew = [await page.locator('#re-ptnote').textContent(), (await rows(page)).length];
  await page.locator('#engine .seg[role=tablist] a[href="#models"]').click(); await page.waitForSelector('#matrix .cell'); out.modelsVis = await vis();
  await page.goto('http://quest.test/quests#rules'); await page.waitForSelector('#matrix .cell'); out.aliasVis = await vis();
  out.errors = errors;
  const phone = await open(browser, 390, '#engine'); await phone.page.waitForSelector('#list details');
  await phone.page.locator('#list details[data-id="slots"] summary b').click();
  out.phone = await phone.page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  if (shots) await phone.page.screenshot({path: shots + '/after-390.png', fullPage: true});
  await phone.page.goto('http://quest.test/quests#models'); await phone.page.waitForSelector('#tuned summary'); out.phoneMatrix = await phone.page.evaluate(() => [...document.querySelectorAll('#tuned summary')].map(e => getComputedStyle(e).flexDirection));
  out.errors = out.errors.concat(phone.errors);
  await browser.close();
  console.log(JSON.stringify(out));
})().catch(error => { console.log(JSON.stringify({fail: String(error.stack || error.message || error)})); process.exit(0); });
'''


@unittest.skipUnless(qb.NODE, 'node is not installed')
class RulesPageInBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.mkdtemp(prefix='quest-engine-')
        cls.addClassCleanup(shutil.rmtree, temp, True)
        data = {'board': qb.board(), 'engine': engine_data(), 'matrix': qb.matrix(), 'rules': qb.RULES}
        paths = [os.path.join(temp, n) for n in ('driver.js', 'data.json')]
        for path, text in zip(paths, (DRIVER, json.dumps(data))):
            with open(path, 'w') as f:
                f.write(text)
        env = dict(os.environ, NODE_PATH=os.environ.get('NODE_PATH', f'{qb.TOOLS}/node_modules'),
                   PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH', f'{qb.TOOLS}/ms-playwright'))
        stdout, stderr = _util.browser_output(_util.browser_popen([qb.NODE, paths[0], qb.PAGE, paths[1], os.environ.get('RULES_PAGE_SHOTS', '')], env=env))
        try:
            cls.out = json.loads(stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            cls.out = {'fail': stderr or stdout}
        fail = cls.out.get('fail')
        if fail and any(mark in fail.lower() for mark in qb.SKIP):
            raise unittest.SkipTest('browser cannot start here: ' + fail[:200])
        assert not fail, fail
        cls.data = data['engine']

    def test_three_tabs_and_the_old_link(self):
        self.assertEqual(self.out['tabs'], ['Board#board', 'Models#models', 'Rules#engine'] * 3)
        self.assertEqual(self.out['engineVis'], [False, False, True])
        self.assertEqual(self.out['modelsVis'], [False, True, False])
        self.assertEqual(self.out['aliasVis'], [False, True, False])          # /quests#rules still opens the matrix
        self.assertEqual(set(self.out['phoneMatrix']), {'row'})              # matrix rows at 390 px stay side by side
        self.assertEqual(self.out['errors'], [])

    def test_header_strip_points_and_read_only_line(self):
        text = self.out['text']
        self.assertEqual(text['h1'], 'What decides each step of a quest')
        n = sum(r['enabled'] for r in self.data['rules'])
        self.assertEqual(text['tele'], f'POLICY{self.data["policy"].upper()} START RULES{n} LIVE OLD AND NEW GATE0 MISMATCHES')
        self.assertEqual(text['pts'][0], f'Start{len(self.data["rules"])}')
        self.assertTrue(text['note'].endswith('Checked from 1 downward; the first no decides.'))
        self.assertTrue(text['ro'].startswith('Read only for now'))
        self.assertIn('still live in the old code', self.out['crew'][0])
        self.assertEqual(self.out['crew'][1], 0)

    def test_rules_in_checking_order_with_paging(self):
        rules, n = self.data['rules'], len(self.data['rules'])
        self.assertEqual([r.split(' ', 1)[0] for r in self.out['page1']], [str(i) for i in range(1, 11)])
        self.assertEqual(self.out['page1'][0], '1 Quota readings are fresh')
        self.assertEqual(self.out['pager1'], f'Rules 1–10 of {n} · page 1 of {-(-n // 10)}')
        self.assertEqual(self.out['page2'], '11 ' + {'quota_ok': 'A vendor has quota'}.get(rules[10]['id'], self.out['page2'][3:]))
        self.assertEqual(self.out['pager2'], f'Rules 11–20 of {n} · page 2 of {-(-n // 10)}')
        self.assertTrue(self.out['pager3'][1])
        self.assertEqual(self.out['pager25'], [f'Rules 1–{n} of {n}', n])
        self.assertEqual(self.out['pagerAll'], f'Rules 1–{n} of {n}')

    def test_core_rows_lit_and_locked_and_nothing_can_be_changed_yet(self):
        layers = {r['id']: r['layer'] for r in self.data['rules']}
        for rid, disabled, checked, ly, colour in self.out['lock']:
            self.assertTrue(disabled, rid)                                     # read only until the engine takes over
            if layers[rid] == 'core':
                self.assertEqual((checked, ly, colour), ('true', 'Core', 'rgb(255, 233, 194)'))
        s = self.out['slots']
        self.assertTrue(s['open'])
        self.assertEqual(s['small'], 'Default5 held in 24 h')
        self.assertEqual(s['dt'][:3], ['Layer', 'State', 'Held back · 24 h'])
        self.assertEqual(s['dd'][:3], ['Default', 'Live', '5 cards'])
        self.assertEqual(s['dd'][3], '2you')
        self.assertEqual(s['last'], 'Last time: 128889b0 · Slots full: 2/2 in use')
        self.assertEqual(s['buttons'], ['Change cards at work:off', 'Change extra for P0:off'])

    def test_no_codes_on_screen_and_no_sideways_scroll_on_a_phone(self):
        shown = self.out['text']['all']
        for code in [r['id'] for r in self.data['rules'] if '_' in r['id']] + ['environment', 'not_set', 'built-in', 'held_24h']:
            self.assertNotIn(code, shown)
        self.assertNotIn('Proposals', shown)
        self.assertEqual(self.out['phone'], 0)


if __name__ == '__main__':
    unittest.main()
