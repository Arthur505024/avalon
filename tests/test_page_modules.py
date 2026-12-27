"""Front-end page modules, step 1 (QUEST 1421347b): /quests is a small shell (quest.html) that builds the tab bars from the page list
(hub-web/pages/index.json) and mounts each module page for its hash. The Rules page lives in hub-web/pages/rules/ (page.json, rules.js,
strings.json); hub-web/pages/build.py writes the list and the modules into the end of quest.html. Locks: the module list and each module's files,
that quest.html holds the current build, that a module reads data only from the public API and no other page's globals, and that nothing under
pages/ writes a literal colour or a px font size outside the design tokens."""
import _util
import json, os, re, unittest

build = _util.load('pages_build', f'{_util.CORE}/hub-web/pages/build.py')

PAGES = f'{_util.CORE}/hub-web/pages'
QUEST = f'{_util.CORE}/hub-web/quest.html'
NAMED = ('black', 'white', 'red', 'green', 'blue', 'yellow', 'orange', 'purple', 'pink', 'gray', 'grey', 'silver', 'gold', 'cyan', 'magenta',
         'navy', 'teal', 'maroon', 'olive', 'lime', 'aqua', 'fuchsia', 'brown', 'violet', 'indigo', 'crimson', 'coral', 'salmon', 'transparent')
COLOUR = re.compile(r'#[0-9a-fA-F]{3,8}\b(?![\w-])|\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\(\s*[\d.]|'
                    r'(?:color|background(?:-color)?|border(?:-[a-z]+)?|outline|fill|stroke|box-shadow|text-shadow)\s*:\s*[^;"\'}]*\b(?:' + '|'.join(NAMED) + r')\b', re.I)
FONT_PX = re.compile(r'font(?:-size)?\s*:\s*[^;"\'}]*?\d+(?:\.\d+)?px', re.I)


def read(path):
    with open(path) as f:
        return f.read()


def files():
    for d, _, names in os.walk(PAGES):
        for n in sorted(names):
            if n.endswith(('.js', '.json', '.css', '.html', '.py')):           # screenshots and other binaries are not code
                yield os.path.join(d, n)


def offenders(text):
    """Literal colours and px font sizes; values taken from the design tokens (var(--…)) are fine. Hash links such as '#engine' are not colours."""
    out = []
    for i, line in enumerate(text.split('\n'), 1):
        bare = re.sub(r'var\(--[\w-]+\)', '', line)
        out += [f'{i}: {m.group(0)}' for m in COLOUR.finditer(bare) if not (m.group(0).startswith('#') and not re.fullmatch(r'#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})', m.group(0)))]
        out += [f'{i}: {m.group(0)}' for m in FONT_PX.finditer(bare)]
    return out


class ModuleList(unittest.TestCase):
    def test_the_list_keeps_every_tab_in_order_and_the_rules_page_is_a_module(self):
        listed = json.loads(read(f'{PAGES}/index.json'))['pages']
        pages = [json.loads(read(f'{PAGES}/{p["module"]}/page.json')) if 'module' in p else p for p in listed]
        self.assertEqual([(p['id'], p['hash'], p['label']) for p in sorted(pages, key=lambda p: p['order'])],
                         [('board', '#board', 'tab.board'), ('models', '#models', 'tab.models'), ('rules', '#engine', 'tab.rules')])
        self.assertIn('#rules', pages[1]['aliases'])                                  # the old link still opens the matrix
        self.assertEqual({'module': 'rules'}, listed[2])
        for n in ('page.json', 'rules.js', 'strings.json'):
            self.assertTrue(os.path.isfile(f'{PAGES}/rules/{n}'), n)

    def test_every_word_the_module_asks_for_is_in_its_strings(self):
        words, code = json.loads(read(f'{PAGES}/rules/strings.json')), read(f'{PAGES}/rules/rules.js')
        asked = set(re.findall(r"""(?:T\[|\bt\(|\bw\()'([\w.]+)'""", code))
        asked = {k for k in asked if not k.endswith('.')}                            # 'rule.' + id and the like: built at run time
        self.assertTrue(asked)
        self.assertEqual(sorted(asked - set(words)), [])
        self.assertEqual(words['tab.rules'], 'Rules')

    def test_the_module_reads_only_the_public_api_and_no_page_globals(self):
        code = read(f'{PAGES}/rules/rules.js')
        self.assertEqual(sorted(set(re.findall(r"'(/api/[\w/-]+)'", code))), ['/api/rule-engine', '/api/rule-proposals'])
        for g in ('AV.', 'SHELL', '__tower', 'window.', 'localStorage', 'XMLHttpRequest', "'/pages/", 'import(', 'export '):
            self.assertNotIn(g, code)
        self.assertNotIn("'re.h1': 'What", read(QUEST))                     # its words left the shell's own table
        self.assertIn('return {render, refresh: () => load(), hide: () => closeModes(true)};', code)
        self.assertNotIn('document.getElementById', code)                       # its own markup through its root; the dialog parts only as lent

    def test_quest_html_holds_the_current_build(self):
        html = read(QUEST)
        self.assertEqual(build.built(html), html, 'run python3 hub-web/pages/build.py')
        self.assertEqual(html.count('SHELL.add('), 1)
        self.assertLess(html.index('const SHELL = {'), html.index('SHELL.list('))      # the shell is defined before the module block runs


