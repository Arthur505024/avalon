"""Quota view (orchestration/quota_view.py): projections, attribution with whole-percent readings, error band, vendor without a reader."""
import os, sys, unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'orchestration'))
import quota_view  # noqa: E402

H = 3600
NOW = 1_000_000 * H
POOL = 'claude@abc'
PM = {('claude', 'hub'): {'pool': POOL}}
PROVIDERS = {'_note': 'x', 'claude': {'quota': 'claude'}, 'local': {}, 'codex': {'quota': 'codex'}}


def reading(ts, used, resets_at, window='5h'):
    return {'ts': ts, 'pool': POOL, 'window': window, 'used': used, 'resets_at': resets_at, 'agent': 'claude'}


def build(history, ledger=(), k=2.0):
    orig = quota_view.estimate.equiv_usd
    quota_view.estimate.equiv_usd = lambda r: (r.get('usd'), 'ok')
    try:
        return quota_view.build(history=list(history), ledger=list(ledger), providers=PROVIDERS, now=NOW, pm=PM, k_of=lambda a, w: k)
    finally:
        quota_view.estimate.equiv_usd = orig


def job(ts, usd):
    return {'ts': ts, 'to': 'claude', 'env': 'hub', 'usd': usd}


class Projections(unittest.TestCase):
    def test_runs_dry_before_refill(self):
        r = NOW + 4 * H                                   # 4 h to refill; 30 % used in the last 3 h = 10 %/h
        v = build([reading(NOW - 3 * H, 50, r), reading(NOW, 80, r)])['windows'][0]
        self.assertEqual((v['left_pct'], v['refill_in_s'], v['pace_pct_per_h']), (20, 4 * H, 10.0))
        self.assertEqual(v['outlook'], {'kind': 'runs_dry', 'at': NOW + 2 * H})

    def test_unused_share(self):
        r = NOW + 4 * H                                   # 2 %/h for 4 h from 40 % -> 48 %, about 52 % unused
        v = build([reading(NOW - 3 * H, 34, r), reading(NOW, 40, r)])['windows'][0]
        self.assertEqual(v['outlook'], {'kind': 'unused', 'pct': 52})

    def test_too_few_readings_and_refilled(self):
        self.assertEqual(build([reading(NOW, 40, NOW + H)])['windows'][0]['outlook']['kind'], 'unknown')
        v = build([reading(NOW, 40, NOW + 4 * H)])['windows'][0]       # window began 1 h ago at 0 %: 40 %/h
        self.assertEqual((v['pace_pct_per_h'], v['outlook']['kind']), (40.0, 'runs_dry'))
        v = build([reading(NOW - 2 * H, 90, NOW - H)])['windows'][0]
        self.assertEqual((v['left_pct'], v['outlook']['kind']), (100, 'unknown'))

    def test_windows_and_length_come_from_data(self):
        hist = [reading(NOW - 30 * H, 60, NOW - 25 * H, 'day'), reading(NOW - 2 * H, 10, NOW + 22 * H, 'day'), reading(NOW, 12, NOW + 4 * H)]
        ws = {v['window']: v for v in build(hist)['windows']}
        self.assertEqual(set(ws), {'day', '5h'})
        self.assertEqual(ws['day']['length_h'], 24.0)          # longest time-to-reset seen, up to the hour

    def test_reset_time_drift_inside_a_window_is_not_a_new_window(self):
        r = NOW + 3 * H                                   # the reader's reset time moves 0.5 h while use keeps rising
        hist = [reading(NOW - 2 * H, 10, r - 0.5 * H, 'roll'), reading(NOW - H, 20, r, 'roll'), reading(NOW, 30, r, 'roll')]
        v = build(hist)['windows'][0]
        self.assertEqual((v['length_h'], len(v['attribution'])), (5.0, 1))


class Attribution(unittest.TestCase):
    def test_avalon_versus_elsewhere_with_whole_percent_band(self):
        r = NOW + H                                       # window started 4 h ago (5 h window known from the table)
        hist = [reading(NOW - 3 * H, 10, r), reading(NOW, 31, r)]
        a = build(hist, [job(NOW - 2 * H, 5.0), job(NOW - 10 * H, 99.0)])['windows'][0]['attribution'][0]
        self.assertTrue(a['current'])
        self.assertEqual(a['total'], {'pct': 31, 'band': 0.5, 'shown': True})
        self.assertEqual(a['avalon'], {'pct': 10.0, 'band': 2.0, 'shown': True})     # 5 USD x k 2; band = 1 / min_delta_pct 5
        self.assertEqual(a['elsewhere'], {'pct': 21.0, 'band': 2.5, 'shown': True})

    def test_band_wider_than_value_is_not_shown(self):
        r = NOW + H
        a = build([reading(NOW - H, 0, r), reading(NOW, 1, r)], [job(NOW - 0.5 * H, 0.3)])['windows'][0]['attribution'][0]
        self.assertFalse(a['elsewhere']['shown'])          # 1 - 0.6 = 0.4 with band 0.62
        self.assertIn('too small', quota_view._pct(a['elsewhere']))

    def test_closed_window_and_missing_k(self):
        hist = [reading(NOW - 9 * H, 70, NOW - 6 * H), reading(NOW - 2 * H, 5, NOW + 3 * H)]
        att = build(hist, [job(NOW - 8 * H, 10.0), job(NOW - H, 1.0)])['windows'][0]['attribution']
        self.assertEqual([a['current'] for a in att], [True, False])
        self.assertEqual((att[1]['avalon']['pct'], att[1]['elsewhere']['pct']), (20.0, 50.0))
        att = build(hist, [job(NOW - H, 1.0)], k=None)['windows'][0]['attribution']
        self.assertIn('k not calibrated', att[0]['note'])

    def test_estimate_above_the_reading_is_neither_shown_nor_exported(self):
        r = NOW + H                                       # real case: 93 % read, 8.7911 USD x k 43.9863 = 386.7 +- 77.3 %
        view = build([reading(NOW - 3 * H, 60, r), reading(NOW, 93, r)], [job(NOW - H, 8.7911)], k=43.9863)
        a = view['windows'][0]['attribution'][0]
        self.assertEqual((a['avalon']['pct'], a['avalon']['band']), (386.7, 77.3))
        self.assertFalse(a['avalon']['shown'] or a['elsewhere']['shown'])
        self.assertIn('k not trustworthy', a['note'])
        self.assertIn('k not trustworthy', quota_view.table(view))
        m = quota_view.metric_series(view)
        self.assertEqual(m['hub_quota_avalon_used_ratio'][1] + m['hub_quota_elsewhere_used_ratio'][1], [])
        a = build([reading(NOW - 3 * H, 60, r), reading(NOW, 93, r)], [job(NOW - H, 8.7911)], k=12.0)['windows'][0]['attribution'][0]
        self.assertNotIn('note', a)                       # 105.5 - 21.1 is within 93.5: the band still covers the reading

    def test_unpriced_calls_are_counted_not_guessed(self):
        r = NOW + H
        a = build([reading(NOW - H, 2, r), reading(NOW, 9, r)], [job(NOW - 0.5 * H, None)])['windows'][0]['attribution'][0]
        self.assertEqual((a['unpriced_calls'], a['avalon']['pct']), (1, 0.0))


