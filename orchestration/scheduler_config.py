#!/usr/bin/env python3
"""Read and check scheduler.json, and say for avalon doctor whether the scheduler runs (status).
read: a value of the wrong type, or a file that is not JSON, never ends the tick: the committed value counts, else the default in the code.
The check: every grade (simple, dev, heavy, long and *_plan) needs timeouts_min, and no higher grade less than dev.
The check itself is quest_runner.timeout_problems; the scheduler runs it every tick and logs a new problem as config-warning.
By hand: orchestration/scheduler_config.py [path of scheduler.json]; prints the problems and exits with 1."""
import datetime, json, math, os, shlex, subprocess, sys, time

HERE = os.path.dirname(os.path.realpath(__file__))
HERE in sys.path or sys.path.insert(0, HERE)
import paths, wt_git      # scheduler imports this module: quest_runner and scheduler are imported where they are used

NUM, AUTO, TREE = 'a number', 'a number or "auto"', 'a number, or an object of numbers'
TIME = 'a time with its offset, such as "2030-01-01T00:00+00:00"'
EACH = {'*': NUM}                               # '*' = every other key
# What each key must be. A key that is not here is not checked.
SHAPE = {**dict.fromkeys(('wip', 'wip_live', 'p0_extra_slots', 'drain_at', 'max_rounds', 'p2_per_day', 'p2_cap', 'ttl_p3_days', 'ttl_p2_days',
                          'auto_close_h', 'wait_on_owner_h', 'psi_cpu_max', 'psi_mem_max', 'load_per_cpu_max', 'tick_s', 'undo_s', 'cpu_starve_min',
                          'flap_max', 'flap_window_min', 'remote_lease_s', 'remote_lease_max_s'), NUM),
         **dict.fromkeys(('live_grades', 'live_priorities', 'review_vendors', 'overlap_ignore', 'soft_overlap', 'run_rules'), list),
         'cpu_slots': AUTO, 'quota_gate': bool, 'timeouts_min': EACH, 'rules': {}, 'crew_default': {'*': list}, 'vendor_family': {}, 'hardcode_guard': {},
         'gate': {**dict.fromkeys(('floor_5h', 'floor_5h_ramp_min', 'floor_week', 'min_samples', 'quantile'), NUM), 'est_5h': EACH, 'fresh_s': {'*': TREE},
                  'fixed_floor_week': {'*': {'pct': NUM, 'until': TIME}}},
         'survival': EACH, 'k': {'seed': {'*': TREE}, '*': NUM}, 'recheck': EACH, 'test_duration': EACH,
         'review': {'merge_on': list, 'owner_default_h': NUM}, 'review_cooldown': {'silent_min': TREE, '*': NUM},
         'test_loops': {'inner_max_files': NUM, 'inner_max_s': NUM, 'first_files': list, 'full_suite_paths': list},
         'ladder': {'models': {'*': list}, 'vendors': list, 'max_diff': EACH}}
LATE_S = 300                                    # a round is due every minute


def _time(v):
    try:
        return datetime.datetime.fromisoformat(v).tzinfo is not None
    except (TypeError, ValueError):
        return False


def _fits(v, want):
    if isinstance(want, dict):
        return isinstance(v, dict)
    if isinstance(want, type):
        return isinstance(v, want)
    return (isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            or want == AUTO and v == 'auto' or want == TREE and isinstance(v, dict) or want == TIME and _time(v))


def _repair(cfg, good, shape, at=''):
    """(cfg with each value of the wrong type taken from good, or left out when good has none; what was wrong)"""
    out, bad = {}, []
    for k, v in cfg.items():
        want, name = shape.get(k, shape.get('*')), f'{at}.{k}' if at else k
        if want is None:
            out[k] = v
        elif not _fits(v, want):
            need = {dict: 'an object', list: 'a list', bool: 'true or false'}.get(dict if isinstance(want, dict) else want, want)
            if k in good:
                out[k] = good[k]
            bad.append(f'{name} must be {need} (got {json.dumps(v)[:40]}); using '
                       + (f'the committed value {json.dumps(good[k])[:40]}' if k in good else 'the built-in default'))
        elif isinstance(v, dict):
            out[k], more = _repair(v, good[k] if isinstance(good.get(k), dict) else {}, want if isinstance(want, dict) else {'*': TREE}, name)
            bad += more
        else:
            out[k] = v
    return out, bad


def _object(text):
    cfg = json.loads(text)
    if not isinstance(cfg, dict):
        raise ValueError('the top level must be an object')
    return cfg


