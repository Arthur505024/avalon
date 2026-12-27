"""Shadow run of dynamic slots: fake quota, pressure and queue give the documented suggestion; it writes a record and never changes wip."""
import _util  # noqa: F401  replaces HOME first
import copy, json, os, unittest

import paths, scheduler

CFG = {'wip': 2, 'drain_at': 3, 'psi_cpu_max': 20, 'psi_mem_max': 10, 'ladder': {'vendors': ['claude', 'codex']}}
CALM = {'psi_cpu': 2.0, 'psi_mem': 0.0}


def pool(vendor, left, hours, ok=True, week_ok=True):
    return {'vendor': vendor, 'ok': ok, 'left': left, 'floor': 15, 'est': 6, 'hours': hours, 'week_ok': week_ok}


class Suggest(unittest.TestCase):
    def test_quota_near_reset_raises_model(self):
        # 85 − 15 = 70% ÷ 6% ≈ 11.7 cards; reset in 0.5 hours: 11.7 × 330 ÷ 1800 ≈ 2.14; the other vendor, 4 hours away: ≈ 0.27
        r = scheduler.suggest_slots([pool('claude', 85, 0.5), pool('codex', 85, 4)], CALM,
                                    {'running': 1, 'ready': 5, 'unmerged': 0}, CFG, cores=2)
        self.assertEqual(r['model']['suggested'], 2)
        self.assertIn('2.14 concurrent', r['model']['reasons'][0])
        self.assertEqual(r['cpu'], {'suggested': 1, 'reasons': ['2 core(s) → start at 1']})

    def test_few_parallel_cards_and_drain(self):
        q = [pool('claude', 100, 0.25)]           # plenty of quota: at most 4
        self.assertEqual(scheduler.suggest_slots(q, CALM, {'running': 2, 'ready': 9, 'unmerged': 0}, CFG, 2)['model']['suggested'], 4)
        self.assertEqual(scheduler.suggest_slots(q, CALM, {'running': 1, 'ready': 1, 'unmerged': 0}, CFG, 2)['model']['suggested'], 2)
        r = scheduler.suggest_slots(q, CALM, {'running': 1, 'ready': 5, 'unmerged': 3}, CFG, 2)
        self.assertEqual(r['model']['suggested'], 1)
        self.assertTrue(any(x.startswith('drain: 3 unmerged') for x in r['model']['reasons']))

    def test_no_quota_floor_and_pressure(self):
        r = scheduler.suggest_slots([pool('claude', 90, 1, ok=False), pool('codex', 90, 1, week_ok=False)],
                                    {'psi_cpu': 35.0, 'psi_mem': None}, {'running': 0, 'ready': 3, 'unmerged': 0}, CFG, cores=4)
        self.assertEqual(r['model']['suggested'], 1)          # at least 1
        self.assertIn('claude: 0', r['model']['reasons'][0])
        self.assertEqual(r['cpu']['suggested'], 1)            # 4 cores start at 3; −1 for CPU pressure, −1 because memory cannot be read
        self.assertEqual(r['cpu']['reasons'][1:], ['psi_cpu 35.0 >= 20 → -1', 'psi_mem unknown >= 10 → -1'])


class Shadow(unittest.TestCase):
    def test_writes_log_and_leaves_wip(self):
        log = os.path.join(paths.STATE, 'slots-shadow.jsonl')
        os.makedirs(paths.STATE, exist_ok=True)
        os.path.exists(log) and os.remove(log)        # remove only this test's own record; files of other tests (such as the local site token) stay
        before = set(os.listdir(paths.STATE))
        snap = {'now': 1_800_000_000, 'quests': [{'id': 'q1', 'state': 'queued', 'priority': 'P1', 'after': [], 'allowed': []},
                                                 {'id': 'q2', 'state': 'queued', 'priority': 'P2', 'after': ['q9'], 'allowed': []}],
                'running': [], 'quota_ok': {}, 'psi_cpu': 1.0, 'psi_mem': 0.0, 'unmerged_count': 0, 'files': []}
        cfg = copy.deepcopy(CFG)
        row = scheduler.slots_shadow(snap, cfg, roster={'agents': []}, cores=2)
        self.assertEqual(cfg, CFG)                                   # the settings, wip included, are untouched
        self.assertEqual(set(os.listdir(paths.STATE)) - before, {'slots-shadow.jsonl'})    # only the shadow record is written
        self.assertEqual(row['queue'], {'running': 0, 'ready': 1, 'unmerged': 0})    # q2 waits for q9 to merge, so it cannot run in parallel
        self.assertEqual((row['model']['suggested'], row['cpu']['suggested'], row['wip']), (1, 1, 2))
        with open(log) as f:
            self.assertEqual(json.loads(f.readlines()[-1])['model'], row['model'])

    def test_gate_held_and_just_started_cards(self):
        # one in deploy (no model slot), one in build; q1..q3 are held by gates, but the shadow run still counts 3 that could run in parallel
        qs = [{'id': 'd', 'state': 'merged', 'priority': 'P1', 'after': [], 'allowed': ['a/x']},
              {'id': 'b', 'state': 'running', 'priority': 'P1', 'after': [], 'allowed': ['b/x']}]
        qs += [{'id': f'q{i}', 'state': 'held', 'priority': 'P1', 'after': [], 'allowed': [f'q{i}/x']} for i in (1, 2, 3)]
        qs.append({'id': 'n', 'state': 'queued', 'priority': 'P1', 'after': [], 'allowed': ['n/x']})
        qs.append({'id': 'o', 'state': 'queued', 'priority': 'P1', 'after': [], 'allowed': ['n/x']})   # overlaps with n, which has just started
        qs.append({'id': 'e', 'state': 'held', 'priority': 'P1', 'after': [], 'allowed': ['e/x']})
        snap = {'now': 1_800_000_000, 'quests': qs, 'running': [{'id': 'b', 'chain': None}], 'steps': {'b': 'build', 'd': 'deploy'},
                'quota_ok': {}, 'psi_cpu': 1.0, 'psi_mem': 0.0, 'unmerged_count': 0, 'files': []}
        pre = {q['id']: ('queued' if q['state'] == 'held' else q['state']) for q in qs}
        sh = scheduler._shadow_snap(snap, {}, pre, {'e'}, [('n', 'build')])     # e has expired; n started in this round
        self.assertEqual(snap['quests'][2]['state'], 'held')                    # the original snapshot is unchanged
        _p, _pr, queue = scheduler._slot_inputs(sh, CFG, roster={'agents': []})
        self.assertEqual(queue, {'running': 2, 'ready': 3, 'unmerged': 0})
        pool_ = [pool('claude', 85, 0.5)]
        self.assertEqual(scheduler.suggest_slots(pool_, CALM, {'running': 1, 'ready': 3, 'unmerged': 0},
                                                 dict(CFG, wip_live=2), 2)['model']['suggested'], 2)


if __name__ == '__main__':
    unittest.main()
