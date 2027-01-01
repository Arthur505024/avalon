"""Quest board front end (hub-web/quest.html).

The page is two approved prototypes carried over as they are (design/proposals/task-strip/prototypes/three-lane-2026-12-05.html
and design/proposals/rules-matrix/prototypes/matrix-v9-2026-12-05.html). On 2026-12-04 a settled design was lost in the
build, so the first half of this file locks the prototype's own values into the page: every board rule and every keyframe
of the prototype must still be in quest.html, character for character.

The second half renders the page offline in a real browser with a made-up board and checks what the owner would see:
three lanes, slots first on a phone, a card gliding to another lane, the opened card, the drag rules, the matrix sheet.
It is skipped only when the browser cannot start here (sandbox) or Playwright is not installed."""
import _util
import paths    # defaults for host paths are written only in paths.py
import atexit, json, os, re, shutil, subprocess, sys, tempfile, unittest

sys.path.insert(0, f'{_util.CORE}/orchestration')
import checks

NODE = next((p for p in (os.path.join(os.path.expanduser(paths.DEFAULTS['OWNER_HOME']), '.local/node/bin/node'),) if os.path.exists(p)), None) or shutil.which('node')    # Playwright needs Node 20+: prefer hub's own node over the system 18
TOOLS = os.path.join(paths.DEFAULTS['ROOT'], 'tools', 'browser')
PAGE = f'{_util.CORE}/hub-web/quest.html'
BOARD_PROTO = f'{_util.CORE}/design/proposals/task-strip/prototypes/three-lane-2026-12-05.html'
MATRIX_PROTO = f'{_util.CORE}/design/proposals/rules-matrix/prototypes/matrix-v9-2026-12-05.html'
SKIP = ('sandbox', 'operation not permitted', 'eperm', 'eacces', 'namespace', 'permission denied', "executable doesn't exist",
        'cannot find module', 'requires node.js')
NOW = 1_700_000_000    # pinned: the made-up data and the page's own clock (QUICK) both start here, whatever day the test runs


def read(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def style(html):
    return re.search(r'<style>(.*?)</style>', html, re.S).group(1)


def squash(text):
    return re.sub(r'\s+', '', text)


def rules(css):
    """Top-level 'selector{body}' rules of a style sheet, comments dropped; an @media or @keyframes block counts as one rule."""
    css, out, depth, start = re.sub(r'/\*.*?\*/', '', css, flags=re.S), [], 0, 0
    for i, ch in enumerate(css):
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                out.append(squash(css[start:i + 1]))
                start = i + 1
    return out


class DesignValues(unittest.TestCase):
    """The prototype is the spec. Change a value here only together with the prototype."""

    @classmethod
    def setUpClass(cls):
        cls.html = read(PAGE)
        cls.css = squash(style(cls.html))

    def test_key_values_of_the_board(self):
        for value in (
                '--clip:polygon(0 0,calc(100% - 14px) 0,100% 14px,100% 100%,0 100%)',
                '--clipL:polygon(0 0,calc(100% - 28px) 0,100% 28px,100% 100%,0 100%)',
                '--gold:linear-gradient(135deg,#f6e27a 0%,#c9952c 38%,#fff3b0 55%,#b8862b 100%)',
                '--silver:linear-gradient(135deg,#f0f0fa 0%,#9a9aa2 42%,#ffffff 58%,#8e8e93 100%)',
                '--iron:#48484a',
                '--shadow:repeating-linear-gradient(45deg,#3a3a3c 0 4px,transparent 4px 8px)',
                '@keyframes run{0%,100%{filter:drop-shadow(0 0 2px rgba(115,217,255,.30))}50%{filter:drop-shadow(0 0 13px rgba(115,217,255,.95))}}',
                '.card.run{animation:run 2.8s ease-in-out infinite}',
                '.pop.run{animation:run 2.8s ease-in-out infinite}',
                '@keyframes thud{0%{transform:translateY(-14px) scale(1.04)}22%{transform:translateY(6px) scale(.95)}100%{transform:none}}',
                '.card.thud{animation:thud .5s cubic-bezier(.2,1.4,.4,1)}',
                '@keyframes ring{0%{opacity:.9;transform:scale(1)}100%{opacity:0;transform:scale(1.14,1.6)}}',
                '@keyframes seg{0%,100%{opacity:.32}50%{opacity:1}}',
                '.pb i.now{background:var(--ice);animation:seg 1.9s ease-in-out infinite}',
                '.card.pressed{transform:translateY(4px);filter:none;transition:transform .07s ease-in}',
                '.card:not(.warm):hover{transform:translateY(-5px);filter:drop-shadow(0 12px 14px rgba(240,240,250,.20))}',
                '.stk .card.pl:hover ~ .card.tp{transform:translate(-30px,46px);opacity:.38}',
                '.board{display:grid;grid-template-columns:1.2fr 1.2fr 1fr;gap:14px;align-items:stretch}',
                '.lane{border:1px solid var(--line);border-radius:0;',
                '.pop{position:fixed;z-index:60;left:50%;top:50%;width:min(740px,calc(100vw - 32px));transform:translate(-50%,-50%);transform-origin:50% 50%}',
                '.pop .pf{padding:2px;clip-path:var(--clipL);background:var(--silver)}'):
            self.assertIn(squash(value), self.css, value)

    @_util.skipUnless('design/proposals')
    def test_every_board_rule_of_the_prototype_is_in_the_page(self):
        page = set(rules(style(self.html)))
        # the only rules that differ: the page has a top menu (so the body margin is reset), and '.open' is the name of an
        # opened stack on the board and of an open square in the matrix, so the board's four rules are scoped to #board
        moved = {squash('body{background:var(--bg);color:var(--fg);font-family:var(--sans)}'):
                 squash('body{margin:0;background:var(--bg);color:var(--fg);font-family:var(--sans)}')}
        missing = []
        for rule in rules(style(read(BOARD_PROTO))):
            want = moved.get(rule, '#board' + rule if rule.startswith('.open') else rule)
            if want not in page:
                missing.append(rule[:90])
        self.assertEqual(missing, [])

    @_util.skipUnless('design/proposals')
    def test_every_matrix_rule_of_the_prototype_is_in_the_page_scoped_to_rules(self):
        css = self.css
        page = {}
        for rule in rules(style(self.html)):
            if not rule.startswith('@'):
                selector, body = rule.split('{', 1)
                page[selector] = page.get(selector, '') + body
        # not carried over: the prototype's own page chrome (sky, notice strip, menu), the proposal tag next to Auto,
        # and the page-wide resets, which are scoped to #rules by hand so the board keeps its own box model
        skipped = ('.sky', '.proto', '.nav', '.logo', '.links', ':root', '*{', 'body{', '.wrap', '.seg', '.tag', '@media')
        missing = []
        for rule in rules(style(read(MATRIX_PROTO))):
            if rule.startswith(skipped):
                continue
            selector, body = rule.split('{', 1)
            mine = page.get(','.join('#rules' + part for part in selector.split(',')))
            if mine is None or any(decl not in mine for decl in body[:-1].split(';') if decl):
                missing.append(rule[:90])
        self.assertEqual(missing, [])
        for value in ('--dim:#a9a9b2', '--warm:#ffe9c2', '--panel:#0b0b0d',
                      'box-shadow:inset 0 0 0 1px #f0f0fa,11px -9px 0 0 #060607,11px -9px 0 1px rgba(240,240,250,.62)',
                      'transform:translate(-3px,3px)', '#rules .cell.machine::after{box-sizing:border-box;width:6px;height:6px;background:none;border:1px solid var(--warm)',
                      '#rules .sheet{position:fixed;left:0;right:0;bottom:0;z-index:21;background:var(--panel)'):
            self.assertIn(squash(value), css, value)

    def test_glide_and_zoom_timings_are_the_prototype_s(self):
        html = self.html
        for value in ("'1.25s cubic-bezier(.45,.05,.2,1)'", "'.55s cubic-bezier(.2,.8,.2,1)'", "if(slow) host.classList.add('thud')",
                      "{duration: 520, easing: 'cubic-bezier(.2,.85,.25,1.03)'}", "{duration: 300, easing: 'cubic-bezier(.5,0,.8,.5)'}",
                      "'translate(' + (x - d.ox) + 'px,' + (y - d.oy) + 'px) rotate(-1.5deg) scale(1.03)'", '}, 280)}; }, {passive: true});',
                      "matchMedia('(prefers-reduced-motion: reduce)')"):
            self.assertIn(value, html, value)

    def test_page_shell(self):
        html = self.html
        self.assertIn('<div class="pop" id="pop" role="dialog" aria-modal="true"', html)
        self.assertNotIn('<dialog', html)                            # the opened card rises from the card; no side sheet
        self.assertNotIn('class="sky"', html)
        self.assertIn('<button class="switch" id="auto" type="button" role="switch"', html)   # the Auto switch from v9 (Arthur 12-07)
        links = re.search(r'<nav class="topnav">.*?<div class="links">(.*?)</div>', html, re.S).group(1)
        self.assertEqual(re.findall(r'>([A-Za-z]+)</a>', links), ['Map', 'Talk', 'Grail', 'Quests', 'Vault', 'Quota'])
        self.assertIn('<a href="/quests" class="here"', links)
        self.assertIn('Plain-language brief not written yet', html)
        self.assertIn('Technical record · written for the model that builds it', html)
        for word in ('Executing', 'Deploying', 'Execution slots'):
            self.assertNotIn(word, html)

    @unittest.skipUnless(shutil.which(checks.NODE) or shutil.which('node'), 'node is not installed')
    def test_inline_scripts_parse(self):
        scripts = re.findall(r'<script>(.*?)</script>', self.html, re.S)
        self.assertTrue(scripts)
        for i, source in enumerate(scripts):
            with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False) as f:
                f.write(source)
            try:
                done = subprocess.run([shutil.which(checks.NODE) or shutil.which('node'), '--check', f.name], capture_output=True, text=True, timeout=30)
            finally:
                os.unlink(f.name)
            self.assertEqual(done.returncode, 0, f'script {i}: {done.stderr[:400]}')


