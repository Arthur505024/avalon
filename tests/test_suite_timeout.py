"""A suite killed by a timeout (busy machine) is environment trouble: no round, one rerun when the pressure is down; the second one parks."""
import _util  # noqa: F401
import paths    # defaults for host paths are written only in paths.py
import json, os, shutil, tempfile, unittest
from unittest import mock

import quest_runner as qr
import test_quest_runner as tq

# a real log line: progress dots and Timeout on one line, then a stack, no FAIL or ERROR, exit code 1
LOG = ('.....s.........................................................Timeout (0:07:40)!\nThread 0x00007f (most recent call first):\n  File "/x/test_rule_sim.py", line 80 in test_scenarios_differ_and_measure\n')


class SuiteTimeout(tq.Base):
    def timed_out(self, rc=1, text=LOG):
        self.finish('t1', rc, text)
        with mock.patch.object(qr, '_psi_cpu', return_value=50.0):
            return self.step()

    def test_detector(self):
        self.assertTrue(qr.suite_timed_out(1, LOG))
        self.assertTrue(qr.suite_timed_out(124, 'nothing'))
        self.assertFalse(qr.suite_timed_out('timeout', 'nothing'))   # the scheduler's own 15-minute limit still counts as a failure
        self.assertFalse(qr.suite_timed_out(1, LOG + 'FAIL: test_a (x.Y)\n'))
        self.assertFalse(qr.suite_timed_out(1, 'ERROR: test_a (x.Y)\n' + LOG))
        self.assertFalse(qr.suite_timed_out(1, 'FAILED (failures=1)\n'))

    def test_timeout_does_not_count_a_round_and_reruns_once_when_calm(self):
        self.built()
        a = self.timed_out()
        st = qr.load('t1')
        self.assertEqual((a['action'], a['cause'], st['step'], st['round']), ('wait', 'test_timeout', 'test', 1))
        self.assertIn('tests timed out (host busy)', a['reason'])
        n = len(self.launches)
        with mock.patch.object(qr, '_psi_cpu', return_value=50.0):          # pressure still high, less than 10 minutes passed: keep waiting
            b = self.step(now=tq.NOW + 60)
        self.assertEqual((b['action'], b['cause']), ('wait', 'test_timeout'))
        self.assertIsNotNone(qr.load('t1').get('cpu_wait'))                 # the board says "waiting for a test slot", not "tests running"
        self.assertEqual(len(self.launches), n)
        with mock.patch.object(qr, '_psi_cpu', return_value=1.0):           # the pressure is down: run again in the same tick
            c = self.step(now=tq.NOW + 120)
        self.assertEqual(c['action'], 'advance')
        self.assertTrue(c['reason'].startswith('tests timed out (host busy)'))
        self.assertNotIn('cause', c)                                         # carries no new cause and does not overwrite test_timeout
        self.assertEqual(len(self.launches), n + 1)
        self.assertEqual(qr.load('t1')['round'], 1)

    def test_rerun_after_ten_minutes_even_if_busy(self):
        self.built()
        self.timed_out()
        n = len(self.launches)
        with mock.patch.object(qr, '_psi_cpu', return_value=90.0):
            self.step(now=tq.NOW + 601)
            self.step(now=tq.NOW + 601)
        self.assertEqual(len(self.launches), n + 1)

    def test_park_is_final_for_rescue_and_outcome_fits_schema(self):
        import json, os, rescue
        self.built()
        self.timed_out()
        with mock.patch.object(qr, '_psi_cpu', return_value=1.0):
            self.step(now=tq.NOW + 120)
            self.step(now=tq.NOW + 120)
        self.timed_out(124, '')
        st = json.load(open(qr._path('t1', ('parked',))))
        self.assertEqual(rescue.classify(st)[0], 'other')       # not rescued automatically as a flaky check: no third run
        self.assertNotIn('timed out', rescue.last_park(st)[1]['detail'])
        here = os.path.dirname(os.path.abspath(qr.__file__))
        enum = json.load(open(os.path.join(here, 'schemas', 'step-outcome.jsonschema')))['properties']['cause']['enum']
        path = os.path.join(qr.state_dir(), qr.STEP_OUTCOMES)
        rows = [json.loads(l) for l in open(path)] if os.path.exists(path) else []
        self.assertTrue(all(r['cause'] in enum for r in rows), [r['cause'] for r in rows])
        self.assertIn('timeout', [r['cause'] for r in rows])

    def test_second_timeout_parks_with_test_timeout(self):
        self.built()
        self.timed_out()
        with mock.patch.object(qr, '_psi_cpu', return_value=1.0):
            self.step(now=tq.NOW + 120)
            self.step(now=tq.NOW + 120)
        a = self.timed_out(124, '')
        self.assertEqual((a['action'], a['cause']), ('park', 'test_timeout'))
        import quest_board
        self.assertEqual(quest_board._reason_short(a['reason']), 'tests timed out (host busy) twice on the same base')

    def board(self, *actions):
        import json, os, quest_board, scheduler
        cfg = scheduler.load_config(_util.fixture_config('scheduler.json'))
        cards = [tq.task()]
        snap = {'now': tq.NOW, 'running': [], 'data_at': tq.NOW, 'taipei_hm': '11:00', 'quota_ok': {'claude': True},
                'unmerged_count': 0, 'psi_cpu': 1, 'psi_mem': 1, 'quests': scheduler._quests(cards)}
        root = os.path.dirname(qr.state_dir())
        quest_board.publish(root, {'t1': cards[0]}, snap, cfg, list(actions), scheduler._board_queue)
        board = json.load(open(os.path.join(root, 'quest-board.json')))
        cause = json.load(open(os.path.join(root, 'quest-board-causes.json')))['cards']['t1']['category']
        return next(c for c in board['lanes']['running'] if c['id'] == 't1'), cause

    def test_board_says_timed_out_from_the_first_timeout_tick_until_the_rerun_starts(self):
        self.built()
        a = self.timed_out()                                         # the round of the first timeout: not "tests running"
        card, cause = self.board(a)
        self.assertEqual((card['step'], card['reason_short'], card['reason']),
                         ('test', 'tests timed out (host busy)', 'waiting for the host to be quiet'))
        self.assertEqual((card['run']['waiting'], cause), ('host', 'test_timeout'))
        with mock.patch.object(qr, '_psi_cpu', return_value=50.0):   # next round, still waiting: a timeout, not "waiting for a test slot"
            b = self.step(now=tq.NOW + 60)
        card, cause = self.board(b, {'id': 't1', 'action': 'wait', 'cause': 'other', 'reason': 'later'})
        self.assertEqual((card['reason_short'], card['reason'], card['run']['waiting'], cause),
                         ('tests timed out (host busy)', 'waiting for the host to be quiet', 'host', 'test_timeout'))
        with mock.patch.object(qr, '_psi_cpu', return_value=1.0), mock.patch.object(qr, 'cpu_take', return_value=None):
            c = self.step(now=tq.NOW + 120)                          # quiet machine, test slots full: the cause is still test_timeout
        self.assertEqual((c['action'], c['cause']), ('wait', 'test_timeout'))
        card, cause = self.board(c)
        self.assertEqual((card['reason_short'], card['reason'], card['run']['waiting'], cause),
                         ('tests timed out (host busy)', 'waiting for the host to be quiet', 'host', 'test_timeout'))
        n = len(self.launches)
        with mock.patch.object(qr, '_psi_cpu', return_value=1.0):
            d = self.step(now=tq.NOW + 180)                          # the rerun starts: back to ordinary testing
        self.assertEqual((d['action'], len(self.launches)), ('advance', n + 1))
        card, cause = self.board(d)
        self.assertNotIn('reason_short', card)
        self.assertIsNone(card['run'].get('waiting'))
        self.assertEqual(cause, 'test_timeout')

    def test_page_shows_the_board_words_while_waiting_on_the_host(self):
        import json, os, quest_board
        root = os.path.dirname(os.path.dirname(os.path.abspath(qr.__file__)))
        page = open(os.path.join(root, 'hub-web', 'quest.html'), encoding='utf-8').read()
        table = json.load(open(os.path.join(root, 'hub-web', 'i18n', 'quest', 'strings.en.json'), encoding='utf-8'))
        self.assertEqual((table['tt.short'], table['tt.detail']), (qr.TT_TEXT, quest_board.TT_DETAIL))  # the page and the board use the same words
        self.assertEqual(table['tt.box'], 'The full test suite timed out because the host was busy. It re-runs once, as it is, when the host is quiet; this does not count as a round.')
        self.assertIn("TT = {short: tr('tt.short'), detail: tr('tt.detail'), box: tr('tt.box')}", page)
        for spot in ("g.hold === 'host' ? ' · ' + TT.short", "g.hold === 'host' ? cap1(TT.short) + ' · ' + TT.detail",
                     "g.hold === 'host' ? TT.box", "g.hold === 'host' ? cap1(TT.short)"):
            self.assertIn(spot, page)                                        # every text checks for a busy machine before "waiting for a test slot"

    def test_state_left_by_the_old_code_still_reads_timed_out_until_the_rerun(self):
        """main ran the first timeout and the calm tick (tt_wait taken, cause other written for a full slot); then this
        code takes over with the slot still full: the card still says timed out and the cause stays test_timeout."""
        import json, os
        self.built()
        self.timed_out()
        st = qr.load('t1')
        st['cpu_wait'] = st.pop('tt_wait')                           # an older version removed tt_wait when the pressure fell and left cpu_wait
        qr.save(st)
        root = os.path.dirname(qr.state_dir())
        with open(os.path.join(root, 'quest-board-causes.json'), 'w') as f:    # `other`, recorded by the older version (newer than the timeout)
            json.dump({'cards': {'t1': {'category': 'other', 'summary': 'waiting for a CPU slot', 'ts': tq.NOW + 120}}}, f)
        with mock.patch.object(qr, '_psi_cpu', return_value=1.0), mock.patch.object(qr, 'cpu_take', return_value=None):
            a = self.step(now=tq.NOW + 180)
        self.assertEqual((a['action'], a['cause']), ('wait', 'test_timeout'))
        card, cause = self.board(a)
        self.assertEqual((card['reason_short'], card['reason'], card['run']['waiting'], cause),
                         ('tests timed out (host busy)', 'waiting for the host to be quiet', 'host', 'test_timeout'))
        n = len(self.launches)
        with mock.patch.object(qr, '_psi_cpu', return_value=1.0):
            b = self.step(now=tq.NOW + 240)                          # it has a slot: the rerun starts, back to ordinary testing
        self.assertEqual((b['action'], len(self.launches)), ('advance', n + 1))
        self.assertTrue(b['reason'].startswith('tests timed out (host busy)'))
        card, _ = self.board(b)
        self.assertNotIn('reason_short', card)

    def test_a_later_round_waiting_for_the_slot_is_not_read_as_timed_out(self):
        st = {'step': 'test', 'round': 2, 'pid': None, 'cpu_wait': tq.NOW, 'tt_done': True,
              'history': [{'event': 'test-timeout', 'round': 1}, {'event': 'retry', 'round': 1}]}
        self.assertFalse(qr.tt_pending(st))
        st['history'] = [{'event': 'test-timeout', 'round': 2}]
        self.assertTrue(qr.tt_pending(st))
        self.assertFalse(qr.tt_pending(dict(st, pid=_util.NO_PID + 123)))           # the rerun has started

    def test_real_failure_still_counts(self):
        self.built()
        a = self.timed_out(1, 'FAIL: test_a (x.Y)\nFAILED (failures=1)\n')
        self.assertEqual((a['action'], qr.load('t1')['round']), ('retry', 2))
        self.assertEqual(a['cause'], 'test_fail')


