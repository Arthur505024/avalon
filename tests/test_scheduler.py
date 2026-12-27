"""The scheduler's decision functions (orchestration/scheduler.py): pure functions, fed with snapshots."""
import _util  # noqa: F401  replaces HOME first
import paths    # defaults for host paths are written only in paths.py
import json, os, tempfile, time, unittest
from unittest import mock

import scheduler
from rules import outside

CFG = _util.fixture_config('scheduler.json', load=True)
NOW = 1_800_000_000
DAY = 86400


def q(id, priority='P1', state='queued', added=None, **kw):
    return {'id': id, 'priority': priority, 'grade': 'dev', 'state': state, 'status': 'todo', 'order': None, 'order_pinned': False,
            'after': [], 'excl': [], 'chain': None, 'source': 'arthur', 'added': NOW - DAY if added is None else added, **kw}


def snap(quests, running=(), **kw):
    s = {'quests': quests, 'running': [{'id': r, 'chain': None} for r in running], 'unmerged_count': 0,
         'quota_ok': {'claude': True}, 'quota_waste': False, 'psi_cpu': 1.0, 'psi_mem': 0.0, 'deploy_busy': False,
         'now': NOW, 'data_at': NOW - 60, 'taipei_hm': '14:00', 'ready_to_merge': [], 'ready_to_deploy': []}
    s.update(kw)
    return s


