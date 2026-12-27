#!/usr/bin/env python3
"""Rule-sim core (step 2/7): replay a deck (deck.py export) through a seedable discrete-event clock.

Pure stdlib, no model calls, no live state reads. Randomness only from random.Random(seed).

Resources: one model slot pool per vendor ('model:<vendor>'), a shared test (CPU) pool ('test') and one deploy
lock ('deploy'). Capacities: `slots` {vendor: n} wins, else the pick's `caps` (engine.Engine: the vendor's
max_parallel, test slots from cfg cpu_slots), else 1. Quest-level limits (wip_live, P0 extra) are start rules. build/review hold the vendor's model slot, test holds
the test slot, deploy holds the deploy lock. Each resource serves its queue first come, first served.

Replay of a deck entry: rounds = the most attempts of build/test/review (no stage records: retries + 1); round r
runs each step that has an r-th attempt, for seconds/attempts, logging the recorded outcome. A parked quest ends
with a 'park' event (its park_cause) and never deploys; a done quest ends with deploy. Entries without stage
records use DEFAULTS seconds for every step. Recorded parks before the last ('parks' in the deck) are replayed as
a 'park' event that sends the quest back to the waiting line (it starts again through pick); its stage time is
split around them. A quest whose vendor has no quota starts on the first crew member (card 'crew') that has.
Quota drained at a start is the card's quota_used_pct shared out over the quests that really overlapped it
(quota_share), not the raw vendor-wide delta.

Start decision: `pick(candidates, now) -> quest | None`, called whenever something arrives or a resource frees;
candidates are waiting quests whose first resource is free right now. Default: FIFO by priority (P0 first,
missing priority last, then arrival, then deck order). engine.Engine(config) is the rule-engine pick: it is bound to
the sim and runs the engine's start rules on a snapshot of the sim state.

Arrivals: order='real' keeps the deck order and arrival times; order='shuffle' keeps the arrival times but
deals the quests onto them in a seeded random order.
"""
import heapq, json, os, random, sys
from collections import deque

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from quota import Quota  # noqa: E402

LOOP = ('build', 'test', 'review')
CARD_KEYS = ('files', 'chain', 'after', 'excl', 'crew', 'allowed', 'grade', 'children', 'added', 'contract', 'brief', 'source', 'kind', 'title')
WAIT_REASON = {'deploy': 'lock', 'test': 'test_slot'}     # any model:<vendor> resource -> 'vendor_cap'
DEFAULTS = {'build': 600, 'test': 120, 'review': 180, 'deploy': 60}


def resource_for(step, vendor):
    if step == 'test':
        return 'test'
    if step == 'deploy':
        return 'deploy'
    return 'model:' + (vendor or 'unknown')


def plan(q, defaults=DEFAULTS):
    """[(step, seconds, outcome)] replayed from a deck entry."""
    st = q.get('stages') or {}
    real = bool(q.get('has_stages', any(st.values())))

    def info(k):
        e = st.get(k) or {}
        n = e.get('attempts') or 0
        return n, e.get('seconds') or 0, list(e.get('outcomes') or [])
    rounds = max(info(k)[0] for k in LOOP) if real else 0
    rounds = rounds or (q.get('retries') or 0) + 1
    steps = []
    for r in range(rounds):
        for k in LOOP:
            n, secs, outs = info(k)
            if real and r >= n:
                continue
            dur = secs / n if real else defaults[k]
            out = outs[r] if r < len(outs) and outs[r] else ('ok' if r == rounds - 1 else 'retry')
            steps.append((k, round(dur, 3), out))
    k = (q.get('parks') or 0) - (q.get('outcome') == 'parked')
    for j in range(k, 0, -1):                     # earlier parks (rescued, started again), spread over the work
        steps.insert(max(1, round(j * len(steps) / (k + 1))), ('repark', 0, 'replayed'))
    if q.get('outcome') == 'parked':
        steps.append(('park', 0, q.get('park_cause') or 'other'))
    elif not real or info('deploy')[0]:
        n, secs, _ = info('deploy')
        steps.append(('deploy', round(secs / n, 3) if real else defaults['deploy'], 'ok'))
    return steps


def _span(q):
    s = q.get('started_ts')
    if not isinstance(s, (int, float)):
        return None
    e = q.get('merged_ts') or s + sum((v or {}).get('seconds') or 0 for v in (q.get('stages') or {}).values())
    return (s, e) if e > s else None


def quota_share(quests):
    """Per quest {vendor: {window: pct}}: its recorded quota_used_pct divided by how many quests of that vendor
    really ran at the same time (time-weighted, itself included). The ledger records the vendor's whole usage over
    the quest's run, so quests that overlapped each carry the same points; draining them all double-counts."""
    sp = [_span(q) for q in quests]
    pool = [(q, b) for q, b in zip(quests, sp) if b and not q.get('synthetic')]
    out = []
    for q, a in zip(quests, sp):
        u = q.get('quota_used_pct')
        if not isinstance(u, dict) or not a:
            out.append(u)
            continue
        mine = {q.get('id'), q.get('cloned_from')}
        share = {}
        for v, ws in u.items():
            ov = sum(max(0, min(a[1], b[1]) - max(a[0], b[0])) for p, b in pool if p.get('vendor') == v and p.get('id') not in mine)
            k = 1 + ov / (a[1] - a[0])
            share[v] = {w: x / k for w, x in (ws or {}).items() if isinstance(x, (int, float)) and not isinstance(x, bool)}
        out.append(share)
    return out


