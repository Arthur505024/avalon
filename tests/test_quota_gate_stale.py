"""A 5-hour reading that is hours old must not make the start gate refuse every card while the board says "slots full". Gate and timer share one
setting for freshness: read again, then try the next vendor, tell the owner after 15 minutes; the board copies the reason."""
import _util  # noqa: F401
import json, os, shutil, tempfile, unittest
from pathlib import Path
from unittest import mock

import decide
import activity
import quest_board
import quest_runner
import scheduler
from rules import evaluate, start

CFG = _util.fixture_config(load=True)
NOW = 1_800_000_000
WEEK_RESET = NOW + 5 * 86400


def vendor(name, five_used, five_at, week_used=78, week_at=NOW - 15 * 60):
    return {'agent': name, 'ready': True, 'quota': {'visible': True, 'checked_at': max(five_at, week_at), 'windows': [
        {'name': '5h', 'used_pct': five_used, 'resets_at': NOW + 2 * 3600, 'checked_at': five_at},
        {'name': 'week', 'used_pct': week_used, 'resets_at': WEEK_RESET, 'checked_at': week_at}]}}


def roster(*agents):
    return {'checked_at': NOW - 60, 'agents': list(agents)}


STALE = roster(vendor('claude', 30, NOW - 3 * 3600))          # 5-hour reading 3 hours old, weekly one 15 minutes old (the timer saw only the newest)


