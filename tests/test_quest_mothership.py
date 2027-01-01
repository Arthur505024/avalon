"""Motherships on the quest board (hub-web/quest.html).

The approved prototype is design/proposals/task-strip/prototypes/mothership-2026-12-05.html, and it is the spec: the first
half of this file checks that the prototype's own rules and timings are in the page (only Pulse and only Formation A · Columns
are carried over, and three class names are renamed because the page already used them). The second half renders the page
offline in a real browser with a made-up board: one mothership with five children (two done, one out, two waiting, one of
them after the other) and a second mothership in another colour. Skipped only when the browser cannot start here."""
import _util
import paths    # defaults for host paths are written only in paths.py
import atexit, json, os, re, shutil, subprocess, sys, tempfile, time, unittest

NODE = next((p for p in (os.path.join(os.path.expanduser(paths.DEFAULTS['OWNER_HOME']), '.local/node/bin/node'),) if os.path.exists(p)), None) or shutil.which('node')
TOOLS = os.path.join(paths.DEFAULTS['ROOT'], 'tools', 'browser')
PAGE = f'{_util.CORE}/hub-web/quest.html'
PROTO = f'{_util.CORE}/design/proposals/task-strip/prototypes/mothership-2026-12-05.html'
SKIP = ('sandbox', 'operation not permitted', 'eperm', 'eacces', 'namespace', 'permission denied', "executable doesn't exist",
        'cannot find module', 'requires node.js')
NOW = int(time.time())


