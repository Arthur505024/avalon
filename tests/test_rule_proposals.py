"""Storage of rule proposals (orchestration/rules/proposals.py): kinds, directions, refusals, daily limit, 30-day block, veto, commits."""
import _util  # noqa: F401  replaces HOME first
import datetime, json, os, shutil, subprocess, sys, tempfile, unittest
from unittest.mock import patch

import scheduler
from rules import Rule, proposals as rp, shadow as sh

REAL_POLL = rp._poll
NOW = datetime.datetime(2026, 12, 9, 10, 0).astimezone()


def val(rule='drain', param='drain_at', before=3, after=2, **kw):
    return {'kind': 'value', 'point': 'start', 'rule_id': rule, 'param': param, 'before': before, 'after': after,
            'evidence': ['sim run 1'], **kw}


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class RuleProposalsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, 'private')
        p = patch.dict(os.environ, {'AVALON_PRIVATE': self.root})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def log(self):
        out = subprocess.run(['git', '-C', self.root, 'log', '--format=%s'], capture_output=True, text=True).stdout
        return out.split('\n')[:-1]

    def test_each_kind_and_fields(self):
        v = rp.propose(val(), 'tune', 'drain too loose', now=NOW)
        s = rp.propose({'kind': 'switch', 'point': 'start', 'rule_id': 'p3', 'before': True, 'after': False},
                       'tune', 'x', now=NOW)
        n = rp.propose({'kind': 'new_rule', 'point': 'merge', 'rule_id': 'm_new', 'quest_id': 'q123'}, 'tune', 'x', now=NOW)
        r = rp.propose({'kind': 'retire', 'point': 'failure', 'rule_id': 'old'}, 'tune', 'x',
                       now=NOW + datetime.timedelta(days=1))
        self.assertEqual([p['stage'] for p in (v, s, n, r)], ['Proposed'] * 4)
        self.assertEqual([p['direction'] for p in (v, s, n, r)], ['tighter', 'looser', 'new', 'looser'])
        self.assertEqual(n['quest_id'], 'q123')
        for k in ('kind', 'point', 'rule_id', 'before', 'after', 'evidence', 'proposed_by', 'direction', 'stage',
                  'results', 'created_at', 'updated_at'):
            self.assertIn(k, v)
        self.assertEqual(len(rp.load()['proposals']), 4)
        with self.assertRaises(ValueError):
            rp.propose({'kind': 'new_rule', 'point': 'merge', 'rule_id': 'z'}, 'tune', 'x', now=NOW)
        with self.assertRaises(ValueError):
            rp.propose({'kind': 'tweak', 'point': 'start', 'rule_id': 'z'}, 'tune', 'x', now=NOW)

    def test_direction(self):
        d = rp.direction
        self.assertEqual(d('value', 'drain', 'drain_at', 3, 2), 'tighter')    # lower is tighter: a lower value blocks more
        self.assertEqual(d('value', 'drain', 'drain_at', 3, 5), 'looser')
        self.assertEqual(d('value', 'quota_gate', 'floor_5h', 10, 20), 'tighter')   # higher is tighter: a higher value blocks more
        self.assertEqual(d('value', 'quota_gate', 'floor_5h', 10, 5), 'looser')
        self.assertEqual(d('switch', 'p3', None, False, True), 'tighter')
        self.assertEqual(d('switch', 'p3', None, True, False), 'looser')
        self.assertIsNone(d('value', 'overlap', 'overlap_ignore', [], ['x']))
        self.assertIsNone(d('value', 'drain', 'drain_at', 3, 3))

    def test_refusal_reasons_are_stored(self):
        cases = [(val(rule='secrets', param='x'), 'core rule'),
                 (val(rule='scoring_gate', param='min'), 'protected setting'),
                 ({'kind': 'switch', 'point': 'start', 'rule_id': 'approval_mode', 'before': 0, 'after': 1}, 'protected setting'),
                 (val(rule='trading_window', param='window', before='a', after='b'), 'direction unknown')]
        for fields, reason in cases:
            p = rp.propose(fields, 'tune', 'x', now=NOW)
            self.assertEqual((p['stage'], p['reason']), ('Refused', reason))
        self.assertEqual([p['reason'] for p in rp.load()['proposals']], [r for _, r in cases])

    def test_daily_limit(self):
        for after in (2, 4, 8):
            self.assertEqual(rp.propose(val(after=after), 'tune', 'x', now=NOW)['stage'], 'Proposed')
        p = rp.propose(val(rule='cpu', param='psi_cpu_max', before=20, after=15), 'tune', 'x', now=NOW)
        self.assertEqual(p['reason'], 'daily limit reached')
        nxt = rp.propose(val(rule='cpu', param='psi_cpu_max', before=20, after=15), 'tune', 'x',
                         now=NOW + datetime.timedelta(days=1))
        self.assertEqual(nxt['stage'], 'Proposed')

    def test_thirty_day_block_and_reason_required(self):
        p = rp.propose(val(), 'tune', 'x', now=NOW)
        with self.assertRaises(ValueError):
            rp.reject(p['id'], 'arthur', '  ', owner=True)
        self.assertEqual(rp.load()['proposals'][0]['stage'], 'Proposed')
        r = rp.reject(p['id'], 'arthur', 'too strict', now=NOW, owner=True)
        self.assertEqual((r['stage'], r['results']['Proposed']['reason']), ('Rejected', 'too strict'))
        again = rp.propose(val(after=1, evidence=['reworded']), 'tune', 'y', now=NOW + datetime.timedelta(days=10))
        self.assertEqual(again['reason'], 'rejected within 30 days')
        other_way = rp.propose(val(after=5), 'tune', 'y', now=NOW + datetime.timedelta(days=10))
        self.assertEqual(other_way['stage'], 'Proposed')
        later = rp.propose(val(), 'tune', 'y', now=NOW + datetime.timedelta(days=31))
        self.assertEqual(later['stage'], 'Proposed')

    def test_promote_candidate_same_checks(self):
        c = rp.add_candidate(val(), 'tune', 'seen in holds', now=NOW)
        p = rp.promote(c['id'], 'tune', 'enough evidence', now=NOW)
        self.assertEqual((p['stage'], p['direction'], p['proposed_by']), ('Proposed', 'tighter', 'tune'))
        self.assertEqual(rp.load()['candidates'][0]['proposal_id'], p['id'])
        with self.assertRaises(ValueError):
            rp.promote(c['id'], 'tune', 'again', now=NOW)
        core = rp.add_candidate(val(rule='scope', param='x'), 'tune', 'x', now=NOW)
        self.assertEqual(rp.promote(core['id'], 'tune', 'x', now=NOW)['reason'], 'core rule')

    def test_one_commit_per_change_with_who_and_why(self):
        c = rp.add_candidate(val(), 'tune', 'seen', now=NOW)
        p = rp.promote(c['id'], 'tune', 'promote it', now=NOW)
        rp.reject(p['id'], 'arthur', 'not now', now=NOW, owner=True)
        rp.propose(val(rule='secrets', param='x'), 'tune', 'try core', now=NOW)
        log = self.log()
        self.assertEqual(len(log), 4)
        self.assertEqual(log[0], 'tune: refuse ' + rp.load()['proposals'][-1]['id'] + ': try core')
        self.assertTrue(log[1].startswith('arthur: reject ') and log[1].endswith('not now'))
        self.assertTrue(log[2].startswith('tune: promote ') and log[3].startswith('tune: candidate '))


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class StageMachineTest(unittest.TestCase):
    """The stage machine and the Simulated stage; the simulator is fake (_launch / _poll replaced) and the live policy_hash is fixed."""
    setUp = RuleProposalsTest.setUp

    def stub(self, poll=None, mode='guarded', live='h1'):
        self.launched = []
        for name, kw in (('_launch', {'side_effect': lambda p, c: self.launched.append((p['id'], c)) or {'pid': 0, 'log': 'x'}}),
                         ('_poll', {'side_effect': poll or (lambda s: None)}), ('_mode', {'return_value': mode}),
                         ('_live_hash', {'return_value': live})):
            m = patch.object(rp, name, **kw)
            m.start()
            self.addCleanup(m.stop)

    def get(self, pid):
        return next(p for p in rp.load()['proposals'] if p['id'] == pid)

    def test_legal_and_illegal_moves(self):
        p = rp.propose(val(), 'tune', 'x', now=NOW)
        for bad in ('Shadow', 'Live', 'Checked', 'Undone'):
            with self.assertRaises(rp.IllegalMove):
                rp.move(p['id'], bad, 'tune', 'jump', now=NOW)
        self.assertEqual(self.get(p['id'])['stage'], 'Proposed')
        for to in ('Simulated', 'Shadow'):
            self.assertEqual(rp.move(p['id'], to, 'arthur', 'ok', now=NOW)['stage'], to)
        with self.assertRaises(rp.IllegalMove):
            rp.move(p['id'], 'Proposed', 'arthur', 'reopen', now=NOW)
        with self.assertRaises(rp.IllegalMove):                    # only approve can make it live (it needs the gates)
            rp.move(p['id'], 'Live', 'arthur', 'ok', now=NOW)

    def test_sim_pass_stores_result_and_moves_to_shadow(self):
        self.stub(poll=lambda s: None)
        p = rp.propose(val(), 'tune', 'x', now=NOW)
        self.assertEqual(rp.advance(NOW), [f'{p["id"]} -> Simulated'])
        self.assertEqual(self.launched, [(p['id'], {'cfg': ['drain_at'], 'value': 2})])
        self.assertEqual(rp.advance(NOW), [])                  # still running: no move, no commit
        rp._poll.side_effect = lambda s: {'path': '/s/r.json', 'verdict': 'PASS', 'passed': True}
        rp.advance(NOW)
        q = self.get(p['id'])
        self.assertEqual((q['stage'], q['sim']['path'], q['sim']['passed'], q['sim']['policy_hash']),
                         ('Shadow', '/s/r.json', True, 'h1'))
        rp._live_hash.return_value = 'h2'                       # the live rules changed: the result is out of date, run Simulated again
        rp.advance(NOW)
        self.assertEqual((self.get(p['id'])['stage'], len(self.launched)), ('Simulated', 2))

    def test_value_change_reaches_the_rule_that_reads_it(self):
        p = rp.propose(val(), 'tune', 'x', now=NOW)            # drain_at is read from the scheduler settings, it is not a rule parameter
        with patch.object(rp.subprocess, 'Popen') as pop:
            rp._launch(p, rp._change(p))
        sys.path.insert(0, os.path.join(rp.ORCH, 'sim'))
        import engine
        d = os.path.dirname(pop.call_args.args[0][-1])
        built = {k: engine.build(os.path.join(d, f'{k}.json')) for k in 'ab'}   # the cfg that the engine gives to the start rules
        self.assertEqual((built['a']['cfg'].get('drain_at', 3), built['b']['cfg']['drain_at']), (3, 2))
        self.assertEqual(built['a']['policy_hash'], built['b']['policy_hash'])

    def test_sim_fail_or_insensitive_stops_the_proposal(self):
        self.stub()
        a = rp.propose(val(), 'tune', 'x', now=NOW)
        b = rp.propose(val(after=5), 'tune', 'x', now=NOW)
        rp.advance(NOW)
        out = iter([{'path': '/s/r.json', 'verdict': 'INSENSITIVE', 'passed': False},
                    {'path': '/s/q.json', 'verdict': 'FAIL', 'passed': False}])
        rp._poll.side_effect = lambda s: next(out)
        rp.advance(NOW)
        self.assertEqual([self.get(i)['stage'] for i in (a['id'], b['id'])], ['Refused', 'Refused'])
        self.assertIn('INSENSITIVE', self.get(a['id'])['reason'])
        with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
            json.dump({'gate': {'verdict': 'INSENSITIVE', 'pass': True}}, f)
        self.addCleanup(os.remove, f.name)
        log = os.path.join(self.tmp, 'sim.log')
        with open(log, 'w') as g:
            g.write(f'compare\n  1.0s -> {f.name}\n')
        self.assertEqual(REAL_POLL({'log': log}), {'path': f.name, 'verdict': 'INSENSITIVE', 'passed': False})

    def test_a_replayed_week_is_never_proof(self):
        """The real output of `sim weeks` for a week outside the limits, given to the real reader: refused. No launch asks for weeks."""
        import contextlib, io
        import test_rule_sim_weeks as w
        args = w.records(os.path.join(self.tmp, 'records'))
        slow = {**w.weekcal.weekdeck.load_of({'runs': [], 'cards': {}}, w.T0, w.T0 + 7 * w.D), 'test_busy': 1.0}      # what happened is far from the replay
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch.object(w.weekcal.weekdeck, 'load_of', return_value=slow):
            self.assertEqual(w.weekcal.main(args, now=w.T0 + 15 * w.D), 1)
        self.assertIn('OUTSIDE THE LIMITS', out.getvalue())
        self.assertNotIn('calibrated', out.getvalue())
        log = os.path.join(self.tmp, 'weeks.log')
        with open(log, 'w') as f:
            f.write(out.getvalue())
        launch, ablate = rp._launch, rp._ablate
        self.stub()
        p = rp.propose(val(), 'tune', 'x', now=NOW)
        rp.advance(NOW)
        rp._poll.side_effect = lambda s: REAL_POLL({'log': log})
        rp.advance(NOW)
        q = self.get(p['id'])
        self.assertEqual((q['stage'], q['sim']['passed']), ('Refused', False))
        with patch.object(rp.subprocess, 'Popen') as pop:
            launch(p, rp._change(p))
            ablate(p)
        self.assertEqual([c.args[0][6] for c in pop.call_args_list], ['compare', 'ablate'])

    def test_cannot_simulate(self):
        self.stub(mode='manual')
        n = rp.propose({'kind': 'new_rule', 'point': 'start', 'rule_id': 'm_new', 'quest_id': 'q1'}, 'tune', 'x', now=NOW)
        m = rp.propose({'kind': 'switch', 'point': 'merge', 'rule_id': 'p3', 'before': True, 'after': False}, 'tune', 'x', now=NOW)
        rp.advance(NOW)
        self.assertEqual(self.launched, [])
        for i in (n['id'], m['id']):
            q = self.get(i)
            self.assertEqual((q['stage'], q['sim']['passed']), ('Simulated', False))
            self.assertTrue(q['sim']['reason'].startswith('cannot simulate: '), q['sim'])
        rp._mode.return_value = 'auto'                         # model / auto cannot be simulated, which means not passed
        rp.advance(NOW)
        self.assertEqual(self.get(n['id'])['stage'], 'Refused')
        self.assertTrue(self.get(n['id'])['reason'].startswith('cannot simulate: '))

    def test_three_in_flight_and_fourteen_day_expiry(self):
        self.stub()
        ids = [rp.propose(val(after=a), 'tune', 'x', now=NOW)['id'] for a in (2, 4, 8)]
        rp.advance(NOW)
        ids.append(rp.propose(val(after=1), 'tune', 'x', now=NOW + datetime.timedelta(days=1))['id'])
        rp.advance(NOW + datetime.timedelta(days=1))
        self.assertEqual([self.get(i)['stage'] for i in ids], ['Simulated'] * 3 + ['Proposed'])
        rp.advance(NOW + datetime.timedelta(days=14, hours=1))
        self.assertEqual([self.get(i)['stage'] for i in ids], ['Expired'] * 3 + ['Simulated'])
        self.assertEqual(self.get(ids[0])['reason'], 'idle 14 days in Simulated')

    def test_raising_advance_leaves_tick_unchanged(self):
        import test_scheduler
        h = test_scheduler.LiveSlots('test_review_final_holds_a_model_slot_and_keeps_new_cards_out')
        self.addCleanup(h.doCleanups)
        cards = [h.card('a'), h.card('b')]
        with patch.object(rp, 'advance', wraps=rp.advance) as ok:
            good = h.tick(cards, {})
        with patch.object(rp, 'advance', side_effect=RuntimeError('boom')) as bad:
            broken = h.tick(cards, {})
        self.assertEqual((ok.call_count, bad.call_count), (1, 1))
        self.assertEqual(good[0].call_args_list, broken[0].call_args_list)
        self.assertEqual(good[2], broken[2])


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class ShadowStageTest(unittest.TestCase):
    """Stage 4 of 7, Shadow: differences, duration, one proposal per decision point, harmful = failed, new_rule waits, old gates untouched."""
    def setUp(self):
        RuleProposalsTest.setUp(self)
        self.state = os.path.join(self.tmp, 'state')
        p = patch.dict(os.environ, {'AVALON_STATE': self.state})
        p.start()
        self.addCleanup(p.stop)
        self.stub(live=None)
        backlog = os.path.join(self.tmp, 'tasks.json')
        with open(backlog, 'w') as f:
            f.write('{"tasks": []}')
        m = patch.object(scheduler, 'BACKLOG', backlog)      # never the task list of this checkout
        m.start()
        self.addCleanup(m.stop)
        for name, kw in (('_merged', {'return_value': True}), ('_outcomes', {'wraps': sh._outcomes})):
            m = patch.object(sh, name, **kw)
            m.start()
            self.addCleanup(m.stop)

    stub, get = StageMachineTest.stub, StageMachineTest.get

    def shadowed(self, fields, at=NOW):
        p = rp.propose(fields, 'tune', 'x', now=at)
        for to in ('Simulated', 'Shadow'):
            rp.move(p['id'], to, 'arthur', 'ok', now=at)
        return p['id']

    def tick(self, live=None):
        s = sh.Shadow({}, '2026-12-09T10:00:00+0800')
        for qid in 'abc':
            s.card({}, {'id': qid}, qid, live if qid == 'c' else None)
        s.finish()

    def test_divergences_and_durations(self):
        tight, loose = self.shadowed(val()), self.shadowed(val(rule='cpu', param='psi_cpu_max', before=20, after=30, point='merge'))
        new = self.shadowed({'kind': 'new_rule', 'point': 'failure', 'rule_id': 'm_new', 'quest_id': 'q1'})
        rp.advance(NOW)
        self.assertEqual([self.get(i)['shadow']['days'] for i in (tight, loose, new)], [3, 7, 7])
        cfg, rules = sh._proposed(self.get(tight), {})           # the proposed value really reaches the settings that the rule reads
        self.assertEqual(cfg['drain_at'], 2)
        self.assertIsNone(sh._proposed(self.get(new), {}))       # not a start decision: nothing to compare
        rule = Rule('x', lambda s, c, cfg, p: ('x', 'held by x') if c['id'] == 'b' else None)
        with patch.object(sh, '_proposed', return_value=({}, [rule])):
            self.tick(live='slots full')
        self.assertEqual([(r['card'], r['live'], r['proposed']) for r in map(json.loads, open(self.get(tight)['shadow']['path']))],
                         [('b', None, 'held by x'), ('c', 'slots full', None)])
        st = sh.stats(tight)
        self.assertEqual((st['ticks'], st['errors'], st['decisions'], list(st['started'])), (1, 0, 3, ['c']))
        with patch.object(sh, 'MAX_ROWS', 3), patch.object(sh, '_proposed', return_value=({}, [rule])):
            self.tick(live='slots full')
        self.assertEqual(len(open(sh.div_path(tight)).readlines()), 3)    # the file has a size limit

    def gated(self, pid, at, **stats):
        os.makedirs(sh._dir(pid), exist_ok=True)
        with open(os.path.join(sh._dir(pid), 'shadow-stats.json'), 'w') as f:
            json.dump({'ticks': 200, 'errors': 0, 'decisions': 50, 'started': {}, **stats}, f)
        rp.advance(at)
        return self.get(pid)

    def test_one_per_point_and_gate(self):
        a, b = self.shadowed(val()), self.shadowed(val(after=1))
        rp.advance(NOW)
        self.assertEqual([self.get(i)['shadow']['state'] for i in (a, b)], ['running', 'waiting'])
        day3 = NOW + datetime.timedelta(days=3)
        self.assertEqual(self.gated(a, day3 - datetime.timedelta(hours=1))['shadow']['state'], 'running')
        self.assertEqual(self.gated(a, day3)['shadow']['gate']['passed'], True)
        self.assertEqual(self.get(b)['shadow']['state'], 'waiting')    # the one that passed is still in Shadow: others at this point wait
        rp.reject(a, 'arthur', 'no', now=day3, owner=True)
        rp.advance(day3)
        self.assertEqual(self.get(b)['shadow']['state'], 'running')
        few = self.gated(b, day3 + datetime.timedelta(days=3), decisions=5)
        self.assertEqual((few['stage'], few['reason']), ('Refused', 'shadow: too few decisions (200 ticks, 5 decisions)'))

    def test_errors_and_harmful_divergence_fail(self):
        a = self.shadowed(val())
        rp.advance(NOW)
        when = '2026-12-09T11:00:00+0800'
        os.makedirs(self.state, exist_ok=True)
        with open(os.path.join(self.state, 'scheduler-actions.jsonl'), 'w') as f:
            for ts, qid in (('2026-12-09T09:00:00+0800', 'c'), ('2026-12-10T09:00:00+0800', 'd')):
                f.write(json.dumps({'ts': ts, 'id': qid, 'action': 'park'}) + '\n')
        import scheduler
        with patch.object(scheduler, 'load_quests', return_value=[{'id': 'e', 'state': 'merged'}]):
            self.assertEqual(sh._outcomes({'c': when, 'd': when, 'e': when}), ['d'])    # parks before that do not count
            q = self.gated(a, NOW + datetime.timedelta(days=3), started={'c': when, 'd': when})
        self.assertEqual((q['stage'], q['reason']), ('Refused', 'shadow: harmful divergence: would have started d'))
        b = self.shadowed(val(after=1), at=NOW + datetime.timedelta(days=3))
        rp.advance(NOW + datetime.timedelta(days=3))
        q = self.gated(b, NOW + datetime.timedelta(days=6), errors=21)
        self.assertEqual(q['reason'], 'shadow: evaluation errors on 21/200 ticks')

    def test_new_rule_waits_for_its_card_and_keep(self):
        sh._merged.return_value = False
        n = self.shadowed({'kind': 'new_rule', 'point': 'start', 'rule_id': 'm_new', 'quest_id': 'q1'})
        rp.advance(NOW)
        self.assertEqual(self.get(n)['shadow']['state'], 'waiting')
        sh._merged.return_value = True
        rp.advance(NOW + datetime.timedelta(days=1))
        self.assertEqual(self.get(n)['shadow']['state'], 'running')
        day8 = NOW + datetime.timedelta(days=8)
        self.assertTrue(self.gated(n, day8)['shadow']['gate']['passed'])
        rp.keep_in_shadow(n, 'arthur', 'want more', now=day8, owner=True)
        self.assertEqual((self.get(n)['shadow']['days'], self.get(n)['shadow']['state']), (14, 'running'))
        self.assertEqual(self.gated(n, day8 + datetime.timedelta(days=6))['shadow']['state'], 'running')
        self.assertEqual(self.gated(n, day8 + datetime.timedelta(days=7))['stage'], 'Shadow')   # time is over: look at the gates again; not expired
        self.assertTrue(self.get(n)['shadow']['gate']['passed'])
        with self.assertRaises(ValueError):
            rp.keep_in_shadow(n, 'arthur', 'again', now=day8, owner=True)

    def test_keep_pressed_late_still_gets_full_extension(self):
        t = self.shadowed(val())
        rp.advance(NOW)
        self.assertTrue(self.gated(t, NOW + datetime.timedelta(days=3))['shadow']['gate']['passed'])
        day7 = NOW + datetime.timedelta(days=7)                # approved only 4 days after the time was over
        rp.keep_in_shadow(t, 'arthur', 'late', now=day7, owner=True)
        self.assertEqual(self.gated(t, day7 + datetime.timedelta(days=3, seconds=-1))['shadow']['state'], 'running')
        self.assertEqual(self.gated(t, day7 + datetime.timedelta(days=3))['shadow']['state'], 'done')

    def test_old_gate_same_with_and_without_shadow(self):
        import test_scheduler
        h = test_scheduler.LiveSlots('test_review_final_holds_a_model_slot_and_keeps_new_cards_out')
        self.addCleanup(h.doCleanups)
        cards = [h.card('a'), h.card('b')]
        before = h.tick(cards, {})
        a = self.shadowed(val(after=0))
        rp.advance(NOW)
        after = h.tick(cards, {})
        self.assertEqual(sh.stats(a)['ticks'], 1)                 # the shadow really ran
        self.assertEqual(before[0].call_args_list, after[0].call_args_list)
        self.assertEqual(before[2], after[2])



