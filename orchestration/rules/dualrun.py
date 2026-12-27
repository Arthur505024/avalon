"""Dual run: scheduler.tick decides with decide / live_gate / quota_gate, and the rule engine judges the same queued cards in the same tick.
Where they differ, one line goes to <STATE>/rule-dualrun.jsonl: {ts, card, old_reason, new_reason, rule_id, policy_hash}; reason None = may
start.
A card that the engine denies also goes to rule-holds.jsonl (rules/holds.py): the rules page counts them per rule over 24 hours.
An error of the engine is one line {ts, error} and never disturbs the tick (the caller catches errors as well)."""
import json, os, time

import paths

LOG = 'rule-dualrun.jsonl'
CARD_KEYS = ('id', 'state', 'after', 'excl', 'crew', 'allowed')   # these as decide sees them, the rest as live_gate sees the card
UNKNOWN = ' [unreadable, treated as empty:'


def append(row):
    """One line to <STATE>/rule-dualrun.jsonl. Tests replace this function."""
    path = os.path.join(paths.STATE, LOG)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'a') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')


def _load(cfg):
    """(evaluate, start rules, policy_hash, roster). Params come from the layered settings; the roster is the one quota_gate reads."""
    import decide as dmod
    from rules import evaluate, policy_hash, layers, start
    rules = start.start_rules(layers.load(cfg)['specs'])
    return evaluate, rules, policy_hash(rules), dmod.rjson(os.path.join(paths.STATE, 'roster.json'))


class DualRun:
    def __init__(self, cfg, now, loader=_load):
        self.cfg, self.now, self.loader = cfg, now, loader
        self.ts = time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(now))
        self.seen, self.ctx, self.broken, self.shadow = set(), None, False, None
        try:                                        # scheduler values of the engine layer; the old gates do not see them
            from rules import layers
            self.cfg = layers.overlay(cfg)
        except Exception:
            pass

    def _log(self, row):
        try:
            append({'ts': self.ts, **row})
        except Exception:
            pass

    def _hold(self, row):
        """Log a card the engine denies (rules/holds.py). A failure here does not disturb the tick."""
        try:
            from rules import holds
            holds.append({'ts': self.ts, **row}, self.now)
        except Exception:
            pass

    def _shadow(self, method, *args):
        """Let the proposals in their shadow period judge the same card (rules/shadow.py). Their errors stay with them."""
        try:
            if self.shadow is None:
                from rules import shadow
                self.shadow = shadow.Shadow(self.cfg, self.ts)
            getattr(self.shadow, method)(*args)
        except Exception:
            pass

    def finish(self):
        """End of the tick: count it for the shadow periods and write the differences."""
        self._shadow('finish')

    def policy_hash(self):
        """Hash of the start rules in force, loaded once per tick; 'unknown' when they cannot be loaded."""
        try:
            if self.ctx is None:
                self.ctx = self.loader(self.cfg)
            return self.ctx[2]
        except Exception:
            self.broken = self.ctx is None
            return 'unknown'

    def card(self, snap, quest, task, old, busy=(), steps=None, tasks=None):
        """Compare one card. old = the reason the old gates gave (None = it starts). Only the first call per card and tick counts."""
        qid = (quest or {}).get('id')
        if self.broken or qid in self.seen:
            return
        self.seen.add(qid)
        try:
            if self.ctx is None:
                self.ctx = self.loader(self.cfg)
            evaluate, rules, ph, roster = self.ctx
            card = dict(task or {}, **{k: quest.get(k) for k in CARD_KEYS})
            esnap = dict(snap, busy=list(busy), steps=steps if steps is not None else snap.get('steps') or {},
                         tasks=tasks or {}, roster=roster)
            new = evaluate(rules, esnap, card, self.cfg)
            why = None if new['decision'] == 'allow' else new['detail']
            self._shadow('card', esnap, card, qid, why)
            if why is not None:
                self._hold({'card': qid, 'rule_id': new['rule_id'], 'reason': why})
            if why != old:
                self._log({'card': qid, 'old_reason': old, 'new_reason': why, 'rule_id': new['rule_id'], 'policy_hash': ph})
        except Exception as e:
            self.broken = self.ctx is None          # not loadable: no second try in this tick, one line in the log
            self._log({'card': qid, 'error': f'{type(e).__name__}: {e}'})

    def decided(self, snap, d, tasks, busy=(), steps=None):
        """One result of decide: compare the queued cards it judged (of a chain, only the first). The card it starts is compared later in card(),
        after the live and quota gates. When the whole tick is a noop (old quota readings, quiet hours), that reason counts for every card."""
        import scheduler
        if d['action'] not in ('start', 'noop'):
            return
        queued = [q for q in snap.get('quests') or [] if q.get('state') == 'queued' and not q.get('paused')]
        hm = snap.get('taipei_hm') or ''
        batch = d['action'] == 'noop' and (not d['skipped'] or bool(hm and scheduler.in_quiet(hm)))
        base = d['reason'].split(UNKNOWN)[0]
        for head, _members, _pri, _chain in scheduler._units(queued):
            if head['id'] == d['quest_id']:
                continue
            old = base if batch else d['skipped'].get(head['id'])
            if old is not None:
                self.card(snap, head, tasks.get(head['id']), old, busy, steps, tasks)
