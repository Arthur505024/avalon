"""The rule review_pick (rules/review_pick.py + quest_runner.review_chain): another vendor first, then the weakest model above a lowest level;
a veto skips the vendor; raise_levels is limited; shipped and tune layers have no effect, only models pinned by the owner count. No dispatch."""
import _util  # noqa: F401  replaces HOME first
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import decide
import model_catalogue
import model_matrix
import model_roster
import quest_runner as qr
from rules import layers, readout, review_pick

CFG = dict(_util.fixture_config('scheduler.json', load=True), review_vendors=['codex', 'gemini', 'grok'])
CAT = {'vendors': {
    'claude': {'roles': {'strongest': 'fable', 'strong': 'opus', 'mid': 'sonnet', 'fast': 'haiku'}},
    'codex': {'roles': {'strongest': 'gpt-6.2-astra', 'strong': 'gpt-6.2-sol', 'mid': 'gpt-6.1-terra'}},
    'gemini': {'roles': {'strongest': 'gemini-4-carbon', 'strong': 'gemini-4-pro', 'fast': 'gemini-4-flash'}},
    'grok': {'roles': {'strongest': 'grok-4.7'}},
}, 'note': None}
REAL_LOAD = layers.load


class ReviewPick(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(model_catalogue, 'resolve', return_value=CAT))
        self.enterContext(patch.object(qr, '_can_work', return_value=True))
        self.enterContext(patch.object(review_pick, 'vetoed', return_value=set()))

    def pick(self, model, q=None, cfg=CFG):
        st = {'history': [], 'step': 'test', 'round': 1, 'built_by': ['claude', model]}
        return qr._reviewer(st, q or {'codex': True, 'gemini': True, 'grok': True, 'claude': True}, {}, cfg), st

    def tuned(self, params):
        return patch.object(layers, 'load', lambda cfg=None, **k: REAL_LOAD(
            cfg, tuned_path={'rules': [{'id': 'review_pick', 'params': params}]}, engine_path={}))

    def pin_owner(self, cell, layer='mine'):
        """Write the owner (or tune) layer into the temporary state; it reads no real clock and writes no calendar date."""
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(model_matrix, 'STATE', state))
        grades = {g: {'codex': cell} for g in ('simple', 'dev', 'heavy', 'design', 'long')}
        (state / f'model-matrix.{layer}.json').write_text(json.dumps({'grades': grades}))
        return state

    def test_opus_build_gets_codex_sol_not_astra(self):
        who, st = self.pick('opus')
        self.assertEqual(who, ['codex', '--model', 'gpt-6.2-sol'])
        d = st['history'][-1]['detail']
        for part in ('codex --model gpt-6.2-sol', 'builder claude opus level strong', 'review_pick (floor strong',
                     'raise_levels=0 from default'):
            self.assertIn(part, d)

    def test_fable_build_needs_astra_by_floor_only(self):
        self.assertEqual(review_pick.params(CFG)['raise_levels'], 0)
        self.assertEqual(self.pick('fable')[0], ['codex', '--model', 'gpt-6.2-astra'])

    def test_sonnet_build_gets_codex_terra(self):
        self.assertEqual(self.pick('sonnet')[0], ['codex', '--model', 'gpt-6.1-terra'])

    def test_grok_single_model_serves_any_level(self):
        cfg = dict(CFG, review_vendors=['grok'])
        for m in ('fable', 'opus', 'sonnet', 'haiku'):
            self.assertEqual(self.pick(m, cfg=cfg)[0], ['grok', '--model', 'grok-4.7'], m)

    def test_vetoed_floor_models_skip_vendor(self):
        with patch.object(review_pick, 'vetoed', side_effect=lambda v: {'gpt-6.2-astra'} if v == 'codex' else set()):
            who, st = self.pick('fable')
            self.assertEqual(who, ['gemini', '--model', 'gemini-4-carbon'])
            self.assertIn('codex (models at least as strong as claude fable are vetoed (gpt-6.2-astra))', st['history'][-1]['detail'])
            self.assertEqual(self.pick('opus')[0], ['codex', '--model', 'gpt-6.2-sol'])   # a build one level lower is not affected

    def test_no_quota_skips_to_next_vendor_at_floor(self):
        self.assertEqual(self.pick('opus', {'codex': False, 'gemini': True})[0], ['gemini', '--model', 'gemini-4-pro'])

    def test_model_quota_checks_only_models_at_or_above_floor(self):
        window = {'name': 'astra_week', 'model': 'astra'}
        roster = {'agents': [{'agent': 'codex', 'quota': {'windows': [window]}}]}
        with patch.object(qr, '_roster', return_value=roster), patch.object(decide, 'gate', return_value={'ok': False}):
            who, st = self.pick('fable')
            self.assertEqual(who, ['gemini', '--model', 'gemini-4-carbon'])
            self.assertIn('codex (no quota for available models at least as strong as claude fable)', st['history'][-1]['detail'])
            self.assertEqual(self.pick('opus')[0], ['codex', '--model', 'gpt-6.2-sol'])

    def test_build_matrix_pin_has_no_effect(self):
        pin = {g: {'codex': {'value': 'model:gpt-6.2-astra', 'layer': 'mine'}} for g in ('simple', 'dev', 'heavy')}
        with patch.object(model_matrix, 'matrix', return_value=pin) as matrix, \
                patch.object(model_matrix, 'cell') as cell:
            self.assertEqual(self.pick('opus')[0], ['codex', '--model', 'gpt-6.2-sol'])
            cfg = dict(CFG, crew_default={'dev': ['claude', 'opus']})
            self.assertEqual(qr._reviewer({'grade': 'dev'}, {'codex': True}, {}, cfg), ['codex', '--model', 'gpt-6.2-sol'])
            self.assertEqual(qr._review_vendors({'grade': 'dev'}, cfg), cfg['review_vendors'])
            matrix.assert_not_called()
            cell.assert_not_called()

    def test_raise_levels_capped_and_core_fixed(self):
        with self.tuned({'raise_levels': 1}):
            self.assertEqual(self.pick('opus')[0], ['codex', '--model', 'gpt-6.2-astra'])
            self.assertEqual(self.pick('fable')[0], ['codex', '--model', 'gpt-6.2-astra'])   # nothing higher: back to the lowest level allowed
            self.assertIn('raise_levels=1 from tuned', self.pick('sonnet')[1]['history'][-1]['detail'])
        with self.tuned({'raise_levels': 5, 'floor': False, 'cross_vendor_first': False}):
            self.assertEqual(review_pick.params(CFG)['raise_levels'], 1)
            self.assertEqual(self.pick('sonnet')[0], ['codex', '--model', 'gpt-6.2-sol'])
            self.assertEqual(self.pick('fable', cfg=dict(CFG, review_vendors=['claude', 'codex']))[0],
                             ['codex', '--model', 'gpt-6.2-astra'])                          # same vendor left out, the lowest level still holds
        loaded = REAL_LOAD(CFG, engine_path={'rules': [{'id': 'review_pick', 'enabled': False, 'params': {
            'floor': False, 'cross_vendor_first': False, 'raise_levels_max': 10}}]})
        effective = next(s for s in loaded['specs'] if s['id'] == 'review_pick')
        self.assertEqual(effective['params'], {'floor': True, 'cross_vendor_first': True, 'raise_levels_max': 1, 'raise_levels': 0})
        self.assertIn({'id': 'review_pick', 'layer': 'engine', 'reason': 'core rule cannot be disabled'}, loaded['refused'])

    def test_owner_pin_sol_skips_codex_for_strongest_builder(self):
        """The builder grok-4.7 is the strongest and Codex is pinned to sol: astra may not be chosen, a vendor below the level is skipped."""
        self.pin_owner({'model': 'gpt-6.2-sol', 'effort': None})
        ranked = [(0, 'gpt-6.2-astra'), (1, 'gpt-6.2-sol'), (2, 'gpt-6.1-terra')]
        for floor in (None, 0):
            veto = set()
            got, why = review_pick.choose(ranked, floor, veto, 0, lambda m: True)
            self.assertIsNone(got, floor)
            self.assertEqual(why, 'vetoed', floor)
            self.assertIn('pinned to gpt-6.2-sol below floor strongest', veto)
            self.assertNotIn('gpt-6.2-astra', veto)
        who, skipped = qr.review_chain('grok', 'grok-4.7', {'codex': True, 'gemini': True, 'grok': True}, CFG)
        self.assertEqual(who, ['gemini', '--model', 'gemini-4-carbon'])
        self.assertNotIn('gpt-6.2-astra', who)
        self.assertIn('pinned to gpt-6.2-sol below floor strongest', dict(skipped)['codex'])
        st = {'history': [], 'step': 'test', 'round': 1, 'built_by': ['grok', 'grok-4.7']}
        who = qr._reviewer(st, {'codex': True, 'gemini': True, 'grok': True, 'claude': True}, {}, CFG)
        self.assertEqual(who, ['gemini', '--model', 'gemini-4-carbon'])
        detail = st['history'][-1]['detail']
        self.assertIn('builder grok grok-4.7 level strongest', detail)
        self.assertIn('codex (', detail)
        self.assertIn('pinned to gpt-6.2-sol below floor strongest', detail)

    def test_owner_pin_sol_is_chosen_for_strong_builder(self):
        self.pin_owner({'model': 'gpt-6.2-sol', 'effort': None})
        ranked = [(0, 'gpt-6.2-astra'), (1, 'gpt-6.2-sol'), (2, 'gpt-6.1-terra')]
        for floor in (1, 2, 3):
            got, why = review_pick.choose(ranked, floor, set(), 0, lambda m: True)
            self.assertEqual((got, why), ('gpt-6.2-sol', None), floor)
        who, st = self.pick('opus')
        self.assertEqual(who, ['codex', '--model', 'gpt-6.2-sol'])
        self.assertNotIn('gpt-6.2-astra', who)
        self.assertNotIn('below floor', st['history'][-1]['detail'])

    def test_owner_pin_below_floor_keeps_same_vendor_fallback(self):
        self.pin_owner({'model': 'gpt-6.2-sol', 'effort': None})
        cfg = dict(CFG, review_vendors=['codex'])
        st = {'history': [], 'step': 'test', 'round': 1, 'built_by': ['grok', 'grok-4.7']}
        who = qr._reviewer(st, {'codex': True, 'grok': True}, {}, cfg)
        self.assertEqual(st.get('review_fallback'), 'same-vendor')
        self.assertEqual(who[0], 'grok')
        self.assertNotIn('gpt-6.2-astra', who)
        self.assertIn('pinned to gpt-6.2-sol below floor strongest', st['history'][-1]['detail'])
        self.assertIn('same-vendor fallback', st['history'][-1]['detail'])

    def test_tuned_layer_pin_does_not_restrict_review(self):
        self.pin_owner({'model': 'gpt-6.2-sol', 'effort': None}, layer='tuned')
        self.assertEqual(self.pick('fable')[0], ['codex', '--model', 'gpt-6.2-astra'])

    def test_rules_readout_reports_effective_parameter(self):
        with self.tuned({'raise_levels': 5}), tempfile.TemporaryDirectory() as state:
            [rule] = readout.build(state, CFG, 0)['crew_rules']
        self.assertEqual((rule['id'], rule['name'], rule['layer']), ('review_pick', 'Reviewer model', 'core'))
        self.assertIn('The build model matrix does not affect review', rule['what'])
        self.assertEqual(rule['params'], [{'label': 'Levels above the builder', 'value': '1', 'allowed': '0–1', 'source': 'tuned'}])