def _prio(p):
    if isinstance(p, str) and p[:1].upper() == 'P' and p[1:].isdigit():
        return int(p[1:])
    return p if isinstance(p, int) and not isinstance(p, bool) else 99


def fifo_priority(candidates, now):
    return min(candidates, key=lambda q: (_prio(q['priority']), q['arrival'], q['n'])) if candidates else None


class Res:
    def __init__(self, name, cap):
        self.name, self.cap, self.used, self.max_used = name, cap, 0, 0
        self.queue, self.busy_s, self.wait_s, self.grants = deque(), 0.0, 0.0, 0


class Sim:
    def __init__(self, deck, seed=0, order='real', slots=None, pick=fifo_priority, defaults=DEFAULTS, quota=None):
        quests = deck.get('quests', deck) if isinstance(deck, dict) else deck
        self.rng = random.Random(seed)
        self.caps = dict(getattr(pick, 'caps', None) or {})
        self.slots, self.pick, self.defaults, self.quota_cfg = dict(slots or {}), pick, defaults, quota
        self.quota, self._reset_at = None, None
        qs = [{'id': q.get('id') or f'q{i}', 'priority': q.get('priority'), 'vendor': q.get('vendor'),
               'arrival': q.get('arrival_ts') or q.get('started_ts') or 0, 'n': i,
               'steps': plan(q, defaults), 'pos': 0, 'use': use,
               'card': {k: q[k] for k in CARD_KEYS if k in q}}
              for i, (q, use) in enumerate(zip(quests, quota_share(quests)))]
        qs.sort(key=lambda q: (q['arrival'], q['n']))
        if order == 'shuffle':
            times = [q['arrival'] for q in qs]
            self.rng.shuffle(qs)
            for q, t in zip(qs, times):
                q['arrival'] = t
        elif order != 'real':
            raise ValueError(f'order must be real or shuffle, not {order!r}')
        for i, q in enumerate(qs):
            q['n'] = i
        self.quests = qs
        self.t0 = qs[0]['arrival'] if qs else 0
        self.now, self.heap, self.seq, self.log, self.waiting, self.res = 0.0, [], 0, [], [], {}
        self.waits = {}                          # quest id -> {reason: seconds}: lock, vendor_cap, test_slot, quota, wip
        self.deck_meta = {k: v for k, v in deck.items() if k != 'quests'} if isinstance(deck, dict) else {}
        if hasattr(pick, 'bind'):  # a rule-engine pick (engine.Engine) reads the sim state at each decision
            pick.bind(self)

    def _res(self, name):
        if name not in self.res:
            cap = self.slots.get(name[6:]) or self.caps.get(name) or (1 if name in ('test', 'deploy') else self.caps.get('model:*', 1))
            self.res[name] = Res(name, cap)
        return self.res[name]

    def _push(self, t, kind, q):
        heapq.heappush(self.heap, (t, self.seq, kind, q['n']))
        self.seq += 1

    def _emit(self, ev, q, **kw):
        self.log.append({'t': round(self.now, 3), 'ev': ev, 'id': q['id'], **kw})

    def _request(self, q):
        step, dur, out = q['steps'][q['pos']]
        if step in ('park', 'repark'):
            self._emit('park', q, cause=out)
            if step == 'repark':                  # back in line; starts again through pick
                q['pos'] += 1
                del q['start']
                self.waiting.append(q)
                return
            q['end'], q['result'] = self.now, 'parked'
            return
        r = self._res(resource_for(step, q['vendor']))
        q['req_t'] = self.now
        if r.used < r.cap and not r.queue:
            self._grant(r, q)
        else:
            r.queue.append(q)
            self._emit('queue', q, step=step, res=r.name)

    def _grant(self, r, q):
        step, dur, out = q['steps'][q['pos']]
        r.used += 1
        r.grants += 1
        r.max_used = max(r.max_used, r.used)
        r.wait_s += self.now - q['req_t']
        self._charge(q, WAIT_REASON.get(r.name, 'vendor_cap'), self.now - q['req_t'])
        q['held'] = r
        self._emit('begin', q, step=step, res=r.name, dur=dur)
        self._push(self.now + dur, 'end', q)

    def _release(self, r, q):
        r.used -= 1
        r.busy_s += q['steps'][q['pos']][1]
        if r.queue and r.used < r.cap:
            self._grant(r, r.queue.popleft())

    def _charge(self, q, reason, secs):
        if secs > 0:
            w = self.waits.setdefault(q['id'], {})
            w[reason] = round(w.get(reason, 0) + secs, 3)

    def _hold_reason(self, q):
        """Why a waiting quest is not starting now: quota, a busy first resource, else the start rules (wip, overlap...)."""
        if self.quota and not self.quota.ok(q['vendor']) and not any(self.quota.ok(v) for v in q['card'].get('crew') or ()):
            return 'quota'
        if q['pos'] < len(q['steps']) and not self._first_free(q):
            return WAIT_REASON.get(resource_for(q['steps'][q['pos']][0], q['vendor']), 'vendor_cap')
        return 'wip'

    def _first_free(self, q):
        if q['pos'] >= len(q['steps']):
            return True
        step = q['steps'][q['pos']][0]
        if step == 'park':
            return True
        r = self._res(resource_for(step, q['vendor']))
        return r.used < r.cap and not r.queue

    def _vendor_ok(self, q):
        """No quota for the quest's vendor -> switch to the first crew member that has some (as dispatch does)."""
        if not self.quota or self.quota.ok(q['vendor']):
            return True
        alt = next((v for v in q['card'].get('crew') or () if self.quota.ok(v)), None)
        if alt:
            q['vendor'] = alt
        return bool(alt)

    def _try_start(self):
        while self.waiting:
            cands = [q for q in self.waiting if self._vendor_ok(q) and self._first_free(q)]
            q = self.pick(cands, self.now) if cands else None
            if q is None:
                return
            self.waiting.remove(q)
            q['start'] = self.now
            q.setdefault('first_start', self.now)
            q['starts'] = q.get('starts', 0) + 1
            if self.quota:
                self.quota.drain(q['use'])
            self._emit('start', q, wait=round(self.now - q['arrival_rel'], 3))
            if q['pos'] < len(q['steps']):
                self._request(q)
            else:
                q['end'], q['result'] = self.now, 'done'

    def _quota_tick(self):
        """Apply due resets; if a waiting quest is held back only by quota, make sure a reset event is queued
        (not for a vendor whose cap is 0: no reset frees it, its quests stay waiting to the end)."""
        self.log += self.quota.advance(self.t0 + self.now)
        nr = self.quota.next_reset()
        if nr is not None and self._reset_at != nr and any(not self.quota.ok(q['vendor']) and not self.quota.dead(q['vendor'])
                                                                    for q in self.waiting):
            self._reset_at = nr
            heapq.heappush(self.heap, (nr - self.t0, self.seq, 'reset', -1))
            self.seq += 1

    def run(self):
        if self.quota_cfg is not None:
            hist, cfg = self.quota_cfg if isinstance(self.quota_cfg, tuple) else (self.quota_cfg, None)
            self.quota = Quota(hist, cfg, self.t0)
        for q in self.quests:
            q['arrival_rel'] = q['arrival'] - self.t0
            self._push(q['arrival_rel'], 'arrive', q)
        while self.heap:
            t, _, kind, n = heapq.heappop(self.heap)
            for w in self.waiting:
                self._charge(w, self._hold_reason(w), t - self.now)
            self.now = t
            if self.quota:
                self.log += self.quota.advance(self.t0 + t)
            if kind == 'reset':
                self._try_start()
                self._quota_tick()
                continue
            q = self.quests[n]
            if kind == 'arrive':
                self._emit('arrive', q, priority=q['priority'])
                self.waiting.append(q)
            else:
                step, dur, out = q['steps'][q['pos']]
                self._emit('end', q, step=step, outcome=out)
                self._release(q.pop('held'), q)
                q['pos'] += 1
                if q['pos'] < len(q['steps']):
                    self._request(q)
                else:
                    q['end'], q['result'] = self.now, 'done'
                    self._emit('done', q)
            self._try_start()
            if self.quota:
                self._quota_tick()
        if self.quota:  # report quota left unused at every reset up to the end of the run
            self.log += self.quota.advance(self.t0 + max((e['t'] for e in self.log), default=0))
        return self.result()

    def result(self):
        span = max((e['t'] for e in self.log), default=0)
        return {'makespan': span, 'log': self.log, 'quota_resets': self.quota.resets if self.quota else [],
                'slots': {r.name: {'cap': r.cap, 'busy_s': round(r.busy_s, 3),
                                   'idle_s': round(r.cap * span - r.busy_s, 3), 'wait_s': round(r.wait_s, 3),
                                   'max_used': r.max_used, 'grants': r.grants}
                          for r in sorted(self.res.values(), key=lambda r: r.name)},
                'quests': {q['id']: {'arrival': q['arrival_rel'], 'start': q.get('first_start'), 'end': q.get('end'),
                                     'result': q.get('result'), 'waits': self.waits.get(q['id'], {}), 'grade': q['card'].get('grade'), 'starts': q.get('starts', 0)}
                           for q in self.quests}}


def log_text(result):
    """The event log as bytes-stable JSON lines (compare two runs with ==)."""
    return '\n'.join(json.dumps(e, sort_keys=True, ensure_ascii=False) for e in result['log']) + '\n'


def simulate(deck, **kw):
    return Sim(deck, **kw).run()
