import _util  # HOME is isolated before importing the application.
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import model_matrix as mm


class TestModelMatrix(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(mm, 'STATE', self.state))
        self.roster = self.state / 'model-roster.json'
        self.enterContext(patch.object(mm.model_roster, 'ROSTER', self.roster))
        self.catalogue = {'vendors': {
            'claude': {'roles': {'strongest': 'fable', 'strong': 'opus', 'mid': 'sonnet', 'fast': 'haiku'},
                       'models': {'sonnet': {'id': 'claude-sonnet-5-5'}},
                       'unranked': ['claude-sonnet-5'], 'efforts': ['low', 'high']},
            'codex': {'roles': {'strongest': 'astra', 'strong': 'sol'}, 'efforts': ['medium']},
            'local': {'roles': {'strongest': 'local-model'}, 'efforts': []},
        }, 'note': None}
        self.enterContext(patch.object(mm.model_catalogue, 'resolve', return_value=self.catalogue))
        self.tuned = self.state / 'model-matrix.tuned.json'
        self.mine = self.state / 'model-matrix.mine.json'

    def test_shipped_roles_only_and_scheduler_default(self):
        shipped = json.loads(mm.SHIPPED.read_text())['grades']
        catalogue = json.loads(mm.SHIPPED.with_name('model-catalogue.json').read_text())
        self.assertEqual(set(shipped), {'simple', 'dev', 'heavy', 'long', 'design'})
        for vendors in shipped.values():
            self.assertEqual(vendors.keys(), catalogue['vendors'].keys())
            for entry in vendors.values():
                if entry is not None:
                    self.assertEqual(set(entry), {'role', 'effort'})
                    self.assertIn(entry['role'], mm.model_catalogue.ROLES)
                    self.assertIsNone(entry['effort'])
        cells = mm.matrix()
        scheduler = _util.fixture_config('scheduler.json', load=True)   # does not read the shipped crew_default
        for grade, (vendor, model) in scheduler['crew_default'].items():
            self.assertEqual(cells[grade][vendor]['resolved_model'], model)
        self.assertEqual(cells['long']['local']['resolved_model'], 'local-model')
        self.assertFalse(list(self.state.iterdir()))

    def test_layers_clear_and_reset(self):
        tuned = {'grades': {'simple': {'claude': {'role': 'strong', 'effort': 'low'}}}}
        self.tuned.write_text(json.dumps(tuned))
        self.tuned.chmod(0o600)
        shipped = mm.SHIPPED.read_bytes()
        self.assertEqual(mm.cell('simple', 'claude'),
                         dict(value='strong', effort='low', layer='tuned', resolved_model='opus'))
        mm.set_cell('simple', 'claude', None)
        self.assertEqual(mm.cell('simple', 'claude'),
                         dict(value=None, effort=None, layer='mine', resolved_model=None))
        mm.clear_cell('simple', 'claude')
        self.assertEqual(mm.cell('simple', 'claude')['layer'], 'tuned')
        mm.set_cell('simple', 'claude', 'fast', 'high')
        mm.set_cell('dev', 'claude', None)
        self.assertEqual(mm.cell('simple', 'claude')['resolved_model'], 'haiku')
        self.assertEqual(mm.reset_mine(), 2)
        self.assertEqual(mm.reset_mine(), 0)
        self.assertEqual(mm.cell('simple', 'claude')['layer'], 'tuned')
        self.assertEqual(mm.cell('dev', 'claude')['layer'], 'shipped')
        self.assertEqual(json.loads(self.tuned.read_text()), tuned)
        self.assertEqual(mm.SHIPPED.read_bytes(), shipped)
        self.assertEqual(stat.S_IMODE(self.mine.stat().st_mode), 0o600)

    def test_role_follows_catalogue_while_pin_stays(self):
        mm.set_cell('dev', 'claude', {'model': 'claude-sonnet-5'}, None)
        self.catalogue['vendors']['claude']['unranked'] = []
        self.catalogue['vendors']['claude']['roles']['mid'] = 'new-sonnet'
        self.assertEqual(mm.cell('dev', 'claude')['resolved_model'], 'claude-sonnet-5')
        self.assertEqual(mm.cell('simple', 'claude')['resolved_model'], 'new-sonnet')
        del self.catalogue['vendors']['claude']['roles']['mid']
        cell = mm.cell('simple', 'claude')
        self.assertIsNone(cell['resolved_model'])
        self.assertIn('mid', cell['reason'])

    def catalogue_file(self, **providers):
        path = self.state / 'catalogue.json'
        path.write_text(json.dumps({'providers': {p: {m['id']: m for m in ms} for p, ms in providers.items()}}))
        self.enterContext(patch.object(mm.model_catalogue, 'CATALOGUE', str(path)))

    def test_model_pin_uses_exact_id_and_does_not_follow_alias(self):
        exact = 'claude-sonnet-5-5'
        mm.set_cell('dev', 'claude', {'model': exact})
        mm.set_cell('simple', 'claude', {'model': 'sonnet'})
        self.catalogue['vendors']['claude']['models']['sonnet']['id'] = 'claude-sonnet-6'
        for grade, name in (('dev', exact), ('simple', 'sonnet')):
            self.assertEqual(json.loads(self.mine.read_text())['grades'][grade]['claude']['model'], name)
            self.assertEqual(mm.cell(grade, 'claude')['resolved_model'], name)
        self.catalogue['vendors']['claude']['models'].clear()
        mm.set_cell('simple', 'claude', {'model': 'sonnet'})      # no exact id known: still the alias, never a guess
        self.assertEqual(mm.cell('simple', 'claude')['value'], {'model': 'sonnet'})

    def test_versions_are_the_latest_two_per_listed_family(self):
        entry = lambda id, family, date: {'id': id, 'family': family, 'release_date': date}
        self.catalogue_file(anthropic=[
            entry('claude-opus-5-4', 'claude-opus', 'r1'), entry('claude-opus-5-5-20000101', 'claude-opus', 'r2'),
            entry('claude-opus-5-5', 'claude-opus', 'r2'), entry('claude-opus-5-6', 'claude-opus', 'r4'),
            entry('claude-sonnet-5-5', 'claude-sonnet', 'r3'), entry('claude-other-1', 'claude-other', 'r5')])
        claude = self.catalogue['vendors']['claude']
        ids = lambda vendor, info: [v['id'] for v in mm.versions(vendor, info)]
        self.assertEqual(ids('claude', claude), ['claude-opus-5-6', 'claude-sonnet-5-5', 'claude-opus-5-5'])
        self.assertEqual(mm.versions('claude', claude)[0], {'id': 'claude-opus-5-6', 'alias': 'opus', 'version': '5.6', 'effort': None})
        self.assertEqual(ids('codex', self.catalogue['vendors']['codex']), [])
        # a vendor with exact names only: nothing beyond its own list, neither offered nor accepted
        names = ['claude-opus-5-5-high', 'claude-opus-5-5-medium', 'claude-opus-5-5-low', 'claude-sonnet-5-5-high']
        self.roster.write_text(json.dumps({'agents': {'agclaude': {'models': {
            **{n: {'status': 'listed'} for n in reversed(names)}, 'claude-sonnet-5-5-medium': {'status': 'retired'}}}}}))
        own = {'roles': {'strongest': 'claude-opus-5-5', 'strong': 'claude-sonnet-5-5'}, 'models': {
            n: {'id': n, 'release_date': 'r2'} for n in ('claude-opus-5-5', 'claude-sonnet-5-5')}}
        self.catalogue['vendors']['agclaude'] = own
        self.assertCountEqual(ids('agclaude', own), names)
        self.assertEqual([n for n in ids('agclaude', own) if 'opus' in n], names[:3])
        self.assertEqual(next(v for v in mm.versions('agclaude', own) if v['id'] == names[0]),
                         {'id': names[0], 'alias': 'opus', 'version': '5.5', 'effort': 'high'})
        for name in names:
            mm.set_cell('dev', 'agclaude', {'model': name})
            self.assertEqual(mm.cell('dev', 'agclaude')['value'], {'model': name})
        for name in ('claude-opus-5-6', 'claude-opus-5-5', 'claude-sonnet-5-5', 'claude-sonnet-5-5-medium'):
            with self.assertRaisesRegex(ValueError, 'Unknown model'):
                mm.set_cell('dev', 'agclaude', {'model': name})
        for name in ids('claude', claude):
            mm.set_cell('dev', 'claude', {'model': name})
            self.assertEqual(mm.cell('dev', 'claude')['value'], {'model': name})
        with self.assertRaisesRegex(ValueError, 'Unknown model'):
            mm.set_cell('dev', 'claude', {'model': 'claude-opus-5-4'})

    def test_model_pin_preserves_variant_from_vendor_roster(self):
        variant = 'gemini-4-carbon-high'
        entry = {'status': 'active'}
        agents = {'gemini': {'tiers': [variant], 'models': {variant: entry}}}
        self.roster.write_text(json.dumps({'agents': agents}))
        self.catalogue['vendors']['gemini'] = {'models': {'gemini-4-carbon': {'id': 'gemini-4-carbon'}}}
        mm.set_cell('dev', 'gemini', {'model': variant})
        self.assertEqual(mm.cell('dev', 'gemini')['resolved_model'], variant)
        with self.assertRaisesRegex(ValueError, 'Unknown model'):
            mm.set_cell('dev', 'claude', {'model': variant})
        entry['status'] = 'retired'
        self.roster.write_text(json.dumps({'agents': agents}))
        with self.assertRaisesRegex(ValueError, 'Unknown model'):
            mm.set_cell('dev', 'gemini', {'model': variant})
        got = mm.cell('dev', 'gemini')                          # retired, and no other model: none, and the square says why
        self.assertEqual((got['value'], got['resolved_model']), ({'model': variant}, None))
        self.assertIn(f'no longer offers {variant}', got['reason'])

    def test_invalid_edits_rejected(self):
        for args, reason in [
            (('typo', 'claude', None), 'grade'),
            (('simple', 'typo', None), 'vendor'),
            (('simple', 'claude', 'typo'), 'role'),
            (('simple', 'claude', {'model': 'astra'}), 'model'),
            (('simple', 'claude', 'mid', 'medium'), 'effort'),
        ]:
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, reason):
                mm.set_cell(*args)
        self.assertFalse(self.mine.exists())

    def test_bad_overrides_are_empty_and_writable(self):
        self.mine.write_bytes(b'\xff')
        self.tuned.write_text('{"grades": {"simple": {"claude": []}}}')
        self.assertEqual(mm.cell('simple', 'claude')['layer'], 'shipped')
        mm.set_cell('simple', 'claude', 'strongest')
        self.assertEqual(mm.cell('simple', 'claude')['resolved_model'], 'fable')

    def test_failed_replace_keeps_previous_mine(self):
        mm.set_cell('simple', 'claude', 'fast')
        paths = set(self.state.iterdir())
        with patch.object(mm.os, 'replace', side_effect=OSError('write failed')):
            with self.assertRaisesRegex(OSError, 'write failed'):
                mm.set_cell('simple', 'claude', 'strongest')
        self.assertEqual(mm.cell('simple', 'claude')['resolved_model'], 'haiku')
        self.assertEqual(set(self.state.iterdir()), paths)

    def test_cli(self):
        mm.main(['set', 'simple', 'claude', 'model:sonnet', '--effort', 'low'])
        with redirect_stdout(StringIO()) as output:
            mm.main(['show', '--json'])
        self.assertEqual(json.loads(output.getvalue())['simple']['claude'],
                         dict(value={'model': 'sonnet'}, effort='low', layer='mine', resolved_model='sonnet'))
        mm.main(['clear', 'simple', 'claude'])
        mm.main(['set', 'simple', 'claude', 'none'])
        with redirect_stdout(StringIO()) as output:
            mm.main(['reset'])
        self.assertIn('1 cell', output.getvalue())


if __name__ == '__main__':
    unittest.main()
