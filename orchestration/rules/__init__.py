"""The rule engine: what a rule looks like, an evaluator that stops at the first "deny", and policy_hash.

A rule is an object with an id and params. check(snapshot, card, cfg) returns result(); it is a pure function and changes no state.
"""
import hashlib, json

ALLOW, DENY, ABSTAIN = 'allow', 'deny', 'abstain'
DECISIONS = (ALLOW, DENY, ABSTAIN)
RULE_ERROR = 'rule_error'


def result(rule_id, decision, reason_code='', detail=''):
    """The one form of a result. decision is allow, deny or abstain."""
    if decision not in DECISIONS:
        raise ValueError(f'decision must be one of {DECISIONS}, got {decision!r}')
    return {'rule_id': rule_id, 'decision': decision, 'reason_code': reason_code, 'detail': detail}


class Rule:
    """Base of a rule: override check in a subclass, or pass a function: Rule('id', fn, params).
    fn(snapshot, card, cfg, params) returns result(), None (abstain) or (reason_code, detail) (deny)."""

    def __init__(self, rule_id, fn=None, params=None):
        self.id, self.fn, self.params = rule_id, fn, dict(params or {})

    def check(self, snapshot, card, cfg):
        out = self.fn(snapshot, card, cfg, self.params) if self.fn else None
        if out is None:
            return result(self.id, ABSTAIN)
        if isinstance(out, tuple):
            return result(self.id, DENY, *out)
        return out


def evaluate(rules, snapshot, card, cfg):
    """Run the rules in order and stop at the first deny. Returns that result with a trace of every rule that ran.
    allow and abstain go on; no deny at all = allow. A rule that raises = deny with reason_code rule_error."""
    trace = []
    for rule in rules:
        rid = getattr(rule, 'id', repr(rule))
        try:
            r = rule.check(snapshot, card, cfg)
            if not isinstance(r, dict) or r.get('decision') not in DECISIONS:
                raise TypeError(f'rule returned {r!r}')
        except Exception as e:                 # a broken rule must not let a card through
            r = result(rid, DENY, RULE_ERROR, f'{type(e).__name__}: {e}')
        trace.append(r)
        if r['decision'] == DENY:
            return {**r, 'trace': trace}
    return {**result(None, ALLOW), 'trace': trace}


def policy_hash(rules, n=12):
    """Fingerprint of a rule set: the first n digits of a sha256 over ids, order and params. Any change gives another one."""
    spec = [[getattr(r, 'id', None), getattr(r, 'params', {})] for r in rules]
    blob = json.dumps(spec, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:n]
