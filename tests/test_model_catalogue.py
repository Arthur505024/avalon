import _util  # noqa: F401  (makes HOME temporary)
import json, os, re, shutil, socket, subprocess, tempfile, unittest
from unittest.mock import patch

import model_catalogue as mc

POL = {'model_roster': {'pinned': {}, 'vetoed': {}}}


def m(id, family, date, out, effort=None):
    ro = [{'type': 'effort', 'values': effort}] if effort else []
    return {'id': id, 'family': family, 'name': id, 'release_date': date, 'cost': {'input': 1, 'output': out, 'cache_read': 0.1},
            'reasoning': True, 'reasoning_options': ro, 'extra': 'dropped'}


E5, E3 = ['low', 'medium', 'high', 'xhigh', 'max'], ['low', 'medium', 'high']
prov = lambda *ms: {'models': {x['id']: x for x in ms}}
SAMPLE = {
    'anthropic': prov(m('claude-fable-5-2', 'claude-fable', '2026-11-09', 40, E5), m('claude-opus-5-5', 'claude-opus', '2026-09-22', 20, E5),
                      m('claude-opus-5', 'claude-opus', '2026-07-24', 25), m('claude-sonnet-5-5', 'claude-sonnet', '2026-09-28', 10, E3),
                      m('claude-haiku-5-5', 'claude-haiku', '2026-10-07', 0.5)),
    'openai': prov(m('gpt-a', 'gpt-a', '2026-09-01', 10, ['none', 'low', 'high']), m('gpt-b', 'gpt-b', '2026-09-01', 10),
                   m('gpt-c', 'gpt-c', '2026-08-01', 30)),
    'google': prov(m('gemini-4-carbon', 'gemini', '2026-11-10', 20, E3), m('gemini-4-neon', 'gemini', '2026-11-18', 15),
                   m('gemini-4-hydrogen', 'gemini', '2026-11-12', 7.5), m('gemini-3-neon', 'gemini', '2026-05-01', 30)),
    'xai': prov(), 'other': prov(m('z', 'z', '2026-01-01', 1)),
}
ent = lambda status='candidate': {'status': status}
ag = lambda *names: {'tiers': [], 'models': {n: ent() for n in names}}


