#!/usr/bin/env python3
"""Read and edit the three-layer model matrix without invoking any models."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import sys
import tempfile

import config_store
import model_catalogue
import model_roster
import paths

SHIPPED = Path(__file__).with_name('model-matrix.json')
STATE = Path(paths.STATE)
_HOME_STATE = STATE
GOALS = ('quality', 'balanced', 'saver')     # goals of Auto: quality first, balanced (default), save quota


def _choice(entry, raw=False):
    if entry is None:
        return None, None
    if not isinstance(entry, dict):
        raise ValueError('A matrix entry must be an object or null')
    if 'meanwhile' in entry:
        _choice(entry['meanwhile'])
    effort = entry.get('effort')
    if effort is not None and not isinstance(effort, str):
        raise ValueError('An effort must be a string or null')
    role, model = entry.get('role'), entry.get('model')
    if 'model' not in entry and role in model_catalogue.ROLES:
        return role, effort
    if 'role' not in entry and isinstance(model, str) and model:
        return {'model': model if raw else _offered(model)}, effort
    raise ValueError('A matrix entry must specify one valid role or model')


def stand_in(vendor, model, catalogue=None):
    """None while the vendor offers the model. When it is gone: (the role it had, the model that has this role now, or None)."""
    if not model_roster.is_gone(vendor, model):
        return None
    ms, base = model_roster.load()['agents'][vendor]['models'], lambda n: model_catalogue.split_effort(n)[0]
    role = next((e['role'] for n, e in ms.items() if e.get('role') and base(n) == base(model)), 'strong')
    roles = ((catalogue or model_catalogue.resolve())['vendors'].get(vendor) or {}).get('roles') or {}
    names = [roles[r] for r in model_catalogue.ROLES if roles.get(r)] or model_catalogue.role_tiers().get(vendor)
    if not names:                               # no catalogue, and nothing left in policy: the vendor's own list, each model with its top effort
        effort = lambda n: model_catalogue.EFFORT_SUFFIX.index(model_catalogue.split_effort(n)[1] or model_catalogue.EFFORT_SUFFIX[0])
        names = list({base(n): n for n in sorted(_own_names(vendor)[0], key=effort)}.values())
    return role, _at(names, role)


def usable(vendor, model):
    """(vendor, model), with the stand-in for a model that is gone; None = the default of the tool, named only when that one is gone.
    Cannot tell (a file that is broken or not readable) = keep the name, as _matrix_crew does: a gate must not stop for it."""
    try:
        got = stand_in(vendor, model or model_roster.tool_default(vendor))
    except Exception:
        got = None
    return vendor, got[1] if got else model


def _offered(model):
    """The model, or the one that stands in for it when it is gone, for callers that name no vendor (rules/review_pick.py)."""
    base = lambda n: model_catalogue.split_effort(n)[0]
    new = [stand_in(v, model) for v, x in ((model_roster.load() or {}).get('agents') or {}).items() if base(model) in map(base, x['models'])]
    return new[0][1] or model if new and all(new) else model


def _read(path, optional=False, notes=None):
    try:
        with path.open(encoding='utf-8') as f:
            data = json.load(f)
        grades = data.get('grades') if isinstance(data, dict) else None
        if not isinstance(grades, dict):
            raise ValueError('Expected a grades object')
        for vendors in grades.values():
            if not isinstance(vendors, dict):
                raise ValueError('Expected an object for each grade')
            for entry in vendors.values():
                _choice(entry)
        return grades
    except (OSError, ValueError, RecursionError) as e:
        if optional:
            if notes is not None and not isinstance(e, FileNotFoundError):     # the file exists, but is broken: say so
                notes.append(f'{path.name} unreadable ({type(e).__name__}), layer ignored')
            return {}
        raise


def _old_path(layer):
    return STATE / f'model-matrix.{layer}.json'


def _state_path(layer):
    """File of the layer mine, tuned or auto, in the settings repository; the old one from the state folder is brought there at the first use.
    With another state folder (tests) the file there is used. The test site replaces this function."""
    old = _old_path(layer)
    if STATE != _HOME_STATE:
        return old
    config_store.migrate(old.name, str(old))
    return Path(config_store.path(old.name))


def _save(path, data, who, why):
    """Files in the settings repository are written and committed by config_store (only a change); others are replaced in one step."""
    if str(path.parent) == config_store.settings_dir():
        config_store.write(path.name, data, who, why)
    else:
        _write(path, None, data)


def _label(entry):
    if entry is None:
        return 'none'
    value = entry.get('role') or f"model:{entry.get('model')}"
    return f"{value}/{entry['effort']}" if entry.get('effort') else value


def _has_model(entry, roles):
    return not entry or 'role' not in entry or bool(roles.get(entry['role']))


def matrix(notes=None, chosen=False, used=False):
    """Return grade → vendor → cell, with the winning layer and current model.
    notes (a list) collects why a layer or the catalogue was ignored. A role of mine or tuned that has no model yet changes nothing: what
    counted before it does (`meanwhile` of the cell, see set_cell, else, while there is no catalogue, the layer below). chosen: show that role all
    the same, with the reason. used: the layer below counts also when the catalogue was read and has no such role."""
    shipped = _read(SHIPPED)
    layers = {layer: _read(_state_path(layer), optional=True, notes=notes) for layer in ('tuned', 'mine')}
    if layers['tuned'] and _tuned_by_auto() and not auto_settings()['auto']:
        layers['tuned'] = {}                # Auto is off: what it wrote no longer counts
    catalogue = model_catalogue.resolve()
    if notes is not None and catalogue.get('note'):
        notes.append(f'model catalogue unreadable ({catalogue["note"]})')
    result = {}
    for grade, vendors in shipped.items():
        result[grade] = {}
        for vendor, entry in vendors.items():
            layer = 'shipped'
            for name, overrides in layers.items():
                if vendor not in overrides.get(grade, {}):
                    continue
                over, roles = overrides[grade][vendor], (catalogue['vendors'].get(vendor) or {}).get('roles') or {}
                if not chosen and not _has_model(over, roles) and 'meanwhile' in over:
                    over = over['meanwhile']
                if chosen or _has_model(over, roles) or not (used or catalogue.get('note')):
                    entry, layer = over, name
            value, effort = _choice(entry, raw=True)
            cell_data = dict(value=value, effort=effort, layer=layer, resolved_model=None)
            if isinstance(value, dict):
                cell_data['resolved_model'] = value['model']
                if got := stand_in(vendor, value['model'], catalogue):
                    cell_data.update(resolved_model=_listed(vendor, got[1], effort), reason=f'{vendor} no longer offers {value["model"]}; role {got[0]} is used instead: {got[1] or "no model"}')
            elif value is not None:
                info = catalogue['vendors'].get(vendor, {})
                cell_data['resolved_model'] = _listed(vendor, info.get('roles', {}).get(value), effort)
                if cell_data['resolved_model'] is None:
                    cell_data['reason'] = catalogue.get('note') or f'{vendor} has no model for role {value}'
            result[grade][vendor] = cell_data
    return _fill_connected(result, catalogue)


# -- One vendor is enough: if the default one is not connected, a connected one takes its place (docs/setup.md) --
def _dispatch_roster():
    return json.loads(Path(paths.STATE, 'roster.json').read_text(encoding='utf-8'))


def connections(roster=None):
    """Vendors that can edit files, from roster.json -> (usable {vendor: row}, ready first, shared sign-ins last; missing {vendor: reason}).
    Missing = not installed or not signed in. Without quota or paused: usable, wait for it. Not verified: in neither. Unreadable: both empty."""
    try:
        data = _dispatch_roster() if roster is None else roster
        rows = [a for a in data['agents'] if isinstance(a, dict) and 'work' in (a.get('modes') or [])]
        gone = {a['agent']: 'not installed' if a.get('installed') is False else 'not signed in'
                for a in rows if a.get('installed') is False or a.get('logged_in') is False}
        usable = [a for a in rows if a['agent'] not in gone and (a.get('ready') or a.get('verify') in (None, 'ready'))]
        if gone:
            shared = _shared_login()
            usable.sort(key=lambda a: (not a.get('ready'), a['agent'] in shared))
        return {a['agent']: a for a in usable}, gone
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}, {}


def _shared_login():
    """Vendors that use the sign-in of an earlier one (agclaude that of gemini)."""
    data = json.loads(Path(__file__).parent.parent.joinpath('skills', 'dispatch', 'providers.json').read_text(encoding='utf-8'))
    logins = [(v, p['login']) for v, p in data.items() if isinstance(p, dict) and p.get('login')]
    return {v for i, (v, login) in enumerate(logins) if login in [x for _, x in logins[:i]]}


def connect_first(roster=None):
    """No usable vendor: the text that says which one to connect. None when there is one, or the roster cannot be read."""
    if roster is None:
        try:
            roster = _dispatch_roster()
        except (OSError, ValueError):
            return None
    if not isinstance(roster, dict):
        return None
    usable, gone = connections(roster)
    if usable or not gone:
        return None
    shared = _shared_login()
    tools = [f"{a.get('label') or a['agent']}: {gone.get(a['agent'], 'waiting for its readiness check')}" for a in roster['agents']
             if isinstance(a, dict) and 'work' in (a.get('modes') or []) and a['agent'] not in shared]
    return f"quota gate: no AI tool is connected; install and sign in to one of them ({'; '.join(tools)})"


LIGHT = {'fast', 'mini', 'lite'}


def _light(roles, unranked):
    """Light versions of the strongest model among those without a rank (no price): its name plus fast, mini or lite (x-4.7 -> x-4.7-build-fast).
    Only these: how strong the others are is unknown. With the common start of the name, a review knows which one is stronger."""
    return [m for m in unranked if m.startswith(f'{roles[0]}-') and LIGHT & set(m[len(roles[0]):].split('-'))]


def _listed(vendor, model, effort=None):
    """The name of a role as the vendor lists it. A list with only x-high and x-low has no x: the one with this effort, else the strongest."""
    own = _own_names(vendor)[0] if model else []
    tails = {e: n for n in own for b, e in [model_catalogue.split_effort(n)] if e and b == model}
    if model in own or not tails:
        return model
    return tails.get(effort) or tails[max(tails, key=model_catalogue.EFFORT_SUFFIX.index)]


def _strength(vendor, row, catalogue):
    """Models of a vendor, strongest first: by role (one alone is followed by its light version), else those of policy it still lists, else its
    list."""
    info = catalogue['vendors'].get(vendor) or {}
    roles = info.get('roles') or {}
    if ranked := [roles[r] for r in model_catalogue.ROLES if roles.get(r)]:
        return [_listed(vendor, m) for m in (ranked if len(ranked) > 1 else ranked + _light(ranked, info.get('unranked') or []))]
    veto = model_catalogue._lst(model_roster.cfg()['vetoed'], vendor)
    ids = [m['id'] for m in row.get('models') or [] if isinstance(m, dict) and m.get('id') and m['id'] not in veto and not model_roster.is_gone(vendor, m['id'])]
    own = [i for i in ids if i.startswith(f'{vendor}-')] or ids      # agy lists models of other vendors too
    seeds = model_catalogue.role_tiers().get(vendor) or []
    return [m for m in seeds if m in ids] or own or seeds


def _at(names, role):
    return names[min(model_catalogue.ROLES.index(role), len(names) - 1)] if names else None


def _fill_connected(cells, catalogue):
    """A grade has vendors that are not connected, and none ready: give its empty shipped cells the same role. Cells of the owner or Auto stay."""
    usable, gone = connections()
    for row in cells.values() if gone else ():
        on = [v for v, c in row.items() if c['value'] is not None]
        if not any(v in gone for v in on) or any((usable.get(v) or {}).get('ready') for v in on):
            continue
        role = next((row[v]['value'] for v in on if isinstance(row[v]['value'], str)), 'strong')
        for v, info in usable.items():
            if v in row and row[v]['value'] is None and row[v]['layer'] == 'shipped':
                row[v].update(value=role, resolved_model=_at(_strength(v, info, catalogue), role))
    return cells


def ready_defaults(cfg):
    """crew_default in scheduler.json names a vendor that is not connected: take a connected one with the model of its matrix cell, and add the
    order of its models to the ladder (needed by reviews of the same vendor). Vendors of the ladder first; others can be used too and are added
    at its end. Default connected, nothing usable, or an error: unchanged, because settings must always load."""
    try:
        usable, gone = connections()
        crew, ladder = cfg.get('crew_default') or {}, cfg.get('ladder') or {}
        if not usable or not any(c[0] in gone for c in crew.values()):
            return cfg
        cells, catalogue, vendors = matrix(used=True), model_catalogue.resolve(), list(ladder.get('vendors') or ['claude', 'codex'])
        names = {v: _strength(v, info, catalogue) for v, info in usable.items()}
        shared, crew = _shared_login(), dict(crew)
        order = sorted(usable, key=lambda v: (not usable[v].get('ready'), v not in vendors, v in shared, vendors.index(v) if v in vendors else 0))
        for grade, (vendor, _) in list(crew.items()):
            row = cells.get(grade) or {}
            pick = next((v for v in order if (row.get(v) or {}).get('value') is not None), None)
            if vendor in gone and pick:
                value = row[pick]['value']
                crew[grade] = [pick, row[pick]['resolved_model'] if isinstance(value, dict) else _at(names[pick], value)]
        vendors += [v for v in dict.fromkeys(c[0] for c in crew.values()) if v in usable and v not in vendors]
        models = {**{v: n[::-1] for v, n in names.items() if n}, **(ladder.get('models') or {})}
        return dict(cfg, crew_default=crew, _configured_crew_default=cfg['crew_default'], ladder=dict(ladder, models=models, vendors=vendors))
    except Exception as e:
        print(f'default workers not adapted to the connected tools: {type(e).__name__}: {e}', file=sys.stderr)
        return cfg


def _check_cell(grades, grade, vendor):
    if not isinstance(grade, str) or grade not in grades:
        raise ValueError(f'Unknown grade {grade!r}')
    if not isinstance(vendor, str) or vendor not in grades[grade]:
        raise ValueError(f'Unknown vendor {vendor!r} for grade {grade!r}')


def cell(grade, vendor):
    """The cell as it was chosen, also when its role has no model yet."""
    cells = matrix(chosen=True)
    _check_cell(cells, grade, vendor)
    return cells[grade][vendor]


def _tuned_by_auto():
    try:
        data = json.loads(_state_path('tuned').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get('source') == 'auto'


def auto_settings(path=None):
    """{'auto': bool, 'goal': goal}. Missing or broken file = off, balanced."""
    try:
        data = json.loads(Path(path or _state_path('auto')).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    data = data if isinstance(data, dict) else {}
    return {'auto': data.get('auto') is True, 'goal': data.get('goal') if data.get('goal') in GOALS else 'balanced'}


@contextmanager
def _locked(path, layer):
    lock = _old_path(layer) if str(path.parent) == config_store.settings_dir() else path   # no .lock in the settings repository
    lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(lock.with_suffix('.lock'), os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield path


def set_auto(auto=None, goal=None, path=None, who='owner'):
    """Set the switch and / or the goal of Auto. A bad value raises ValueError, and nothing is written. Returns the new settings."""
    if auto is not None and not isinstance(auto, bool):
        raise ValueError('auto must be true or false')
    if goal is not None and goal not in GOALS:
        raise ValueError(f'goal must be one of {", ".join(GOALS)}')
    with _locked(Path(path or _state_path('auto')), 'auto') as p:
        cur = auto_settings(p)
        cur.update({k: v for k, v in (('auto', auto), ('goal', goal)) if v is not None})
        _save(p, cur, who, f"set auto {'on' if cur['auto'] else 'off'}, goal {cur['goal']}")
        return cur


def write_tuned(grades, goal):
    """Auto writes the whole tuned layer (source=auto). Only tune.py calls this, while Auto is on."""
    for vendors in grades.values():
        for entry in vendors.values():
            _choice(entry)
    with _locked(_state_path('tuned'), 'tuned') as p:
        before = _read(p, optional=True)
        changed = [f'{g}/{v}={_label(e)}' for g, vendors in grades.items() for v, e in vendors.items()
                   if before.get(g, {}).get(v, 0) != e]
        changed += [f'{g}/{v} cleared' for g, vendors in before.items() for v in vendors if v not in grades.get(g, {})]
        why = f"auto tune ({goal}): {', '.join(changed) or 'no cell changed'}"
        _save(p, {'source': 'auto', 'goal': goal, 'grades': grades}, 'ai: tune', why)


@contextmanager
def _edit_mine():
    with _locked(_state_path('mine'), 'mine') as path:
        yield path, _read(path, optional=True)


def _write(path, grades, data=None):
    # mkstemp creates a private file on the same filesystem as the destination.
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            os.fchmod(f.fileno(), 0o600)
            json.dump({'grades': grades} if data is None else data, f, ensure_ascii=False, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _alias_prefix(vendor):
    return ((model_catalogue.config()[0] or {}).get('vendors', {}).get(vendor) or {}).get('alias_prefix')


def family_version(vendor, model):
    """'claude-opus-5-6' → ('opus', '5.6'), ignoring a release date or [variant] tail; None when it names no version."""
    prefix = _alias_prefix(vendor)
    m = prefix and re.fullmatch(re.escape(prefix) + r'([a-z]+)((?:-\d{1,3})+)(?:-\d{8})?(?:\[[^\]]*\])?', model or '')
    return (m[1], m[2][1:].replace('-', '.')) if m else None


def aliases(vendor, info):
    """Names on the vendor's own list that carry no version (opus): the CLI decides what they run."""
    names = [*(info.get('roles') or {}).values(), *(info.get('unranked') or [])]
    return [n for n in dict.fromkeys(names) if not any(ch.isdigit() for ch in n)] if _alias_prefix(vendor) else []


