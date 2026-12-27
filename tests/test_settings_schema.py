"""Schemas of the settings files: defaults are valid, one message per wrong field, refused writes, defaults for broken files, docs match."""
import _util  # noqa: F401
import glob, os, re, shutil, subprocess, tempfile, unittest
from unittest.mock import patch

import config_store as cs
import schema_check as sc
from jsonio import rjson, wjson

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def errs(kind, data):
    return {e['path']: e for e in sc.check_kind(kind, data)}


class SchemaTest(unittest.TestCase):
    @_util.skipUnless('orchestration/engine-files.json')
    def test_schemas_have_id_version_and_are_listed(self):
        files = rjson(os.path.join(ROOT, 'orchestration', 'engine-files.json'))['files']
        self.assertTrue({'orchestration/schemas/*', 'orchestration/schema_check.py'} <= set(files))
        for kind in set(sc.SCHEMAS.values()) | {'rule-layer'}:
            self.assertTrue(sc.load(kind)['$id'].endswith(f'/{kind}.json') and isinstance(sc.load(kind)['version'], int))

    def test_engine_defaults_validate(self):
        files = [(p, k) for pat, k in sc.ENGINE_DEFAULTS.items() for p in glob.glob(os.path.join(sc.HERE, pat))]
        self.assertGreaterEqual(len(files), 6)
        self.assertEqual([(p, sc.check_kind(k, rjson(p))) for p, k in files], [(p, []) for p, _ in files])

    def test_valid_files(self):
        self.assertEqual(sc.check('plans.json', {'_note': 'x', 'claude': {'plan': 'Max', 'monthly_usd': 100}}), [])
        self.assertEqual(sc.check('model-matrix.mine.json', {'grades': {'dev': {'a': {'role': 'mid', 'effort': None}, 'b': {'model': 'm'}, 'c': None}}}), [])
        self.assertEqual(sc.check('model-matrix.auto.json', {'auto': True, 'goal': 'saver'}), [])
        self.assertEqual(sc.check('model-tuning.json', {'adjustments': [{'rule': 'weak', 'agent': 'c', 'kind': 'write', 'from': 'a', 'to': 'b', 'since': 1, 'evidence_ts': 2.5}]}), [])
        self.assertEqual(sc.check('unknown.json', 'anything'), [])

    def test_typical_mistakes(self):
        self.assertEqual(errs('plans', {'c': {'plan': 'p', 'monthly_usd': '1'}})['c.monthly_usd']['message'], 'expected number or null, got string')
        e = errs('plans', {'claude': {'plan': 'Max', 'montly_usd': 1}})['claude.montly_usd']
        self.assertEqual(e['message'], 'unknown field')
        self.assertIn("did you mean 'monthly_usd'", e['hint'])
        e = errs('plans', {'claude': {'monthly_usd': 1}})['claude.plan']
        self.assertEqual((e['message'], e['hint']), ('required field is missing', "add 'plan'"))
        e = errs('model-matrix-auto', {'goal': 'balance'})['goal']
        self.assertIn("did you mean 'balanced'", e['hint'])
        self.assertIn('"quality"', e['hint'])
        self.assertEqual(list(errs('model-matrix-mine', {'grades': {'dev': {'x': {'role': 'mid', 'effort': 3}}}})), ['grades.dev.x.effort'])
        e = errs('environments', {'environments': {'x': {'grades': ['huge']}}, 'rules': {'rules': [{'enabled': 1}]}})
        self.assertEqual(sorted(e), ['environments.x.grades[0]', 'rules.rules[0].enabled', 'rules.rules[0].id'])
        self.assertEqual(errs('projects', {'core': {'test': True}})['core.test']['message'], 'expected string, got boolean')
        self.assertIn('(root)', errs('rule-layer', ['wrong']))
        self.assertIn('must be >= 0', sc.describe(sc.check_kind('plans', {'c': {'plan': 'p', 'monthly_usd': -1}})))


