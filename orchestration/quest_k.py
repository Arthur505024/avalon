#!/usr/bin/env python3
"""Learns k: how many % of a quota window one API-equivalent dollar uses, per vendor and window.

k is only for "about x%" on a card; the start gate (decide.gate) does not use it.
A sample is the ledger event of a finished card (quest_ledger.py):
  ratio = quota_delta_pct[vendor][window] / equiv_usd_by_provider[vendor].
Rules (section "k" of scheduler.json; the program changes only its state file):
- clean samples only: ledger.dirty is false, no crossed-reset for that vendor and window.
- the quota must have changed by min_delta_pct (5) or more, and dollars must be above 0.
- without a k: collect boot_samples (3) and take their median; before that None, no guess.
- with a k: a ratio above k*(1+tol) counts +1, one below k*(1-tol) counts -1, and one between them clears the row.
  After streak (3) in one direction: the new k is the median of those ratios, within clamp_lo (0.3) to clamp_hi (3) times the old one.
- every change is logged in the state file: time, vendor, window, old and new value, reason, ids of the cards.
State: quest-k.json in the state folder (600). A card counts once per window (seen), so a second run changes nothing.

Command line: quest_k.py run (read, learn, print the changes) | show
"""
import json, os, statistics, sys, tempfile, time
from datetime import datetime, timedelta, timezone

import paths

HERE = os.path.dirname(os.path.realpath(__file__))
SEED = {'min_delta_pct': 5.0, 'boot_samples': 3, 'streak': 3, 'tolerance': 0.10,
        'clamp_lo': 0.3, 'clamp_hi': 3.0, 'seed': {}}
TZ = timezone(timedelta(hours=8))
SEEN_CAP, LOG_CAP, RATIO_CAP = 100000, 200, 20   # seen must hold more than all ledger events, or old samples would count again and k would swing


def _state_dir(state_dir=None):
    return state_dir or paths.STATE


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _read_json(path):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def cfg(raw=None):
    """The section k of scheduler.json over the defaults; values of the wrong type or range are ignored."""
    if raw is None:
        raw = _read_json(f'{HERE}/scheduler.json')
    g = raw.get('k') if isinstance(raw, dict) and isinstance(raw.get('k'), dict) else {}
    out = dict(SEED)
    for key in ('min_delta_pct', 'tolerance', 'clamp_lo', 'clamp_hi'):
        v = _num(g.get(key))
        if v is not None and v > 0:
            out[key] = v
    for key in ('boot_samples', 'streak'):
        v = _num(g.get(key))
        if v is not None and v >= 1:
            out[key] = int(v)
    if isinstance(g.get('seed'), dict):
        out['seed'] = g['seed']
    return out


def load_state(state_dir=None):
    st = _read_json(os.path.join(_state_dir(state_dir), 'quest-k.json'))
    if not isinstance(st, dict):
        st = {}
    st.setdefault('v', 1)
    for key, typ in (('k', dict), ('seen', list), ('log', list)):
        if not isinstance(st.get(key), typ):
            st[key] = typ()
    return st


def _save_state(st, state_dir=None):
    sd = _state_dir(state_dir)
    os.makedirs(sd, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=sd, prefix='.quest-k-')
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, os.path.join(sd, 'quest-k.json'))


def current_k(provider, window, st=None, c=None, state_dir=None):
    """Present k (% per dollar): the learnt one, else the start value, else None."""
    st = st if st is not None else load_state(state_dir)
    c = c or cfg()
    v = _num(((st['k'].get(provider) or {}).get(window) or {}).get('value'))
    if v is None:
        v = _num(((c['seed'].get(provider) or {}) if isinstance(c['seed'].get(provider), dict) else {}).get(window))
    return v if v and v > 0 else None


def approx_pct(usd, provider, window='5h', state_dir=None):
    """"about x%" for a card: usd * k. None without dollars or k, no guess."""
    u = _num(usd)
    if u is None or u < 0:
        return None
    k = current_k(provider, window, state_dir=state_dir)
    return None if k is None else round(u * k, 1)


def samples(ledger, c):
    """A ledger -> [(vendor, window, ratio)], without dirty ones, zero dollars, or a quota change below the limit."""
    if not isinstance(ledger, dict) or ledger.get('dirty') is not False:
        return []
    reasons = [r for r in ledger.get('dirty_reasons') or [] if isinstance(r, str)]
    usd = ledger.get('equiv_usd_by_provider') if isinstance(ledger.get('equiv_usd_by_provider'), dict) else {}
    delta = ledger.get('quota_delta_pct') if isinstance(ledger.get('quota_delta_pct'), dict) else {}
    out = []
    for prov, wins in sorted(delta.items()):
        u = _num(usd.get(prov))
        if not u or u <= 0 or not isinstance(wins, dict):
            continue
        for win, d in sorted(wins.items()):
            d = _num(d)
            if d is None or d < c['min_delta_pct'] or any(r.endswith(f':{prov}/{win}') and r.startswith('crossed-reset') for r in reasons):
                continue
            out.append((prov, win, d / u))
    return out