def _own_names(vendor):
    """(names on the vendor's own list, exactly as listed; names it must not use)."""
    roster = ((model_roster.load() or {}).get('agents', {}).get(vendor) or {}).get('models', {})
    rules = model_roster.cfg()
    gone = {n for n, e in roster.items() if (e or {}).get('status') == 'retired' or model_catalogue.never_listed(e or {})}
    gone = (gone - set(model_roster._lst(rules['pinned'], vendor))) | set(model_roster._lst(rules['vetoed'], vendor))
    # the roster leaves out an exact name that its alias covers (claude-opus-5-6 next to opus); the tool reports it, so it can be chosen
    exact = [n for n in model_roster.discover_claude('') if model_roster.parse_name(n)[1]] if vendor == 'claude' and roster else []
    names = [*roster, *exact, *model_roster._lst(rules['pinned'], vendor)]
    gone |= {n for n in names if model_roster.is_gone(vendor, n)}      # refused by the vendor: a pin does not bring it back
    return [n for n in dict.fromkeys(names) if n not in gone], gone


def versions(vendor, info, per_family=2):
    """Exact names that can be pinned, newest first: [{'id', 'alias', 'version', 'effort'}], the latest two versions per family.
    An alias on the vendor's list opens its family in the catalogue; a vendor listing exact names offers only those, as listed:
    claude-opus-5-5-high keeps its tail ('effort'), because the bare claude-opus-5-5 is not on that list."""
    prefix = _alias_prefix(vendor)
    own, gone = _own_names(vendor)
    if not prefix:                  # no families to follow: only the names that exist with an effort tail alone (gemini-4-carbon-high)
        tailed = [(n, *model_catalogue.split_effort(n)) for n in own]
        return [{'id': n, 'alias': base.split('-', 1)[0], 'version': base.split('-', 1)[1], 'effort': effort}
                for n, base, effort in tailed if effort and '-' in base and base not in own]
    details = info.get('models') or {}
    pool = [(name, (details.get(model_catalogue.split_effort(name)[0]) or {}).get('release_date')) for name in own]
    if named := aliases(vendor, info):
        provider = model_catalogue.config()[0]['vendors'][vendor].get('provider')
        data, _ = model_catalogue._read(model_catalogue.CATALOGUE)
        providers = data.get('providers') if isinstance(data, dict) else None
        listed = (providers.get(provider) if isinstance(providers, dict) else None) or {}
        pool = [(m.get('id'), m.get('release_date')) for m in listed.values() if m.get('family') in {prefix + n for n in named}] + pool
    found = {}
    for name, date in sorted(pool, key=lambda x: len(x[0] or '')):          # the undated id wins over its dated copy
        base, effort = model_catalogue.split_effort(name)
        if name not in gone and (key := family_version(vendor, base)):
            found.setdefault((*key, effort), (date or '', name))

    def order(item):
        (alias, version, effort), (date, _) = item
        strength = model_catalogue.EFFORT_SUFFIX.index(effort) if effort else -1
        return date, [int(n) for n in version.split('.')], alias, strength
    out, kept = [], {}
    for (alias, version, effort), (_, name) in sorted(found.items(), key=order, reverse=True):
        seen = kept.setdefault(alias, [])
        if version not in seen and len(seen) < per_family:
            seen.append(version)
        if version in seen:
            out.append({'id': name, 'alias': alias, 'version': version, 'effort': effort})
    return out


