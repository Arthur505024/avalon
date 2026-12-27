"""Calibration of the quest factor k: orchestration/quest_k.py. Temporary state folder, no real state."""
import _util  # noqa: F401  replaces HOME first
import json, os, tempfile, unittest

import quest_k as qk

C = qk.cfg({})


def ledger(usd, delta, dirty=False, reasons=(), prov='claude', win='5h'):
    return {'dirty': dirty, 'dirty_reasons': list(reasons), 'equiv_usd_by_provider': {prov: usd},
            'quota_delta_pct': {prov: {win: delta}}}


def ev(qid, led):
    return {'id': qid, 'field': 'ledger', 'ledger': led}


class T(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sd = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def run_events(self, events):
        return qk.calibrate(self.sd, C, events=events, now=1_800_000_000)

    def k(self, prov='claude', win='5h'):
        return qk.current_k(prov, win, state_dir=self.sd, c=C)

    def test_filters(self):
        self.assertEqual(qk.samples(ledger(1, 10), C), [('claude', '5h', 10.0)])
        self.assertEqual(qk.samples(ledger(1, 10, dirty=True, reasons=['host-activity:claude']), C), [])
        self.assertEqual(qk.samples(ledger(1, 4.9), C), [])                       # the quota changed by less than 5%
        self.assertEqual(qk.samples(ledger(0, 10), C), [])                        # no dollars
        self.assertEqual(qk.samples(ledger(1, 10, reasons=['crossed-reset:claude/5h']), C), [])   # cut at the reset
        self.assertEqual(qk.samples({'dirty': None}, C), [])                      # not known whether it is dirty: not taken

    def test_none_until_enough_samples(self):
        self.assertIsNone(qk.approx_pct(1.0, 'claude', '5h', self.sd))
        self.run_events([ev('a', ledger(1, 10)), ev('b', ledger(1, 12))])
        self.assertIsNone(self.k())
        self.assertIsNone(qk.approx_pct(1.0, 'claude', '5h', self.sd))

    def test_initial_value_is_median_of_three(self):
        ch = self.run_events([ev('a', ledger(1, 10)), ev('b', ledger(1, 14)), ev('c', ledger(2, 24))])
        self.assertEqual(self.k(), 12.0)
        self.assertEqual((ch[0]['before'], ch[0]['after'], ch[0]['cards']), (None, 12.0, ['a', 'b', 'c']))
        self.assertEqual(qk.approx_pct(0.5, 'claude', '5h', self.sd), 6.0)
        self.assertIsNone(qk.approx_pct(None, 'claude', '5h', self.sd))
        self.assertIsNone(qk.approx_pct(1, 'claude', 'week', self.sd))             # no data for another window

    def boot(self):
        self.run_events([ev(f'b{i}', ledger(1, 10)) for i in range(3)])
        self.assertEqual(self.k(), 10.0)

    def test_needs_three_consecutive_same_direction(self):
        self.boot()
        self.assertEqual(self.run_events([ev('h1', ledger(1, 15)), ev('h2', ledger(1, 16))]), [])
        self.assertEqual(self.k(), 10.0)
        ch = self.run_events([ev('h3', ledger(1, 17))])
        self.assertEqual(self.k(), 16.0)                                           # median 16
        self.assertEqual((ch[0]['before'], ch[0]['after']), (10.0, 16.0))
        self.assertEqual(ch[0]['cards'], ['h1', 'h2', 'h3'])
        self.assertIn('median 16', ch[0]['reason'])

    def test_opposite_or_in_tolerance_sample_resets_streak(self):
        self.boot()
        self.run_events([ev('h1', ledger(1, 15)), ev('h2', ledger(1, 16)), ev('lo', ledger(1, 5)), ev('h3', ledger(1, 17))])
        self.assertEqual(self.k(), 10.0)
        self.run_events([ev('rs', ledger(1, 10.2)), ev('i1', ledger(1, 15)), ev('i2', ledger(1, 16)), ev('ok', ledger(1, 10.5)), ev('i3', ledger(1, 17))])
        self.assertEqual(self.k(), 10.0)

    def test_clamp_to_3x_and_0_3x(self):
        self.boot()
        ch = self.run_events([ev(f'u{i}', ledger(1, 100)) for i in range(3)])
        self.assertEqual(self.k(), 30.0)
        self.assertIn('clamped', ch[0]['reason'])
        ch = self.run_events([ev(f'd{i}', ledger(100, 5)) for i in range(3)])      # ratio 0.05
        self.assertEqual(self.k(), 9.0)

    def test_idempotent_and_state_file(self):
        evs = [ev(f'b{i}', ledger(1, 10)) for i in range(3)] + [ev('x', ledger(1, 30))]
        self.run_events(evs)
        before = json.load(open(os.path.join(self.sd, 'quest-k.json')))
        self.assertEqual(self.run_events(evs), [])
        self.assertEqual(json.load(open(os.path.join(self.sd, 'quest-k.json'))), before)
        self.assertEqual(oct(os.stat(os.path.join(self.sd, 'quest-k.json')).st_mode & 0o777), '0o600')

    def test_providers_and_windows_are_separate(self):
        led = {'dirty': False, 'dirty_reasons': [], 'equiv_usd_by_provider': {'claude': 1, 'codex': 1},
               'quota_delta_pct': {'claude': {'5h': 10, 'week': 6}, 'codex': {'5h': 20}}}
        self.run_events([ev(f'm{i}', led) for i in range(3)])
        self.assertEqual((self.k('claude', '5h'), self.k('claude', 'week'), self.k('codex', '5h')), (10.0, 6.0, 20.0))

    def test_seed_value_used_before_learning(self):
        c = qk.cfg({'k': {'seed': {'claude': {'5h': 8}}}})
        self.assertEqual(qk.current_k('claude', '5h', st=qk.load_state(self.sd), c=c), 8.0)

    def test_reads_ledger_events_from_file(self):
        with open(os.path.join(self.sd, 'quest-events.jsonl'), 'w') as f:
            for i in range(3):
                f.write(json.dumps(ev(f'f{i}', ledger(1, 10))) + '\n')
            f.write('not json\n' + json.dumps({'id': 'z', 'field': 'status'}) + '\n')
        self.assertEqual(len(qk.calibrate(self.sd, C, now=1_800_000_000)), 1)
        self.assertEqual(self.k(), 10.0)

    def test_rescan_of_large_ledger_does_not_re_eat_old_samples(self):
        evs = [ev(f'o{i}', ledger(1, 30)) for i in range(3)] + [ev(f'n{i}', ledger(1, 10)) for i in range(600)]
        self.run_events(evs)
        k1 = self.k()
        for _ in range(3):
            self.assertEqual(self.run_events(evs), [])
            self.assertEqual(self.k(), k1)

    def test_seed_file_has_k_section(self):
        c = qk.cfg()
        self.assertEqual((c['min_delta_pct'], c['streak'], c['clamp_lo'], c['clamp_hi']), (5.0, 3, 0.3, 3.0))


if __name__ == '__main__':
    unittest.main()
