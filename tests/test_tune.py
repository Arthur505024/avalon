"""How the choice of models adjusts itself (orchestration/tune.py): a cheaper model that is as good, a move up when too weak, expiry, history."""
import _util  # noqa: F401  replaces HOME first
import json, os, shutil, tempfile, time, unittest
from unittest import mock

import tune

DAY = 86400
POL = _util.fixture_config('policy.json', load=True)
T = POL['model_tiers']['claude']          # fable, opus, sonnet, haiku


class TuneCase(unittest.TestCase):
    def setUp(self):
        _util.use_fixture_policy(self, tune)
        self.state = tempfile.mkdtemp(prefix='tune-test-')
        self.addCleanup(shutil.rmtree, self.state, True)
        for attr, val in (('STATE', self.state), ('LEDGER', f'{self.state}/ledger.jsonl'), ('OUT', f'{self.state}/model-tuning.json'),
                          ('BACKLOG', f'{self.state}/tasks.json')):
            p = mock.patch.object(tune, attr, val)
            p.start()
            self.addCleanup(p.stop)
        self.now = int(time.time())

    def rows(self, model, n, ok=None, kind='write', agent='claude', age=0, **k):
        ok = n if ok is None else ok
        with open(tune.LEDGER, 'a') as f:
            for i in range(n):
                f.write(json.dumps({'to': agent, 'kind': kind, 'model': model, 'ok': i < ok, 'seconds': 10 + i, 'tokens': 1000 * (i + 1),
                                    'ts': self.now - age - i, **k}) + '\n')

    def adj(self, **k):
        return [a for a in tune.run(now=self.now)['adjustments'] if all(a.get(x) == v for x, v in k.items())]


class TestStats(TuneCase):
    def test_counts_and_medians(self):
        self.rows('sonnet', 3)
        self.rows('sonnet', 2, ok=0, stopped=True)        # stopped jobs do not count
        self.rows('sonnet', 2, ok=0, frm='test')          # the test site does not count
        self.rows('', 2)                                  # rows without a model do not count
        st = tune.model_stats()
        self.assertEqual(list(st), [('claude', 'write', 'sonnet')])
        s = st[('claude', 'write', 'sonnet')]
        self.assertEqual((s['runs'], s['ok'], s['success'], s['median_tokens'], s['median_seconds']), (3, 3, 1.0, 2000, 11.0))

    def test_review_verdicts(self):
        self.assertFalse(tune.verdict('Request changes: the lock is never released.'))
        self.assertFalse(tune.verdict('不通過,要修兩處'))
        self.assertTrue(tune.verdict('LGTM, no blocking issues.'))
        self.assertTrue(tune.verdict('通過'))
        self.assertIsNone(tune.verdict('Read the diff.'))
        self.rows('sonnet', 4)
        json.dump({'tasks': [
            {'id': 'a', 'kind': 'write', 'last_run': {'ts': 10, 'provider': 'claude', 'model': 'sonnet', 'ok': True},
             'last_review': {'ts': 20, 'ok': True, 'summary': 'Reject: tests fail.'}},
            {'id': 'b', 'kind': 'write', 'last_run': {'ts': 30, 'provider': 'claude', 'model': 'sonnet', 'ok': True},
             'last_review': {'ts': 20, 'ok': True, 'summary': 'Reject.'}},                  # a review older than the last run: does not count
            {'id': 'c', 'kind': 'write', 'last_run': {'ts': 10, 'provider': 'claude', 'model': 'sonnet', 'ok': True},
             'last_review': {'ts': 20, 'ok': True, 'verdict': True, 'summary': 'whatever'}},  # the structured field comes first
            {'id': 'd', 'kind': 'write'}]}, open(tune.BACKLOG, 'w'))
        self.assertEqual(sorted(tune.reviews(), key=str), sorted([('claude', 'write', 'sonnet', False, 20), ('claude', 'write', 'sonnet', True, 20)], key=str))
        s = tune.model_stats()[('claude', 'write', 'sonnet')]
        self.assertEqual((s['runs'], s['ok'], s['review_bad'], s['review_good']), (4, 3, 1, 1))
        self.assertEqual(s['success'], 0.75)

    def test_missing_files(self):
        self.assertEqual(tune.model_stats(), {})
        self.assertEqual(tune.reviews(), [])
        self.assertEqual(tune.load(), [])


