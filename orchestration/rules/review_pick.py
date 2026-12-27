"""The rule review_pick: which model reviews. It ignores the shipped and tuned layers of the model matrix, which are for building; only models
that the owner's layer (mine) allows for that vendor may be used, when it has entries for it. (1) Another vendor first, in the order of
review_vendors in scheduler.json. (2) Floor: the reviewer's level (model_catalogue.ROLES) is not below the builder's. (3) Of the models that
are good enough, the lowest one, not the strongest; raise_levels (0, at most 1) asks for one level more. (4) All of them vetoed, without quota,
or not allowed by the owner: skip the vendor, say why, take the next. (5) Core: the floor and cross_vendor_first cannot be changed. Why: a
reviewer weaker than the author finds less (arXiv 2407.04622), and models prefer their own output (2404.13076), so another vendor matters more
than the strongest model."""
from rules import layers

RULE_ID = 'review_pick'


def params(cfg=None, *, loaded=None):
    """raise_levels of review_pick (0 to the core limit), and the layer that set it last. Not readable: 0, core."""
    try:
        loaded = layers.load(cfg) if loaded is None else loaded
        spec = next((s for s in loaded['specs'] if s['id'] == RULE_ID), {})
    except Exception:
        spec = {}
    try:
        n = int((spec.get('params') or {}).get('raise_levels') or 0)
    except (TypeError, ValueError, OverflowError):
        n = 0
    return {'raise_levels': max(0, min(n, layers.REVIEW_PICK_CORE['raise_levels_max'])),
            'source': (spec.get('sources') or {}).get('raise_levels', 'core')}


def vetoed(vendor):
    """Models of this vendor that policy vetoes (model_roster.vetoed); none when it cannot be read."""
    try:
        import model_catalogue
        return set(model_catalogue._lst(model_catalogue._rules(None, None, {})[0], vendor))
    except Exception:
        return set()


def level_name(i):
    import model_catalogue
    return model_catalogue.ROLES[i] if i is not None and 0 <= i < len(model_catalogue.ROLES) else 'unknown'


def has_quota(vendor, model, cfg, roster):
    """Only the quota window of the model itself: the caller has checked the vendor."""
    import decide
    entry = next((a for a in decide._d(roster).get('agents') or [] if isinstance(a, dict) and a.get('agent') == vendor), None)
    window = decide.model_window(entry, model)
    return not window or decide.gate(vendor, window.get('name'), 'simple', cfg=cfg, roster=roster)['ok']


def _mine_grades():
    """Grades in the owner's layer; {} = no limits, also when there is no file or it cannot be read."""
    try:
        import model_matrix
        data = model_matrix._read(model_matrix._state_path('mine'), optional=True)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _roles(vendor):
    try:
        import model_catalogue
        roles = ((model_catalogue.resolve().get('vendors') or {}).get(vendor) or {}).get('roles') or {}
        return roles if isinstance(roles, dict) else {}
    except Exception:
        return {}


def _cell_models(entry, roles):
    """The models of one entry in the owner's matrix. A role follows the catalogue, a model id stays as it is, an empty entry gives none."""
    try:
        import model_matrix
        value, _effort = model_matrix._choice(entry)
    except Exception:
        return []
    if isinstance(value, dict):
        model = value.get('model')
        return [model] if isinstance(model, str) and model else []
    if isinstance(value, str):
        got = roles.get(value)
        return [got if isinstance(got, str) and got else value]
    return []


def owner_allowed(vendor):
    """Models the owner allows for this vendor: the set over all grades, which may be empty. None = no entry for this vendor, no limit."""
    grades = _mine_grades()
    if not grades:
        return None
    seen, allowed = False, set()
    roles = _roles(vendor)
    for vendors in grades.values():
        if not isinstance(vendors, dict) or vendor not in vendors:
            continue
        seen = True
        allowed.update(_cell_models(vendors[vendor], roles))
    return allowed if seen else None


def _same_model(a, b):
    a, b = str(a).lower(), str(b).lower()
    return bool(a) and bool(b) and (a == b or a in b or b in a)


def _vendor_for(ranked):
    """The vendor of these candidates: the one whose catalogue roles fit most of them, or None."""
    try:
        import model_catalogue
        vendors = model_catalogue.resolve().get('vendors') or {}
    except Exception:
        return None
    want = [m for _, m in ranked if m]
    best, n = None, 0
    for vendor, info in vendors.items():
        if not isinstance(info, dict):
            continue
        have = [x for x in (info.get('roles') or {}).values() if isinstance(x, str)]
        hit = sum(1 for m in want if any(_same_model(m, h) for h in have))
        if hit > n:
            best, n = vendor, hit
    return best


def _pin_phrase(allowed, floor):
    names = ', '.join(sorted(str(m) for m in allowed)) if allowed else 'none'
    return f'pinned to {names} below floor {level_name(floor)}'


def _owner_candidates(ranked, floor):
    """Keep the candidates the owner allows. (rest, a note) when all of them are below the floor, else (rest, None)."""
    vendor = _vendor_for(ranked)
    allowed = owner_allowed(vendor) if vendor else None
    if allowed is None:
        return ranked, None
    kept = [(i, m) for i, m in ranked if any(_same_model(m, a) for a in allowed)]
    if any(i <= floor for i, _ in kept):
        return kept, None
    return kept, _pin_phrase(allowed, floor)


def choose(ranked, floor, veto, raise_levels, has_quota):
    """ranked = [(rank, model)], small rank = strong, vetoed ones included; floor = rank of the builder (None = unknown: only the strongest is
    enough). Returns (model, None) or (None, reason code). Tries floor - raise_levels first, then the floor. The floor is set before the
    owner's layer is applied: a weaker model that the owner chose must not count as the strongest of its vendor. If the owner allows only
    models below the floor, the code is 'vetoed' and veto gets the note: only for that code does the caller show it."""
    floor = min((i for i, _ in ranked), default=0) if floor is None else floor
    ranked, pin = _owner_candidates(ranked, floor)
    ok = [(i, m) for i, m in ranked if i <= floor]
    if not ok:
        if pin and isinstance(veto, set):
            veto.add(pin)
        return None, 'vetoed' if pin else 'weaker'
    allowed = [(i, m) for i, m in ok if m not in veto]
    if not allowed:
        return None, 'vetoed'
    free = [(i, m) for i, m in allowed if has_quota(m)]
    if not free:
        return None, 'no quota'
    up = [(i, m) for i, m in free if i <= floor - raise_levels]
    return max(up or free)[1], None