def _stamp(now):
    return datetime.fromtimestamp(now or time.time(), TZ).isoformat(timespec='seconds')


def _log(st, now, prov, win, before, after, why, qids):
    st['log'].append({'ts': _stamp(now), 'provider': prov, 'window': win, 'before': before,
                      'after': round(after, 4), 'reason': why, 'cards': qids})
    del st['log'][:-LOG_CAP]


def apply_sample(st, c, qid, prov, win, ratio, now=None):
    """Feed one sample into st (changed in place). Returns the log entry of a change, or None."""
    cell = st['k'].setdefault(prov, {}).setdefault(win, {})
    cur = current_k(prov, win, st, c)
    ratios, cards = cell.setdefault('ratios', []), cell.setdefault('cards', [])
    if cur is None:                                         # no k yet: collect samples
        ratios.append(round(ratio, 4)); cards.append(qid)
        if len(ratios) < c['boot_samples']:
            return None
        new, used = statistics.median(ratios), list(cards)
        cell.update(value=round(new, 4), dir=0, n=0, ratios=[], cards=[])
        _log(st, now, prov, win, None, new, f'initial value: median of {len(used)} clean samples {ratios_fmt(used, ratios)}', used)
        return st['log'][-1]
    lo, hi = cur * (1 - c['tolerance']), cur * (1 + c['tolerance'])
    direction = 1 if ratio > hi else -1 if ratio < lo else 0
    if direction == 0 or direction != cell.get('dir'):
        ratios[:] = []; cards[:] = []
    cell['dir'] = direction
    if direction == 0:
        cell['n'] = 0
        return None
    ratios.append(round(ratio, 4)); cards.append(qid)
    del ratios[:-RATIO_CAP]; del cards[:-RATIO_CAP]
    cell['n'] = len(ratios)
    if cell['n'] < c['streak']:
        return None
    target = statistics.median(ratios)
    new = min(max(target, cur * c['clamp_lo']), cur * c['clamp_hi'])
    used, rs = list(cards), list(ratios)
    cell.update(value=round(new, 4), dir=0, n=0, ratios=[], cards=[])
    clamped = '' if new == target else f' (clamped from {target:.4g} to {c["clamp_lo"]}-{c["clamp_hi"]}x of current)'
    _log(st, now, prov, win, cur, new, f'{len(rs)} consecutive samples {"above" if direction > 0 else "below"} k by more than '
         f'{int(c["tolerance"] * 100)}%: ratios {rs}, median {target:.4g}{clamped}', used)
    return st['log'][-1]


def ratios_fmt(cards, ratios):
    return [round(r, 3) for r in ratios]


def ledger_events(state_dir=None):
    """The ledger events in quest-events.jsonl, in the order of the file."""
    out = []
    try:
        with open(os.path.join(_state_dir(state_dir), 'quest-events.jsonl'), encoding='utf-8') as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get('field') == 'ledger' and isinstance(r.get('ledger'), dict) and r.get('id'):
                    out.append(r)
    except OSError:
        pass
    return out


def calibrate(state_dir=None, c=None, events=None, now=None):
    """Handle the ledger events not seen yet and save the state. Returns the changes. Any error gives []: it must not stop the end of a card."""
    try:
        c = c or cfg()
        st = load_state(state_dir)
        seen = set(st['seen'])
        changes = []
        for ev in (events if events is not None else ledger_events(state_dir)):
            for prov, win, ratio in samples(ev['ledger'], c):
                key = f'{ev["id"]}|{prov}|{win}'
                if key in seen:
                    continue
                seen.add(key); st['seen'].append(key)
                ch = apply_sample(st, c, ev['id'], prov, win, ratio, now)
                if ch:
                    changes.append(ch)
        del st['seen'][:-SEEN_CAP]
        _save_state(st, state_dir)
        return changes
    except Exception:
        return []


def main(argv):
    if argv[:1] == ['run']:
        for ch in calibrate():
            print(json.dumps(ch, ensure_ascii=False))
        return 0
    if argv[:1] == ['show']:
        print(json.dumps(load_state(), ensure_ascii=False, indent=1))
        return 0
    print(__doc__)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
