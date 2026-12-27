"""Layered rule settings. Later layers win: core (in the code, cannot be switched off) < default (rules/default.json) < edition
(rules/editions/<name>.json, chosen in scheduler.json) < tuned (<STATE>/rules-tuned.json) < engine < environment ('rules' in environments.json,
see env_source). engine = rules-engine.json in the settings repository, written when a proposal goes live. The old gates do not read it; for
'_cfg' see overlay. A layer is {"rules": [{"id", "enabled"?, "params"?}], "order"?: [id...]}. A known id: switch it and merge the params; a new
id is added at the end. order moves the listed ids to the front and keeps the others as they are. Switching off a core rule has no effect and
is noted in 'refused'. A file that is broken or does not fit schemas/rule-layer.json counts as empty, with a note and one warning per file and
day."""
import functools, json, os

import paths
import schema_check
from jsonio import rjson
from rules import Rule, policy_hash

HERE = os.path.dirname(os.path.abspath(__file__))
ORCH = os.path.dirname(HERE)
REVIEW_PICK_CORE = {'floor': True, 'cross_vendor_first': True, 'raise_levels_max': 1}
CORE_RULES = (('sandbox', {}), ('forbidden_content', {}), ('secrets', {}), ('scope', {}),
              ('review_pick', REVIEW_PICK_CORE))
LAYERS = ('core', 'default', 'edition', 'tuned', 'engine', 'environment')
ENGINE_FILE = 'rules-engine.json'


def engine_path():
    return os.path.join(paths.get('PRIVATE'), 'settings', ENGINE_FILE)


def overlay(cfg, engine=None):
    """Scheduler settings with the '_cfg' values of the engine layer, as a new object. Only for the engine and its dual and shadow runs."""
    engine = rjson(engine_path()) if engine is None else engine
    over = engine.get('_cfg') if isinstance(engine, dict) else None
    if not isinstance(over, dict) or not over:
        return cfg
    out = json.loads(json.dumps(cfg or {}))
    for k, v in over.items():
        *head, last = k.split('.')
        functools.reduce(lambda n, h: n.setdefault(h, {}), head, out)[last] = v
    return out


def env_source():
    """Where the environment rules come from; the quiet hours use this too (outside._env_rules). settings/environments.json in the settings
    repository wins, unless it is broken or has no 'rules'. An explicit empty value ([], {}, {"rules": []}) means no rules, and only 'order'
    means only an order: neither falls back to the file of the engine. Returns a path, or {} for an explicit empty value. Reads only."""
    import environments
    path = os.path.join(paths.get('PRIVATE'), 'settings', 'environments.json')
    own = rjson(path)
    if isinstance(own, dict) and own.get('rules') in ([], {}):
        return {}
    if own is not None and (errs := schema_check.check('environments.json', own)):
        schema_check.warn_once('environments.json', errs)
        own = None
    return path if isinstance(own, dict) and 'rules' in own else environments.DEFAULT_PATH


def _read(path, key, notes, layer, missing_note):
    """Read one layer as {'rules': [...], 'order': [...]}; both empty when it is missing or broken."""
    try:
        if isinstance(path, dict):             # simulation: the content itself, no file
            data = path
        else:
            with open(path) as f:
                data = json.load(f)
    except FileNotFoundError:
        if missing_note:
            notes.append(f'{layer}: {path} missing, layer empty')
        return {}
    except (OSError, ValueError) as e:
        notes.append(f'{layer}: {path} unreadable ({type(e).__name__}), layer empty')
        return {}
    spec = data.get(key, {}) if key and isinstance(data, dict) else data
    if key and spec in (None, {}):
        return {}
    errs = schema_check.validate(spec, schema_check.load('rule-layer'), key or '')
    if errs:
        notes.append(f'{layer}: {path} has a bad shape ({schema_check.describe(errs)}), layer empty')
        if not isinstance(path, dict):         # no warning marker for a simulation
            schema_check.warn_once(path, errs)
        return {}
    return spec


def _apply(active, spec, layer, core_ids, refused):
    by_id = {r['id']: r for r in active}
    for item in spec.get('rules', []):
        rid = item['id']
        r = by_id.get(rid)
        if r is None:
            r = by_id[rid] = {'id': rid, 'enabled': True, 'params': {}, 'layer': layer, 'sources': {}}
            active.append(r)
        if 'enabled' in item:
            if rid in core_ids and item['enabled'] is not True:
                refused.append({'id': rid, 'layer': layer, 'reason': 'core rule cannot be disabled'})
            else:
                r['enabled'] = item['enabled'] is True
        sources = r['sources']
        params = {k: v for k, v in item.get('params', {}).items() if sources.get(k) != 'core'}
        r['params'].update(params)
        sources.update(dict.fromkeys(params, layer))   # the layer that set each param last
    head = [by_id[i] for i in dict.fromkeys(spec.get('order', [])) if i in by_id]
    active[:] = head + [r for r in active if r not in head]


def load(cfg=None, *, default_path=None, edition_dir=None, tuned_path=None, env_path=None, engine_path=None, core=CORE_RULES):
    """The rules in force: {'rules': [Rule...] (those switched on), 'specs', 'refused', 'notes', 'edition', 'policy_hash'}. The hash includes
    '_cfg' of the engine layer: a change there makes simulation results stale. A simulation that passes tuned itself does not read that layer."""
    if cfg is None:
        try:
            with open(os.path.join(ORCH, 'scheduler.json')) as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = {}
    rcfg = cfg.get('rules') if isinstance(cfg, dict) else None
    edition = rcfg.get('edition') if isinstance(rcfg, dict) else None
    notes, refused = [], []
    active = [{'id': rid, 'enabled': True, 'params': dict(p), 'layer': 'core', 'sources': dict.fromkeys(p, 'core')}
              for rid, p in core]
    core_ids = {r['id'] for r in active}
    layers = [('default', default_path or os.path.join(HERE, 'default.json'), None, True)]
    if edition:
        if isinstance(edition, str) and edition.replace('-', '').replace('_', '').isalnum():
            layers.append(('edition', os.path.join(edition_dir or os.path.join(HERE, 'editions'), f'{edition}.json'), None, True))
        else:
            notes.append(f'edition: bad name {edition!r}, layer empty')
    layers += [('tuned', tuned_path or os.path.join(paths.STATE, 'rules-tuned.json'), None, False),
               ('environment', env_source() if env_path is None else env_path, 'rules', False)]
    if engine_path is not None or not isinstance(tuned_path, dict):
        layers.insert(-1, ('engine', engine_path or os.path.join(paths.get('PRIVATE'), 'settings', ENGINE_FILE), None, False))
    over = None
    for layer, path, key, missing_note in layers:
        spec = _read(path, key, notes, layer, missing_note)
        _apply(active, spec, layer, core_ids, refused)
        over = spec.get('_cfg') if layer == 'engine' else over
    rules = [Rule(r['id'], params=r['params']) for r in active if r['enabled']]
    return {'rules': rules, 'specs': active, 'refused': refused, 'notes': notes,
            'edition': edition, 'policy_hash': policy_hash(rules + ([Rule('_cfg', params=over)] if over else []))}
