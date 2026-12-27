"""CI state of a pushed commit. The test step asks through github.poll once a tick; only success and failure are test results.
Not in ADAPTERS: unknown platforms still use plain git through forge.get, and the landed_state fallback of a merge stays the same.
A run that never started also carries refused: 'no_jobs' (startup_failure, or github.py found none) or 'no_runner' (no job got a machine).
source.ci(sha) returns one run or a list, in the form of a GitHub workflow run.
Finished = status is completed and conclusion is not None; otherwise it is queued or running.
Only success and failure are results of this card's tests. Names of failed tests are added only if the source has failed_tests."""

STATES = ('queued', 'running', 'success', 'failure', 'cancelled', 'timed_out')
VERDICTS = frozenset(('success', 'failure'))

# GitHub conclusion -> state. neutral, skipped and stale are not a success: they count as cancelled (environment, not a verdict on tests).
# One that is not listed is no success either
CONCLUSIONS = {
    'success': 'success',
    'failure': 'failure',
    'startup_failure': 'timed_out',
    'timed_out': 'timed_out',
    'cancelled': 'cancelled',
    'action_required': 'cancelled',
    'neutral': 'cancelled',
    'skipped': 'cancelled',
    'stale': 'cancelled',
}
QUEUED = frozenset(('queued', 'waiting', 'requested', 'pending'))


def _names(run):
    raw = run.get('failed_tests')
    if not isinstance(raw, (list, tuple)):
        return []
    return [n for n in raw if isinstance(n, str) and n]


def from_run(run):
    """One run -> {state, verdict}, with failed_tests if it failed and the source knows them. No run = queued."""
    if not isinstance(run, dict):
        return {'state': 'queued', 'verdict': None}
    status, conclusion, refused = run.get('status'), run.get('conclusion'), False
    if status != 'completed' or conclusion is None:
        state = 'queued' if status in QUEUED or status is None else 'running'
    elif refused := run.get('refused') or conclusion == 'startup_failure' and 'no_jobs':
        state = 'timed_out'
    else:
        state = CONCLUSIONS.get(conclusion, 'cancelled')
    out = {'state': state, 'verdict': state if state in VERDICTS else None}
    if refused:
        out['refused'] = refused
    if state == 'failure' and (names := _names(run)):
        out['failed_tests'] = names
    if state == 'success' and isinstance(run.get('skipped'), int):
        out['skipped'] = run['skipped']
    return out


def commit_ci(source, sha):
    """The first run of this commit (the source sorts newest first). Another head_sha is skipped; none left = queued."""
    raw = source.ci(sha)
    runs = [raw] if isinstance(raw, dict) else raw if isinstance(raw, (list, tuple)) else ()
    for run in runs:
        if isinstance(run, dict) and run.get('head_sha') in (None, sha):
            return from_run(run)
    return from_run(None)