@unittest.skipUnless(shutil.which('git'), 'git not installed')
class ApprovalTest(unittest.TestCase):
    """Stage 5 of 7: approval modes, going live as one commit, undo, owner. The reviewer is fake; no real vendor is called."""
    setUp, stub, get, shadowed, log = ShadowStageTest.setUp, StageMachineTest.stub, StageMachineTest.get, ShadowStageTest.shadowed, RuleProposalsTest.log
    AT = NOW + datetime.timedelta(days=5)

    def passed(self, fields, i=0, sim=True, gate=True):
        pid = self.shadowed(fields, at=NOW + datetime.timedelta(days=i))
        data = rp.load()
        p = {p['id']: p for p in data['proposals']}[pid]
        p.update(sim={'passed': sim, 'policy_hash': None},
                 shadow={'entered': p['stage_at'], 'state': 'done', 'gate': {'passed': gate, 'at': self.AT.isoformat()}})
        rp._save(data, 'test', 'gates')
        return pid

    def test_each_mode(self):
        tight, loose = self.passed(val()), self.passed(val(after=5))
        new = self.passed({'kind': 'new_rule', 'point': 'start', 'rule_id': 'm_new', 'quest_id': 'q1'})
        n = len(self.log())
        rp.advance(self.AT)                                     # guarded
        self.assertEqual([self.get(i)['stage'] for i in (tight, loose, new)], ['Live', 'Shadow', 'Shadow'])
        self.assertEqual(len(self.log()), n + 2)                # one commit for going live + one for the rest waiting for a person
        self.assertEqual((self.get(new)['approval']['reason'], rp._engine()['_cfg']), ('guarded: new needs the owner', {'drain_at': 2}))
        acts = [json.loads(x) for x in open(os.path.join(self.state, 'scheduler-actions.jsonl'))]
        self.assertEqual([(a['id'], a['action']) for a in acts], [(tight, 'rule_live')])
        for i, (mode, after, want) in enumerate((('manual', 15, 'Shadow'), ('auto', 40, 'Live')), 1):   # manual waits even for a tighter change
            self.stub(mode=mode, live=None)
            q = self.passed(val(rule='cpu', param='psi_cpu_max', before=20, after=after), i=i)
            rp.advance(self.AT)
            self.assertEqual((self.get(q)['stage'], self.get(loose)['stage']), (want, 'Shadow'))

    def test_model_review_verdicts(self):
        self.stub(mode='model', live=None)
        sent, texts = [], ['ok\nVERDICT: APPROVE', 'VERDICT: REJECT bad', 'VERDICT: UNSURE', '', 'looks fine to me']
        ids = [self.passed(val(after=5, vendor='codex'), i=i) for i in range(len(texts))]
        for i, t in zip(ids, texts):                            # fake reviewer: the replies are written beforehand
            for name, body in ((i + '.log', t), (i + '.log.exit', '0\n')):
                with open(os.path.join(self.tmp, name), 'w') as f:
                    f.write(body)
        launch = lambda p, v: sent.append(v) or {'pid': 0, 'log': os.path.join(self.tmp, p['id'] + '.log')}
        with patch.object(rp, '_review_launch', side_effect=launch):
            rp.advance(self.AT)
            self.assertEqual([self.get(i)['approval']['state'] for i in ids], ['review'] * 5)
            rp.advance(self.AT)
        self.assertEqual(set(sent), {'gemini'})                 # not the vendor that made the proposal
        self.assertEqual([self.get(i)['stage'] for i in ids], ['Live', 'Rejected', 'Shadow', 'Shadow', 'Shadow'])
        self.assertEqual([self.get(i)['approval']['reason'][13:].split()[0] for i in ids[2:]], ['UNSURE', 'NO_ANSWER', 'UNPARSABLE'])
        audit = [json.loads(x)['verdict'] for x in open(os.path.join(self.state, 'rule-proposals', 'reviews.jsonl'))]
        self.assertEqual(audit, ['APPROVE', 'REJECT', 'UNSURE', 'NO_ANSWER', 'UNPARSABLE'])

    def test_gates_required_in_every_mode(self):
        ids = [self.passed(val(), i=0, sim=False), self.passed(val(after=1), i=1, gate=False)]
        for mode in ('guarded', 'manual', 'model', 'auto'):
            self.stub(mode=mode, live=None)
            rp.advance(self.AT)
            for i in ids:
                with self.assertRaises(rp.IllegalMove):
                    rp.approve(i, 'arthur', now=self.AT, owner=True)
        self.assertEqual([self.get(i)['stage'] for i in ids], ['Shadow', 'Shadow'])
        self.assertEqual(rp._engine(), {})

    def test_owner_only_one_commit_each_and_undo(self):
        self.stub(mode='manual', live=None)
        a, b = self.passed(val()), self.passed(val(rule='cpu', param='psi_cpu_max', before=20, after=15))
        for f, args in ((rp.approve, ()), (rp.reject, ('no',)), (rp.keep_in_shadow, ('more',)), (rp.undo, ())):
            with self.assertRaises(PermissionError):
                f(a, 'agent', *args, now=self.AT)
        n = len(self.log())
        rp.approve(a, 'arthur', now=self.AT, owner=True)
        after_a = rp._engine()
        rp.approve(b, 'arthur', now=self.AT, owner=True)
        self.assertEqual((len(self.log()), rp._engine()['_cfg']), (n + 2, {'drain_at': 2, 'psi_cpu_max': 15}))
        rp.undo(b, 'arthur', 'too slow', now=self.AT, owner=True)
        self.assertEqual((len(self.log()), rp._engine(), self.get(b)['stage']), (n + 3, after_a, 'Undone'))

    def test_old_gate_same_before_and_after_live(self):
        import test_scheduler
        layers = rp.layers
        sched = open(os.path.join(rp.ORCH, 'scheduler.json'), 'rb').read()
        h = test_scheduler.LiveSlots('test_review_final_holds_a_model_slot_and_keeps_new_cards_out')
        self.addCleanup(h.doCleanups)
        cards = [h.card('a'), h.card('b')]
        before, ph = h.tick(cards, {}), layers.load()['policy_hash']
        rp.approve(self.passed(val(after=0)), 'arthur', now=self.AT, owner=True)
        after = h.tick(cards, {})
        self.assertEqual(before[0].call_args_list, after[0].call_args_list)
        self.assertEqual(before[2], after[2])
        self.assertEqual(open(os.path.join(rp.ORCH, 'scheduler.json'), 'rb').read(), sched)
        self.assertEqual((layers.overlay({'wip': 2}), layers.load()['policy_hash'] != ph), ({'wip': 2, 'drain_at': 0}, True))


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class CheckedStageTest(unittest.TestCase):
    """Stage 6 of 7, Checked: regular ablation, retirement proposed after two runs in a row without a contribution, daily limit."""
    setUp, stub, get, shadowed = ShadowStageTest.setUp, StageMachineTest.stub, StageMachineTest.get, ShadowStageTest.shadowed

    def live(self, fields):
        pid = self.shadowed(fields)
        data = rp.load()
        p = {p['id']: p for p in data['proposals']}[pid]
        p.update(stage='Live', stage_at=NOW.isoformat(timespec='seconds'))
        rp._save(data, 'test', 'live')
        self.ablated = []
        m = patch.object(rp, '_ablate', side_effect=lambda p: self.ablated.append(p['rule_id']) or {'pid': 0, 'log': 'x'})
        m.start()
        self.addCleanup(m.stop)
        self.assertEqual(rp.advance(NOW), [f'{pid} -> Checked'])
        self.assertEqual((rp.advance(NOW), self.ablated), ([], []))     # does not run on the day it enters Checked
        return pid

    def result(self, name, prim, target_worse=False):
        path = os.path.join(self.tmp, name + '.json')
        diff = lambda m: {'merged_per_day': {'mean': m, 'clearly_worse': target_worse}}
        with open(path, 'w') as f:
            json.dump({'primary': 'merged_per_day', 'gate': {'primary_not_worse': prim >= 0},
                       'scenarios': {'last_week': {'target': 'merged_per_day', 'diff': diff(prim)},
                                     'p0_burst': {'target': 'lead_p50_s', 'diff': diff(prim)}}}, f)
        return path

    def check(self, day, path):
        at = NOW + datetime.timedelta(days=day)
        rp._poll.side_effect = lambda s: None
        self.assertEqual(rp.advance(at)[0][-8:], 'ablating')
        self.assertEqual(rp.advance(at), [])                    # not started twice on one day
        rp._poll.side_effect = lambda s: {'path': path, 'verdict': 'FAIL', 'passed': False}
        return rp.advance(at)

    def retires(self):
        return [p for p in rp.load()['proposals'] if p['kind'] == 'retire']   # a retire proposal that is blocked is not stored

    def test_streak_and_one_retire(self):
        pid = self.live(val())
        none, helps = self.result('none', 0.0), self.result('helps', -0.5)
        self.check(1, none)                                     # one run without a contribution: nothing happens
        q = self.get(pid)
        self.assertEqual((q['stage'], q['check']['streak'], self.retires()), ('Checked', 1, []))
        self.assertEqual((q['check']['runs'][0]['path'], q['check']['runs'][0]['contribution']), (none, 0.0))
        self.check(2, helps)                                    # a contribution: back to zero
        self.assertEqual((self.get(pid)['check']['streak'], self.get(pid)['check']['runs'][-1]['contribution']), (0, 0.5))
        self.check(3, self.result('worse_target', 0.0, target_worse=True))   # the target scenario gets worse without it: a contribution
        self.check(4, none)
        self.assertEqual(self.retires(), [])
        self.check(5, none)
        self.check(6, none)
        r = self.retires()
        self.assertEqual(len(r), 1)
        self.assertEqual((r[0]['rule_id'], r[0]['direction'], r[0]['evidence'], r[0]['proposed_by']),
                         ('drain', 'looser', [none, none], 'scheduler'))
        self.assertEqual((self.ablated, self.get(pid)['check']['retire_id']), (['drain'] * 6, r[0]['id']))

    def test_daily_limit_makes_retire_wait(self):
        pid = self.live(val())
        none = self.result('none', 0.0)
        self.check(1, none)
        day2 = NOW + datetime.timedelta(days=2)
        for a in (4, 5, 6):
            rp.propose(val(rule='cpu', param='psi_cpu_max', before=20, after=a * 10), 'tune', 'x', now=day2)
        self.assertIn('retire waits (daily limit reached)', self.check(2, none)[0])
        self.assertEqual((self.retires(), [p for p in rp.load()['proposals'] if p['reason'] == 'daily limit reached']), ([], []))
        self.check(3, none)                                     # proposed again at the next check
        self.assertEqual(len(self.retires()), 1)
        self.assertEqual(self.get(pid)['check']['retire_wait'], None)


if __name__ == '__main__':
    unittest.main()