class RealDataShapes(unittest.TestCase):
    def test_early_reset_with_the_same_reset_time(self):
        r = NOW + 50 * H                                  # week: 98 % then 0 % with resets_at unchanged
        hist = [reading(NOW - 20 * H, 98, r, 'week'), reading(NOW - 10 * H, 0, r, 'week'), reading(NOW, 4, r, 'week')]
        att = build(hist)['windows'][0]['attribution']
        self.assertEqual([a['current'] for a in att], [True, False])
        self.assertEqual((att[1]['end'], att[0]['start']), (NOW - 10 * H, NOW - 10 * H))
        self.assertLess(att[1]['start'], att[1]['end'])
        self.assertEqual((att[1]['total']['pct'], att[0]['total']['pct']), (98, 4))

    def test_unused_rolling_window_is_one_window_not_one_per_reading(self):
        hist = [reading(NOW - 10 * H + i * 1800, 0, NOW - 10 * H + i * 1800 + 168 * H, 'week') for i in range(16)]
        hist.append(reading(NOW - H, 3, NOW - H + 168 * H, 'week'))
        hist.append(reading(NOW, 5, NOW - H + 168 * H, 'week'))
        att = build(hist)['windows'][0]['attribution']
        self.assertEqual(len(att), 1)
        self.assertTrue(att[0]['current'])
        self.assertLess(att[0]['start'], att[0]['end'])
        self.assertLessEqual(att[0]['end'], NOW)
        hist = [reading(NOW - 5 * H + i * 1800, 0, NOW - 5 * H + i * 1800 + 5 * H) for i in range(11)]
        self.assertEqual(len(build(hist)['windows'][0]['attribution']), 1)

    def test_unpriced_calls_make_elsewhere_a_ceiling(self):
        r = NOW + 50 * H
        view = build([reading(NOW - 10 * H, 50, r, 'week'), reading(NOW, 98, r, 'week')], [job(NOW - 2 * H, None)] * 3)
        a = view['windows'][0]['attribution'][0]
        self.assertEqual(a['unpriced_calls'], 3)
        self.assertFalse(a['elsewhere']['shown'])
        self.assertEqual(quota_view._pct(a['elsewhere']), '≤98.5%')
        self.assertIn('(+3 unpriced calls)', quota_view.table(view))
        self.assertEqual(quota_view.metric_series(view)['hub_quota_elsewhere_used_ratio'][1], [])


class VendorsAndOutputs(unittest.TestCase):
    def test_vendor_without_reader_says_so(self):
        v = {x['vendor']: x for x in build([reading(NOW, 1, NOW + H)])['vendors_without_level']}
        self.assertEqual(v['local']['why'], 'no quota reader for this vendor')
        self.assertEqual(v['codex']['why'], 'no readings yet')
        self.assertNotIn('claude', v)

    def test_table_and_metrics_from_the_same_view(self):
        r = NOW + 4 * H
        view = build([reading(NOW - 3 * H, 50, r), reading(NOW, 80, r)], [job(NOW - H, 5.0)])
        text = quota_view.table(view)
        self.assertIn('dry in 2h00m', text)
        self.assertIn('local                  level unknown', text)
        s = quota_view.metric_series(view)
        self.assertEqual(s['hub_quota_left_ratio'][1][0][1], 0.2)
        self.assertEqual(s['hub_quota_runs_dry_timestamp_seconds'][1][0][1], NOW + 2 * H)
        self.assertEqual(s['hub_quota_avalon_used_ratio'][1][0][1], 0.1)
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'hub-web'))
        from avalon.metrics import metrics_text
        out = metrics_text({'agents': [], 'usage': {'claude': {'five_hour': {'used_pct': 80}}}, 'services': [], 'issues': [], 'quota_view': view})
        self.assertIn('hub_quota_used_ratio{provider="claude",account="claude",plan="unknown",window="five_hour"} 0.8', out)
        self.assertIn('hub_quota_elsewhere_used_ratio{pool="claude@abc",vendor="claude",account="abc",window="5h"}', out)


if __name__ == '__main__':
    unittest.main()
