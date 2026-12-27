#!/usr/bin/env python3
"""Rule-sim scenario library (step 6/7): named scenarios built from a deck (deck.py export). Pure stdlib.

build(deck, seed) -> {name: scenario}; scenario = {name, target, note, deck, quota, source}. `deck` goes to
core.simulate(deck, quota=quota); `quota` is None or (history, config) for core; `source` lists the real quest ids
the scenario was drawn from; `target` is the metric (metrics.measure key) the scenario is meant to move.

Weeks, by arrival_ts, counted back from the newest arrival in the deck:
- held_out_week: the newest 7 days. Kept out of anything used to design rules (do not tune on it).
- last_week: the 7 days before that, i.e. the most recent week of the design part. Never overlaps held_out_week.
- vendor_no_quota, p0_burst, same_file_pileup start from last_week's quests.
- Short history (the week before the newest holds fewer than a quarter of the newest week's quests, e.g. the
  scheduler has run for only ~1 week): last_week is the newest 7 days, so calibration and every derived scenario
  use the real recent cards, and held_out_week is the same cards (header short_history: True; no honest held-out
  set exists yet, so a held-out result then says nothing extra).

Synthetic cards (p0_burst, same_file_pileup) are whole copies of real last_week cards, so stage durations,
outcomes and quota use come from the deck; they carry synthetic: True and cloned_from: <real id>, get a new id,
and lose after/chain (they belong to no real chain). Same deck + same seed -> identical scenarios.
Every scenario carries quota windows (5h and week, cap 100, empty at the start) for each vendor in it, so quota
drains, holds and quota_unused_pct are measured. same_file_pileup's cards really overlap: their allowed paths hold
the hot file and they arrive within PILEUP_SPREAD_S. vendor_no_quota keeps the whole week; the blocked vendor's
cards get crew [vendor, fallback] and move to the fallback vendor, as dispatch would.
"""
import random

WEEK = 7 * 86400
P0_BURST = 8
PILEUP = 16
PILEUP_SPREAD_S = 600
NAMES = ('last_week', 'vendor_no_quota', 'p0_burst', 'same_file_pileup', 'held_out_week')
TARGETS = {'last_week': 'merged_per_day', 'vendor_no_quota': 'merged_per_day', 'p0_burst': 'lead_p50_s',
           'same_file_pileup': 'lead_p50_s', 'held_out_week': 'merged_per_day'}


def _quests(deck):
    qs = deck.get('quests', deck) if isinstance(deck, dict) else deck
    return [q for q in qs if isinstance(q, dict)]


def _arr(q):
    return q.get('arrival_ts') or q.get('started_ts')


def split(deck):
    """(design_week, held_out) quest lists: the 7 days before the newest week, and the newest week."""
    qs = sorted((q for q in _quests(deck) if _arr(q) is not None), key=lambda q: (_arr(q), str(q.get('id'))))
    if not qs:
        return [], []
    end = _arr(qs[-1])
    held = [q for q in qs if _arr(q) > end - WEEK]
    design = [q for q in qs if end - 2 * WEEK < _arr(q) <= end - WEEK]
    if len(design) * 4 < len(held):              # short history: design on the newest week (see module doc)
        return held, held
    return design, held


def short_history(deck):
    design, held = split(deck)
    return bool(held) and design is held


def _clone(q, i, tag, **over):
    c = {**q, 'id': f"syn-{tag}-{i}-{q.get('id')}", 'synthetic': True, 'cloned_from': q.get('id'),
         'after': [], 'chain': None}
    c['files'] = list(q.get('files') or [])
    c.update(over)
    return c


def _most_common(values):
    counts = {}
    for v in values:
        counts[v] = counts.get(v, 0) + 1
    return min(counts, key=lambda v: (-counts[v], str(v))) if counts else None


def _deck(deck, quests, name):
    head = dict(deck.get('header') or {}) if isinstance(deck, dict) else {}
    head.update(scenario=name, quests=len(quests), short_history=short_history(deck))
    return {'header': head, 'quests': sorted(quests, key=lambda q: (_arr(q) or 0, str(q.get('id'))))}


def _sc(deck, name, quests, source, note, quota=None):
    hist, cfg = quota or ([], {})
    cfg = {**{v: {'5h': {}, 'week': {}} for v in sorted({q.get('vendor') or 'unknown' for q in quests} | {a for q in quests
                                                                                                       for a in q.get('crew') or ()})}, **cfg}
    return {'name': name, 'target': TARGETS[name], 'note': note, 'deck': _deck(deck, quests, name),
            'quota': (hist, cfg), 'source': [q.get('id') for q in source]}


def last_week(deck, seed=0):
    base, _ = split(deck)
    return _sc(deck, 'last_week', [dict(q) for q in base], base, 'real arrivals, the 7 days before the held-out week')


def held_out_week(deck, seed=0):
    _, held = split(deck)
    return _sc(deck, 'held_out_week', [dict(q) for q in held], held, 'newest 7 days; not for designing rules')


def vendor_no_quota(deck, seed=0, vendor=None):
    base, _ = split(deck)
    v = vendor or _most_common(q.get('vendor') for q in base if q.get('vendor')) or 'claude'
    cfg = {v: {'5h': {'cap': 0, 'used': 0}, 'week': {'cap': 0, 'used': 0}}}
    alt = _most_common(q.get('vendor') for q in base if q.get('vendor') not in (None, v)) or ('codex' if v != 'codex' else 'claude')
    qs = [dict(q, crew=[v, alt]) if q.get('vendor') == v else dict(q) for q in base]
    return _sc(deck, 'vendor_no_quota', qs, base, f'{v} has 0 quota for the whole run; its cards fall back to {alt}', ([], cfg))


def p0_burst(deck, seed=0, n=P0_BURST):
    base, _ = split(deck)
    rng = random.Random(f'{seed}:p0_burst')
    pool = [q for q in base if q.get('outcome') == 'done'] or base
    at = sorted(_arr(q) for q in base)[len(base) // 2] if base else 0
    syn = [_clone(rng.choice(pool), i, 'p0', priority='P0', arrival_ts=at) for i in range(n)] if pool else []
    return _sc(deck, 'p0_burst', [dict(q) for q in base] + syn, base, f'{len(syn)} P0 cards arrive at once on top of last week')


def same_file_pileup(deck, seed=0, n=PILEUP):
    base, _ = split(deck)
    rng = random.Random(f'{seed}:same_file_pileup')
    hot = _most_common(f for q in base for f in q.get('files') or []) or 'synthetic/shared.py'
    lo, hi = (min(_arr(q) for q in base), max(_arr(q) for q in base)) if base else (0, 0)
    syn = []
    at = rng.randint(lo, hi) if base else 0
    for i in range(n if base else 0):
        src = rng.choice(base)
        files = [hot] + [f for f in src.get('files') or [] if f != hot]
        syn.append(_clone(src, i, 'file', files=files, allowed=list(files), arrival_ts=at + rng.randint(0, PILEUP_SPREAD_S)))
    return _sc(deck, 'same_file_pileup', [dict(q) for q in base] + syn, base, f'{len(syn)} more cards all touch {hot}')


def build(deck, seed=0, names=NAMES):
    fns = {'last_week': last_week, 'vendor_no_quota': vendor_no_quota, 'p0_burst': p0_burst,
           'same_file_pileup': same_file_pileup, 'held_out_week': held_out_week}
    return {n: fns[n](deck, seed) for n in names}
