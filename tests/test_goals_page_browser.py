"""The goals page (hub-web/goals.html, docs/goals-page.md) in a real browser against the real server with a temporary home:
the list, a new goal, the switches, a planning run, an answer, drafts, a milestone change, refusals, fifty goals, no goal folder,
the public edition and demo mode. Skipped only when the browser cannot start here. GOALS_SHOTS=<dir> also saves screenshots."""
import _util
import _api
import json, os, shutil, socket, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch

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

DRIVER = r'''
const { chromium } = require('playwright');
const [mode, base, token, now, shots] = process.argv.slice(2);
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
        proc = subprocess.Popen([sys.executable, 'server.py'], cwd=f'{_util.CORE}/hub-web', stdout=log, stderr=log,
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

    def drive(self, mode, base, token=TOKEN):
        path = os.path.join(tempfile.mkdtemp(prefix='goals-driver-'), 'driver.js')
        self.addCleanup(shutil.rmtree, os.path.dirname(path), True)
        Path(path).write_text(DRIVER)
        env = dict(os.environ, NODE_PATH=os.environ.get('NODE_PATH', f'{TOOLS}/node_modules'), PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH', f'{TOOLS}/ms-playwright'))
        stdout, stderr = _util.browser_output(_util.browser_popen([NODE, path, mode, base, token, str(NOW), os.environ.get('GOALS_SHOTS', '')], env=env))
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
        self.assertEqual(set(out['caps']), {'Paused with all goals'})
        self.assertIn('Switch the goal (and all goals) on, then start again.', out['late'])
        self.assertEqual([len(x) for x in out['left']], [1, 1])                                     # one answer each, and no script error (drive)
        tasks = json.loads(Path(tmp, 'core/backlog/tasks.json').read_text())['tasks']
        self.assertEqual([(t['title'], t.get('milestone')) for t in tasks[2:]], [('Cache the home page', 1), ('Plan the next steps of goal Pages load in a second', None)])
        self.assertEqual([m['words'] for m in goals.read(g)['memory']['decided']], ['Search — phones first'])


if __name__ == '__main__':
    unittest.main()