def card(id, title, priority='P2', state='queued', step=None, chain=None, **more):
    run = dict.fromkeys(('round', 'started', 'step_started', 'agent', 'files_changed', 'lines_changed', 'outside_scope',
                         'event', 'event_at', 'ended'))
    run.update(more.pop('run', {}))
    return dict({'id': id, 'title': title, 'priority': priority, 'grade': 'dev', 'state': state, 'step': step, 'chain': chain,
                 'after': [], 'excl': [], 'needs_owner': False, 'failed': False, 'sealed': False, 'run': run}, **more)


def board(phase='full'):
    """full: both slots busy. live: r1 went live, one slot open. back: the review sent r2 back to build.
    stack: r1 heads a chain, so two queued cards wait behind it in its slot."""
    queue = [card('q1aaaaaa', 'Head of a chain', 'P1', chain='c', reason='slots full: 2/2 in use'),
             card('q2aaaaaa', 'Second', 'P0', chain='c', after=['q1aaaaaa']), card('q3aaaaaa', 'Third', chain='c', after=['q2aaaaaa']),
             card('q4aaaaaa', 'Alone <b>bold</b>', reason='slots full: 2/2 in use'), card('q5aaaaaa', 'Fifth'), card('q6aaaaaa', 'Sixth', 'P3')]
    queue += [card(f'q{n}bbbbbb', f'Later {n}') for n in range(7, 14)]
    r1 = card('r1aaaaaa', 'Running now', 'P1', 'running', 'test', run={'started': NOW - 300, 'agent': 'claude', 'round': 1, 'event': 'scope-ok', 'event_at': NOW - 61})
    r2 = card('r2aaaaaa', 'Under review', 'P0', 'running', 'review', run={'started': NOW - 900, 'round': 1})
    live = [card(f'l{n}aaaaaa', f'Shipped {n}', state='live', step='done', run={'ended': NOW - 60 * n}) for n in range(1, 11)]
    lanes = {'queued': queue, 'running': [r1], 'review': [r2], 'deploy': [], 'live': live,
             'parked': [card('p1aaaaaa', 'Stuck', state='parked', failed=True, needs_owner=True, reason='Parked by the scheduler')]}
    if phase == 'live':
        lanes['running'] = []
        lanes['live'] = [dict(r1, state='awaiting_confirmation', step='done')] + live
    if phase == 'back':
        lanes['review'] = []
        lanes['running'] = [r1, dict(r2, step='build', run=dict(r2['run'], round=2))]
    if phase == 'stack':
        lanes['running'] = [dict(r1, chain='s')]
        lanes['queued'] = [card('s2aaaaaa', 'Second in the slot', 'P0', chain='s', after=['r1aaaaaa']),
                           card('s3aaaaaa', 'Third in the slot', chain='s', after=['s2aaaaaa'])] + queue
    working = lanes['running'] + lanes['review']
    occupants = [{'chain': c['chain'] if phase == 'stack' else None, 'quests': [{'id': c['id'], 'title': c['title']}]} for c in working]
    return {'updated_at': NOW - 3, 'lanes': lanes, 'slots': {'capacity': 2, 'used': len(occupants), 'occupants': occupants},
            'drain': {'active': False, 'unmerged': 0, 'threshold': 3, 'reason': None}, 'sky': {}}