class QuotaGateStale(unittest.TestCase):
    def setUp(self):
        os.makedirs(scheduler._state(''), exist_ok=True)
        for f in ('quota-stale.json', 'quota-refresh.json'):
            p = scheduler._state(f)
            os.path.exists(p) and os.remove(p)
        scheduler.FALLBACK.clear()
        self.task = {'id': 'q1210', 'grade': 'dev', 'priority': 'P1'}
        for p in (mock.patch.object(quest_runner, '_crew', return_value=('claude', 'opus')),
                  mock.patch.object(quest_runner, '_ranked', side_effect=lambda v, cfg: [(0, f'{v}-top')]),
                  mock.patch.object(quest_runner, '_can_work', return_value=True)):
            p.start()
            self.addCleanup(p.stop)

    def test_timer_and_gate_share_one_setting(self):
        """The timer (dispatch who --due) must call the 5-hour reading due before the gate calls it too old, even when the weekly one is new."""
        q = STALE['agents'][0]['quota']
        limit, oldest = decide.due_s('claude', q, cfg=CFG)
        self.assertEqual(limit, decide.fresh_s('claude', '5h', CFG) - decide.READ_LEAD_S)
        self.assertEqual(oldest, NOW - 3 * 3600)                 # look at the oldest window, not at the newest time of the roster or the vendor
        self.assertGreater(NOW - oldest, limit)
        cfg = dict(CFG, gate=dict(CFG['gate'], fresh_s={'claude': {'5h': 7200, 'week': 7200}}))
        self.assertEqual(decide.fresh_s('claude', '5h', cfg), 7200)     # one change moves both
        self.assertEqual(decide.due_s('claude', q, cfg=cfg)[0], 7200 - decide.READ_LEAD_S)
        self.assertIn('older than 120 min', decide.gate('claude', '5h', 'dev', now=NOW + 3 * 3600, cfg=cfg, roster=STALE)['reason'])

    def test_1210_refresh_then_start(self):
        calls = []

        def refresh(v, now):
            calls.append(v)
            return roster(vendor('claude', 4, NOW - 5))           # the result of a new reading by hand: only 4% of the 5 hours used
        self.assertIsNone(scheduler.quota_gate(self.task, CFG, NOW, roster=STALE, refresh=refresh))
        self.assertEqual(calls, ['claude'])
        self.assertEqual(quest_runner.GATED.pop('q1210'), 'claude')
        self.assertNotIn('q1210', scheduler.FALLBACK)

    def test_1210_still_unreadable_falls_back_to_next_vendor(self):
        r = roster(vendor('claude', 30, NOW - 3 * 3600), vendor('codex', 10, NOW - 60, week_used=20, week_at=NOW - 60))
        self.assertIsNone(scheduler.quota_gate(self.task, CFG, NOW, roster=r, refresh=lambda v, now: None))
        alt, model, why = scheduler.FALLBACK.pop('q1210')
        self.assertEqual((alt, model), ('codex', 'codex-top'))
        self.assertIn('claude 5h quota reading is older than', why)
        self.assertEqual(quest_runner.GATED.pop('q1210'), 'codex')

    def test_no_fallback_refuses_with_the_reading_and_notes_owner_once(self):
        why = scheduler.quota_gate(self.task, CFG, NOW, roster=STALE, refresh=lambda v, now: None)
        self.assertIn('claude 5h quota reading is older than', why)
        sent, down = [], [True]
        deliver = lambda text: (sent.append(text), (False, 'no webhook') if down[0] else (True, 'sent'))[1]
        self.assertEqual(scheduler.stale_watch(NOW + 600, deliver), [])   # less than 15 minutes so far
        scheduler.quota_gate(self.task, CFG, NOW + 600, roster=STALE, refresh=lambda v, now: None)
        notes = scheduler.stale_watch(NOW + 16 * 60, deliver)              # the push message failed: record it and try again after 5 minutes
        self.assertIn('not delivered: no webhook', notes[0]['reason'])
        self.assertEqual(scheduler.stale_watch(NOW + 18 * 60, deliver), [])
        down[0] = False
        notes = scheduler.stale_watch(NOW + 22 * 60, deliver)
        self.assertEqual([(a['action'], a['step']) for a in notes], [('owner_note', 'quota-stale')])
        self.assertIn('sent to the owner', notes[0]['reason'])
        self.assertEqual(len(sent), 2)
        self.assertIn('claude 5h', sent[-1])                               # the owner's message names the vendor and the window
        self.assertEqual(scheduler.stale_watch(NOW + 30 * 60, deliver), [])  # once per period after it was delivered
        self.assertEqual(len(sent), 2)
        scheduler.quota_gate(self.task, CFG, NOW + 31 * 60, roster=roster(vendor('claude', 4, NOW + 31 * 60, week_at=NOW + 31 * 60)))
        with open(scheduler._state('quota-stale.json')) as f:
            self.assertEqual(json.load(f), {})    # cleared when the reading works

    def test_owner_note_goes_through_the_push_channel(self):
        with mock.patch('subprocess.run', return_value=mock.Mock(returncode=0, stdout='sent', stderr='')) as run:
            self.assertEqual(scheduler.notify_owner('claude 5h stale'), (True, 'sent'))
        cmd, kw = run.call_args
        self.assertTrue(cmd[0][0].endswith('skills/notify/notify'))
        self.assertEqual(cmd[0][1:2], ['send'])
        self.assertEqual(kw['input'], 'claude 5h stale')

    def test_refresh_is_rate_limited(self):
        with mock.patch.dict(os.environ, {'AVALON_TESTS_RUNNING': ''}), mock.patch('subprocess.run') as run:
            scheduler.refresh_quota('claude', NOW)
            scheduler.refresh_quota('claude', NOW + 299)
            self.assertEqual(run.call_count, 1)
            scheduler.refresh_quota('claude', NOW + 301)
            self.assertEqual(run.call_count, 2)

    def test_board_names_the_quota_reading_not_the_slots(self):
        cards = [dict(self.task, title='confirm', status='todo', contract={'done_when': 'x', 'allowed_paths': ['a.py'], 'verify': ['t']})]
        tasks = {c['id']: c for c in cards}
        snap = {'now': NOW, 'data_at': NOW - 60, 'taipei_hm': '07:10', 'quota_ok': {'claude': True}, 'unmerged_count': 0,
                'psi_cpu': 1, 'psi_mem': 1, 'quests': scheduler._quests(cards), 'running': [{'id': 'f21c3f6e', 'chain': None}]}
        held = {'q1210': scheduler.quota_gate(self.task, CFG, NOW, roster=STALE, refresh=lambda v, now: None)}
        verdicts = dict(scheduler.queue_reasons(snap, CFG, tasks, held))
        # The board's own view also counts cards in confirm or deploy (it may say 3/2); with verdicts it copies the scheduler's reason.
        board_snap = dict(snap, verdicts=verdicts, running=[{'id': i, 'chain': None} for i in ('f21c3f6e', 'a', 'b')])
        with tempfile.TemporaryDirectory() as d:
            quest_board.publish(d, tasks, board_snap, CFG, [], scheduler._board_queue)
            board = json.loads((Path(d) / 'quest-board.json').read_text())
        reason = next(c['reason'] for c in board['lanes']['queued'] if c['id'] == 'q1210')
        self.assertIn('quota reading is older than', reason)
        self.assertNotIn('slots full', reason)


