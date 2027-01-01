"""Early reset: a new reading below the limit in every window, taken after a vendor was stopped, releases it; nothing else does. Fake readings."""
import _util  # noqa: F401  replaces HOME first
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

import decide
import quest_runner
import scheduler
from steps import crew

sys.path.insert(0, os.path.join(_util.CORE, 'skills', 'dispatch'))
import vendors  # noqa: E402

d = _util.load('dispatch_for_early_reset', f'{_util.CORE}/skills/dispatch/dispatch')

HOUR, DAY = 3600, 86400
T = 1_800_000_000
NOW = T + 2 * HOUR
UNTIL = T + 5 * DAY
POL = {'floor': {'week_left': 10, 'five_hour_left': 15}, 'floor_min': 1, 'reserve': {}, 'reserve_decay': 'linear'}


def reading(at, week=0, five=0, extra=()):
    ws = [{'name': '5h', 'used_pct': five, 'resets_at': NOW + 3 * HOUR, 'checked_at': at, 'group': 'gemini'},
          {'name': 'week', 'used_pct': week, 'resets_at': NOW + 6 * DAY, 'checked_at': at, 'group': 'gemini'}]
    return {'windows': ws + list(extra), 'checked_at': at}


class TestEarlyReset(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, 'exhausted.json')
        vendors.mark_exhausted('gemini', UNTIL, now=T, path=self.path)
        self.blocked = lambda w: d.window_blocked('gemini', w, NOW, POL)
        p = mock.patch.object(decide, 'planned_refill', return_value=None)
        p.start()
        self.addCleanup(p.stop)

    def release(self, q):
        return vendors.release_if_reset('gemini', q, self.blocked, now=NOW, path=self.path)

    def paused(self):
        return vendors.exhausted_until('gemini', now=NOW, path=self.path)

    def test_newer_reading_with_room_releases_and_records(self):
        rec = self.release(reading(T + HOUR))
        self.assertIsNotNone(rec)
        self.assertIsNone(self.paused())
        with open(self.path) as f:
            saved = json.load(f)['_released']['gemini']
        self.assertEqual(saved['note'], '提前重置,解除停派')
        self.assertEqual(saved['paused'], {'until': UNTIL, 'since': T})
        self.assertEqual([w['used_pct'] for w in saved['windows']], [0, 0])

    def test_reading_older_than_pause_keeps_it(self):
        self.assertIsNone(self.release(reading(T - HOUR)))
        self.assertEqual(self.paused(), UNTIL)

    def test_one_window_still_blocked_keeps_it(self):
        self.assertIsNone(self.release(reading(T + HOUR, five=100)))
        self.assertEqual(self.paused(), UNTIL)

    def test_model_window_does_not_decide_whole_vendor(self):
        fable = {'name': 'fable_week', 'used_pct': 100, 'resets_at': NOW + DAY, 'checked_at': T + HOUR, 'model': 'fable'}
        self.assertIsNotNone(self.release(reading(T + HOUR, extra=[fable])))
        vendors.mark_exhausted('gemini', UNTIL, now=T + HOUR + 1, path=self.path)       # a new error, after the reading that released it
        only_model = {'windows': [dict(fable, checked_at=T + HOUR + 60)], 'checked_at': T + HOUR + 60}
        self.assertIsNone(self.release(only_model))
        self.assertEqual(self.paused(), UNTIL)

    def test_no_reading_keeps_it(self):
        self.assertIsNone(self.release(None))
        self.assertIsNone(self.release({'windows': [], 'checked_at': T + HOUR}))
        self.assertEqual(self.paused(), UNTIL)

    def test_old_reading_past_reset_is_not_used(self):
        q = reading(T - HOUR, week=100, five=100)
        for w in q['windows']:
            w['resets_at'] = T + 60           # already past: window_blocked / _fresh take it as 0%, but the reading is older than the stop
        self.assertFalse(self.blocked(q['windows'][0]))
        self.assertIsNone(self.release(q))
        self.assertEqual(self.paused(), UNTIL)

    def test_decide_reads_roster_reading(self):
        pol = os.path.join(self.tmp, 'policy.json')
        for name, obj in (('roster.json', {'agents': [{'agent': 'gemini', 'quota': reading(T + HOUR)}]}), ('policy.json', POL)):
            with open(os.path.join(self.tmp, name), 'w') as f:
                json.dump(obj, f)
        with mock.patch.object(vendors, 'EXHAUSTED', self.path), mock.patch.object(decide, 'STATE', self.tmp), \
                mock.patch.object(decide, 'POLICY', pol):
            cleared = decide._reading_clears(vendors, 'gemini', NOW)
            self.assertTrue(cleared())
            self.assertFalse(cleared(T + 2 * HOUR))       # the reading is older than the given since (the ledger's error time): stays stopped

    def test_decide_blind_reason_follows_reading(self):
        with mock.patch.object(vendors, 'EXHAUSTED', self.path), mock.patch.object(decide, 'ledger', return_value=[]), \
                mock.patch.object(decide, '_reading_clears', return_value=lambda since=None: True):
            self.assertIsNone(decide.blind_reason('gemini', 'write', NOW))
        with mock.patch.object(vendors, 'EXHAUSTED', self.path), mock.patch.object(decide, 'ledger', return_value=[]), \
                mock.patch.object(decide, '_reading_clears', return_value=lambda since=None: False):
            self.assertIn('stopped after a quota-exhausted error', decide.blind_reason('gemini', 'write', NOW))

    def test_new_pause_during_release_stays(self):
        """Another job reports a used-up quota after the check and before the release: the old reading must not delete that new pause."""
        real, newer = vendors.reading_clears, UNTIL + HOUR

        def racing(*a, **k):
            ok = real(*a, **k)
            if not raced:
                raced.append(ok)
                vendors.mark_exhausted('gemini', newer, now=NOW - 1, path=self.path)
            return ok
        raced = []
        with mock.patch.object(vendors, 'reading_clears', racing):
            self.assertIsNone(self.release(reading(T + HOUR)))
        self.assertEqual(raced, [True])
        self.assertEqual(self.paused(), newer)

    def test_older_pause_written_late_does_not_replace_a_newer_one(self):
        """The job that failed first gets the lock last. A reading from between the two failures must not lift the pause."""
        real, newer = vendors._exhausted_lock, UNTIL + HOUR

        def slow(path=None):                                   # while the first job waits for the lock, the second one writes
            with mock.patch.object(vendors, '_exhausted_lock', real):
                vendors.mark_exhausted('gemini', newer, now=T + HOUR, path=self.path)
            return real(path)
        with mock.patch.object(vendors, '_exhausted_lock', slow):
            self.assertEqual(vendors.mark_exhausted('gemini', UNTIL, now=T + 60, path=self.path), newer)
        self.assertIsNone(self.release(reading(T + HOUR // 2)))
        self.assertEqual(self.paused(), newer)
        self.assertIsNotNone(self.release(reading(T + HOUR + 1)))

    def test_older_pause_written_after_the_release_does_not_come_back(self):
        """The first job still waits for the lock while a newer pause is written and then lifted by a reading of 0%."""
        real = vendors._exhausted_lock

        def slow(path=None):
            with mock.patch.object(vendors, '_exhausted_lock', real):
                vendors.mark_exhausted('gemini', UNTIL, now=T + 120, path=self.path)
                self.assertIsNotNone(self.release(reading(T + HOUR)))
            return real(path)
        with mock.patch.object(vendors, '_exhausted_lock', slow):
            self.assertIsNone(vendors.mark_exhausted('gemini', UNTIL + HOUR, now=T + 60, path=self.path))
        self.assertIsNone(self.paused())
        with mock.patch.object(vendors, 'EXHAUSTED', self.path):       # the pause that the quota gate of the scheduler asks for
            self.assertIsNone(quest_runner._exhausted_until('gemini', NOW))
        self.assertEqual(vendors.mark_exhausted('gemini', UNTIL, now=T + HOUR, path=self.path), UNTIL)     # an error since the reading counts
        self.assertEqual(self.paused(), UNTIL)

    def test_reading_in_the_same_second_as_the_pause_keeps_it(self):
        self.assertIsNone(self.release(reading(T + 0.5)))
        self.assertEqual(self.paused(), UNTIL)

    def roster(self, agent, q, **over):
        """Files as decide and the scheduler read them, with the clock at NOW. Returns the roster path."""
        entry = dict({'agent': agent, 'ready': True, 'quota': q}, **over)
        for name, obj in (('roster.json', {'checked_at': NOW - 60, 'agents': [entry]}), ('policy.json', _util.fixture_config('policy.json', load=True)),
                          ('capabilities.json', _util.fixture_config('capabilities.json', load=True))):
            with open(os.path.join(self.tmp, name), 'w') as f:
                json.dump(obj, f)
        for p in (mock.patch.object(vendors, 'EXHAUSTED', self.path), mock.patch.object(decide, 'STATE', self.tmp),
                  mock.patch.object(decide, 'POLICY', f'{self.tmp}/policy.json'), mock.patch.object(decide, 'CAPS', f'{self.tmp}/capabilities.json'),
                  mock.patch.object(decide, 'ledger', return_value=[]), mock.patch.object(decide, 'verified_ok', side_effect=lambda a: self.verified),
                  mock.patch.object(decide, 'tripped', return_value=False), mock.patch('time.time', return_value=NOW)):
            p.start()
            self.addCleanup(p.stop)
        self.verified = True
        return f'{self.tmp}/roster.json'

    def test_window_reset_after_the_roster_does_not_block(self):
        """Week at 0%, 5-hour window at 100% in the cache, reset 30 seconds ago. The roster may say ready, or not ready because of that window."""
        q = reading(NOW - 60, five=100)
        q['windows'][0]['resets_at'] = NOW - 30
        for over in ({}, {'ready': False, 'why_not': '5h 額度已用 100%'}):
            with self.subTest(over):
                path = self.roster('codex', q, **over)
                self.assertIs(scheduler.quota(path)[0]['codex'], True)
                self.assertNotIn('not dispatchable', decide.gate('codex', '5h', 'dev', now=NOW)['reason'])
                self.assertEqual(decide.pick('research', log=False)['agent'], 'codex')
                with open(path) as f:
                    roster = json.load(f)
                task = {'grade': 'dev', 'contract': {'crew': ['codex'], 'crew_by': {'by': 'test'}}}
                self.assertIsNone(scheduler.quota_gate(task, {}, now=NOW, roster=roster))
        self.verified = False                                  # a usage text must not hide a verification that has not passed
        self.assertIs(scheduler.quota(path)[0]['codex'], False)

    def test_other_reasons_and_full_windows_still_block(self):
        q = reading(NOW - 60, five=100)
        self.assertIs(scheduler.quota(self.roster('codex', q))[0]['codex'], False)
        q['windows'][0]['resets_at'] = NOW - 30
        self.assertIs(scheduler.quota(self.roster('codex', q, ready=False, why_not='not signed in'))[0]['codex'], False)
        q['windows'][1]['used_pct'] = 100
        self.assertIs(scheduler.quota(self.roster('codex', q, ready=False, why_not='5h 額度已用 100%'))[0]['codex'], False)

    PAUSE_TEXT = f'quota exhausted until {d.taipei(NOW - 30)} Taipei'

    def test_expired_pause_in_the_roster_does_not_block(self):
        """Week at 0%, 5-hour window at 100% in the cache; that window and the pause both ended 30 seconds ago, the roster still names the pause."""
        q = reading(NOW - 60, five=100)
        q['windows'][0]['resets_at'] = NOW - 30
        path = self.roster('codex', q, ready=False, why_not=self.PAUSE_TEXT)
        vendors.mark_exhausted('codex', NOW - 30, now=NOW - 60, path=self.path)
        self.assertIs(scheduler.quota(path)[0]['codex'], True)
        self.assertNotIn('not dispatchable', decide.gate('codex', '5h', 'dev', now=NOW)['reason'])
        self.assertEqual(decide.pick('research', log=False)['agent'], 'codex')
        self.verified = False
        self.assertIs(scheduler.quota(path)[0]['codex'], False)
        self.verified = True
        vendors.mark_exhausted('codex', NOW + HOUR, now=NOW - 10, path=self.path)      # paused again since: stays out
        self.assertIs(scheduler.quota(path)[0]['codex'], False)
        self.assertIn('not dispatchable', decide.gate('codex', '5h', 'dev', now=NOW)['reason'])
        self.assertIsNone(decide.pick('research', log=False)['agent'])

    def test_expired_pause_in_the_roster_does_not_stop_the_named_builder(self):
        """The same roster in the runner: a card that names Codex starts, and Codex may take a fix round."""
        q = reading(NOW - 60, five=100)
        q['windows'][0]['resets_at'] = NOW - 30
        path = self.roster('codex', q, ready=False, why_not=self.PAUSE_TEXT)
        vendors.mark_exhausted('codex', NOW - 30, now=NOW - 60, path=self.path)
        with open(path) as f:
            roster = json.load(f)
        with mock.patch.object(quest_runner, '_roster', return_value=roster), \
                mock.patch.object(quest_runner, '_exhausted_until', side_effect=lambda v, now=None: vendors.exhausted_until(v, now, self.path)):
            self.assertIsNone(crew._not_dispatchable('codex', NOW))
            self.assertIs(crew._GateOk({}, {}, None, NOW).get('codex'), True)
            self.verified = False
            self.assertIn('not dispatchable', crew._not_dispatchable('codex', NOW))
            self.verified = True
            vendors.mark_exhausted('codex', NOW + HOUR, now=NOW - 10, path=self.path)      # paused again since
            self.assertIn('paused by dispatch', crew._not_dispatchable('codex', NOW))
            self.assertIs(crew._GateOk({}, {}, None, NOW).get('codex'), False)

    def test_expired_pause_with_a_full_window_still_blocks(self):
        path = self.roster('codex', reading(NOW - 60, week=100), ready=False, why_not=self.PAUSE_TEXT)
        self.assertIs(scheduler.quota(path)[0]['codex'], False)

    def test_release_before_a_job_updates_the_roster(self):
        """The check before a job reads 0% in both windows and lifts the pause: routing and the scheduler must see that at once."""
        path = self.roster('gemini', reading(T - 60, week=100, five=100), ready=False, why_not=f'quota exhausted until {d.taipei(UNTIL)} Taipei')
        self.assertIs(scheduler.quota(path)[0]['gemini'], False)
        provider = {'gemini': {'label': 'Gemini', 'bin': 'agy', 'login': 'antigravity', 'quota': 'antigravity', 'run': {'read': [], 'work': []}}}
        with mock.patch.object(d, 'STATE', self.tmp), mock.patch.object(d, 'providers', return_value=provider), \
                mock.patch.dict(d.QUOTA, {'antigravity': lambda refresh=False: reading(NOW - 30)}), mock.patch.object(d, '_policy', return_value=POL), \
                mock.patch.object(d.shutil, 'which', return_value='/bin/true'), mock.patch.object(d, 'models_for', return_value=[]), \
                mock.patch.object(d.readiness, 'local_signed_in', return_value=True), mock.patch.object(d.readiness, 'routable', return_value=True):
            self.assertTrue(d.who()['agents'][0]['ready'])      # only the check that cmd_ask makes, not `dispatch who`
        self.assertIsNone(self.paused())
        self.assertIs(scheduler.quota(path)[0]['gemini'], True)
        self.assertNotIn('not dispatchable', decide.gate('gemini', '5h', 'dev', now=NOW)['reason'])
        self.assertEqual(decide.pick('research', log=False)['agent'], 'gemini')

    def test_slow_run_does_not_put_an_old_reading_back(self):
        """Run A reads Gemini at 100%, then waits for Codex. Meanwhile run B reads Gemini at 0% and lifts its pause. A then lifts the pause of
        Codex and saves its roster: Gemini keeps the reading of B."""
        path = self.roster('gemini', reading(T - 60, week=100, five=100), ready=False, why_not=f'quota exhausted until {d.taipei(UNTIL)} Taipei')
        vendors.mark_exhausted('codex', UNTIL, now=T, path=self.path)
        entry = lambda v: {'label': v, 'bin': v, 'login': 'antigravity', 'quota': v, 'run': {'read': [], 'work': []}}
        gemini, runs = [reading(NOW - 40, week=100, five=100), reading(NOW - 20)], []

        def codex(refresh=False):
            if runs:
                return reading(T - 60, week=100, five=100)      # run B has only the old reading of Codex
            runs.append(None)
            runs[0] = {x['agent']: x['ready'] for x in d.who()['agents']}          # run B, from start to end
            return reading(NOW - 10)
        readers = {'gemini': lambda refresh=False: gemini.pop(0), 'codex': codex}
        with mock.patch.object(d, 'STATE', self.tmp), mock.patch.object(d, 'providers', return_value={v: entry(v) for v in readers}), \
                mock.patch.dict(d.QUOTA, readers), mock.patch.object(d, '_policy', return_value=POL), \
                mock.patch.object(d.shutil, 'which', return_value='/bin/true'), mock.patch.object(d, 'models_for', return_value=[]), \
                mock.patch.object(d.readiness, 'local_signed_in', return_value=True), mock.patch.object(d.readiness, 'routable', return_value=True):
            run_a = d.who()
            self.assertEqual(runs, [{'gemini': True, 'codex': False}])
            d.save_roster(run_a)                            # `dispatch who` saves once more
        self.assertEqual({x['agent']: x['ready'] for x in run_a['agents']}, {'gemini': True, 'codex': True})
        self.assertIsNone(self.paused())
        self.assertIs(scheduler.quota(path)[0]['gemini'], True)
        self.assertNotIn('not dispatchable', decide.gate('gemini', '5h', 'dev', now=NOW)['reason'])
        self.assertEqual(decide.pick('research', log=False, exclude=('codex',))['agent'], 'gemini')

    def test_which_roster_entry_holds(self):
        def x(read, judged, **over):
            return dict({'agent': 'gemini', 'installed': True, 'logged_in': True, 'ready': True, 'quota': reading(read), 'judged_at': judged}, **over)
        out = {'ready': False, 'logged_in': False, 'quota': None}
        for name, mine, disk, want in (
                ('newer reading on disk', x(T, NOW - 5), x(T + 60, NOW - 8), 'disk'),
                ('older reading on disk', x(T + 60, NOW - 8), x(T, NOW - 5), 'mine'),
                ('same reading, disk judged later', x(T, NOW - 8), x(T, NOW - 5), 'disk'),
                ('saved before this run began', x(T, NOW - 5), x(T + 60, NOW - 60), 'mine'),
                ('clock was ahead', x(T, NOW - 5), x(T + 60, NOW + DAY), 'mine'),
                ('signed out since, seen here', x(0, NOW - 5, **out), x(T + 60, NOW - 8), 'mine'),
                ('signed out since, seen there', x(T, NOW - 8), x(0, NOW - 5, **out), 'disk')):
            with self.subTest(name):
                self.assertIs(vendors.newer_entries([mine], [disk], NOW - 10, now=NOW)[0], {'mine': mine, 'disk': disk}[want])
        self.assertEqual(vendors.newer_entries([x(T, NOW - 5)], ['broken'], NOW - 10, now=NOW), [x(T, NOW - 5)])

    def test_legacy_roster_does_not_replace_newer_reading(self):
        newer = dict(agent='gemini', installed=True, logged_in=True, ready=True, quota=reading(NOW - 30), judged_at=NOW - 20)
        older = dict(agent='gemini', installed=True, logged_in=True, ready=False, quota=reading(T, five=100))
        path = os.path.join(self.tmp, 'roster.json')
        with open(path, 'w') as f:
            json.dump({'began_at': NOW - 40, 'checked_at': NOW - 15, 'agents': [newer]}, f)
        with mock.patch.object(d, 'STATE', self.tmp), mock.patch('time.time', return_value=NOW):
            roster = d.save_roster({'checked_at': T, 'agents': [older]})
        self.assertEqual(roster['agents'], [newer])
        with open(path) as f:
            self.assertEqual(json.load(f)['agents'], [newer])

    def test_pause_after_the_roster_blocks_at_once(self):
        """The roster says ready; one second after its reading a job runs out of quota, and there is no newer reading."""
        path = self.roster('gemini', reading(NOW - 60))
        self.assertEqual(decide.pick('research', log=False)['agent'], 'gemini')
        self.assertIs(scheduler.quota(path)[0]['gemini'], True)
        vendors.mark_exhausted('gemini', UNTIL, now=NOW - 59, path=self.path)
        self.assertIsNone(decide.pick('research', log=False)['agent'])
        self.assertIs(scheduler.quota(path)[0]['gemini'], False)
        self.roster('gemini', reading(NOW - 30))               # a newer reading with room: it may work again
        self.assertEqual(decide.pick('research', log=False)['agent'], 'gemini')
        self.assertIs(scheduler.quota(path)[0]['gemini'], True)


if __name__ == '__main__':
    unittest.main()
