"""The model catalogue and the price refresh can run alone.
1) Only model_catalogue / prices_refresh / jsonio / paths in an empty folder run refresh, resolve and prices on fake models.dev data;
   model_roster / estimate / conductor_ledgers are never loaded.
2) show --json and prices_refresh --dry-run on fixed input must equal tests/golden/catalogue-*.json (UPDATE_GOLDEN=1 overwrites them).
No network, no model call; everything in temporary folders."""
import _util  # noqa: F401  replaces HOME first
import glob, json, os, shutil, subprocess, sys, tempfile, textwrap, time, unittest

HERE = os.path.dirname(os.path.realpath(__file__))
ORCH = os.path.join(os.path.dirname(HERE), 'orchestration')
GOLDEN = {k: os.path.join(HERE, 'golden', f'catalogue-{k}.json') for k in ('show', 'prices')}
FOUR = ('model_catalogue.py', 'prices_refresh.py', 'jsonio.py', 'paths.py')
HOST_ONLY = ('model_roster', 'estimate', 'conductor_ledgers')

m = lambda id, fam, date, out, eff=None: {'id': id, 'family': fam, 'name': id, 'release_date': date, 'reasoning': True,
                                          'reasoning_options': [{'type': 'effort', 'values': eff}] if eff else [],
                                          'cost': {'input': out / 5, 'output': out, 'cache_read': out / 50}}
FAKE = {'anthropic': {'models': {x['id']: x for x in (m('claude-opus-5-5', 'claude-opus', '2026-09-22', 25, ['low', 'high', 'max']),
                                                      m('claude-sonnet-5-5', 'claude-sonnet', '2026-09-28', 15),
                                                      m('claude-haiku-5-5', 'claude-haiku', '2026-10-07', 5))}},
        'google': {'models': {x['id']: x for x in (m('gemini-4-carbon', 'gemini', '2026-11-10', 20, ['low', 'high']),
                                                   m('gemini-4-neon', 'gemini', '2026-11-18', 10))}}}
CFG = {'vendors': {'claude': {'provider': 'anthropic', 'alias_prefix': 'claude-', 'ids': {}}, 'gemini': {'provider': 'google', 'ids': {}}}}
ROSTER = {'agents': {'claude': {'tiers': [], 'models': {n: {'status': 'listed'} for n in ('opus', 'sonnet', 'haiku', 'fable')}},
                     'gemini': {'tiers': [], 'models': {n: {'status': 'listed'} for n in ('gemini-4-carbon-high', 'gemini-4-neon-high')}}}}
POLICY = {'model_tiers': {'claude': ['opus', 'sonnet']}, 'model_roster': {'pinned': {'gemini': ['gemini-4-carbon-low']}, 'vetoed': {'claude': ['fable']}}}
PRICES = {'models': {'claude-opus-5-5': {'input': 5, 'output': 25, 'cache_read': 0.5, 'cache_write': None, 'verified': '2099-01-01'},
                     'claude-haiku-5-5': {'input': 1, 'output': 4, 'cache_read': 0.1, 'cache_write': None, 'verified': '2099-01-01'}},
          'aliases': {'opus': 'claude-opus-5-5', 'haiku': 'claude-haiku-5-5'}}


def _dump(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'w') as f:
        json.dump(obj, f)


class TestStandalone(unittest.TestCase):
    def test_four_files_run_without_host_modules(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        for f in FOUR:
            shutil.copy(os.path.join(ORCH, f), d)
        for name, obj in (('fake.json', FAKE), ('cfg.json', CFG), ('roster.json', ROSTER), ('prices.json', PRICES)):
            _dump(f'{d}/data/{name}', obj)
        code = textwrap.dedent(f'''
            import json, sys
            sys.path.insert(0, {d!r})
            import model_catalogue as mc, prices_refresh as pr
            D = {d + '/data'!r}
            ok, why = mc.refresh(fetch=lambda url: open(D + '/fake.json', 'rb').read(), path=D + '/cat.json', cfg_path=D + '/cfg.json')
            assert ok, why
            r = mc.resolve(catalogue=D + '/cat.json', roster=D + '/roster.json', cfg_path=D + '/cfg.json', vetoed={{'claude': ['fable']}}, pinned={{}})
            assert r['note'] is None, r['note']
            rep, frozen = pr.run(prices_path=D + '/prices.json', cat_path=D + '/cat.json', auto_path=D + '/auto.json',
                                 changes_path=D + '/changes.jsonl', extra_names={{'claude-sonnet-5-5'}})
            print(json.dumps({{'roles': {{a: v['roles'] for a, v in r['vendors'].items()}}, 'prices': {{n: s for n, s, _, _ in rep}},
                              'frozen': frozen, 'loaded': sorted(set({HOST_ONLY!r}) & set(sys.modules))}}))''')
        p = subprocess.run([sys.executable, '-I', '-c', code], cwd=d, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        self.assertEqual(out['loaded'], [])
        self.assertEqual(out['frozen'], {})
        self.assertEqual(out['roles'], {'claude': {'strongest': 'opus', 'strong': 'sonnet', 'mid': 'haiku'},
                                        'gemini': {'strongest': 'gemini-4-carbon', 'strong': 'gemini-4-neon'}})
        self.assertEqual(out['prices'], {'claude-haiku-5-5': 'adopted', 'claude-opus-5-5': 'same', 'claude-sonnet-5-5': 'adopted'})
        self.assertEqual(json.load(open(f'{d}/data/auto.json'))['models']['claude-sonnet-5-5']['output'], 15)
        self.assertEqual(os.stat(f'{d}/data/auto.json').st_mode & 0o777, 0o600)


class TestGolden(unittest.TestCase):
    """A temporary copy of orchestration with fixed policy, prices and catalogue settings and a temporary HOME runs the real command line."""

    def setUp(self):
        self.d = d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(f'{d}/orch')
        for f in glob.glob(f'{ORCH}/*.py'):
            shutil.copy(f, f'{d}/orch')
        _dump(f'{d}/orch/model-catalogue.json', CFG)
        _dump(f'{d}/orch/policy.json', POLICY)
        _dump(f'{d}/orch/prices.json', PRICES)
        self.state = f'{d}/home/{_util.STATE_REL}'
        _dump(f'{self.state}/model-roster.json', ROSTER)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('AVALON_')}
        self.env['HOME'] = f'{d}/home'

    def cli(self, script, *args, fetched_at):
        _dump(f'{self.state}/model-catalogue.json', {'fetched_at': fetched_at, 'source': 'x', 'kept': {},
                                                     'providers': {p: v['models'] for p, v in FAKE.items()}})
        p = subprocess.run([sys.executable, f'{self.d}/orch/{script}', *args], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout

    def check(self, key, got):
        if os.environ.get('UPDATE_GOLDEN') == '1':
            with open(GOLDEN[key], 'w') as f:
                json.dump(got, f, ensure_ascii=False, indent=1)
                f.write('\n')
        with open(GOLDEN[key]) as f:
            want = json.load(f)
        self.assertEqual(set(got), set(want))
        for k in want:
            self.assertEqual(got[k], want[k], k)

    def test_show_json(self):
        self.check('show', json.loads(self.cli('model_catalogue.py', 'show', '--json', fetched_at=1000)))

    def test_prices_dry_run(self):
        out = self.cli('prices_refresh.py', '--dry-run', fetched_at=int(time.time()))
        self.check('prices', {'lines': out.splitlines()})
        self.assertFalse(os.path.exists(f'{self.state}/prices.auto.json'))


if __name__ == '__main__':
    unittest.main()
