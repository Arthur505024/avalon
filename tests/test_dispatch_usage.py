"""dispatch's tokens by kind (usage_kinds) and the limit for refusing work (block_threshold, the same shrinking floor as decide.keep).
Fixed times and a fake policy; no real state is read or written and no AI tool is called."""
import _util  # noqa: F401  replaces HOME first
import json
import unittest
from unittest import mock

import decide

d = _util.load('dispatch_for_usage', f'{_util.CORE}/skills/dispatch/dispatch')

HOUR, DAY = 3600, 86400
NOW = 1_800_000_000
POL = {'floor': {'week_left': 10, 'five_hour_left': 15}, 'floor_min': 1, 'reserve': {'claude': 30}, 'reserve_decay': 'linear'}


class TestUsageKinds(unittest.TestCase):
    def test_claude_keeps_cache_read_separate(self):
        u = {'input_tokens': 10, 'output_tokens': 5, 'cache_creation_input_tokens': 100, 'cache_read_input_tokens': 900}
        self.assertEqual(d.usage_kinds(u), {'input': 10, 'output': 5, 'cache_write': 100, 'cache_read': 900})
        self.assertEqual(d.usage_tokens(u), 115)            # the old field keeps its meaning: without cache reads

    def test_codex_raw_cached_is_not_double_counted(self):
        # raw codex usage: input_tokens includes cached and output_tokens includes reasoning, so subtract each once
        u = {'input_tokens': 1000, 'cached_input_tokens': 800, 'output_tokens': 50, 'reasoning_output_tokens': 20}
        self.assertEqual(d.usage_kinds(u), {'input': 200, 'output': 30, 'thinking': 20, 'cache_read': 800})

    def test_codex_parsed_usage_has_only_input_output(self):
        self.assertEqual(d.usage_kinds({'input_tokens': 200, 'output_tokens': 30}), {'input': 200, 'output': 30})

    def test_gemini_thinking(self):
        self.assertEqual(d.usage_kinds({'input_tokens': 7, 'output_tokens': 3, 'thinking_tokens': 11}), {'input': 7, 'output': 3, 'thinking': 11})

    def test_none_when_nothing_reported(self):
        for u in (None, {}, 'x', {'foo': 1}, {'input_tokens': None}):
            self.assertIsNone(d.usage_kinds(u))

    def test_parser_kinds_dict_is_adopted_and_filtered(self):
        u = {'input_tokens': 5, 'output_tokens': 5, 'kinds': {'input': 5, 'cache_read': 40, 'thinking': -1, 'output': float('nan'), 'x': 9}}
        self.assertEqual(d.usage_kinds(u), {'input': 5, 'cache_read': 40})
        self.assertEqual(d.usage_tokens(u), 10)                  # kinds are not added up

    def test_abnormal_values_never_raise(self):
        inf = float('inf')
        for u in ({'input_tokens': inf, 'output_tokens': 3}, {'input_tokens': float('nan')}, {'input_tokens': 1e309},
                  {'input_tokens': -5, 'output_tokens': -1}, {'kinds': {'input': inf, 'output': -2}},
                  {'cached_input_tokens': inf, 'input_tokens': 5}, {'kinds': 'x'}, {'input_tokens': True}):
            d.usage_kinds(u)                                     # raises nothing
            d.usage_tokens(u)
        self.assertEqual(d.usage_kinds({'input_tokens': inf, 'output_tokens': 3}), {'output': 3})
        self.assertIsNone(d.usage_kinds({'input_tokens': -5, 'output_tokens': float('nan')}))
        self.assertIsNone(d.usage_kinds({'kinds': {'input': inf}}))

    def test_huge_numbers_ignored(self):
        for big in (10**400, 1e308, 10**16):
            for u in ({'input_tokens': big, 'output_tokens': 3}, {'kinds': {'input': big, 'output': 3}}):
                self.assertEqual(d.usage_kinds(u), {'output': 3})
            self.assertEqual(d.usage_tokens({'input_tokens': big, 'output_tokens': 3}), 3)
            self.assertIsNone(d.usage_tokens({'input_tokens': big}))
            self.assertIsNone(d.usage_kinds({'input_tokens': big}))

    def test_any_exception_returns_none(self):
        with mock.patch.object(d, '_usage_kinds', side_effect=RuntimeError):
            self.assertIsNone(d.usage_kinds({'input_tokens': 1}))

    def test_ledger_row_carries_usage(self):
        src = open(f'{_util.CORE}/skills/dispatch/dispatch').read()
        self.assertIn("**({'usage': usage} if usage else {})", src)       # the line in log_job
        self.assertGreaterEqual(src.count('usage_kinds('), 2)            # the definition and at least one place that parses usage

    def test_record_args_pass_usage_as_compact_json(self):
        u = {'input': 10, 'cache_read': 900}
        a = d.record_args(115, u, None, None)
        self.assertEqual(a[a.index('--usage') + 1], '{"input":10,"cache_read":900}')
        self.assertIn('--tokens', a)
        self.assertEqual(json.loads(a[a.index('--usage') + 1]), u)

    def test_record_args_omit_usage_when_missing(self):
        a = d.record_args(None, None, None, None)
        self.assertEqual(a, [])
        self.assertNotIn('--usage', d.record_args(5, None, 'x', {'judged_ok': True, 'judged_conf': 0.9}))