def _known_model(vendor, model, info):
    """The name exactly as chosen: an alias stays an alias, so nothing is pinned that the caller did not name."""
    if not isinstance(model, str) or not model:
        raise ValueError(f'Invalid model ID {model!r} for {vendor}')
    details = info.get('models', {})
    own, _ = _own_names(vendor)
    if model not in own and any(model_catalogue.split_effort(n)[0] == model for n in own):
        raise ValueError(f'Unknown model {model!r} for {vendor}: its list only has this version with an effort tail')
    if model in details or any(entry.get('id') == model for entry in details.values()):
        return model
    if model in info.get('roles', {}).values() or model in info.get('unranked', []):
        return model
    if any(v['id'] == model for v in versions(vendor, info)):
        return model
    # The catalogue can collapse distinct roster IDs when it splits off effort.
    if model not in own:
        raise ValueError(f'Unknown model {model!r} for {vendor}' + ('' if own else ': there is no list of its models yet; run `avalon setup` once'))
    return model


def set_cell(grade, vendor, value, effort=None, who='owner'):
    _check_cell(_read(SHIPPED), grade, vendor)
    info = model_catalogue.resolve()['vendors'].get(vendor, {})
    if value is None:
        if effort is not None:
            raise ValueError('A disabled cell cannot have an effort')
        entry = None
    elif isinstance(value, dict) and value.keys() == {'model'}:
        entry = {'model': _known_model(vendor, value['model'], info), 'effort': effort}
    elif isinstance(value, str) and value in model_catalogue.ROLES:
        entry = {'role': value, 'effort': effort}
    else:
        raise ValueError(f'Invalid model choice {value!r}; use a role ({", ".join(model_catalogue.ROLES)}), a model, or null')
    # without the public list the efforts of a vendor are not known: take those in its own names, else any usual one
    tails = {e for n in _own_names(vendor)[0] if (e := model_catalogue.split_effort(n)[1])} if not info else ()
    if effort is not None and effort not in (info.get('efforts', []) if info else tails or model_catalogue.EFFORT_SUFFIX):
        raise ValueError(f'Unsupported effort {effort!r} for {vendor}')
    roles = info.get('roles') or {}
    with _edit_mine() as (path, grades):
        row = grades.setdefault(grade, {})
        if vendor in row and not _has_model(entry, roles):          # not usable yet: keep what counts until it is
            old = row[vendor]
            if _has_model(old, roles):
                entry['meanwhile'] = old and {k: v for k, v in old.items() if k != 'meanwhile'}
            elif 'meanwhile' in old:
                entry['meanwhile'] = old['meanwhile']
        row[vendor] = entry
        _save(path, {'grades': grades}, who, f'set {grade}/{vendor} to {_label(entry)}')


