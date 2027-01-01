"""Who stands in and who does a fix round. Moved out of quest_runner; write names of the runner as R.<name>, no from-import.
Tests patch quest_runner (_roster, _exhausted_until, _GateOk): calls here use R.<name> too."""
import re

import quest_runner as R

# The normal usage limit as dispatch who writes it to the roster (5h quota used, 90%). Fixed text; WHY_EN in skills/dispatch/dispatch matches it too
USAGE_BLOCK = re.compile(r'^\S+ 額度已用 \S+%$')


def _not_dispatchable(vendor, now=None):
    """Paused, not installed or not signed in -> the reason. No field ready, or no roster = not known, does not block.
    Too much usage also sets ready to false, but that is a normal floor and does not count here (it neither stops nor moves a fix round).
    A pause counts only while exhausted.json has it: the roster can still name one that is over. That text hides a check after sign-in, so ask it."""
    try:
        if until := R._exhausted_until(vendor, now):
            return f'{vendor} is not dispatchable now: paused by dispatch until {R._taipei(until)} after a quota-exhausted error'
    except Exception:
        pass
    try:
        roster = R._roster()
        if not isinstance(roster, dict):
            return None
        import model_matrix
        if why := (model_matrix.connections(roster)[1] or {}).get(vendor):
            return f'{vendor} is {why}'
        x = next((a for a in roster.get('agents') or [] if isinstance(a, dict) and a.get('agent') == vendor), None)
        if isinstance(x, dict) and x.get('ready') is False and not USAGE_BLOCK.match(x.get('why_not') or ''):
            import decide
            if decide.PAUSE_BLOCK.match(x.get('why_not') or ''):
                return None if decide.verified_ok(vendor) else f'{vendor} is not dispatchable now: {decide.verified_why(vendor)}'
            return f'{vendor} is not dispatchable now: {x.get("why_not") or "not ready"}'
    except Exception:
        return None
    return None


def _fixed_reserve_short(vendor, st, task, cfg, now=None):
    """Why the fixed weekly reserve stops this vendor, or why it takes no jobs now (paused, not signed in); else None.
    No quota reading (a node has no roster) does not stop it here: the main window gate decides, else cards on a node would wait for ever.
    Other floors (the 5h usage limit too) do not stop it here."""
    try:
        if why := _not_dispatchable(vendor, now):
            return why
        import decide
        if not decide.fixed_floor(vendor, now or R.time.time(), cfg):
            return None
        # Reasons to take no jobs were asked above; ready: false now means only the usage limit. Without it the fixed reserve itself shows
        roster = R._roster()
        if isinstance(roster, dict):
            roster = dict(roster, agents=[{k: v for k, v in a.items() if k != 'ready'} if isinstance(a, dict) else a
                                          for a in roster.get('agents') or []])
        g = decide.gate(vendor, 'week', st.get('grade') or task.get('grade') or 'dev', now=now or R.time.time(), cfg=cfg, roster=roster)
        return g['reason'] if not g['ok'] and g.get('fixed_until') and g.get('left') is not None else None
    except Exception as e:                      # do not let a build use the reserve because of an error
        return f'fixed reserve check failed for {vendor}: {type(e).__name__}: {e}'


def _hold_event(why):
    """History entries of the fixed reserve stay fixed-reserve; paused and not signed in use not-dispatchable."""
    text = why or ''
    if 'not dispatchable' in text or text.endswith('not signed in') or text.endswith('not installed'):
        return 'not-dispatchable'
    return 'fixed-reserve'


class _GateOk:
    """quota_ok for _repick_build: get(vendor) = its 5h and weekly gates (fixed reserve too) pass and it takes jobs now."""
    def __init__(self, st, task, cfg, now):
        self.args = (st, task, cfg, now or R.time.time())

    def get(self, v):
        st, task, cfg, now = self.args
        try:
            import decide
            if _not_dispatchable(v, now):       # paused, not signed in, not ready: it would be refused too; no going back and forth
                return False
            grade = st.get('grade') or task.get('grade') or 'dev'
            roster = R._roster()
            return all(decide.gate(v, w, grade, now=now, cfg=cfg, roster=roster)['ok'] for w in ('5h', 'week'))
        except Exception:
            return False


def dispatch_pause(vendor, now):
    """dispatch has paused it -> (reason, no expired window), else None. The roster can be 10 minutes late, and ask refuses all that time."""
    try:
        until = R._exhausted_until(vendor, now)
    except Exception:
        return None
    if not until:
        return None
    return [f'{vendor} is not dispatchable now: paused by dispatch until {R._taipei(until)} after a quota-exhausted error'], []


def _stand_in_sticks(task):
    """A stand-in stays only if the stored card names no builder. named comes with the start copy: tick set crew_by to scheduler before start."""
    by = (task.get('contract') or {}).get('crew_by')
    return isinstance(by, dict) and by.get('by') == 'scheduler' and not by.get('named')


def card_for_start(task, fb):
    """The copy of the card for this start; the stored card stays the same. fb is (vendor, model, reason); without it the card itself.
    If the stored card names a builder, named says so: the stand-in is for this round, the next one goes back to that builder."""
    if not fb:
        return task
    mark = {'by': 'scheduler', 'why': fb[2] if len(fb) > 2 else ''}
    if named := R.owner_crew(task)[1]:
        mark['named'] = named
    return dict(task, contract=dict(task.get('contract') or {}, crew=list(fb[:2]), crew_by=mark))