class TestRules(TuneCase):
    def reviewed(self, model, passed, failed=0, kind='write', agent='claude', age=0):
        """passed + failed jobs with a verdict from another vendor (one ledger row and one card each)."""
        self.rows(model, passed + failed, kind=kind, agent=agent, age=age)
        try:
            tasks = json.load(open(tune.BACKLOG))
        except OSError:
            tasks = []
        for i in range(passed + failed):
            ts = self.now - age - i
            tasks.append({'id': f'{model}-{len(tasks)}', 'kind': kind,
                          'last_run': {'ts': ts - 5, 'provider': agent, 'model': model, 'ok': True},
                          'last_review': {'ts': ts, 'ok': True, 'verdict': i < passed, 'summary': ''}})
        json.dump(tasks, open(tune.BACKLOG, 'w'))

    def test_no_downgrade_from_completion_only(self):
        self.rows('sonnet', 20)
        self.rows('haiku', 30)                                  # many finished runs, but no review verdict at all
        self.assertEqual(self.adj(rule='cheaper'), [])

    def test_cheaper_is_as_good_with_reviews(self):
        self.reviewed('sonnet', 3)
        self.reviewed('haiku', 5)
        a = self.adj(rule='cheaper')
        self.assertEqual([(x['kind'], x['from'], x['to'], x['basis']) for x in a], [('write', 'sonnet', 'haiku', 'reviews')])
        self.assertIn('reviews passed 100% of 5', a[0]['reason'])
        self.assertEqual(a[0]['since'], self.now)

    def test_cheaper_needs_enough_reviews_and_close_pass_rate(self):
        self.reviewed('sonnet', 3)
        self.reviewed('haiku', 4)
        self.rows('haiku', 10)                                  # runs that only finished do not make up the number
        self.assertEqual(self.adj(rule='cheaper'), [])          # the cheaper model has only 4 reviews
        self.reviewed('haiku', 0, 1)
        self.assertEqual(self.adj(rule='cheaper'), [])          # 5 reviews, but 4/5 = 80% passed: more than 5 points worse

    def test_cheaper_needs_stronger_reviews(self):
        self.reviewed('haiku', 6)
        self.reviewed('sonnet', 2)
        self.rows('sonnet', 10)
        self.assertEqual(self.adj(rule='cheaper'), [])          # fewer than 3 reviews of the stronger model: nothing to compare with

    def test_too_weak_from_completion_failures(self):
        self.rows('sonnet', 4)
        self.rows('haiku', 6, ok=3)                            # no reviews, only unfinished runs: still moves up
        a = self.adj(rule='weak')
        self.assertEqual([(x['from'], x['to'], x['basis']) for x in a], [('haiku', 'sonnet', 'completion')])
        self.assertIn('too weak', a[0]['reason'])
        self.assertEqual(self.adj(rule='cheaper'), [])

    def test_too_weak_from_failed_reviews(self):
        self.rows('sonnet', 4)
        self.reviewed('haiku', 2, 4)
        a = self.adj(rule='weak')
        self.assertEqual([(x['from'], x['basis']) for x in a], [('haiku', 'reviews')])

    def test_weak_needs_a_better_stronger_tier(self):
        self.rows('haiku', 6, ok=3)
        self.assertEqual(self.adj(), [])                       # no stronger model to compare with
        self.rows('sonnet', 4, ok=1)
        self.assertEqual(self.adj(), [])                       # the stronger one is no better

    def test_decay(self):
        days = POL['model_choice']['tune_decay_days']
        self.reviewed('sonnet', 3, age=(days + 1) * DAY)
        self.reviewed('haiku', 5, age=(days + 1) * DAY)
        self.assertEqual(self.adj(), [])                       # all evidence is older than 14 days
        self.reviewed('haiku', 5)                              # new evidence → an adjustment; as time passes it expires, and history records that
        self.assertEqual(len(self.adj(rule='cheaper')), 1)
        self.assertEqual(len(tune.load(self.now)), 1)
        later = self.now + (days + 1) * DAY
        self.assertEqual(tune.load(later), [])
        r = tune.run(now=later)
        self.assertEqual(r['adjustments'], [])
        self.assertEqual(r['history'][-1]['change'], 'removed')
        self.assertIn('no new evidence', r['history'][-1]['reason'])

    def test_never_leaves_model_tiers(self):
        self.reviewed('opus', 5)
        self.reviewed('gpt-x', 20)                             # a model outside the tiers is never chosen, however good its record
        self.reviewed('sonnet', 5, agent='codex')              # a vendor without tiers
        r = tune.run(now=self.now)
        self.assertEqual(r['adjustments'], [])
        self.assertTrue(any(s['model'] == 'gpt-x' for s in r['stats']))     # still visible in the statistics
        for agent, tiers in POL['model_tiers'].items():
            for m in tiers:
                self.reviewed(m, 6, agent=agent, kind='review')
        adj = tune.run(now=self.now)['adjustments']
        self.assertTrue(adj)
        for a in adj:
            t = POL['model_tiers'][a['agent']]
            self.assertIn(a['from'], t)
            self.assertIn(a['to'], t)
            self.assertEqual(t.index(a['to']) - t.index(a['from']), 1)

    def test_file_history_and_since(self):
        self.reviewed('sonnet', 3)
        self.reviewed('haiku', 5)
        tune.run(now=self.now)
        self.assertEqual(os.stat(tune.OUT).st_mode & 0o777, 0o600)
        r = tune.run(now=self.now + 60)
        self.assertEqual(r['adjustments'][0]['since'], self.now)     # the same adjustment keeps its earliest time
        self.assertEqual(r['adjustments'][0]['ts'], self.now + 60)
        self.assertEqual([h['change'] for h in r['history']], ['added'])
        s = tune.summary(self.now + 60)
        self.assertEqual(len(s), 1)
        self.assertEqual(set(s[0]), {'agent', 'kind', 'rule', 'from', 'to', 'reason', 'since', 'basis'})
        self.assertEqual(s[0]['basis'], 'reviews')

    def test_no_quota_or_sign_in_does_not_count_against_the_model(self):
        def row(ok, error=None):
            return {'to': 'claude', 'kind': 'write', 'model': 'haiku', 'ok': ok, 'ts': self.now, 'error': error}
        good = [row(True)] * 4
        for err, want in (('quota_exhausted', (4, 1)), ('rate_limited', (4, 1)), ('unauthorized', (4, 1)), ('not_found', (8, 0.5)), (None, (8, 0.5))):
            s = tune.model_stats(good + [row(False, err)] * 4, revs=[], weight=0.5, reviewed=set())[('claude', 'write', 'haiku')]
            self.assertEqual((s['runs'], s['success']), want, err)


if __name__ == '__main__':
    unittest.main()
