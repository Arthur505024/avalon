#!/usr/bin/env python3
"""The cost ledger of a card.

quest_runner calls record_close(qid, since, until) when a card ends (done or parked):
- build() is a pure function: dispatch log, quota readings and resets are its arguments;
- record_close() reads the real files, returns the ledger for quest-runs/<done|parked>/<id>.json, and adds a line to quest-events.jsonl
  (field='ledger'). An error gives None and never stops the end of a card.

Facts only, no guesses:
- a step = one row of dispatch.jsonl with this card as request (also fixes, reviews, failures): vendor, real model and model_source,
  tokens by kind, equiv_usd and its reason (estimate.equiv_usd).
- equiv_usd_by_provider and equiv_usd_total add up only steps with a price; the others are counted in unpriced with their reasons.
- quota_delta_pct: % used of each window = last reading - first reading between start and end; nothing with fewer than two readings.
- dirty: True when these numbers may include something else; reasons: other jobs of the same vendor, a reset in between, or readings more than
  30 minutes from start or end. Not visible to us: what the owner uses on the phone, on the web and in his own conversations.
- name of a step: its kind (plan, write -> build, review, ...); for rows of a mothership without kind, the one that fits a plan-launch
  event is plan, the others go by mode (work -> build, read -> review).
- mothership: equiv_usd_total is still only its own calls. Added: children_usd_total, children_priced / children_count, children_unpriced
  (child cards without a ledger) and total_with_children, computed at the end. Readers (quest_detail) and a second end compute them again with
  with_children(); old rows are not rewritten, and relabel() names their plan step when they are read. own_by_step divides its own calls
  by step (planning, review of the whole).
"""
import json, os, sys, time
from datetime import datetime, timedelta, timezone

import paths

HERE = os.path.dirname(os.path.realpath(__file__))
STATE = paths.STATE
STALE_S = 30 * 60
KINDS = ('input', 'output', 'thinking', 'cache_write', 'cache_read')
STEP_NAME = {'write': 'build', 'review': 'review', 'plan': 'plan'}
PLAN_MATCH_S = 600                                  # most seconds between a plan-launch event and the start of its row
MODE_NAME = {'work': 'build', 'read': 'review'}     # rows of dispatch.jsonl without a kind have a mode
TZ = timezone(timedelta(hours=8))


def _dispatch_rows(sd):
    """All rows of the dispatch log, from its old and its new place."""
    sys.path.insert(0, HERE)
    import conductor_ledgers
    out = []
    try:
        for line in conductor_ledgers.read_lines(sd):
            try:
                r = json.loads(line)
                if isinstance(r, dict):
                    out.append(r)
            except ValueError:
                pass
    except OSError:
        pass
    return out

def _read_jsonl(path):
    out = []
    try:
        with open(path, encoding='utf-8') as f:
            for line in f:
                try:
                    r = json.loads(line)
                    if isinstance(r, dict):
                        out.append(r)
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _plan_rows(rows, launches, ok=lambda r: not r.get('kind') and r.get('mode') == 'read'):
    """For each plan-launch event, the nearest free row within PLAN_MATCH_S for which ok() holds. Returns their indexes."""
    hit = set()
    for t in sorted(x for x in launches if _num(x) is not None):
        cand = [(abs(_num(r.get('ts')) - t), i) for i, r in enumerate(rows)
                if i not in hit and ok(r) and _num(r.get('ts')) is not None and abs(_num(r.get('ts')) - t) <= PLAN_MATCH_S]
        if cand:
            hit.add(min(cand)[1])
    return hit


def _step(r, equiv, plan=False):
    usd, why = equiv(r)
    u = r.get('usage') if isinstance(r.get('usage'), dict) else {}
    kind = r.get('kind')
    name = (STEP_NAME.get(kind, kind) if kind else 'plan' if plan
            else MODE_NAME.get(r.get('mode'), r.get('mode') or 'unknown'))
    return {'step': name, 'round': r.get('round'),
            'ts': r.get('ts'), 'seconds': r.get('seconds'), 'exit': r.get('exit'), 'from': r.get('from'),
            'provider': r.get('to'), 'plan': _plan(r.get('to')), 'model': r.get('model'), 'model_source': r.get('model_source'),
            'tokens': {k: u[k] for k in KINDS if _num(u.get(k)) is not None}, 'tokens_legacy_total': r.get('tokens'),
            'equiv_usd': usd, 'equiv_reason': why}


