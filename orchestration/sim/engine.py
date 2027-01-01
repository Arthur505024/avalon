#!/usr/bin/env python3
"""Rule-sim start decision (step 4/7): the engine's start rules (rules/start.py) with a layered config (rules/layers.py).

  pick = Engine(config); core.simulate(deck, pick=pick)       # core binds the sim, pick(cands, now) runs the rules

config: a dict or a path to a JSON file, all keys optional:
  {"scheduler": {...},                 # scheduler.json-shaped cfg the rules read (wip, drain_at, live_grades…, rules.edition)
   "layers": {"default": layer|path, "edition_dir": dir, "tuned": layer|path, "environment": layer|path},
   "off": [rule id…],                  # dropped after loading (on top of SIM_OFF), core rules too (it is a sim)
   "psi": {"cpu": 0, "mem": 0}, "waste": {"left_pct": 20, "within_s": 7200},
   "max_parallel": {vendor: n}, "cores": n}  # sim resource caps (Engine.caps): model slots per vendor
                                       # (policy.json max_parallel), test slots = cfg cpu_slots, 'auto' = cores - 1
A layer is {"rules": [{"id", "enabled"?, "params"?}], "order"?}. default falls back to rules/default.json (shipped);
tuned and environment fall back to empty: a sim never reads the state dir or environments.json, and never writes
the hold / dual-run logs (decisions stay in memory: Engine.decisions, Engine.holds).
Off by default: quota_gate and model_quota (they read the live roster / model matrix; the sim quota feeds quota_ok).

Snapshot at each decision: quests (deck card + state: queued / running / live / parked), running, steps, tasks, busy,
unmerged_count (unmerged branches: running quests not yet at deploy + queued quests that already started, i.e.
rescued parks whose branch is still there; the drain rule counts the same), now = data_at = t0 + sim time, quota_ok / quota_waste from the sim quota,
psi from config, then deck, else 0, taipei_hm (UTC+8). Cards without contract / brief get passing ones; missing grade = simple;
missing allowed = the files the run really changed (so overlap holds bind). A quest at its deploy step is 'merged': it
still takes a live WIP slot (live_wip) but not a decide slot (slots), as on the board.
"""
import json, os, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
ORCH = os.path.dirname(HERE)
for _p in (HERE, ORCH):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import rules  # noqa: E402
from rules import layers, start  # noqa: E402

SIM_OFF = ('quota_gate', 'model_quota')
PASS_CONTRACT = {'done_when': 'sim', 'allowed_paths': ['sim/'], 'verify': 'sim'}
PASS_BRIEF = {'what': 'sim', 'see': 'sim'}
CAPACITY = ('slots', 'live_wip', 'drain', 'p3', 'live_priority')   # depend only on the sim state and the card's priority


def load_config(config):
    if isinstance(config, str):
        with open(config) as f:
            config = json.load(f)
    return dict(config or {})


def _layer(v):
    if isinstance(v, str):
        with open(v) as f:
            v = json.load(f)
    return v if v else {'rules': []}            # never empty: layers.load would fall back to the live file


def build(config=None):
    """→ {'rules', 'specs', 'cfg', 'off', 'policy_hash', 'notes', 'refused'} without touching live state."""
    c = load_config(config)
    ly = c.get('layers') or {}
    loaded = layers.load(c.get('scheduler') or {},
                         default_path=_layer(ly['default']) if 'default' in ly else None,
                         edition_dir=ly.get('edition_dir'),
                         tuned_path=_layer(ly.get('tuned')),
                         env_path={'rules': _layer(ly.get('environment'))})
    off = set(SIM_OFF) | set(c.get('off') or ())
    rs = [r for r in start.start_rules(loaded['specs']) if r.id not in off]
    return {'rules': rs, 'specs': loaded['specs'], 'cfg': c.get('scheduler') or {}, 'off': sorted(off),
            'policy_hash': rules.policy_hash(rs), 'notes': loaded['notes'], 'refused': loaded['refused']}


def card(q):
    d = dict(q.get('card') or {})
    d.update(id=q['id'], priority=q['priority'] if q['priority'] in ('P0', 'P1', 'P2', 'P3') else d.get('priority'))
    d.setdefault('grade', 'simple')
    d['allowed'] = d.get('allowed') or list(d.get('files') or [])
    d['contract'] = d.get('contract') or dict(PASS_CONTRACT)
    d['brief'] = d.get('brief') or dict(PASS_BRIEF)
    return d


def state(q):
    if 'state' in q:                            # pipe.PipeSim keeps the scheduler's own state names
        return {'none': 'unborn', 'mother': 'children'}.get(q['state'], q['state'])
    if 'start' not in q:
        return 'queued'
    if 'end' not in q:
        return 'merged' if q['pos'] < len(q['steps']) and q['steps'][q['pos']][0] == 'deploy' else 'running'
    return 'live' if q.get('result') == 'done' else 'parked'