class TestBlockThreshold(unittest.TestCase):
    def thr(self, name, left, agent='claude', planned=None):
        w = {'name': name, 'resets_at': NOW + left}
        with mock.patch.object(decide, 'planned_refill', return_value=planned):
            return d.block_threshold(agent, w, NOW, POL)

    def test_window_just_started_uses_policy_caps(self):
        self.assertAlmostEqual(self.thr('week', 7 * DAY), 90)
        self.assertAlmostEqual(self.thr('5h', 5 * HOUR), 85)

    def test_near_reset_floor_decays_to_floor_min(self):
        self.assertAlmostEqual(self.thr('week', 60), 99)                  # the floor drops to floor_min = 1
        self.assertAlmostEqual(self.thr('5h', 60), 99)
        self.assertGreater(self.thr('week', DAY), self.thr('week', 7 * DAY))

    def test_planned_refill_presses_to_the_end(self):
        p = {'press_when_used_pct': 100}
        self.assertEqual(self.thr('week', 7 * DAY, planned=p), 100)
        self.assertAlmostEqual(self.thr('5h', 5 * HOUR, planned=p), 85)   # does not apply to the 5-hour window: still the shrinking floor
        self.assertAlmostEqual(self.thr('5h', 60, planned=p), 99)

    def test_planned_refill_only_for_future_numeric_reset(self):
        p = {'press_when_used_pct': 100}
        with mock.patch.object(decide, 'planned_refill', return_value=p) as m:
            for reset in (None, NOW - 1, NOW):                 # missing or already past: the ordinary floor, without looking at the plan
                m.reset_mock()
                self.assertAlmostEqual(d.block_threshold('claude', {'name': 'week', 'resets_at': reset}, NOW, POL),
                                       100 - decide.keep(POL, 'claude', reset, NOW, 'week')['floor'])
                m.assert_not_called()
            self.assertEqual(d.block_threshold('claude', {'name': 'week', 'resets_at': NOW + 1}, NOW, POL), 100)
        self.assertAlmostEqual(self.thr('week', 7 * DAY, planned=None), 90)   # the plan has expired (None): the ordinary floor

    def test_broken_decide_falls_back_to_old_numbers(self):
        with mock.patch.object(d, '_orchestration', side_effect=ImportError('boom')):
            self.assertEqual(d.block_threshold('claude', {'name': '5h', 'resets_at': NOW + HOUR}, NOW, POL), 90)
            self.assertEqual(d.block_threshold('claude', {'name': 'week', 'resets_at': NOW + HOUR}, NOW, POL), 95)
        with mock.patch.object(decide, 'keep', side_effect=ValueError):
            self.assertEqual(self.thr('week', DAY), 95)


