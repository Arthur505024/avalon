"""Card actions on the Quests page (hub-web/quest.html, docs/quest-actions.md), in a real browser with a made-up board.

The opened card shows the server's options under its status (default filled, each with what happens and what it costs);
Cancel asks once inside the card, then offers Undo; a mothership's Cancel asks about its children; every choice goes out
as a board request and the card shows the scheduler's answer. The slots column lists every card waiting for the owner
under 'Waiting for you', each with its reason in one line. Skipped only when the browser cannot start here.
Set QUEST_SHOTS=<dir> to also save the 390x844 and 1280x800 screenshots."""
import _util
import paths    # defaults for host paths are written only in paths.py
import json, os, shutil, sys, tempfile, time, unittest

NODE = next((p for p in (os.path.join(os.path.expanduser(paths.DEFAULTS['OWNER_HOME']), '.local/node/bin/node'),) if os.path.exists(p)), None) or shutil.which('node')
TOOLS = os.path.join(paths.DEFAULTS['ROOT'], 'tools', 'browser')
PAGE = f'{_util.CORE}/hub-web/quest.html'
SKIP = ('sandbox', 'operation not permitted', 'eperm', 'eacces', 'namespace', 'permission denied', "executable doesn't exist",
        'cannot find module', 'requires node.js')
NOW = int(time.time())


def opt(code, consequence, default=False, cost=None, **params):
    return {'id': code + ''.join(f':{params[k]}' for k in sorted(params)), 'code': code, 'params': params, 'consequence': consequence,
            'est_cost_usd': cost, 'est_minutes': cost, 'default': default}


def card(id, title, state='parked', **more):
    return dict({'id': id, 'title': title, 'priority': 'P2', 'grade': 'dev', 'state': state, 'step': None, 'chain': None, 'after': [], 'excl': [],
                 'needs_owner': state == 'parked', 'failed': False, 'sealed': False, 'run': {}, 'options': []}, **more)