class Engine:
    def __init__(self, config=None):
        self.c = load_config(config)
        b = build(self.c)
        self.rules, self.cfg, self.policy_hash = b['rules'], b['cfg'], b['policy_hash']
        self.sim, self.decisions, self.holds = None, [], {}
        cpu, cores = self.cfg.get('cpu_slots', 'auto'), self.c.get('cores') or os.cpu_count() or 2
        self.caps = {'test': cpu if isinstance(cpu, int) and cpu > 0 else max(1, cores - 1),
                     'model:*': max((self.c.get('max_parallel') or {'': 1}).values()),
                     **{'model:' + v: n for v, n in (self.c.get('max_parallel') or {}).items()}}

    def bind(self, sim):
        self.sim = sim
        # a quest's card never changes during a run, and most quests keep their state between two decisions:
        # build each once (rebuilding all of them at every decision was most of the simulation's time)
        self._cards = {q['id']: card(q) for q in sim.quests}
        self._entry = {}

    def snapshot(self, now):
        s = self.sim
        abs_now = s.t0 + now
        qs = s.board() if hasattr(s, 'board') else s.quests     # PipeSim: only the cards a rule can look at
        cards = {q['id']: self._cards[q['id']] for q in qs} if qs is not s.quests else self._cards
        states = {q['id']: state(q) for q in qs}
        for k in states.items():
            if k not in self._entry:
                self._entry[k] = {**cards[k[0]], 'state': k[1]}
        quests = [self._entry[k] for k in states.items()]
        running = [q for q in qs if states[q['id']] == 'running']
        name = getattr(s, 'step_name', lambda q: q['steps'][q['pos']][0])
        steps = {q['id']: name(q) for q in qs
                 if states[q['id']] in ('running', 'merged') and q['pos'] < len(q['steps'])}
        vendors = sorted({q['vendor'] or 'unknown' for q in qs})
        ok = {v: (s.quota.ok(v) if s.quota else True) for v in vendors}
        w = self.c.get('waste') or {}
        waste = bool(s.quota) and any(d['cap'] - d['used'] >= w.get('left_pct', 20) and d['reset'] - abs_now <= w.get('within_s', 7200)
                                      for d in s.quota.win.values())
        real_diff = hasattr(s, 'board') and not (self.cfg.get('sim') or {}).get('declared_overlap')   # past scope: only its real diff blocks
        psi = {**(s.deck_meta.get('psi') or {}), **(self.c.get('psi') or {})}
        return {'now': abs_now, 'data_at': abs_now, 'quests': quests, 'tasks': cards, 'ctx_memo': {},
                'running': [{'id': q['id'], 'chain': cards[q['id']].get('chain'),
                             **({'changed': cards[q['id']].get('files') or []} if real_diff else {})} for q in running],
                'busy': [q['id'] for q in running], 'steps': steps,
                'unmerged_count': len(running) + sum(1 for q in s.waiting if q.get('starts')),
                'quota_ok': ok, 'quota_waste': waste,
                'psi_cpu': psi.get('cpu', 0), 'psi_mem': psi.get('mem', 0),
                'taipei_hm': time.strftime('%H:%M', time.gmtime(abs_now + 8 * 3600))}

    def __call__(self, candidates, now):
        """Every candidate in FIFO-priority order through the rules; the first one allowed starts."""
        if not candidates:
            return None
        snap = self.snapshot(now)
        by_id = {c['id']: c for c in snap['quests']}
        order = sorted(candidates, key=lambda q: (_prio(q['priority']), q['arrival'], q['n']))
        full = {}                               # capacity denials hold for every chainless card of that priority
        for q in order:
            c = by_id[q['id']]
            if not c.get('chain') and c.get('priority') in full:
                self.holds[q['id']] = full[c.get('priority')]
                continue
            r = rules.evaluate(self.rules, snap, c, self.cfg)
            if r['decision'] == rules.DENY and r['rule_id'] in CAPACITY and not c.get('chain'):
                full[c.get('priority')] = r['rule_id']
            self.decisions.append({'t': round(now, 3), 'id': q['id'], 'decision': r['decision'],
                                   'rule_id': r['rule_id'], 'detail': r['detail']})
            if r['decision'] != rules.DENY:
                self.holds.pop(q['id'], None)
                return q
            self.holds[q['id']] = r['rule_id']
        return None


def _prio(p):                                   # same order as core.fifo_priority
    if isinstance(p, str) and p[:1].upper() == 'P' and p[1:].isdigit():
        return int(p[1:])
    return p if isinstance(p, int) and not isinstance(p, bool) else 99
