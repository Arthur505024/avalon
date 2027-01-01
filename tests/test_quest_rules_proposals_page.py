"""Rules page on /quests (#engine), Proposals and Candidates: the approved template design/proposals/rule-engine/prototypes/rules-engine-2026-12-08.html
(sections Proposals and Candidates), data from GET /api/rule-proposals and the owner's actions on POST. In a real browser: the 'Who approves' sheet,
grouping with counts, approve, reject with one line of reason, keep in shadow, undo, write up a lead, the simulation table, no codes on screen, 390 px."""
import _util
import json, os, re, shutil, tempfile, unittest

import test_quest_board_layout as qb
import test_quest_rules_engine_page as ep

SECTIONS = ('#props', '#cands', '#approve-row', '.cmp', '.grp', '.pbL', '.simw')
M = lambda b, a, c: {'before': b, 'after': a, 'outcome': c}   # GET /api/rule-proposals results.sim.scenarios


def proposal(pid, kind, point, rule, param, before, after, direction, stage, needs=None, sim=None, shadow=None, reason=None):
    return {'type': 'proposal', 'id': pid, 'kind': kind, 'point': point, 'rule_id': rule, 'param': param, 'before': before, 'after': after,
            'direction': direction, 'stage': stage, 'reason': reason, 'proposed_by': 'avalon', 'needs': needs,
            'results': {'sim': sim, 'shadow': shadow, 'contribution': None}, 'created_at': '2026-12-08T03:00:00+08:00', 'updated_at': '2026-12-08T03:00:00+08:00'}


def listing():
    sim = {'state': 'done', 'passed': True, 'verdict': 'PASS', 'scenarios': {   # as the API sends it: scenario -> metric -> before, after, outcome
        'last_week': {'merged_per_day': M(52, 61, 'better'), 'lead_p50_s': M(2040, 1860, 'better'), 'parked_rate': M(0.11, 0.12, 'same'), 'quota_unused_pct': M(38, 29, 'better')},
        'vendor_no_quota': {'merged_per_day': M(47, 49, 'same'), 'lead_p50_s': M(2340, 2460, 'same'), 'parked_rate': M(0.13, 0.16, 'worse'), 'quota_unused_pct': M(44, 41, 'same')}}}
    shadow = {'state': 'done', 'day': 7, 'days': 7, 'divergences': 9, 'extended': False, 'gate': {'passed': True, 'ticks': 300, 'errors': 0, 'decisions': 212}}
    return {'approval_mode': {'value': 'guarded', 'choices': ['guarded', 'manual', 'model', 'auto'], 'default': 'guarded'}, 'needs_you_count': 3, 'groups': {
        'needs_you': [{'type': 'candidate', 'id': 'c1', 'kind': 'value', 'point': 'start', 'rule_id': 'slots', 'param': 'p0_extra_slots', 'before': 1, 'after': 0,
                       'direction': 'tighter', 'stage': 'Candidate', 'needs': 'promote', 'proposed_by': 'avalon', 'created_at': '2026-12-08T03:00:00+08:00'},
                      proposal('p1', 'value', 'start', 'slots', 'wip', 2, 3, 'looser', 'Shadow', 'approve', sim, shadow),
                      proposal('p2', 'new_rule', 'failure', 'small_review_fix', None, None, None, 'new', 'Simulated', 'cannot_simulate',
                               {'state': 'cannot', 'passed': False, 'verdict': None, 'cannot': {'code': 'point_not_simulated', 'point': 'failure'}})],
        'running': [proposal('p3', 'value', 'start', 'cpu', 'psi_cpu_max', 20, 15, 'tighter', 'Shadow', shadow={'state': 'running', 'day': 1, 'days': 3, 'divergences': 1, 'gate': None}),
                    proposal('p4', 'switch', 'start', 'p3', None, False, True, 'tighter', 'Live')],
        'recently_closed': [proposal('p5', 'value', 'start', 'slots', 'wip', 2, 4, 'looser', 'Refused', reason='simulation FAIL: parked rate rose')]}}