class SchedulerDecide(unittest.TestCase):
    def decide(self, s, **cfg):
        return scheduler.decide(s, {**CFG, **cfg})

    def test_config_seed_matches_spec(self):
        self.assertEqual((CFG['wip'], CFG['p0_extra_slots'], CFG['drain_at'], CFG['ttl_p3_days'], CFG['ttl_p2_days']), (2, 1, 3, 7, 14))

    def test_p0_jumps_queue_even_above_pinned(self):
        d = self.decide(snap([q('a', 'P1', order=1, order_pinned=True, added=NOW - 5 * DAY), q('z', 'P0', added=NOW - 60)]))
        self.assertEqual((d['action'], d['quest_id']), ('start', 'z'))

    def test_p0_takes_extra_slot_others_do_not(self):
        running = [q('r1', state='running'), q('r2', state='running')]
        d = self.decide(snap(running + [q('a', 'P1')], running=['r1', 'r2']))
        self.assertEqual(d['action'], 'noop')
        self.assertIn('slots full', d['skipped']['a'])
        d = self.decide(snap(running + [q('a', 'P1'), q('z', 'P0')], running=['r1', 'r2']))
        self.assertEqual((d['action'], d['quest_id']), ('start', 'z'))
        # the extra slots are full too: even a P0 waits
        running.append(q('r3', state='running'))
        d = self.decide(snap(running + [q('z', 'P0')], running=['r1', 'r2', 'r3']))
        self.assertEqual(d['action'], 'noop')

    def test_pinned_order_beats_automatic_grade_order(self):
        d = self.decide(snap([q('p1', 'P1', added=NOW - 9 * DAY), q('p2', 'P2', order=1, order_pinned=True)]))
        self.assertEqual(d['quest_id'], 'p2')

    def test_without_order_by_grade_then_added(self):
        d = self.decide(snap([q('new1', 'P1', added=NOW - 10), q('p2', 'P2', added=NOW - 5 * DAY), q('old1', 'P1', added=NOW - 3 * DAY)]))
        self.assertEqual(d['quest_id'], 'old1')

    def test_chain_takes_one_slot_and_runs_in_order(self):
        c = dict(chain='C')
        quests = [q('c1', state='running', **c), q('c2', after=['c1'], **c), q('c3', after=['c2'], **c), q('x', 'P1')]
        s = snap(quests)
        s['running'] = [{'id': 'c1', 'chain': 'C'}]
        d = self.decide(s)
        self.assertEqual(d['quest_id'], 'x')                    # the chain holds one slot; the second goes to x
        self.assertIn('already running', d['skipped']['c2'])
        # the first card of the chain is merged: the next one starts in order, not c3
        quests = [q('c1', state='closed', **c), q('c2', after=['c1'], **c), q('c3', after=['c2'], **c)]
        d = self.decide(snap(quests))
        self.assertEqual(d['quest_id'], 'c2')
        self.assertIn('c2', d['skipped']['c3'])

    def test_chain_rank_uses_highest_grade_inside(self):
        c = dict(chain='C')
        quests = [q('single', 'P1', added=NOW - 9 * DAY), q('c1', 'P2', added=NOW - DAY, **c), q('c2', 'P0', after=['c1'], **c)]
        d = self.decide(snap(quests))
        self.assertEqual(d['quest_id'], 'c1')                   # a P0 waits further back: the whole chain goes to the top, first card first

    def test_after_must_be_merged(self):
        d = self.decide(snap([q('a', state='running'), q('b', after=['a'])], running=['a']))
        self.assertEqual(d['action'], 'noop')
        self.assertIn('waiting on a', d['skipped']['b'])

    def test_exclusive_cards_never_run_together(self):
        d = self.decide(snap([q('a', state='running'), q('b', excl=['a']), q('c', 'P2')], running=['a']))
        self.assertEqual(d['quest_id'], 'c')
        self.assertIn('mutually exclusive', d['skipped']['b'])
        # `excl` counts even when only the running card names it
        d = self.decide(snap([q('a', state='running', excl=['b']), q('b')], running=['a']))
        self.assertEqual(d['action'], 'noop')

    def test_drain_mode_blocks_p2_p3_not_p1(self):
        quests = [q('p2', 'P2', added=NOW - 3 * DAY), q('p3', 'P3', added=NOW - 3 * DAY), q('p1', 'P1')]
        d = self.decide(snap(quests, unmerged_count=3, quota_waste=True))
        self.assertEqual(d['quest_id'], 'p1')
        d = self.decide(snap(quests[:2], unmerged_count=3, quota_waste=True))
        self.assertEqual(d['action'], 'noop')
        self.assertIn('drain', d['skipped']['p2'])
        self.assertIn('drain', d['skipped']['p3'])
        d = self.decide(snap(quests[:2], unmerged_count=2))
        self.assertEqual(d['quest_id'], 'p2')

    def test_p3_only_when_some_provider_wastes(self):
        d = self.decide(snap([q('p3', 'P3')]))
        self.assertEqual(d['action'], 'noop')
        self.assertIn('waste', d['skipped']['p3'])
        self.assertEqual(self.decide(snap([q('p3', 'P3')], quota_waste=True))['quest_id'], 'p3')

    def test_no_new_work_in_trading_window(self):
        rule = {'id': 'trading_window', 'params': {'window': ['22:30', '01:15']}}
        self.enterContext(mock.patch.object(outside, '_env_rules', return_value=[rule]))
        for hm in ('22:30', '23:59', '00:00', '01:14'):
            d = self.decide(snap([q('z', 'P0')], taipei_hm=hm))
            self.assertEqual(d['action'], 'noop', hm)
            self.assertIn('trading', d['skipped']['z'])
        for hm in ('22:29', '01:15'):
            self.assertEqual(self.decide(snap([q('z', 'P0')], taipei_hm=hm))['action'], 'start', hm)

    def test_quiet_window_comes_only_from_the_environment_rule(self):
        def window(*rules):
            with mock.patch.object(outside, '_env_rules', return_value=list(rules)):
                got = scheduler.quiet_window(), scheduler.QUIET, scheduler.in_quiet('10:30')
                start = self.decide(snap([q('z', 'P0')], taipei_hm='10:30'))['action'] == 'start'
                self.assertEqual(start, not got[2])          # decide and in_quiet use the same window
                return got
        rule = {'id': 'trading_window', 'params': {'window': ['10:00', '11:00']}}
        self.assertEqual(window(rule), (('10:00', '11:00'), ('10:00', '11:00'), True))
        self.assertEqual(window({'id': 'other'}), (None, ('', ''), False))                       # no rule means no quiet hours
        self.assertEqual(window(dict(rule, enabled=False)), (None, ('', ''), False))
        with mock.patch('sys.stderr'):                                            # a broken window: closed all day, not treated as missing
            for bad in ({}, {'window': ['10:00']}, {'window': ['9:00', '11:00']}):
                self.assertEqual(window(dict(rule, params=bad)), (outside.ALL_DAY, outside.ALL_DAY, True), bad)

    def test_reboot_note_names_the_configured_window_only(self):
        import readiness
        rule = {'id': 'trading_window', 'params': {'window': ['22:30', '01:15']}}
        for rules, want in (([rule], '; not 22:30-01:15 Taipei'), ([], '')):
            with mock.patch.object(outside, '_env_rules', return_value=rules):
                self.assertEqual(readiness._quiet_note(), want)
                fix = next(c['fix'] for c in self.landlock_missing(readiness) if c['name'] == 'Landlock in the kernel')
                self.assertRegex(fix['commands'][-1], f'reboot +# at a quiet time{want}$')

    @staticmethod
    def landlock_missing(readiness):
        with mock.patch.object(readiness, 'landlock_abi', return_value=0), mock.patch.object(readiness, 'check_cli', return_value=[]):
            return readiness.preflight_grok()

    def test_quiet_window_reads_own_settings_before_the_engine_file(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_PRIVATE': home, 'AVALON_STATE': home}))
        with open(os.path.join(_util.CORE, 'orchestration', 'environments.json'), encoding='utf-8') as f:    # this tree's own settings
            own = [tuple(r['params']['window']) for r in json.load(f)['rules']['rules'] if r['id'] == 'trading_window']
        own = own[0] if own else None
        self.assertEqual(scheduler.quiet_window(), own)
        self.assertEqual(os.listdir(home), [])                                    # read only: no settings folder is created
        os.makedirs(os.path.join(home, 'settings'))
        rule = {'id': 'trading_window', 'params': {'window': ['10:00', '11:00']}}
        for data, want in (({'rules': {'rules': [rule]}}, ('10:00', '11:00')), ({'rules': {'rules': []}}, None),
                           ({'rules': []}, None), ({'rules': {}}, None), ({'rules': {'order': ['post_merge']}}, None),    # `rules` present: use it
                           ({'environments': {}}, own), ({'rules': {'rules': 'x'}}, own)):    # `rules` missing or malformed: the engine's copy
            with open(os.path.join(home, 'settings', 'environments.json'), 'w') as f:
                json.dump(data, f)
            self.assertEqual(scheduler.quiet_window(), want, data)

    def test_finish_first_merge_then_deploy_one_at_a_time(self):
        s = snap([q('a')], ready_to_merge=['m1', 'm2'], ready_to_deploy=['d1'])
        self.assertEqual((self.decide(s)['action'], self.decide(s)['quest_id']), ('merge', 'm1'))
        s = snap([q('a')], ready_to_deploy=['d1', 'd2'])
        self.assertEqual((self.decide(s)['action'], self.decide(s)['quest_id']), ('deploy', 'd1'))
        s = snap([q('a')], ready_to_deploy=['d1'], deploy_busy=True)
        self.assertEqual((self.decide(s)['action'], self.decide(s)['quest_id']), ('start', 'a'))

    def test_expire(self):
        d = self.decide(snap([q('p3', 'P3', added=NOW - 8 * DAY, source='improve')]))
        self.assertEqual((d['action'], d['quest_id']), ('expire', 'p3'))
        d = self.decide(snap([q('p2', 'P2', added=NOW - 15 * DAY, source='heal')]))
        self.assertEqual((d['action'], d['quest_id']), ('expire', 'p2'))
        # a P2 opened by the owner does not expire, nor does one that is too young, nor a P1
        quests = [q('a2', 'P2', added=NOW - 30 * DAY, source='arthur'), q('y3', 'P3', added=NOW - 6 * DAY),
                  q('p1', 'P1', added=NOW - 90 * DAY, source='heal')]
        self.assertNotEqual(self.decide(snap(quests))['action'], 'expire')

    def test_gates_quota_and_pressure(self):
        self.assertIn('quota', self.decide(snap([q('a')], quota_ok={'claude': False}))['skipped']['a'])
        self.assertIn('CPU', self.decide(snap([q('a')], psi_cpu=25.0))['skipped']['a'])
        self.assertIn('memory', self.decide(snap([q('a')], psi_mem=12.0))['skipped']['a'])

    # ---- findings of an earlier review, one test each ----
    def test_fix2_chain_gates_use_the_card_being_started(self):
        # a chain P3 → P0 is sorted by its P0, but the P3 would start: not with both slots full, many unmerged branches or no waste
        c = dict(chain='C')
        running = [q('r1', state='running'), q('r2', state='running')]
        quests = running + [q('c1', 'P3', **c), q('c2', 'P0', after=['c1'], **c)]
        d = self.decide(snap(quests, running=['r1', 'r2'], unmerged_count=3))
        self.assertEqual(d['action'], 'noop')
        self.assertIn('c1', d['skipped'])
        # slots are free and drain mode is off: the P3 still does not start without waste
        d = self.decide(snap(quests[2:]))
        self.assertEqual(d['action'], 'noop')
        self.assertIn('waste', d['skipped']['c1'])

    def test_fix3_only_pinned_cards_use_order_as_a_position(self):
        base = [q('a', 'P1', added=NOW - 3 * DAY), q('b', 'P1', added=NOW - 2 * DAY), q('c', 'P2', added=NOW - DAY)]
        units = lambda qs: [u[0]['id'] for u in scheduler._units(qs)]
        # `order` without `order_pinned` does not count
        self.assertEqual(units(base + [q('x', 'P2', order=1)]), ['a', 'b', 'c', 'x'])
        # pinned with order=2: second place, not in front of every card
        self.assertEqual(units(base + [q('x', 'P3', order=2, order_pinned=True)]), ['a', 'x', 'b', 'c'])
        # P0 stays on top; pinned places count from after the P0 cards
        self.assertEqual(units(base + [q('x', 'P3', order=1, order_pinned=True), q('z', 'P0')]), ['z', 'x', 'a', 'b', 'c'])

    def test_fix4_after_done_when_merged_live_or_closed(self):
        for st in ('merged', 'live', 'closed'):
            self.assertEqual(self.decide(snap([q('a', state=st), q('b', after=['a'])]))['quest_id'], 'b', st)
        d = self.decide(snap([q('b')], unknown=['ready_to_merge', 'ready_to_deploy']))
        self.assertIn('ready_to_merge', d['reason'])

    def test_fix5_arthur_cards_never_expire_and_days_inclusive(self):
        d = self.decide(snap([q('a3', 'P3', added=NOW - 30 * DAY, source='arthur')], quota_waste=True))
        self.assertEqual((d['action'], d['quest_id']), ('start', 'a3'))
        d = self.decide(snap([q('p3', 'P3', added=NOW - 7 * DAY, source='improve')]))
        self.assertEqual((d['action'], d['quest_id']), ('expire', 'p3'))
        d = self.decide(snap([q('p2', 'P2', added=NOW - 14 * DAY, source='heal')]))
        self.assertEqual((d['action'], d['quest_id']), ('expire', 'p2'))

    def test_fix6_insufficient_data_does_not_start(self):
        # `crew` looks only at the vendors it names
        s = snap([q('a', crew=['codex'])], quota_ok={'claude': True, 'codex': False})
        self.assertIn('crew', self.decide(s)['skipped']['a'])
        s = snap([q('a', crew=['codex'])], quota_ok={'claude': False, 'codex': True})
        self.assertEqual(self.decide(s)['quest_id'], 'a')
        # PSI cannot be read: the gate stays closed
        self.assertEqual(self.decide(snap([q('a')], psi_cpu=None))['skipped']['a'], 'host pressure unknown')
        self.assertEqual(self.decide(snap([q('a')], psi_mem=None))['skipped']['a'], 'host pressure unknown')
        # data too old or without a time: noop
        d = self.decide(snap([q("a")], data_at=NOW - scheduler.STALE_S - 1))
        self.assertEqual(d['action'], 'noop')
        self.assertIn('old', d['reason'])
        self.assertEqual(self.decide(snap([q('a')], data_at=None))['action'], 'noop')
        self.assertEqual(self.decide(snap([q("a")], data_at=NOW - scheduler.STALE_S))["action"], 'start')

    def test_pure_and_deterministic(self):
        s = snap([q('a'), q('b', 'P2')])
        before = json.dumps(s, sort_keys=True)
        self.assertEqual(self.decide(s), self.decide(s))
        self.assertEqual(json.dumps(s, sort_keys=True), before)


class ExpiryRuns(unittest.TestCase):
    """Expiry really runs and does not keep a card from starting. Cards that the owner ordered, must decide on or paused do not expire."""
    def test_arthur_held_cards_never_expire(self):
        old = dict(id='x', priority='P3', added=NOW - 30 * DAY, source='improve', status='todo')
        protected = (
            dict(status='paused', paused_reason={'owner': 'arthur'}),
            dict(status='paused', paused_reason='Paused by Arthur'),
            dict(status='paused', paused_reason='paused by Arthur'),
            dict(order_pinned=True),
            dict(needs_arthur={'category': 'access'}),
            dict(status='review', state='queued'),
            dict(status=None, state='queued'),
            dict(source='arthur'),
            dict(source='request'),
            dict(source=None, priority=None, added_by='owner@example.test', added=NOW - 15 * DAY),
        )
        for fields in protected:
            with self.subTest(fields=fields):
                decision = scheduler.decide(snap(scheduler._quests([old | fields])), CFG)
                self.assertNotEqual(decision['action'], 'expire')
        auto_paused = old | dict(status='paused', paused_reason='舊版暫停理由')
        self.assertEqual(scheduler.decide(snap(scheduler._quests([auto_paused])), CFG)['action'], 'expire')
        missing_status = q('x', 'P3', source='improve', added=old['added'])
        del missing_status['status']
        self.assertNotEqual(scheduler.decide(snap([missing_status]), CFG)['action'], 'expire')

    def test_board_pause_takes_effect_before_expiry_in_the_same_tick(self):
        import quest_requests
        import quest_runner

        tmp = self.enterContext(tempfile.TemporaryDirectory())
        backlog = os.path.join(tmp, 'tasks.json')
        now = int(_util.fs_clock())    # answers are pruned by file time: pin the clock to the filesystem's
        self.enterContext(mock.patch.object(scheduler.time, 'time', lambda: now))
        task = dict(id='old', priority='P3', added=now - 9 * DAY, source='improve', status='todo')
        with open(backlog, 'w') as f:
            json.dump({'tasks': [task]}, f)
        ok, rid = quest_requests.submit(tmp, 'pause', 'old', now=now)
        self.assertTrue(ok, rid)
        snapshot = snap(scheduler._quests([task]), now=now, data_at=now)
        with mock.patch.object(scheduler, '_state', side_effect=lambda n: os.path.join(tmp, n)), \
             mock.patch.object(scheduler, 'BACKLOG', backlog), \
             mock.patch.object(scheduler, 'build_snapshot', return_value=snapshot), \
             mock.patch.object(scheduler, 'load_config', return_value=CFG), \
             mock.patch.object(quest_runner, 'advance_all', return_value=[]), \
             mock.patch.object(quest_runner, 'active', return_value=[]), \
             mock.patch.object(scheduler, 'adoptable', return_value=[]), \
             mock.patch.object(scheduler, '_expire', wraps=scheduler._expire) as expire:
            acts = scheduler.tick()

        expire.assert_not_called()
        self.assertTrue(quest_requests.status(tmp, rid)['ok'])
        self.assertEqual([a['action'] for a in acts], ['pause'])
        saved = scheduler.load_tasks(backlog)['old']
        self.assertEqual((saved['status'], saved['paused_reason']), ('paused', 'Paused by the owner'))
        self.assertNotIn('closed_as', saved)
        self.assertNotEqual(scheduler.decide(dict(snapshot, quests=scheduler._quests([saved])), CFG)['action'], 'expire')

    def test_tick_expires_then_starts_the_next_card(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        backlog = os.path.join(tmp, 'tasks.json')
        tasks = [{'id': 'old', 'status': 'todo', 'priority': 'P3', 'source': 'anti-whip', 'added': NOW - 9 * DAY}]
        tasks += [{'id': f'old{i}', 'status': 'todo', 'priority': 'P3', 'source': 'anti-whip', 'added': NOW - 8 * DAY}
                  for i in range(6)]                 # 7 cards are due: 5 expire in this round, the rest in the next one, and a card still starts
        tasks += [{'id': 'go', 'status': 'todo', 'priority': 'P1', 'grade': 'simple', 'source': 'arthur', 'added': NOW - DAY,
                   'contract': {'done_when': 'done', 'allowed_paths': ['file.py'], 'verify': 'test'}}]
        with open(backlog, 'w') as f:
            json.dump({'tasks': tasks}, f)
        os.chmod(backlog, 0o640)
        s = snap(scheduler._quests(tasks))
        started = {'id': 'go', 'action': 'start', 'step': 'build', 'reason': 'started'}
        import quest_runner
        with mock.patch.object(scheduler, '_state', side_effect=lambda n: os.path.join(tmp, n)), \
             mock.patch.object(scheduler, 'BACKLOG', backlog), mock.patch.object(scheduler, 'build_snapshot', return_value=s), \
             mock.patch.object(scheduler, 'load_config', return_value=CFG), \
             mock.patch.object(quest_runner, 'advance_all', return_value=[]), mock.patch.object(quest_runner, 'active', return_value=[]), \
             mock.patch.object(quest_runner, 'start', return_value=started) as start, \
             mock.patch.object(scheduler, 'adoptable', return_value=[]), mock.patch.object(scheduler, 'quota_gate', return_value=None):
            acts = scheduler.tick()
        start.assert_called_once_with(tasks[-1], CFG, NOW)
        self.assertEqual([(a['id'], a['action']) for a in acts],
                         [('old', 'expire')] + [(f'old{i}', 'expire') for i in range(4)] + [('go', 'start')])
        with open(backlog) as f:
            after = {t['id']: t for t in json.load(f)['tasks']}
        self.assertEqual(os.stat(backlog).st_mode & 0o777, 0o640)
        old = after['old']
        self.assertEqual((old['status'], old['closed_as'], old['closed_at']), ('done', 'expired', NOW))
        self.assertIn('排了 9 天沒開工(上限 7 天)', old['closed_reason'])
        self.assertEqual([after[f'old{i}']['status'] for i in (4, 5)], ['todo', 'todo'])
        with open(os.path.join(tmp, 'scheduler-actions.jsonl')) as f:
            rows = [json.loads(line) for line in f]
        self.assertEqual([(row['id'], row['action']) for row in rows], [(a['id'], a['action']) for a in acts])
        with open(os.path.join(tmp, 'quest-board.json')) as f:
            board = json.load(f)
        self.assertEqual(sorted(c['id'] for c in board['lanes']['dropped']), ['old'] + [f'old{i}' for i in range(4)])


class SchedulerShadow(unittest.TestCase):
    def test_load_quests_defaults(self):
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
            json.dump({'tasks': [{'id': 'a', 'status': 'todo'}, {'id': 'b', 'status': 'done', 'priority': 'P1', 'grade': 'simple'}]}, f)
        self.addCleanup(os.unlink, f.name)
        a, b = scheduler.load_quests(f.name)
        self.assertEqual((a['state'], a['priority'], a['grade']), ('queued', 'P2', 'dev'))
        self.assertEqual((b['state'], b['priority'], b['grade']), ('closed', 'P1', 'simple'))

    def test_tick_shadow_appends_one_row_only(self):
        s = snap([q('a')])
        log = os.path.join(os.environ['HOME'], 'shadow.jsonl')
        with mock.patch.object(scheduler, 'build_snapshot', return_value=s), mock.patch('builtins.print'):
            scheduler.tick_shadow(log)
            scheduler.tick_shadow(log)
        rows = [json.loads(x) for x in open(log)]
        self.assertEqual(len(rows), 2)
        for k in ('timestamp', 'cpu_psi_avg10', 'unmerged_count', 'shadow_action', 'quest_id', 'reason'):
            self.assertIn(k, rows[0])
        self.assertEqual((rows[0]['shadow_action'], rows[0]['quest_id']), ('start', 'a'))

    def _state(self):
        d = os.path.join(os.environ['HOME'], paths.DEFAULTS['STATE'][2:])
        os.makedirs(d, exist_ok=True)
        return d

    def _tree(self):
        out = {}
        for root, _, files in os.walk(os.environ['HOME']):
            for f in files:
                p = os.path.join(root, f)
                out[p] = (os.stat(p).st_mtime_ns, os.stat(p).st_size)
        return out

    def test_fix1_shadow_is_read_only(self):
        st = self._state()
        roster = {'checked_at': NOW - 30, 'agents': [
            {'agent': 'claude', 'ready': True, 'quota': {'windows': [{'name': 'week', 'used_pct': 40}]}},
            {'agent': 'codex', 'ready': True, 'quota': {'windows': [{'name': '5h', 'used_pct': 100}]}}]}
        with open(f'{st}/roster.json', 'w') as f:
            json.dump(roster, f)
        self.addCleanup(os.remove, f'{st}/roster.json')       # the test files of one run share this HOME
        log = f'{st}/shadow_decisions.jsonl'
        before = self._tree()
        lines0 = len(open(log).read().splitlines()) if os.path.exists(log) else 0   # other tests may have written to the same fake HOME
        real_run, calls = scheduler.subprocess.run, []
        def run(cmd, *a, **kw):
            calls.append(cmd)
            return real_run(cmd, *a, **kw)
        with mock.patch.object(scheduler, 'load_quests', return_value=[q('a')]), \
             mock.patch.object(scheduler.subprocess, 'run', side_effect=run), \
             mock.patch.object(scheduler.time, 'time', return_value=NOW), mock.patch('builtins.print'):
            row = scheduler.tick_shadow()
        self.assertFalse([c for c in calls if 'dispatch' in ' '.join(map(str, c))], calls)
        after = self._tree()
        changed = {p for p in after if before.get(p) != after[p]} | (set(before) - set(after))
        self.assertEqual(changed, {log})
        self.assertEqual(len(open(log).read().splitlines()), lines0 + 1)
        ok, _, at = scheduler.quota()
        self.assertEqual((ok, at), ({'claude': True, 'codex': False}, NOW - 30))
        self.assertIn('ready_to_merge', row['reason'])

    def test_fix4_running_merges_dispatch_active(self):
        import activity
        d = os.path.join(self._state(), 'dispatch-active')
        os.makedirs(d, exist_ok=True)
        pid = os.getpid()
        with open(f'{d}/{pid}.json', 'w') as f:
            json.dump({'id': 'j1', 'request': 'b', 'parent': None, 'start': activity.process_start(pid)}, f)
        with open(f'{d}/999999999.json', 'w') as f:
            f.write('not json')
        with open(f'{d}/junk.json', 'w') as f:
            f.write('{}')
        by_id = {'b': q('b', chain='C')}
        self.assertEqual(scheduler.dispatch_running(by_id), [{'id': 'b', 'chain': 'C'}])
        with mock.patch.object(scheduler, 'load_quests', return_value=[q('a'), q('b')]), \
             mock.patch.object(scheduler, 'unmerged_count', return_value=0):
            s = scheduler.build_snapshot(NOW)
        self.assertEqual([r['id'] for r in s['running']], ['b'])

    def test_unknown_command_refuses(self):
        with mock.patch('sys.stderr'):
            self.assertEqual(scheduler.main([]), 2)
            self.assertEqual(scheduler.main(['go']), 2)

    def test_tick_without_shadow_runs_live_tick(self):
        with mock.patch.object(scheduler, 'tick', return_value=[]) as t, mock.patch.object(scheduler, 'tick_shadow') as s:
            self.assertEqual(scheduler.main(['tick']), 0)
        t.assert_called_once(); s.assert_not_called()

    def test_config_phase2_keys(self):
        # the frozen settings (tests/fixtures/scheduler.json) have fixed values; test_shipped_config_shape covers the shipped file
        self.assertEqual((CFG['wip_live'], CFG['live_grades']), (1, ['simple', 'dev']))
        self.assertEqual((CFG['crew_default']['simple'], CFG['crew_default']['dev']), (['claude', 'sonnet'], ['claude', 'opus']))
        self.assertEqual(CFG['ladder']['max_diff'], {'simple': 200, 'dev': 400, 'heavy': 800})

    def test_shipped_config_shape(self):
        # the only place in tests/ that reads the shipped settings: it checks the shape, not the values, which the owner may change
        live = scheduler.load_config(f'{_util.CORE}/orchestration/scheduler.json')
        frozen = _util.fixture_config('scheduler.json', load=True)
        self.assertLessEqual(set(frozen), set(live))
        for key, value in frozen.items():
            self.assertIsInstance(live[key], type(value), key)
        self.assertIsInstance(live['wip_live'], int)
        self.assertGreaterEqual(live['wip_live'], 1)
        self.assertLessEqual(set(live['live_grades']), {'simple', 'dev', 'heavy', 'long'})


class Intake(unittest.TestCase):
    """What may enter the work list: P2 cards per source and day, a queue limit, none after 3 days without a closed P1; the rest become ideas."""
    NOW = 1_800_000_000

    def setUp(self):
        import tempfile
        self.ideas = os.path.join(tempfile.mkdtemp(), 'ideas.jsonl')

    def p2(self, src='heal', age=60, status='todo'):
        return {'id': f'{src}{age}{status}', 'priority': 'P2', 'source': src, 'status': status, 'added': self.NOW - age}

    def ask(self, card, tasks, cfg=CFG):
        return scheduler.admit(card, tasks, cfg, self.NOW, self.ideas)

    def ideas_rows(self):
        return [json.loads(l) for l in open(self.ideas)] if os.path.exists(self.ideas) else []

    def test_arthur_cards_and_non_p2_not_limited(self):
        full = [self.p2(age=i) for i in range(20)]
        for card in ({'priority': 'P2', 'source': 'arthur'}, {'priority': 'P2', 'source': 'request'},
                     {'priority': 'P1', 'source': 'heal'}, {'priority': 'P3', 'source': 'heal'}):
            self.assertTrue(self.ask(card, full)['admit'], card)
        self.assertEqual(self.ideas_rows(), [])

    def test_per_source_daily_limit_then_idea(self):
        card = {'priority': 'P2', 'source': 'heal', 'title': 'tidy x'}
        self.assertTrue(self.ask(card, [self.p2()])['admit'])
        r = self.ask(card, [self.p2(age=60), self.p2(age=120)])        # heal already has 2 today
        self.assertFalse(r['admit'])
        self.assertIn('p2_per_day 2', r['reason'])
        self.assertEqual([(x['source'], x['title']) for x in self.ideas_rows()], [('heal', 'tidy x')])
        self.assertTrue(self.ask(dict(card, source='improve'), [self.p2(age=60), self.p2(age=120)])['admit'])   # other sources are not affected
        self.assertTrue(self.ask(card, [self.p2(age=86400 * 2), self.p2(age=86400 * 3)])['admit'])              # cards of earlier days do not count

    def test_queue_cap(self):
        full = [self.p2(src=f's{i}', age=86400 * 3 + i) for i in range(15)]
        r = self.ask({'priority': 'P2', 'source': 'heal'}, full)
        self.assertFalse(r['admit'])
        self.assertIn('p2_cap 15', r['reason'])
        done = [self.p2(src=f's{i}', age=86400 * 3 + i, status='done') for i in range(15)]    # closed cards are not in the queue
        self.assertTrue(self.ask({'priority': 'P2', 'source': 'heal'}, done)['admit'])

    def test_p1_slump_zeroes_p2_quota(self):
        waiting = {'id': 'p1', 'priority': 'P1', 'status': 'todo', 'added': self.NOW - 86400 * 5}
        card = {'priority': 'P2', 'source': 'heal'}
        self.assertTrue(scheduler.p1_slump([waiting], self.NOW))
        r = self.ask(card, [waiting])
        self.assertFalse(r['admit'])
        self.assertIn('P1 has not gone live for 3 days', r['reason'])
        shipped = {'id': 'p1b', 'priority': 'P1', 'status': 'done', 'last_run': {'ts': self.NOW - 86400 * 2}}
        self.assertFalse(scheduler.p1_slump([waiting, shipped], self.NOW))
        self.assertTrue(self.ask(card, [waiting, shipped])['admit'])
        old = {'id': 'p1c', 'priority': 'P1', 'status': 'done', 'last_run': {'ts': self.NOW - 86400 * 4}}
        self.assertTrue(scheduler.p1_slump([waiting, old], self.NOW))
        self.assertFalse(scheduler.p1_slump([], self.NOW))               # no P1 waiting means nothing to deliver: not a slump
        self.assertFalse(scheduler.p1_slump([old], self.NOW))

    def test_unwritable_ideas_file_never_fails(self):
        r = scheduler.admit({'priority': 'P2', 'source': 'x'}, [self.p2(src='x'), self.p2(src='x', age=90)], CFG, self.NOW,
                            '/proc/nope/ideas.jsonl')
        self.assertFalse(r['admit'])


if __name__ == '__main__':
    unittest.main()

class BriefGate(unittest.TestCase):
    CUT = 1796515200 - 8 * 3600          # 2026-12-06 00:00 in Taipei
    C = {'done_when': 'x', 'allowed_paths': ['a.py'], 'verify': 'y'}

    def gate(self, added, brief=None, **cfg):
        t = {'id': 'b1', 'grade': 'simple', 'priority': 'P1', 'contract': self.C, 'added': added}
        if brief:
            t['brief'] = brief
        return scheduler.live_gate(t, {**CFG, 'brief_required_from': '2026-12-06', **cfg}, 0, set())

    def test_new_card_needs_brief_old_card_and_bad_config_do_not(self):
        self.assertEqual(self.gate(self.CUT), 'brief missing (needs what and see)')
        self.assertIsNone(self.gate(self.CUT, {'what': '做什麼', 'see': ['任務板']}))
        self.assertIsNone(self.gate(self.CUT - 1))
        self.assertIsNone(scheduler.live_gate({'id': 'b1', 'grade': 'simple', 'priority': 'P1', 'contract': self.C,
                                               'added': self.CUT}, CFG, 0, set()))
        self.assertIsNone(self.gate(self.CUT, brief_required_from='12/06'))
        self.assertIsNone(self.gate(self.CUT, brief_required_from=None))


class NightFixes(unittest.TestCase):
    """2026-12-04 second review: request-sourced quests never expire; stale per-vendor quota is not 'ok'."""
    def test_request_source_is_arthur(self):
        self.assertIn('request', scheduler.ARTHUR_SOURCES)

    def test_stale_vendor_quota_not_ok(self):
        import json, os, tempfile, time
        now = time.time()
        roster = {'checked_at': now, 'agents': [
            {'agent': 'claude', 'ready': True, 'quota': {'checked_at': now - 60, 'windows': [{'name': 'week', 'used_pct': 10}]}},
            {'agent': 'codex', 'ready': True, 'quota': {'checked_at': now - 7200, 'windows': [{'name': 'week', 'used_pct': 10}]}},
            {'agent': 'local', 'ready': True, 'quota': {}}]}
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, 'roster.json'); json.dump(roster, open(p, 'w'))
            ok, _, _ = scheduler.quota(p)
        self.assertTrue(ok['claude']); self.assertFalse(ok['codex']); self.assertTrue(ok['local'])


class DrainCount(unittest.TestCase):
    """The count for drain mode: only branches that can still merge by themselves (details in test_drain_mode); the older count_unmerged stays."""
    SINCE = scheduler.DRAIN_SINCE

    def test_since_is_taipei_midnight_of_dec_4(self):
        self.assertEqual(scheduler.taipei_hm(self.SINCE), '00:00')
        self.assertEqual(scheduler.taipei_hm(self.SINCE - 1), '23:59')
        self.assertEqual(time.strftime('%Y-%m-%d', time.gmtime(self.SINCE + 8 * 3600)), '2026-12-04')

    def test_old_branches_do_not_count_new_or_tracked_ones_do(self):
        rows = [('avalon/wt-00000001', self.SINCE - 10 * DAY), ('avalon/wt-00000002', self.SINCE - 1),
                ('avalon/wt-00000003', self.SINCE), ('avalon/wt-00000004', self.SINCE + DAY),
                ('avalon/wt-00000005', self.SINCE - 5 * DAY), ('avalon/wt-00000006', None)]
        self.assertEqual(scheduler.count_unmerged(rows, set()), 2)                     # only the two after the cut-off
        self.assertEqual(scheduler.count_unmerged(rows, {'wt-00000005'}), 3)           # old, but with a state file in quest-runs: counts
        self.assertEqual(scheduler.count_unmerged(rows, {'wt-00000006'}), 3)           # creation time unreadable, but a state file exists: counts
        self.assertEqual(scheduler.count_unmerged([], {'x'}), 0)

    def test_fourteen_old_branches_no_longer_keep_drain_mode_open(self):
        old = [(f'avalon/wt-{i:08x}', self.SINCE - (i + 1) * DAY) for i in range(14)]
        n = scheduler.count_unmerged(old, set())
        self.assertEqual(n, 0)
        d = scheduler.decide(snap([q('p2', 'P2'), q('p1', 'P1')], unmerged_count=n), CFG)
        self.assertEqual((d['action'], d['quest_id']), ('start', 'p1'))
        d = scheduler.decide(snap([q('p2', 'P2')], unmerged_count=n), CFG)
        self.assertEqual((d['action'], d['quest_id']), ('start', 'p2'))                # drain mode did not hold back the P2
        new = old + [(f'avalon/wt-n{i}', self.SINCE + i) for i in range(3)]            # 3 of the scheduler's own: the threshold is reached
        d = scheduler.decide(snap([q('p2', 'P2')], unmerged_count=scheduler.count_unmerged(new, set())), CFG)
        self.assertEqual(d['action'], 'noop')
        self.assertIn('drain mode', d['skipped']['p2'])
        self.assertEqual(scheduler.drain_branches(old, {}, {}, self.SINCE + 2 * DAY)[0], 0)      # new rule: no record and older than 48 hours: no

    def test_run_wts_reads_running_done_and_parked_state_files(self):
        with tempfile.TemporaryDirectory() as base:
            for sub, name, body in (('', 'a.json', {'wt': 'wt-aaaaaaaa'}), ('done', 'b.json', {'wt': 'wt-bbbbbbbb'}),
                                    ('parked', 'c.json', {'wt': 'wt-cccccccc'}), ('', 'd.json', {'wt': None}),
                                    ('', 'e.json', 'not-a-dict')):
                os.makedirs(os.path.join(base, sub), exist_ok=True)
                json.dump(body, open(os.path.join(base, sub, name), 'w'))
            open(os.path.join(base, 'broken.json'), 'w').write('{nope')
            open(os.path.join(base, 'note.txt'), 'w').write('x')
            self.assertEqual(scheduler.run_wts(base), {'wt-aaaaaaaa', 'wt-bbbbbbbb', 'wt-cccccccc'})
        self.assertEqual(scheduler.run_wts('/nonexistent/dir'), set())

    def git(self, out, rc=0):
        return mock.patch.object(scheduler.subprocess, 'run',
                                 return_value=scheduler.subprocess.CompletedProcess([], rc, out, ''))

    def test_unmerged_count_parses_git_output_and_never_raises(self):
        out = ''.join(f'refs/heads/avalon/wt-{suffix * 8}\n' for suffix in 'abc')
        log = f'refs/heads/avalon/wt-aaaaaaaa@{{{NOW - 3600}}}\nrefs/heads/avalon/wt-bbbbbbbb@{{{NOW - 3 * DAY}}}\n'
        with mock.patch.object(scheduler.subprocess, 'run', side_effect=lambda cmd, **_: scheduler.subprocess.CompletedProcess(cmd, 0, log if 'reflog' in cmd else out, '')):
            self.assertEqual(scheduler.unmerged_count({}, now=NOW), 0)                  # within 48 hours but not handed over: does not count
            self.assertEqual(scheduler.unmerged_count({}, now=NOW, adopt={'wt-aaaaaaaa'}), 1)
            excluded = {}
            self.assertEqual(scheduler.unmerged_count({'wt-cccccccc': ('', 'c')}, now=NOW, excluded=excluded), 1)   # no time field, but a state file
            self.assertEqual(excluded, {'no run record, older than 48h': 1, 'no run record, not handed over': 1})
        with self.git('', rc=1):
            self.assertEqual(scheduler.unmerged_count({}), 0)
        with mock.patch.object(scheduler.subprocess, 'run', side_effect=FileNotFoundError('git')):
            self.assertEqual(scheduler.unmerged_count(set()), 0)
        with mock.patch.object(scheduler.subprocess, 'run', side_effect=scheduler.subprocess.TimeoutExpired('git', 30)):
            self.assertEqual(scheduler.unmerged_count(set()), 0)



class LiveSlots(unittest.TestCase):
    """One slot per card from build to deploy, one per chain; tick, takeover and board all use live_slots (wip_live=2)."""
    CFG2 = dict(CFG, wip_live=2)

    def card(self, qid, **kw):
        return {'id': qid, 'title': qid, 'status': 'todo', 'priority': 'P1', 'grade': 'simple', 'source': 'arthur',
                'added': NOW - DAY, 'contract': {'done_when': 'x', 'allowed_paths': ['f.py'], 'verify': 'y'}, **kw}

    def tick(self, cards, steps, adopt=()):
        import quest_runner
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        os.makedirs(os.path.join(tmp, 'quest-runs'))
        for qid in steps:
            with open(os.path.join(tmp, 'quest-runs', f'{qid}.json'), 'w') as f:
                json.dump(self.record(qid, steps), f)
        tasks = {c['id']: c for c in cards}
        start = mock.Mock(side_effect=lambda t, *a: {'id': t['id'], 'action': 'start', 'step': 'build', 'reason': 'r'})
        with mock.patch.object(scheduler, '_state', side_effect=lambda n: os.path.join(tmp, n)), \
             mock.patch.object(scheduler, 'BACKLOG', os.path.join(tmp, 'tasks.json')), \
             mock.patch.object(scheduler, 'build_snapshot', return_value=snap(scheduler._quests(cards))), \
             mock.patch.object(scheduler, 'load_config', return_value=self.CFG2), \
             mock.patch.object(scheduler, 'load_tasks', return_value=tasks), \
             mock.patch.object(quest_runner, 'advance_all', return_value=[]), \
             mock.patch.object(quest_runner, 'active', return_value=list(steps)), \
             mock.patch.object(quest_runner, 'load', side_effect=lambda q: self.record(q, steps)), \
             mock.patch.object(quest_runner, 'start', start), \
             mock.patch.object(quest_runner, 'adopt', return_value={'id': 'c', 'action': 'adopt'}) as adopted, \
             mock.patch.object(scheduler, 'adoptable', return_value=list(adopt)), \
             mock.patch.object(scheduler, 'quota_gate', return_value=None):
            scheduler.tick()
        with open(os.path.join(tmp, 'quest-board.json')) as f:
            used = json.load(f)['slots']['used']
        shadow = os.path.join(tmp, 'shadow_decisions.jsonl')
        rows = [json.loads(l) for l in open(shadow)] if os.path.exists(shadow) else []
        return start, adopted, used, rows

    @staticmethod
    def record(qid, steps):
        step, rnd, *mode = steps[qid]       # the third item is final_mode, the mode of the final check
        return {'id': qid, 'step': step, 'round': rnd, 'history': [], **({'final_mode': mode[0]} if mode else {})}

    def test_review_final_holds_a_model_slot_and_keeps_new_cards_out(self):
        cards = [self.card('m', children=['k']), self.card('k', parent='m', status='done'), self.card('b'), self.card('c')]
        start, _, used, rows = self.tick(cards, {'m': ('final', 1, 'review'), 'b': ('build', 1)})
        start.assert_not_called()
        self.assertIn('live WIP full: 2/2', rows[-1]['reason'])
        self.assertEqual(used, 2)

    def test_cmd_final_uses_the_test_slot_not_a_model_slot(self):
        cards = [self.card('m', children=['k']), self.card('k', parent='m', status='done'), self.card('b'), self.card('c')]
        start, _, used, _ = self.tick(cards, {'m': ('final', 1, 'cmd'), 'b': ('build', 1)})
        self.assertEqual([c.args[0]['id'] for c in start.call_args_list], ['c'])
        self.assertEqual(scheduler.slot_step({'step': 'final', 'final_mode': 'cmd'}), scheduler.CPU_FINAL)
        self.assertEqual(scheduler.slot_step({'step': 'final'}), 'final')     # mode not known yet: count it as a model slot, to be safe

    def test_a_deploying_card_holds_a_slot(self):
        cards = [self.card('d'), self.card('b'), self.card('c')]
        start, _, used, rows = self.tick(cards, {'d': ('deploy', 1), 'b': ('build', 1)})
        start.assert_not_called()
        self.assertIn('live WIP full: 2/2', rows[-1]['reason'])
        self.assertEqual(used, 2)
        self.assertEqual(scheduler.live_slots([{'id': 'b'}], {'d': 'deploy', 'b': 'build', 'k': 'children', 'f': 'final', 'x': 'done',
                                                             'c': scheduler.CPU_FINAL}, {}), 3)     # review = model slot, command = test slot

    def test_b_review_fix_round_back_in_build_holds_a_slot(self):
        cards = [self.card('r'), self.card('t'), self.card('c')]
        start, _, used, rows = self.tick(cards, {'r': ('build', 2), 't': ('test', 1)})
        start.assert_not_called()
        self.assertIn('full: 2/2', rows[-1]['skipped']['c'])         # both are in `running`: decide's slot gate stops it first
        self.assertEqual(used, 2)

    def test_c_next_card_in_chain_starts_and_shares_the_deploying_slot(self):
        cards = [self.card('a', chain='X'), self.card('b', chain='X', after=['a'])]
        start, _, used, _ = self.tick(cards, {'a': ('deploy', 1)})
        self.assertEqual([c.args[0]['id'] for c in start.call_args_list], ['b'])
        self.assertEqual(used, 1)

    def test_e_adoption_waits_while_deploy_and_build_fill_the_slots(self):
        cards = [self.card('d'), self.card('b'), self.card('c')]
        _, adopted, used, _ = self.tick(cards, {'d': ('deploy', 1), 'b': ('build', 1)}, adopt=[(cards[2], 'wt-x', 'codex', 'm')])
        adopted.assert_not_called()
        self.assertEqual(used, 2)

    def test_a_full_slot_skips_an_unrelated_card_but_starts_the_chain_follower_behind_it(self):
        cards = [self.card('a', chain='X'), self.card('d'), self.card('c', priority='P1'), self.card('b', chain='X', after=['a'])]
        start, _, used, rows = self.tick(cards, {'a': ('deploy', 1), 'd': ('build', 1)})
        self.assertEqual([c.args[0]['id'] for c in start.call_args_list], ['b'])

    def test_e_adoption_skips_a_card_needing_a_new_slot_and_adopts_the_chain_follower(self):
        cards = [self.card('a', chain='X'), self.card('d'), self.card('c', priority='P2'), self.card('b', chain='X', after=['a'])]
        _, adopted, _, _ = self.tick(cards, {'a': ('deploy', 1), 'd': ('build', 1)},
                                     adopt=[(cards[2], 'wt-c', 'codex', 'm'), (cards[3], 'wt-b', 'codex', 'm')])
        self.assertEqual([c.args[0]['id'] for c in adopted.call_args_list], ['b'])
