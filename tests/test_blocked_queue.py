"""Blocked states (orchestration/rules/blocked.py): codes, event shape, seconds per code, no effect on rescue counts. Temporary state, offline."""
import _util  # noqa: F401  replaces HOME first
import io, json, os, shlex, shutil, subprocess, tempfile, unittest
from unittest import mock

import rescue, scheduler
from rules import blocked, queued
import quest_runner as qr
import test_quest_runner as T

NOW = 1796536800
SAMPLE = {'chain_parked': {'after': 'q1'}, 'chain_unmerged': {'after': 'q1'}, 'main_red': {'since': NOW},
          'quiet_window': {'until': '14:00'}, 'quota': {'vendor': 'claude', 'model': 'opus'}, 'deploy_lock': {'holder': 'q2'},
          'goal_off': {'goal': 'g1'}, 'goal_budget': {'goal': 'g1', 'spent': 5, 'budget': 5}, 'start_denied': {'rule_id': 'r1'},
          'scope_held': {'holder': 'q3', 'path': 'hub-web/quest.html'}, 'environment': {}}


def setUpModule():         # its own quiet hours, independent of this machine's environment settings
    unittest.enterModuleContext(mock.patch.object(scheduler, 'quiet_window', return_value=('22:30', '01:15')))


class BlockedQueue(unittest.TestCase):
    def setUp(self):
        self.state = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {'AVALON_STATE': self.state}))

    def lines(self):
        with open(blocked.path(self.state)) as f:
            return [json.loads(x) for x in f]

    def test_catalogue_is_exact(self):
        self.assertEqual(set(blocked.CODES), set(SAMPLE))
        legacy = {code for _, code in scheduler.BLOCK_CODES}
        for old, new in blocked.LEGACY.items():
            self.assertIn(old, legacy)
            self.assertIn(new, blocked.CODES)
        self.assertIn('quota', legacy & set(blocked.CODES))

    def test_each_code_marks_and_clears(self):
        for i, (code, params) in enumerate(SAMPLE.items()):
            rec = {'id': f'c{i}', 'step': 'build'}
            ev = blocked.mark(rec, code, params, NOW, self.state)
            self.assertEqual(ev, {'event': 'blocked', 'who': 'system', 'rule': code, 'params': params, 'ts': NOW,
                                  'step': 'build', 'card': f'c{i}'})
            self.assertEqual(rec['blocked_by'], {'code': code, 'params': params, 'since': NOW})
            out = blocked.clear(rec, NOW + 60, self.state)
            self.assertEqual((out['event'], out['rule'], out['ts']), ('unblocked', code, NOW + 60))
            self.assertNotIn('blocked_by', rec)
            self.assertEqual(rec['blocked_seconds'], {code: 60})
            self.assertEqual(rec['history'], [ev, out])
        self.assertEqual(len(self.lines()), 2 * len(SAMPLE))
        self.assertEqual(set(blocked.EVENTS), {e['event'] for e in self.lines()})

    def test_rejects_unknown_code_and_param(self):
        with self.assertRaises(ValueError):
            blocked.mark({}, 'nope', {}, NOW, self.state)
        with self.assertRaises(ValueError):
            blocked.mark({}, 'quota', {'goal': 'x'}, NOW, self.state)

    def test_queued_card_uses_status_as_step(self):
        card = {'id': 'q9', 'status': 'todo'}
        self.assertEqual(blocked.mark(card, 'goal_off', {'goal': 'g'}, NOW, self.state)['step'], 'todo')

    def test_same_mark_is_noop_and_switch_accounts(self):
        rec = {'id': 'a', 'step': 'test'}
        blocked.mark(rec, 'main_red', {}, NOW, self.state)
        self.assertIsNone(blocked.mark(rec, 'main_red', {}, NOW + 5, self.state))
        blocked.mark(rec, 'quota', {'vendor': 'claude'}, NOW + 100, self.state)
        self.assertEqual(rec['blocked_seconds'], {'main_red': 100})
        self.assertEqual([e['event'] for e in rec['history']], ['blocked', 'unblocked', 'blocked'])
        self.assertIsNone(blocked.clear({'id': 'b'}, NOW, self.state))

    def test_history_is_capped_jsonl_keeps_all(self):
        rec = {'id': 'a', 'status': 'todo', 'history': [{'event': 'created', 'ts': 1}]}
        for i in range(50):   # a waiting card whose reason changes every round
            blocked.mark(rec, 'quota' if i % 2 else 'quiet_window', {}, NOW + i, self.state)
        ours = [h for h in rec['history'] if h.get('event') in blocked.EVENTS]
        self.assertEqual(len(ours), blocked.HISTORY_KEEP)
        self.assertEqual(rec['history'][0]['event'], 'created')      # other events stay as they are
        self.assertEqual(ours[-1]['ts'], NOW + 49)
        self.assertEqual(len(blocked.read(self.state)), 99)            # 50 marks + 49 clears
        self.assertEqual(sum(rec['blocked_seconds'].values()), 49)

    def test_summary_per_code(self):
        a, b = {'id': 'a'}, {'id': 'b'}
        blocked.mark(a, 'main_red', {}, NOW, self.state)
        blocked.mark(b, 'main_red', {}, NOW + 10, self.state)
        blocked.clear(a, NOW + 30, self.state)
        blocked.mark(a, 'deploy_lock', {'holder': 'x'}, NOW + 40, self.state)
        s = blocked.summary(NOW + 100, self.state)
        self.assertEqual(s['main_red'], 30 + 90)
        self.assertEqual(s['deploy_lock'], 60)
        self.assertEqual(s['quota'], 0)
        self.assertEqual(blocked.summary(NOW + 100, self.state, since=NOW + 50)['main_red'], 50)

    def test_rescue_counters_ignore_blocked_events(self):
        park = {'ts': NOW, 'step': 'parked', 'round': 2, 'event': 'park', 'detail': 'parked at round 2: tests failed'}
        st = {'id': 'r1', 'step': 'parked', 'round': 2, 'history': [park, {'ts': NOW + 1, 'event': 'rescue', 'step': 'test'}]}
        before = (rescue.last_park(st), len(rescue._events(st, 'rescue')), rescue.classify(st), st['round'])
        for i, (code, params) in enumerate(SAMPLE.items()):
            blocked.mark(st, code, params, NOW + 10 + i, self.state)
        blocked.clear(st, NOW + 99, self.state)
        after = (rescue.last_park(st), len(rescue._events(st, 'rescue')), rescue.classify(st), st['round'])
        self.assertEqual(before, after)
        self.assertEqual(rescue._reparked([st], NOW + 200, 0), 0)

    def _rescued(self, n):
        park = {'ts': NOW, 'step': 'parked', 'round': 2, 'event': 'park', 'detail': 'parked at round 2: tests failed'}
        hist = [dict(park, ts=NOW - 100 * (i + 1), detail=f'earlier park {i}') for i in range(n)] + [{'ts': NOW - 50 + i, 'event': 'rescue', 'step': 'test'} for i in range(n)]
        st = {'id': 'r1', 'step': 'parked', 'round': 2, 'history': hist + [park]}
        for i, (code, params) in enumerate(SAMPLE.items()):    # real blocked events (each code marked once, then cleared) after the park
            blocked.mark(st, code, params, NOW + 10 + i, self.state)
        blocked.clear(st, NOW + 99, self.state)
        self.assertTrue([h for h in st['history'] if h.get('event') == 'blocked'])
        return st

    def test_rescue_per_card_cap_with_blocked_events(self):
        """Limit per card: blocked events do not count as rescues; only MAX_PER_CARD real rescues stop it."""
        task = {'id': 'r1', 'title': 't', 'contract': {}}
        full = rescue.evaluate(self._rescued(rescue.MAX_PER_CARD), task, NOW + 200, rescue.MAX_PER_DAY, {}, {}, {})
        self.assertEqual((full['used'], full.get('final')), (rescue.MAX_PER_CARD, True))
        self.assertIn(f'already rescued {rescue.MAX_PER_CARD}/{rescue.MAX_PER_CARD}', full['reason'])
        st = self._rescued(rescue.MAX_PER_CARD - 1)
        left = rescue.evaluate(st, task, NOW + 200, rescue.MAX_PER_DAY, {}, {}, {})
        self.assertEqual(left['used'], rescue.MAX_PER_CARD - 1)
        self.assertNotIn('already rescued', left['reason'])
        self.assertIn('daily limit reached', left['reason'])     # reaches the next gate (daily limit), so the limit per card did not stop it

    def test_rescue_daily_cap_with_blocked_events(self):
        """The daily limit reads only the rescue count (rst); blocked events of a card do not add to it."""
        day = scheduler._tpe_day(NOW + 200)
        st, task = self._rescued(0), {'id': 'r1', 'title': 't', 'contract': {}}
        self.assertEqual(rescue._today({'day': day, 'count': rescue.MAX_PER_DAY - 1}, NOW + 200), rescue.MAX_PER_DAY - 1)
        self.assertEqual(rescue._today({'day': day, 'count': rescue.MAX_PER_DAY}, NOW + 200), rescue.MAX_PER_DAY)
        rst = {'day': day, 'count': rescue.MAX_PER_DAY}
        out = rescue.evaluate(st, task, NOW + 200, rescue._today(rst, NOW + 200), rst, {}, {})
        self.assertEqual((out['will'], out['used']), (False, 0))
        self.assertIn(f'daily limit reached ({rescue.MAX_PER_DAY}/{rescue.MAX_PER_DAY})', out['reason'])
        with mock.patch.object(rescue, 'main_advanced', return_value=(False, 'main has not moved')), \
             mock.patch.object(rescue, '_git', return_value=mock.Mock(stdout='')):
            out = rescue.evaluate(st, task, NOW + 200, rescue.MAX_PER_DAY - 1, rst, {}, {})
        self.assertNotIn('daily limit', out['reason'])

    def test_blocked_events_after_test_timeout_keep_timeout_decision(self):
        st = {'id': 't1', 'step': 'test', 'round': 2, 'pid': None, 'cpu_wait': NOW,
              'history': [{'ts': NOW, 'step': 'test', 'round': 2, 'event': 'test-timeout', 'detail': 'suite hit the time cap'}]}
        self.assertTrue(qr.tt_pending(st))
        blocked.mark(st, 'main_red', {'since': NOW}, NOW + 5, self.state)
        blocked.clear(st, NOW + 9, self.state)
        self.assertEqual([h['event'] for h in st['history']], ['test-timeout', 'blocked', 'unblocked'])
        self.assertTrue(qr.tt_pending(st))
        st['history'].append({'ts': NOW + 20, 'step': 'test', 'round': 2, 'event': 'test-start'})
        self.assertFalse(qr.tt_pending(st))                       # a different event after it keeps its meaning: no longer waiting for a rerun