def detail(brief):
    out = {'id': 'x', 'title': 'x', 'priority': 'P1', 'grade': 'dev', 'source': 'arthur', 'added': NOW - 9000, 'status': 'todo', 'chain': None,
           'after': [], 'excl': [], 'contract': {'done_when': 'DONE-WHEN <i>raw</i>', 'allowed_paths': ['a.py'], 'verify': 'VERIFY raw',
                                                 'not_doing': 'NOT-DOING raw', 'max_diff_lines': 260, 'max_rounds': 2},
           'run': None, 'rounds': [{'round': 1, 'events': [{'ts': NOW - 300, 'step': 'build', 'event': 'launch', 'detail': 'claude'}]}],
           'review': None, 'parked_reason': None, 'summary': None, 'ledger': None}
    if brief:
        out['brief'] = {'what': 'WHAT text', 'why': 'WHY text', 'steps': ['step one'], 'see': ['see one'], 'scope': 'SCOPE text',
                        'result': ['result one'], 'check': 'CHECK text'}
    return out


def matrix():
    vendors = [{'id': 'claude', 'connected': True, 'roles': {'strongest': 'fable', 'strong': 'opus', 'mid': 'sonnet'}, 'unranked': [],
                'efforts': ['low', 'high'], 'source': 'list-price'},
               {'id': 'grok', 'connected': False, 'roles': {}, 'unranked': [], 'efforts': [], 'source': None}]
    cells = {}
    for grade in ('simple', 'dev', 'heavy', 'long', 'design'):
        value = {'simple': 'mid', 'dev': 'strong', 'design': 'strongest'}.get(grade)
        cell = {'value': value, 'effort': None, 'layer': 'tuned' if grade == 'simple' else 'shipped',
                'resolved_model': vendors[0]['roles'].get(value)}
        cells[grade] = {'claude': dict(cell, default={k: cell[k] for k in ('value', 'effort', 'layer')}),
                        'grok': {'value': None, 'effort': None, 'layer': 'shipped', 'resolved_model': None,
                                 'default': {'value': None, 'effort': None, 'layer': 'shipped'}}}
    return {'grades': list(cells), 'vendors': vendors, 'cells': cells, 'mine_count': 0, 'catalogue_as_of': NOW}


RULES = {'days': 7, 'generated_at': NOW, 'grades': [
    {'grade': 'dev', 'live': True, 'implementer': {'vendor': 'claude', 'model': 'opus'}, 'reviewer': {'text': 'codex'}, 'timeout_min': 30,
     'max_diff': 400, 'max_rounds': 2, 'ladder': [], 'est_5h': 6,
     'recent': {'closed': 0, 'parked': 0, 'first_pass_pct': None, 'climbs': 0, 'avg_usd': None, 'unpriced': 0}}]}

# Two costs that no assertion looks at: the page asks for the scheduler's answer every 3 s (here every 0.3 s), and the endless glow and breath
# repaint all the time (here held still: name, duration and look stay readable). Every other timer and animation runs as on the site.
# The page's Date starts at NOW and runs on from there, so ages on the page do not depend on the day or on a shifted process clock.
QUICK = r'''
const QUICK = () => {
  const real = window.setTimeout, RealDate = Date, born = RealDate.now(), now = () => __NOW__ * 1000 + RealDate.now() - born;
  window.Date = class extends RealDate { constructor(...a) { if (a.length) super(...a); else super(now()); } static now() { return now(); } };
  window.setTimeout = (fn, ms, ...rest) => real(fn, ms === 3000 ? 300 : ms, ...rest);
  setInterval(() => document.getAnimations().forEach(a => {
    if (a.playState === 'running' && a.effect && a.effect.getComputedTiming().iterations === Infinity) a.pause(); }), 100);
};
'''.replace('__NOW__', str(NOW))

