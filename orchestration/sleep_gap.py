"""A Mac sleeps, and the limits of the steps go by the clock: after an hour of sleep every running step looks an hour too old. So a step keeps
the computer from idle sleep (awake), and the first round after a gap moves the start times of the running steps forward by it (tick).
A closed lid still sleeps. All of it is for macOS only: on another system no function reads or writes a file.

The gap runs from the last round: updated_at of quest-board.json, or the time in <STATE>/sleep-gap.json when that is newer. That file is
written after a gap was given back, so that a round which fails before its board does not give it twice, and by every round that
scheduler.off stops ({at, gaps}): such a pause does not count, but a sleep during it is kept in `gaps` for the next real round.

A gap gives back one round less than its length, because the computer may have been awake for that long before it slept or after it woke.
A step that has ended may need just that minute to have been in time: the runner allows it on top of the limit (slack)."""
import contextlib, fcntl, os, sys

import paths
from jsonio import rjson, wjson

GAP_S = 5 * 60                                  # so long without a round: the computer slept, or nothing started the scheduler
ROUND_S = 60                                    # the time between two rounds (install.sh)


def awake(sh, slot=None):
    """The shell line of a step, with caffeinate beside it: no idle sleep until this shell ends. It does not hold the test slot (slot = fd).
    Without caffeinate the shell only notes that in /dev/null and goes on."""
    if not paths.on_mac():
        return sh
    return f'caffeinate -i -w $$ </dev/null >/dev/null 2>&1{"" if slot is None else f" {slot}>&-"} & {sh}'


def _file():
    return os.path.join(paths.STATE, 'sleep-gap.json')


def _num(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else 0


def _gaps(now):
    """The times without a round that no step got back yet, oldest first: [[last round before it, first round after it]].
    A clock that was set back gives none."""
    note, board = (d if isinstance(d, dict) else {} for d in map(rjson, (_file(), os.path.join(paths.STATE, 'quest-board.json'))))
    last, kept = max(_num(note.get('at')), _num(board.get('updated_at'))), note.get('gaps')
    gaps = [g for g in (kept if isinstance(kept, list) else []) if isinstance(g, list) and len(g) == 2 and all(map(_num, g))]
    return gaps + ([[last, now]] if last and now - last > GAP_S else [])


def _lost(gaps):
    return sum(b - a - ROUND_S for a, b in gaps)


def paused(now):
    """A round that scheduler.off stopped: note its time. Returns the actions of that round (none)."""
    if paths.on_mac():
        with contextlib.suppress(OSError), open(os.path.join(paths.STATE, 'scheduler.lock'), 'a') as lk:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)      # a round that still runs reads and writes the same file
            wjson(_file(), {'at': now, 'gaps': _gaps(now)})
    return []


def _move(run, gaps, now, alive):
    """Move the start of a step, and the last output of a review, forward: never past now, nor past the end of a step that ended after a gap;
    a gap after its end is not its own. alive(run): does its process still run? False: nothing runs, or it had ended before the first gap."""
    if not (run.get('pid') and _num(run.get('step_started'))):
        return False
    end, more, dead = now, 0, not alive(run)        # asked before the exit code is looked for: a step may end in between
    with contextlib.suppress(OSError):
        end, dead = min(now, os.path.getmtime(f'{run.get("log")}.rc')), False
        gaps = [g for g in gaps if g[0] + ROUND_S < end]
        if not gaps:
            return False
        more = ROUND_S * len(gaps)
    lost = _lost(gaps)
    run['step_started'] = max(run['step_started'], int(min(run['step_started'] + lost, end)))
    if run.get('review_seen'):
        size, at = run['review_seen']
        run['review_seen'] = [size, max(at, int(min(at + lost, end)))]
    if dead:                                    # gone without an exit code, nobody knows when: 'died', at no limit a 'timeout'
        more = now - run['step_started']
    run['gap_slack'] = [run['step_started'], more]
    return True


def slack(run):
    """Seconds that quest_runner.poll allows on top of the limit. The note names the start it was made for, so the next step has none."""
    start, s = run.get('gap_slack') or (None, 0)
    return s if start is not None and start == run.get('step_started') else 0


def tick(now):
    """At the start of a round, under its lock and before any poll: give the running steps the gap back, once. Returns the action for the log."""
    if not paths.on_mac():
        return []
    gaps = _gaps(now)
    if not gaps:
        return []
    import quest_runner, recheck, site_restart
    alive = lambda run: quest_runner._alive(quest_runner.run_pid(run))
    moved = 0
    for qid in quest_runner.active():
        try:
            if (st := quest_runner.load(qid)) and _move(st, gaps, now, alive):
                quest_runner.save(st)
                moved += 1
        except Exception as e:                  # one broken card must not stop the round
            print(f'sleep gap: {qid} keeps its old start time: {type(e).__name__}: {e}', file=sys.stderr)
    try:                                        # the late second review has the same limit
        q = recheck._load()
        if q['running'] and _move(q['running'], gaps, now, alive):
            recheck._save(q)
            moved += 1
    except Exception as e:
        print(f'sleep gap: the recheck keeps its old start time: {type(e).__name__}: {e}', file=sys.stderr)
    try:                                        # and so has a restart of the site: a deploy cut off by it is a failed one
        st = rjson(path := site_restart._path(site_restart.KEY))
        if isinstance(st, dict) and _move(st, gaps, now, alive):
            wjson(path, st)
            moved += 1
    except Exception as e:
        print(f'sleep gap: the site restart keeps its old start time: {type(e).__name__}: {e}', file=sys.stderr)
    try:
        wjson(_file(), {'at': now})
    except OSError:                             # a full disk: the gaps of a pause must not be given again each round
        with contextlib.suppress(OSError):
            os.remove(_file())
    return [{'id': None, 'action': 'sleep-gap', 'step': 'resume',
             'reason': f'no round for {_lost(gaps) / 60:.0f} min (the computer slept, or the scheduler did not run); that time does not count for {moved} running step(s)'}]