class FirstReading(unittest.TestCase):
    """A vendor whose quota was never read: one card at a time until the first reading. scheduler.quota_gate and rules/start.py must agree."""
    NONE = 'has a subscription quota but none is readable'
    ONE = 'one card at a time until the first quota reading'

    def setUp(self):
        self.state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state, True)
        env = {'AVALON_STATE': self.state, 'AVALON_EDITION': 'public'}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(quest_runner, '_crew', return_value=('claude', 'opus')),
                  mock.patch.object(quest_runner, '_ranked', side_effect=lambda v, cfg: [(0, f'{v}-top')]),
                  mock.patch.object(quest_runner, '_can_work', return_value=True),
                  mock.patch.object(scheduler, 'BACKLOG', os.path.join(self.state, 'tasks.json'))):
            p.start()
            self.addCleanup(p.stop)
        for d in (scheduler.FALLBACK, quest_runner.GATED):
            d.clear()
            self.addCleanup(d.clear)

    def new(self, name='claude', **kw):
        return {'agent': name, 'ready': True, 'quota': None, **kw}

    def gate(self, *agents, running=(), idle=(), dispatched=(), backlog=()):
        """running / idle have state files, dispatched a dispatch record, backlog only a status. The snapshot has the same sources as a tick."""
        runs = [{'id': q, 'step': 'build'} for q in running] + [{'id': q, 'step': step, **kw} for q, step, kw in idle]
        for st in runs:
            quest_runner.save(st)
        Path(scheduler.BACKLOG).write_text(json.dumps({'tasks': [{'id': q, 'status': 'running'} for q in backlog]
                                                       + [{'id': q, 'status': 'todo'} for q in ('q1', *dispatched)]}))
        folder = Path(self.state, 'dispatch-active')
        folder.mkdir(exist_ok=True)
        for q in dispatched:
            (folder / f'{os.getpid()}.json').write_text(json.dumps({'id': 'job', 'request': q, 'start': activity.process_start(os.getpid())}))
        task, r = {'id': 'q1', 'grade': 'dev', 'priority': 'P1'}, roster(*agents)
        snap = {'now': NOW, 'roster': r, 'steps': {st['id']: scheduler.slot_step(st) for st in runs},
                'running': [{'id': q, 'chain': None} for q in (*(st['id'] for st in runs), *dispatched, *backlog)]}
        rules = [x for x in start.start_rules() if x.id in start.QUOTA_ORDER]
        out = evaluate(rules, snap, task, CFG)
        why = scheduler.quota_gate(task, CFG, NOW, roster=r)
        self.assertEqual(None if out['decision'] == 'allow' else out['detail'], why)
        if 'q1' not in scheduler.FALLBACK:                   # quest_runner.start asks again with the vendor named: the same answer
            self.assertEqual(scheduler.quota_gate(task, CFG, NOW, roster=r, vendor='claude'), why)
        return why

    def history(self, name):
        with open(os.path.join(self.state, 'quota-history.jsonl'), 'a') as f:
            f.write(json.dumps({'ts': NOW - 86400, 'agent': name, 'window': '5h', 'used': 5}) + '\n')

    def test_never_read_starts_alone(self):
        self.history('codex')                                # another vendor's reading does not count
        for q in (None, {'visible': False}, {'visible': False, 'windows': []}):
            self.assertIsNone(self.gate(self.new(quota=q)))
        self.assertIsNone(self.gate(self.new(), running=['q1']))      # the card itself is not "another card"

    def test_second_card_waits(self):
        why = self.gate(self.new(), running=['q0'])
        self.assertIn(self.ONE, why)
        self.assertEqual(scheduler.block_code(why), 'quota')

    def test_merged_or_planned_cards_do_not_hold_the_slot(self):
        self.assertIsNone(self.gate(self.new(), idle=[('mother', 'children', {}), ('shipped', 'deploy', {})]))

    def test_second_card_waits_even_when_another_vendor_has_quota(self):
        why = self.gate(self.new(), vendor('codex', 10, NOW - 60, week_used=20), running=['q0'])
        self.assertIn(self.ONE, why)
        self.assertEqual(scheduler.FALLBACK, {})

    def test_a_stopped_card_does_not_block_the_fix_it_waits_for(self):
        for held in ({'refresh_wait': 'main needs a fix'}, {'blocked_by': {'code': 'main_red'}}):
            self.assertIsNone(self.gate(self.new(), idle=[('q0', 'merge', held)]))

    def test_running_cards_without_a_run_file_count(self):
        self.assertIsNone(self.gate(self.new(), dispatched=['q1']))   # its own dispatch is not "another card"
        self.assertIn('q0 is running', self.gate(self.new(), dispatched=['q0']))
        shutil.rmtree(os.path.join(self.state, 'dispatch-active'))
        self.assertIn('q2 is running', self.gate(self.new(), backlog=['q2']))

    def test_a_card_closed_this_round_no_longer_counts(self):
        snap = {'quests': [{'id': 'q1'}], 'steps': {}, 'running': [{'id': 'closed'}, {'id': 'dispatch:job'}]}
        self.assertEqual(start._snap_running(snap), ['dispatch:job'])

    def test_after_the_first_reading_the_normal_gate_applies(self):
        self.assertIsNone(self.gate(vendor('claude', 10, NOW - 60), running=['q0']))
        self.assertIn('claude 5h', self.gate(vendor('claude', 99, NOW - 60)))

    def test_stale_or_lost_reading_is_refused(self):
        self.assertIn(decide.STALE_MARK, self.gate(vendor('claude', 10, NOW - 3 * 3600)))
        self.history('claude')                               # the roster has no window any more, but the history has a reading
        self.assertIn(self.NONE, self.gate(self.new()))

    def test_not_ready_is_refused_and_falls_back(self):
        self.assertIn('claude is not dispatchable now', self.gate(self.new(ready=False)))     # not ready: refused, with or without a reading
        self.assertIsNone(self.gate(self.new(ready=False), vendor('codex', 10, NOW - 60, week_used=20)))
        self.assertEqual(scheduler.FALLBACK['q1'][0], 'codex')

    def test_private_edition_is_unchanged(self):
        with mock.patch.dict(os.environ, {'AVALON_EDITION': 'private'}):
            reason = f'claude {self.NONE} (visible=None), treated as unreadable'
            self.assertEqual(self.gate(self.new()), f'quota gate: {reason}; {reason}')


