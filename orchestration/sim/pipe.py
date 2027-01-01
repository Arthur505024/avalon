#!/usr/bin/env python3
"""Rule-sim, whole pipeline: replays a weekdeck.week() deck through every step a card holds a slot for, not only
build / test / review / deploy (core.py). The start decision is the engine's own rules (engine.Engine).

  PipeSim(deck, before, pick, seed).run() -> result; score it with weekdeck.score(result['rows'], t0, t1)

What a card does: start (rules) -> its recorded steps in order -> done. The recorded seconds are pure work; every wait
is produced here:
- test slot ('test', cpu_slots): test, verify, deploy-tests, final. Order: verify / deploy first, then merge, final,
  test; P0 first inside a rank; then who asked first (cpu_queue.RANKS).
- main lock ('main', 1): a merge keeps it until its verify is over; a deploy (and its suite run) holds it too. A merge
  takes the lock and the test slot together, as quest_runner does.
- the owner: a card whose record has a 'confirm' step is merged, then waits for the owner. The waiting card gives its slot back, but nothing
  deploys while one is open, and the cards queued at their deploy step keep their live slot (scheduler.live_occupants).
- a park gives the slot back; the card comes back after a rescue delay, WITHOUT asking for a slot (a resumed card is
  not a start: quest_runner advances it whatever the WIP is, which is why 3-5 cards run under a limit of 2).
- quota: the start gate of decide.gate for the claude windows: left - estimate >= floor. The account's other use burns
  as on days drawn from the week before. A build that has no quota waits without a slot.
- tick: the scheduler looks once a minute, so a wait ends at the next tick and one card starts per tick (recorded step seconds
  already run from tick to tick).
Delays are drawn from the lists of weekdeck.before(): the week's own delays are never read.

`opts` turns one mechanism off (OPTS), to measure what it explains or what a rule costs.
"""
import heapq, os, random, sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import engine  # noqa: E402
from weekdeck import NO_SLOT, SUITES  # noqa: E402

TICK, HOUR, WEEK_S = 60, 3600, 7 * 86400
OPTS = {'confirm': True,            # visual changes wait for the owner and block deploys
        'confirm_frees': False,     # True: cards stuck at deploy behind an unanswered confirmation give their slot back
        'park_delay': True,         # False: a rescued card is back at once, through the queue (the old model)
        'resume_free': True,        # False: a rescued card must win a slot again
        'overheads': True,          # scope check, merge, waiting for the next tick
        'verify': True,             # the suite on main after the merge (holds test slot and main lock)
        'resync': True,             # tests repeated after syncing main into the branch
        'suite_before_deploy': True,  # suite runs in the deploy step
        'silent': True,             # reviewers that gave no verdict (8+ minutes, then another one is asked)
        'quota': True, 'quiet': True, 'mothers': True}
RANK = {'verify': 0, 'deploy': 0, 'deploy-tests': 0, 'post': 0, 'merge': 1, 'retest': 1, 'final': 2, 'test': 3}
NEEDS = {'test': ('test',), 'retest': ('test',), 'final': ('test',), 'merge': ('main', 'test'), 'verify': ('main', 'test'), 'deploy-tests': ('main', 'test'), 'deploy': ('main',)}
EST_5H = {'simple': 2, 'dev': 6, 'heavy': 15, 'long': 30}