def board():
    cancel = opt('cancel', 'card_cancelled', cost=0)
    queued_child = card('k1aaaaaa', 'Queued child', 'queued', parent='m1aaaaaa', options=[cancel], cancel_children=[])
    live_options = [opt('confirm', 'marks_confirmed', True, cost=0, confirmation='live'),
                    opt('send_back', 'requeued_with_words', confirmation='live')]
    live_wait = {'kind': 'confirm', 'step': 'live'}
    live_child = card('k2aaaaaa', 'Child awaiting confirmation', 'awaiting_confirmation', parent='m1aaaaaa', step='done',
                      waiting_for=live_wait, options=live_options)
    old_child = card('k3aaaaaa', 'Previously deployed child', 'live', parent='m1aaaaaa', step='done',
                     waiting_for=live_wait, options=live_options)
    kids = [{k: c[k] for k in ('id', 'title', 'state', 'step', 'after')} for c in (queued_child, live_child, old_child)]
    parked = [card('p1aaaaaa', 'Tests broke', reason='Tests failed twice', reason_short='tests failed',
                   options=[opt('resume', 'reruns_from_step', True, step='scope', cause='flaky_check'), opt('edit_contract', 'opens_talk', cost=0), cancel],
                   cancel_children=[]),
              card('p2aaaaaa', 'Paused by me', reason_short='paused by you', options=[opt('resume', 'back_to_queue', True, cost=0), cancel], cancel_children=[]),
              card('m1aaaaaa', 'A mothership', reason_short='paused by you', fleet={'color': 'amber', 'final': 'waiting', 'children': kids},
                   options=[opt('resume', 'back_to_queue', True, cost=0), cancel], cancel_children=['cancel', 'detach']),
              card('p3aaaaaa', 'Retrying', needs_owner=False, reason='Crashed', holder={'who': 'scheduler', 'used': 1, 'limit': 3}),
              # rejected by the owner: the scheduler paused it, so the owner decides next even with a holder recorded
              card('p4aaaaaa', 'Rejected', needs_owner=False, reason_short='rejected by you', holder={'who': 'scheduler'}, waiting_for={'kind': 'paused', 'by': 'owner'},
                   options=[opt('resume', 'back_to_queue', True, cost=0), cancel])]
    r1 = card('r1aaaaaa', 'Looks different', 'running', step='confirm', needs_owner=False, run={'started': NOW - 300, 'round': 1},
              options=[opt('confirm', 'deploys', True, confirmation='deploy'), opt('reject', 'reverts_merge', confirmation='deploy'), opt('send_back', 'reverts_merge', confirmation='deploy')])
    # answered: the confirmation is recorded, the card stays in confirm until the next tick and offers nothing
    r2 = card('r2aaaaaa', 'Answered', 'running', step='confirm', needs_owner=False, run={'started': NOW - 200, 'round': 1}, waiting_for=None)
    gone = {'by': 'owner', 'at': NOW - 700, 'reason': 'old', 'undo_until': NOW - 100, 'parent': None}
    dropped = [card('d1aaaaaa', 'Cancelled long ago', 'cancelled', needs_owner=False, cancellation=gone, options=[opt('undo_cancel', 'restores_card', cost=0)]),
               card('d2aaaaaa', 'Cancelled just now', 'cancelled', needs_owner=False, cancellation=dict(gone, at=NOW, undo_until=NOW + 600),
                    options=[opt('undo_cancel', 'restores_card', cost=0)])]
    live = [live_child, old_child,
            card('l2aaaaaa', 'Previously deployed', 'live', step='done', waiting_for=live_wait, options=live_options),
            card('l3aaaaaa', 'Previously closed without a deploy', 'closed', step='done', waiting_for=live_wait, options=live_options),
            card('l4aaaaaa', 'Deployed on an older board', 'live', step='confirm'),
            card('l1aaaaaa', 'Shipped, waiting for confirmation', 'awaiting_confirmation', step='done', options=live_options),
            card('l5aaaaaa', 'Ready for acceptance', 'awaiting_confirmation', step='done', waiting_for={'kind': 'confirm', 'step': 'owner'}),
            card('l6aaaaaa', 'Confirmation answered', 'awaiting_confirmation', step='done', waiting_for=None)]
    lanes = {'queued': [card('q1aaaaaa', 'Queued', 'queued', needs_owner=False), queued_child], 'running': [r1, r2], 'review': [], 'deploy': [], 'live': live, 'parked': parked, 'dropped': dropped}
    return {'updated_at': NOW - 3, 'lanes': lanes, 'slots': {'capacity': 2, 'used': 2, 'occupants': [{'chain': None, 'quests': [{'id': c['id'], 'title': c['title']}]} for c in (r1, r2)]},
            'drain': {'active': False, 'unmerged': 0, 'threshold': 3, 'reason': None}, 'sky': {}}


