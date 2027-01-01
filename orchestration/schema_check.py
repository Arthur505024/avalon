#!/usr/bin/env python3
"""Checks settings files against their JSON Schema, with the standard library only. One schema per file in schemas/ (part of draft 2020-12).
Known: type, properties, patternProperties, required, additionalProperties, enum, const, items,
minimum, maximum, minLength, pattern, $ref (same file, #/$defs/...). Other keywords are ignored.
Errors: [{path, message, hint}]. Run directly, it checks the settings repository and the defaults of the engine; exit 1 on an error."""
import datetime, difflib, fcntl, functools, glob, json, logging, os, re, sys

import paths
from jsonio import rjson

HERE = os.path.dirname(os.path.realpath(__file__))
SCHEMA_DIR = os.path.join(HERE, 'schemas')
SCHEMAS = {'environments.json': 'environments', 'model-matrix.mine.json': 'model-matrix-mine',
           'model-matrix.tuned.json': 'model-matrix-tuned', 'model-matrix.auto.json': 'model-matrix-auto',
           'model-tuning.json': 'model-tuning', 'plans.json': 'plans', 'projects.json': 'projects'}
ENGINE_DEFAULTS = {'environments.json': 'environments', 'model-matrix.json': 'model-matrix-mine', 'plans.json': 'plans',
                   'projects.json': 'projects', 'rules/default.json': 'rule-layer', 'rules/editions/*.json': 'rule-layer'}
TYPES = {'integer': int, 'number': (int, float), 'object': dict, 'array': list, 'string': str, 'boolean': bool, 'null': type(None)}


@functools.lru_cache(None)
def load(kind):
    return rjson(os.path.join(SCHEMA_DIR, f'{kind}.json'))


def _is(v, t):
    return isinstance(v, TYPES[t]) and not (t in ('integer', 'number') and isinstance(v, bool))


def _tname(v):
    return next((t for t in ('boolean', 'integer', 'number', 'string', 'array', 'object', 'null') if _is(v, t)), type(v).__name__)


def validate(value, schema, path='', root=None):
    root = root or schema
    if '$ref' in schema:
        node = root
        for part in schema['$ref'].lstrip('#/').split('/'):
            node = node[part]
        return validate(value, node, path, root)
    err = lambda msg, hint='': [{'path': path or '(root)', 'message': msg, 'hint': hint}]
    want = schema.get('type')
    if want is not None:
        want = [want] if isinstance(want, str) else want
        if not any(_is(value, t) for t in want):
            return err(f'expected {" or ".join(want)}, got {_tname(value)}', 'use ' + ' or '.join(want))
    if 'const' in schema and value != schema['const']:
        return err(f'must be {json.dumps(schema["const"])}', f'use {json.dumps(schema["const"])}')
    if 'enum' in schema and value not in schema['enum']:
        close = difflib.get_close_matches(str(value), [str(e) for e in schema['enum']], 1)
        return err(f'{json.dumps(value)} is not allowed', (f'did you mean {close[0]!r}? ' if close else '')
                   + 'use one of: ' + ', '.join(json.dumps(e) for e in schema['enum']))
    out = []
    if isinstance(value, str):
        if len(value) < schema.get('minLength', 0):
            out += err(f'must be at least {schema["minLength"]} characters', 'fill it in or remove the key')
        if 'pattern' in schema and not re.search(schema['pattern'], value):
            out += err(f'{value!r} does not match {schema["pattern"]}', 'check spelling and allowed characters')
    if _is(value, 'number'):
        if 'minimum' in schema and value < schema['minimum']:
            out += err(f'must be >= {schema["minimum"]}')
        if 'maximum' in schema and value > schema['maximum']:
            out += err(f'must be <= {schema["maximum"]}')
    if isinstance(value, list) and 'items' in schema:
        for i, item in enumerate(value):
            out += validate(item, schema['items'], f'{path}[{i}]', root)
    if isinstance(value, dict):
        props, pats = schema.get('properties', {}), schema.get('patternProperties', {})
        for k in schema.get('required', []):
            if k not in value:
                out += [{'path': f'{path}.{k}'.lstrip('.'), 'message': 'required field is missing', 'hint': f'add {k!r}'}]
        extra = schema.get('additionalProperties', True)
        for k, v in value.items():
            sub = f'{path}.{k}'.lstrip('.')
            matched = [s for p, s in pats.items() if re.search(p, k)]
            if k in props:
                out += validate(v, props[k], sub, root)
            for s in matched:
                out += validate(v, s, sub, root)
            if k in props or matched:
                continue
            if extra is False:
                close = difflib.get_close_matches(k, list(props), 1)
                out += [{'path': sub, 'message': 'unknown field', 'hint': (f'did you mean {close[0]!r}? ' if close else '')
                         + ('allowed: ' + ', '.join(props) if props else 'remove it') + '; keys starting with _ are comments'}]
            elif isinstance(extra, dict):
                out += validate(v, extra, sub, root)
    return out


def check(name, data):
    """name = file in the settings repository; [] for one without a schema. rules in environments.json is also checked as a rule-layer."""
    return check_kind(SCHEMAS[name], data) if name in SCHEMAS else []


def check_kind(kind, data):
    errs = validate(data, load(kind))
    if kind == 'environments' and isinstance(data, dict) and isinstance(data.get('rules'), dict):
        errs += validate(data['rules'], load('rule-layer'), 'rules')
    return errs


def describe(errs):
    return '; '.join(f"{e['path']}: {e['message']}" + (f" ({e['hint']})" if e['hint'] else '') for e in errs)


def warn_once(name, errs, today=None, using='the default'):
    """Log a warning when a settings file is not valid, and what is used instead: once per file and day, also when several
    readers see it at once (the note is checked and written under a lock). Returns whether it was logged."""
    today, marker = today or datetime.date.today().isoformat(), os.path.join(paths.STATE, 'settings-schema-warnings.json')
    noted = lambda: s if isinstance(s := rjson(marker, {}), dict) else {}
    if noted().get(name) == today:
        return False
    try:
        os.makedirs(paths.STATE, exist_ok=True)
        with open(os.open(marker + '.lock', os.O_WRONLY | os.O_CREAT, 0o600)) as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            if (seen := noted()).get(name) == today:        # another reader was first
                return False
            with open(marker, 'w') as f:
                json.dump(dict(seen, **{name: today}), f)
    except OSError:
        pass                     # state folder not writable: rather log twice than never
    logging.getLogger('avalon.settings').warning('%s is invalid, using %s: %s', name, using, describe(errs))
    return True


def main():
    sd = os.path.join(paths.get('PRIVATE'), 'settings')
    files = [(p, k) for pat, k in ENGINE_DEFAULTS.items() for p in sorted(glob.glob(os.path.join(HERE, pat)))]
    files += [(os.path.join(sd, n), k) for n, k in SCHEMAS.items() if os.path.exists(os.path.join(sd, n))]
    bad = 0
    for p, kind in files:
        data = rjson(p)
        errs = check_kind(kind, data) if data is not None else [{'path': '(root)', 'message': 'unreadable', 'hint': 'fix the JSON'}]
        print(f"{'BAD' if errs else 'ok '} {p}" + (f': {describe(errs)}' if errs else ''))
        bad += bool(errs)
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