class Account:
    """One vendor's 5h and week windows with the scheduler's floors. Units: percent."""

    def __init__(self, before, cfg, t0, resets=(), trace=None):
        b, g = before['burn'].get('claude') or {}, cfg.get('gate') or {}
        self.t, self.k = t0, {w: (b.get(w) or {}).get('per_usd', 0) for w in ('5h', 'week')}
        self.bg = {w: (b.get(w) or {}).get('bg_per_h', 0) for w in ('5h', 'week')}
        self.used, self.reset, self.trace = {}, {}, trace
        for w, period in (('5h', 5 * HOUR), ('week', WEEK_S)):
            s = before['quota_start'].get(f'claude:{w}') or {}
            r = s.get('resets_at') or t0 + period
            self.used[w], self.reset[w] = (s.get('used') or 0) if r > t0 else 0, r if r > t0 else t0 + period
        self.memo = {}
        self.early, self.g, self.est = sorted(resets), g, {**EST_5H, **(g.get('est_5h') or {})}
        self.share = self.k['week'] / self.k['5h'] if self.k['5h'] else 0.14
        self.fixed = None                                     # an owner's fixed weekly reserve: set by the rule history

    def to(self, t):
        while True:
            nxt = min([self.reset['5h'], self.reset['week']] + self.early[:1])
            stop = min(t, nxt)
            if self.trace:                                # other use, 3 h at a time
                i = min(int((self.t - self.trace['week'][0][0]) // (3 * HOUR)), len(self.trace['week']) - 1)
                self.bg = {w: v[i][1] for w, v in self.trace.items()}
                edge = self.trace['week'][i][0] + 3 * HOUR
                stop = min(stop, edge) if edge > self.t else stop
            for w in self.used:
                self.used[w] = min(100.0, self.used[w] + self.bg[w] * (stop - self.t) / HOUR)
            self.t = stop
            if stop < min(t, nxt):
                continue
            if nxt > t:
                return
            if self.early and self.early[0] == nxt:
                self.early.pop(0)
                self.used = {'5h': 0.0, 'week': 0.0}
            for w, period in (('5h', 5 * HOUR), ('week', WEEK_S)):
                if self.reset[w] <= nxt:
                    self.used[w], self.reset[w] = 0.0, self.reset[w] + period

    def ok(self, grade, t):
        if self.memo.get('t') != t:
            self.memo = {'t': t}
        if grade not in self.memo:
            self.memo[grade] = self._ok(grade, t)
        return self.memo[grade]

    def _ok(self, grade, t):
        self.to(t)
        est = self.est.get(grade, self.est['dev'])
        ramp = self.g.get('floor_5h_ramp_min', 30) * 60
        f5 = self.g.get('floor_5h', 15) * max(0.0, min(1.0, (self.reset['5h'] - t) / ramp))
        fw = self.g.get('floor_week', 15) * max(0.0, min(1.0, (self.reset['week'] - t) / WEEK_S))
        if self.fixed and t < self.fixed['until']:
            fw = max(fw, self.fixed['pct'])
        return 100 - self.used['5h'] - est >= f5 and 100 - self.used['week'] - est * self.share >= fw

    def spend(self, usd):
        self.memo = {}
        for w in self.used:
            self.used[w] = min(100.0, self.used[w] + usd * self.k[w])


def _steps(q, before, o):
    out = []
    for s, secs, d in q['steps']:
        if s == 'verify' and not o['verify'] or s == 'deploy-tests' and not o['suite_before_deploy']:
            secs = 0
        if s == 'silent' and not o['silent']:
            continue
        if s == 'confirm' and not o['confirm']:
            continue
        if s == 'retest' and not o['resync']:
            continue
        out.append([s, secs, d])
        if s == 'build' and o['overheads']:
            out.append(['scope', before['scope_s'], None])
    return out


class PipeSim:
    def __init__(self, deck, before, pick, cfg=None, seed=0, opts=None, resets=(), test_slots=None, quiet=None, bg=None, history=()):
        self.o = {**OPTS, **(opts or {})}
        if unknown := set(self.o) - set(OPTS):
            raise ValueError(f'unknown option(s) {sorted(unknown)}')
        self.rng, self.b, self.pick, self.cfg = random.Random(seed), before, pick, cfg or {}
        self.t0, self.t1 = deck['header']['t0'], deck['header']['t1']
        self.quests, self.waiting, self.now, self.heap, self.seq = [], [], 0, [], 0
        for i, q in enumerate(deck['quests']):
            st = _steps(q, before, self.o)
            if q['children'] and not self.o['mothers']:
                st = [s for s in st if s[0] not in ('children', 'final')]
            self.quests.append({'id': q['id'], 'n': i, 'priority': q['priority'], 'vendor': q['vendor'], 'arrival': q['arrival_ts'], 'q': q, 'pos': 0,
                                'steps': st + ([['close', 0, None]] if q.get('end', 'done') else []), 'usd': q['usd_per_build'], 'rng': random.Random(f"{seed}:{q['id']}:tick"), 'luck': random.Random(f"{seed}:{q['id']}"), 'state': 'none', 'at': None,
                                'card': {k: q[k] for k in ('chain', 'after', 'files', 'allowed', 'grade') if q.get(k)}})
        self.by = {q['id']: q for q in self.quests}
        self.era, self.fixed_slots = {}, test_slots           # code-level rules of the time (rule-history.json 'sim')
        self.default_slots = pick.caps.get('test', 1) if hasattr(pick, 'caps') else 1
        self.history = sorted(history, key=lambda h: h['ts'])
        cap = test_slots or (pick.caps.get('test', 1) if hasattr(pick, 'caps') else 1)
        self.free, self.caps = {'test': cap, 'main': 1}, {'test': cap, 'main': 1}
        self.asking, self.unconfirmed, self.quota, self.deck_meta = [], set(), None, {}
        self.acc = Account(before, self.cfg, self.t0, resets, bg or self._days(before)) if self.o['quota'] and before['burn'].get('claude') else None
        self.quiet = quiet if self.o['quiet'] else None
        self.slot_s, self.wait, self.busy, self.live_s, self.stuck_s, self.last_start, self._poll, self._refused = 0.0, {}, {'test': 0.0, 'main': 0.0}, 0.0, 0.0, -9e9, None, None
        if hasattr(pick, 'bind'):
            pick.bind(self)

    def _days(self, before):
        """The account's other use for each day of the week: a day drawn from the days before it."""
        b = before['burn'].get('claude') or {}
        known = list(zip(*((b.get(w) or {}).get('days') or [] for w in ('5h', 'week'))))
        if not known:
            return None
        pick = [self.rng.choice(known) for _ in range(int((self.t1 - self.t0) // (24 * HOUR)) + 1)]
        return {w: [[self.t0 + i * 3 * HOUR, pick[i // 8][j]] for i in range(8 * len(pick))] for j, w in enumerate(('5h', 'week'))}

    def _rules(self, change):
        """A rule change reached main: from now on the replay runs under it."""
        for k, v in change['set'].items():
            if k == 'sim':
                self.era.update(v)
                if 'test_slots' in v and not self.fixed_slots:
                    n = v['test_slots'] or self.default_slots
                    self.free['test'] += n - self.caps['test']
                    self.caps['test'] = n
            elif k == 'gate.fixed_floor_week':
                if self.acc:
                    self.acc.fixed = v.get('claude')
            else:
                self.cfg[k] = v
        for c in {id(c): c for c in (self.cfg, getattr(self.pick, 'cfg', None)) if c is not None}.values():
            c.update({k: v for k, v in change['set'].items() if k not in ('sim', 'gate.fixed_floor_week')}, sim=dict(self.era))
        self._refused = None

    # ---- clock ----
    def _push(self, t, kind, q=None):
        heapq.heappush(self.heap, (t, self.seq, kind, q['n'] if q else -1))
        self.seq += 1

    def _gap(self, q):
        return q['rng'].uniform(0, TICK) if self.o['overheads'] else 0

    def _delay(self, kind, q):
        """Each card has its own random stream, so a rule change does not reshuffle every other card's luck."""
        v = self.b['delays'].get(kind) or self.b['delays'].get('park')
        return q['luck'].choice(v) if v else HOUR

    def _quiet_now(self, t=None):
        if not self.quiet:
            return False
        m = int(((self.now if t is None else t) + self.t0 + 8 * HOUR) // 60 % 1440)
        a, b = self.quiet
        return a <= m or m < b if a > b else a <= m < b

    def _charge(self, q, why, secs):
        if secs > 0:
            w = self.wait.setdefault(why, 0.0)
            self.wait[why] = w + secs

    # ---- steps ----
    def _need(self, q):
        """What the present step must still get: a check on main keeps what its merge holds; a suite that does not run here takes no test slot."""
        step, _, d = q['steps'][q['pos']]
        return tuple(r for r in NEEDS.get(step, ()) if r not in (q.get('held') or ()) and not (r == 'test' and d in NO_SLOT))

    def _enter(self, q):
        """Ask for what the next step needs; a step without a need runs at once."""
        if q['pos'] == len(q['steps']):                   # the record of an open card ends here: it does not finish, and what it did next is not known
            q['state'], q['at'] = 'parked', None
            return
        step, secs, d = q['steps'][q['pos']]
        q['at'], q['asked'] = step, self.now
        if step in ('park', 'owner'):
            q['state'] = 'parked'
            if q['pos'] == len(q['steps']) - 1:           # no rescue, answer or close on record: it stays parked
                return
            if not self.o['park_delay'] and step == 'park':
                q['pos'] += 1
                q['state'] = 'queued'
                self.waiting.append(q)
                return
            self._push(self.now + self._delay(step, q), 'back', q)
        elif step == 'confirm':
            self.unconfirmed.add(q['id'])
            self._push(self.now + self._delay('confirm', q), 'answer', q)
        elif step == 'children':
            q['state'] = 'mother'
            self._mothers()
        elif self._need(q) or step in ('build', 'plan'):
            self.asking.append(q)
        else:
            self._run(q, ())

    def _run(self, q, got):
        step, secs, d = q['steps'][q['pos']]
        for r in got:
            self.free[r] -= 1
        q['held'] = list(q.get('held') or []) + list(got)
        self._charge(q, step, self.now - q['asked'])
        q['at'] = step
        if step == 'merge':
            q['state'] = 'merged'
            secs = self.b['merge_s'] if self.o['overheads'] else 0
        if step in ('build', 'plan') and self.acc and q['vendor'] == 'claude':
            self.acc.spend(q['usd'])
        if step in SUITES and d not in NO_SLOT:
            self.busy['test'] += min(secs, self.t1 - self.t0 - self.now)       # as measured: only what falls inside the week
        self._push(self.now + secs + (self._gap(q) if self.now > q['asked'] else 0), 'end', q)     # a wait ends at the next tick

    def _next_is(self, q, *steps):
        return q['pos'] + 1 < len(q['steps']) and q['steps'][q['pos'] + 1][0] in steps

    def _drop(self, q, keep=()):
        for r in [r for r in q.get('held') or [] if r not in keep]:
            q['held'].remove(r)
            self.free[r] += 1

    def _end(self, q):
        step = q['steps'][q['pos']][0]
        if step == 'merge':
            q['merged'] = self.now
            q.setdefault('merges', []).append(self.t0 + self.now)
            reused = self._next_is(q, 'verify') and q['steps'][q['pos'] + 1][2] in NO_SLOT
            self._drop(q, ('main',) if reused else ('main', 'test') if self._next_is(q, 'verify') else ())
        else:
            self._drop(q)
        q['pos'] += 1
        if step == 'close':
            q['state'], q['at'], q['done'] = 'live', None, self.now
            self._mothers()
            return
        if step in ('build', 'test', 'retest', 'review') and q['state'] == 'merged':
            q['state'] = 'running'                        # reverted after its merge, worked on again
        self._enter(q)

    def _mothers(self):
        for q in self.quests:
            if q['state'] == 'mother' and all(self.by[c]['state'] == 'live' or self.by[c].get('merged') is not None for c in q['q']['children'] if c in self.by):
                q['state'], q['asked'] = 'running', self.now
                q['pos'] += 1
                self._enter(q)

    def _deploy_blocked(self):
        return bool(self.unconfirmed)

    def _grant(self):
        """Hand out the test slot and the main lock in the real order; one pass per event."""
        again = True
        while again:
            again = False
            self.asking.sort(key=lambda q: (RANK.get(q['at'], 4), 0 if q['priority'] == 'P0' else 1, q['asked'], q['n']))
            for q in self.asking:
                step = q['at']
                if step in ('build', 'plan'):
                    if self.acc and q['vendor'] == 'claude' and q.get('begun_run') and not self.acc.ok(q['q']['grade'], self.t0 + self.now):
                        self._watch()
                        continue
                    need = ()
                else:
                    need = self._need(q)
                    if step in ('deploy', 'deploy-tests') and self._deploy_blocked():
                        continue
                    if any(self.free[r] < 1 for r in need):
                        if step in ('merge', 'verify', 'deploy', 'deploy-tests') and self.free['main'] > 0 and 'test' in need:
                            break                         # first in line for the test slot: nobody behind may take it
                        continue
                self.asking.remove(q)
                self._run(q, need)
                again = True
                break

    def _watch(self, every=600):
        if self._poll is None or self._poll <= self.now:
            self._poll = self.now + every
            self._push(self._poll, 'poll')

    # ---- starts ----
    def step_name(self, q):
        """The step name the scheduler's slot count would see (quest_runner state -> scheduler.slot_step)."""
        at = q['at']
        if at == 'confirm' and self.era.get('confirm_holds'):
            return 'deploy'
        if self.era.get('blocked_holds'):
            return {'final': 'final-cmd', 'close': 'post', 'deploy-tests': 'deploy', 'retest': 'test', 'silent': 'review'}.get(at, at)
        if at in ('deploy', 'deploy-tests') and q in self.asking and (not self._deploy_blocked() or self.o['confirm_frees']):
            return 'blocked'                              # waiting for the deploy lock only: gives its slot back
        if at in ('build', 'plan') and q in self.asking and q.get('begun_run'):
            return 'blocked'                              # waiting for quota
        return {'final': 'final-cmd', 'close': 'post', 'deploy-tests': 'deploy', 'retest': 'test', 'silent': 'review'}.get(at, at)

    def board(self):
        """The cards a start rule can look at: waiting, on the way, and what a waiting card waits for."""
        deps = {a for q in self.waiting for a in q['card'].get('after') or ()}
        return [q for q in self.quests if q['state'] in ('queued', 'running', 'merged', 'mother') or q['id'] in deps]

    def _occupied(self):
        return {q['card'].get('chain') or q['id'] for q in self.quests if q['state'] in ('running', 'merged') and q['at']
                and self.step_name(q) not in ('blocked', 'confirm', 'children', 'final-cmd')}

    def _could(self, cands):
        """Drop the cards the slot limit refuses anyway (only a shortcut: the rules decide on the rest)."""
        ids = {r.id for r in getattr(self.pick, 'rules', ())}
        if not {'slots', 'live_wip'} <= ids or 'wip_live' not in self.cfg:
            return cands
        occ, cap = self._occupied(), max(self.cfg['wip_live'], self.cfg.get('wip', 2))
        extra = self.cfg.get('p0_extra_slots', 1)
        return [q for q in cands if len(occ) < cap + (extra if q['priority'] == 'P0' else 0) or q['card'].get('chain') in occ]

    def _signature(self, cands):
        kind = lambda s: 0 if s in ('build', 'plan') else 1 if s in ('blocked', 'confirm', 'children', 'final-cmd') else 2
        return (tuple(q['n'] for q in cands), tuple((q['n'], q['state'], kind(self.step_name(q)) if q['state'] in ('running', 'merged') else 3)
                                                    for q in self.quests if q['state'] not in ('none', 'queued')))

    def _start(self):
        while self.waiting:
            if self._quiet_now():
                return self._watch(300)
            cands = self.waiting
            if self.acc:
                cands = [q for q in cands if q['vendor'] != 'claude' or self.acc.ok(q['q']['grade'], self.t0 + self.now)]
                if len(cands) < len(self.waiting):
                    self._watch()
            cands = self._could(cands)
            sig = self._signature(cands)                  # same board, same candidates, already refused: do not ask the rules again
            q = self.pick(cands, self.now) if cands and sig != self._refused else None
            if q is None:
                self._refused = sig
                return
            wait = self.last_start + TICK - self.now
            if wait > 0 and self.o['overheads']:
                return self._push(self.now + wait, 'poll')
            self.last_start = self.now
            self.waiting.remove(q)
            q.setdefault('start', self.now)
            q['starts'] = q.get('starts', 0) + 1
            q['state'], q['start_now'] = 'running', self.now
            self._enter(q)

    def run(self):
        end = self.t1 - self.t0
        for i, h in enumerate(self.history):
            if h['ts'] <= self.t0:
                self._rules(h)
            else:
                heapq.heappush(self.heap, (h['ts'] - self.t0, -len(self.history) + i, 'rules', i))
        for q in self.quests:
            begun = q['q']['begun']
            if begun:
                q['start'], q['starts'], q['begun_run'] = q['q']['started_ts'] - self.t0, 1, True
                q['state'] = 'merged' if begun == 'merged' else 'running'
                if q['q'].get('under_way') and q['steps'][0][0] == q['q']['steps'][0][0]:
                    q['asked'] = 0                        # in the middle of this step: it has its test slot and the main lock already
                    self._run(q, self._need(q))
                else:
                    self._push(0, 'go', q)
            else:
                self._push(q['arrival'] - self.t0, 'arrive', q)
        while self.heap and self.heap[0][0] < end:
            t, _, kind, n = heapq.heappop(self.heap)
            self._account(t)
            self.now, q = t, self.quests[n] if n >= 0 and kind != 'rules' else None
            if kind == 'rules':
                self._rules(self.history[n])
            if kind == 'arrive':
                q['state'] = 'queued'
                self.waiting.append(q)
            elif kind == 'go':
                self._enter(q)
            elif kind == 'end':
                q['begun_run'] = True
                self._end(q)
            elif kind in ('back', 'answer'):
                self.unconfirmed.discard(q['id'])
                q['pos'] += 1
                if kind == 'back' and not self.o['resume_free']:
                    q['state'] = 'queued'
                    self.waiting.append(q)
                else:
                    q['state'] = 'merged' if q.get('merged') is not None and kind == 'answer' else 'running'
                    self._enter(q)
            self._grant()
            self._start()
            self._grant()
        self._account(end)
        return self.result()

    def _account(self, t):
        dt = t - self.now
        if dt <= 0:
            return
        self.live_s += len(self._occupied()) * dt
        self.slot_s += self.caps['test'] * dt
        self.stuck_s += dt * sum(1 for q in self.asking if q['at'] in ('deploy', 'deploy-tests') and self.step_name(q) != 'blocked')

    def result(self):
        rows = [{'id': q['id'], 'eligible': q['q']['eligible_ts'], 'start': None if q.get('start') is None else self.t0 + q['start'],
                 'merged': None if q.get('merged') is None else self.t0 + q['merged'], 'merges': q.get('merges', []),
                 'done': None if q.get('done') is None or q['q'].get('end') == 'dropped' else self.t0 + q['done']} for q in self.quests]
        span = self.t1 - self.t0
        return {'rows': rows, 'live_mean': round(self.live_s / span, 3), 'test_busy': round(self.busy['test'] / self.slot_s, 3),
                'stuck_at_deploy_h': round(self.stuck_s / HOUR, 2), 'wait_h': {k: round(v / HOUR, 1) for k, v in sorted(self.wait.items())}}
