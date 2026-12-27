"""Claude quota readings (skills/claude-usage/claude_usage.py) and the advice on manual resets (orchestration/resets.py). Fixed stream-json
pieces: Haiku's (only five_hour / seven_day) and Fable's (one more, seven_day_overage_included → fable_week). Claude is not called."""
import _util  # noqa: F401  replaces HOME first
import datetime, json, os, shutil, subprocess, tempfile, time, unittest
from unittest import mock

cu = _util.load('claude_usage', f'{_util.CORE}/skills/claude-usage/claude_usage.py')
import resets
from rules import outside

NOW = 1_796_119_500          # 2026-12-01 18:05 in Taipei (a Tuesday)
TZ = datetime.timezone(datetime.timedelta(hours=8))
d = _util.load('dispatch_for_quiet', f'{_util.CORE}/skills/dispatch/dispatch')
RULE = [{'id': 'trading_window', 'params': {'window': ['22:30', '01:15']}}]


def at(hm):
    """HH:MM on the day of NOW (Taipei)."""
    h, m = map(int, hm.split(':'))
    return datetime.datetime.fromtimestamp(NOW, TZ).replace(hour=h, minute=m, second=0).timestamp()


def ev(windows, top='seven_day'):
    return json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {
        'status': 'allowed', 'rateLimitType': top, 'overageStatus': 'rejected',
        'unifiedWindows': {k: {'utilization': u, 'resetsAt': r, 'status': s} for k, (u, r, s) in windows.items()}}})


HAIKU = [json.dumps({'type': 'system', 'subtype': 'init'}),
         ev({'five_hour': (0.39, NOW + 7000, 'allowed'), 'seven_day': (0.74, NOW + 165000, 'allowed')}),
         json.dumps({'type': 'result', 'result': 'ok'})]
FABLE = [ev({'five_hour': (0.41, NOW + 7000, 'allowed'), 'seven_day': (0.75, NOW + 165000, 'allowed'),
             'seven_day_overage_included': (0.77, NOW + 165000, 'allowed_warning')}, top='seven_day_overage_included'),
         json.dumps({'type': 'result', 'result': 'ok'})]


class TestParse(unittest.TestCase):
    def test_haiku_windows(self):
        r = cu.parse_info(cu.last_event(HAIKU), NOW, 'haiku')
        self.assertEqual(r['five_hour']['used_pct'], 39)
        self.assertEqual(r['seven_day']['used_pct'], 74)
        self.assertNotIn('fable_week', r)
        self.assertEqual(r['seven_day']['checked_at'], NOW)
        self.assertEqual(r['probe_model'], 'haiku')

    def test_fable_mapping(self):
        r = cu.parse_info(cu.last_event(FABLE), NOW)
        self.assertEqual(r['fable_week']['used_pct'], 77)
        self.assertEqual(r['fable_week']['status'], 'allowed_warning')
        self.assertEqual(r['fable_week']['resets_at'], r['seven_day']['resets_at'])
        self.assertNotIn('seven_day_overage_included', r)

    def test_generic_and_hostile_keys(self):
        info = {'unifiedWindows': {'seven_day_opus': {'utilization': 0.1, 'resetsAt': NOW + 10}, 'status': {'utilization': 0.5},
                                   'Bad Key!': {'utilization': 0.2}, 'five_hour': {'utilization': 'x'}}}
        r = cu.parse_info(info, NOW)
        self.assertEqual(r['seven_day_opus']['used_pct'], 10)
        self.assertNotIn('Bad Key!', r)
        self.assertNotIn('five_hour', r)
        self.assertNotIsInstance(r.get('status'), dict)

    def test_old_format_and_nothing(self):
        r = cu.parse_info({'rateLimitType': 'five_hour', 'utilization': 0.5, 'resetsAt': NOW + 60}, NOW)
        self.assertEqual(r['five_hour']['used_pct'], 50)
        self.assertIsNone(cu.parse_info(None))
        self.assertIsNone(cu.parse_info(cu.last_event(['not json', '{"type":"result"}'])))


