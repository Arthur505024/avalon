"""The log of a tick: scheduler-actions.jsonl gets one line per action, also when the tick fails before its end. TickLog is a context manager:
tick gives it the list of actions as soon as there is one, and calls write() at its usual place; when an error comes first, leaving the
context writes what is in the list by then. load_late() imports what a tick needs later, so that a merge or a revert in the main checkout
cannot mix two versions in one tick (2026-12-07 16:45: a merge was undone, and the tick died before it had logged that)."""
import contextlib, importlib, json, sys, time

LATE = ('scheduler', 'site_restart', 'rescue', 'quest_requests', 'goals_plan', 'goals', 'brief', 'post_merge', 'recheck', 'observability',
        'quest_board', 'model_matrix', 'rules.dualrun', 'rules.proposals', 'rules.shadow', 'rules.layers', 'rules.holds')
EXTRA = ('actor', 'why', 'option', 'children')


def load_late():
    """Import the modules in LATE. One that cannot be loaded (an exported engine has no rescue) is left to the place that uses it."""
    for name in LATE:
        with contextlib.suppress(Exception):
            importlib.import_module(name)


class TickLog:
    def __init__(self, path, append):
        self.path, self.append = path, append
        self.acts, self.now, self.dual, self.written = None, None, None, False

    def begin(self, acts, now):
        self.acts, self.now = acts, now             # the list itself: tick goes on adding to it
        return acts

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.write()                                # the error itself goes on

    def _policy_hash(self):
        try:
            return self.dual.policy_hash() if self.dual else 'unknown'
        except Exception:                           # the dual run must never change a tick
            return 'unknown'

    def write(self):
        """Once per tick; later calls do nothing. Never raises."""
        if self.written or self.acts is None:
            return
        self.written = True
        try:
            import quest_runner
            ts, phash = time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(self.now)), self._policy_hash()
            for a in self.acts:
                if a.get('action') in quest_runner.CAUSED_ACTIONS and a.get('cause') not in quest_runner.CAUSES:
                    a['cause'], a['summary'] = quest_runner.failure_cause(a.get('reason'))   # rescues and late reviews get a cause too
                self.append(self.path, {'ts': ts, **{k: a.get(k) for k in ('id', 'action', 'step', 'reason')}, 'policy_hash': phash,
                                        **{k: a[k] for k in EXTRA if a.get(k)},
                                        **({'cause': a['cause'], 'summary': a.get('summary')} if 'cause' in a else {})})
        except Exception as e:
            print(f'action log failed: {type(e).__name__}: {e}', file=sys.stderr)