def read(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def squash(text):
    return re.sub(r'\s+', '', text)


def rules(html):
    """Top-level 'selector{body}' rules of the page's style sheet, comments dropped; an @media or @keyframes block is one rule."""
    css, out, depth, start = re.sub(r'/\*.*?\*/', '', re.search(r'<style>(.*?)</style>', html, re.S).group(1), flags=re.S), [], 0, 0
    for i, ch in enumerate(css):
        if ch == '{':
            depth += 1
        elif ch == '}':
            depth -= 1
            if depth == 0:
                out.append(squash(css[start:i + 1]))
                start = i + 1
    return out


# the prototype's rules that make up the mothership, its lights, and Formation A · Columns
CARRIED = ('.card.fl', '@keyframesb-pulse', '.tag{', '.card.mother', '.fleet', '.p-pulse.fleet', '@keyframeshit', '@keyframesscan', '.ghost{',
           '.pop.mom{', '.map{', '.map.in{', '.map.node{', '.map.node.card', '.map.focus', '.map.after{', '.map.col{', '.mini')
# names the page already used for something else
RENAMED = ((r'\.fl(?![a-z])', '.flt'), (r'\.mini', '.mbar'), (r'\.ghost', '.flyback'))
# demo controls, the other blinks and the other formations stay in the prototype
LEFT_OUT = ('.bcn', 'b-double', 'b-beat', 'g-double', 'g-beat', '.p-double', '.p-beat', '.mapmode', '.sw{', '.sw.txt', '.node.fan', '.node.strip',
            '.map path', '.map svg', 'f-hand', 'f-dock', 'Fail the next final check', 'Next step', "id=\"play\"", 'aria-label="Map style"')


class PrototypeValues(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(PAGE)
        cls.page = set(rules(cls.html))

    @_util.skipUnless('design/proposals')
    def test_every_mothership_rule_of_the_prototype_is_in_the_page(self):
        missing, carried = [], 0
        for rule in rules(read(PROTO)):
            if not rule.startswith(CARRIED) or rule.startswith(('.map.node.fan', '.map.node.strip', '.map.node.out')):
                continue
            carried += 1
            for pattern, name in RENAMED:
                rule = re.sub(pattern, name, rule)
            if rule not in self.page:
                missing.append(rule[:100])
        self.assertEqual(missing, [])
        self.assertGreater(carried, 40)

    def test_lights_are_static_rules_one_set_per_colour_same_rhythm(self):
        css = squash(self.html)
        for name, colour in (('amber', '#ffb340'), ('violet', '#b58cff'), ('mint', '#5dffb0'), ('rose', '#ff7eb6')):
            self.assertIn(squash(f'@keyframes g-pulse-{name}{{0%,100%{{filter:drop-shadow(0 0 2px {colour}59)}}50%{{filter:drop-shadow(0 0 14px {colour})}}}}'), css)
            self.assertIn(squash(f'.flt.p-pulse.c-{name}{{animation:g-pulse-{name} 1.6s ease-in-out infinite}}'), css)
            self.assertIn(f"{name}:'{colour}'", self.html)
        self.assertNotIn("createElement('style')", self.html)          # nothing is added to the style sheet at run time
        self.assertIn(squash('@media (max-width:760px){.map .node .card .i{--nh:88px}}'), css)

    def test_motion_timings_are_the_prototype_s(self):
        for value in ("'transform 1.1s cubic-bezier(.45,.05,.2,1),opacity .35s ease-in .8s'", "px) scale(.42)'", '}, 1180);',
                      "{duration:620, delay:120 + i * 55, easing:'cubic-bezier(.2,.85,.25,1.03)', fill:'backwards'}", "px) scale(.35)', opacity:0}",
                      "[8,7,6,5,4,3,2,1].map(n => '<div class=\"slab s' + n", 'GX = 26, W = Math.max(150, Math.min(208, Math.floor((avail - (levels - 1) * GX) / levels))), H = 117, GY = 18, PT = 30',
                      'G = 6, H = 110, GY = 12, LH = 26', "innerWidth < 640",
                      "b.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight) - 4; return v > 100 ? v : innerWidth - 90;"):
            self.assertIn(value, self.html, value)

    def test_demo_controls_other_blinks_and_other_formations_are_not_carried_over(self):
        for word in LEFT_OUT:
            self.assertNotIn(word, self.html, word)


def card(id, title, priority='P2', state='queued', step=None, chain=None, **more):
    run = dict.fromkeys(('round', 'started', 'step_started', 'agent', 'files_changed', 'lines_changed', 'outside_scope', 'event', 'event_at', 'ended'))
    run.update(more.pop('run', {}))
    return dict({'id': id, 'title': title, 'priority': priority, 'grade': 'dev', 'state': state, 'step': step, 'chain': chain,
                 'after': [], 'excl': [], 'needs_owner': False, 'failed': False, 'sealed': False, 'run': run,
                 'parent': None, 'fleet_color': None}, **more)


def board(phase='fleet'):
    """fleet: mothership M1 (violet) has k1 and k2 done, k3 out in a slot, k4 waiting, k5 waiting for k4; M2 (mint) has g1 out.
    back: k3 came back and k4 went out. checking / failed / passed: all of M1's cards are back and its final check is in that state.
    plain / nulls: an ordinary board, without the new fields and with them set to null."""
    kid = lambda id, title, state, step, after, wave, fix=False: {'id': id, 'title': title, 'state': state, 'step': step, 'after': after, 'wave': wave, 'fix': fix}
    states = {'k1': ('live', 'done'), 'k2': ('done', 'done'), 'k3': ('running', 'test'), 'k4': ('queued', None), 'k5': ('queued', None)}
    final, extra = 'waiting', []
    if phase == 'back':
        states.update(k3=('live', 'done'), k4=('running', 'build'))
    if phase in ('checking', 'failed', 'passed'):
        states = {k: ('live', 'done') for k in states}
        final = {'checking': 'running', 'failed': 'failed', 'passed': 'passed'}[phase]
        if phase == 'failed':
            extra = [kid('k6aaaaaa', 'Fix: the final check found a gap', 'queued', None, ['k5aaaaaa'], 3, True)]
    kids = [kid('k1aaaaaa', 'Shared brief checker', *states['k1'], [], 0), kid('k2aaaaaa', 'Counter writes briefs', *states['k2'], ['k1aaaaaa'], 1),
            kid('k3aaaaaa', 'Scheduler records results', *states['k3'], ['k1aaaaaa'], 1), kid('k4aaaaaa', 'API returns briefs <b>x</b>', *states['k4'], ['k1aaaaaa'], 1),
            kid('k5aaaaaa', 'Backfill briefs', *states['k5'], ['k4aaaaaa'], 2)] + extra
    done = sum(k['state'] in ('live', 'done') for k in kids)
    m1 = card('m1aaaaaa', 'Every card explains itself', 'P1', 'running' if final != 'passed' else 'live', 'final' if final == 'running' else 'children', chain='m1',
              fleet_color='violet', fleet={'color': 'violet', 'total': len(kids), 'done': done, 'final': final, 'children': kids})
    m2 = card('m2bbbbbb', 'Quest generator', 'P0', 'running', 'children', chain='m2', fleet_color='mint',
              fleet={'color': 'mint', 'total': 2, 'done': 0, 'final': 'waiting',
                     'children': [kid('g1bbbbbb', 'Card spec and validator', 'running', 'build', [], 0), kid('g2bbbbbb', 'Research step', 'queued', None, ['g1bbbbbb'], 1)]})
    child = lambda k, parent, colour, chain: card(k['id'], k['title'], parent['priority'], k['state'], k['step'], chain=chain, after=k['after'], parent=parent['id'],
                                                  fleet_color=colour, run={'round': 1, 'started': NOW - 300, 'agent': 'claude'})
    own1, own2 = [child(k, m1, 'violet', 'm1') for k in kids if k['id'] != 'k2aaaaaa'], [child(k, m2, 'mint', 'm2') for k in m2['fleet']['children']]   # k2 closed long ago: no lane lists it
    cards = own1 + own2
    plain = [card('q1aaaaaa', 'Parked cards say why', 'P1'), card('q2aaaaaa', 'Tests keep temp folders out')]
    live = [card('l1aaaaaa', 'Shipped one', state='live', step='done', run={'ended': NOW - 60})]
    lanes = {'queued': [m1] + plain[:1] + [m2] + plain[1:] + [c for c in cards if c['state'] == 'queued'], 'running': [c for c in cards if c['state'] == 'running'],
             'review': [], 'deploy': [], 'live': [c for c in cards if c['state'] == 'live'] + live, 'parked': [], 'dropped': []}
    if final == 'passed':
        lanes['queued'].remove(m1)
        lanes['live'].insert(0, m1)
    if final == 'running':                  # the final check takes a slot: the mothership card sits in SLOT as it is
        lanes['queued'].remove(m1)
        lanes['running'].insert(0, m1)
    if phase in ('plain', 'nulls'):
        r1 = card('r1aaaaaa', 'Running now', 'P1', 'running', 'test', run={'round': 1, 'started': NOW - 300})
        lanes = {'queued': plain + [card('q3aaaaaa', 'Head', 'P1', chain='c'), card('q4aaaaaa', 'Second', chain='c', after=['q3aaaaaa'])], 'running': [r1], 'review': [], 'deploy': [],
                 'live': live, 'parked': [card('p1aaaaaa', 'Stuck', state='parked', reason='Parked by the scheduler')], 'dropped': []}
        if phase == 'plain':
            for c in sum(lanes.values(), []):
                del c['parent'], c['fleet_color']
    occupants = [{'chain': None, 'quests': [{'id': c['id'], 'title': c['title']}]} for c in lanes['running']]
    return {'updated_at': NOW - 3, 'lanes': lanes, 'slots': {'capacity': 2, 'used': len(occupants), 'occupants': occupants},
            'drain': {'active': False, 'unmerged': 0, 'threshold': 3, 'reason': None}, 'sky': {}}


DETAIL = {'id': 'x', 'title': 'x', 'priority': 'P1', 'grade': 'dev', 'source': 'arthur', 'added': NOW - 9000, 'status': 'todo', 'chain': None, 'after': [], 'excl': [],
          'contract': {'done_when': 'DONE-WHEN raw', 'allowed_paths': ['a.py'], 'verify': 'VERIFY raw', 'max_diff_lines': 260, 'max_rounds': 2},
          'run': None, 'rounds': [], 'review': None, 'parked_reason': None, 'summary': None, 'ledger': None,
          'brief': {'what': 'WHAT text', 'why': 'WHY text', 'steps': ['step one'], 'see': ['see one'], 'scope': 'SCOPE text'}}

DRIVER = r'''
const { chromium } = require('playwright');
const fs = require('fs');
const [pagePath, dataPath] = process.argv.slice(2);
const DATA = JSON.parse(fs.readFileSync(dataPath, 'utf8'));
async function open(browser, options, phase) {
  const context = await browser.newContext(options), page = await context.newPage();
  const st = {phase: phase || 'fleet', errors: [], posts: []};
  page.on('pageerror', e => st.errors.push(e.message));
  await page.route('**/*', route => {
    const req = route.request(), path = new URL(req.url()).pathname, json = o => route.fulfill({contentType: 'application/json', body: JSON.stringify(o)});
    if (path === '/quests') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(pagePath, 'utf8')});
    if (path === '/api/quest-board') return json(DATA.boards[st.phase]);
    if (path === '/api/quest-rules') return json({days: 7, grades: []});
    if (path === '/api/quest-request') { st.posts.push(JSON.parse(req.postData())); return json({ok: true, id: 'r1'}); }
    if (path.startsWith('/api/quest-request/')) return json({pending: true});
    if (path.startsWith('/api/quest/')) return json(DATA.detail);
    if (path === '/api/me') return json({user: 'owner', can_write: true});
    return route.fulfill({status: 404, body: ''});
  });
  await page.goto('http://quest.test/quests');
  await page.waitForSelector('#board .card[data-id]');
  return {page, st};
}
// every finite glide, zoom and transition has ended; a state, never a fixed delay
const settle = page => page.waitForFunction(() => !document.getAnimations().some(a => a.playState === 'running' &&
  a.effect && a.effect.getComputedTiming().iterations !== Infinity), null, {timeout: 5000}).catch(() => {});
const when = (page, fn, arg) => page.waitForFunction(fn, arg, {timeout: 8000}).catch(() => {});
const go = async (p, phase) => { p.st.phase = phase; await p.page.evaluate(() => window.__tower.refresh()); };
// what a light is doing right now: which keyframes, how long, the delay the page gave it, and how far through one blink it is
// (all the lights of one reading are measured in the same instant)
const lights = (page, sels) => page.evaluate(sels => { const out = {}; for(const k in sels){ const el = document.querySelector(sels[k]); if(!el){ out[k] = null; continue; }
    const cs = getComputedStyle(el), an = el.getAnimations().find(a => a.animationName === cs.animationName);
    out[k] = {name: cs.animationName, duration: cs.animationDuration, delay: cs.animationDelay, at: an ? an.effect.getComputedTiming().progress : null}; } return out; }, sels);
const fin = page => page.evaluate(() => { const f = document.querySelector('#pop .map .card.fin'), m = document.querySelector('#board .card.mother[data-id="m1aaaaaa"]');
  return {node: f.className, text: f.querySelector('.m').textContent, opacity: getComputedStyle(f).opacity, mother: m.className, line: m.querySelector('.m').textContent,
    scan: getComputedStyle(m.querySelector('.fleet i')).animationName, lane: m.closest('.lane').classList[1], segs: [...m.querySelectorAll('.fleet i')].map(i => i.className),
    stripe: getComputedStyle(m.querySelector('.fleet i:last-child')).backgroundImage.includes('repeating-linear-gradient'), words: document.getElementById('pop').textContent.split('Final check').pop().slice(0, 12),
    look: (() => { const i = m.querySelector('.i'), cs = getComputedStyle(m), b = i.getBoundingClientRect(); return [m.querySelectorAll('.slab').length, Math.round(b.width), Math.round(b.height), getComputedStyle(m.querySelector('.f')).padding, cs.margin, getComputedStyle(i).backgroundImage, ...['.t', '.m', '.tag'].map(x => getComputedStyle(m.querySelector(x)).fontSize)]; })()}; });
(async () => {
  const out = {};
  const browser = await chromium.launch();
  const a = await open(browser, {viewport: {width: 1280, height: 900}}), page = a.page;
  await settle(page);
  out.board = await page.evaluate(() => { const q = document.querySelector('.lane.queue'), b = document.querySelector('.lane.build'), l = document.querySelector('.lane.live');
    const m = q.querySelector('.card.mother[data-id="m1aaaaaa"]'), kid = b.querySelector('.card[data-id="k3aaaaaa"]'), slabs = [...m.querySelectorAll('.slab')];
    return {mothers: [...q.querySelectorAll(':scope > .card.mother')].map(x => x.dataset.id), slabs: slabs.length, slabStep: slabs.map(s => new DOMMatrix(getComputedStyle(s).transform).m41),
      shades: slabs.map(s => getComputedStyle(s, '::after').opacity), edge: getComputedStyle(slabs[0]).backgroundColor, frame: getComputedStyle(m.querySelector('.f')).paddingTop,
      face: [Math.round(m.querySelector('.i').getBoundingClientRect().height) + 'px', getComputedStyle(m.querySelector('.t')).fontSize, getComputedStyle(m.querySelector('.fleet i')).height, getComputedStyle(m).marginBottom, getComputedStyle(m).marginRight],
      segs: [...m.querySelectorAll('.fleet i')].map(i => i.className), line: m.querySelector('.m').textContent, label: m.querySelector('.tag').textContent,
      queueIds: [...q.querySelectorAll('.card[data-id]')].map(x => x.dataset.id), liveIds: [...l.querySelectorAll('.card[data-id]')].map(x => x.dataset.id), slotIds: [...b.querySelectorAll('.slotwrap .card[data-id]')].map(x => x.dataset.id),
      count: q.querySelector('.ct').textContent, kid: kid.className, kidTag: kid.querySelector('.tag').textContent, kidTagColour: getComputedStyle(kid.querySelector('.tag')).color, kidLine: getComputedStyle(kid.querySelector('.m')).color,
      kidNow: getComputedStyle(kid.querySelector('.pbL .now i')).backgroundColor, kidBar: kid.querySelectorAll('.pbL > div').length, beacons: document.querySelectorAll('.bcn, .card .dot').length,
      heights: [...document.querySelectorAll('#board .lane')].map(x => Math.round(x.getBoundingClientRect().height)), radius: getComputedStyle(q).borderRadius, overflow: document.documentElement.scrollWidth - innerWidth,
      escaped: !document.querySelector('#board .t b'), buttons: [...document.querySelectorAll('#board-head button, #board button, .wrap > .tools button')].map(x => x.textContent).filter(t => /launch|advance|fail|play|reset|pulse|double|beat/i.test(t))}; });
  out.lights = await lights(page, {mother: '.card.mother[data-id="m1aaaaaa"]', kid: '.lane.build .card[data-id="k3aaaaaa"]', seg: '.card.mother[data-id="m1aaaaaa"] .fleet i.out',
    mother2: '.card.mother[data-id="m2bbbbbb"]', kid2: '.lane.build .card[data-id="g1bbbbbb"]'});
  // pointing at a mothership lifts it like every other card; an ordinary card can still be dragged past it
  await page.locator('.card.mother[data-id="m1aaaaaa"]').hover(); await settle(page);
  out.hover = await page.evaluate(() => new DOMMatrix(getComputedStyle(document.querySelector('.card.mother[data-id="m1aaaaaa"]')).transform).m42);
  await page.mouse.move(2, 2); await settle(page);
  const q2 = await page.locator('.lane.queue .card[data-id="q2aaaaaa"]').boundingBox(), top = await page.locator('.lane.queue .card.mother').first().boundingBox();
  await page.mouse.move(q2.x + 30, q2.y + q2.height / 2); await page.mouse.down(); await page.mouse.move(q2.x + 60, q2.y + 10, {steps: 3});
  await page.mouse.move(top.x + 60, top.y + 4, {steps: 8}); await page.mouse.up();
  for (let i = 0; i < 160 && !a.st.posts.length; i++) await new Promise(r => setTimeout(r, 50));   // until the drop is posted
  out.reorder = a.st.posts.slice(-1)[0];
  await page.mouse.move(2, 2); await settle(page);
  // dragging the mothership itself does nothing: it opens on a click
  const mb = await page.locator('.card.mother[data-id="m1aaaaaa"]').boundingBox(), posts = a.st.posts.length;
  await page.mouse.move(mb.x + 40, mb.y + 40); await page.mouse.down(); await page.mouse.move(mb.x + 300, mb.y + 200, {steps: 6}); await page.mouse.up();
  out.motherDrag = [a.st.posts.length - posts, await page.evaluate(() => document.querySelectorAll('.drag').length)];
  await page.keyboard.press('Escape'); await settle(page);
  // opening the mothership: the map comes right under the title, in rows
  await page.locator('.card.mother[data-id="m1aaaaaa"]').click(); await when(page, () => [...document.querySelectorAll('#pop .map .node')].some(n => n.getAnimations().length));
  out.flying = await page.evaluate(() => [...document.querySelectorAll('#pop .map .node')].filter(n => n.getAnimations().length).length);
  await when(page, () => !document.getElementById('pop').hidden && document.getElementById('pop').textContent.includes('Technical record')); await settle(page);
  out.map = await page.evaluate(() => { const p = document.getElementById('pop'), h2 = p.querySelector('h2'), map = p.querySelector('.map'), box = document.getElementById('pop-i'), t = p.textContent;
    const nodes = [...map.querySelectorAll('.node')], r = x => x.getBoundingClientRect(), rowOf = n => Math.round(r(n).left - r(map).left);
    return {cls: p.className, head: p.querySelector('.ph .tag').textContent, width: Math.round(r(p).width), after: [h2.nextElementSibling.className, h2.nextElementSibling.nextElementSibling.className],
      line: p.querySelector('.st').textContent, gap: Math.round(r(map).top - r(h2).bottom), nodes: nodes.map(n => n.dataset.n), waves: [...map.querySelectorAll('.col')].map(w => w.textContent),
      rows: [...new Set(nodes.map(rowOf))].length, row2: nodes.filter(n => rowOf(n) === rowOf(nodes[1])).map(n => n.dataset.n), chips: nodes.map(n => (n.querySelector('.after') || {textContent: ''}).textContent),
      tags: nodes.slice(0, 2).map(n => n.querySelector('.tag').textContent), kinds: nodes.map(n => n.querySelector('.card').className), lines: nodes.map(n => n.querySelector('.m').textContent),
      bars: map.querySelectorAll('.mbar').length, nodeH: Math.round(r(nodes[0].querySelector('.i')).height) + 'px', wait: getComputedStyle(nodes[3].querySelector('.card')).opacity,
      svg: map.querySelectorAll('svg, path').length, modes: p.querySelectorAll('.mapmode, [data-mode]').length, inside: r(nodes[nodes.length - 1]).right <= r(map).right + 1 && map.scrollWidth <= map.clientWidth + 1,
      order: ['Shared brief checker', 'What this is', 'Why', 'What will be done', 'You will see', 'Scope', 'When all child cards are back', 'Technical record'].map(x => t.indexOf(x)), acts: p.querySelectorAll('.acts .btn').length,
      escaped: !map.querySelector('.t b'), sideways: box.scrollWidth - box.clientWidth}; });
  out.mapLights = await lights(page, {node: '#pop .map .node[data-n="k3aaaaaa"] .card', mother: '.card.mother[data-id="m1aaaaaa"]'});
  // pointing at a node: the cards before and after it stay lit, the rest go dim
  await page.locator('#pop .map .node[data-n="k4aaaaaa"] .card').hover();
  await page.waitForFunction(() => getComputedStyle(document.querySelector('#pop .map .node[data-n="k2aaaaaa"]')).opacity === '0.22', null, {timeout: 4000}).catch(() => {});
  out.focus = await page.evaluate(() => { const map = document.querySelector('#pop .map'); return {on: map.classList.contains('focus'), lit: [...map.querySelectorAll('.node.rel')].map(n => n.dataset.n).sort(),
    dim: getComputedStyle(map.querySelector('.node[data-n="k2aaaaaa"]')).opacity, chip: getComputedStyle(map.querySelector('.node[data-n="k5aaaaaa"] .after')).color}; });
  // a node is the card: a click opens that child, and from there a link leads back to the mothership
  const title = () => page.locator('#pop h2').textContent();
  await page.locator('#pop .map .node[data-n="k3aaaaaa"] .card').click(); await when(page, () => !!document.querySelector('#pop [data-act="mom"]') && document.getElementById('pop').textContent.includes('Technical record')); await settle(page);
  out.child = await page.evaluate(() => { const p = document.getElementById('pop'); return {title: p.querySelector('h2').textContent, cls: p.className, glow: getComputedStyle(p).animationName, part: p.querySelector('[data-act="mom"]').textContent,
    map: p.querySelectorAll('.map').length, brief: p.textContent.includes('WHAT text') && p.textContent.includes('Technical record')}; });
  await page.locator('#pop [data-act="mom"]').click(); await when(page, () => document.querySelectorAll('#pop .map .node').length > 0); await settle(page);
  out.backToMother = [await title(), await page.evaluate(() => document.querySelectorAll('#pop .map .node').length)];
  await page.locator('#pop .map .node[data-n="k5aaaaaa"] .card').click(); await when(page, () => !!document.querySelector('#pop [data-act="mom"]') && !document.querySelector('#pop .map')); await settle(page);
  out.waitingChild = await page.evaluate(() => { const p = document.getElementById('pop'); return [p.querySelector('h2').textContent, p.querySelector('.st').textContent, p.className, [...p.querySelectorAll('.acts .btn')].map(b => b.textContent)]; });
  await page.locator('#pop [data-act="mom"]').click(); await when(page, () => document.querySelectorAll('#pop .map .node').length > 0); await settle(page);
  await page.locator('#pop .map .node[data-n="k2aaaaaa"] .card').click(); await when(page, () => !!document.querySelector('#pop [data-act="mom"]') && !document.querySelector('#pop .map')); await settle(page);
  out.goneChild = [await title(), await page.locator('#pop .st').textContent()];
  await page.locator('#pop [data-act="mom"]').click(); await when(page, () => document.querySelectorAll('#pop .map .node').length > 0); await settle(page);
  // the final check: all cards back → checking → failed (a fix card is added) → passed (the mothership goes live)
  out.final = {waiting: await fin(page)};
  for (const phase of ['checking', 'failed', 'passed']) { await go(a, phase); await settle(page); out.final[phase] = await fin(page); }
  out.finalWords = await page.evaluate(() => [...document.querySelectorAll('#feed li')].map(li => li.textContent.slice(5)));
  out.errors = a.st.errors;
  // between two snapshots: k3 is done and flies back into the mothership, k4 leaves from the mothership for the open slot
  const b = await open(browser, {viewport: {width: 1280, height: 900}}); await settle(b.page);
  await go(b, 'back');
  await b.page.waitForFunction(() => document.querySelector('.flyback'), null, {timeout: 5000}).catch(() => {});
  out.moves = await b.page.evaluate(() => { const g = document.querySelector('.flyback'), k4 = document.querySelector('.lane.build .card[data-id="k4aaaaaa"]'), m = document.querySelector('.card.mother[data-id="m1aaaaaa"]');
    return {ghost: !!g && g.querySelector('.card').dataset.id, ghostMove: g ? g.style.transition : '', launch: k4.style.transition, from: Math.abs(new DOMMatrix(getComputedStyle(k4).transform).m41) > 50,
      k4: k4.className, k3Seg: m.querySelector('[data-seg="k3aaaaaa"]').className, line: m.querySelector('.m').textContent, feed: [...document.querySelectorAll('#feed li')].slice(0, 2).map(li => li.textContent.slice(5))}; });
  await when(b.page, () => !document.querySelector('.flyback') && document.querySelector('[data-seg="k3aaaaaa"]').classList.contains('hit'));
  out.landed = await b.page.evaluate(() => ({ghosts: document.querySelectorAll('.flyback').length, hit: document.querySelector('[data-seg="k3aaaaaa"]').className, k4: document.querySelector('.lane.build .card[data-id="k4aaaaaa"]').classList.contains('thud')}));
  out.lightsAfter = await lights(b.page, {mother: '.card.mother[data-id="m1aaaaaa"]', kid: '.lane.build .card[data-id="k4aaaaaa"]', seg: '.card.mother[data-id="m1aaaaaa"] .fleet i.out'});
  // 390 wide: nothing runs off the side, on the board or in the opened mothership; one card per line
  const ph = await open(browser, {viewport: {width: 390, height: 844}, hasTouch: true, isMobile: true}); await settle(ph.page);
  out.phone = {overflow: await ph.page.evaluate(() => document.documentElement.scrollWidth - innerWidth), mother: await ph.page.evaluate(() => { const m = document.querySelector('.card.mother'), s = m.querySelector('.slab.s8').getBoundingClientRect(); return [m.querySelectorAll('.slab').length, s.right <= innerWidth]; })};
  await ph.page.locator('.card.mother[data-id="m1aaaaaa"]').tap(); await when(ph.page, () => document.querySelectorAll('#pop .map .node').length > 0); await settle(ph.page);
  out.phoneMap = await ph.page.evaluate(() => { const p = document.getElementById('pop'), box = document.getElementById('pop-i'), map = p.querySelector('.map'), nodes = [...map.querySelectorAll('.node')], r = x => x.getBoundingClientRect();
    return {overflow: document.documentElement.scrollWidth - innerWidth, sideways: box.scrollWidth - box.clientWidth, mapScroll: map.scrollWidth - map.clientWidth, lefts: [...new Set(nodes.map(n => Math.round(r(n).left)))].length,
      tops: nodes.map(n => Math.round(r(n).top)).every((t, i, all) => !i || t > all[i - 1]), right: Math.max(...nodes.map(n => r(n).right)) <= innerWidth, nodes: nodes.length, waves: [...map.querySelectorAll('.col')].map(w => w.textContent),
      after: [p.querySelector('h2').nextElementSibling.className, p.querySelector('h2').nextElementSibling.nextElementSibling.className], nodeH: Math.round(r(nodes[0].querySelector('.i')).height) + 'px'}; });
  // a board without the new fields, and one with them set to null, draw the same page as before: no mothership, no label, ice blue
  const plain = await open(browser, {viewport: {width: 1280, height: 900}}, 'plain'), nulls = await open(browser, {viewport: {width: 1280, height: 900}}, 'nulls');
  await settle(plain.page); await settle(nulls.page);
  const dom = p => p.evaluate(() => ({html: document.getElementById('board').innerHTML, extra: document.querySelectorAll('.mother, .slab, .tag, .flt, .fleet, .map, .flyback').length,
    styled: [...document.querySelectorAll('#board .card[style]')].length, glow: getComputedStyle(document.querySelector('.lane.build .card.run')).animationName}));
  const one = await dom(plain.page), two = await dom(nulls.page);
  await plain.page.locator('.lane.build .card[data-id="r1aaaaaa"]').click(); await when(plain.page, () => !document.getElementById('pop').hidden && document.getElementById('pop').textContent.includes('Technical record')); await settle(plain.page);
  out.plain = {same: one.html === two.html, extra: one.extra + two.extra, styled: one.styled, glow: one.glow, cards: (one.html.match(/data-id=/g) || []).length,
    pop: await plain.page.evaluate(() => { const p = document.getElementById('pop'); return [p.className, p.getAttribute('style') || '', p.querySelectorAll('.map, .tag, [data-act="mom"]').length, p.querySelector('.ph .cap').textContent]; })};
  out.html = one.html;
  out.otherErrors = b.st.errors.concat(ph.st.errors, plain.st.errors, nulls.st.errors);
  await browser.close();
  console.log(JSON.stringify(out));
})().catch(error => { console.log(JSON.stringify({fail: String(error.stack || error.message || error)})); process.exit(0); });
'''


def start_browser():
    data = {'boards': {p: board(p) for p in ('fleet', 'back', 'checking', 'failed', 'passed', 'plain', 'nulls')}, 'detail': DETAIL}
    temp = tempfile.mkdtemp(prefix='quest-mothership-')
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


# started at import so its fixed waits overlap the other test files; a filtered run (-k) starts it only if this class is picked
EARLY = start_browser() if NODE and '-k' not in sys.argv else None


def close(a, b):
    """Two lights are at the same point of their blink (a blink is 1.6 s; 0.03 of it is 48 ms; the ends of a blink meet)."""
    gap = abs(a['at'] - b['at'])
    return min(gap, 1 - gap) < 0.03


@unittest.skipUnless(NODE, 'node is not installed')
class MothershipInBrowser(unittest.TestCase):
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

    def test_no_script_errors(self):
        self.assertEqual(self.out['errors'] + self.out['otherErrors'], [])

    def test_mothership_is_a_slab_of_eight_plates_and_stays_in_the_queue(self):
        b = self.out['board']
        self.assertEqual(b['mothers'], ['m1aaaaaa', 'm2bbbbbb'])
        self.assertEqual(b['slabs'], 8)
        self.assertEqual(b['slabStep'], [16, 14, 12, 10, 8, 6, 4, 2])                 # 2px a plate, the lowest drawn first
        self.assertEqual(b['shades'], ['0.86', '0.78', '0.69', '0.6', '0.52', '0.43', '0.35', '0.27'])   # darker the further down
        self.assertEqual(b['edge'], 'rgb(154, 154, 162)')                             # the silver card's metal
        self.assertEqual((b['frame'], b['face']), ('2.5px', ['118px', '17px', '9px', '20px', '18px']))   # 118 is the whole face, padding included, as in the prototype
        self.assertEqual(b['label'], 'Mothership · M1AA')
        self.assertEqual(b['count'], '4')                                             # two motherships and two ordinary cards
        self.assertEqual(b['buttons'], [])                                            # none of the demo's buttons
        self.assertEqual(self.out['hover'], -5)                                       # lifts like every card
        self.assertEqual(self.out['motherDrag'], [0, 0])                              # not dragged
        self.assertEqual(self.out['reorder'], {'action': 'reorder', 'quest': 'q2aaaaaa', 'target': 'q1aaaaaa', 'where': 'before'})   # other cards still are; dropped above the motherships, a card lands first below them and never aims at one

    def test_fleet_bar_has_one_segment_per_child(self):
        b = self.out['board']
        self.assertEqual(b['segs'], ['done', 'done', 'out', '', ''])
        self.assertEqual(b['line'], '2 of 5 done · 1 out')

    def test_children_live_inside_the_mothership_until_they_go_out(self):
        b = self.out['board']
        self.assertEqual(b['queueIds'], ['m1aaaaaa', 'm2bbbbbb', 'q1aaaaaa', 'q2aaaaaa'])   # not stacked with the mothership by their shared chain
        self.assertEqual(b['liveIds'], ['l1aaaaaa'])                                  # a finished child is back on the mothership
        self.assertEqual(sorted(b['slotIds']), ['g1bbbbbb', 'k3aaaaaa'])
        self.assertEqual(len(set(b['heights'])), 1, b['heights'])
        self.assertEqual((b['radius'], b['overflow']), ('0px', 0))
        self.assertTrue(b['escaped'])

    def test_child_out_in_a_slot_glows_in_the_mothership_s_colour_with_a_text_label(self):
        b = self.out['board']
        self.assertEqual(b['kid'].split(), ['card', 'silver', 'flt', 'p-pulse', 'c-violet', 'fixed'])   # the board's own card; no ice-blue 'run'
        self.assertEqual(b['kidTag'], 'M1AA · 3 of 5')
        self.assertEqual({b['kidTagColour'], b['kidLine'], b['kidNow']}, {'rgb(181, 140, 255)'})
        self.assertEqual((b['kidBar'], b['beacons']), (5, 0))                         # the usual stage bar; no little lamp

    def test_lights_of_one_mothership_share_one_clock_and_all_motherships_one_rhythm(self):
        for lights in (self.out['lights'], self.out['lightsAfter']):                  # also after the board was redrawn
            mother, kid, seg = lights['mother'], lights['kid'], lights['seg']
            self.assertEqual((mother['name'], kid['name'], seg['name']), ('g-pulse-violet', 'g-pulse-violet', 'b-pulse'))
            self.assertEqual(mother['delay'], kid['delay'])
            self.assertTrue(close(mother, kid) and close(mother, seg), lights)
        l = self.out['lights']
        self.assertEqual((l['mother2']['name'], l['kid2']['name']), ('g-pulse-mint', 'g-pulse-mint'))
        self.assertEqual({l[k]['duration'] for k in l}, {'1.6s'})                     # same blink, same rhythm; only the colour differs
        self.assertTrue(close(l['mother'], l['mother2']) and close(l['mother2'], l['kid2']), l)
        m = self.out['mapLights']
        self.assertEqual(m['node']['name'], 'g-pulse-violet')
        self.assertTrue(close(m['node'], m['mother']), m)                             # the node in the opened map too

    def test_opened_mothership_has_the_map_right_under_the_title(self):
        m = self.out['map']
        self.assertEqual((m['cls'], m['head'], m['width']), ('pop silver mom', 'Mothership · M1AA · P1', 1080))
        self.assertEqual(m['after'], ['st', 'map m-formation'])                # title, its one-line count, the map: nothing else between
        self.assertEqual(m['line'], '2 of 5 cards done · 1 out now')
        self.assertLess(m['gap'], 60)
        self.assertGreater(self.out['flying'], 0)                                     # the cards fly out of the label into formation
        self.assertEqual(m['order'], sorted(m['order']))                              # then the plain-language fields, as on every card
        self.assertNotIn(-1, m['order'])
        self.assertEqual((m['acts'], m['sideways']), (0, 0))

    def test_map_is_columns_of_waves_ending_in_the_final_check(self):
        m = self.out['map']
        self.assertEqual(m['nodes'], ['k1aaaaaa', 'k2aaaaaa', 'k3aaaaaa', 'k4aaaaaa', 'k5aaaaaa', 'FINAL'])
        self.assertEqual((m['waves'], m['rows']), (['First', 'Then · together', 'Then', 'Last'], 4))   # one column per wave
        self.assertEqual(m['row2'], ['k2aaaaaa', 'k3aaaaaa', 'k4aaaaaa'])             # cards of one wave side by side
        self.assertEqual(m['chips'], ['', 'after K1AA', 'after K1AA', 'after K1AA', 'after K4AA', ''])
        self.assertEqual(m['tags'], ['M1AA · 1 of 5', 'M1AA · 2 of 5'])
        self.assertEqual([k.split() for k in m['kinds']], [['card', 'silver'], ['card', 'silver'], ['card', 'silver', 'flt', 'p-pulse', 'c-violet'],
                                                           ['card', 'silver', 'wait'], ['card', 'silver', 'wait'], ['card', 'fin', 'silver']])
        self.assertEqual(m['lines'][:3] + m['lines'][5:], ['K1AA · dev · done', 'K2AA · done', 'K3AA · dev · test', 'waits for 3 cards'])
        self.assertEqual((m['bars'], m['nodeH'], m['wait']), (1, '96px', '0.62'))
        self.assertEqual((m['svg'], m['modes']), (0, 0))                              # no lines, no other formations
        self.assertTrue(m['inside'] and m['escaped'])
        f = self.out['focus']
        self.assertEqual((f['on'], f['lit'], f['dim'], f['chip']), (True, ['k1aaaaaa', 'k4aaaaaa', 'k5aaaaaa'], '0.22', 'rgb(181, 140, 255)'))

    def test_a_node_opens_that_child_and_the_child_leads_back(self):
        c = self.out['child']
        self.assertEqual((c['title'], c['cls'], c['glow']), ('Scheduler records results', 'pop silver flt p-pulse c-violet', 'g-pulse-violet'))
        self.assertEqual((c['part'], c['map']), ('M1AA · Every card explains itself', 0))
        self.assertTrue(c['brief'])
        self.assertEqual(self.out['backToMother'], ['Every card explains itself', 6])
        self.assertEqual(self.out['waitingChild'], ['Backfill briefs', 'Waiting for K4AA', 'pop silver', ['Pause']])
        self.assertEqual(self.out['goneChild'], ['Counter writes briefs', 'Live · merged and deployed'])

    def test_final_check_node_shows_its_four_states(self):
        f = self.out['final']
        self.assertEqual((f['waiting']['text'], f['waiting']['node'], f['waiting']['opacity'], f['waiting']['words']), ('waits for 3 cards', 'card fin silver', '0.7', 'When all chi'))
        self.assertEqual((f['checking']['text'], f['checking']['node'], f['checking']['opacity']), ('checking what you will see', 'card fin silver flt p-pulse c-violet', '1'))
        self.assertIn('checking', f['checking']['mother'].split())
        self.assertEqual((f['checking']['scan'], f['checking']['line'], f['checking']['lane']), ('scan', 'Final check · checking what you will see', 'build'))
        self.assertEqual(f['checking']['look'], f['waiting']['look'])        # same card in SLOT: plates, size and frame unchanged
        self.assertTrue(f['checking']['words'].startswith('Checking now'))
        self.assertEqual((f['failed']['text'], f['failed']['line'], f['failed']['lane']), ('failed · a fix card was added', 'Final check failed · a fix card was added', 'queue'))
        self.assertEqual((f['failed']['segs'], f['failed']['stripe']), (['done'] * 5 + ['fix'], True))
        self.assertTrue(f['failed']['words'].startswith('Not passed'))
        self.assertEqual((f['passed']['text'], f['passed']['node'], f['passed']['opacity']), ('passed · everything is live', 'card fin silver passed', '1'))
        self.assertEqual((f['passed']['lane'], f['passed']['line']), ('live', 'all 5 cards are live · final check passed'))
        self.assertTrue(f['passed']['words'].startswith('Passed.'))
        words = ' | '.join(self.out['finalWords'])
        for said in ('M1AA has all its cards back. Final check:', 'M1AA final check failed.', 'M1AA passed its final check and is live.'):
            self.assertIn(said, words)

    def test_between_two_snapshots_a_child_flies_back_and_the_next_leaves_from_the_mothership(self):
        m, landed = self.out['moves'], self.out['landed']
        self.assertEqual(m['ghost'], 'k3aaaaaa')
        self.assertIn('1.1s', m['ghostMove'])
        self.assertIn('1.25s', m['launch'])                                           # the board's own slow glide, starting at the mothership
        self.assertTrue(m['from'])
        self.assertIn('c-violet', m['k4'])
        self.assertEqual((m['k3Seg'], m['line']), ('done', '3 of 5 done · 1 out'))
        self.assertEqual(sorted(m['feed']), ['K3AA is back on M1AA. 3 of 5 done.', 'M1AA sends out K4AA: API returns briefs <b>x</b>.'])
        self.assertEqual((landed['ghosts'], landed['hit']), (0, 'done hit'))          # the ghost is gone and its segment flashed

    def test_phone_nothing_runs_off_the_side(self):
        p, m = self.out['phone'], self.out['phoneMap']
        self.assertEqual((p['overflow'], p['mother']), (0, [8, True]))
        self.assertEqual((m['overflow'], m['sideways'], m['mapScroll']), (0, 0, 0))
        self.assertEqual((m['nodes'], m['lefts'], m['waves']), (6, 1, ['First', 'Then · together', 'Then', 'Last']))   # one card per line
        self.assertTrue(m['tops'] and m['right'])
        self.assertEqual((m['after'], m['nodeH']), (['st', 'map m-formation'], '88px'))

    def test_a_board_without_the_new_fields_draws_as_before(self):
        p = self.out['plain']
        self.assertTrue(p['same'])
        self.assertEqual((p['extra'], p['styled'], p['glow'], p['cards']), (0, 0, 'run', 7))
        self.assertEqual(p['pop'], ['pop silver run', '', 0, 'R1AA · P1 · dev'])
        html = re.sub(r' +', ' ', self.out['html'])                                   # the markup of a card is what it was before motherships
        self.assertIn('<div class="card silver " data-g="q:q1aaaaaa" data-id="q1aaaaaa" tabindex="0"><div class="f"><div class="i"><div class="t">Parked cards say why</div>', html)
        self.assertIn('<div class="card silver run fixed " data-g="q:r1aaaaaa" data-id="r1aaaaaa" data-pop="r1aaaaaa" role="button" tabindex="0"><div class="f"><div class="i"><div class="t">Running now</div>', html)


if __name__ == '__main__':
    unittest.main()