def _plan(vendor):
    """Name of the vendor's plan (from plans.json), or None."""
    try:
        sys.path.insert(0, HERE)
        import plans
        return plans.declared(vendor) if vendor else None
    except Exception:
        return None


def _quota(history, providers, since, until):
    """(quota_delta_pct, reasons). history = rows of quota-history.jsonl (agent, window, ts, used, resets_at).
    Last minus first reading between start and end; nothing with fewer than two. A known reset in between is always 'crossed-reset'."""
    delta, reasons = {}, []
    for prov in sorted(providers):
        for win in sorted({h.get('window') for h in history if h.get('agent') == prov and h.get('window')}):
            rs = sorted((h for h in history if h.get('agent') == prov and h.get('window') == win
                         and _num(h.get('ts')) is not None and _num(h.get('used')) is not None), key=lambda h: h['ts'])
            if any(_num(h.get('resets_at')) is not None and since <= h['resets_at'] <= until for h in rs if h['ts'] <= until):
                reasons.append(f'crossed-reset:{prov}/{win}')
            inside = [h for h in rs if since <= h['ts'] <= until]
            if len(inside) < 2:
                continue
            first, last = inside[0], inside[-1]
            delta.setdefault(prov, {})[win] = round(last['used'] - first['used'], 4)
            if first['ts'] - since > STALE_S or until - last['ts'] > STALE_S:
                reasons.append(f'quota-stale:{prov}/{win}')
            if last['used'] < first['used']:
                reasons.append(f'crossed-reset:{prov}/{win}')
    return delta, reasons


def _alive(pid, start):
    try:
        with open(f'/proc/{pid}/stat') as f:
            return f.read().rsplit(')', 1)[1].split()[19] == start
    except (OSError, IndexError):
        return False


def read_active(directory, alive=_alive):
    """dispatch-active/<pid>.json, written by skills/dispatch/activity.py. Only processes that still live (the start must match).
    Returned as rows like those of dispatch.jsonl with active=True. Their start is unknown, so they count for the whole time."""
    out = []
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return out
    for n in names:
        if not n.endswith('.json') or not n[:-5].isdigit():
            continue
        try:
            with open(os.path.join(directory, n), encoding='utf-8') as f:
                j = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(j, dict) and j.get('start') is not None and alive(n[:-5], j['start']):
            out.append({'request': j.get('request'), 'from': j.get('frm'), 'to': j.get('agent'), 'active': True})
    return out