class QueuedMarks(unittest.TestCase):
    """scheduler.tick turns a waiting card's gate reason into blocked_by and clears it later; cards that wait for the owner are left alone."""
    def setUp(self):
        self.state = self.enterContext(tempfile.TemporaryDirectory())
        self.backlog = os.path.join(self.state, 'tasks.json')
        self.enterContext(mock.patch.object(scheduler, 'BACKLOG', self.backlog))

    def save(self, tasks):
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': tasks}, f)

    def load(self):
        with open(self.backlog) as f:
            return {t['id']: t for t in json.load(f)['tasks']}

    def test_each_queued_reason_maps_to_a_code(self):
        crew = {'contract': {'crew': ['claude', 'opus']}}
        cases = [
            ('chain c1: waiting on q1 to merge (now parked)', {}, ('chain_parked', {'after': 'q1'})),
            ('waiting on q1 to merge (now queued)', {}, ('chain_unmerged', {'after': 'q1'})),
            ('Waits behind h1 in this chain', {}, ('chain_unmerged', {'after': 'h1'})),
            ('chain c1 is already running in a slot (one card at a time)', {}, ('chain_unmerged', {'after': 'r1'})),
            ('Taipei 23:00 is inside the 22:30–01:15 trading window', {}, ('quiet_window', {'until': '01:15'})),
            ('quota gate: claude 5h left 3% < 10%', crew, ('quota', {'vendor': 'claude', 'model': 'opus'})),
            ('no provider has quota to dispatch', {}, ('quota', {})),
            ('goal g1 is switched off (owner); its quests wait', {}, ('goal_off', {'goal': 'g1'})),
            ('all goals are switched off; g1 waits', {}, ('goal_off', {'goal': 'g1'})),
            ('goal g1 is switched off (budget); its quests wait', {}, ('goal_budget', {'goal': 'g1'})),
            ('slots full: 2/2 in use', {}, ('start_denied', {'rule_id': 'slots'})),
            ('live WIP full: 1/1 running', {}, ('start_denied', {'rule_id': 'live_wip'})),
            ('Waiting for the scheduler to select this QUEST', {}, None),
            ('quota data is 900s old (> 600s); not deciding on stale data', {}, None),
        ]
        for why, task, want in cases:
            with self.subTest(why=why):
                self.assertEqual(queued.queued_block(why, task, [{'id': 'r1', 'chain': 'c1'}]), want)
        for code, _ in (w for _, _, w in cases if w):
            self.assertIn(code, blocked.CODES)

    def test_mark_clear_on_start_and_owner_paused_untouched(self):
        held = {'id': 'own', 'status': 'paused', 'paused': True, 'paused_reason': 'Paused by Arthur',
                'blocked_by': {'code': 'quota', 'params': {}, 'since': NOW - 50}}
        confirm = {'id': 'cf', 'status': 'review'}
        self.save([{'id': 'a', 'status': 'todo'}, {'id': 'b', 'status': 'todo'}, {'id': 'go', 'status': 'todo'}, held, confirm])
        verdicts = {'a': 'goal g1 is switched off (owner); its quests wait', 'b': 'slots full: 1/1 in use',
                    'go': 'live WIP full: 1/1 running', 'own': 'slots full: 1/1 in use', 'cf': 'slots full: 1/1 in use'}
        self.assertEqual(queued.mark_queue(verdicts, set(), NOW, state=self.state), 3)
        t = self.load()
        self.assertEqual(t['a']['blocked_by'], {'code': 'goal_off', 'params': {'goal': 'g1'}, 'since': NOW})
        self.assertEqual(t['own'], held)
        self.assertEqual(t['cf'], confirm)
        verdicts = {'a': 'goal g1 is switched off (owner); its quests wait', 'b': 'Waiting for the scheduler to select this QUEST'}
        self.assertEqual(queued.mark_queue(verdicts, {'go'}, NOW + 60, state=self.state), 2)
        t = self.load()
        self.assertEqual(t['a']['blocked_by']['since'], NOW)        # same reason: not marked again
        for cid, code in (('b', 'start_denied'), ('go', 'start_denied')):
            self.assertNotIn('blocked_by', t[cid])
            self.assertEqual(t[cid]['blocked_seconds'], {code: 60})
            self.assertEqual([e['event'] for e in t[cid]['history']], ['blocked', 'unblocked'])
        self.assertEqual(blocked.summary(NOW + 60, self.state)['goal_off'], 60)
        self.assertEqual(queued.mark_queue(verdicts, set(), NOW + 70, state=self.state), 0)

    def test_clears_cards_started_outside_decide(self):
        b = lambda: {'code': 'quota', 'params': {}, 'since': NOW - 30}
        held = {'id': 'own', 'status': 'todo', 'paused_reason': 'Paused by Arthur', 'blocked_by': b()}
        confirm = {'id': 'cf', 'status': 'review', 'blocked_by': b()}
        self.save([{'id': 'man', 'status': 'todo', 'blocked_by': b()}, {'id': 'st', 'status': 'running', 'blocked_by': b()},
                   held, confirm])
        running = [{'id': 'man', 'chain': None}, {'id': 'own'}, {'id': 'cf'}]    # started by hand, by dispatch or by takeover: not in `started`
        self.assertEqual(queued.mark_queue({}, set(), NOW, running, state=self.state), 2)
        t = self.load()
        for cid in ('man', 'st'):
            self.assertNotIn('blocked_by', t[cid])
            self.assertEqual(t[cid]['blocked_seconds'], {'quota': 30})
        self.assertEqual(t['own'], held)
        self.assertEqual(t['cf'], confirm)

    def test_tick_clears_card_running_from_earlier_start(self):
        import quest_runner
        import test_scheduler as ts
        contract = {'done_when': 'done', 'allowed_paths': ['file.py'], 'verify': 'test'}
        man = {'id': 'man', 'status': 'todo', 'priority': 'P1', 'grade': 'simple', 'source': 'arthur', 'added': ts.NOW - ts.DAY,
               'contract': contract, 'blocked_by': {'code': 'quota', 'params': {}, 'since': ts.NOW - 100}}
        self.save([man])
        s = ts.snap(scheduler._quests([man]))
        with mock.patch.object(scheduler, '_state', side_effect=lambda n: os.path.join(self.state, n)), \
             mock.patch.object(scheduler, 'build_snapshot', return_value=s), \
             mock.patch.object(scheduler, 'load_config', return_value=ts.CFG), \
             mock.patch.object(quest_runner, 'advance_all', return_value=[]), \
             mock.patch.object(quest_runner, 'active', return_value=['man']), \
             mock.patch.object(quest_runner, 'load', return_value={'id': 'man', 'step': 'build'}), \
             mock.patch.object(quest_runner, '_changed_names', return_value=[]), \
             mock.patch.object(quest_runner, 'start') as start, \
             mock.patch.object(scheduler, 'adoptable', return_value=[]), mock.patch.object(scheduler, 'quota_gate', return_value=None):
            scheduler.tick()
        start.assert_not_called()
        t = self.load()
        self.assertNotIn('blocked_by', t['man'])
        self.assertEqual(t['man']['blocked_seconds'], {'quota': 100})

    def test_tick_marks_waiting_card_and_clears_started(self):
        import quest_runner
        import test_scheduler as ts
        contract = {'done_when': 'done', 'allowed_paths': ['file.py'], 'verify': 'test'}
        go = {'id': 'go', 'status': 'todo', 'priority': 'P1', 'grade': 'simple', 'source': 'arthur', 'added': ts.NOW - ts.DAY,
              'contract': contract, 'blocked_by': {'code': 'quota', 'params': {}, 'since': ts.NOW - 100}}
        nxt = dict(go, id='nxt', after=['go'], added=ts.NOW - ts.DAY + 1)
        del nxt['blocked_by']
        self.save([go, nxt])
        s = ts.snap(scheduler._quests([go, nxt]))
        with mock.patch.object(scheduler, '_state', side_effect=lambda n: os.path.join(self.state, n)), \
             mock.patch.object(scheduler, 'build_snapshot', return_value=s), \
             mock.patch.object(scheduler, 'load_config', return_value=ts.CFG), \
             mock.patch.object(quest_runner, 'advance_all', return_value=[]), mock.patch.object(quest_runner, 'active', return_value=[]), \
             mock.patch.object(quest_runner, 'start', return_value={'id': 'go', 'action': 'start', 'step': 'build'}), \
             mock.patch.object(scheduler, 'adoptable', return_value=[]), mock.patch.object(scheduler, 'quota_gate', return_value=None):
            scheduler.tick()
        t = self.load()
        self.assertNotIn('blocked_by', t['go'])
        self.assertEqual(t['go']['blocked_seconds'], {'quota': 100})
        self.assertEqual(t['nxt']['blocked_by'], {'code': 'chain_unmerged', 'params': {'after': 'go'}, 'since': ts.NOW})


    def test_parked_predecessor_yields_chain_parked_even_when_slots_full_or_gone_from_snapshot(self):
        import test_scheduler as ts
        running = [ts.q('r1', state='running'), ts.q('r2', state='running')]
        f = ts.q('f', after=['p'], chain='C')
        for quests, extra in (([ts.q('p', state='parked', chain='C')], {}), ([], {'parked_now': {'p'}})):
            s = ts.snap(running + quests + [f], running=['r1', 'r2'], **extra)
            why = dict(scheduler.queue_reasons(s, ts.CFG, {i: {'id': i} for i in ('r1', 'r2', 'p', 'f')}))['f']
            self.assertEqual(queued.queued_block(why), ('chain_parked', {'after': 'p'}), why)
        s = ts.snap(running + [f], running=['r1', 'r2'])                  # parking unknown: still reported as slots full
        self.assertIn('slots full', scheduler.decide(s, ts.CFG)['skipped']['f'])

    def test_started_unmerged_predecessor_yields_chain_unmerged_even_when_slots_full(self):
        """A rescued predecessor gave up its slot and other cards fill both: the follower is marked chain_unmerged, not start_denied slots."""
        import test_scheduler as ts
        running = [ts.q('r1', state='running'), ts.q('r2', state='running')]
        s = ts.snap(running + [ts.q('p', state='running', chain='C'), ts.q('f', after=['p'], chain='D')], running=['r1', 'r2'])
        why = dict(scheduler.queue_reasons(s, ts.CFG, {i: {'id': i} for i in ('r1', 'r2', 'p', 'f')}))['f']
        self.assertEqual(queued.queued_block(why), ('chain_unmerged', {'after': 'p'}), why)

    def tick_with(self, tasks, acts, running=()):
        import quest_runner
        import test_scheduler as ts
        self.save(tasks)
        s = ts.snap(scheduler._quests(tasks), running=running)
        with mock.patch.object(scheduler, '_state', side_effect=lambda n: os.path.join(self.state, n)), \
             mock.patch.object(scheduler, 'build_snapshot', return_value=s), \
             mock.patch.object(scheduler, 'load_config', return_value=ts.CFG), \
             mock.patch.object(quest_runner, 'advance_all', return_value=acts), \
             mock.patch.object(quest_runner, 'active', return_value=list(running)), \
             mock.patch.object(quest_runner, 'load', side_effect=lambda i: {'id': i, 'step': 'build'}), \
             mock.patch.object(quest_runner, '_changed_names', return_value=[]), \
             mock.patch.object(quest_runner, 'park_followers', side_effect=AssertionError('tick must not park followers')), \
             mock.patch.object(quest_runner, 'start', side_effect=lambda t, *a: {'id': t['id'], 'action': 'start', 'step': 'build'}) as start, \
             mock.patch.object(scheduler, 'adoptable', return_value=[]), mock.patch.object(scheduler, 'quota_gate', return_value=None):
            scheduler.tick()
        return start

    def test_tick_keeps_queued_follower_of_parked_card_blocked_then_starts_it_after_merge(self):
        import test_scheduler as ts
        card = lambda i, **kw: {'id': i, 'status': 'todo', 'priority': 'P1', 'grade': 'simple', 'source': 'arthur', 'chain': 'C',
                                'added': ts.NOW - ts.DAY, 'contract': {'done_when': 'd', 'allowed_paths': [f'{i}.py'], 'verify': 't'}, **kw}
        busy = [card('r1', chain=None), card('r2', chain=None)]
        p, f = card('p', status='paused', paused_reason='tests failed'), card('f', after=['p'], added=ts.NOW - ts.DAY + 1)
        start = self.tick_with(busy + [p, f], [{'id': 'p', 'action': 'park', 'step': 'parked', 'reason': 'tests failed'}],
                               running=('r1', 'r2'))                         # parked in this very round, and the slots are full
        start.assert_not_called()
        t = self.load()
        self.assertEqual((t['f']['status'], t['f']['blocked_by']), ('todo', {'code': 'chain_parked', 'params': {'after': 'p'}, 'since': ts.NOW}))
        old = card('old', chain='D', after=['p'], added=ts.NOW - ts.DAY + 2, status='paused', paused_reason='chain predecessor p parked')   # old way
        p.update(status='done', closed_as='done')                            # merged, so it starts by itself
        start = self.tick_with([p, dict(f, blocked_by=t['f']['blocked_by']), old], [])
        self.assertEqual([c.args[0]['id'] for c in start.call_args_list], ['f'])
        t = self.load()
        self.assertNotIn('blocked_by', t['f'])
        self.assertEqual(t['old']['status'], 'todo')                         # chain_unpause still releases it
        self.assertNotIn('paused_reason', t['old'])