NODE = next((p for p in (os.path.join(os.path.expanduser(paths.DEFAULTS['OWNER_HOME']), '.local/node/bin/node'),) if os.path.exists(p)), None) or shutil.which('node')
TOOLS = os.path.join(paths.DEFAULTS['ROOT'], 'tools', 'browser')
SKIP = ('sandbox', 'operation not permitted', 'eperm', 'eacces', 'namespace', 'permission denied', "executable doesn't exist",
        'cannot find module', 'requires node.js')
DRIVER = r"""
const { chromium } = require('playwright');
const fs = require('fs');
const [pagePath, dataPath] = process.argv.slice(2);
const DATA = JSON.parse(fs.readFileSync(dataPath, 'utf8'));
(async () => {
  const browser = await chromium.launch(), out = {errors: []};
  for (const [name, board] of Object.entries(DATA.boards)) {
    const page = await (await browser.newContext({viewport: {width: 1280, height: 900}})).newPage();
    page.on('pageerror', e => out.errors.push(e.message));
    await page.route('**/*', route => {
      const path = new URL(route.request().url()).pathname, json = o => route.fulfill({contentType: 'application/json', body: JSON.stringify(o)});
      if (path === '/quests') return route.fulfill({contentType: 'text/html', body: fs.readFileSync(pagePath, 'utf8')});
      if (path === '/api/quest-board') return json(board);
      if (path.startsWith('/api/quest/')) return json(DATA.detail);
      if (path === '/api/me') return json({user: 'owner', can_write: true});
      return route.fulfill({status: 404, body: ''});
    });
    await page.goto('http://quest.test/quests#task-' + DATA.open);
    await page.waitForSelector('#board .card[data-id]');
    await page.waitForFunction(() => !document.getElementById('pop').hidden && document.querySelector('#pop .st'), null, {timeout: 8000}).catch(() => {});
    out[name] = await page.evaluate(id => ({face: [...document.querySelectorAll('.lane.build .card[data-id="' + id + '"]')].map(el => el.textContent).join(' | '),
      st: (document.querySelector('#pop .st') || {}).textContent || null, box: (document.querySelector('#pop .box p') || {}).textContent || null}), DATA.open);
  }
  await browser.close();
  console.log(JSON.stringify(out));
})().catch(error => { console.log(JSON.stringify({fail: String(error.stack || error.message || error)})); process.exit(0); });
"""


