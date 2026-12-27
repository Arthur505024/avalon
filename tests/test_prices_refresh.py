import _util  # noqa: F401  (makes HOME temporary)
import datetime, json, os, pathlib, shutil, tempfile, unittest
from unittest.mock import patch

import estimate
import prices_refresh as pr

DAY = 86400
T0 = 1796356800          # 2026-12-04 12:00 in Taipei


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.prices, self.cat, self.auto, self.log = (f'{self.d}/{n}' for n in ('prices.json', 'cat.json', 'auto.json', 'changes.jsonl'))
        self.tbl = {'models': {'m-a': {'input': 4, 'output': 20, 'cache_read': 0.2, 'cache_write': 5, 'verified': '2026-12-04'},
                               'm-b': {'input': 2, 'output': 10, 'cache_read': 0.1, 'cache_write': None, 'verified': '2026-12-04'},
                               'm-gone': {'input': 1, 'output': 2, 'cache_read': None, 'cache_write': None, 'verified': '2026-10-01'}},
                    'aliases': {'a': 'm-a'}}
        self.prices_bytes = json.dumps(self.tbl).encode()
        pathlib.Path(self.prices).write_bytes(self.prices_bytes)
        self.costs = {'m-a': {'input': 4, 'output': 20, 'cache_read': 0.2, 'cache_write': 5}, 'm-b': {'input': 2, 'output': 10, 'cache_read': 0.1},
                      'm-x': {'input': 1, 'output': 3}}

    def snap(self, ts, costs=None, **kw):
        estimate.wjson(self.cat, dict(kw, fetched_at=ts, providers={'p1': {k: {'id': k, 'cost': v} for k, v in (costs or self.costs).items()}}))

    def run_(self, day=0, **kw):
        rep, frozen = pr.run(now=T0 + day * DAY, prices_path=self.prices, cat_path=self.cat, auto_path=self.auto, changes_path=self.log, **kw)
        return {n: (st, stale, v) for n, st, stale, v in rep}, frozen

    auto_models = lambda self: estimate.rjson(self.auto)['models']
    changes = lambda self: estimate.read_jsonl(self.log)

    def usd(self, model='opus', auto_text=None, usage=None):
        if auto_text is not None:
            pathlib.Path(self.auto).write_text(auto_text)
        with patch.object(estimate, 'PRICES_AUTO', self.auto):
            return estimate.equiv_usd({'to': 'x', 'model': model, 'usage': usage or {'output': 1e6}})

    def tearDown(self):
        self.assertEqual(pathlib.Path(self.prices).read_bytes(), self.prices_bytes)       # prices.json is the same byte for byte