class MothershipDeadlock(unittest.TestCase):
    """Three motherships in children, two child cards held by quiet hours: the children start later within the limit; a mothership takes no slot."""
    CFG = {'wip_live': 2, 'p0_extra_slots': 1}

    def setUp(self):
        moms = {'m1': 'P0', 'm2': 'P1', 'm3': 'P1'}
        self.tasks = {m: {'id': m, 'status': 'running', 'priority': p, 'children': [f'{m}c']} for m, p in moms.items()}
        self.tasks.update({f'{m}c': {'id': f'{m}c', 'status': 'running', 'priority': p, 'parent': m} for m, p in moms.items()})
        self.runs = {m: {'id': m, 'step': 'children'} for m in moms}
        self.runs.update({k: {'id': k, 'step': 'build', 'resume_step': 'build', 'blocked_by': {'code': 'quiet_window'}}
                          for k in ('m1c', 'm2c', 'm3c')})
        qr = __import__('quest_runner')
        self.enterContext(mock.patch.object(qr, 'active', side_effect=lambda: list(self.runs)))
        self.enterContext(mock.patch.object(qr, 'load', side_effect=lambda r: self.runs.get(r)))
        # every running card is in the snapshot's `running`, motherships included
        self.snap = {'running': [{'id': k} for k in self.tasks]}

    def room(self, qid):
        from rules import resume
        return resume.room(self.runs[qid], self.snap, self.CFG, self.tasks)

    def resume(self, qid):
        self.runs[qid] = {'id': qid, 'step': 'build'}

    def test_blocked_children_resume_within_cap_after_quiet_window(self):
        steps = {r: scheduler.slot_step(self.runs[r]) for r in self.runs}
        self.assertEqual(scheduler.live_slots(self.snap['running'], steps, self.tasks), 0)    # motherships take no slot of their own
        self.assertTrue(self.room('m1c'))              # P0:0 < 3
        self.resume('m1c')
        self.assertTrue(self.room('m2c'))              # P1:1 < 2
        self.resume('m2c')
        self.assertFalse(self.room('m3c'))             # the limit still holds: 2 are running, the third P1 waits
        steps = {r: scheduler.slot_step(self.runs[r]) for r in self.runs}
        self.assertEqual(scheduler.live_slots(self.snap['running'], steps, self.tasks), 2)

    def test_mothership_in_children_holds_no_slot_but_other_steps_still_do(self):
        running = [{'id': 'm'}, {'id': 'b'}, {'id': 'job'}]
        self.assertEqual(set(scheduler.live_occupants(running, {'m': 'children', 'b': 'build'}, {})),
                         {('quest', 'b'), ('quest', 'job')})
        self.assertEqual(len(scheduler.live_occupants(running, {'m': 'final', 'b': 'build'}, {})), 3)