def _m(id, family, out):
    return {'id': id, 'family': family, 'name': id, 'release_date': '2026-11-01', 'cost': {'input': 1, 'output': out}}


class VetoedAndRetired(unittest.TestCase):
    """Vetoed models are marked retired and leave the tiers: that must not raise a review level (sol does not become `strongest`)."""
    def setUp(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        cat = {'fetched_at': 1, 'providers': {
            'openai': {k: _m(k, k, o) for k, o in (('gpt-6.2-astra', 40), ('gpt-6.2-sol', 20), ('gpt-6.1-terra', 10))},
            'anthropic': {f'claude-{k}-5-5': _m(f'claude-{k}-5-5', f'claude-{k}', o)
                          for k, o in (('fable', 50), ('opus', 25), ('sonnet', 12), ('haiku', 1))}}}
        conf = {'vendors': {'codex': {'provider': 'openai'}, 'claude': {'provider': 'anthropic', 'alias_prefix': 'claude-'}}}
        roster = {'agents': {
            'claude': {'tiers': [], 'models': {k: {'status': 'listed'} for k in ('fable', 'opus', 'sonnet', 'haiku')}},
            'codex': {'tiers': ['gpt-6.2-sol', 'gpt-6.1-terra'], 'models': {
                'gpt-6.2-astra': {'status': 'retired', 'retired_reason': 'vetoed in policy.json'},
                'gpt-6.2-sol': {'status': 'active', 'promoted': 1}, 'gpt-6.1-terra': {'status': 'active', 'promoted': 1}}}}}
        for name, obj in (('cat', cat), ('conf', conf), ('roster', roster)):
            with open(os.path.join(d, name), 'w') as f:
                json.dump(obj, f)
        pol = {'model_roster': {'vetoed': {'codex': ['gpt-6.2-astra']}, 'pinned': {}}}
        for obj, attr, val in ((model_catalogue, 'CATALOGUE', f'{d}/cat'), (model_catalogue, 'CONFIG', f'{d}/conf'),
                               (model_roster, 'ROSTER', f'{d}/roster'), (model_roster, 'policy', lambda: pol),
                               (qr, '_can_work', lambda v: True)):
            self.enterContext(patch.object(obj, attr, val))
        self.cfg = dict(CFG, review_vendors=['codex'])

    def test_retired_veto_does_not_promote_lower_models(self):
        self.assertEqual(model_catalogue.resolve(vetoed={})['vendors']['codex']['roles']['strongest'], 'gpt-6.2-sol')   # or it would be raised
        who, skipped = qr.review_chain('claude', 'fable', {'codex': True}, self.cfg)
        self.assertIsNone(who)
        self.assertEqual(skipped, [('codex', 'models at least as strong as claude fable are vetoed (gpt-6.2-astra)')])
        self.assertEqual(qr.review_chain('claude', 'opus', {'codex': True}, self.cfg)[0], ['codex', '--model', 'gpt-6.2-sol'])
        self.assertEqual(qr.review_chain('claude', 'sonnet', {'codex': True}, self.cfg)[0], ['codex', '--model', 'gpt-6.1-terra'])
        self.assertEqual(qr.review_basis('claude', 'opus', self.cfg)[0], 'strong')


if __name__ == '__main__':
    unittest.main()