class PickerAtWeekReserve(unittest.TestCase):
    """The matrix / crew_default choose the builder by quality; only floor_week in the start gate (15% × share of the week left) protects the
    quota. `dispatch ask` (decide.pick) also keeps the policy reserve for the owner's conversations and stops choosing Claude at that line. So
    "reserve reached, yet a build gets Claude" is intended: the gate starts it while there is room and blocks it otherwise."""

    def test_build_crew_ignores_reserve_and_gate_decides(self):
        r = roster(vendor('claude', 4, NOW - 60, week_used=85, week_at=NOW - 60))
        task = {'id': 'w1', 'grade': 'simple', 'priority': 'P1'}
        cfg = dict(CFG, crew_default={'simple': ['claude', 'sonnet']})
        with mock.patch.object(quest_runner, '_matrix_crew', side_effect=lambda g, c, a, m: (a, m, None, None)):
            self.assertEqual(quest_runner._crew(task, cfg)[0], 'claude')
        pol = {'reserve': {'claude': 15}, 'floor': {'week_left': 10}, 'reserve_decay': 'linear'}
        k = decide.keep(pol, 'claude', WEEK_RESET, NOW, 'week', plan=None)
        self.assertLess(100 - 85 - k['reserve'], k['floor'])                 # pick sees Claude as "below the reserve"
        g = decide.gate('claude', 'week', 'simple', now=NOW, cfg=cfg, roster=r)
        self.assertTrue(g['ok'], g['reason'])                                # the gate: 15% left − estimate ≥ floor, so it starts
        r95 = roster(vendor('claude', 4, NOW - 60, week_used=95, week_at=NOW - 60))
        self.assertFalse(decide.gate('claude', 'week', 'simple', now=NOW, cfg=cfg, roster=r95)['ok'])


if __name__ == '__main__':
    unittest.main()