class RunningBlocked(__import__('test_quest_runner').Base):
    """A running card blocked by quota or a goal goes back to the queue: not parked, no slot, resumes at the same step (quest_runner._block)."""
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(qr_mod(), 'stop', return_value=True))

    def blocked_build(self, now):
        from test_quest_runner import task
        from test_quota_not_failure import PAUSED
        qr = qr_mod()
        qr.start(task(), self.cfg, now)
        self.finish('t1', 1, f'partial\n\nworktree:wt-1234abcd(路徑 /tmp/wtpath,分支 avalon/wt-1234abcd)' + PAUSED)
        return self.step(quota={'claude': False}, now=now + 60)

    def occupants(self):
        qr = qr_mod()
        steps = {r: scheduler.slot_step(qr.load(r)) for r in qr.active()}
        return scheduler.live_occupants([{'id': r} for r in steps], steps, {})

    def test_quota_block_holds_no_slot_and_resumes_at_stopped_step(self):
        from test_quota_not_failure import roster
        qr = qr_mod()
        a = self.blocked_build(NOW)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['resume_step'], st['round'], st['wt'], st['pid']), ('wait', 'build', 'build', 1, 'wt-1234abcd', None))
        self.assertEqual(st['blocked_by']['code'], 'quota')
        self.assertEqual(self.occupants(), {})                      # holds no slot
        self.assertFalse(os.path.exists(os.path.join(qr.state_dir('parked'), 't1.json')))
        # quota is back but no slot is free: keep waiting; a slot is free: resume in build with the same work copy
        roster(claude=NOW + 100)
        st = qr.load('t1')
        qr.ROOM = lambda s: False
        try:
            self.assertEqual((qr.advance(st, __import__('test_quest_runner').task(), self.cfg, {'claude': True}, NOW + 200)['action'],
                              len(self.launches)), ('wait', 1))
        finally:
            qr.ROOM = None
        a = self.step(quota={'claude': True}, now=NOW + 300)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['round'], len(self.launches)), ('advance', 'build', 1, 2))
        self.assertIn('--use-worktree wt-1234abcd', self.launches[-1]['sh'])
        self.assertNotIn('blocked_by', st)
        self.assertNotIn('resume_step', st)
        self.assertEqual(st['blocked_seconds'], {'quota': 240})
        self.assertEqual(list(self.occupants()), [('quest', 't1')])   # holds a slot again after the return
        self.assertFalse([h for h in st['history'] if h.get('event') in ('park', 'rescue', 'retry')])   # counts neither as a round nor as a rescue

    def test_26_hour_quota_wait_stays_in_queue(self):
        from test_quota_not_failure import roster
        qr = qr_mod()
        self.blocked_build(NOW)
        a = self.step(quota={'claude': False}, now=NOW + 60 + 30 * 3600)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['blocked_by']['code']), ('wait', 'build', 'quota'))
        self.assertFalse(os.path.exists(os.path.join(qr.state_dir('parked'), 't1.json')))
        self.assertNotEqual(self.backlog_task().get('status'), 'paused')
        roster(claude=NOW + 31 * 3600)
        a = self.step(quota={'claude': True}, now=NOW + 32 * 3600)
        self.assertEqual((a['action'], qr.load('t1')['step'], len(self.launches)), ('advance', 'build', 2))

    def test_goal_switched_off_stops_running_step_and_resumes(self):
        import goals
        qr = qr_mod()
        self.built()
        self.finish('t1', 0, 'OK\n')
        self.step(quota={'codex': True}, now=NOW + 100)              # enter review, with a reviewer running
        st = qr.load('t1')
        self.assertEqual((st['step'], bool(st['pid'])), ('review', True))
        os.remove(st['log'] + '.rc') if os.path.exists(st['log'] + '.rc') else None
        n = len(self.launches)
        held = ('goal g1 is switched off (budget); its quests wait', {'goal': 'g1', 'switch': 'goal', 'reason': 'budget'})
        with mock.patch.object(goals, 'hold', return_value=held):
            a = self.step(quota={'codex': True}, now=NOW + 200)
            self.assertEqual(self.step(quota={'codex': True}, now=NOW + 260)['action'], 'wait')
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['resume_step'], st['blocked_by']['code'], st['blocked_by']['params']),
                         ('wait', 'review', 'review', 'goal_budget', {'goal': 'g1'}))
        qr.stop.assert_called()
        self.assertEqual(self.occupants(), {})
        with mock.patch.object(goals, 'hold', return_value=None):
            a = self.step(quota={'codex': True}, now=NOW + 400)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['round'], len(self.launches)), ('advance', 'review', 1, n + 1))
        self.assertIn('--kind review', self.launches[-1]['sh'])
        self.assertEqual(st['blocked_seconds'], {'goal_budget': 200})

    def test_third_return_to_slot_parks_with_cause_flapping(self):
        from test_quota_not_failure import roster
        qr = qr_mod()
        self.blocked_build(NOW)
        with open(blocked.path(), 'a') as f:    # it has already gone back and forth twice
            f.writelines(json.dumps(e) + '\n' for e in trips(2, card='t1', start=NOW - 1800))
        roster(claude=NOW + 100)
        a = self.step(quota={'claude': True}, now=NOW + 300)
        self.assertEqual((a['action'], a.get('cause')), ('park', 'flapping'))
        self.assertIn('flapping', a['reason'])
        self.assertTrue(os.path.exists(os.path.join(qr.state_dir('parked'), 't1.json')))

    def test_return_reblocked_by_quiet_window_is_not_a_trip(self):
        from rules import flapping, outside
        from test_quota_not_failure import roster
        qr = qr_mod()
        self.blocked_build(NOW)
        with open(blocked.path(), 'a') as f:
            f.writelines(json.dumps(e) + '\n' for e in trips(2, card='t1', start=NOW - 1800))
        roster(claude=NOW + 100)
        self.addCleanup(setattr, qr, 'OUTSIDE', None)
        qr.OUTSIDE = outside.Outside({'taipei_hm': '23:00', 'now': NOW}, {}, {}, [])   # quota is back, quiet hours are not over: back to the queue
        a = self.step(quota={'claude': True}, now=NOW + 300)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['blocked_by']['code']), ('wait', 'quiet_window'))
        self.assertEqual(flapping.round_trips('t1', NOW + 300), 2)