class TestMerge(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        p = mock.patch.object(cu, 'LOCK', f'{self.d}/lock')
        p.start(); self.addCleanup(p.stop)

    def test_newest_wins_per_window(self):
        fable = cu.parse_info(cu.last_event(FABLE), NOW - 3600)
        haiku = cu.parse_info(cu.last_event(HAIKU), NOW)
        m = cu.merge(haiku, fable)
        self.assertEqual(m['seven_day']['used_pct'], 74)            # the new haiku reading
        self.assertEqual(m['fable_week']['used_pct'], 77)           # only the old Fable reading has it: keep it
        self.assertEqual(m['fable_week']['checked_at'], NOW - 3600)
        self.assertEqual(m['checked_at'], NOW)
        self.assertEqual(cu.merge(fable, haiku), m)                  # the order does not matter

    def test_older_never_overwrites_newer(self):
        path = f'{self.d}/claude.json'
        cu.write(path, cu.parse_info(cu.last_event(HAIKU), NOW))
        cu.write(path, cu.parse_info(cu.last_event(FABLE), NOW - 600))      # an old reading that arrives late
        d = json.load(open(path))
        self.assertEqual(d['five_hour']['used_pct'], 39)
        self.assertEqual(d['fable_week']['used_pct'], 77)
        self.assertEqual(d['checked_at'], NOW)

    def test_legacy_file_without_window_timestamps(self):
        old = {'checked_at': NOW - 100, 'five_hour': {'used_pct': 10, 'resets_at': NOW}, 'seven_day': {'used_pct': 20, 'resets_at': NOW}}
        m = cu.merge(old, cu.parse_info(cu.last_event(FABLE), NOW - 50))
        self.assertEqual(m['seven_day']['used_pct'], 75)
        self.assertEqual(cu.windows(old)['five_hour']['checked_at'], NOW - 100)

    def test_record_stream(self):
        path = f'{self.d}/claude.json'
        self.assertEqual(cu.record_stream(FABLE, path, 'fable', NOW), ['fable_week', 'five_hour', 'seven_day'])
        self.assertEqual(json.load(open(path))['source'], 'job')
        self.assertEqual(cu.record_stream(['{"type":"result"}'], path), [])

    def test_cli_parse(self):
        raw = f'{self.d}/raw.jsonl'
        open(raw, 'w').write('\n'.join(FABLE) + '\n')
        env = _util.safe_env(self.d)
        r = subprocess.run(['python3', f'{_util.CORE}/skills/claude-usage/claude_usage.py', 'parse', raw, '--json', '--model', 'fable', '--write', f'{self.d}/u.json'],
                           capture_output=True, text=True, env=env, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)['fable_week']['used_pct'], 77)
        self.assertEqual(json.load(open(f'{self.d}/u.json'))['probe_model'], 'fable')
        open(raw, 'w').write('{"type":"result"}\n')
        self.assertEqual(subprocess.run(['python3', f'{_util.CORE}/skills/claude-usage/claude_usage.py', 'parse', raw], capture_output=True, env=env, timeout=20).returncode, 2)


class TestFableProbe(unittest.TestCase):
    T = ['fable', 'opus', 'sonnet', 'haiku']
    at = staticmethod(at)

    def setUp(self):
        self.enterContext(mock.patch.object(outside, '_env_rules', return_value=RULE))

    def test_rules(self):
        now = self.at('14:00')
        fresh = {'fable_week': {'used_pct': 5, 'checked_at': now - 2 * 3600}}
        stale = {'fable_week': {'used_pct': 5, 'checked_at': now - 4 * 3600}}
        self.assertFalse(cu.fable_probe_due(fresh, self.T, now)[0])
        self.assertEqual(cu.fable_probe_due(stale, self.T, now), (True, 'fable'))
        self.assertTrue(cu.fable_probe_due({}, self.T, now)[0])
        self.assertFalse(cu.fable_probe_due({}, ['opus', 'sonnet'], now)[0])

    def test_window_rolled_over_since_the_reading_probes_now(self):
        now = self.at('14:00')
        rolled = {'fable_week': {'used_pct': 88, 'checked_at': now - 1800, 'resets_at': now - 60}}
        current = {'fable_week': {'used_pct': 88, 'checked_at': now - 1800, 'resets_at': now + 3600}}
        reread = {'fable_week': {'used_pct': 0, 'checked_at': now - 30, 'resets_at': now + 7 * 86400}}
        self.assertEqual(cu.fable_probe_due(rolled, self.T, now), (True, 'fable'))   # read 30 min ago, but before the reset
        self.assertFalse(cu.fable_probe_due(current, self.T, now)[0])
        self.assertFalse(cu.fable_probe_due(reread, self.T, now)[0])
        self.assertFalse(cu.fable_probe_due(rolled, self.T, self.at('23:10'))[0])   # quiet window still wins


