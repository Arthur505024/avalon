"""Running cards that something outside blocks: a broken main, the deploy lock, quiet hours, a start rule. Used by quest_runner.
While scheduler.tick moves cards, rules/resume.rooms sets quest_runner.OUTSIDE = Outside(snapshot, settings, work list). Not set: no check.
See docs/blocked-queue.md."""
import contextlib, os, re, sys

import wt_git
from rules import DENY, evaluate

RUN_RULES = ('trading_window', 'post_merge')   # start rules that also apply to running cards; the setting run_rules replaces them

ALL_DAY = ('00:00', '24:00')     # unreadable quiet hours mean: start nothing all day. Not: no quiet hours


def _env_rules():
    """Rules of the environment settings, from the file that layers.env_source picks."""
    from jsonio import rjson
    from rules import layers
    src = layers.env_source()
    data = rjson(src) if src else None
    layer = data.get('rules') if isinstance(data, dict) else None
    rules = layer.get('rules') if isinstance(layer, dict) else None
    return rules if isinstance(rules, list) else []


def quiet_window():
    """Quiet hours (start, end): from the trading_window rule in environments.json only. None when that rule is missing or off."""
    rule = {k: v for r in _env_rules() if r.get('id') == 'trading_window' for k, v in r.items()}
    if not rule or rule.get('enabled') is False:
        return None
    w = (rule.get('params') or {}).get('window')
    if isinstance(w, list) and len(w) == 2 and all(isinstance(x, str) and re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', x) for x in w):
        return tuple(w)
    print(f'environments.json: trading_window needs params.window ["HH:MM", "HH:MM"], got {w!r}; no new work until fixed', file=sys.stderr)
    return ALL_DAY


class Outside:
    def __init__(self, snap, cfg, tasks, specs=None):
        self.snap, self.cfg, self.tasks, self.specs = snap or {}, cfg or {}, tasks or {}, specs

    def red(self, qid=None):
        """What is broken on main: {test id: when its card was opened}, from the open P0 cards of quest_runner.open_test_card ('pre-existing').
        Not counted: cards of another project than qid's, qid itself, and cards that are merged already. Their fix is on main, so nobody has to wait for their deploy."""
        out, proj = {}, lambda t: t.get('project') or 'core'  # noqa: E731
        for t in self.tasks.values():
            if t.get('test_fix') and proj(t) == proj(self.tasks.get(qid) or {}) and t.get('priority') == 'P0' and t.get('status') != 'done' and t.get('id') != qid \
                    and not self._merged(t.get('id')):
                for tid in str(t['test_fix']).split():
                    out.setdefault(tid, int(t.get('added') or 0))
        return out

    @staticmethod
    def _merged(qid):
        """Is this fix merged (and not parked)? A record that cannot be read counts as not merged."""
        with contextlib.suppress(Exception):
            import quest_runner
            st = quest_runner.load(qid) or {}
            return bool(st.get('merge_sha')) and st.get('step') not in (*quest_runner.PRE_MERGE, 'parked')
        return False

    def _specs(self):
        if self.specs is None:
            self.specs = []
            with contextlib.suppress(Exception):
                from rules import layers
                self.specs = layers.load(self.cfg)['specs']
        return self.specs

    def hold(self, st, task):
        """Before the next step of a card: quiet hours -> quiet_window; a start rule (run_rules) says no -> start_denied.
        The hours come from quiet_window(), as in decide, and not from the layered trading_window rule: two sources could differ.
        Returns (code, params, reason) or None."""
        import scheduler
        from rules import start
        hm = self.snap.get('taipei_hm') or ''
        q = scheduler.quiet_window() if hm else None
        if q and scheduler.in_quiet(hm, q):
            return 'quiet_window', {'until': q[1]}, f'Taipei {hm} is inside the {q[0]}–{q[1]} trading window'
        ids = self.cfg.get('run_rules', RUN_RULES)
        rules = [r for r in start.start_rules(self._specs()) if r.id in ids and r.id != 'trading_window']
        r = evaluate(rules, self.snap, task or {}, self.cfg)
        if r['decision'] != DENY:
            return None
        why = r.get('detail') or r.get('reason_code') or r['rule_id']
        return 'start_denied', {'rule_id': r['rule_id']}, why


# Helpers of quest_runner. They read its attributes at each call, so that tests can replace them
def _qr():
    import quest_runner
    return quest_runner


def main_red(st, text):
    """All failures are known on main, none is the card's own: params of main_red, {since: oldest card, tests: those it hit}. Else None."""
    qr = _qr()
    tids = qr._blocking(st, text) if qr.OUTSIDE is not None else None
    red = qr.OUTSIDE.red(st['id']) if tids else {}
    if tids and not qr._own_tests(st, tids) and all(t in red for t in tids):
        return {'since': min(red[t] for t in tids), 'tests': sorted(set(tids))}
    return None


def still_out(st, task, code, now):
    """The reason while the outside block lasts, None when it is over. Another outside reason replaces the code."""
    qr = _qr()
    if code == 'main_red':
        red = qr.OUTSIDE.red(st['id']) if qr.OUTSIDE is not None else {}
        hit = ((st.get('blocked_by') or {}).get('params') or {}).get('tests')
        left = sorted(t for t in red if not hit or t in hit)      # wait only for the tests this card ran into
        return f'main is red ({" ".join(left)[:200]}); waiting for the P0 test fix' if left else None
    if code == 'deploy_lock':
        return (qr._deploy_wait(st) or (None, None))[1]      # the same question as in the deploy step
    o = qr._outside(st, task)
    if o and o[0] != code or o and o[1] != (st.get('blocked_by') or {}).get('params'):
        from rules import blocked
        blocked.mark(st, o[0], o[1], now)
    return o[2] if o else None


def merge_main(st, head, why=''):
    """Merge main (head) into the work copy: (fork point, commits behind, ok?, conflicts, git result). None when up to date. A conflict is undone."""
    qr = _qr()
    fork = (qr._rgit(st, 'merge-base', head, f'avalon/{st["wt"]}') or '').strip() if head else ''
    if not fork or fork == head:
        return None
    n = (qr._rgit(st, 'rev-list', '--count', f'{fork}..{head}') or '').strip() or '?'
    wt = qr._wt_path(st)
    mr = wt_git.run(wt, 'merge', '--no-edit', '-m', f'sync main into avalon/{st["wt"]}{why}', head,
                    conf=qr.GIT_ID, runner=qr.run, errors='replace', timeout=60)
    ok = mr.returncode == 0
    conflicts = [] if ok else (qr._git('diff', '--name-only', '--diff-filter=U', cwd=wt) or '').split()
    if not ok:
        qr._git('merge', '--abort', cwd=wt)
    return fork, n, ok, conflicts, mr


def sync_main(st, now):
    """main works again. Merge it into the branch before the tests, or the branch lacks the fix and fails for something that is not its fault.
    Up to date: None. Conflict: park, since the merge would conflict too. 'refreshed' is not set, so a card without a review still gets one."""
    qr = _qr()
    head = qr.main_head(st)
    if not (m := merge_main(st, head, ' after main turned green')):
        return None
    fork, n, ok, conflicts, mr = m
    if not ok:
        return qr.park(st, f'merge failed: syncing main into the branch after main turned green conflicts in {", ".join(conflicts) or "unknown files"}'
                       + ('' if conflicts else f' (git: {qr._git_why(mr)})'), now)
    qr._note(st, 'sync-main', f'{fork[:12]} -> {head[:12]} ({n} commit(s)); main_red cleared', now)
    return None