def build(qid, since, until, dispatch_rows, history=(), reset_events=(), equiv=None, active_rows=(), plan_launches=()):
    if equiv is None:
        sys.path.insert(0, HERE)
        import estimate
        equiv = estimate.equiv_usd
    mine = sorted((r for r in dispatch_rows if r.get('request') == qid), key=lambda r: r.get('ts') or 0)
    plans = _plan_rows(mine, plan_launches)
    steps = [_step(r, equiv, i in plans) for i, r in enumerate(mine)]
    providers = {s['provider'] for s in steps if s['provider']}
    by_prov, unpriced = {}, {}
    for s in steps:
        p = s['provider'] or 'unknown'
        if s['equiv_usd'] is None:
            unpriced.setdefault(p, {}).setdefault(s['equiv_reason'], 0)
            unpriced[p][s['equiv_reason']] += 1
        else:
            by_prov[p] = round(by_prov.get(p, 0.0) + s['equiv_usd'], 10)
    by_prov = {p: by_prov[p] for p in sorted(by_prov)}
    long_unknown = sum(1 for s in steps if s['equiv_reason'] == 'long-unknown')   # has a price, but it may be too low
    dirty = []
    for r in list(dispatch_rows) + list(active_rows):   # other jobs of this vendor at the same time, also running ones
        if r.get('request') == qid or r.get('from') == 'scheduler' or r.get('to') not in providers:
            continue
        if r.get('active'):
            dirty.append(f'host-activity:{r["to"]}')
            continue
        t0 = _num(r.get('ts'))                          # ts in dispatch.jsonl = start
        if t0 is None:
            continue
        if t0 < until and t0 + (_num(r.get('seconds')) or 0) > since:
            dirty.append(f'host-activity:{r["to"]}')
    delta, qr = _quota(list(history), providers, since, until)
    dirty += qr
    for e in reset_events:                              # unplanned resets (quota-resets.jsonl)
        if e.get('agent') in providers and _num(e.get('ts')) is not None and since <= e['ts'] <= until:
            dirty.append(f'unscheduled-reset:{e.get("agent")}/{e.get("window")}')
    reasons = sorted(set(dirty))
    return {'v': 1, 'id': qid, 'since': int(since), 'until': int(until), 'steps': steps,
            'equiv_usd_by_provider': by_prov, 'equiv_usd_total': round(sum(by_prov.values()), 10),
            'unpriced': unpriced, 'long_unknown_steps': long_unknown, 'quota_delta_pct': delta, 'dirty': bool(reasons), 'dirty_reasons': reasons}


ROLLUP_KEYS = ('children', 'children_count', 'children_priced', 'children_unpriced', 'children_usd_total',
               'total_with_children', 'own_by_step')


def rollup(ledger, children, child_ledgers):
    """The ledger of a mothership with the sums of its child cards, always computed from scratch. children = ids, child_ledgers = {id: ledger}.
    A child card without a ledger or total goes into children_unpriced. equiv_usd_total stays as it is.
    own_by_step = its own calls added up by step, so that the site can show planning apart."""
    kids = [k for k in children or [] if isinstance(k, str)]
    total, unpriced = 0.0, []
    for k in kids:
        v = _num((child_ledgers.get(k) or {}).get('equiv_usd_total'))
        if v is None:
            unpriced.append(k)
        else:
            total += v
    own = _num(ledger.get('equiv_usd_total')) or 0.0
    by_step = {}
    for st in ledger.get('steps') or []:
        if isinstance(st, dict) and _num(st.get('equiv_usd')) is not None:
            by_step[st.get('step') or 'unknown'] = round(by_step.get(st.get('step') or 'unknown', 0.0) + _num(st['equiv_usd']), 10)
    base = {k: v for k, v in ledger.items() if k not in ROLLUP_KEYS}
    return {**base, 'children': kids, 'children_count': len(kids), 'children_priced': len(kids) - len(unpriced),
            'children_unpriced': unpriced, 'children_usd_total': round(total, 10), 'total_with_children': round(own + total, 10),
            'own_by_step': by_step}


def relabel(ledger, launches):
    """For old ledgers without a plan step: show the review step that fits a plan-launch as plan. Changes a copy, not the row."""
    steps = ledger.get('steps') if isinstance(ledger.get('steps'), list) else []
    if not launches or any(isinstance(x, dict) and x.get('step') == 'plan' for x in steps):
        return ledger
    hit = _plan_rows(steps, launches, ok=lambda x: isinstance(x, dict) and x.get('step') == 'review')
    if not hit:
        return ledger
    return {**ledger, 'steps': [{**x, 'step': 'plan'} if i in hit else x for i, x in enumerate(steps)]}


def run_record(sd, qid):
    """quest-runs/{,done/,parked/}<id>.json, or {}."""
    for sub in ('', 'done', 'parked'):
        try:
            with open(os.path.join(sd, 'quest-runs', sub, f'{qid}.json'), encoding='utf-8') as f:
                j = json.load(f)
            if isinstance(j, dict) and j.get('id') == qid:
                return j
        except (OSError, ValueError):
            pass
    return {}


def plan_launches(run):
    return [e.get('ts') for e in (run or {}).get('history') or [] if isinstance(e, dict) and e.get('event') == 'plan-launch']