class DesignTokensOnly(unittest.TestCase):
    def test_no_literal_colour_or_px_font_size_under_pages(self):
        found = {os.path.relpath(p, PAGES): offenders(read(p)) for p in files()}
        self.assertEqual({k: v for k, v in found.items() if v}, {})

    def test_the_check_catches_what_it_should(self):
        for bad in ('color:#fff', "style='background:#0b0b0d'", 'box-shadow:0 0 1px rgba(0,0,0,.5)', 'color: hsl(10 20% 30%)', 'fill:oklch(.7 .1 200)', 'color:white',
                    'border:1px solid red', 'font-size:13px', 'font:600 12px/1 var(--display)'):
            self.assertTrue(offenders(bad), bad)
        for good in ('color:var(--warm)', 'font-size:var(--step-1)', 'href="#engine"', "'#models'", 'padding:7px 16px', 'a white flag', 'lab(k)', 'rgba(var(--ice-rgb),.5)'):
            self.assertEqual(offenders(good), [], good)


DRIVER = r"""
const { chromium } = require('playwright'), fs = require('fs'), [pagePath, dataPath] = process.argv.slice(2), D = JSON.parse(fs.readFileSync(dataPath, 'utf8'));
(async () => {
  const browser = await chromium.launch(), page = await (await browser.newContext({viewport: {width: 1280, height: 800}})).newPage(), errors = [], out = {};
  page.on('pageerror', e => errors.push(e.message));
  await page.route('**/*', route => { const path = new URL(route.request().url()).pathname;
    if (path === '/quests') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(pagePath, 'utf8')});
    const api = {'/api/quest-board': D.board, '/api/rule-engine': D.engine, '/api/quest-matrix': D.matrix, '/api/quest-rules': D.rules, '/api/rule-proposals': D.proposals,
                 '/api/quest-matrix/auto': {auto: false}, '/api/me': {user: 'owner', can_write: true}}[path];
    return api ? route.fulfill({contentType: 'application/json', body: JSON.stringify(api)}) : route.fulfill({status: 404, body: ''}); });
  await page.goto('http://quest.test/quests#engine'); await page.waitForSelector('#props details');
  await page.locator('#mode-btn').click(); await page.waitForSelector('#sheet.show');
  await page.evaluate(() => { location.hash = '#models'; }); await page.waitForSelector('#matrix .cell');
  out.left = await page.evaluate(() => { const c = document.querySelector('#matrix .cell').getBoundingClientRect();
    return [document.getElementById('sheet').classList.contains('show'), document.getElementById('mx-veil').classList.contains('show'),
            document.elementFromPoint(c.x + c.width / 2, c.y + c.height / 2).closest('.cell') !== null]; });
  out.alone = await page.evaluate(() => { const el = document.createElement('div'), m = SHELL.mods.rules.make();     // mounted with only a root and its strings
    el.innerHTML = '<div data-slot="head"></div><div data-slot="body"></div>'; document.body.append(el);
    try { m.render(el, SHELL.mods.rules.strings); } catch (e) { return String(e); }
    return [!!el.querySelector('#mode-btn'), !!el.querySelector(':scope > .sheet'), el.querySelector(':scope > .sheet .done').textContent]; });
  out.errors = errors; await browser.close(); console.log(JSON.stringify(out));
})().catch(error => { console.log(JSON.stringify({fail: String(error.stack || error.message || error)})); process.exit(0); });
"""


class ModuleInBrowser(unittest.TestCase):
    def test_leaving_the_page_closes_its_sheet_and_it_mounts_alone(self):
        import shutil, tempfile
        import test_quest_board_layout as qb, test_quest_rules_engine_page as ep, test_quest_rules_proposals_page as pp
        if not qb.NODE:
            self.skipTest('node is not installed')
        temp = tempfile.mkdtemp(prefix='page-modules-'); self.addCleanup(shutil.rmtree, temp, True)   # noqa: E702
        data = {'board': qb.board(), 'engine': ep.engine_data(), 'matrix': qb.matrix(), 'rules': qb.RULES, 'proposals': pp.listing()}
        for n, text in (('driver.js', DRIVER), ('data.json', json.dumps(data))):
            with open(os.path.join(temp, n), 'w') as f:
                f.write(text)
        env = dict(os.environ, NODE_PATH=os.environ.get('NODE_PATH', f'{qb.TOOLS}/node_modules'),
                   PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH', f'{qb.TOOLS}/ms-playwright'))
        stdout, stderr = _util.browser_output(_util.browser_popen([qb.NODE, os.path.join(temp, 'driver.js'), QUEST, os.path.join(temp, 'data.json')], env=env))
        try:
            out = json.loads(stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            out = {'fail': stderr or stdout}
        if out.get('fail') and any(m in out['fail'].lower() for m in qb.SKIP):
            self.skipTest('browser cannot start here: ' + out['fail'][:200])
        self.assertNotIn('fail', out, out.get('fail'))
        self.assertEqual(out['left'], [False, False, True])          # on #models the Rules sheet and its veil are gone; the matrix takes the click
        self.assertEqual(out['alone'], [True, True, 'Done'])
        self.assertEqual(out['errors'], [])


if __name__ == '__main__':
    unittest.main()