class OutsideBlocked(__import__('test_quest_runner').Base):
    """Red main, deploy lock, quiet hours, refusing start rule: back to the queue, resume at the same step. A card's own failure still parks."""
    def setUp(self):
        super().setUp()
        qr = qr_mod()
        self.addCleanup(setattr, qr, 'OUTSIDE', None)
        self.addCleanup(setattr, qr, 'ROOM', None)

    def outside(self, hm='12:00', cfg=None, tasks=None, specs=()):
        from rules import outside
        qr_mod().OUTSIDE = outside.Outside({'taipei_hm': hm, 'now': NOW}, cfg or {}, tasks or {}, list(specs))

    def red(self, tid='test_a.T.test_x', status='todo'):
        self.outside(tasks={'fx': {'id': 'fx', 'test_fix': tid, 'priority': 'P0', 'status': status, 'added': NOW - 500}})

    def occupants(self):
        return RunningBlocked.occupants(self)

    def parked(self):
        return os.path.exists(os.path.join(qr_mod().state_dir('parked'), 't1.json'))

    def test_outside_hold_codes(self):
        from rules import outside
        o = outside.Outside({'taipei_hm': '23:00'}, {}, {}, [])
        self.assertEqual(o.hold({}, {})[:2], ('quiet_window', {'until': scheduler.QUIET[1]}))
        o = outside.Outside({'taipei_hm': '10:30'}, {}, {}, [{'id': 'trading_window', 'params': {'window': ['10:00', '11:00']}}])
        for window, want in ((('10:00', '11:00'), ('quiet_window', {'until': '11:00'})), (None, None)):     # an old window in a rule layer: ignored
            with mock.patch.object(scheduler, 'quiet_window', return_value=window):
                self.assertEqual((o.hold({}, {}) or (None,))[:2], want or (None,))
        o = outside.Outside({'taipei_hm': '12:00'}, {'run_rules': ['live_priority'], 'live_priorities': ['P0']}, {}, [])
        self.assertEqual(o.hold({}, {'priority': 'P1'})[:2], ('start_denied', {'rule_id': 'live_priority'}))
        self.assertIsNone(outside.Outside({'taipei_hm': '12:00'}, {}, {}, []).hold({}, {'priority': 'P1'}))
        o = outside.Outside({}, {}, {'fx': {'id': 'fx', 'test_fix': 'a b', 'priority': 'P0', 'status': 'todo', 'added': 5},
                                     'ok': {'id': 'ok', 'test_fix': 'c', 'priority': 'P2', 'status': 'todo'}}, [])
        self.assertEqual((o.red(), o.red('fx')), ({'a': 5, 'b': 5}, {}))

    def test_main_red_blocks_at_test_and_reruns_tests_when_green(self):
        from rules import blocked
        qr = qr_mod()
        self.built()
        self.red()
        n = len(self.launches)
        self.finish('t1', 1, 'FAIL: test_x (test_a.T.test_x)\nFAILED (failures=1)\n')
        a = self.step(now=NOW + 60)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['resume_step'], st['round'], st['pid']), ('wait', 'test', 'test', 1, None))
        self.assertEqual(st['blocked_by'], {'code': 'main_red', 'params': {'since': NOW - 500, 'tests': ['test_a.T.test_x']}, 'since': NOW + 60})
        self.assertEqual(self.occupants(), {})
        self.assertFalse(self.parked())
        self.assertEqual(self.step(now=NOW + 100)['action'], 'wait')          # still red
        self.red(status='done')
        a = self.step(now=NOW + 160)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['round'], len(self.launches)), ('advance', 'test', 1, n + 1))
        self.assertNotIn('blocked_by', st)
        self.assertEqual(st['blocked_seconds'], {'main_red': 100})
        self.assertEqual([e['rule'] for e in st['history'] if e.get('event') in blocked.EVENTS], ['main_red', 'main_red'])

    def red_block(self):
        """t1's tests hit only test_x, already broken on main, so main_red blocks it in `test`. Returns the number of launches before that."""
        self.built()
        self.red()
        n = len(self.launches)
        self.finish('t1', 1, 'FAIL: test_x (test_a.T.test_x)\nFAILED (failures=1)\n')
        self.assertEqual(self.step(now=NOW + 60)['action'], 'wait')
        self.assertEqual(qr_mod().load('t1')['blocked_by']['code'], 'main_red')
        return n

    def assert_resumed(self, n, now):
        a, st = self.step(now=now), qr_mod().load('t1')
        self.assertEqual((a['action'], st['step'], st['round'], len(self.launches)), ('advance', 'test', 1, n + 1))
        self.assertNotIn('blocked_by', st)

    def test_main_red_resumes_when_fix_card_merged_before_deploy_done(self):
        qr = qr_mod()
        n = self.red_block()
        qr.save({'id': 'fx', 'step': 'build'})                              # the fixing card is not merged yet: still red
        self.assertEqual(self.step(now=NOW + 100)['action'], 'wait')
        qr.save({'id': 'fx', 'step': 'deploy', 'merge_sha': 'abc123'})     # the fix is on main and only the deploy is left: green
        self.assertEqual(self.outside_red(), {})
        self.assert_resumed(n, NOW + 160)

    def outside_red(self):
        return qr_mod().OUTSIDE.red('t1')

    def test_main_red_resumes_when_its_tests_fixed_even_if_others_still_red(self):
        n = self.red_block()
        self.outside(tasks={'fx': {'id': 'fx', 'test_fix': 'test_a.T.test_x', 'priority': 'P0', 'status': 'done', 'added': NOW - 500},
                            'fy': {'id': 'fy', 'test_fix': 'test_b.T.test_y', 'priority': 'P0', 'status': 'todo', 'added': NOW - 400}})
        self.assert_resumed(n, NOW + 160)

    def test_main_red_cleared_merges_main_before_rerun_and_does_not_count_a_round(self):
        """The branch forked while main was red: merge main (with the fix) before the rerun; a pass goes on to review, no extra round, no parking."""
        qr = qr_mod()
        n = self.red_block()
        self.git.update({'merge-base': 'f0f0f0f\n', 'rev-list': '2\n'})       # the branch is two commits behind main, one of them the fix
        self.red(status='done')
        self.cmds.clear()
        self.assert_resumed(n, NOW + 160)
        merges = [c for c in self.cmds if c[0] == 'git' and c[3] == 'merge']
        self.assertEqual(len(merges), 1)
        self.assertEqual((merges[0][2], merges[0][-1]), (qr._wt_path(qr.load('t1')), 'abc1234'))
        self.assertIn('sync-main', [e.get('event') for e in qr.load('t1')['history']])
        self.git['merge-base'] = 'abc1234\n'                                   # in sync: the fork point is main
        self.finish('t1', 0, 'OK\n')
        self.step(quota={'codex': True}, now=NOW + 200)
        st = qr.load('t1')
        self.assertEqual((st['step'], st['round'], self.parked()), ('review', 1, False))
        self.assertIsNone(st.get('refreshed'))                                  # not a refresh before merge: review goes on as usual

    def test_main_red_cleared_sync_conflict_parks(self):
        n = self.red_block()
        self.git.update({'merge-base': 'f0f0f0f\n', 'rev-list': '2\n', 'merge': None})
        self.red(status='done')
        a = self.step(now=NOW + 160)
        self.assertEqual((a['action'], self.parked(), len(self.launches)), ('park', True, n))
        self.assertIn('conflicts in orchestration/foo.py', a['reason'])

    def test_quiet_window_blocks_review_launch_and_resumes_at_review(self):
        qr = qr_mod()
        self.built()
        self.outside(hm='23:00')
        n = len(self.launches)
        self.finish('t1', 0, 'OK\n')
        a = self.step(quota={'codex': True}, now=NOW + 60)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['resume_step'], st['blocked_by']['code'], len(self.launches)),
                         ('wait', 'test', 'review', 'quiet_window', n))
        self.assertEqual(self.occupants(), {})
        self.outside(hm='01:30')
        a = self.step(quota={'codex': True}, now=NOW + 120)
        self.assertEqual((a['action'], qr.load('t1')['step']), ('advance', 'review'))
        a = self.step(quota={'codex': True}, now=NOW + 130)
        self.assertEqual((a['action'], qr.load('t1')['step'], len(self.launches)), ('advance', 'review', n + 1))
        self.assertIn('--kind review', self.launches[-1]['sh'])

    def test_rule_denies_the_next_round_and_resumes_at_build(self):
        qr = qr_mod()
        self.built()
        self.outside(cfg={'run_rules': ['live_priority'], 'live_priorities': ['P0']})
        n = len(self.launches)
        self.finish('t1', 1, 'FAILED (failures=1)\n')                     # its own test fails: still a round, only the next build is held back
        a = self.step(now=NOW + 60)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['resume_step'], st['round'], len(self.launches)), ('wait', 'build', 'build', 2, n))
        self.assertEqual(st['blocked_by']['params'], {'rule_id': 'live_priority'})
        self.assertEqual(self.occupants(), {})
        qr.ROOM = lambda s: False
        self.outside()
        self.assertEqual(self.step(now=NOW + 100)['action'], 'wait')           # unblocked but no slot free
        qr.ROOM = None
        a = self.step(now=NOW + 120)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['round'], len(self.launches)), ('advance', 'build', 2, n + 1))
        self.assertIn('--use-worktree', self.launches[-1]['sh'])
        self.assertEqual(st['blocked_seconds'], {'start_denied': 60})

    def test_deploy_lock_blocks_and_resumes_without_waiting_for_a_slot(self):
        qr = qr_mod()
        self.built()
        self.set_state(step='deploy', pid=None, files=['hub-web/index.src.html'])
        qr.save({'id': 'o2', 'step': 'deploy', 'pid': _util.NO_PID + 777, 'started': NOW - 10, 'history': []})
        self.outside()
        n = len(self.launches)
        a = self.step(now=NOW + 60)
        st = qr.load('t1')
        self.assertEqual((a['action'], st['step'], st['resume_step'], len(self.launches)), ('wait', 'deploy', 'deploy', n))
        self.assertEqual(st['blocked_by']['params'], {'holder': 'o2'})
        self.assertEqual(list(self.occupants()), [('quest', 'o2')])
        self.assertEqual((qr.chain_step('t1', 'blocked', 'blocked'), qr.chain_step('t1', 'build', 'blocked')), ('deploy', 'build'))   # is merged
        qr.ROOM = lambda s: False
        self.assertEqual(self.step(now=NOW + 90)['action'], 'wait')
        os.remove(os.path.join(qr.state_dir(), 'o2.json'))
        a = self.step(now=NOW + 120)
        self.assertEqual((a['action'], qr.load('t1')['step'], len(self.launches)), ('deploy', 'deploy', n + 1))
        self.assertEqual(qr.load('t1')['blocked_seconds'], {'deploy_lock': 60})

    # ---- a card's own failure still parks, even when an outside condition (red main, quiet hours) holds too ----
    def test_own_test_failure_still_retries_then_parks(self):
        qr = qr_mod()
        self.built()
        self.red('foo.T.test_x')                                               # the red test is in a file this card changed
        self.finish('t1', 1, 'FAIL: test_x (foo.T.test_x)\n')
        a = self.step(now=NOW + 60)
        self.assertEqual((a['action'], qr.load('t1')['round']), ('retry', 2))
        self.assertNotIn('blocked_by', qr.load('t1'))
        self.finish('t1', 0, f'worktree:wt-1234abcd(路徑 /tmp/wtpath,分支 avalon/wt-1234abcd)')
        self.step(now=NOW + 70); self.step(now=NOW + 80)
        self.finish('t1', 1, 'FAIL: test_y (test_b.T.test_y)\n')             # not on main's list of red tests
        self.assertEqual(self.step(now=NOW + 90)['action'], 'park')
        self.assertTrue(self.parked())

    def test_second_review_reject_still_parks(self):
        self.built()
        self.outside(hm='23:00')
        self.set_state(step='review', blockers=['BLOCKER: x'])
        self.finish('t1', 0, 'BLOCKER: x still there\nVERDICT: REJECT')
        a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertIn('second review', a['reason'])

    def test_scope_failure_still_parks(self):
        from test_quest_runner import task
        qr = qr_mod()
        self.git = {'diff --name-only': 'orchestration/foo.py\nskills/dispatch/dispatch\n', 'diff --numstat': '1\t1\tx\n'}
        qr.start(task(), self.cfg, NOW)
        self.outside(hm='23:00')
        self.set_state(step='scope', wt='wt-1234abcd')
        self.assertEqual(self.step()['action'], 'park')
        self.assertTrue(self.parked())

    def test_guard_failure_still_parks(self):
        from test_quest_runner import task
        qr = qr_mod()
        self.git = {'diff --name-only': 'orchestration/foo.py\n', 'diff --numstat': '1\t1\torchestration/foo.py\n', 'diff': '+x\n'}
        qr.start(task(), self.cfg, NOW)
        self.outside(hm='23:00')
        self.set_state(step='scope', wt='wt-1234abcd')
        with mock.patch.object(qr, '_relaxed_added', return_value=['adds a root command']):
            a = self.step()
        self.assertEqual(a['action'], 'park')
        self.assertIn('forbidden content', a['reason'])

    def test_crash_still_parks(self):
        from test_quest_runner import task
        qr = qr_mod()
        qr.start(task(), self.cfg, NOW)
        self.outside(hm='23:00')
        with mock.patch.dict(qr.STEPS, {'build': mock.Mock(side_effect=RuntimeError('boom'))}):
            acts = qr.advance_all({'t1': task()}, self.cfg, {}, NOW + 60)
        self.assertEqual(acts[0]['action'], 'park')
        self.assertIn('runner error', acts[0]['reason'])
        self.assertTrue(self.parked())


