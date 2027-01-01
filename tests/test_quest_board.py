import _util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import quest_board
import quest_runner
import requests
import scheduler

server = _util.load('quest_board_server', f'{_util.CORE}/hub-web/server.py')
NOW = 1796354000


class QuestBoardTest(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.path = Path(workspace.name)
        # A tick must not touch the shared state dir (rescue) or the checkout's backlog; both leak between test runs.
        for target, name, value in ((__import__(scheduler.RESCUE), 'tick', Mock(return_value=[])),
                                    (scheduler, 'BACKLOG', os.fspath(self.path / 'tasks.json'))):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cfg = scheduler.load_config(_util.fixture_config('scheduler.json'))
        self.snap = {'now': NOW, 'running': [], 'data_at': NOW, 'taipei_hm': '11:00',
                     'quota_ok': {'claude': True}, 'unmerged_count': 0, 'psi_cpu': 1, 'psi_mem': 1}

    def write(self, name, obj):
        path = self.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj), encoding='utf-8')

    def card(self, qid, **extra):
        return {'id': qid, 'title': qid, 'status': 'todo', 'priority': 'P1', 'grade': 'simple',
                'contract': {'done_when': 'done', 'allowed_paths': ['file.py'], 'verify': ['test']},
                'note': 'Non-board-only data', **extra}

    def run_record(self, qid, step, history=(), bucket='', **extra):
        self.write(Path('quest-runs') / bucket / f'{qid}.json', {
            'id': qid, 'step': step, 'started': NOW - 90, 'round': 2, 'history': list(history),
            'files': ['file.py'], 'log': '/private/path', **extra,
        })

    def board(self, cards, actions=()):
        tasks = {card['id']: card for card in cards}
        snap = dict(self.snap, quests=scheduler._quests(cards))
        quest_board.publish(self.path, tasks, snap, self.cfg, actions, scheduler._board_queue)
        target = self.path / 'quest-board.json'
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        body = target.read_text()
        self.assertNotIn('/private/path', body)
        self.assertNotIn('Non-board-only data', body)
        return json.loads(body)

    def test_lanes_use_runner_files_over_legacy_backlog(self):
        self.run_record('one', 'test')
        self.run_record('reviewer', 'review', [{'event': 'tests-ok', 'detail': 'codex'}])
        self.run_record('ship', 'verify')
        self.run_record('live', 'done', [{'step': 'deploy'}, {'event': 'done', 'ts': NOW - 1}], 'done')
        self.run_record('merged', 'done', bucket='done')
        self.run_record('parked', 'parked', bucket='parked')
        cards = [self.card('one', chain='chain', source='heal'), self.card('reviewer', chain='chain'),
                 self.card('ship'), self.card('live', status='done'),
                 self.card('merged', status='done'), self.card('parked', status='paused'),
                 self.card('next', chain='chain', after=['one'])]
        board = self.board(cards)
        lanes = board['lanes']
        self.assertEqual({k: [c['id'] for c in v] for k, v in lanes.items()}, {
            'queued': ['next'], 'running': ['one'], 'review': ['reviewer'], 'deploy': ['ship'],
            'live': ['live', 'merged'], 'parked': ['parked'], 'dropped': [],
        })
        review = lanes['review'][0]
        self.assertEqual((review['step'], review['run']['agent'], review['run']['round'], review['run']['files_changed']),
                         ('review', 'codex', 2, 1))
        self.assertEqual([c['state'] for c in lanes['live']], ['live', 'closed'])
        self.assertIn('already running', lanes['queued'][0]['reason'])
        self.assertEqual((board['slots']['used'], board['slots']['capacity']), (2, 1))
        self.assertTrue(board['sky']['repairing'])
        self.assertEqual(board['sky']['working'], 2)

    def test_testing_card_says_when_not_isolated(self):
        note, part, log = 'Tests are not fully isolated', {'sandbox': 'partial: no bwrap', 'pid': 1}, self.path / 'deploy.log'
        runs = {'part': ('test', part, note), 'waits': ('test', {**part, 'pid': None}, None), 'verify': ('verify', part, note),
                'again': ('test', {'sandbox': 'isolated: x', 'pid': 1, 'sandbox_partial': 'partial: no bwrap'}, None),      # only an earlier run
                'suite': ('deploy', {**part, 'deploy_phase': 'tests'}, note), 'script': ('deploy', {**part, 'log': str(log)}, None),
                'final': ('final', {**part, 'final_mode': 'cmd'}, f'Running the final check · {note}')}
        for text in ('phase: tests running\n[sandbox] partial: no bwrap\n', 'phase: tests running\n[sandbox] partial: no bwrap\nphase: preflight\n'):
            log.write_text(text)
            for qid, (step, extra, _) in runs.items():
                self.run_record(qid, step, **{'log': None, **extra})
            lanes = self.board([self.card(q) for q in runs])['lanes']
            got = {c['id']: c.get('reason') for lane in ('running', 'review', 'deploy') for c in lanes[lane]}
            self.assertEqual(got, {**{q: r[2] for q, r in runs.items()}, 'script': None if 'preflight' in text else note})

    def test_cards_carry_stage_lights(self):
        """Light change card, heavy mother card, parked card and a 'progress' pipeline, all from pipelines.slot_state."""
        self.run_record('light', 'test', [{'step': 'read'}, {'step': 'build'}, {'step': 'build'}])
        self.run_record('mother', 'children', [{'step': 'read'}, {'step': 'plan'}])
        self.run_record('stuck', 'parked', [{'step': 'read'}, {'step': 'build'}, {'step': 'test'}], 'parked')
        self.run_record('report', 'b', [{'step': 'read'}, {'step': 'a'}])
        seq = ['read', 'a', 'b', 'done']
        mini = {'family': 'report', 'start': 'read', 'slots': 'progress', 'steps': seq + ['parked'], 'edges': [],
                'resources': {s: quest_board.pipelines._r() for s in seq + ['parked']}}
        with patch.dict(quest_board.pipelines.PIPELINES, {'r': mini}):
            board = self.board([self.card('light'), self.card('mother', grade='heavy'),
                                self.card('stuck', status='paused'), self.card('report', kind='r')])
        cards = {c['id']: c['lights'] for lane in board['lanes'].values() for c in lane}
        change = ['build', 'test', 'review', 'deploy', 'confirm']
        self.assertEqual(cards['light'], {'slots': change, 'index': 1, 'state': 'active'})
        self.assertEqual(cards['mother'], {'slots': ['plan', 'children', 'final', 'done'], 'index': 1, 'state': 'active'})
        self.assertEqual(cards['stuck'], {'slots': change, 'index': 1, 'state': 'parked'})
        self.assertEqual(cards['report'], {'progress': 2 / 3, 'state': 'active'})

    def test_timeline_shows_why_a_widened_card_waits(self):
        """Widening runs into a running card: the row in the timeline carries the reason for the wait, not only the history."""
        line = 'scope widened onto hub-web/quest.html held by 6f93d2b8'
        self.run_record('8d9287a0', 'build', [{'event': 'widen-hold', 'detail': line, 'step': 'build'}], stages=[
            {'step': 'widen-wait', 'round': 2, 'actor': 'scheduler', 'started': NOW - 30, 'ended': NOW - 30, 'seconds': 0,
             'outcome': 'wait', 'summary': line, 'log': None}])
        board = self.board([self.card('8d9287a0', status='running')])
        stages = board['lanes']['running'][0]['stages']
        self.assertEqual([(s['step'], s['outcome'], s['summary']) for s in stages], [('widen-wait', 'wait', line)])

    def test_parked_card_reason_comes_from_park_event_or_paused_reason(self):
        long = 'x' * 200
        self.run_record('a', 'parked', [{'event': 'park', 'detail': f'parked at round 2: {long}\nsecond'}], 'parked')
        self.run_record('b', 'parked', [], 'parked')
        self.run_record('c', 'parked', [], 'parked')
        self.run_record('e', 'parked', [{'event': 'park', 'detail': 'scope check failed: no changes'}], 'parked')
        lanes = self.board([self.card('a', status='paused'),
                            self.card('b', status='paused', paused_reason={'text': 'dict reason'}),
                            self.card('c', status='paused'),
                            self.card('d', status='paused'),
                            self.card('e', status='paused', paused_reason='Paused by Arthur')])['lanes']
        reasons = {c['id']: c['reason'] for c in lanes['parked']}
        self.assertEqual(reasons, {'a': 'x' * 120, 'b': 'dict reason', 'c': 'Parked by the scheduler',
                                   'd': 'Paused in Backlog', 'e': 'Paused by Arthur'})

    def test_owner_wait_is_parked_even_with_an_old_running_snapshot(self):
        qid = '6f34e998'
        self.run_record(qid, 'parked', [{'event': 'owner-wait', 'detail': 'awaiting_confirmation: waiting to deploy', 'ts': 42}],
                        bucket='parked', needs_owner=True, owner_step='confirm', reason_code='awaiting_confirmation')
        self.snap['running'] = [{'id': qid}]
        board = self.board([self.card(qid)])
        card, = board['lanes']['parked']
        self.assertEqual((card['id'], card['needs_owner'], card['failed']), (qid, True, False))
        self.assertEqual((card['holder']['who'], card['holder']['reason']), ('owner', 'awaiting_confirmation'))
        self.assertEqual(card['reason_short'], 'waiting for your confirmation')
        self.assertEqual((card['run']['event'], card['run']['ended']), ('owner-wait', 42))
        self.assertEqual(board['lanes']['running'], [])
        self.assertEqual(board['slots']['used'], 0)

    def test_skipped_rescue_does_not_hide_a_child(self):
        park_ts = NOW - 2000
        mom = {'id': 'mom', 'children': ['kid'], 'history': [{'event': 'park', 'ts': park_ts, 'detail': 'parent'}]}
        kid = {'id': 'kid', 'history': [{'event': 'park', 'ts': park_ts, 'detail': 'waiting for quota'}]}
        tasks = {i: {'id': i, 'title': i, 'status': 'paused'} for i in ('mom', 'kid')}
        runs = {'mom': ('parked', mom), 'kid': ('parked', kid)}
        held = quest_board.parked_holders(['mom', 'kid'], tasks, runs, {'skipped': {'mom': f'{park_ts}:parent'}}, NOW)
        self.assertEqual((held['kid']['who'], held['kid']['reason']), ('auto', 'retry'))
        self.assertEqual((held['mom']['who'], held['mom']['reason']), ('auto', 'child'))

    def test_queue_order_drain_and_live_gate_are_scheduler_results(self):
        self.snap['unmerged_count'] = 4
        board = self.board([self.card('p2', priority='P2'), self.card('p1', grade='heavy'),
                            self.card('p0', priority='P0', contract={}),
                            self.card('pinned', order=1, order_pinned=True)])
        queued = board['lanes']['queued']
        self.assertEqual([c['id'] for c in queued], ['p0', 'pinned', 'p1', 'p2'])
        self.assertIn('contract incomplete', queued[0]['reason'])
        self.assertIn('heavy is not live', queued[2]['reason'])
        self.assertIn('drain mode', queued[3]['reason'])
        self.assertTrue(board['drain']['active'])

    def test_drain_line_and_blocked_card_name_counted_and_excluded_branches(self):
        """1 running + 4 parked + 5 orphans older than 48 h: the drain line states the counts by reason, never null."""
        text = '1 counted (running or queued); not counted: 4 parked, 5 orphan older than 48 h'
        self.snap.update(unmerged_count=1, unmerged_excluded={'parked': 4, 'no run record, older than 48h': 5})
        drain = self.board([self.card('p2', priority='P2')])['drain']
        self.assertEqual((drain['active'], drain['reason']), (False, text))
        self.snap.update(unmerged_count=3)
        board = self.board([self.card('p2', priority='P2')])
        text = text.replace('1 counted', '3 counted')
        self.assertEqual(board['drain']['reason'], f'P2/P3 wait while branches are collected: {text}')
        self.assertIn(f'P2/P3 wait ({text})', board['lanes']['queued'][0]['reason'])

    def page_status(self, rounds):
        """Run the page's own take() over boards [(drain, card news or None)]; card news stands in for notice().
        Returns the status line after each round and the feed."""
        import re, subprocess
        rounds = [[n, {'lanes': {'news': sum(1 for m, _ in rounds[:i + 1] if m)}, 'drain': b['drain']}] for i, (n, b) in enumerate(rounds)]
        page = Path(_util.CORE, 'hub-web/quest.html').read_text(encoding='utf-8')
        code = re.search(r'^  let drainSaid = null;\n.*?\n  }\n(?=  let failed)', page, re.S | re.M).group(0)
        table = Path(_util.CORE, 'hub-web/i18n/quest/strings.en.json').read_text(encoding='utf-8')
        tr = next(row for row in page.splitlines() if row.startswith('const tr = '))
        js = (f'const T = {table};\n{tr}\n'
              'let snap = null, snapKey, S = null; const ops = [], status = {textContent: "", className: ""}, LOG = [];\n'
              'const $ = () => status, say = t => { status.textContent = t; LOG.unshift(t); };\n'
              'const tick = () => {}, prune = () => {}, seed = () => {}, render = () => {}, redraw = () => {}, overlay = x => x, derive = x => x;\n'
              'let news = null; const where = () => null, notice = () => { if(news) say(news); };\n'
              f'{code}const out = [];\nfor(const [n, b] of {json.dumps(rounds)}){{ news = n; take(b); out.push(status.textContent); }}\n'
              'console.log(JSON.stringify([out, LOG.slice().reverse()]));')
        return json.loads(subprocess.run(['node', '-e', js], capture_output=True, text=True, check=True).stdout)

    def drain_board(self, counted, **excluded):
        self.snap.update(unmerged_count=counted, unmerged_excluded={
            {'orphan': 'no run record, older than 48h'}.get(k, k): v for k, v in excluded.items() if v})
        return self.board([self.card('p2', priority='P2')])

    @unittest.skipUnless(__import__('shutil').which('node'), 'node is not installed')
    def test_page_status_says_drain_line_on_first_load_and_when_drain_starts(self):
        """The page itself: 1 running + 4 parked + 5 orphans on first load, then counted rises to 3: the status line says both."""
        one, three = (self.drain_board(n, parked=4, orphan=5) for n in (1, 3))
        status, _ = self.page_status([[None, one], [None, three]])
        text = 'counted (running or queued); not counted: 4 parked, 5 orphan older than 48 h'
        self.assertEqual(status, [f'Not finishing first (1 of 3 unmerged branches): 1 {text}.',
                                  f'Finishing first: 3 unmerged branches. P2/P3 wait while branches are collected: 3 {text}.'])

    @unittest.skipUnless(__import__('shutil').which('node'), 'node is not installed')
    def test_page_status_first_load_with_nothing_excluded(self):
        """1 running, nothing excluded, threshold 3: the first status line still says what is counted."""
        status, _ = self.page_status([[None, self.drain_board(1)]])
        self.assertEqual(status, ['Not finishing first (1 of 3 unmerged branches): 1 counted (running or queued).'])

    @unittest.skipUnless(__import__('shutil').which('node'), 'node is not installed')
    def test_page_status_ends_on_drain_line_when_a_branch_parks_in_the_same_round(self):
        """2 running + 3 parked + 5 orphans, then one running branch parks on failed tests: the card news is said,
        and the status line ends on the new counts, also on the next unchanged poll."""
        before, after = self.drain_board(2, parked=3, orphan=5), self.drain_board(1, parked=4, orphan=5)
        status, feed = self.page_status([[None, before], ['bbbb was parked: tests failed.', after], [None, after]])
        line = 'Not finishing first (1 of 3 unmerged branches): 1 counted (running or queued); not counted: 4 parked, 5 orphan older than 48 h.'
        self.assertEqual(status[1:], [line, line])
        self.assertEqual(feed[1:], ['bbbb was parked: tests failed.', line])

    def test_stale_or_quiet_scheduler_reasons_apply_to_all_queued_cards(self):
        cards = [self.card('a'), self.card('b')]
        self.snap['taipei_hm'] = '23:00'
        with patch.object(scheduler, 'quiet_window', return_value=('22:30', '01:15')):      # its own hours, not this machine's settings
            self.assertTrue(all('trading window' in c['reason'] for c in self.board(cards)['lanes']['queued']))
        self.snap['data_at'] = NOW - scheduler.STALE_S - 1
        self.assertTrue(all('quota data' in c['reason'] for c in self.board(cards)['lanes']['queued']))

    def test_requeued_card_is_not_lost_to_archived_run(self):
        self.run_record('retry', 'parked', bucket='parked')
        board = self.board([self.card('retry')])
        self.assertEqual(board['lanes']['queued'][0]['id'], 'retry')
        self.assertEqual(board['lanes']['parked'], [])

    def test_ticking_publishes_the_quest_it_just_started(self):
        task = self.card('start')
        self.snap['quests'] = scheduler._quests([task])
        started = {'id': 'start', 'action': 'start', 'step': 'build', 'reason': 'started'}

        def start(*_):
            self.run_record('start', 'build')
            return started

        with patch.object(scheduler, '_state', side_effect=lambda name: os.fspath(self.path / name)), \
             patch.object(scheduler, 'build_snapshot', return_value=self.snap), \
             patch.object(scheduler, 'load_tasks', return_value={'start': task}), \
             patch.object(quest_runner, 'active', return_value=[]), patch.object(quest_runner, 'advance_all', return_value=[]), \
             patch.object(scheduler, 'quota_gate', return_value=None), \
             patch.object(quest_runner, 'start', side_effect=start):
            self.assertEqual(scheduler.tick(), [started])
        board = json.loads((self.path / 'quest-board.json').read_text())
        self.assertEqual(board['lanes']['running'][0]['id'], 'start')
        self.assertEqual(board['slots']['used'], 1)

    def test_legacy_confirmation_does_not_count_as_active_review_or_owner_decision(self):
        board = self.board([self.card('confirm', status='review',
                                      needs_arthur={'category': 'access', 'because': 'Review'})])
        self.assertEqual(board['lanes']['review'], [])
        self.assertEqual(board['lanes']['live'][0]['state'], 'awaiting_confirmation')
        self.assertEqual(board['sky']['working'], 0)
        self.assertEqual(board['sky']['needs_owner'], 0)

    def test_expiry_does_not_leak_one_quests_reason_into_other_cards(self):
        cards = [self.card('expiring', priority='P3', added=NOW - 8 * scheduler.DAY), self.card('ready')]
        expiring, ready = sorted(self.board(cards)['lanes']['queued'], key=lambda c: c['id'])
        self.assertIn('waited 8 days', expiring['reason'])
        self.assertIn('handle expiry', ready['reason'])

    def test_closed_cards_go_to_dropped_not_live(self):
        self.run_record('dup', 'parked', bucket='parked')
        self.run_record('legacy-expired', 'done', bucket='done')
        self.snap['running'] = [{'id': 'legacy-cancelled', 'chain': None}]
        cards = [self.card('exp', status='done', closed_as='expired', closed_reason='P3 waited', closed_at=NOW - 5),
                 self.card('dup', status='done', state='queued', closed_as='merged_into', closed_reason='same work', closed_into='exp',
                           closed_at=NOW - 1),
                 self.card('legacy-expired', state='expired', closed_reason='waited too long'),
                 self.card('legacy-cancelled', state='cancelled', closed_reason='cancelled by owner'),
                 self.card('shipped', status='done')]
        board = self.board(cards)
        lanes = board['lanes']
        self.assertEqual([c['id'] for c in lanes['live']], ['shipped'])
        self.assertEqual(lanes['queued'] + lanes['parked'] + lanes['running'], [])
        self.assertEqual(board['slots']['used'], 0)
        self.assertEqual([(c['id'], c['state'], c['reason']) for c in lanes['dropped']],
                         [('dup', 'merged_into', 'same work'), ('exp', 'expired', 'P3 waited'),
                          ('legacy-expired', 'expired', 'waited too long'),
                          ('legacy-cancelled', 'cancelled', 'cancelled by owner')])
        self.assertEqual(lanes['dropped'][0]['closed_into'], 'exp')
        self.assertNotIn('closed_into', lanes['dropped'][1])
        many = [self.card(f'c{i}', status='done', closed_as='superseded', closed_at=NOW - i) for i in reversed(range(35))]
        dropped = self.board(many)['lanes']['dropped']
        self.assertEqual([c['id'] for c in dropped], [f'c{i}' for i in range(30)])

    def test_tasks_reopen_then_done_replaces_the_old_closure_between_ticks(self):
        self.write('tasks.json', {'tasks': [self.card('finished'), self.card('closed-again')]})
        self.run_record('finished', 'parked', bucket='parked')
        backlog, runs = self.path / 'tasks.json', self.path / 'quest-runs'
        for qid in ('finished', 'closed-again'):
            requests.close(qid, 'cancelled', '原本取消', backlog_path=backlog, runs_dir=runs, now=NOW)

        owner = 'owner@example.test'
        with patch.object(server, 'BACKLOG', str(backlog)), patch('avalon.util.STATE_DIR', str(self.path)), \
             patch('avalon.util.AUDIT', str(self.path / 'audit.jsonl')), patch('time.time', return_value=NOW):
            for qid, status in (('finished', 'todo'), ('finished', 'done'),
                                ('closed-again', 'todo'), ('closed-again', 'done'), ('closed-again', 'todo')):
                msg, detail = server.act_backlog_set(owner, {'id': qid, 'status': status})
                server.audit(owner, 'backlog.set', detail, True, msg)

        requests.close('closed-again', 'superseded', '有新卡接手', backlog_path=backlog, runs_dir=runs, now=NOW)
        with patch.object(scheduler, 'BACKLOG', str(backlog)), \
             patch.object(scheduler, '_state', side_effect=lambda name: str(self.path / name)), \
             patch.object(scheduler, 'load_config', return_value=self.cfg), \
             patch.object(scheduler, 'build_snapshot', side_effect=lambda now: dict(self.snap, quests=scheduler.load_quests())), \
             patch.object(quest_runner, 'advance_all', return_value=[]), patch.object(quest_runner, 'active', return_value=[]), \
             patch.object(scheduler, 'adoptable', return_value=[]):
            self.assertEqual(scheduler.tick(NOW), [])

        saved = scheduler.load_tasks(backlog)
        self.assertEqual(saved['finished']['status'], 'done')
        self.assertFalse(saved['finished'].keys() & {'closed_as', 'closed_reason', 'closed_into', 'closed_at'})
        lanes = json.loads((self.path / 'quest-board.json').read_text())['lanes']
        self.assertEqual([c['id'] for c in lanes['live']], ['finished'])
        self.assertEqual([(c['id'], c['state'], c['reason']) for c in lanes['dropped']],
                         [('closed-again', 'superseded', '有新卡接手')])

    def test_recent_activity_keeps_event_and_drops_raw_detail(self):
        self.run_record('review', 'review', [{'event': 'tests-ok', 'detail': 'codex', 'ts': NOW - 3},
                                             {'event': 'unknown', 'detail': '/private/path', 'ts': NOW - 1}])
        card = self.board([self.card('review')])['lanes']['review'][0]
        self.assertEqual((card['run']['event'], card['run']['event_at']), ('tests-ok', NOW - 3))

    def test_sky_uses_two_distinct_check_results_and_ignores_routine_review(self):
        self.write('incidents.json', {'items': {'site-1': {
            'id': 'site-1', 'status': 'handed_to_arthur', 'check_key': 'site',
        }}})
        cards = [self.card('routine', status='review', needs_arthur={'category': 'access', 'because': 'Review'}),
                 self.card('owner', needs_arthur={'category': 'money', 'because': 'Spending'})]
        for at, ok, broken in ((NOW - 4, False, False), (NOW - 4, False, False), (NOW - 3, False, True),
                               (NOW - 2, True, True), (NOW - 1, True, False)):
            self.write('checks.json', {'ts': at, 'checks': [{'key': 'site', 'ok': ok}]})
            sky = self.board(cards)['sky']
            self.assertEqual(sky['needs_owner'], 1)
            self.assertEqual(sky['broken'], broken)
            self.assertEqual(sky['incident_id'], 'site-1' if broken else None)

    def test_quota_incident_requires_urgent_work_and_real_exhaustion(self):
        vendors = [{'logged_in': True, 'installed': True, 'modes': ['work'],
                    'quota': {'windows': [{'name': '5h', 'used_pct': 100}]}}]
        for offset in (4, 3, 2, 1):
            self.write('roster.json', {'checked_at': NOW - offset, 'agents': vendors})
            sky = self.board([self.card('waiting', priority='P2' if offset >= 3 else 'P0')])['sky']
            self.assertEqual(sky['broken'], offset == 1)

    def test_stale_quota_windows_do_not_support_an_incident(self):
        offset = scheduler.QUOTA_STALE_S + 5
        vendors = [{'logged_in': True, 'installed': True, 'modes': ['work'], 'quota': {'windows': [
            {'name': '5h', 'used_pct': 100, 'checked_at': NOW - offset}]}}]
        for at in (NOW - 2, NOW - 1):
            self.write('roster.json', {'checked_at': at, 'agents': vendors})
            self.assertFalse(self.board([self.card('urgent', priority='P0')])['sky']['broken'])

    def test_running_test_card_names_the_runner_and_keeps_the_step(self):
        self.run_record('ci1', 'test', test_runner='ci')
        self.run_record('lo1', 'test', test_runner='local')
        self.run_record('pl1', 'test')
        got = {c['id']: c for c in self.board([self.card('ci1'), self.card('lo1'), self.card('pl1')])['lanes']['running']}
        self.assertEqual((got['ci1']['step'], got['ci1'].get('reason')), ('test', 'test \u00b7 CI'))
        self.assertEqual((got['lo1']['step'], got['lo1'].get('reason')), ('test', 'test \u00b7 local'))
        self.assertEqual(got['pl1']['step'], 'test')
        self.assertNotIn('reason', got['pl1'])

    @unittest.skipUnless(__import__('shutil').which('node'), 'node is not installed')
    def test_page_names_the_runner_only_on_the_test_stage(self):
        import subprocess
        page = Path(_util.CORE, 'hub-web/quest.html')
        with page.open('rb') as handle:
            self.assertEqual(sum(1 for _ in handle), 1865)
        text = page.read_text(encoding='utf-8')
        self.assertIn('NOW[STAGES[g.stage]]', text)
        line = next(row for row in text.splitlines() if 'stageWord =' in row)
        js = line.strip() + r"""
const dot = 'test \u00b7 ';
const rows = [['test', dot + 'CI', dot + 'CI'], ['test', dot + 'local', dot + 'local'], ['test', '', 'test'], ['review', dot + 'CI', 'review']];
const note = 'Tests are not fully isolated';
globalThis.tr = k => k; globalThis.esc = x => x;
if (stageLabel('deploy', {reason: note}) !== 'stage.deploy \u00b7 ' + note || stageLabel('test', {reason: dot + 'local \u00b7 ' + note}) !== dot + 'local \u00b7 ' + note
    || stageLabel('deploy', {reason: 'waits'}) !== 'stage.deploy') { console.error('note'); process.exit(1); }
for (const [s, reason, exp] of rows) {
  const got = stageWord(s, reason ? {reason} : {});
  if (got !== exp) { console.error(JSON.stringify([s, reason, got, exp])); process.exit(1); }
}
const isErr = () => false, isYours = isErr, COLORS = {}, kidState = () => 'done';
""" + text[text.index('  function momHTML('):text.index('  function openHTML(')] + r"""
const mom = reason => momHTML({id: 'm', rank: '', raw: {reason, fleet: {final: 'running', children: []}}}, 'build');
if (!mom('Running the final check \u00b7 ' + note).includes('fleet.finalRunning \u00b7 ' + note + '</div>') || mom('Running the final check').includes(note)) {
  console.error('final'); process.exit(1); }
console.log('ok');
"""
        got = subprocess.run(['node', '-e', js], capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(got.stdout.strip(), 'ok')

    def test_deploy_names_the_unconfirmed_visual_card_holding_it(self):
        """A deploy that has not started names the parked card whose visual change is still unconfirmed."""
        parked, ship = 'aaaa1111bbbb2222', 'cccc3333dddd4444'
        why = 'awaiting_confirmation: visual change merged and tested; waits for Arthur before deploy'
        self.run_record(parked, 'parked', [{'event': 'owner-wait', 'detail': why, 'ts': NOW - 80}],
                        bucket='parked', needs_owner=True, owner_step='confirm', reason_code='awaiting_confirmation',
                        confirm_links=['/design/look.html'], project='hub')
        self.run_record(ship, 'deploy', [], project='hub')
        cards = [self.card(parked, title='The visual change', status='paused', paused_reason=why),
                 self.card(ship, title='The other change')]
        board = self.board(cards)
        hold = next(c for c in board['lanes']['parked'] if c['id'] == parked)
        deploy = next(c for c in board['lanes']['deploy'] if c['id'] == ship)
        self.assertEqual((hold['needs_owner'], hold['holder']['who'], hold['holder']['reason']),
                         (True, 'owner', 'awaiting_confirmation'))
        self.assertEqual(deploy['reason'], f'{quest_board.VISUAL_WAIT} ({parked})')
        self.run_record(ship, 'deploy', [], project='hub', pid=NOW)
        quiet = self.board(cards)
        self.assertNotIn('reason', next(c for c in quiet['lanes']['deploy'] if c['id'] == ship))
        named = self.board(cards, actions=[{'id': ship, 'action': 'wait', 'reason': f'{quest_board.VISUAL_WAIT} ({parked})'}])
        self.assertEqual(next(c for c in named['lanes']['deploy'] if c['id'] == ship)['reason'],
                         f'{quest_board.VISUAL_WAIT} ({parked})')

    @unittest.skipUnless(__import__('shutil').which('node'), 'node is not installed')
    def test_page_offers_confirm_actions_and_links_the_holding_card(self):
        """Parked awaiting_confirmation: Confirm / Reject and the confirm_links. A held deploy names that card instead of looking confirmed."""
        import subprocess
        page = Path(_util.CORE, 'hub-web/quest.html').read_text(encoding='utf-8')
        self.assertIn("AV.post('/api/quest-confirm', {quest: c.id, answer: a, reason: why || ''})", page)
        body = page[page.index('  const VISUAL'):page.index('  const pbl = ')]
        # The slice calls tr(); its table is the page's English string file, its tr() the page's own.
        table = Path(_util.CORE, 'hub-web/i18n/quest/strings.en.json').read_text(encoding='utf-8')
        tr = next(row for row in page.splitlines() if row.startswith('const tr = '))
        owner = page[page.index('  const WF = '):page.index('  const owes = ')]
        js = 'const T = ' + table + ';\n' + tr + '\n' + owner + r"""
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
const sid = id => String(id).slice(0, 4).toUpperCase();
let S = {parked: [], build: []};
const resolve = id => ({c: {t: 'The visual change'}});
""" + body + r"""
const ownerCard = {step: 'owner', waiting_for: {kind: 'owner'}};
if (waitLine(ownerCard) !== 'merge, one more round, or park?') { console.error(waitLine(ownerCard)); process.exit(1); }
const parked = {id: 'aaaa1111bbbb2222', needs_owner: true, holder: {reason: 'awaiting_confirmation'}};
const acts = vActs(parked, false);
if (!acts.includes('data-act="confirm"') || !acts.includes('Confirm and deploy') || !acts.includes('data-act="reject"') || !acts.includes('Reject and undo')) {
  console.error('acts', acts); process.exit(1); }
if (vActs(parked, true) || vActs({needs_owner: true, holder: {reason: 'quota'}}, false)) { console.error('extra acts'); process.exit(1); }
const shots = screenshotsOf(['/design/look.html', 'https://example.test/a.png']);
if (!shots.includes('href="/design/look.html"') || !shots.includes('href="https://example.test/a.png"') || screenshotsOf([]) || screenshotsOf(null)) {
  console.error('shots', shots); process.exit(1); }
const cards = [{id: parked.id, raw: parked}];
const named = {id: 'cccc3333dddd4444', step: 'deploy', reason: 'an unconfirmed visual change is on main (aaaa1111bbbb2222)'};
const bare = {id: 'cccc3333dddd4444', step: 'deploy', reason: 'an unconfirmed visual change is on main'};
if (heldBy(named, cards) !== parked.id || heldBy(bare, cards) !== parked.id || heldBy({step: 'build', reason: named.reason}, cards) !== null) {
  console.error('held', heldBy(named, cards), heldBy(bare, cards)); process.exit(1); }
const words = 'waiting for your confirmation of AAAA The visual change';
if (heldWords(parked.id, resolve(parked.id)) !== words) { console.error(heldWords(parked.id, resolve(parked.id))); process.exit(1); }
const link = holdLink(parked.id, true);
if (!link.includes('data-held="' + parked.id + '"') || !link.includes('data-act="held"') || !link.includes(words)) {
  console.error('link', link); process.exit(1); }
const done = {step: 'confirm', outcome: 'ok', actor: 'scheduler'};
if (!heldConfirm(done, parked.id) || heldConfirm({step: 'confirm', outcome: 'ok', actor: 'auto'}, parked.id) || heldConfirm(done, null)) {
  console.error('heldConfirm'); process.exit(1); }
console.log('ok');
"""
        got = subprocess.run(['node', '-e', js], capture_output=True, text=True)
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(got.stdout.strip(), 'ok')


class QuestBoardRouteTest(unittest.TestCase):
    def test_only_owner_can_read_snapshot_and_missing_snapshot_is_503(self):
        with TemporaryDirectory() as temp, patch.object(server, 'STATE_DIR', temp):
            handler = Mock(path='/api/quest-board')
            handler.who.return_value = ('local', True)
            server.Handler.do_GET(handler)
            self.assertEqual(handler._send.call_args.args[0], 403)
            handler.who.return_value = ('owner', True)
            server.Handler.do_GET(handler)
            self.assertEqual(handler._send.call_args.args[0], 503)
            lights = {'slots': ['build', 'test', 'review', 'deploy', 'confirm'], 'index': 1, 'state': 'active'}
            expected = {'updated_at': NOW, 'lanes': {'queued': [], 'running': [{'id': 'x', 'lights': lights}]}}
            Path(temp, 'quest-board.json').write_text(json.dumps(expected), encoding='utf-8')
            server.Handler.do_GET(handler)
            status, payload, _ = handler._send.call_args.args
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(payload), expected)
            handler.path = '/quests'
            server.Handler.do_GET(handler)
            handler._page.assert_called_once_with('quest.html')