class TestQuietWindow(unittest.TestCase):
    """Both callers (who --due and the Fable probe) skip the reading only during the hours given in the environment settings."""
    def reads(self, rules, hm):
        with mock.patch.object(outside, '_env_rules', return_value=rules), mock.patch.object(d.time, 'time', return_value=at(hm)), \
                mock.patch.object(d, 'providers', return_value={}), mock.patch.object(d, '_estimate'), \
                mock.patch.object(d, 'fable_probe') as probe:
            d.refresh_due()
            return probe.called, cu.fable_probe_due({}, ['fable'], at(hm))[0]

    def test_no_rule_never_skips(self):
        self.assertEqual(self.reads([], '23:10'), (True, True))

    def test_rule_edges(self):
        for hm, read in (('22:29', True), ('22:30', False), ('23:10', False), ('01:14', False), ('01:15', True)):
            with self.subTest(hm=hm):
                self.assertEqual(self.reads(RULE, hm), (read, read))

    def test_due_listing_in_window_asks_no_vendor(self):
        ps = {k: {'label': k, 'bin': k, 'quota': k} for k in ('antigravity', 'codex', 'grok')}
        with mock.patch.object(outside, '_env_rules', return_value=RULE), mock.patch.object(d.time, 'time', return_value=at('00:40')), \
                mock.patch.multiple(d, providers=lambda: ps, rjson=lambda p: None, _wjson=mock.DEFAULT, _estimate=mock.DEFAULT, print=mock.DEFAULT, create=True), \
                mock.patch.object(d.shutil, 'which', return_value='x'), mock.patch.object(d.readiness, 'local_signed_in', return_value=True), \
                mock.patch.object(d.subprocess, 'run') as run, mock.patch.object(d.vendors, 'app_server_rpc') as codex, mock.patch.object(d.vendors, 'grok_acp_rpc') as grok:
            d.cmd_who(mock.Mock(due=True, refresh=True, refresh_only='antigravity', json=True))
        self.assertEqual((run.called, codex.called, grok.called), (False, False, False))

    def crossing(self, rules, slow):
        """Start --due at 22:29:59; reading the vendor slow takes 2 seconds. Returns who was really asked: [(vendor, time)]."""
        clock, asked = [at('22:29') + 59], []

        def reader(key):
            def read(refresh):
                if refresh is not None:
                    asked.append((key, datetime.datetime.fromtimestamp(clock[0], TZ).strftime('%H:%M:%S')))
                    clock[0] += 2 if key == slow else 0
                return {'windows': [], 'checked_at': int(clock[0]) if key == slow else 0}
            return read
        keys = ('claude', 'antigravity', 'codex')
        ps = {k: {'label': k, 'bin': k, 'quota': k} for k in keys}
        with mock.patch.object(outside, '_env_rules', return_value=rules), mock.patch.object(d.time, 'time', side_effect=lambda: clock[0]), \
                mock.patch.multiple(d, providers=lambda: ps, QUOTA={k: reader(k) for k in keys}, rjson=lambda p: None, _wjson=mock.DEFAULT,
                                    _estimate=mock.DEFAULT, print=mock.DEFAULT, create=True) as m, \
                mock.patch.object(d.shutil, 'which', return_value='x'), mock.patch.object(d.readiness, 'local_signed_in', return_value=True), \
                mock.patch.object(d.subprocess, 'run') as run:
            m['_estimate'].return_value.due.return_value = {}
            m['_estimate'].return_value.reset_unread.return_value = False
            d.cmd_who(mock.Mock(due=True, refresh=False, refresh_only=None, json=True))
        return asked, run.called

    def test_round_crossing_into_the_window_stops_before_the_next_vendor(self):
        asked, ran = self.crossing(RULE, 'claude')
        self.assertEqual(({k for k, _ in asked}, {t for _, t in asked}, ran), ({'claude'}, {'22:29:59'}, False))
        asked, ran = self.crossing(RULE, 'codex')       # only the last vendor runs into the window: Fable probe and model listing are skipped too
        self.assertEqual(({t for _, t in asked}, ran), ({'22:29:59'}, False))
        asked, _ = self.crossing([], 'claude')          # no rule set: every vendor is asked as usual
        self.assertEqual({k for k, _ in asked}, {'claude', 'antigravity', 'codex'})

    def test_fable_read_crossing_into_the_window_does_not_probe_again(self):
        clock = [at('22:29') + 59]
        with mock.patch.object(outside, '_env_rules', return_value=RULE), mock.patch.object(d.time, 'time', side_effect=lambda: clock[0]), \
                mock.patch.multiple(d, rjson=lambda p: {'fails': 1}, _wjson=mock.DEFAULT) as m, mock.patch.object(d.os, 'makedirs'), \
                mock.patch.object(d.shutil, 'which', return_value='x'), \
                mock.patch.object(d.subprocess, 'run', side_effect=lambda *a, **k: clock.__setitem__(0, clock[0] + 2)) as run:
            d.fable_probe()
        self.assertEqual((run.call_count, m['_wjson'].called), (1, False))