DRIVER = r'''
const { chromium } = require('playwright');
const fs = require('fs');
const [pagePath, dataPath, shots] = process.argv.slice(2);
const DATA = JSON.parse(fs.readFileSync(dataPath, 'utf8'));
const OFF = DATA.now * 1000 - Date.now();   // the page clock follows the test's clock (pinned, or shifted by the nightly clock-shift)
async function open(browser, size) {
  const page = await (await browser.newContext({viewport: size})).newPage(), st = {errors: [], posts: [], dialogs: 0, reads: 0, answer: {pending: true}};
  page.on('pageerror', e => st.errors.push(e.message)); page.on('dialog', d => { st.dialogs++; d.dismiss(); });
  await page.route('**/*', route => {
    const req = route.request(), path = new URL(req.url()).pathname, json = o => route.fulfill({contentType: 'application/json', body: JSON.stringify(o)});
    if (path === '/talk') return route.fulfill({contentType: 'text/html', body: '<title>Talk</title>'});
    if (path === '/quests') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(pagePath, 'utf8')});
    if (path === '/api/quest-board') return json(DATA.board);
    if (path === '/api/quest-request') { st.posts.push(JSON.parse(req.postData())); return json({ok: true, id: 'r1'}); }
    if (path.startsWith('/api/quest-request/')) { st.reads++; return json(st.answer); }
    if (path.startsWith('/api/quest/')) { const id = path.split('/').pop(), c = Object.values(DATA.board.lanes).flat().find(x => x.id === id) || {};
      const more = {}; for (const k of ['waiting_for', 'cancellation']) if (k in c) more[k] = c[k];
      return json(Object.assign({id, contract: {}, rounds: [], options: c.options || [], cancel_children: c.cancel_children || []}, more)); }
    if (path === '/api/me') return json({user: 'owner', can_write: true});
    if (path.startsWith('/api/')) return json({});
    return route.fulfill({status: 404, body: ''});
  });
  await page.clock.install({time: Date.now() + OFF});
  await page.goto('http://quest.test/quests'); await page.waitForSelector('#board .card[data-id]');
  return {page, st};
}
const until = async (read, ok) => { const end = Date.now() + 9000; for (;;) { const v = await read(); if (ok(v) || Date.now() > end) return v; await new Promise(r => setTimeout(r, 100)); } };
const pop = page => page.evaluate(() => { const p = document.getElementById('pop'), a = p.querySelector('.cact');
  return {hidden: p.hidden, underStatus: !!p.querySelector('.st + .cact'), main: [...p.querySelectorAll('.cact .opt .btn.main')].map(b => b.textContent),
    opts: [...p.querySelectorAll('.cact .opt')].map(o => o.querySelector('.btn').textContent + ' | ' + o.querySelector('p').textContent),
    apart: [...p.querySelectorAll('.cact .cx .btn, .cact .cx .lnk')].map(b => b.textContent), ask: a && a.querySelector('.ask') ? a.querySelector('.ask').textContent : '',
    said: a && a.querySelector('.said') ? a.querySelector('.said').textContent : '', old: [...p.querySelectorAll('.acts .btn')].map(b => b.textContent),
    st: (p.querySelector('.st') || {}).textContent}; });
const openCard = async (page, id) => { await page.evaluate(i => window.__tower.openPop(i), id); await until(() => pop(page), v => !v.hidden && v.underStatus); };
const shut = async page => { await page.evaluate(() => window.__tower.closePop(true)); };
const markCancelled = (id, at) => {
  const {parked, dropped} = DATA.board.lanes, i = parked.findIndex(c => c.id === id), card = parked.splice(i, 1)[0];
  dropped.push({...card, state: 'cancelled', needs_owner: false, waiting_for: null,
    cancellation: {by: 'owner', reason: 'not needed', at, undo_until: at + 600, parent: null}, options: [{code: 'undo_cancel'}]});
  return () => { dropped.pop(); parked.splice(i, 0, card); };
};
(async () => {
  const out = {}, browser = await chromium.launch();
  const {page, st} = await open(browser, {width: 1280, height: 800});
  await page.locator('.lane.build [data-more="p"]').click();
  out.waiting = await page.evaluate(() => [...document.querySelectorAll('.lane.build > .cap.sub, .lane.build > .card.held')].map(e => e.classList.contains('cap') ? '# ' + e.textContent : (e.dataset.id || e.dataset.wid) + ' ' + e.querySelector('.m').textContent));
  if (shots) { await shut(page); await page.screenshot({path: shots + '/board-1280.png'}); }
  await page.locator('.lane.build [data-wid="k2aaaaaa"]').click();
  out.liveChild = (await until(() => pop(page), v => !v.hidden && v.underStatus)).main;
  await shut(page); await openCard(page, 'l2aaaaaa'); out.oldLive = await pop(page);
  await shut(page);
  await openCard(page, 'p1aaaaaa'); out.p1 = await pop(page);
  if (shots) { await new Promise(r => setTimeout(r, 800)); await page.screenshot({path: shots + '/card-1280.png'}); }
  await page.locator('#pop .cact .btn.main').click(); out.sent = [st.posts.slice(-1)[0], (await pop(page)).said];
  st.answer = {ok: true, msg: 'Resumed at scope'}; out.answer = (await until(() => pop(page), v => v.said.includes('Resumed'))).said;
  await shut(page); await openCard(page, 'p2aaaaaa');
  const sentAt = await page.evaluate(() => Date.now() / 1000);
  await page.locator('#pop [data-act="cancel"]').click(); out.ask = await pop(page);
  st.answer = {pending: true}; await page.locator('#pop .cact .why').fill('not needed');
  await page.locator('#pop [data-act="cancelgo"]').click();
  const appliedAt = sentAt + 60;
  await page.clock.setSystemTime(appliedAt * 1000);
  const restore = markCancelled('p2aaaaaa', appliedAt);
  st.answer = {ok: true, msg: 'Cancelled', at: Math.floor(appliedAt), undo_s: 600};
  out.cancel = [st.posts.slice(-1)[0], (await until(() => pop(page), v => v.said.includes('Cancelled') && v.apart.includes('Undo'))).apart];
  await page.clock.setSystemTime((appliedAt + 541) * 1000);
  await shut(page); await openCard(page, 'p2aaaaaa'); out.lateUndo = (await pop(page)).apart;
  st.answer = {ok: true, msg: 'Restored'}; await page.locator('#pop [data-act="undo"]').click();
  restore(); out.undo = [st.posts.slice(-1)[0], (await until(() => pop(page), v => v.said.includes('Restored') && v.apart.includes('Cancel this card'))).apart];

  // Speed up only the request's polling waits so this test can cross the previous 50-read cutoff.
  await page.evaluate(() => { const later = window.setTimeout; window.setTimeout = (fn, ms, ...args) => later(fn, ms === 3000 || ms === 10000 ? 20 : ms, ...args); });
  st.answer = {pending: true}; st.reads = 0;
  const sentAgain = await page.evaluate(() => Date.now() / 1000);
  await page.locator('#pop [data-act="cancel"]').click(); await page.locator('#pop [data-act="cancelgo"]').click();
  await until(() => st.reads, n => n > 50);
  out.stillPending = (await pop(page)).said;
  const lateAppliedAt = sentAgain + 180;
  await page.clock.setSystemTime(lateAppliedAt * 1000);
  const restoreLate = markCancelled('p2aaaaaa', lateAppliedAt);
  st.answer = {ok: true, msg: 'Cancelled after 3 minutes', at: Math.floor(lateAppliedAt), undo_s: 600};
  const late = await until(() => pop(page), v => v.said.includes('after 3 minutes') && v.apart.includes('Undo'));
  out.lateCancel = [late.said, late.apart]; restoreLate();

  await shut(page); await openCard(page, 'k1aaaaaa');
  out.queuedChild = await page.locator('#pop .cact .cx').textContent(); out.childActions = await pop(page);
  await shut(page); await openCard(page, 'm1aaaaaa'); await page.locator('#pop [data-act="cancel"]').click(); out.mom = await pop(page);
  st.answer = {pending: true}; await page.locator('#pop [data-act="cancelgo"][data-kids="detach"]').click(); out.momPost = st.posts.slice(-1)[0];
  await shut(page); await openCard(page, 'r1aaaaaa'); out.r1 = await pop(page);
  await page.locator('#pop .cact .opt .btn', {hasText: 'Send back'}).click(); out.sendBack = await pop(page);
  await shut(page); await openCard(page, 'r2aaaaaa'); await new Promise(r => setTimeout(r, 300)); out.r2 = await pop(page);
  await shut(page); await openCard(page, 'd1aaaaaa'); out.d1 = await pop(page);
  // the Undo goes away at the deadline on its own, with the card still open
  DATA.board.lanes.dropped[1].cancellation.undo_until = await page.evaluate(() => Date.now() / 1000 + 2);
  await shut(page); await openCard(page, 'd2aaaaaa'); out.d2 = [(await pop(page)).apart, (await until(() => pop(page), v => !v.apart.includes('Undo'))).apart];
  out.errors = st.errors; out.dialogs = st.dialogs;
  const phone = await open(browser, {width: 390, height: 844});
  out.phone = await phone.page.evaluate(() => [document.documentElement.scrollWidth - innerWidth, !!document.querySelector('.lane.build > .card.held.warm')]);
  if (shots) await phone.page.screenshot({path: shots + '/board-390.png'});
  await openCard(phone.page, 'p1aaaaaa'); out.phonePop = await phone.page.evaluate(() => [...document.querySelectorAll('#pop .cact .btn')].map(b => Math.round(b.getBoundingClientRect().right) <= innerWidth));
  if (shots) { await new Promise(r => setTimeout(r, 800)); await phone.page.screenshot({path: shots + '/card-390.png'}); }
  phone.st.answer = {ok: true, msg: 'Open Talk to edit the contract'}; await phone.page.locator('#pop .cact .opt .btn', {hasText: 'Edit the contract'}).click();
  await phone.page.waitForURL('**/talk', {timeout: 9000}).catch(() => {}); out.talk = [new URL(phone.page.url()).pathname, phone.st.posts.slice(-1)[0]];
  out.errors = out.errors.concat(phone.st.errors);
  await browser.close(); console.log(JSON.stringify(out));
})().catch(error => { console.log(JSON.stringify({fail: String(error.stack || error.message || error)})); process.exit(0); });
'''