def clear_cell(grade, vendor, who='owner'):
    _check_cell(_read(SHIPPED), grade, vendor)
    with _edit_mine() as (path, grades):
        vendors = grades.get(grade, {})
        if vendor in vendors:
            old = vendors.pop(vendor)
            if not vendors:
                del grades[grade]
            _save(path, {'grades': grades}, who, f'clear {grade}/{vendor} (was {_label(old)})')


def reset_mine(who='owner'):
    with _edit_mine() as (path, grades):
        count = sum(len(vendors) for vendors in grades.values())
        cells = ', '.join(f'{g}/{v}' for g, vendors in grades.items() for v in vendors)
        _save(path, {'grades': {}}, who, f'reset mine, cleared {count} cell(s){": " + cells if cells else ""}')
        return count


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('show').add_argument('--json', action='store_true')
    set_parser = commands.add_parser('set')
    clear_parser = commands.add_parser('clear')
    for command in (set_parser, clear_parser):
        command.add_argument('grade')
        command.add_argument('vendor')
    set_parser.add_argument('choice', metavar='role|model:ID|none')
    set_parser.add_argument('--effort')
    commands.add_parser('reset')
    args = parser.parse_args(argv)
    who = f"{os.environ.get('AVALON_ACTOR') or os.environ.get('USER') or 'owner'} via cli"

    try:
        if args.command == 'show':
            cells = matrix(chosen=True)
            if args.json:
                print(json.dumps(cells, ensure_ascii=False, indent=2))
            else:
                _show(cells)
        elif args.command == 'set':
            value = args.choice
            if value == 'none':
                value = None
            elif value.startswith('model:'):
                value = {'model': value.removeprefix('model:')}
            set_cell(args.grade, args.vendor, value, args.effort, who=who)
            if (c := cell(args.grade, args.vendor))['value'] is not None and not c['resolved_model']:
                hint = '' if os.path.exists(model_catalogue.CATALOGUE) else ' (run `avalon setup` once to fetch the list of models)'
                print(f'saved, but not used yet: {c.get("reason") or "no model"}{hint}')
        elif args.command == 'clear':
            clear_cell(args.grade, args.vendor, who=who)
        else:
            print(f"Cleared {reset_mine(who=who)} cell(s)")
    except (OSError, ValueError) as e:
        parser.error(str(e))


def _show(cells):
    reasons = {}
    for grade, vendors in cells.items():
        entries = []
        for vendor, data in vendors.items():
            value = data['value']
            if value is None and data['layer'] == 'shipped':
                continue
            label = value['model'] if isinstance(value, dict) else value or 'none'
            if data['resolved_model'] not in (None, label):
                label += f' → {data["resolved_model"]}'
            details = [data['layer']]
            if data['effort'] is not None:
                details.append(data['effort'])
            if 'reason' in data:
                reason = data['reason']
                details.append(str(reasons.setdefault(reason, len(reasons) + 1)))
            entries.append(f'{vendor}={label} ({", ".join(details)})')
        print(f'{grade}: {" · ".join(entries) or "none"}')
    for reason, number in reasons.items():
        print(f'[{number}] {reason}')


if __name__ == '__main__':
    main()