class TestRefresh(Base):
    def test_same_only_updates_checked(self):
        self.snap(T0 + 5 * DAY)
        r, _ = self.run_(day=5)
        a = self.auto_models()['m-a']
        self.assertEqual((r['m-a'][0], a['checked'], a['input'], self.changes()), ('same', '2026-12-09', 4, []))
        self.assertEqual(os.stat(self.auto).st_mode & 0o777, 0o600)

    def test_reasonable_change_adopted_and_logged_dry_run_writes_nothing(self):
        self.snap(T0, dict(self.costs, **{'m-a': {'input': 5, 'output': 25, 'cache_read': 0.25, 'cache_write': 6.25}}))
        self.assertEqual(self.run_(dry=True)[0]['m-a'][0], 'adopted')
        self.assertFalse(os.path.exists(self.auto) or os.path.exists(self.log))
        self.assertEqual((self.run_()[0]['m-a'][0], self.auto_models()['m-a']['output']), ('adopted', 25))
        (c,) = self.changes()
        self.assertEqual((c['model'], c['status'], c['old']['output'], c['new']['output'], c['source'], c['date']),
                         ('m-a', 'adopted', 20, 25, 'models.dev', '2026-12-04'))

    def test_big_jump_held_until_three_days_resets_on_change_or_gap(self):
        big = dict(self.costs, **{'m-b': {'input': 4, 'output': 20, 'cache_read': 0.1}})
        for day, want in ((0, 'held'), (0, 'held'), (1, 'held'), (2, 'adopted')):
            self.snap(T0 + day * DAY, big)
            self.assertEqual(self.run_(day=day)[0]['m-b'][0], want, day)
        self.assertEqual(self.auto_models()['m-b']['input'], 4)
        self.assertEqual([c['status'] for c in self.changes()], ['held', 'held', 'held', 'adopted'])
        for day, inp in ((0, 4), (1, 4.5), (3, 4.5), (4, 4.5)):
            self.snap(T0 + (day + 5) * DAY, dict(self.costs, **{'m-b': {'input': inp * 2, 'output': 40}}))
            self.assertEqual(self.run_(day=day + 5)[0]['m-b'][0], 'held', day)
        self.assertEqual(self.auto_models()['m-b']['input'], 4)

    def test_failed_checks_held_then_adopted_after_three_days(self):
        for day, want, out in ((0, 'held', 20), (1, 'held', 20), (2, 'adopted', 3)):   # output < input, or a price of 0 (free models): held first
            self.snap(T0 + day * DAY, dict(self.costs, **{'m-a': {'input': 4, 'output': 3}, 'm-x': {'input': 0, 'output': 0}}))
            r = self.run_(day=day, extra_names={'m-x'})[0]
            self.assertEqual((r['m-a'][0], r['m-x'][0], self.auto_models()['m-a']['output']), (want, want, out), day)
        self.assertEqual((self.changes()[0]['reason'], self.auto_models()['m-x']['output']), ('output < input', 0))
        self.assertEqual(pr.check({'input': 4}, {'input': 4, 'output': 20, 'cache_read': 4}), 'cache_read >= input')
        self.assertEqual(pr.check({'input': 4}, {'input': 600, 'output': 700}), 'out of range')

    def test_adopted_auto_only_model_survives_removal_and_skips(self):
        self.snap(T0)
        self.run_(extra_names={'m-x'})
        self.snap(T0 + DAY, {k: v for k, v in self.costs.items() if k != 'm-x'})      # 3 → 2: not cut in half
        self.assertEqual(self.run_(day=1)[0]['m-x'][0], 'not_in_catalogue')
        self.snap(T0 + DAY, self.costs)
        self.assertEqual(self.run_(day=5)[0]['m-x'][0][:7], 'skipped')                 # the snapshot is too old
        day5 = datetime.date.fromtimestamp(T0 + 5 * DAY)                              # the clock is fixed at the last refresh (for date.today)

        class Pinned(datetime.date):
            today = classmethod(lambda cls: day5)
        with patch.object(estimate, 'PRICES', self.prices), patch.object(estimate.datetime, 'date', Pinned):
            self.assertEqual(self.usd('m-x'), (3.0, 'ok'))

    def test_stale_snapshot_halved_or_kept_provider_untouched(self):
        self.snap(T0)
        self.run_()
        self.snap(T0, {'m-a': {'input': 5, 'output': 25}})          # 3 → 1: cut in half
        r, frozen = self.run_(day=1)
        self.assertEqual((r['m-a'][0][:7], 'halved' in frozen['p1'], self.auto_models()['m-a']['output']), ('skipped', True, 20))
        self.snap(T0, dict(self.costs, **{'m-a': {'input': 5, 'output': 25}}), kept={'p1': 'halved'})   # the catalogue kept its last copy
        self.assertEqual(self.run_(day=1)[0]['m-a'][0][:7], 'skipped')
        self.snap(T0, dict(self.costs, **{'m-a': {'input': 5, 'output': 25}}))
        r, frozen = self.run_(day=4)                                   # the snapshot is 4 days old
        a = self.auto_models()['m-a']
        self.assertEqual(('older' in frozen['p1'], a['output'], a['checked'], self.changes()), (True, 20, '2026-12-04', []))

    def test_extra_names_and_not_in_catalogue(self):
        roster = {'agents': {'x': {'models': {'m-x-high': {}, 'a': {}, 'unknown': {}}}}}
        names = pr.used_names(roster, [{'ts': T0, 'model': 'm-b'}, {'ts': 0, 'model': 'old'}, {'ts': T0}], T0 - 7 * DAY)
        self.assertEqual(names, {'m-x-high', 'a', 'unknown', 'm-b'})
        self.snap(T0)
        r, _ = self.run_(extra_names=names)
        self.assertEqual((r['m-x'][0], r['unknown'][0]), ('adopted', 'not_in_catalogue'))
        self.assertEqual(r['m-gone'], ('not_in_catalogue', True, {'input': 1, 'output': 2, 'cache_read': None, 'cache_write': None}))
        self.assertFalse(r['m-a'][1])

    def test_estimate_overlay_stale_and_broken_auto(self):
        stale = json.dumps({'models': {'claude-opus-5-5': {'output': 25, 'checked': '2026-10-01', 'price_stale': True}}})
        self.assertEqual((self.usd('opus', stale), self.usd('sonnet')), ((25.0, 'price_stale'), (10.0, 'ok')))
        for bad in ('{broken', '{"models": ["nope"]}', '[]', '{"models": {"claude-opus-5-5": 3}}'):
            self.assertEqual(self.usd('opus', bad), (20.0, 'ok'), bad)
        self.assertEqual(self.usd('opus', json.dumps({'models': {'claude-opus-5-5': {'checked': '2020-01-01'}}})), (20.0, 'price_stale'))
        self.assertEqual(self.usd('grok-4.3', json.dumps({'models': {'grok-4.3': {'checked': '2020-01-01'}}}), {'input': 3e5})[1], 'long-unknown')
        os.remove(self.auto)
        self.assertEqual(self.usd(), (20.0, 'ok'))


if __name__ == '__main__':
    unittest.main()