class Base(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.cat = f'{self.d}/cat.json'
        self.roster = f'{self.d}/roster.json'
        ok, why = mc.refresh(fetch=lambda url: json.dumps(SAMPLE).encode(), path=self.cat, now=1000)
        self.assertTrue(ok, why)

    def write_roster(self, agents):
        with open(self.roster, 'w') as f:
            json.dump({'agents': agents}, f)

    def resolve(self, agents, pol=POL):
        self.write_roster(agents)
        return mc.resolve(catalogue=self.cat, roster=self.roster, pol=pol)


class TestResolve(Base):
    def test_claude_aliases_rank_by_price(self):
        v = self.resolve({'claude': ag('haiku', 'sonnet', 'fable', 'opus')})['vendors']['claude']
        self.assertEqual(v['roles'], {'strongest': 'fable', 'strong': 'opus', 'mid': 'sonnet', 'fast': 'haiku'})
        self.assertEqual((v['source'], v['as_of'], v['fast_mode']), ('list-price', 1000, None))
        self.assertEqual(v['efforts'], ['low', 'medium', 'high', 'xhigh', 'max'])
        self.assertEqual(v['models']['fable']['id'], 'claude-fable-5-2')

    def test_old_generation_dropped_even_if_pricier(self):
        v = self.resolve({'claude': ag('claude-opus-5', 'claude-opus-5-5', 'claude-sonnet-5-5')})['vendors']['claude']
        self.assertEqual(v['roles'], {'strongest': 'claude-opus-5-5', 'strong': 'claude-sonnet-5-5'})
        self.assertNotIn('claude-opus-5', v['unranked'] + list(v['roles'].values()))

    def test_sibling_series_in_one_family_all_ranked(self):
        v = self.resolve({'gemini': ag('gemini-4-hydrogen', 'gemini-4-neon', 'gemini-4-carbon')})['vendors']['gemini']
        self.assertEqual(v['roles'], {'strongest': 'gemini-4-carbon', 'strong': 'gemini-4-neon', 'mid': 'gemini-4-hydrogen'})

    def test_same_series_old_version_dropped_but_nothing_else_vanishes(self):
        v = self.resolve({'gemini': ag('gemini-3-neon', 'gemini-4-neon', 'gemini-4-hydrogen'),
                          'codex': ag('gpt-6-sol', 'gpt-6.2-sol', 'gpt-a', 'gpt-zzz')})['vendors']
        self.assertEqual(v['gemini']['roles'], {'strongest': 'gemini-4-neon', 'strong': 'gemini-4-hydrogen'})
        self.assertNotIn('gemini-3-neon', v['gemini']['unranked'])
        self.assertEqual([mc._series({'id': i}) for i in ('gpt-6-sol', 'gpt-6.2-sol', 'claude-opus-5-5')], ['gpt-sol', 'gpt-sol', 'claude-opus'])
        for agent, names in (('gemini', ['gemini-4-neon', 'gemini-4-hydrogen']), ('codex', ['gpt-a', 'gpt-zzz'])):
            for n in names:
                self.assertIn(n, list(v[agent]['roles'].values()) + v[agent]['unranked'])

    def test_same_price_unranked_newer_first(self):
        v = self.resolve({'codex': ag('gpt-a', 'gpt-b', 'gpt-c', 'gpt-zzz')})['vendors']['codex']
        self.assertEqual(v['roles'], {'strongest': 'gpt-c'})
        self.assertEqual(sorted(v['unranked']), ['gpt-a', 'gpt-b', 'gpt-zzz'])

    def test_same_price_newer_release_ranks_first(self):
        SAMPLE2 = json.loads(json.dumps(SAMPLE))
        SAMPLE2['openai']['models']['gpt-b']['release_date'] = '2026-10-01'
        mc.refresh(fetch=lambda url: json.dumps(SAMPLE2).encode(), path=self.cat, now=2000)
        v = self.resolve({'codex': ag('gpt-a', 'gpt-b')})['vendors']['codex']
        self.assertEqual((v['roles'], v['unranked']), ({'strongest': 'gpt-b', 'strong': 'gpt-a'}, []))

    def test_only_roster_models_and_no_retired_or_vetoed(self):
        pol = {'model_roster': {'pinned': {}, 'vetoed': {'claude': ['sonnet']}}}
        r = self.resolve({'claude': {'tiers': [], 'models': {'fable': ent('retired'), 'opus': ent(), 'sonnet': ent()}}}, pol)
        v = r['vendors']['claude']
        self.assertEqual((v['roles'], v['unranked']), ({'strongest': 'opus'}, []))
        self.assertEqual(r['vendors']['codex']['roles'], {})

    def test_pinned_kept(self):
        pol = {'model_roster': {'pinned': {'claude': ['haiku']}, 'vetoed': {}}}
        v = self.resolve({'claude': ag('opus')}, pol)['vendors']['claude']
        self.assertEqual(v['roles'], {'strongest': 'opus', 'strong': 'haiku'})

    def test_effort_in_name(self):
        v = self.resolve({'agclaude': ag('claude-opus-5-5-high', 'claude-sonnet-5-5-high', 'claude-sonnet-5-5-medium'),
                          'gemini': ag('gemini-4-carbon-low', 'gemini-4-carbon-high')})['vendors']
        self.assertEqual(mc.split_effort('claude-opus-5-5-xhigh'), ('claude-opus-5-5', 'xhigh'))
        self.assertEqual(v['agclaude']['roles'], {'strongest': 'claude-opus-5-5', 'strong': 'claude-sonnet-5-5'})
        self.assertEqual(v['agclaude']['efforts'], ['high'])
        self.assertEqual(v['agclaude']['models']['claude-sonnet-5-5']['efforts'], ['medium', 'high'])
        self.assertEqual(v['gemini']['efforts'], ['low', 'high'])

    def test_examined_tiers(self):
        x = {'tiers': ['sonnet', 'fable'], 'models': {'sonnet': ent('active'), 'fable': ent('active'), 'opus': ent()}}
        v = self.resolve({'claude': x})['vendors']['claude']     # a seed that was never tested: use the price
        self.assertEqual((v['source'], v['roles']['strongest']), ('list-price', 'fable'))
        x['models']['sonnet']['exam'] = {'ok': True}
        x['models']['fable']['promoted'] = 1
        v = self.resolve({'claude': x})['vendors']['claude']
        self.assertEqual((v['source'], v['roles']), ('examined', {'strongest': 'sonnet', 'strong': 'fable'}))

    def test_examined_keeps_untiered_siblings(self):
        x = ag('gemini-4-carbon-high', 'gemini-4-carbon-medium', 'gemini-4-carbon-low', 'gemini-4-neon', 'gemini-4-hydrogen', 'gemini-3-neon')
        x['tiers'] = ['gemini-4-carbon-high', 'gemini-4-carbon-medium', 'gemini-4-carbon-low']
        for t in x['tiers']:
            x['models'][t] = {'status': 'active', 'exam': {'ok': True}}
        v = self.resolve({'gemini': x})['vendors']['gemini']
        self.assertEqual((v['source'], list(v['roles'].values())), ('examined', x['tiers']))
        self.assertEqual(v['unranked'], ['gemini-4-neon', 'gemini-4-hydrogen'])

    def test_local_and_missing_files(self):
        r = mc.resolve(catalogue=f'{self.d}/nope.json', roster=self.roster, pol=POL)
        self.assertEqual(r['vendors'], {}) or self.assertIn('not found', r['note'])
        with open(self.roster, 'w') as f:
            f.write('{bad')
        r = mc.resolve(catalogue=self.cat, roster=self.roster, pol=POL)
        self.assertEqual(r['vendors'], {})
        self.assertTrue(r['note'])
        cfg = f'{self.d}/cfg.json'
        with open(cfg, 'w') as f:
            json.dump({'vendors': {'box': {'provider': None, 'model_from': {'file': 'prov.json', 'key': 'local'}}}}, f)
        with open(f'{self.d}/prov.json', 'w') as f:
            json.dump({'local': {'model': 'tiny:4b'}}, f)
        self.write_roster({})
        r = mc.resolve(catalogue=self.cat, roster=self.roster, cfg_path=cfg, pol=POL)
        self.assertEqual((r['vendors']['box']['roles'], r['vendors']['box']['source']), ({'strongest': 'tiny:4b'}, 'local'))

    def test_resolve_is_pure(self):
        self.write_roster({'claude': ag('opus')})
        boom = AssertionError('side effect')
        with patch.object(subprocess, 'run', side_effect=boom), patch.object(subprocess, 'Popen', side_effect=boom), \
             patch.object(socket, 'socket', side_effect=boom), patch.object(mc, '_fetch', side_effect=boom), \
             patch.object(mc.model_roster, 'wjson', side_effect=boom), patch('builtins.open', wraps=open) as op:
            r = mc.resolve(catalogue=self.cat, roster=self.roster, pol=POL)
        self.assertIsNone(r['note'])
        self.assertFalse([c for c in op.call_args_list if re.search('[wax+]', str(c.args[1:2]) + str(c.kwargs.get('mode', '')))])


class TestRefresh(Base):
    def test_slim_fields_and_mode(self):
        with open(self.cat) as f:
            d = json.load(f)
        self.assertEqual(set(d['providers']), {'anthropic', 'openai', 'google', 'xai'})
        e = d['providers']['anthropic']['claude-opus-5-5']
        self.assertNotIn('extra', e)
        self.assertEqual(e['cost'], {'input': 1, 'output': 20, 'cache_read': 0.1})
        self.assertEqual(d['fetched_at'], 1000)
        self.assertEqual(os.stat(self.cat).st_mode & 0o777, 0o600)

    def test_keeps_old_on_bad_json_fetch_error_or_halving(self):
        with open(self.cat) as f:
            before = f.read()
        self.assertIn('JSON', mc.refresh(fetch=lambda url: b'{not json', path=self.cat)[1])
        self.assertFalse(mc.refresh(fetch=lambda url: (_ for _ in ()).throw(OSError('offline')), path=self.cat)[0])
        half = json.loads(json.dumps(SAMPLE))
        half['anthropic']['models'] = dict(list(half['anthropic']['models'].items())[4:])
        with open(self.cat) as f:
            self.assertEqual(f.read(), before)
        old = json.loads(before)['providers']['anthropic']
        half['openai']['models']['gpt-new'] = {'id': 'gpt-new', 'cost': {'input': 1, 'output': 2}}
        self.assertTrue(mc.refresh(fetch=lambda url: json.dumps(half).encode(), path=self.cat)[0])    # only the vendor cut in half keeps its copy
        with open(self.cat) as f:
            d = json.load(f)
        self.assertEqual((d['providers']['anthropic'], 'gpt-new' in d['providers']['openai'], list(d['kept'])), (old, True, ['anthropic']))


class TestSource(unittest.TestCase):
    def test_no_vendor_names_in_code(self):
        with open(mc.__file__) as f:
            src = f.read()
        for w in ('anthropic', 'openai', 'google', 'xai', 'claude', 'codex', 'gemini', 'grok'):
            self.assertIsNone(re.search(w, src, re.I), w)


if __name__ == '__main__':
    unittest.main()