def qr_mod():
    import quest_runner
    return quest_runner

class ChainRollback(__import__('test_quest_runner').Base):
    """When the predecessor is rolled back or parked, a started follower stops, is marked chain_parked, and resumes once the predecessor merges."""
    def setUp(self):
        super().setUp()
        self.tasks = {i: T.task(id=i, chain='X', after=a) for i, a in (('a', None), ('b', ['a']), ('c', ['b']))}
        self.tasks['d'] = T.task(id='d', chain='Y', after=['a'])
        with open(self.backlog, 'w') as f:
            json.dump({'tasks': list(self.tasks.values())}, f)

    def follower_state(self, pred_where):
        """State of follower b while predecessor a is in parked/, in done/ (merged) or not started."""
        for sub in ('parked', 'done'):
            p = qr._path('a', (sub,))
            os.path.exists(p) and os.remove(p)
        if pred_where:
            with open(qr._path('a', (pred_where,)), 'w') as f:
                json.dump({'id': 'a', 'step': pred_where}, f)

    def test_started_follower_is_parked_with_reason_and_process_stopped(self):
        """The follower stops at its step, marked chain_parked with a reason; it is not parked (the test name is older than this rule)."""
        self.follower_state('parked')
        qr.start(self.tasks['b'], T.CFG, T.NOW)
        qr.start(self.tasks['d'], T.CFG, T.NOW)                              # another chain: not affected
        with mock.patch.object(qr, 'stop', return_value=True) as stop:
            acts = qr.block_running_followers('a', self.tasks, 'tests on main after merge failed (1)', T.NOW)
        self.assertEqual([(a['id'], a['action']) for a in acts], [('b', 'block')])
        self.assertIn('chain predecessor a was rolled back after landing', acts[0]['reason'])
        stop.assert_called_once()
        st = qr.load('b')
        self.assertEqual((st['step'], st['resume_step'], st['pid']), ('build', 'build', None))
        self.assertEqual(st['blocked_by'], {'code': 'chain_parked', 'params': {'after': 'a'}, 'since': T.NOW})
        self.assertFalse(os.path.exists(qr._path('b', ('parked',))))
        self.assertEqual(next(t for t in json.load(open(self.backlog))['tasks'] if t['id'] == 'b')['status'], 'todo')
        self.assertNotIn('blocked_by', qr.load('d'))
        self.assertEqual(scheduler.slot_step(st), 'blocked')               # holds no slot while blocked

    def test_blocked_follower_waits_then_resumes_when_predecessor_merges(self):
        self.follower_state('parked')
        qr.start(self.tasks['b'], T.CFG, T.NOW)
        st = dict(qr.load('b'), step='test', wt=T.WT)
        qr.save(st)
        with mock.patch.object(qr, 'stop', return_value=True):
            qr.block_running_followers('a', self.tasks, 'deploy failed (4)', T.NOW)
        a = qr.advance(qr.load('b'), self.tasks['b'], T.CFG, {}, T.NOW + 60)
        self.assertEqual((a['action'], a['reason']), ('wait', 'waiting on a to merge (now parked)'))
        self.follower_state(None)
        qr.start(self.tasks['a'], T.CFG, T.NOW + 90)                            # the predecessor was rescued and is running: now chain_unmerged
        qr.advance(qr.load('b'), self.tasks['b'], T.CFG, {}, T.NOW + 120)
        self.assertEqual(qr.load('b')['blocked_by']['code'], 'chain_unmerged')
        qr.save(dict(qr.load('a'), step='deploy'))                          # merged (no need to wait for the deploy); with no free slot it waits
        qr.ROOM = lambda s: False
        try:
            self.assertIn('waiting for a free slot', qr.advance(qr.load('b'), self.tasks['b'], T.CFG, {}, T.NOW + 180)['reason'])
        finally:
            qr.ROOM = None
        with mock.patch.object(qr.outside, 'merge_main', return_value=('f' * 40, '3', True, [], None)) as mm:
            a = qr.advance(qr.load('b'), self.tasks['b'], T.CFG, {}, T.NOW + 240)
        mm.assert_called_once()
        st = qr.load('b')
        self.assertEqual((a['action'], st['step'], st.get('blocked_by'), st.get('resume_step')), ('advance', 'scope', None, None))
        self.assertEqual(st['blocked_seconds'], {'chain_parked': 120, 'chain_unmerged': 120})
        self.assertEqual(st['round'], 1)

    def test_third_return_after_predecessor_merges_parks_with_cause_flapping(self):
        self.follower_state('parked')
        qr.start(self.tasks['b'], T.CFG, T.NOW)
        qr.save(dict(qr.load('b'), step='test', wt=T.WT))
        with mock.patch.object(qr, 'stop', return_value=True):
            qr.block_running_followers('a', self.tasks, 'deploy failed (4)', T.NOW)
        with open(blocked.path(), 'a') as f:    # it has already gone back and forth twice
            f.writelines(json.dumps(e) + '\n' for e in trips(2, card='b', start=T.NOW - 1800))
        self.follower_state('done')
        with mock.patch.object(qr.outside, 'merge_main', return_value=('f' * 40, '3', True, [], None)):
            a = qr.advance(qr.load('b'), self.tasks['b'], T.CFG, {}, T.NOW + 240)
        self.assertEqual((a['action'], a.get('cause')), ('park', 'flapping'))
        self.assertTrue(os.path.exists(qr._path('b', ('parked',))))

    def test_stop_reaches_the_dispatch_session_so_the_worktree_stays_untouched(self):
        """dispatch runs the build in its own session: blocking the follower stops that session too, so the work copy does not change afterwards."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        out = os.path.join(d, 'wt-file')
        write = f'echo x >> {shlex.quote(out)}'
        inner = f'{write}; echo $$; while :; do {write}; done'
        p = subprocess.Popen(['bash', '-c', f'setsid bash -c {shlex.quote(inner)} & wait'], start_new_session=True,
                             stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close)
        child = int(p.stdout.readline())                                   # wait for the state: the inner session has started writing
        self.assertNotEqual(os.getsid(child), p.pid)
        self.follower_state('parked')
        qr.start(self.tasks['b'], T.CFG, T.NOW)
        qr.save(dict(qr.load('b'), pid=p.pid, log=None))
        a = qr.block_running_followers('a', self.tasks, 'deploy failed (4)', T.NOW)[0]
        self.assertNotIn('waiting for the running step to stop', a['reason'])
        p.wait()
        with open(f'/proc/{child}/stat') if os.path.exists(f'/proc/{child}') else io.StringIO('x) Z') as f:
            self.assertEqual(f.read().rsplit(')', 1)[1].split()[0], 'Z')   # gone, or only a zombie left
        size = os.path.getsize(out)
        self.assertEqual(qr.load('b')['blocked_by']['code'], 'chain_parked')
        self.assertEqual(os.path.getsize(out), size)

    def test_build_stopped_midway_keeps_the_worktree_it_already_made(self):
        """Stopping a first build midway: read its work copy from dispatch's lock (a pid in the same session), so the resumed build uses it again."""
        self.follower_state('parked')
        qr.start(self.tasks['b'], T.CFG, T.NOW)
        p = subprocess.Popen(['bash', '-c', 'echo $$; exec sleep 600'], start_new_session=True, stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait(), p.stdout.close()))
        p.stdout.readline()
        d = os.path.join(qr.paths.STATE, 'wt-active')
        os.makedirs(d, exist_ok=True)
        for name, pid in (('wt-0000aaaa', os.getpid()), ('wt-1234abcd', p.pid), ('junk', p.pid)):
            with open(os.path.join(d, name), 'w') as f:
                f.write(str(pid))
        qr.save(dict(qr.load('b'), pid=p.pid, log=None))
        with mock.patch.object(qr, 'stop', return_value=True):
            qr.block_running_followers('a', self.tasks, 'deploy failed (1)', T.NOW)
        st = qr.load('b')
        self.assertEqual((st['wt'], st['resume_step'], st['pid']), ('wt-1234abcd', 'build', None))

    def test_deploy_exit_1_that_undid_the_merge_is_rolled_back(self):
        """The deploy script exits 1, but this card's merge is undone: it still carries rolled_back, and the tick stops started followers."""
        import deploy_guard as dg
        self.built()
        self.set_state(step='deploy', pid=None, merge_sha='aaa1111', files=['hub-web/x.py'])
        self.step()
        self.finish('t1', 1, 'restart failed')
        dg.write_reverted(['aaa1111' + 'f' * 33], T.NOW + 1)
        a = self.step()
        self.assertEqual((a['action'], a.get('rolled_back')), ('park', True))
        self.assertEqual(qr.rolled_back(a), ['t1'])

    def test_followers_of_a_card_undone_in_the_same_batch_do_not_advance(self):
        tasks = {'z': T.task(id='z'), 'y': T.task(id='y', chain='Y'), 'f': T.task(id='f', chain='Y', after=['y'])}
        qr.start(tasks['z'], T.CFG, T.NOW)
        qr.save(dict(qr.load('z'), step='deploy'))
        qr.start(tasks['f'], T.CFG, T.NOW)
        qr.save(dict(qr.load('f'), step='merge'))
        seen = []

        def adv(st, t, *a):
            seen.append(st['id'])
            return {'id': 'z', 'action': 'park', 'step': 'parked', 'reason': 'deploy failed', 'also_rolled_back': ['y']}
        with mock.patch.object(qr, 'advance', side_effect=adv):
            qr.advance_all(tasks, T.CFG, now=T.NOW)
        self.assertEqual(seen, ['z'])                                       # f does not move in this round, so it cannot merge and verify first