def _card(id, title, state, step, chain, **run):
    return {'id': id, 'title': title, 'priority': 'P1', 'grade': 'dev', 'state': state, 'step': step, 'chain': chain, 'after': [],
            'excl': [], 'needs_owner': False, 'failed': False, 'sealed': False, 'run': dict({'round': 1, 'started': tq.NOW - 900}, **run)}


@unittest.skipUnless(NODE and os.path.isdir(TOOLS), 'node or playwright is not installed')
class PageInBrowser(unittest.TestCase):
    """The page itself, rendered: the timed-out card says so on its face and in its detail, also when it is the second
    card of a chain whose first card is still deploying (12-10: that card read 'number 2' and 'Queued · runs in the same slot after')."""

    def test_timed_out_card_reads_timed_out_alone_and_behind_a_deploying_card(self):
        tt = {'waiting': 'host', 'wait_since': tq.NOW - 60, 'ahead': None}
        alone = _card('s2aaaaaa', 'Timed out', 'running', 'test', None, **tt)
        head = _card('r1aaaaaa', 'Deploying first', 'running', 'deploy', 's')
        second = dict(alone, chain='s', after=['r1aaaaaa'])
        def board(running, occupants):
            return {'updated_at': tq.NOW, 'lanes': {'queued': [], 'running': running, 'review': [], 'deploy': [], 'live': [], 'parked': []},
                    'slots': {'capacity': 2, 'used': len(occupants), 'occupants': occupants},
                    'drain': {'active': False, 'unmerged': 0, 'threshold': 3, 'reason': None}, 'sky': {}}
        boards = {'alone': board([alone], [{'chain': None, 'quests': [{'id': 's2aaaaaa', 'title': 'Timed out'}]}]),
                  'chain': board([head, second], [{'chain': 's', 'quests': [{'id': 'r1aaaaaa', 'title': 'Deploying first'},
                                                                              {'id': 's2aaaaaa', 'title': 'Timed out'}]}])}
        detail = {'id': 's2aaaaaa', 'title': 'Timed out', 'priority': 'P1', 'grade': 'dev', 'source': 'arthur', 'added': tq.NOW - 9000,
                  'status': 'running', 'chain': None, 'after': [], 'excl': [], 'contract': {}, 'run': None, 'rounds': [], 'review': None,
                  'parked_reason': None, 'summary': None, 'ledger': None}
        temp = tempfile.mkdtemp(prefix='suite-timeout-page-')
        self.addCleanup(shutil.rmtree, temp, True)
        paths = [os.path.join(temp, n) for n in ('driver.js', 'data.json')]
        for path, text in zip(paths, (DRIVER, json.dumps({'boards': boards, 'detail': detail, 'open': 's2aaaaaa'}))):
            with open(path, 'w') as f:
                f.write(text)
        page = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(qr.__file__))), 'hub-web', 'quest.html')
        env = dict(os.environ, NODE_PATH=os.environ.get('NODE_PATH', f'{TOOLS}/node_modules'),
                   PLAYWRIGHT_BROWSERS_PATH=os.environ.get('PLAYWRIGHT_BROWSERS_PATH', f'{TOOLS}/ms-playwright'))
        stdout, stderr = _util.browser_output(_util.browser_popen([NODE, paths[0], page, paths[1]], env=env))
        try:
            out = json.loads(stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            out = {'fail': stderr or stdout}
        if out.get('fail') and any(m in out['fail'].lower() for m in SKIP):
            self.skipTest('browser cannot start here: ' + out['fail'][:200])
        self.assertNotIn('fail', out, out.get('fail'))
        self.assertEqual(out['errors'], [])
        for name in ('alone', 'chain'):
            self.assertIn('tests timed out (host busy)', out[name]['face'], (name, out[name]))
            self.assertTrue((out[name]['st'] or '').startswith('Tests timed out (host busy) · waiting for the host to be quiet'), (name, out[name]))
            self.assertIn('timed out because the host was busy', out[name]['box'] or '', (name, out[name]))
            self.assertNotIn('test slot', out[name]['face'] + out[name]['st'], name)
        self.assertNotIn('Queued', out['chain']['st'])


if __name__ == '__main__':
    unittest.main()