class TestWindowBlocked(unittest.TestCase):
    def blocked(self, name, used, reset):
        with mock.patch.object(decide, 'planned_refill', return_value=None):
            return d.window_blocked('claude', {'name': name, 'used_pct': used, 'resets_at': reset}, NOW, POL)

    def test_before_and_after_natural_reset(self):
        self.assertTrue(self.blocked('5h', 99, NOW + HOUR))          # before the reset: 99% is refused
        self.assertFalse(self.blocked('5h', 99, NOW - 1))            # after the reset with an old reading: counts as 0%
        self.assertFalse(self.blocked('5h', 99, NOW))
        self.assertFalse(self.blocked('week', 100, NOW - DAY))

    def test_below_threshold_and_missing_reset(self):
        self.assertFalse(self.blocked('5h', 10, NOW + HOUR))
        self.assertTrue(self.blocked('week', 100, None))             # no resets_at: go by the reading
        self.assertFalse(self.blocked('week', None, NOW + DAY))

    def test_who_reads_policy_once(self):
        src = open(f'{_util.CORE}/skills/dispatch/dispatch').read()
        self.assertNotIn('block_threshold(key, w, time.time(), _policy())', src)


class TestModelRecorded(unittest.TestCase):
    """model / model_source in dispatch.jsonl: reported > requested > config > default."""
    def setUp(self):
        import vendors
        self.v = vendors

    def test_claude_modelusage_reported(self):
        res = {'modelUsage': {'claude-haiku-5-5': {'inputTokens': 5, 'outputTokens': 1},
                              'claude-sonnet-5-5': {'inputTokens': 900, 'outputTokens': 50}}}
        m = self.v.claude_reported_model(res)
        self.assertEqual(self.v.resolve_model(m, 'sonnet', 'sonnet'), ('claude-sonnet-5-5', 'reported'))

    def test_claude_without_modelusage_uses_requested_then_config(self):
        self.assertIsNone(self.v.claude_reported_model({'usage': {}}))
        self.assertEqual(self.v.resolve_model(None, 'opus', 'sonnet'), ('opus', 'requested'))
        self.assertEqual(self.v.resolve_model(None, None, 'sonnet'), ('sonnet', 'config'))

    def test_codex_jsonl_reported_and_config_fallback(self):
        out = '\n'.join(json.dumps(e) for e in [
            {'type': 'thread.started', 'thread_id': 't1', 'model': 'gpt-5.5-codex'},
            {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'hi'}},
            {'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 2}}])
        self.assertEqual(self.v.resolve_model(self.v.parse_codex_jsonl(out)['model'], None, None), ('gpt-5.5-codex', 'reported'))
        out2 = '\n'.join(json.dumps(e) for e in [{'type': 'turn.completed', 'usage': {}}])
        self.assertIsNone(self.v.parse_codex_jsonl(out2)['model'])
        import os, tempfile
        d = tempfile.mkdtemp()
        open(f'{d}/config.toml', 'w').write('model = "gpt-5.5"\n[profiles.x]\nmodel = "other"\n')
        with mock.patch.dict(os.environ, {'CODEX_HOME': d}):
            cfg = self.v.codex_config_model()
        self.assertEqual(self.v.resolve_model(None, None, cfg), ('gpt-5.5', 'config'))

    def test_grok_without_model_is_default(self):
        r = self.v.parse_grok_json(json.dumps({'text': 'ok', 'stopReason': 'end_turn', 'sessionId': 's'}))
        self.assertIsNone(r['model'])
        self.assertEqual(self.v.resolve_model(r['model'], None, None), ('default', 'default'))
        r2 = self.v.parse_grok_json(json.dumps({'text': 'ok', 'stopReason': 'end_turn', 'model': 'grok-4'}))
        self.assertEqual(self.v.resolve_model(r2['model'], None, None), ('grok-4', 'reported'))


class TestResolveWorkModel(unittest.TestCase):
    """Work mode without --model: look up crew_default by the card's grade; do not fall back to default_model of the providers."""
    def setUp(self):
        import os, shutil, tempfile
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        os.makedirs(f'{self.root}/orchestration'); os.makedirs(f'{self.root}/backlog')
        json.dump({'crew_default': {'simple': ['claude', 'sonnet'], 'dev': ['claude', 'opus']}}, open(f'{self.root}/orchestration/scheduler.json', 'w'))
        json.dump({'tasks': [{'id': 'a', 'grade': 'simple'}, {'id': 'b', 'grade': 'dev'}, {'id': 'c'}]}, open(f'{self.root}/backlog/tasks.json', 'w'))
        p = mock.patch.object(d, 'ORCHESTRATION', f'{self.root}/orchestration'); p.start(); self.addCleanup(p.stop)

    def r(self, request=None, to='claude', mode='work'):
        return d.resolve_work_model(mock.Mock(mode=mode, request=request, to=to, kind='write'))

    def test_grades(self):
        self.assertEqual(self.r('b')[0], 'opus')
        self.assertEqual(self.r('a')[0], 'sonnet')
        self.assertTrue(self.r('a')[1].startswith('resolved:'))

    def test_no_card_or_no_grade_is_dev(self):
        for req in (None, 'zzz', 'c'):
            self.assertEqual(self.r(req)[0], 'opus')

    def test_read_mode_untouched(self):
        self.assertEqual(self.r('a', mode='read'), (None, None))

    def test_other_vendor_uses_choose_model(self):
        with mock.patch.object(d, '_orchestration') as o:
            o.return_value.choose_model.return_value = ('gpt-x', 'why', {})
            self.assertEqual(self.r('b', to='codex')[0], 'gpt-x')

    def test_blocker2_matrix_cell_and_effort_without_model(self):
        """work with --request and without --model: use the matrix cell and its effort; a cell with shipped values follows crew_default."""
        a = mock.Mock(mode='work', request='b', to='claude', kind='write', effort=None)
        with mock.patch.object(d, '_orchestration') as o:
            o.return_value.matrix_model.return_value = ('fable', 'high', 'matrix:mine')
            self.assertEqual(d.resolve_work_model(a), ('fable', 'resolved:matrix:mine[dev] (card-grade:dev)'))
            o.return_value.matrix_model.assert_called_with('claude', 'dev')
            self.assertEqual(a.effort, 'high')
            o.return_value.matrix_model.return_value = ('opus', None, 'matrix:shipped')
            self.assertTrue(self.r('b')[1].startswith('resolved:crew_default'))

    def test_blocker5_local_effort_dropped_in_reply(self):
        """dispatch ask local --effort high: the reply (JSON and text) shows effort_dropped too."""
        import contextlib, io
        prov = json.load(open(f'{_util.CORE}/skills/dispatch/providers.json'))['local']
        flow = dict.fromkeys(('parent', 'request', 'round', 'region', 'brokered', 'role'), None) | {'id': 'j1'}
        for as_json in (True, False):
            a = mock.Mock(effort='high', model=None, task='hi', timeout=1, json=as_json, to='local')
            out = io.StringIO()
            with mock.patch.object(d, 'log'), mock.patch('urllib.request.urlopen', side_effect=OSError), \
                    contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                d.run_ask(a, prov, 'claude', 0, {}, [], flow, None)
            self.assertIn('effort_dropped', out.getvalue())
            if as_json:
                self.assertTrue(json.loads(out.getvalue())['effort_dropped'])

    def test_r2_blocker5_aistudio_effort_dropped_in_reply(self):
        """dispatch ask aistudio --effort high succeeds: JSON and text both show effort_dropped."""
        import contextlib, io
        flow = dict.fromkeys(('parent', 'request', 'round', 'region', 'brokered', 'role'), None) | {'id': 'j1'}
        ai = mock.Mock(Refused=type('R', (Exception,), {}), SetupError=type('S', (Exception,), {}))
        ai.ask.return_value = {'reply': 'ok', 'model': 'm'}
        for as_json in (True, False):
            a = mock.Mock(effort='high', model=None, task='hi', json=as_json, to='aistudio', mode='read', worktree=None,
                          use_worktree=None, resume=None, public=True)
            out = io.StringIO()
            with mock.patch.object(d, 'log'), mock.patch.object(d, '_aistudio', return_value=ai), \
                    contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
                d.run_ask(a, {'kind': 'aistudio'}, 'claude', 0, {}, [], flow, None)
            self.assertIn('effort_dropped', out.getvalue())
            if as_json:
                self.assertTrue(json.loads(out.getvalue())['effort_dropped'])

    def test_unresolvable_is_none(self):
        with mock.patch.object(d, '_orchestration', side_effect=RuntimeError):
            self.assertEqual(self.r('b', to='codex'), (None, None))


class TestClaudeStaleWindows(unittest.TestCase):
    def _q(self, fable_age, with_fable=True):
        import os, tempfile
        t = tempfile.mkdtemp()
        now = int(__import__('time').time())
        j = {'checked_at': now, 'five_hour': {'used_pct': 40, 'resets_at': now + 3600, 'checked_at': now},
             'seven_day': {'used_pct': 60, 'resets_at': now + DAY, 'checked_at': now}}
        if with_fable:
            j['fable_week'] = {'used_pct': 71, 'resets_at': now + DAY, 'checked_at': now - fable_age}
        os.makedirs(t + '/u')
        json.dump(j, open(t + '/u/claude.json', 'w'))
        with mock.patch.object(d, 'USAGE_DIR', t + '/u'), mock.patch.object(d, 'CLAUDE_STATUS', t + '/none.json'):
            return d.quota_claude(False), now

    def test_same_time_not_stale(self):
        q, _ = self._q(0)
        self.assertFalse(any(w['stale'] for w in q['windows']))
        self.assertNotIn('可能過期', d.fmt_quota(q))

    def test_old_fable_marked_with_own_time(self):
        q, now = self._q(3 * HOUR)
        w = {x['name']: x for x in q['windows']}
        self.assertTrue(w['fable_week']['stale'])
        self.assertFalse(w['5h']['stale'])
        self.assertIn(f'({d.taipei(now - 3 * HOUR)[-5:]} 讀,可能過期)', d.fmt_quota(q))

    def test_older_but_not_stale_shows_own_time(self):
        q, now = self._q(20 * 60)
        out = d.fmt_quota(q)
        self.assertFalse(any(w['stale'] for w in q['windows']))
        self.assertIn(f'({d.taipei(now - 20 * 60)[-5:]} 讀)', out)
        self.assertNotIn('可能過期', out)

    def test_missing_fable_week_ok(self):
        q, _ = self._q(0, with_fable=False)
        self.assertEqual([w['name'] for w in q['windows']], ['5h', 'week'])
        d.fmt_quota(q)


class TestFableProbeUsesUsageCommand(unittest.TestCase):
    def go(self, fable_age, usage_gives_fable, fails_before=0):
        import datetime, os, tempfile, time
        t, now = tempfile.mkdtemp(), int(time.time())
        os.makedirs(t + '/u')
        doc = {'checked_at': now, 'fable_week': {'used_pct': 50, 'resets_at': now + DAY, 'checked_at': now - fable_age}}
        json.dump(doc, open(t + '/u/claude.json', 'w'))
        json.dump({'fails': fails_before}, open(t + '/u/usage-command-fails.json', 'w'))
        calls, cat = [], mock.Mock(role_tiers=lambda: {'claude': ['fable', 'haiku']})

        def run(cmd, **k):
            calls.append(cmd[1:])
            if usage_gives_fable and '--model' not in cmd:
                doc['fable_week']['checked_at'] = int(time.time())
                json.dump(doc, open(t + '/u/claude.json', 'w'))
        with mock.patch.object(d, 'USAGE_DIR', t + '/u'), mock.patch.object(d, 'CLAUDE_STATUS', t + '/none.json'), \
                mock.patch.object(d.shutil, 'which', return_value='/x'), mock.patch.object(d, '_orchestration', return_value=cat), \
                mock.patch.object(d.subprocess, 'run', side_effect=run), \
                mock.patch.object(d._cu(), 'TZ', datetime.timezone(datetime.timedelta(hours=12 - (now // 3600) % 24))):   # stay out of quiet hours
            d.fable_probe()
        return calls, json.load(open(t + '/u/usage-command-fails.json'))['fails']

    def test_fresh_reading_no_probe(self):
        self.assertEqual(self.go(10 * 60, True), ([], 0))

    def test_success_resets_failure_count(self):       # two failed readings, then /usage works: the count is zero again and no paid probe is sent
        self.assertEqual(self.go(10 * 60, True, fails_before=2), ([], 0))

    def test_stale_uses_usage_and_fable_probe_only_after_repeated_failures(self):
        self.assertEqual(self.go(4 * HOUR, True, fails_before=1), ([['--write', mock.ANY]], 0))
        self.assertEqual(self.go(4 * HOUR, False), ([['--write', mock.ANY]], 1))
        calls, fails = self.go(4 * HOUR, False, fails_before=1)
        self.assertEqual((calls[-1][:2], fails), (['--model', 'fable'], 2))


if __name__ == '__main__':
    unittest.main()