def ledgers(sd, ids):
    """{id: last ledger} for these ids; in quest-events.jsonl the later row wins."""
    want, out = set(ids), {}
    for e in _read_jsonl(os.path.join(sd, 'quest-events.jsonl')):
        if e.get('field') == 'ledger' and e.get('id') in want and isinstance(e.get('ledger'), dict):
            out[e['id']] = e['ledger']
    return out


def is_mothership(run):
    """Is it a mothership: a list children (may be empty), or a plan-launch event?"""
    return isinstance((run or {}).get('children'), list) or bool(plan_launches(run))


def with_children(ledger, run, sd):
    """For a mothership: name the plan steps and compute the sums of the child cards now. Others come back unchanged."""
    if not isinstance(ledger, dict) or not is_mothership(run):
        return ledger
    kids = [k for k in run.get('children') or [] if isinstance(k, str)]
    return rollup(relabel(ledger, plan_launches(run)), kids, ledgers(sd, kids))


def so_far(qid, run, sd, now=None):
    """Ledger of a card that still runs, from its start until now; computed, not written. With child cards for a mothership."""
    led = build(qid, (run or {}).get('started') or 0, now or time.time(), _dispatch_rows(sd), plan_launches=plan_launches(run))
    return with_children(led, run, sd)


def record_close(qid, since, until, state_dir=None, now=None, extra=None):
    """Read the real files, build the ledger, add a line to quest-events.jsonl and return it. Any error gives None: it must not stop the end of a
    card. extra = fields to write along, for example goal_instructions = {goal, revision}, the instructions used by the build."""
    try:
        sd = state_dir or STATE
        evp = os.path.join(sd, 'quest-events.jsonl')
        extra = extra if isinstance(extra, dict) else {}
        last = None
        for e in _read_jsonl(evp):                      # a second end writes no second row: return the last one
            if e.get('id') == qid and e.get('field') == 'ledger' and isinstance(e.get('ledger'), dict):
                last = e['ledger']
        run = run_record(sd, qid)
        fresh = build(qid, since, until, _dispatch_rows(sd),
                      _read_jsonl(os.path.join(sd, 'quota-history.jsonl')),
                      _read_jsonl(os.path.join(sd, 'quota-resets.jsonl')),
                      active_rows=read_active(os.path.join(sd, 'dispatch-active')), plan_launches=plan_launches(run))
        if last is not None:
            prev = with_children(last, run, sd)         # resumed after a park: compute the child sums again
            same = (not fresh['steps']
                    or (fresh['steps'] == prev.get('steps') and fresh['equiv_usd_total'] == prev.get('equiv_usd_total')))
            if same and all(last.get(k) == v for k, v in extra.items()):
                return prev
            led = {**(prev if same else with_children(fresh, run, sd)), **extra}
        else:
            led = {**with_children(fresh, run, sd), **extra}
        ts = datetime.fromtimestamp(now or time.time(), TZ).isoformat(timespec='seconds')
        os.makedirs(sd, exist_ok=True)
        with open(evp, 'a', encoding='utf-8') as f:
            f.write(json.dumps({'ts': ts, 'id': qid, 'field': 'ledger', 'by': 'scheduler', 'ledger': led}, ensure_ascii=False) + '\n')
        return led
    except Exception:
        return None


def main(argv):
    """quest_ledger.py show <id> <since_ts> <until_ts>: compute and print the ledger, write nothing."""
    if len(argv) == 4 and argv[0] == 'show':
        sys.path.insert(0, HERE)
        rows = _dispatch_rows(STATE)
        print(json.dumps(build(argv[1], float(argv[2]), float(argv[3]), rows, _read_jsonl(os.path.join(STATE, 'quota-history.jsonl')),
                               _read_jsonl(os.path.join(STATE, 'quota-resets.jsonl')),
                               active_rows=read_active(os.path.join(STATE, 'dispatch-active'))), ensure_ascii=False, indent=1))
        return 0
    print(__doc__)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
