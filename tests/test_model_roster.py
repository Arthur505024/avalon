"""model_roster.py (new, retired, pinned, vetoed models) and model_catalogue.role_tiers (strongest first). Fake list and catalogue, no network."""
import _util  # noqa: F401  (makes HOME temporary)
import json, os, shutil, tempfile, unittest
from unittest import mock
import conductor_ledgers, decide, tune, model_catalogue as mc, model_roster as mr
from test_model_catalogue import SAMPLE

D, L = 86400, lambda *ms: {'models': {m: {'status': 'listed'} for m in ms}}

class TestRoster(unittest.TestCase):
    def setUp(self):
        self.d = d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.pol = {'model_tiers': {'claude': ['fable', 'opus'], 'gemini': ['gemini-4-carbon-high']}, 'model_roster': {'pinned': {}, 'vetoed': {}}}
        for k, v in dict(STATE=d, ROSTER=f'{d}/r.json', AGY_MODELS=f'{d}/agy.json', CLAUDE_CFG=f'{d}/c.json', DISPATCH_LOG=f'{d}/{conductor_ledgers.DISPATCH_LOG}').items():
            self.enterContext(mock.patch.object(mr, k, v))
        self.enterContext(mock.patch.object(mr, 'policy', lambda: self.pol))
        os.makedirs(os.path.dirname(mr.DISPATCH_LOG), exist_ok=True)

    def tick(self, now, agy=None, help_text=''):
        if agy is not None:
            json.dump({'t': now, 'models': [{'id': i} for i in agy]}, open(mr.AGY_MODELS, 'w'))
        mr.tick(now, help_text=help_text, refresh=False)
        return mr.load()

    def test_discovery_missing_pinned_vetoed(self):
        a = self.tick(D, ['gemini-4-carbon-high', 'gemini-4-neon-high'], "  --model <model>  e.g. 'fable', 'opus', or 'nova'\n  -x")['agents']
        self.assertEqual((a['claude']['models']['nova']['status'], a['gemini']['models']['gemini-4-neon-high']['status']), ('listed', 'listed'))
        self.pol['model_roster'] = {'pinned': {'gemini': ['gemini-4-carbon-high']}, 'vetoed': {'gemini': ['gemini-4-x-high']}}
        r = [self.tick(i * D, ['gemini-4-x-high']) for i in (2, 3)][-1]
        g = {m: e['status'] for m, e in r['agents']['gemini']['models'].items()}
        self.assertEqual(g, {'gemini-4-neon-high': 'retired', 'gemini-4-carbon-high': 'listed'})       # the vetoed one was not added
        self.assertTrue(any(al['level'] == 'bad' and 'gemini-4-carbon-high' in al['text'] for al in r['alerts']))

    def test_not_found_twice_in_a_week_retires(self):
        self.tick(D)
        rows = [{'ts': D + i, 'to': 'claude', 'model': 'opus', 'exit': 1, 'reply': 'api_error not_found_error'} for i in (1, 2)]
        open(mr.DISPATCH_LOG, 'w').write('\n'.join(map(json.dumps, rows)) + '\n')
        self.assertEqual(self.tick(D + 10)['agents']['claude']['models']['opus']['status'], 'retired')

    def test_role_tiers_and_users(self):
        mc.refresh(fetch=lambda u: json.dumps(SAMPLE).encode(), path=self.enterContext(mock.patch.object(mc, 'CATALOGUE', f'{self.d}/cat.json')))
        json.dump({'agents': {'claude': L('haiku', 'opus', 'fable', 'sonnet'), 'gemini': L('gemini-4-carbon-high', 'gemini-4-carbon-low', 'gemini-4-neon-high')}}, open(mr.ROSTER, 'w'))
        t = mc.role_tiers(self.pol)
        self.assertEqual(t, {'claude': ['fable', 'opus', 'sonnet', 'haiku'], 'gemini': ['gemini-4-carbon-high', 'gemini-4-neon-high']})
        self.assertEqual((decide.model_tiers(self.pol), tune._tiers(self.pol), mc.role_tiers()), (t, t, t))     # fable_probe uses role_tiers()
        with mock.patch('tune.load', return_value=[]):
            self.assertEqual(decide.choose_model(self.pol, 'claude', 'write', level_row={'agent': 'claude', 'level': 'waste', 'week_left': 90})[0], 'fable')
        self.assertEqual(mc.role_tiers(self.pol, catalogue=f'{self.d}/missing.json'), self.pol['model_tiers'])
        self.pol['model_roster'] = {'pinned': {'claude': ['claude-x-1']}, 'vetoed': {'claude': ['fable']}}
        self.assertEqual(mc.role_tiers(self.pol)['claude'], ['opus', 'sonnet', 'haiku', 'claude-x-1'])