def trips(n, card='c', start=NOW - 3000, gap=600, step='build'):
    """n times blocked, then back in a slot (times relative to NOW)."""
    return [{'event': e, 'card': card, 'ts': start + i * gap + d, 'step': step, 'rule': 'quota'}
            for i in range(n) for e, d in (('blocked', 0), ('unblocked', 60))]


class Flapping(unittest.TestCase):
    """Too many moves between blocked and running park the card with the reason flapping (rules/flapping.py)."""
    trips = staticmethod(trips)

    def test_counts_round_trips_in_window_skipping_switches_and_queue_marks(self):
        from rules import flapping
        evs = self.trips(2) + [{'event': 'unblocked', 'card': 'c', 'ts': NOW - 100, 'step': 'test', 'rule': 'quota'}]
        evs += [{'event': 'blocked', 'card': 'c', 'ts': NOW - 900, 'step': 'test', 'rule': 'quota'},
                {'event': 'unblocked', 'card': 'c', 'ts': NOW - 800, 'step': 'test', 'rule': 'quota'},   # a changed reason is not a return to a slot
                {'event': 'blocked', 'card': 'c', 'ts': NOW - 800, 'step': 'test', 'rule': 'main_red'}]
        evs += self.trips(5, step='todo') + self.trips(5, card='other') + self.trips(3, start=NOW - 9000, gap=60)   # waiting, other card, too old
        self.assertEqual(flapping.round_trips('c', NOW, 60, evs), 3)
        self.assertEqual(flapping.round_trips('c', NOW, 20, evs), 1)

    def test_trips_at_threshold_not_below_and_custom_settings(self):
        from rules import flapping
        state = self.enterContext(tempfile.TemporaryDirectory())
        task = {'id': 'c', 'status': 'running'}
        for ev in self.trips(2):
            with open(blocked.path(state), 'a') as f:
                f.write(json.dumps(ev) + '\n')
        self.assertIsNone(flapping.check({'id': 'c'}, task, {}, NOW, state))                      # 2 < 3
        self.assertIn('2 times within 60 min (limit 2)', flapping.check({'id': 'c'}, task, {'flap_max': 2}, NOW, state))
        self.assertIsNone(flapping.check({'id': 'c'}, task, {'flap_max': 2, 'flap_window_min': 30}, NOW, state))
        with open(blocked.path(state), 'a') as f:
            f.writelines(json.dumps(e) + '\n' for e in self.trips(1, start=NOW - 500))
        self.assertIn('3 times within 60 min (limit 3)', flapping.check({'id': 'c'}, task, {}, NOW, state))
        self.assertEqual(flapping.settings({}), (3, 60))
        for paused in ({'owner': 'arthur'}, 'paused by Arthur'):                                    # paused by the owner: leave alone
            self.assertIsNone(flapping.check({'id': 'c'}, dict(task, paused_reason=paused), {}, NOW, state))