DRIVER = QUICK + r'''
const { chromium } = require('playwright');
const fs = require('fs');
const [pagePath, dataPath] = process.argv.slice(2);
const DATA = JSON.parse(fs.readFileSync(dataPath, 'utf8'));
async function open(browser, options, url, phase) {
  const context = await browser.newContext(options), page = await context.newPage();
  await page.addInitScript(QUICK);
  const st = {phase: phase || 'full', errors: [], posts: [], answer: {pending: true}};
  page.on('pageerror', e => st.errors.push(e.message));
  await page.route('**/*', route => {
    const req = route.request(), path = new URL(req.url()).pathname, json = o => route.fulfill({contentType: 'application/json', body: JSON.stringify(o)});
    if (path === '/quests') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(pagePath, 'utf8')});
    if (path === '/api/quest-board') return json(DATA.boards[st.phase]);
    if (path === '/api/quest-rules') return json(DATA.rules);
    if (path === '/api/quest-matrix') return json(DATA.matrix);
    if (path === '/api/quest-matrix/auto') { if (req.method() === 'POST') { const b = JSON.parse(req.postData()); st.posts.push(Object.assign({url: path}, b)); DATA.auto = b.auto; }
      return json({ok: true, auto: !!DATA.auto, goal: 'balanced'}); }
    if (path === '/api/quest-matrix/cell') { st.posts.push(Object.assign({url: path}, JSON.parse(req.postData()))); return json({ok: true}); }
    if (path === '/api/quest-request') { st.posts.push(JSON.parse(req.postData())); return json({ok: true, id: 'r1'}); }
    if (path.startsWith('/api/quest-request/')) return json(st.answer);
    if (path.startsWith('/api/quest/')) return json(DATA.detail[path.endsWith('r1aaaaaa') ? 'brief' : 'plain']);
    if (path === '/api/me') return json({user: 'owner', can_write: true});
    return route.fulfill({status: 404, body: ''});
  });
  await page.goto('http://quest.test' + (url || '/quests'));
  await page.waitForSelector('#board .card[data-id]');
  return {page, st};
}
const when = (page, fn, arg) => page.waitForFunction(fn, arg, {timeout: 8000}).catch(() => {});   // a state, never a fixed delay
// a refresh rebuilds the whole board, so an element can go between being found and being measured (null): measure again
const box = async (page, sel) => { const b = await until(() => page.locator(sel).first().boundingBox(), v => !!v); if (!b) throw new Error('never visible: ' + sel); return b; };
// every glide, zoom and transition has ended (the endless glow and breath do not count): cards are where they will stay
const settle = page => page.waitForFunction(() => !document.getAnimations().some(a => a.playState === 'running' &&
  a.effect && a.effect.getComputedTiming().iterations !== Infinity), null, {timeout: 5000}).catch(() => {});
// read until the wanted state shows (at most 5 s); on a timeout hand back the last value so the assertion fails and prints it
async function until(read, ok) {
  const end = Date.now() + 5000;
  for (;;) { const v = await read(); if (ok(v) || Date.now() > end) return v; await new Promise(r => setTimeout(r, 50)); }
}
async function dragTo(page, from, to) {
  await settle(page);
  const a = await box(page, from), b = await box(page, to);
  await page.mouse.move(a.x + 30, a.y + a.height / 2); await page.mouse.down();
  await page.mouse.move(a.x + 60, a.y + a.height / 2 + 10, {steps: 3});
  await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2, {steps: 8}); await page.mouse.up();
}
(async () => {
  const out = {};
  const browser = await chromium.launch();
  // the long run on one page, and at the same time the short ones on pages of their own: most of both is waiting
  const main = (async () => {
  const {page, st} = await open(browser, {viewport: {width: 1280, height: 900}});
  out.wide = await page.evaluate(() => {
    const lanes = [...document.querySelectorAll('#board .lane')], r = lanes.map(l => l.getBoundingClientRect());
    const q = document.querySelector('.lane.queue'), l = document.querySelector('.lane.live'), b = document.querySelector('.lane.build');
    return {names: lanes.map(x => x.querySelector('.nm').textContent), lefts: r.map(x => Math.round(x.left)), heights: r.map(x => Math.round(x.height)), radius: getComputedStyle(lanes[0]).borderRadius,
      count: b.querySelector('.ct').textContent, slotCards: b.querySelectorAll('.slotwrap .card').length, bars: b.querySelectorAll('.slotwrap .card .pbL').length,
      segs: [...b.querySelectorAll('.slotwrap .card .pbL')].map(p => [...p.children].map(d => d.className + ':' + d.textContent).join(' ')),
      breath: getComputedStyle(b.querySelector('.pbL .now i')).animationName + ' ' + getComputedStyle(b.querySelector('.pbL .now i')).animationDuration,
      glow: getComputedStyle(b.querySelector('.card.run')).animationName + ' ' + getComputedStyle(b.querySelector('.card.run')).animationDuration,
      clip: getComputedStyle(b.querySelector('.card .f')).clipPath,
      queueFull: q.querySelectorAll(':scope > .stk:not(.mini), :scope > .card:not(.mini)').length, queueMini: q.querySelectorAll(':scope > .mini').length,
      queueMore: q.querySelector('.lnk.more').textContent, later: q.querySelector('.cap.sub').textContent,
      liveFull: l.querySelectorAll(':scope > .card:not(.mini)').length, liveMini: l.querySelectorAll(':scope > .card.mini').length, liveMore: l.querySelector('.lnk.more').textContent,
      parked: b.querySelector('.card.held .m').textContent, feed: document.querySelectorAll('#feed li').length, feedShown: getComputedStyle(document.querySelector('.feedwrap')).display,
      escaped: !document.querySelector('#board .t b'), overflow: document.documentElement.scrollWidth - innerWidth, old: document.querySelectorAll('#running,#review,#deploy,.bays').length};
  });
  const moving = () => page.evaluate(() => { const a = document.getAnimations().filter(a => a.effect && a.effect.getComputedTiming().iterations === Infinity); return [a.length > 0, a.filter(x => x.playState === 'running').length]; });
  out.still = await until(moving, v => v[0] && v[1] === 0);
  // pointing at a card in each lane lifts it and thickens its frame
  out.hover = {};
  for (const [lane, sel] of [['queue', '.lane.queue > .card:not(.mini)'], ['slots', '.lane.build .card.run'], ['live', '.lane.live > .card']]) {
    await page.locator(sel).first().hover();
    out.hover[lane] = await until(() => page.evaluate(s => { const el = document.querySelector(s); return [new DOMMatrix(getComputedStyle(el).transform).m42, getComputedStyle(el.querySelector('.f')).paddingTop]; }, sel),
      v => v[0] === -5 && v[1] === '3px');
  }
  // a stack: point at a card behind and the ones in front step aside
  const behind = await box(page, '.stk .card.pl.p2');
  const topBefore = (await box(page, '.stk .card.tp')).y;
  await page.mouse.move(behind.x + behind.width - 40, behind.y + 3);
  out.stepAside = await until(async () => (await box(page, '.stk .card.tp')).y - topBefore, v => v > 40);
  await page.mouse.move(2, 2); await settle(page);
  // opening a queued card: rises from the card, no brief yet, the technical record in full
  await page.locator('.lane.queue .card[data-id="q4aaaaaa"]').click(); await when(page, () => document.getElementById('pop').getAnimations().some(a => a.id === 'zoom'));
  out.rising = await page.evaluate(() => document.getElementById('pop').getAnimations().filter(a => a.id === 'zoom').length);
  await when(page, () => document.getElementById('pop').textContent.includes('DONE-WHEN')); await settle(page);
  out.queued = await page.evaluate(() => { const p = document.getElementById('pop'), r = p.getBoundingClientRect(), t = p.textContent;
    return {cls: p.className, centre: Math.abs(r.left + r.width / 2 - innerWidth / 2) < 2, noBrief: t.includes('Plain-language brief not written yet'), what: t.includes('What this is'),
      reason: t.includes('slots full: 2/2 in use'), tech: ['DONE-WHEN <i>raw</i>', 'VERIFY raw', 'NOT-DOING raw', 'a.py', '260 lines · 30 min · 2 fix rounds'].every(x => t.includes(x)),
      lifted: document.querySelectorAll('.card.lifted').length, details: p.querySelectorAll('details').length, acts: [...p.querySelectorAll('.acts .btn')].map(b => b.textContent)}; });
  await page.keyboard.press('Escape'); await when(page, () => document.getElementById('pop').hidden && !document.querySelector('.card.lifted')); await settle(page);
  out.closed = await page.evaluate(() => document.getElementById('pop').hidden && !document.querySelector('.card.lifted'));
  // opening the running card: brief in the approved order, bar and breath inside
  await page.locator('.lane.build .card[data-id="r1aaaaaa"]').click(); await when(page, () => !document.getElementById('pop').hidden && document.getElementById('pop').textContent.includes('Technical record')); await settle(page);
  out.running = await page.evaluate(() => { const p = document.getElementById('pop'), t = p.textContent, order = ['What this is', 'Why', 'The full test suite is running', 'What will be done', 'You will see', 'Scope', 'Timeline', 'Stop and pause', 'Technical record'];
    return {cls: p.className, glow: getComputedStyle(p).animationName, order: order.map(x => t.indexOf(x)), now: p.querySelector('.pbL .now span').textContent}; });
  await page.locator('#pop [data-act="close"]').click(); await when(page, () => document.getElementById('pop').hidden); await settle(page);
  // both slots busy: a card dropped on a slot becomes the next in the queue
  await dragTo(page, '.lane.queue .card[data-id="q5aaaaaa"]', '[data-drop="slot-0"]'); await when(page, () => document.getElementById('status').textContent.includes('it is next')); await settle(page);
  out.fullDrop = {post: st.posts.slice(-1)[0], status: await page.locator('#status').textContent(),
    order: await page.evaluate(() => [...document.querySelectorAll('.lane.queue > .card, .lane.queue > .stk > .card.tp')].slice(0, 3).map(el => el.dataset.id))};
  // the slot card went live in the scheduler: it glides across (slow) and the rest close up (short)
  await page.mouse.move(2, 2);                     // a pointer resting on the card would restart its glide when the card leaves it
  st.phase = 'live';
  await page.evaluate(() => window.__tower.refresh());
  await page.waitForFunction(() => { const m = document.querySelector('.lane.live .card[data-id="r1aaaaaa"]'); return m && m.style.transition; }, null, {timeout: 5000});   // wait for the move itself, not a fixed delay (flaky under load)
  out.glide = await page.evaluate(() => { const moved = document.querySelector('.lane.live .card[data-id="r1aaaaaa"]'), pushed = document.querySelector('.lane.live .card[data-id="l1aaaaaa"]');
    return {lane: !!moved, slow: moved.style.transition, short: pushed.style.transition, openSlot: !!document.querySelector('.lane.build .slot'), offset: Math.abs(new DOMMatrix(getComputedStyle(moved).transform).m41) > 50}; });
  await when(page, () => document.querySelector('.lane.live .card[data-id="r1aaaaaa"]').classList.contains('thud'));
  out.landed = await page.evaluate(() => document.querySelector('.lane.live .card[data-id="r1aaaaaa"]').classList.contains('thud'));
  st.answer = {ok: false, msg: 'P0 always runs first, so it cannot be moved'};
  // the scheduler's refusal of the earlier move arrives (the page asks every 3 s): said in words, the card goes back
  await page.waitForFunction(m => document.getElementById('status').textContent === m, st.answer.msg, {timeout: 8000}).catch(() => {});
  await settle(page);                    // the refused card glides back: let it settle before the next drag
  out.refused = [await page.locator('#status').textContent(), await page.locator('#status').getAttribute('class')];
  out.activity = await page.locator('#feed li').first().textContent();
  // one slot open: dropping a card there asks the scheduler to start it, and it lands at once
  st.answer = {pending: true};
  await dragTo(page, '.lane.queue .card[data-id="q4aaaaaa"]', '.lane.build .slot'); await when(page, () => !!document.querySelector('.lane.build .slotwrap .card[data-id="q4aaaaaa"]') && document.getElementById('barwhat').textContent.includes('Sent'));
  out.start = {post: st.posts.slice(-1)[0], inSlot: await page.evaluate(() => !!document.querySelector('.lane.build .slotwrap .card[data-id="q4aaaaaa"]')), bar: await page.locator('#barwhat').textContent()};
  st.answer = {ok: true, msg: 'Started: the build is running', undo_s: 5, at: DATA.boards.live.updated_at - 100};
  await page.waitForFunction(() => !document.getElementById('bargo').hidden && document.getElementById('barwhat').textContent.startsWith('Approved'), null, {timeout: 8000}).catch(() => {});
  await settle(page);                    // the board refreshed with the answer: let its cards settle before the next drag
  out.undo = [await page.locator('#barwhat').textContent(), await page.locator('#bargo').textContent(), await page.locator('#bargo').isVisible()];
  // a drop on the middle of another card asks for a dependency
  st.answer = {pending: true};
  await dragTo(page, '.lane.queue .card[data-id="q5aaaaaa"]', '.lane.queue .card[data-id="q6aaaaaa"]'); await until(() => st.posts.slice(-1)[0], v => v && v.action === 'link');
  out.link = st.posts.slice(-1)[0];
  // rules: the matrix from the API, the sheet, one write
  await page.locator('#board-head .seg a[href="#models"]').click(); await page.waitForSelector('#matrix .cell');
  out.rules = await page.evaluate(() => ({boardHidden: document.getElementById('board').hidden, vendors: [...document.querySelectorAll('#matrix .vendor b')].map(b => b.textContent),
    offline: document.getElementById('offline').textContent, simple: document.getElementById('cell-claude-simple').textContent + '|' + document.getElementById('cell-claude-simple').className,
    design: document.getElementById('cell-claude-design').className, tuned: document.querySelector('#tuned .tuned').textContent, reset: document.getElementById('reset-all').disabled,
    auto: [document.querySelector('#rules .autorow b').textContent, document.querySelector('#rules .autorow p').textContent, document.getElementById('auto').getAttribute('aria-checked'),
      !!document.querySelector('#rules .autorow .tag'), document.querySelectorAll('#rules select').length, document.getElementById('matrix').classList.contains('auto')], h1: getComputedStyle(document.querySelector('#rules h1')).textTransform}));
  await page.locator('#tuned summary').first().hover(); await settle(page);
  out.tunedHover = await page.evaluate(() => { const s = getComputedStyle(document.querySelector('#tuned summary')); return [s.backgroundColor, s.boxShadow.includes('rgb(6, 6, 7)')]; });
  await page.locator('#cell-claude-dev').click(); await when(page, () => document.getElementById('sheet').classList.contains('show')); await settle(page);
  out.sheet = await page.evaluate(() => ({shown: document.getElementById('sheet').classList.contains('show'), title: document.getElementById('sheet-title').textContent,
    roles: [...document.querySelectorAll('#sheet .roles .opt')].map(o => o.textContent), pins: [...document.querySelectorAll('#sheet .opt.exact b')].map(o => o.textContent),
    ticks: [...document.querySelectorAll('#sheet .ticks span')].map(o => o.textContent), now: document.querySelector('#sheet .efflabel b').textContent}));
  await page.locator('#sheet .opt.role').first().click(); await until(() => st.posts.slice(-1)[0], v => v && v.url === '/api/quest-matrix/cell');
  out.cellPost = st.posts.slice(-1)[0];
  // Auto: the switch writes the API, the matrix dims what Avalon may change, the sheet says so, and a reload keeps it on
  await page.locator('#sheet-done').click(); await when(page, () => !document.getElementById('sheet').classList.contains('show')); await settle(page);
  await page.locator('#auto').click(); await page.waitForFunction(() => document.getElementById('auto').getAttribute('aria-checked') === 'true', null, {timeout: 3000}).catch(() => {});
  const autoState = () => page.evaluate(() => [document.getElementById('auto').getAttribute('aria-checked'), document.getElementById('matrix').classList.contains('auto'),
    getComputedStyle(document.getElementById('cell-claude-dev')).color]);
  out.autoOn = {post: st.posts.slice(-1)[0], state: await autoState()};
  await page.locator('#cell-claude-heavy').click(); await when(page, () => document.getElementById('sheet').classList.contains('show')); await settle(page);
  out.autoOn.hint = await page.locator('#sheet-hint b').allTextContents();
  await page.locator('#sheet-done').click(); await when(page, () => !document.getElementById('sheet').classList.contains('show')); await settle(page);
  await page.reload(); await page.waitForSelector('#matrix .cell'); await when(page, () => document.getElementById('auto').getAttribute('aria-checked') === 'true');
  out.autoReload = await autoState();
  out.errors = st.errors;
  })();
  main.catch(() => {});                  // a failure is reported by the await below
  // reduced motion: nothing glides, the light stays
  const calm = await open(browser, {viewport: {width: 1280, height: 900}, reducedMotion: 'reduce'});
  calm.st.phase = 'live'; await calm.page.evaluate(() => window.__tower.refresh()); await calm.page.waitForSelector('.lane.live .card[data-id="r1aaaaaa"]', {timeout: 8000}).catch(() => {});
  out.calm = await calm.page.evaluate(() => [document.querySelector('.lane.live .card[data-id="r1aaaaaa"]').style.transition, getComputedStyle(document.querySelector('.lane.build .card.run')).animationName]);
  // 390, touch: slots first, no sideways overflow, the opened card fills the screen, Start now without dragging
  const phone = await open(browser, {viewport: {width: 390, height: 844}, hasTouch: true, isMobile: true});
  phone.st.phase = 'live'; await phone.page.evaluate(() => window.__tower.refresh()); await phone.page.waitForSelector('.lane.live .card[data-id="r1aaaaaa"]', {timeout: 8000}).catch(() => {}); await settle(phone.page);
  out.phone = await phone.page.evaluate(() => ({order: [...document.querySelectorAll('#board .lane')].sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top).map(l => l.querySelector('.nm').textContent),
    overflow: document.documentElement.scrollWidth - innerWidth, feed: getComputedStyle(document.querySelector('.feedwrap')).display}));
  await phone.page.locator('.lane.queue .card[data-id="q4aaaaaa"]').tap();
  out.phonePop = await until(() => phone.page.evaluate(() => { const r = document.getElementById('pop').getBoundingClientRect(); return [Math.round(r.left), Math.round(r.width), [...document.querySelectorAll('#pop .acts .btn')].map(b => b.textContent)]; }),
    v => v[0] === 0 && v[1] === 390 && v[2].join() === 'Start now,Pause');
  await phone.page.locator('#pop [data-act="start"]').tap();
  out.phoneStart = await until(async () => phone.st.posts.slice(-1)[0], v => v && v.action === 'start');
  // the home page's Working on list links /quests#task-<id>: that card opens; a card no longer on the board is said in words
  const deep = await open(browser, {viewport: {width: 1280, height: 900}}, '/quests#task-r1aaaaaa'); await when(deep.page, () => !document.getElementById('pop').hidden && document.getElementById('pop').textContent.includes('Technical record')); await settle(deep.page);
  out.deep = await deep.page.evaluate(() => { const p = document.getElementById('pop'); return [p.hidden, p.textContent.includes('Running now'), p.className, location.hash, document.getElementById('board').hidden]; });
  const gone = await open(browser, {viewport: {width: 1280, height: 900}}, '/quests#task-zzzzzzzz'); await when(gone.page, () => document.getElementById('status').textContent.includes('no longer'));
  out.gone = [await gone.page.evaluate(() => document.getElementById('pop').hidden), await gone.page.locator('#status').textContent()];
  // a stack of three in a slot: the two behind are real cards; pointing at one brings it forward, a click opens that card
  const ins = await open(browser, {viewport: {width: 1280, height: 900}}, null, 'stack'); await settle(ins.page);
  const look = page => page.evaluate(() => { const cs = s => getComputedStyle(document.querySelector('.lane.build .stk ' + s)), x = s => new DOMMatrix(cs(s).transform);
    return {back: [...document.querySelectorAll('.lane.build .stk > .card.pl')].map(el => el.dataset.id).sort(), plates: document.querySelectorAll('.lane.build .ply').length,
      bar: document.querySelectorAll('.lane.build .stk > .card.tp.run .pbL').length, offsets: [x('.p1').m41, x('.p1').m42, x('.p2').m41, x('.p2').m42],
      frame: cs('.p2 .f').paddingTop, fade: [cs('.tp').opacity, cs('.p1').opacity, cs('.p2').opacity], glow: cs('.p2').filter !== 'none', topDown: x('.tp').m42}; });
  out.slotStack = await look(ins.page);
  const top = await box(ins.page, '.lane.build .stk .card.tp');
  await ins.page.mouse.move(top.x + top.width / 2, top.y + top.height / 2);
  out.slotStackTopHover = await until(() => ins.page.evaluate(() => { const el = document.querySelector('.lane.build .stk .card.tp'), m = new DOMMatrix(getComputedStyle(el).transform); return [m.m41, m.m42, getComputedStyle(el.querySelector('.f')).paddingTop]; }),
    v => v[0] === 0 && v[1] === -5 && v[2] === '3px');
  await ins.page.mouse.move(top.x + top.width + 8, top.y - 10, {steps: 6}); await settle(ins.page);
  await ins.page.mouse.move(top.x + top.width + 22, top.y - 22, {steps: 4});   // the corner where only the third card shows
  out.slotStackPointed = await until(() => look(ins.page), v => v.offsets[2] === 30 && v.offsets[3] === -30 && v.frame === '3px' && v.fade.join() === '0.38,0.38,1' && v.topDown > 40);
  await ins.page.mouse.down(); await ins.page.mouse.up();
  out.slotStackOpened = await until(() => ins.page.evaluate(() => { const p = document.getElementById('pop'); const h = p.querySelector('h2'), t = p.querySelector('.st'); return [p.hidden, h ? h.textContent : null, t ? t.textContent : null, [...document.querySelectorAll('.card.lifted')].map(el => el.dataset.id)]; }),
    v => !v[0] && v[1] === 'Third in the slot' && v[3].join() === 's3aaaaaa');
  // phone: the top card opens as before; a tap on the edge behind lists the cards behind, the way an opened stack in the queue does
  const ph = await open(browser, {viewport: {width: 390, height: 844}, hasTouch: true, isMobile: true}, null, 'stack'); await settle(ph.page);
  const overflow = () => ph.page.evaluate(() => document.documentElement.scrollWidth - innerWidth), title = () => ph.page.evaluate(() => { const h = document.querySelector('#pop h2'); return h && !document.getElementById('pop').hidden ? h.textContent : null; });
  out.slotStackPhone = {overflow: await overflow()};
  await ph.page.locator('.lane.build .stk .card.tp').tap();
  out.slotStackPhone.top = await until(title, v => v === 'Running now');
  await ph.page.locator('#pop [data-act="close"]').tap(); await when(ph.page, () => document.getElementById('pop').hidden); await settle(ph.page);
  // the edge is a few pixels high: if the board moved between measuring and tapping, measure and tap again (listing twice changes nothing)
  const listed = () => ph.page.evaluate(() => [...document.querySelectorAll('.lane.build .open .card')].map(el => el.dataset.id));
  let under = null;
  for (let tries = 0; tries < 3 && !(await listed()).length; tries++) {
    if (await title()) { await ph.page.locator('#pop [data-act="close"]').tap(); await when(ph.page, () => document.getElementById('pop').hidden); await settle(ph.page); }     // the tap before opened a card
    const pt = await box(ph.page, '.lane.build .stk .card.tp'), at = [pt.x + pt.width - 30, pt.y - 8];
    under = await ph.page.evaluate(([x, y]) => { const el = document.elementFromPoint(x, y); return (el ? el.className : 'nothing') + (document.getElementById('pop').hidden ? '' : ', a card is still open'); }, at);
    await ph.page.touchscreen.tap(...at);
    await ph.page.waitForSelector('.lane.build .open .card', {timeout: 3000}).catch(() => {});
  }
  out.slotStackPhone.listed = await listed();
  if (!out.slotStackPhone.listed.length) throw new Error('a tap on the edge behind did not list the cards; under the finger: ' + under);
  out.slotStackPhone.overflowListed = await overflow();
  await ph.page.locator('.lane.build .open .card[data-id="s3aaaaaa"]').tap();
  out.slotStackPhone.third = await until(title, v => v === 'Third in the slot');
  out.phoneErrors = phone.st.errors.concat(calm.st.errors, deep.st.errors, gone.st.errors, ins.st.errors, ph.st.errors);
  await main;
  await browser.close();
  console.log(JSON.stringify(out));
})().catch(error => { console.log(JSON.stringify({fail: String(error.stack || error.message || error)})); process.exit(0); });
'''