def run_driver(page=PAGE, shots=''):
    temp = tempfile.mkdtemp(prefix='quest-actions-')
    try:
        paths = [os.path.join(temp, n) for n in ('driver.js', 'data.json')]
        for path, text in zip(paths, (DRIVER, json.dumps({'board': board(), 'now': time.time()}))):
            with open(path, 'w') as f:
                f.write(text)
        env = dict(os.environ, NODE_PATH=os.environ.get('NODE_PATH', f'{TOOLS}/node_modules'),
                   PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH', f'{TOOLS}/ms-playwright'))
        stdout, stderr = _util.browser_output(_util.browser_popen([NODE, paths[0], page, paths[1], shots], env=env))
    finally:
        shutil.rmtree(temp, True)
    try:
        return json.loads(stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {'fail': stderr or stdout}


@unittest.skipUnless(NODE, 'node is not installed')
class CardActionsInBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = run_driver(shots=os.environ.get('QUEST_SHOTS', ''))
        fail = cls.out.get('fail')
        if fail and any(mark in fail.lower() for mark in SKIP):
            raise unittest.SkipTest('browser cannot start here: ' + fail[:200])
        assert not fail, fail

    def test_no_script_errors_and_no_browser_dialogs(self):
        self.assertEqual(self.out['errors'], [])
        self.assertEqual(self.out['dialogs'], 0)

    def test_waiting_for_you_lists_every_card_waiting_for_the_owner(self):
        self.assertEqual(self.out['waiting'], [
            '# Parked · waiting for you', 'p1aaaaaa P1AA · dev · parked · tests failed', 'p2aaaaaa P2AA · dev · paused by you',
            'm1aaaaaa M1AA · dev · paused by you', 'p4aaaaaa P4AA · dev · paused · rejected by you', 'r1aaaaaa R1AA · dev · confirm before deploy',
            'l1aaaaaa L1AA · dev · confirm it looks right', 'l5aaaaaa L5AA · dev · confirm it is done', 'k2aaaaaa K2AA · dev · confirm it looks right',
            '# Parked · the system is retrying', 'p3aaaaaa P3AA · dev · parked · retry 1/3 · crashed'])
        self.assertEqual(self.out['liveChild'], ['Confirm'])

    def test_old_live_card_keeps_optional_confirm_without_waiting_status(self):
        self.assertEqual(self.out['oldLive']['main'], ['Confirm'])
        self.assertEqual(self.out['oldLive']['st'], 'Live · merged and deployed')

    def test_options_under_the_status_with_consequence_and_cost(self):
        p1 = self.out['p1']
        self.assertTrue(p1['underStatus'])
        self.assertEqual(p1['main'], ['Resume'])
        self.assertEqual(p1['opts'], ['Resume | Runs again from scope. Scope, tests and review run again. · Cost not known until it runs',
                                      'Edit the contract | Opens Talk to change what it should do. · No model cost · on the next tick'])
        self.assertEqual(p1['apart'], ['Cancel this card'])

    def test_choosing_an_option_sends_a_board_request_and_shows_the_answer(self):
        post, said = self.out['sent']
        self.assertEqual(post, {'quest': 'p1aaaaaa', 'action': 'choose', 'option': 'resume:flaky_check:scope'})
        self.assertIn('Sent', said)
        self.assertEqual(self.out['answer'], 'Scheduler: Resumed at scope')

    def test_cancel_asks_inside_the_card_then_offers_undo(self):
        self.assertIn('You can undo for 10 minutes', self.out['ask']['ask'])
        self.assertNotIn('child cards', self.out['ask']['ask'])
        post, apart = self.out['cancel']
        self.assertEqual(post, {'quest': 'p2aaaaaa', 'action': 'cancel', 'words': 'not needed'})
        self.assertEqual(apart, ['Undo'])
        self.assertEqual(self.out['lateUndo'], ['Undo'])
        post, apart = self.out['undo']
        self.assertEqual(post, {'quest': 'p2aaaaaa', 'action': 'undo_cancel'})
        self.assertEqual(apart, ['Cancel this card'])

    def test_cancel_shows_an_answer_that_takes_three_minutes(self):
        self.assertIn('waiting for the scheduler', self.out['stillPending'])
        self.assertEqual(self.out['lateCancel'], ['Scheduler: Cancelled after 3 minutes', ['Undo']])

    def test_an_open_motherships_queued_child_cannot_be_cancelled_individually(self):
        self.assertEqual(self.out['childActions']['apart'], [])
        self.assertIn('mothership', self.out['queuedChild'])

    def test_mothership_cancel_asks_about_its_children(self):
        self.assertIn('It has child cards. What happens to them?', self.out['mom']['ask'])
        self.assertIn('Detach them (they stay on the board)', self.out['mom']['ask'])
        self.assertEqual(self.out['momPost'], {'quest': 'm1aaaaaa', 'action': 'cancel', 'words': '', 'children': 'detach'})

    def test_deploy_confirmation_comes_from_the_options_and_send_back_asks_for_words(self):
        self.assertEqual(self.out['r1']['main'], ['Confirm'])
        self.assertNotIn('Confirm and deploy', self.out['r1']['old'])
        self.assertIn('Send', self.out['sendBack']['ask'])
        self.assertEqual(self.out['sendBack']['opts'], [])

    def test_answered_confirmation_offers_nothing_and_is_not_waiting(self):
        self.assertEqual((self.out['r2']['opts'], self.out['r2']['apart'], self.out['r2']['old']), ([], [], []))
        self.assertIn('Answer recorded', self.out['r2']['st'])

    def test_undo_follows_the_server_deadline(self):
        self.assertEqual(self.out['d1']['apart'], [])
        self.assertEqual(self.out['d2'], [['Undo'], []])

    def test_edit_the_contract_opens_talk_after_the_answer(self):
        self.assertEqual(self.out['talk'], ['/talk', {'quest': 'p1aaaaaa', 'action': 'choose', 'option': 'edit_contract'}])

    def test_phone_fits(self):
        self.assertEqual(self.out['phone'], [0, True])
        self.assertTrue(self.out['phonePop'] and all(self.out['phonePop']))


if __name__ == '__main__':
    unittest.main()