def _committed(path):
    """The file as committed (HEAD), without its own wrong values; {} when git has none.
    Asked from the top folder: in a work copy wt_git refuses every folder below it."""
    path = os.path.abspath(path)
    top = os.path.dirname(path)
    while not os.path.lexists(os.path.join(top, '.git')):
        if top == os.path.dirname(top):
            return {}
        top = os.path.dirname(top)
    try:
        r = wt_git.run(top, 'show', f'HEAD:{os.path.relpath(path, top)}', timeout=10)
        return _repair(_object(r.stdout), {}, SHAPE)[0] if r.returncode == 0 else {}
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return {}


def read(path):
    """(settings, what was wrong). git is asked only when something is wrong. Writes nothing."""
    try:
        with open(path, encoding='utf-8') as f:
            cfg = _object(f.read())
    except (OSError, ValueError, RecursionError) as e:
        good = _committed(path)
        return good, [f'the file cannot be read ({e}); using ' + ('the committed file' if good else 'the built-in defaults')]
    out, bad = _repair(cfg, {}, SHAPE)
    return _repair(cfg, _committed(path), SHAPE) if bad else (out, bad)


def _just_installed(now):
    # install.sh creates paths.json on the first install and keeps it when enabling services later.
    try:
        age = now - os.path.getmtime(os.path.expanduser(paths.CONFIG))
    except OSError:
        return False
    return 0 <= age < LATE_S


def _noted(mark):
    """What the last round found in timeouts_min. The check itself is in quest_runner, whose import writes into HOME; doctor writes nothing."""
    try:
        with open(os.path.join(paths.get('STATE'), mark), encoding='utf-8') as f:
            return f.read()
    except OSError:
        return ''


def status(port, now=None):
    """For avalon doctor: (level, detail, next step). port: of the site; a round by hand may deploy, and the deploy asks the site there.
    Every round writes quest-board.json at its end: its age is the sign of life."""
    import site_restart
    now, state = time.time() if now is None else now, paths.get('STATE')
    try:
        with open(os.path.join(state, 'quest-board.json'), encoding='utf-8') as f:
            age = now - json.load(f)['updated_at']
    except (OSError, ValueError, KeyError, TypeError):
        age = None
    last = 'no round has finished yet' if age is None else f'the last round was {int(max(age, 0))} seconds ago' if age < 120 else \
        f'the last round was {int(age // 60)} minutes ago'
    level, step = 'ok', 'Nothing to do; a round runs every minute.'
    off = os.path.join(state, 'scheduler.off')
    if os.path.exists(off):
        level, last, step = 'warn', f'paused by scheduler.off; {last}', f'To go on, delete {paths.short(off)}.'
    elif site_restart._stopped():
        level, last, step = 'warn', f'paused by STOP; {last}', 'Resume when cards should go on.'
    elif age is None or age > LATE_S:
        by_hand = f'HUB_WEB_PORT={port} python3 {shlex.quote(os.path.join(HERE, "scheduler.py"))} tick'
        if age is None and _just_installed(now):
            level, last, step = 'warn', f'{last}: Avalon was just installed, the first round starts within a minute', \
                f'Run avalon doctor again in a few minutes. Without services, run one round by hand: {by_hand}'
        else:
            level, step = 'fail', f'Run one round by hand and read what it prints: {by_hand} (its service: docs/install.md).'
    if probs := read(f'{HERE}/scheduler.json')[1] + list(filter(None, map(_noted, ('config-warning.txt', 'config-warning-order.txt')))):
        last += f'; scheduler.json: {"; ".join(probs)}'
        if level == 'ok':
            level, step = 'warn', f'Correct {paths.short(os.path.join(HERE, "scheduler.json"))}; the next round reads it.'
    return level, last, step


def problems(cfg=None):
    """Wrong type, missing, not positive, shorter than dev, or shorter than any lower grade. Read-only, writes no warning."""
    import quest_runner, scheduler
    bad = []
    if cfg is None or isinstance(cfg, str):        # a path; read() leaves no config-warning
        cfg, bad = read(cfg or f'{scheduler.HERE}/scheduler.json')
    base = quest_runner.timeout_problems(cfg)
    return bad + base + scheduler.order_problems(cfg, base)


def main(argv):
    probs = problems(argv[0] if argv else None)
    for p in probs:
        print(p)
    print('scheduler.json: ok' if not probs else f'{len(probs)} problem(s)')
    return 1 if probs else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