def start_browser():
    """Start the browser run in the background; the class waits for its JSON. Started at import (below) so its fixed waits
    overlap the other test files instead of adding to the suite's time."""
    data = {'boards': {p: board(p) for p in ('full', 'live', 'back', 'stack')}, 'detail': {'plain': detail(False), 'brief': detail(True)},
            'rules': RULES, 'matrix': matrix()}
    temp = tempfile.mkdtemp(prefix='quest-board-')
    paths = [os.path.join(temp, name) for name in ('driver.js', 'data.json')]
    for path, text in zip(paths, (DRIVER, json.dumps(data))):
        with open(path, 'w') as f:
            f.write(text)
    env = dict(os.environ, NODE_PATH=os.environ.get('NODE_PATH', f'{TOOLS}/node_modules'),
               PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH', f'{TOOLS}/ms-playwright'))
    proc = _util.browser_popen([NODE, paths[0], PAGE, paths[1]], env=env)
    def finish():
        if proc.poll() is None:
            proc.kill()
        proc.communicate()
        shutil.rmtree(temp, True)
    atexit.register(finish)
    return proc


def runs_here(argv):
    """This run includes this file. Other test files import it for its data; run alone, they must not start (and share the CPU with) its browser."""
    named = [a for a in argv[1:] if 'test_' in a]
    return '-k' not in argv and (not named or any('test_*' in a or 'test_quest_board_layout' in a for a in named))


# a filtered run (-k) does not need the browser unless this class is picked; then it starts in setUpClass
EARLY = start_browser() if NODE and runs_here(sys.argv) else None


class EarlyStart(unittest.TestCase):
    def test_the_browser_run_waits_for_states_not_for_fixed_delays(self):
        """Fixed delays were most of this file's 28 s (the slowest file of the suite): they must not come back."""
        self.assertNotIn('waitForTimeout', DRIVER)

    def test_only_a_run_with_this_file_starts_the_browser_at_import(self):
        for argv in (['unittest'], ['unittest', 'discover', '-p', 'test_*.py'], ['unittest', 'test_quest_board_layout'],
                     ['unittest', 'discover', '-p', 'test_quest_board_layout.py']):
            self.assertTrue(runs_here(argv), argv)
        for argv in (['unittest', 'test_quest_round3'], ['unittest', 'discover', '-p', 'test_parked_red.py'], ['unittest', '-k', 'board']):
            self.assertFalse(runs_here(argv), argv)


@unittest.skipUnless(NODE, 'node is not installed')
class QuestBoardInBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global EARLY
        proc, EARLY = EARLY or start_browser(), None
        stdout, stderr = _util.browser_output(proc)
        try:
            cls.out = json.loads(stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            cls.out = {'fail': stderr or stdout}
        fail = cls.out.get('fail')
        if fail and any(mark in fail.lower() for mark in SKIP):
            raise unittest.SkipTest('browser cannot start here: ' + fail[:200])
        assert not fail, fail

    def test_the_endless_glow_is_held_still_so_the_run_stays_fast(self):
        self.assertEqual(self.out['still'], [True, 0])               # endless animations exist, none of them repaints

    def test_no_script_errors(self):
        self.assertEqual(self.out['errors'] + self.out['phoneErrors'], [])

    def test_home_page_link_opens_that_card(self):
        self.assertEqual(self.out['deep'], [False, True, 'pop silver run', '', False])
        self.assertEqual(self.out['gone'], [True, 'That quest is no longer on the board.'])

    def test_three_lanes_same_height_square_corners(self):
        wide = self.out['wide']
        self.assertEqual(wide['names'], ['queue', 'slots', 'live'])
        self.assertEqual(wide['lefts'], sorted(wide['lefts']))
        self.assertEqual(len(set(wide['heights'])), 1, wide['heights'])
        self.assertEqual(wide['radius'], '0px')
        self.assertEqual(wide['old'], 0)                             # no Executing / Review / Deploying lanes, no separate slot row
        self.assertEqual(wide['overflow'], 0)
        self.assertTrue(wide['escaped'])                             # a title is text, never markup

    def test_slots_hold_the_cards_with_the_bar_inside(self):
        wide = self.out['wide']
        self.assertEqual((wide['count'], wide['slotCards'], wide['bars']), ('2 / 2', 2, 2))
        self.assertIn('done:build now:test :review :deploy :confirm', wide['segs'])
        self.assertIn('done:build done:test now:review :deploy :confirm', wide['segs'])
        self.assertEqual(wide['breath'], 'seg 1.9s')
        self.assertEqual(wide['glow'], 'run 2.8s')
        self.assertIn('calc(100% - 14px) 0', wide['clip'].replace('0px', '0'))

    def test_queue_and_live_three_full_then_five_strips_then_more(self):
        wide = self.out['wide']
        self.assertEqual((wide['queueFull'], wide['queueMini'], wide['queueMore'], wide['later']), (3, 5, '+ 3 more', 'Later'))
        self.assertEqual((wide['liveFull'], wide['liveMini'], wide['liveMore']), (3, 5, '+ 2 more'))
        self.assertIn('parked · parked by the scheduler', wide['parked'])
        self.assertGreater(wide['feed'], 0)                          # seeded from the last event of each card
        self.assertEqual(wide['feedShown'], 'block')

    def test_every_lane_lifts_on_hover_and_a_stack_makes_way(self):
        for lane, (lift, frame) in self.out['hover'].items():
            self.assertEqual((lane, lift, frame), (lane, -5, '3px'))
        self.assertGreater(self.out['stepAside'], 40)

    def test_opened_card_rises_to_the_middle_and_goes_back(self):
        q = self.out['queued']
        self.assertEqual(self.out['rising'], 1)
        self.assertEqual(q['cls'], 'pop iron')
        self.assertTrue(q['centre'] and q['noBrief'] and q['reason'] and q['tech'])
        self.assertFalse(q['what'])                                  # no brief from the API: nothing is made up
        self.assertEqual((q['lifted'], q['details']), (1, 0))        # nothing is folded away
        self.assertEqual(q['acts'], ['Pause'])                       # both slots busy: no Start now
        self.assertTrue(self.out['closed'])

    def test_running_card_shows_the_brief_in_the_approved_order(self):
        r = self.out['running']
        self.assertEqual((r['cls'], r['glow'], r['now']), ('pop silver run', 'run', 'test'))
        self.assertNotIn(-1, r['order'])
        self.assertEqual(r['order'], sorted(r['order']))

    def test_drop_on_a_full_slot_queues_it_first(self):
        drop = self.out['fullDrop']
        self.assertEqual(drop['post'], {'action': 'reorder', 'quest': 'q5aaaaaa', 'target': 'q4aaaaaa', 'where': 'before'})   # below the stack that holds a P0
        self.assertEqual(drop['status'], 'Both slots are busy; it is next.')
        self.assertEqual(drop['order'], ['q1aaaaaa', 'q5aaaaaa', 'q4aaaaaa'])
        self.assertEqual(self.out['refused'], ['P0 always runs first, so it cannot be moved', 'bad'])

    def test_a_card_that_changes_lane_glides_and_lands(self):
        glide = self.out['glide']
        self.assertTrue(glide['lane'] and glide['openSlot'] and glide['offset'])
        self.assertIn('1.25s', glide['slow'])
        self.assertIn('0.55s', glide['short'])
        self.assertTrue(self.out['landed'])
        self.assertEqual(self.out['calm'], ['', 'none'])

    def test_drop_on_an_open_slot_starts_and_can_be_undone(self):
        start = self.out['start']
        self.assertEqual(start['post'], {'action': 'start', 'quest': 'q4aaaaaa'})
        self.assertTrue(start['inSlot'])
        self.assertIn('Sent Q4AA to the scheduler', start['bar'])
        self.assertRegex(self.out['undo'][0], r'^Approved and started Alone <b>bold</b>\. Undo within \d s\.$')
        self.assertEqual(self.out['undo'][1:], ['Undo', True])
        self.assertEqual(self.out['link'], {'action': 'link', 'quest': 'q5aaaaaa', 'target': 'q6aaaaaa'})

    def test_phone_slots_first_full_screen_card_and_start_without_dragging(self):
        self.assertEqual(self.out['phone'], {'order': ['slots', 'queue', 'live'], 'overflow': 0, 'feed': 'none'})
        self.assertEqual(self.out['phonePop'], [0, 390, ['Start now', 'Pause']])
        self.assertEqual(self.out['phoneStart'], {'action': 'start', 'quest': 'q4aaaaaa'})

    def test_a_stack_in_a_slot_keeps_its_cards_behind_pointable_and_clickable(self):
        rest, pointed = self.out['slotStack'], self.out['slotStackPointed']
        self.assertEqual((rest['back'], rest['plates'], rest['bar']), (['s2aaaaaa', 's3aaaaaa'], 0, 1))   # real cards, no painted plates; the bar stays in the top card
        self.assertEqual((rest['offsets'], rest['frame'], rest['fade']), ([6, -6, 12, -12], '1px', ['1', '1', '1']))   # at rest: the same thin plates as before
        self.assertEqual(self.out['slotStackTopHover'], [0, -5, '3px'])                # the top card lifts as a single slot card does
        self.assertEqual(pointed['offsets'][2:], [30, -30])                            # spread like a stack in the queue
        self.assertEqual((pointed['frame'], pointed['glow'], pointed['fade']), ('3px', True, ['0.38', '0.38', '1']))   # the third comes forward, the others fade
        self.assertGreater(pointed['topDown'], 40)
        hidden, title, state, lifted = self.out['slotStackOpened']
        self.assertEqual((hidden, title, lifted), (False, 'Third in the slot', ['s3aaaaaa']))
        self.assertIn('runs in the same slot after R1AA', state)
        self.assertEqual(self.out['slotStackPhone'], {'overflow': 0, 'top': 'Running now', 'listed': ['s2aaaaaa', 's3aaaaaa'], 'overflowListed': 0,
                                                      'third': 'Third in the slot'})

    def test_rules_matrix_reads_and_writes_the_api(self):
        rules, sheet = self.out['rules'], self.out['sheet']
        self.assertTrue(rules['boardHidden'])
        self.assertEqual((rules['vendors'], rules['offline']), (['Claude'], 'Not connected on this machine: Grok'))
        self.assertEqual(rules['simple'], 'SonnetDefault|cell machine')                    # no effort set = Default; hollow dot = tuned here
        self.assertIn('top', rules['design'])
        self.assertIn('No quests yet', rules['tuned'])
        self.assertTrue(rules['reset'])
        self.assertEqual(rules['auto'], ['Auto', 'Avalon picks the model and effort for every square from results and quota. Squares you set yourself are kept.',
                                         'false', False, 0, False])               # v9's row without the proposal tag; no goal selector
        self.assertEqual(rules['h1'], 'none')
        self.assertEqual(self.out['tunedHover'], ['rgb(11, 11, 13)', True])                # black with a second black plate, not white
        self.assertTrue(sheet['shown'])
        self.assertEqual(sheet['title'], 'Claude · Dev')
        self.assertEqual(sheet['roles'], ['Strongestnow Fable', 'Strongnow Opus', 'Midnow Sonnet'])
        self.assertEqual(sheet['pins'], ['Fable', 'Opus', 'Sonnet', 'Not used'][:3])
        self.assertEqual((sheet['ticks'], sheet['now']), (['Default', 'low', 'high'], 'Default'))
        self.assertEqual(self.out['cellPost'], {'url': '/api/quest-matrix/cell', 'grade': 'dev', 'vendor': 'claude', 'value': 'strongest', 'effort': None})
        on = self.out['autoOn']
        self.assertEqual(on['post'], {'url': '/api/quest-matrix/auto', 'auto': True})
        self.assertEqual(on['state'], ['true', True, 'rgb(169, 169, 178)'])                # .matrix.auto: squares not set by you go dim
        self.assertEqual(on['hint'], ['Auto is on: Avalon may change this square. Pick something to keep it fixed.'])
        self.assertEqual(self.out['autoReload'], ['true', True, 'rgb(169, 169, 178)'])


if __name__ == '__main__':
    unittest.main()