DRIVER = qb.QUICK + r'''
const { chromium } = require('playwright'), fs = require('fs'), [pagePath, dataPath, shots] = process.argv.slice(2);
const DATA = JSON.parse(fs.readFileSync(dataPath, 'utf8')), posted = [];
async function open(browser, width, P) {
  const page = await (await browser.newContext({viewport: {width, height: 900}})).newPage(), errors = [];
  page.on('pageerror', e => errors.push(e.message));
  await page.addInitScript(QUICK);
  await page.route('**/*', route => {
    const req = route.request(), path = new URL(req.url()).pathname, json = (o, s) => route.fulfill({status: s || 200, contentType: 'application/json', body: JSON.stringify(o)});
    if (path === '/quests') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(pagePath, 'utf8')});
    if (path === '/api/rule-proposals' && req.method() === 'POST') {
      const b = JSON.parse(req.postData()); posted.push(b); const G = P.groups, all = [].concat(G.needs_you, G.running, G.recently_closed);
      const take = id => { for (const g of Object.values(G)) { const i = g.findIndex(x => x.id === id); if (i >= 0) return g.splice(i, 1)[0]; } };
      if (b.action === 'approval_mode.set') P.approval_mode.value = b.value;
      else if (b.action === 'proposals.reject' && !b.reason) return json({ok: false, error: 'reason_required'}, 400);
      else if (b.action === 'proposals.approve') G.running.push(Object.assign(take(b.id), {stage: 'Live', needs: null}));
      else if (b.action === 'proposals.reject') G.recently_closed.unshift(Object.assign(take(b.id), {stage: 'Rejected', needs: null, reason: b.reason}));
      else if (b.action === 'proposals.promote') G.running.push(Object.assign(take(b.id), {type: 'proposal', stage: 'Proposed', needs: null, results: {}}));
      else if (b.action === 'proposals.undo') G.recently_closed.unshift(Object.assign(take(b.id), {stage: 'Undone'}));
      return json({ok: true});
    }
    const api = {'/api/quest-board': DATA.board, '/api/rule-engine': DATA.engine, '/api/quest-matrix': DATA.matrix, '/api/quest-rules': DATA.rules,
                 '/api/rule-proposals': P, '/api/quest-matrix/auto': {auto: false}, '/api/me': {user: 'owner', can_write: true}}[path];
    return api ? json(api) : route.fulfill({status: 404, body: ''});
  });
  await page.goto('http://quest.test/quests#engine'); await page.waitForSelector('#props details');
  return {page, errors};
}
const groups = page => page.evaluate(() => [...document.querySelectorAll('#props .grp')].map(g => g.textContent));
const rows = page => page.evaluate(() => [...document.querySelectorAll('#props details')].map(d => [d.dataset.id, d.querySelector('summary b').textContent, d.querySelector('.meta').textContent]));
const detail = (page, id) => page.evaluate(id => { const d = document.querySelector('#props details[data-id="' + id + '"]');
  return {what: d.querySelector('.what').textContent, bar: [...d.querySelectorAll('.pbL div')].map(x => x.querySelector('span').textContent + ':' + x.className),
    dt: [...d.querySelectorAll('dt')].map(x => x.textContent), dd: [...d.querySelectorAll('dd')].map(x => x.textContent), tuned: (d.querySelector('.tuned') || {}).textContent || '',
    sim: d.querySelector('.cmp') ? [...d.querySelectorAll('.cmp > div')].filter(x => getComputedStyle(x).display !== 'none').map(x => x.className + '|' + x.textContent) : d.querySelectorAll('.what')[1].textContent,
    acts: [...d.querySelectorAll('.acts .btn')].map(b => b.textContent)}; }, id);
const toast = page => page.locator('#toast').textContent();
(async () => {
  const out = {}, browser = await chromium.launch(), P = JSON.parse(JSON.stringify(DATA.proposals));
  const {page, errors} = await open(browser, 1280, P);
  out.tele = await page.evaluate(() => document.getElementById('re-tele').innerText.replace(/\s+/g, ' '));
  out.groups = await groups(page); out.rows = await rows(page);
  out.tags = await page.evaluate(() => [...document.querySelectorAll('#props summary .ly')].map(e => e.textContent + ':' + getComputedStyle(e).color));
  out.mode = [await page.locator('#mode-btn').textContent(), await page.locator('#mode-what').textContent()];
  out.cands = await page.evaluate(() => [...document.querySelectorAll('#cands details')].map(d => d.querySelector('b').textContent + '|' + d.querySelector('.meta').textContent + '|' + d.querySelector('.btn').textContent));
  for (const id of ['p1', 'p2', 'p4', 'p5']) await page.locator('#props details[data-id="' + id + '"] summary').click();
  out.p1 = await detail(page, 'p1'); out.p2 = await detail(page, 'p2'); out.p4 = await detail(page, 'p4'); out.p5 = await detail(page, 'p5');
  out.all = await page.evaluate(() => document.getElementById('engine').innerText);
  if (shots) await page.screenshot({path: shots + '/after-1280.png', fullPage: true});
  await page.locator('#mode-btn').click(); await page.waitForSelector('#sheet.show');
  out.sheet = await page.evaluate(() => ({title: document.getElementById('sheet-title').textContent, ctx: document.getElementById('sheet-ctx').textContent, hint: document.getElementById('sheet-hint').textContent,
    opts: [...document.querySelectorAll('#sheet-opts .opt')].map(o => o.querySelector('b').textContent + '|' + o.querySelector('span').textContent + (o.classList.contains('sel') ? '|sel' : ''))}));
  await page.locator('#sheet-opts [data-mode="manual"]').click(); await page.waitForFunction(() => document.querySelector('#sheet-opts .sel b').textContent === 'Ask me every time');
  out.modeToast = await toast(page);
  await page.locator('#sheet-done').click(); out.modeAfter = [await page.locator('#mode-btn').textContent(), await page.locator('#sheet').evaluate(e => e.classList.contains('show'))];
  await page.locator('#props details[data-id="p1"] [data-act="approve"]').click(); await page.waitForFunction(() => !document.querySelector('#props [data-act="approve"][data-id="p1"]'));
  out.approveToast = await toast(page); out.afterApprove = [await groups(page), (await rows(page)).find(r => r[0] === 'p1')];
  await page.locator('#props details[data-id="p2"] [data-act="reject"]').click(); await page.locator('#props input.why').waitFor();
  const n = posted.length; await page.locator('#props details[data-id="p2"] [data-act="reject"]').click(); out.emptyReject = [posted.length - n, await toast(page)];
  await page.locator('#props input.why').fill('Wait until failure rules can be simulated');
  await page.locator('#props details[data-id="p2"] [data-act="reject"]').click(); await page.waitForFunction(() => !document.querySelector('#props input.why'));
  out.rejectToast = await toast(page); out.afterReject = [await groups(page), (await rows(page)).find(r => r[0] === 'p2')];
  await page.locator('#cands summary').click(); await page.locator('#cands [data-act="promote"]').click(); await page.waitForFunction(() => !document.querySelector('#cands [data-act="promote"]'));
  out.promote = [await toast(page), await page.locator('#cands').innerText()];
  out.posted = posted; out.errors = errors;
  const phone = await open(browser, 390, JSON.parse(JSON.stringify(DATA.proposals)));
  await phone.page.locator('#props details[data-id="p1"] summary').click();
  out.phone = await phone.page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  out.phoneSim = (await detail(phone.page, 'p1')).sim; out.phoneCols = await phone.page.evaluate(() => getComputedStyle(document.querySelector('#props .cmp')).gridTemplateColumns.split(' ').length);
  if (shots) await phone.page.screenshot({path: shots + '/after-390.png', fullPage: true});
  out.errors = out.errors.concat(phone.errors);
  await browser.close();
  console.log(JSON.stringify(out));
})().catch(error => { console.log(JSON.stringify({fail: String(error.stack || error.message || error)})); process.exit(0); });
'''