class BoardAndReplay(unittest.TestCase):
    """Waiting cards on the board carry blocked_by; the 14-day replay gives known counts and hours on fixed data."""
    def test_queued_card_carries_blocked_by(self):
        import quest_board, test_board_schema as B
        tasks = {'q1': B.card('q1', blocked_by={'code': 'quota', 'params': {'vendor': 'claude', 'model': 'opus'}, 'since': B.NOW - 60}),
                 'q2': B.card('q2')}
        snap = {'quests': scheduler._quests(list(tasks.values())), 'running': [], 'unmerged_count': 0, 'now': B.NOW}
        d = self.enterContext(tempfile.TemporaryDirectory())
        os.makedirs(os.path.join(d, 'quest-runs', 'done'))
        quest_board.publish(d, tasks, snap, B.CFG, [], lambda v, c, t: [(q['id'], 'next') for q in v['quests'] if q['state'] == 'queued'])
        board = B._load(os.path.join(d, 'quest-board.json'))
        cards = {c['id']: c for c in board['lanes']['queued']}
        self.assertEqual(cards['q1']['blocked_by'], {'code': 'quota', 'params': {'vendor': 'claude', 'model': 'opus'}, 'since': B.NOW - 60})
        self.assertNotIn('blocked_by', cards['q2'])
        self.assertEqual(B.validate(board, B._load(B.SCHEMA_PATH)), [])
        with open(B.PAGE, encoding='utf-8') as f:
            page = f.read()
        table = json.load(open(os.path.join(os.path.dirname(B.PAGE), 'i18n', 'quest', 'strings.en.json'), encoding='utf-8'))
        self.assertEqual(table['queue.blocked'], 'blocked by {code}{extra}')  # the same sentence, now built from the string table
        self.assertIn("tr('queue.blocked'", page)
        self.assertEqual(page.count('blockedLine('), 4)      # top of a stack, a single waiting card, an unfolded stack, a child card in a mothership

    def test_same_tick_verdict_wins(self):
        """Quiet hours begin in this round: the board got its tasks before the tick marked them, so it fills in the reason; old marks go."""
        import quest_board, test_board_schema as B
        old = {'code': 'quiet_window', 'params': {'until': scheduler.QUIET[1]}, 'since': B.NOW - 600}
        tasks = {'q1': B.card('q1'), 'q2': B.card('q2', blocked_by=old), 'q3': B.card('q3', blocked_by=old),
                 'q4': B.card('q4', blocked_by=old)}
        why = 'no new work in the trading window'
        snap = {'quests': scheduler._quests(list(tasks.values())), 'running': [], 'unmerged_count': 0, 'now': B.NOW,
                'verdicts': {'q1': why, 'q2': why, 'q3': 'next in line'}}
        d = self.enterContext(tempfile.TemporaryDirectory())
        os.makedirs(os.path.join(d, 'quest-runs', 'done'))
        quest_board.publish(d, tasks, snap, B.CFG, [], lambda v, c, t: [(q['id'], 'x') for q in v['quests'] if q['state'] == 'queued'])
        board = B._load(os.path.join(d, 'quest-board.json'))
        cards = {c['id']: c for c in board['lanes']['queued']}
        self.assertEqual(cards['q1']['blocked_by'], dict(old, since=B.NOW))
        self.assertEqual(cards['q2']['blocked_by'], old)               # same reason: `since` stays
        self.assertNotIn('blocked_by', cards['q3'])                    # not blocked any more this round
        self.assertEqual(cards['q4']['blocked_by'], old)               # no verdict this round: use the work list
        self.assertEqual(B.validate(board, B._load(B.SCHEMA_PATH)), [])

    def test_replay_counts(self):
        from rules import blocked_replay as R
        h = 3600
        rows = [{'ts': NOW - 20 * 86400, 'id': 'old', 'action': 'park', 'cause': 'quota'},          # outside the window
                {'ts': NOW - 10 * h, 'id': 'a', 'action': 'park', 'reason': 'waited 26 h for quota', 'cause': 'quota'},
                {'ts': NOW - 6 * h, 'id': 'a', 'action': 'rescue'},
                {'ts': NOW - 5 * h, 'id': 'b', 'action': 'park', 'reason': 'waiting on q1 to merge (now parked)'},
                {'ts': NOW - 4 * h, 'id': 'c', 'action': 'park', 'reason': 'tests failed', 'cause': 'test_fail'},
                {'ts': 'bad', 'id': 'd', 'action': 'park'}]
        res = R.replay(rows, NOW)
        self.assertEqual(res, {'parks': 3, 'relogged': 0, 'blocked': {'quota': 1, 'chain_parked': 1}, 'hours': {'quota': 4.0, 'chain_parked': 5.0}})
        out = self.enterContext(tempfile.TemporaryDirectory())
        st = self.enterContext(tempfile.TemporaryDirectory())
        with open(os.path.join(st, 'scheduler-actions.jsonl'), 'w') as f:
            f.write('\n'.join(json.dumps(r) for r in rows) + '\nnot json\n')
        with mock.patch('sys.stdout', io.StringIO()):
            path = R.main(['--state', st, '--out', out], now=NOW)
        with open(path, encoding='utf-8') as f:
            text = f.read()
        self.assertIn('擱置 3 次,其中 2 次會改成被擋', text)
        self.assertIn('| `chain_parked` | 1 | 5.0 |', text)
        os.remove(os.path.join(st, 'scheduler-actions.jsonl'))       # unreadable: write no report, so the one with numbers is not overwritten
        with mock.patch('sys.stderr', io.StringIO()):
            self.assertIsNone(R.main(['--state', st, '--out', out], now=NOW + 86400))
        self.assertEqual(len(os.listdir(out)), 1)

    def test_replay_crash_tail_and_relog(self):
        """A crash whose reason ends in quota words is not a quota park; a second quota park without a resume in between counts as one period."""
        from rules import blocked_replay as R
        h = 3600
        rows = [{'ts': NOW - 9 * h, 'id': 'x', 'action': 'park', 'cause': 'crash',
                 'reason': 'build exited 1\n... no quota to dispatch'},
                {'ts': NOW - 8 * h, 'id': 'q', 'action': 'park', 'cause': 'quota', 'reason': 'waited 26 h for quota'},
                {'ts': NOW - 8 * h + 791, 'id': 'q', 'action': 'park', 'cause': 'quota', 'reason': 'waited 26 h for quota'},
                {'ts': NOW - 2 * h, 'id': 'q', 'action': 'resume'},
                {'ts': NOW - 1 * h, 'id': 'q', 'action': 'park', 'cause': 'quota', 'reason': 'no quota to dispatch'}]
        self.assertEqual(R.replay(rows, NOW), {'parks': 3, 'relogged': 1, 'blocked': {'quota': 2}, 'hours': {'quota': 7.0}})

    def test_replay_legacy_chain_and_review_reasons(self):
        from rules import blocked_replay as R
        h = 3600
        rows = [{'ts': NOW - 4 * h, 'id': 'follower', 'action': 'park', 'reason': 'chain predecessor head parked'},
                {'ts': NOW - 2 * h, 'id': 'follower', 'action': 'start'},
                {'ts': NOW - 3 * h, 'id': 'review', 'action': 'park',
                 'reason': 'review still failing after 2 round(s): review REJECT\n兩家都有額度'},
                {'ts': NOW - h, 'id': 'quota', 'action': 'park', 'reason': 'no quota to dispatch'}]
        self.assertEqual(R.replay(rows, NOW), {
            'parks': 3, 'relogged': 0, 'blocked': {'chain_parked': 1, 'quota': 1},
            'hours': {'chain_parked': 2.0, 'quota': 1.0},
        })


if __name__ == '__main__':
    unittest.main()