class TestResets(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.path = f'{self.d}/claude-resets.json'
        json.dump({'resets': [{'kind': 'full', 'expires': '2026-12-11T06:00+08:00', 'used': False},
                              {'kind': 'fable', 'expires': '2027-03-09T15:59+08:00', 'used': False}]}, open(self.path, 'w'))
        for attr, val in (('RESETS', self.path), ('HISTORY', f'{self.d}/none.jsonl')):
            p = mock.patch.object(resets, attr, val)
            p.start(); self.addCleanup(p.stop)
        p = mock.patch('estimate.arthur_expected', return_value=(0.0, False))
        p.start(); self.addCleanup(p.stop)

    def usage(self, week, week_h, fable=None, fable_h=None):
        u = {'seven_day': {'used_pct': week, 'resets_at': NOW + week_h * 3600}}
        if fable is not None:
            u['fable_week'] = {'used_pct': fable, 'resets_at': NOW + fable_h * 3600}
        return u

    def test_value_heuristic(self):
        # 36 h at full speed use about 50%. The reserve falls to 0; 100 − 90 − floor_min(1) = 9 can be used without a reset, so it gains 41
        self.assertEqual(resets.value('full', 90, 36, NOW, hist=[]), (41, 0.46, mock.ANY))
        self.assertEqual(resets.value('full', 90, 100, NOW, hist=[])[0], 90)
        self.assertEqual(resets.value('full', 0, 100, NOW, hist=[])[0], 0)

    def test_value_measured_burn(self):
        hist = [{'ts': NOW - 20 * 3600, 'pool': 'claude@x', 'window': 'week', 'used': 50, 'resets_at': NOW + 1e5},
                {'ts': NOW - 100, 'pool': 'claude@x', 'window': 'week', 'used': 90, 'resets_at': NOW + 1e5}]
        v, frac, basis = resets.value('full', 90, 30, NOW, hist=hist)      # 2%/h × 30 h = 60; 9 can be used without a reset: 51
        self.assertEqual((v, frac), (51, 0.57))
        self.assertIn('measured', basis)

    def test_value_capped_by_five_hour_windows(self):
        """With the 5-hour limit, even full speed uses only 30%: a reset gains at most 30 − 9 = 21."""
        v, frac, basis = resets.value('full', 90, 100, NOW, hist=[], achievable=30)
        self.assertEqual(v, 21)
        self.assertIn('5-hour limits', basis)
        # advice uses decide.feasibility: 10 hours left (two 5-hour windows, about 15% each without evidence)
        u = self.usage(90, 10)
        self.assertEqual(resets.achievable('full', u, NOW), 30.0)
        self.assertIsNone(resets.achievable('fable', u, NOW))

    def test_press_full_when_high_and_far(self):
        a = resets.advice(self.usage(90, 60), NOW, hist=[])
        self.assertEqual(len(a), 1)
        self.assertEqual((a[0]['kind'], a[0]['reason']), ('full', 'press'))
        self.assertTrue(a[0]['text'].startswith('Press Full reset now — about 74% more of the week before Fri 06:05'))

    def test_no_press_when_low_or_close(self):
        self.assertEqual(resets.advice(self.usage(70, 60), NOW, hist=[]), [])
        self.assertEqual(resets.advice(self.usage(95, 10), NOW, hist=[]), [])

    def test_used_or_expired_are_quiet(self):
        d = json.load(open(self.path)); d['resets'][0]['used'] = True; json.dump(d, open(self.path, 'w'))
        self.assertEqual(resets.advice(self.usage(95, 60), NOW, hist=[]), [])
        self.assertEqual(resets.advice(self.usage(95, 60), resets.parse_ts('2026-12-12T00:00+08:00'), hist=[]), [])

    def test_expiry_reminder(self):
        now = resets.parse_ts('2026-12-09T12:00+08:00')
        a = resets.advice({'seven_day': {'used_pct': 30, 'resets_at': now + 3 * 86400}}, now, hist=[])
        self.assertEqual([(x['kind'], x['reason']) for x in a], [('full', 'expiring')])
        self.assertIn('Full reset expires Fri 06:00 unused', a[0]['text'])
        self.assertEqual(resets.advice({}, resets.parse_ts('2026-12-08T00:00+08:00'), hist=[]), [])

    def test_fable_reset_against_fable_window(self):
        a = resets.advice(self.usage(50, 60, fable=92, fable_h=60), NOW, hist=[])
        self.assertEqual([(x['kind'], x['reason']) for x in a], [('fable', 'press')])
        self.assertIn('more of the Fable allowance', a[0]['text'])
        self.assertEqual(resets.advice(self.usage(50, 60), NOW, hist=[]), [])     # no Fable reading: do not guess

    def test_mark_used(self):
        r = resets.mark_used('full', 'arthur', NOW)
        self.assertTrue(r['used'])
        d = json.load(open(self.path))
        self.assertEqual(d['resets'][0]['used_at'], NOW)
        self.assertFalse(d['resets'][1]['used'])
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            resets.mark_used('full', 'arthur')
        with self.assertRaises(ValueError):
            resets.mark_used('bogus', 'arthur')
        self.assertEqual([(r['kind'], r['used']) for r in resets.public(NOW)], [('full', True), ('fable', False)])


USAGE_OUT = """Current session: 25% used \u00b7 resets Dec 5, 4pm (UTC)
Current week (all models): 86% used \u00b7 resets Dec 10, 8am (UTC)
Current week (Fable): 99% used \u00b7 resets Dec 10, 8am (UTC)

What's contributing to your usage?
  74%  Start fresh when you switch tasks \u00b7 run /clear
"""
UTC = datetime.timezone.utc


class TestUsageCommand(unittest.TestCase):
    NOW = int(datetime.datetime(2026, 12, 5, 14, 50, tzinfo=UTC).timestamp())

    def test_three_windows(self):
        r = cu.parse_usage_text(USAGE_OUT, self.NOW)
        self.assertEqual((r['five_hour']['used_pct'], r['seven_day']['used_pct'], r['fable_week']['used_pct']), (25, 86, 99))
        self.assertEqual((r['five_hour']['resets_at'], r['seven_day']['resets_at']), (int(datetime.datetime(2026, 12, 5, 16, tzinfo=UTC).timestamp()),
                                                                                    int(datetime.datetime(2026, 12, 10, 8, tzinfo=UTC).timestamp())))
        self.assertEqual((r['fable_week']['resets_taipei'], r['fable_week']['model']), ('12/10 16:00', 'fable'))
        self.assertNotIn('clear', json.dumps(r))

    def test_minutes_and_year_rollover(self):
        now = int(datetime.datetime(2026, 12, 30, 23, 0, tzinfo=UTC).timestamp())
        r = cu.parse_usage_text('Current week (all models): 3% used \u00b7 resets Jan 2, 7:59am (UTC)\n'
                                'Current session: 1% used \u00b7 resets Dec 31, 12:30am (UTC)', now)
        self.assertEqual(r['seven_day']['resets_at'], int(datetime.datetime(2027, 1, 2, 7, 59, tzinfo=UTC).timestamp()))
        self.assertEqual(r['five_hour']['resets_at'], int(datetime.datetime(2026, 12, 31, 0, 30, tzinfo=UTC).timestamp()))

    def test_without_fable_line(self):
        r = cu.parse_usage_text('\n'.join(l for l in USAGE_OUT.splitlines() if 'Fable' not in l), self.NOW)
        self.assertEqual(sorted(cu.windows(r)), ['five_hour', 'seven_day'])

    def test_newer_format_with_elapsed_time(self):
        r = cu.parse_usage_text('Current session: 28% used \u00b7 4h 25m of 5h \u00b7 resets Dec 23, 8:10am (UTC)\n'
                                'Current week (all models): 56% used \u00b7 day 6 of 7 \u00b7 resets Dec 24, 8am (UTC)\n', 1798011335)
        self.assertEqual((r['five_hour']['used_pct'], r['seven_day']['used_pct']), (28, 56))

    def test_other_time_zones(self):
        """The CLI prints the time zone of the machine it runs on, not always UTC."""
        for zone, five, week in (('Asia/Taipei', 'Dec 6, 12am', 'Dec 10, 4pm'), ('America/New_York', 'Dec 5, 11am', 'Dec 10, 3am'),
                                 ('Asia/Kolkata', 'Dec 5, 9:30pm', 'Dec 10, 1:30pm')):
            r = cu.parse_usage_text(f'Current session: 25% used \u00b7 resets {five} ({zone})\n'
                                    f'Current week (all models): 86% used \u00b7 resets {week} ({zone})\n', self.NOW)
            self.assertIsNotNone(r, zone)
            self.assertEqual((r['five_hour']['resets_at'], r['seven_day']['resets_at']),
                             (int(datetime.datetime(2026, 12, 5, 16, tzinfo=UTC).timestamp()), int(datetime.datetime(2026, 12, 10, 8, tzinfo=UTC).timestamp())), zone)
        self.assertIsNone(cu.parse_usage_text('Current session: 25% used \u00b7 resets Dec 5, 4pm (Mars/Base)', self.NOW))

    def test_reset_in_the_next_year_carries_the_year(self):
        """From Dec 31 on, the weekly reset is in January and the CLI adds the year."""
        now = int(datetime.datetime(2026, 12, 31, 11, 0, tzinfo=UTC).timestamp())
        r = cu.parse_usage_text('Current session: 11% used \u00b7 resets Dec 31, 1pm (UTC)\n'
                                'Current week (all models): 1% used \u00b7 resets Jan 7, 2027, 8am (UTC)\n', now)
        self.assertIsNotNone(r)
        self.assertEqual(r['seven_day']['resets_at'], int(datetime.datetime(2027, 1, 7, 8, tzinfo=UTC).timestamp()))

    def test_unused_window_has_no_reset_time(self):
        """Right after a reset the CLI leaves out the reset time: that is 0% used, not an unreadable answer."""
        r = cu.parse_usage_text('Current session: 0% used\nCurrent week (all models): 56% used \u00b7 resets Dec 10, 8am (UTC)\n', self.NOW)
        self.assertIsNotNone(r)
        self.assertEqual((r['five_hour']['used_pct'], r['five_hour']['resets_at'], r['seven_day']['used_pct']), (0, None, 56))
        self.assertNotIn('None', cu.summary(r))
        for odd in ('Current session: 40% used\n', 'Current session: 0% used \u00b7 resets soon\n'):      # still not trusted
            self.assertIsNone(cu.parse_usage_text(odd, self.NOW), odd)

    def test_odd_offset_and_repeated_hour(self):
        for zone, offset in (('Asia/Kathmandu', 345), ('Australia/Eucla', 525)):
            when = self.NOW + 3600
            local = datetime.datetime.fromtimestamp(when, datetime.timezone(datetime.timedelta(minutes=offset)))
            r = cu.parse_usage_text(f'Current session: 1% used \u00b7 resets {local:%b %d, %I:%M%p} ({zone})', self.NOW)
            self.assertEqual(r['five_hour']['resets_at'], when, zone)
        # The hour in which New York sets its clocks back: after 06:00 UTC on the first Sunday of November, 1 o'clock comes a second time.
        nov = datetime.datetime.fromtimestamp(self.NOW, UTC).replace(month=11, day=1, hour=6, minute=0)
        back = int((nov + datetime.timedelta(days=(6 - nov.weekday()) % 7)).timestamp())
        now = back - 40 * 60                      # the first 1:20
        day = datetime.datetime.fromtimestamp(back, UTC)
        for text in ('1:10am', f'{day:%b %d}, 1:10am'):
            r = cu.parse_usage_text(f'Current session: 1% used \u00b7 resets {text} (America/New_York)', now)
            self.assertEqual(r['five_hour']['resets_at'], back + 10 * 60, text)

    def test_changed_main_line_is_unrecognised(self):
        for head in ('Current session', 'Current week (all models)'):
            changed = '\n'.join(l.replace('% used', '% consumed') if l.startswith(head) else l for l in USAGE_OUT.splitlines())
            self.assertIsNone(cu.parse_usage_text(changed, self.NOW), head)

    def test_unrecognised_is_none(self):
        for bad in ('', None, 'Error: not logged in', 'Current session: lots used', b'\xff', 12):
            self.assertIsNone(cu.parse_usage_text(bad, self.NOW))


class TestUsageLeapDay(unittest.TestCase):
    def test_feb29_reset_in_non_leap_year_keeps_other_windows(self):
        now = int(datetime.datetime(2028, 2, 28, 12, tzinfo=datetime.timezone.utc).timestamp())   # from the fixed now: 2029 has no 29 February
        r = cu.parse_usage_text('Current session: 25% used \u00b7 resets Feb 29, 4pm (UTC)\n'
                                'Current week (all models): 3% used \u00b7 resets Mar 3, 7am (UTC)\n', now)
        self.assertEqual(r['five_hour']['resets_at'], now + 28 * 3600)
        self.assertEqual(r['seven_day']['used_pct'], 3)


class TestUsageScript(unittest.TestCase):
    """claude-usage.sh with a fake claude on a temporary PATH: record how it is called."""
    def run_sh(self, usage_ok):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True); os.makedirs(f'{d}/bin')
        out = usage_ok if isinstance(usage_ok, str) else USAGE_OUT if usage_ok else 'Unknown command\n'
        open(f'{d}/usage.txt', 'w').write(out)
        open(f'{d}/raw.jsonl', 'w').write('\n'.join(HAIKU) + '\n')
        open(f'{d}/bin/claude', 'w').write(f'#!/bin/sh\necho "$*" >> {d}/calls\nif [ "$2" = /usage ]; then cat {d}/usage.txt; else cat {d}/raw.jsonl; fi\n')
        os.chmod(f'{d}/bin/claude', 0o755)
        env = _util.safe_env(d); env['PATH'] = f'{d}/bin:' + env['PATH']
        r = subprocess.run([f'{_util.CORE}/skills/claude-usage/claude-usage.sh', '--json', '--write', f'{d}/u.json'],
                           capture_output=True, text=True, env=env, timeout=60)
        return r, open(f'{d}/calls').read().splitlines(), json.load(open(f'{d}/u.json'))

    def test_usage_ok_no_haiku(self):
        r, calls, u = self.run_sh(True)
        self.assertEqual((r.returncode, calls), (0, ['-p /usage']), r.stderr)
        self.assertEqual((u['source'], u['fable_week']['used_pct']), ('usage-command', 99))

    def test_usage_fails_falls_back_to_haiku(self):
        r, calls, u = self.run_sh(False)
        self.assertEqual((r.returncode, len(calls), '--model haiku' in calls[-1]), (0, 2, True), r.stderr)
        self.assertEqual((u['source'], u['five_hour']['used_pct']), ('probe', 39))

    def test_unknown_zone_says_why(self):
        before, _, after = USAGE_OUT.rpartition('(UTC)')  # only the Fable line has an unknown time zone
        r, calls, u = self.run_sh(before + '(Mars/Base)' + after)
        self.assertEqual((len(calls), u['source']), (2, 'probe'), r.stderr)
        self.assertIn("'Mars/Base'", r.stderr)

    def test_usage_is_asked_in_utc(self):
        with open(f'{_util.CORE}/skills/claude-usage/claude-usage.sh') as f:
            self.assertIn('TZ=UTC timeout 60 claude -p "/usage"', f.read())

    def test_partial_read_falls_back_to_haiku(self):
        r, calls, u = self.run_sh(USAGE_OUT.replace('25% used', '25% consumed'))
        self.assertEqual((r.returncode, len(calls), u['source']), (0, 2, 'probe'), r.stderr)


if __name__ == '__main__':
    unittest.main()