@unittest.skipUnless(shutil.which('git'), 'git not installed')
class StoreTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = os.path.join(tmp, 'private')
        self.enterContext(patch.dict(os.environ, {'AVALON_PRIVATE': self.root}))
        self.enterContext(patch.object(sc.paths, 'STATE', os.path.join(tmp, 'state')))
        self.default = os.path.join(tmp, 'plans-default.json')
        wjson(self.default, {'claude': {'plan': 'engine'}})

    def log(self):
        return subprocess.run(['git', '-C', self.root, 'log', '--format=%s'], capture_output=True, text=True).stdout.split('\n')[:-1]

    def test_write_refused_with_field_errors_no_commit(self):
        self.assertTrue(cs.write('plans.json', {'claude': {'plan': 'ok'}}, 'arthur', 'set plan'))
        with self.assertRaises(cs.SettingsError) as c:
            cs.write('plans.json', {'claude': {'plan': 7, 'extra': 1}}, 'arthur', 'break it')
        self.assertEqual(sorted(e['path'] for e in c.exception.errors), ['claude.extra', 'claude.plan'])
        self.assertIsInstance(c.exception, ValueError)
        self.assertEqual(self.log(), ['arthur: set plan'])
        self.assertEqual(rjson(cs.path('plans.json')), {'claude': {'plan': 'ok'}})

    def test_invalid_file_falls_back_and_warns_once_a_day(self):
        wjson(cs.path('plans.json'), {'claude': {'plan': 1}})
        with self.assertLogs('avalon.settings', 'WARNING') as logs:
            self.assertEqual(cs.read('plans.json', self.default), {'claude': {'plan': 'engine'}})
            self.assertEqual(cs.read('plans.json', self.default), {'claude': {'plan': 'engine'}})
        self.assertEqual(len(logs.records), 1)
        self.assertIn('claude.plan: expected string', logs.output[0])
        self.assertEqual((sc.warn_once('plans.json', []), sc.warn_once('plans.json', [], today='2099-01-01')), (False, True))

    def test_invalid_rule_layer_is_empty_with_note(self):
        from rules import layers
        bad = os.path.join(self.root, 'tuned.json')
        wjson(bad, {'rules': [{'id': 'wip_limit', 'enabeld': False}]})
        with self.assertLogs('avalon.settings', 'WARNING'):
            out = layers.load({}, tuned_path=bad, env_path=os.path.join(self.root, 'none.json'))
        self.assertIn('rules[0].enabeld: unknown field', out['notes'][0])
        self.assertIn('wip_limit', [r.id for r in out['rules']])         # that layer counts as empty and the scheduler goes on


def schema_names(schema, node=None):
    """All field names in a schema (following $ref inside the file); comment keys that start with _ (patternProperties) do not count."""
    node = schema if node is None else node
    if '$ref' in node:
        return schema_names(schema, schema['$defs'][node['$ref'].split('/')[-1]])
    subs = list(node.get('properties', {}).values()) + [node[k] for k in ('items', 'additionalProperties') if isinstance(node.get(k), dict)]
    return set(node.get('properties', {})).union(*(schema_names(schema, v) for v in subs))


def doc_names(text):
    """Names in backticks in the first column ("Field") of the docs' tables, split into parts; <placeholders> and _names do not count."""
    out, in_table = set(), False
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip('|').split('|')] if line.startswith('|') else None
        if not cells:
            in_table = False
        elif cells[0] == 'Field':
            in_table = True
        elif in_table and not set(cells[0]) <= set('-'):
            for tok in re.findall(r'`([^`]+)`', cells[0]):
                out |= {p for p in re.split(r'[.\[\]…]+', tok) if p and not p.startswith(('<', '_'))}
    return out


def section(text, anchor):
    parts = re.split(r'^## ', text, flags=re.M)
    return next(p for p in parts if re.sub(r'[^a-z0-9]+', '-', p.split('\n')[0].lower()).strip('-') == anchor) if anchor else text


class DocsTest(unittest.TestCase):
    def test_every_schema_has_a_matching_doc_section(self):
        kinds = {os.path.basename(p)[:-5] for p in glob.glob(os.path.join(sc.SCHEMA_DIR, '*.json'))}
        self.assertEqual(kinds, set(sc.SCHEMAS.values()) | {'rule-layer'})
        for kind in kinds:
            schema = sc.load(kind)
            page, _, anchor = schema.get('x-doc', '').partition('#')
            self.assertTrue(page and os.path.exists(os.path.join(ROOT, page)), f'{kind}: no doc page')
            text = section(open(os.path.join(ROOT, page)).read(), anchor)
            self.assertIn(f'orchestration/schemas/{kind}.json', text, f'{page}#{anchor} does not link {kind}')
            self.assertEqual(doc_names(text), schema_names(schema), f'{page}#{anchor} vs schemas/{kind}.json')

    def test_doc_names_parse(self):
        text = '| Field | Type |\n|---|---|\n| `grades.<grade>` | `x` |\n| `…<vendor>.role`, `rules[].id` | y |\n\n| `skip` |\n'
        self.assertEqual(doc_names(text), {'grades', 'role', 'rules', 'id'})