class TemplateValues(unittest.TestCase):
    @_util.skipUnless('design/proposals')
    def test_the_two_sections_rules_of_prototype_additions_are_in_the_page(self):
        added = qb.style(qb.read(ep.PROTO)).split('Prototype additions', 1)[1]
        page = set(qb.rules(qb.style(qb.read(qb.PAGE))))
        wanted = [r for r in qb.rules('/*' + added) if any(x in r.split('{', 1)[0] for x in SECTIONS) and '@media' not in r and '.cand.' not in r]   # .cand: the replay trail, a later card
        self.assertTrue(wanted)
        self.assertEqual([r[:90] for r in wanted if r not in page], [])

    def test_words_come_from_the_string_table(self):
        html = qb.read(qb.PAGE)
        for key in ('pr.h2', 'pr.who', 'cd.h2', 'cd.promote', 'mode.guarded', 'mode.manual', 'mode.model', 'mode.auto', 'pr.g.needs_you', 'sim.h', 'pr.teleN'):
            self.assertIn(f"'{key}':", html)
        self.assertNotIn('sample', re.search(r'<div id="engine" hidden>(.*?)\n   </div>', html, re.S).group(1))


@unittest.skipUnless(qb.NODE, 'node is not installed')
class ProposalsInBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.mkdtemp(prefix='quest-proposals-')
        cls.addClassCleanup(shutil.rmtree, temp, True)
        data = {'board': qb.board(), 'engine': ep.engine_data(), 'matrix': qb.matrix(), 'rules': qb.RULES, 'proposals': listing()}
        paths = [os.path.join(temp, n) for n in ('driver.js', 'data.json')]
        for path, text in zip(paths, (DRIVER, json.dumps(data))):
            with open(path, 'w') as f:
                f.write(text)
        env = dict(os.environ, NODE_PATH=os.environ.get('NODE_PATH', f'{qb.TOOLS}/node_modules'),
                   PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH', f'{qb.TOOLS}/ms-playwright'))
        stdout, stderr = _util.browser_output(_util.browser_popen([qb.NODE, paths[0], qb.PAGE, paths[1], os.environ.get('PROPOSALS_PAGE_SHOTS', '')], env=env))
        try:
            cls.out = json.loads(stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            cls.out = {'fail': stderr or stdout}
        fail = cls.out.get('fail')
        if fail and any(mark in fail.lower() for mark in qb.SKIP):
            raise unittest.SkipTest('browser cannot start here: ' + fail[:200])
        assert not fail, fail

    def test_grouping_counts_rows_tags_and_the_strip(self):
        o = self.out
        self.assertIn('PROPOSALS2 NEED YOU', o['tele'])
        self.assertEqual(o['groups'], ['Needs you2', 'Running2', 'Recently closed1'])
        self.assertEqual(o['rows'], [
            ['p1', 'Slots · cards at work: 2 → 3', 'LooserShadow finished, 7 of 7 days · waits for you'],
            ['p2', 'New rule: Small review fix', 'New ruleCannot be simulated · waits for you'],
            ['p3', 'CPU pressure · limit: 20% → 15%', 'TighterShadow day 1 of 3'],
            ['p4', 'P3 only on spare quota: off → on', 'TighterLive · checks start on the next tick'],
            ['p5', 'Slots · cards at work: 2 → 4', 'LooserRefused · did not pass the checks']])
        self.assertEqual(o['tags'][0], 'Looser:rgb(255, 233, 194)')           # looser in the warm colour, the others not
        self.assertNotIn('rgb(255, 233, 194)', o['tags'][2])
        self.assertEqual(o['mode'][0], 'Guarded')
        self.assertTrue(o['mode'][1].startswith('Looser rules and new rules wait for you.'))
        self.assertEqual(o['cands'], ['Slots · extra for P0: 1 → 0|Start · from Avalon|Write it up as a proposal'])

    def test_expanded_proposal_reason_bar_facts_shadow_simulation_and_actions(self):
        p1 = self.out['p1']
        self.assertEqual(p1['what'], 'Changes cards at work of “Slots” from 2 to 3.')
        self.assertEqual(p1['bar'], ['Proposed:done', 'Simulated:done', 'Shadow:now', 'Live:', 'Checked:'])
        self.assertEqual(p1['dt'], ['From', 'Changes', 'Seen'])
        self.assertEqual(p1['dd'], ['Avalon', 'Start · Slots', 'proposed 12-08'])
        self.assertEqual(p1['tuned'], 'Shadow: day 7 of 7, 212 decisions; 9 would have gone differently.')
        self.assertEqual(p1['sim'][:5], ['h|Scenario', 'h|Merged / day', 'h|Lead time', 'h x|Parked', 'h x|Quota unused'])
        self.assertEqual(p1['sim'][5:10], ['|Last weekReal quests, shuffled', 'up|52 → 61', 'up|34 → 31 min', 'same x|11% → 12%', 'up x|38% → 29%'])
        self.assertEqual(p1['sim'][11:15], ['same|47 → 49', 'same|39 → 41 min', 'down x|13% → 16%', 'same x|44% → 41%'])
        self.assertEqual(p1['acts'], ['Approve', 'Reject', 'Keep in shadow'])
        self.assertEqual(self.out['p2']['sim'], 'Simulation: not possible yet for Failure. Only Start rules are simulated so far.')
        self.assertEqual(self.out['p2']['acts'], ['Reject'])   # cannot be simulated: approve would be refused (gates must pass)
        self.assertEqual(self.out['p4']['acts'], ['Undo'])
        self.assertEqual(self.out['p5']['what'], 'Closed because: simulation FAIL: parked rate rose')
        self.assertEqual(self.out['p5']['bar'], ['Proposed:', 'Simulated:', 'Shadow:', 'Live:', 'Checked:'])
        self.assertEqual(self.out['p5']['acts'], [])

    def test_who_approves_sheet_saves_through_the_api(self):
        s = self.out['sheet']
        self.assertEqual(s['title'], 'Who approves a proposal')
        self.assertEqual(s['ctx'], 'Applies to changes of rules. It never changes how proposals are tested.')
        self.assertTrue(s['hint'].startswith('In every mode a proposal must pass simulation and shadow first.'))
        self.assertEqual([x.split('|')[0] for x in s['opts']], ['Guarded', 'Ask me every time', 'A model decides', 'Automatic'])
        self.assertTrue(s['opts'][0].endswith('|sel'))
        self.assertEqual(s['opts'][1], 'Ask me every time|Nothing goes live until you approve it.')
        self.assertEqual(self.out['posted'][0], {'action': 'approval_mode.set', 'value': 'manual'})
        self.assertEqual(self.out['modeToast'], 'Approval: Ask me every time')
        self.assertEqual(self.out['modeAfter'], ['Ask me every time', False])

    def test_approve_reject_with_reason_and_write_up(self):
        o = self.out
        self.assertEqual(o['posted'][1], {'action': 'proposals.approve', 'id': 'p1'})
        self.assertEqual(o['approveToast'], 'Approved · live from the next tick')
        self.assertEqual(o['afterApprove'][0], ['Needs you1', 'Running3', 'Recently closed1'])
        self.assertEqual(o['afterApprove'][1][2], 'LooserLive · checks start on the next tick')
        self.assertEqual(o['emptyReject'], [0, 'Write one line of reason first.'])     # no reason: nothing is sent
        self.assertEqual(o['posted'][2], {'action': 'proposals.reject', 'id': 'p2', 'reason': 'Wait until failure rules can be simulated'})
        self.assertEqual(o['rejectToast'], 'Rejected · reason recorded')
        self.assertEqual(o['afterReject'][0], ['Needs you0', 'Running3', 'Recently closed2'])
        self.assertEqual(o['afterReject'][1][2], 'New ruleRejected')
        self.assertEqual(o['posted'][3], {'action': 'proposals.promote', 'id': 'c1'})
        self.assertEqual(o['promote'][0], 'Written up · starts at Proposed')
        self.assertEqual(o['promote'][1].strip(), 'No leads right now.')
        self.assertEqual(o['errors'], [])

    def test_no_codes_or_sample_tags_on_screen_and_a_phone_fits(self):
        shown = self.out['all']
        for code in ('needs_you', 'recently_closed', 'cannot_simulate', 'point_not_simulated', 'small_review_fix', 'psi_cpu_max', 'p0_extra_slots',
                     'guarded', 'looser', 'last_week', 'merged_per_day', 'sample', 'undefined', 'null'):
            self.assertNotIn(code, shown)
        self.assertEqual(self.out['phone'], 0)
        self.assertEqual(len([x for x in self.out['phoneSim'] if x.startswith('h')]), 3)    # Parked and Quota unused hidden under 640 px
        self.assertEqual(self.out['phoneCols'], 3)


if __name__ == '__main__':
    unittest.main()
