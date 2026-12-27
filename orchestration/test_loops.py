#!/usr/bin/env python3
"""Inner and outer test loops on the one CPU test slot (docs/test-slot.md). Inner: a builder's tests/run.sh runs a
capped selection without the slot. Outer: scheduler test/verify steps go first in the slot queue; shared-machinery
changes rerun the full suite before merge; a full pass on the tree that lands on main is not run again.
`test_loops.py deploy-skip`: exit 0 + 'tests ok: same tree passed on main at <sha>' when AVALON_PASSED_TREE = HEAD^{tree}.
`test_loops.py checks [--json]`: checks.py, whose unit-test row says the same instead of rerunning the suite.
"""
import contextlib, fcntl, fnmatch, glob, json, os, re, subprocess, sys, time

import test_select
import wt_git

DEFAULTS = {'inner_max_files': 40, 'inner_max_s': 90, 'first_files': [], 'full_suite_paths': [     # scheduler.json "test_loops" overrides
    'orchestration/quest_runner.py', 'orchestration/scheduler.py', 'orchestration/rescue.py', 'orchestration/test_select.py',
    'tests/run.sh', 'tests/_util.py', 'orchestration/rules/*', 'orchestration/steps/*']}
TREE_ENV, AT_ENV = 'AVALON_PASSED_TREE', 'AVALON_PASSED_AT'
LOG_TREE_ENV = 'AVALON_TEST_TREE_LOG'
FRESH_S = 90                            # a waiting card's state is saved every tick (30 s); older = not waiting
SAME_TREE = 'verified pre-merge on the same tree'
ELSEWHERE = '.elsewhere'                 # next to a log: this pass was on GitHub, not on this host
HOST_SKIPS = 'host-full-skips.json'      # in the state dir: {skipped, at} of the last full pass of the hourly check (it leaves no log)
LAST_PASS = 'last-full-pass.json'        # in the state dir: the last full pass on main, kept after its card is closed

OFTEN, OFTEN_DAYS, OFTEN_MAX = 'often-failed.json', 14, 15   # in the slot folder: {test file: rounds it failed in}

def config(cfg=None):
    try:
        cfg = json.load(open(os.path.join(test_select.REPO, 'orchestration', 'scheduler.json'))) if cfg is None else cfg
    except (OSError, ValueError):
        cfg = {}
    return {k: ((cfg or {}).get('test_loops') or {}).get(k, v) for k, v in DEFAULTS.items()}

def _fit(n, max_s, root):
    """How many test files fit in max_s by the 7-day full-suite median (test_duration); no data -> n."""
    try:
        import test_duration
        total = sum(len(glob.glob(os.path.join(root, d, 'test_*.py'))) for d in test_select.TEST_DIRS)
        per = max((test_duration.estimate(total, total) or 0) - test_duration.STARTUP_S, 0) / total
    except Exception:
        return n
    return n if per <= 0 else max(1, min(n, int((max_s - test_duration.STARTUP_S) / per)))

def cap(files, root, cfg=None):          # capped by count and estimated seconds, order kept -> (kept, dropped count)
    c, files = config(cfg), list(dict.fromkeys(files))
    count = min(len(files), max(1, int(c['inner_max_files'])))  # an empty file list would run the entire suite
    keep = files[:_fit(count, float(c['inner_max_s']), root)]
    return keep, len(files) - len(keep)

def shared(files, cfg=None):            # changed files that are shared machinery (the test step runs the full suite)
    return [f for f in files if any(fnmatch.fnmatch(f, p) for p in config(cfg)['full_suite_paths'])]

def _changed(root):
    try:
        git = lambda *a: wt_git.run(root, *a, timeout=30, check=True).stdout
        return git('diff', '--name-only', git('merge-base', 'main', 'HEAD').strip()).split() + git('ls-files', '--others', '--exclude-standard').split()
    except (OSError, subprocess.SubprocessError):
        return []

def _ended(p):                           # when a test step ended: .rc mtime, or log mtime if it died/timed out without .rc
    try:
        return os.path.getmtime(p + '.rc' if os.path.exists(p + '.rc') else p)
    except OSError:
        return None

def save_often(logdir, log, parse, now):
    """A scheduler test step ended: count the test files that failed in test steps that ended in the last OFTEN_DAYS
    (once per card round) from the logs and write the top OFTEN_MAX for builders, who cannot read the logs. parse: log text -> test ids."""
    import test_duration
    path, seen, cards, count, end = os.path.join(test_select.slot_dir(), OFTEN), set(), {}, {}, _ended(log)
    with contextlib.suppress(OSError):   # the step is polled again (waiting for a reviewer): this run is counted already
        if end is not None and os.path.getmtime(path) > end:
            return
    for p in glob.glob(os.path.join(logdir, '*.test.r*.log')):
        name, t = os.path.basename(p), _ended(p)
        m = test_duration.NAME.search(name + '.rc')
        if not m or t is None or t < now - OFTEN_DAYS * 86400 or _read(p + '.rc') == '0' or \
                test_duration._card_project(os.path.dirname(logdir), name.split('.test.r')[0], cards, 'core') != 'core':
            continue
        with contextlib.suppress(OSError), open(p, errors='replace') as f:
            seen |= {(name[:m.start(1)], t.split('.')[0]) for t in parse(f.read())}
    for _, mod in seen:
        for f in (f'{d}/{mod}.py' for d in test_select.TEST_DIRS):
            if test_select.is_test(f) and os.path.isfile(os.path.join(test_select.REPO, f)):
                count[f] = count.get(f, 0) + 1
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'w') as f:
        json.dump(dict(sorted(count.items(), key=lambda x: (-x[1], x[0]))[:OFTEN_MAX]), f)
    os.replace(tmp, path)

def often():                             # test files that failed most often first; missing or unreadable -> []
    try:
        with open(os.path.join(test_select.slot_dir(), OFTEN)) as f:
            d = json.load(f)
        return sorted((f for f in d if test_select.is_test(f)), key=lambda f: (-d[f], f))[:OFTEN_MAX]
    except (OSError, ValueError, TypeError, AttributeError):
        return []

def inner(root, files=None):
    """-> (files, note), most likely failures first because cap() keeps the front. Given files: the quick test, then those.
    Else the rule tests (first_files), changed tests, often-failing tests, then the quick test and the selection."""
    note, first, here = None, [], lambda f: os.path.isfile(os.path.join(root, f))
    if not files:
        files, note = test_select.selected(root)
        changed = _changed(root)
        hit = shared(changed)
        note = note or hit and f'shared machinery changed ({", ".join(hit[:3])})'
        first = [f for f in [*config()['first_files'], *filter(test_select.is_test, changed), *often()] if here(f)]
    return list(dict.fromkeys(first + [test_select.QUICK] * here(test_select.QUICK) + files)), note

# ---- slot queue, in the slot folder so a builder's sandbox sees it too: scheduler steps first (a `step-<cpu_wait>-<card>`
# marker the waiting step touches every tick; untouched for FRESH_S = not waiting), oldest cpu_wait first; then other
# waiters (main checkout, a builder asking for more, hourly checks), oldest ticket first (a file locked by the waiter).
def _qdir():
    d = os.path.join(test_select.slot_dir(), 'queue')
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return d

def _ls():
    try:
        return sorted(os.listdir(_qdir()))
    except OSError:
        return []

def _waiting(q):                         # host: the card's saved state still waits (a sandbox cannot read it: trust the marker)
    import paths
    runs = os.path.join(paths.STATE, 'quest-runs')
    try:
        with open(os.path.join(runs, q + '.json')) as f:
            return json.load(f).get('cpu_wait') is not None
    except FileNotFoundError:
        return not os.path.isdir(runs)
    except (OSError, ValueError, AttributeError):
        return False

def step_waiters():                      # [(cpu_wait, card id)] of scheduler steps waiting for the slot, oldest first
    out = []
    for name in _ls():
        if name.startswith('step-') and name.count('-') >= 2:
            try:
                fresh = time.time() - os.path.getmtime(os.path.join(_qdir(), name)) <= FRESH_S
            except OSError:
                continue
            w, q = name[5:].split('-', 1)
            fresh and w.isdigit() and _waiting(q) and out.append((int(w), q))
    return sorted(out)

def unqueue(st):                         # the card is not waiting for the slot (got it, or blocked on something else)
    for name in _ls():
        if name.startswith('step-') and name.split('-', 2)[-1] == str(st.get('id')):
            with contextlib.suppress(OSError):
                os.remove(os.path.join(_qdir(), name))

def _enqueue(st, since):
    with contextlib.suppress(OSError):
        open(os.path.join(_qdir(), f'step-{int(since):012d}-{st["id"]}'), 'w').close()

def other_waiters():                     # [(ticket name, who)] of live tickets, oldest first; dead ones removed
    out = []                             # a live ticket untouched for FRESH_S (its waiter stopped asking) is skipped
    for name in _ls():
        if not name.startswith('t'):            # step markers, and '.' = a ticket not yet locked (join)
            continue
        with contextlib.suppress(OSError):
            if time.time() - os.path.getmtime(os.path.join(_qdir(), name)) > FRESH_S:
                if not _dead(name):
                    continue
        try:
            fd = os.open(os.path.join(_qdir(), name), os.O_RDONLY)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:                 # locked: the waiter is alive
            out.append((name, os.read(fd, 300).decode(errors='replace') or '?'))
        else:
            with contextlib.suppress(OSError):
                os.remove(os.path.join(_qdir(), name))
        finally:
            os.close(fd)
    return out

def _dead(name):                         # an unlocked (dead) ticket is removed -> True
    try:
        fd = os.open(os.path.join(_qdir(), name), os.O_RDONLY)
    except OSError:
        return True
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.remove(os.path.join(_qdir(), name))
        return True
    except OSError:
        return False
    finally:
        os.close(fd)

def join(who):
    """Ticket for a waiting run, locked until leave() or exit -> (fd, name). Locked under a hidden name first, then
    renamed into the queue, so a scan never sees it unlocked."""
    name = f't{time.time_ns():020d}-{os.getpid()}'
    tmp = os.path.join(_qdir(), '.' + name)
    fd = os.open(tmp, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        os.write(fd, who.encode())
        os.rename(tmp, os.path.join(_qdir(), name))
    except OSError:
        os.close(fd)
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise
    return fd, name

def leave(ticket):
    if ticket:
        with contextlib.suppress(OSError):
            os.remove(os.path.join(_qdir(), ticket[1]))
        os.close(ticket[0])

def quest_waiters(now=None):             # quest IDs waiting for the CPU test slot (step markers or ranked claims)
    import cpu_queue
    claims = [c['key'] for c in cpu_queue.live_claims(now=now)
              if c.get('pid') is None or c.get('step') in ('verify', 'deploy', 'post', 'merge', 'refresh', 'final', 'test')]
    return list(dict.fromkeys([*(q for _, q in step_waiters()), *claims]))

def ahead(ticket=None, card=None, since=None):
    """Waiters served before me: a card (id + its cpu_wait) or another waiter (its ticket; None = not queued)."""
    steps = [f'card {q}' for w, q in step_waiters() if q != card and (card is None or (w, q) < (since, card))]
    return steps if card else steps + [who for name, who in other_waiters() if ticket is None or name < ticket[1]]

def holders():
    return ', '.join(sorted({r['wt'] for r in test_select.runs() if r['mode'] in ('slot', 'held')}))

_own = None                              # this process's ticket when its caller polls take() without one (clock-shift)

def take(n, ticket=None, who=None):
    """A free slot, only when nobody queued is ahead. Without a ticket a miss joins the queue for this process (kept
    while it keeps asking: touched on every call), so a caller polling every 30 s keeps its place."""
    global _own
    t = ticket or _own
    t and _touch(t)
    fd = None if ahead(t) else test_select.take_free(n)
    if ticket is None:
        if fd is not None:
            drop()
        elif _own is None:
            with contextlib.suppress(OSError):             # read-only checkout: can still wait for and lock a slot
                _own = join(who or f'{os.path.basename(sys.argv[0] or "python")} pid {os.getpid()}')
    return fd

def drop():                              # this process stopped waiting without a slot
    global _own
    leave(_own)
    _own = None

def _touch(ticket):
    with contextlib.suppress(OSError):
        os.utime(os.path.join(_qdir(), ticket[1]))

def step_take(st, n, now, take_free=None):
    """The scheduler's test/verify step -> (fd, '') or (None, '; held by …; queue position k'). Waiting = its marker
    is in the queue (touched every tick); got the slot = marker removed."""
    since = st.get('cpu_wait') or int(now or time.time())
    first = ahead(card=st['id'], since=since)
    fd = None if first else (take_free or test_select.take_free)(n)
    if fd is not None:
        unqueue(st)
        return fd, ''
    _enqueue(st, since)
    who = holders()
    detail = f'; held by {who}' if who else ''
    return None, detail + (f'; queue position {len(first) + 1}' if who or first else '')

# ---- outer loop: full suite before merge for shared machinery; never twice on one tree
def tree(root, rev='HEAD'):
    try:
        r = wt_git.run(root, 'rev-parse', f'{rev}^{{tree}}', timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None

def checkout_tree(root):
    """Return the committed tree if tracked code matches it. The live Backlog is runtime state."""
    t = tree(root)
    if not t:
        return None
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        args = ('--no-optional-locks', 'diff', '--quiet', t, '--', ':(top)', ':(top,exclude,literal)backlog/tasks.json')
        if wt_git.run(root, *args, timeout=30).returncode == 0 and t == tree(root):
            return t
    return None

def outer(st, files, r, logdir, now, cfg=None):
    """Test-step selection -> (files or None = full suite, result). A card touching shared machinery runs the full
    suite (first run and the rerun after syncing main); a full run notes its log (st['full_tree'] = [round, log]): the
    command writes the tree it actually tests (after any build commit) to <log>.tree, <log>.rc says if it passed."""
    hit = shared(st.get('files') or [], cfg)
    if files is not None:
        reason = f'shared machinery: {", ".join(hit[:3])}' if hit else None
        if not reason and cap([test_select.QUICK, *files], test_select.REPO, cfg)[1]:
            reason = 'selection exceeds the inner-loop cap'
        if reason:
            files, r = None, dict(r, reason=reason)
    st.pop('full_tree', None)
    if files is None:                    # any full run: if main does not move, this is the tree that lands on main
        st['full_tree'] = [st.get('round'), os.path.join(logdir, f'{st["id"]}.{st["step"]}.r{st["round"]}.{int(now)}.log')]
    return files, r

def tree_env(st, env, log, full):
    """Request a tree record for this full-suite invocation, leaving the shell command intact."""
    env.pop(LOG_TREE_ENV, None)
    if full or st.get('full_tree') == [st.get('round'), log]:
        path = log + '.tree'
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)
        env[LOG_TREE_ENV] = path

def record_tree(root, mode, args):
    """Record the tree at test start, after any build commit. Without evidence, verification runs normally."""
    if (path := os.environ.get(LOG_TREE_ENV)) and mode == 'held' and not args:
        with contextlib.suppress(OSError):
            if t := checkout_tree(root):
                with open(path, 'w') as f:
                    f.write(t + '\n')

def main_pass(st, repo, full=False):
    """[tree, sha] of a full pass on main recorded in the verify log's .tree: the tree of main's HEAD (a snapshot may be
    committed between the merge and the verify run) or of the merge commit; full = the deploy step's full run, kept even if
    main moved on since. An exit-0 run is also kept as the last full pass, for cards that deploy this tree after this one
    is closed."""
    t = _read(st['log'] + '.tree')
    sha = st.get('merge_sha')
    at = t and next((c for c in (rev(repo), sha) if c and tree(repo, c) == t), (sha or '?') if full else None)
    got = [t, at] if at else None
    if got and _read(st['log'] + '.rc') == '0':
        _save_pass(*got, st['log'] + '.rc')
    return got

def _save_pass(t, sha, rc_path=None, at=None, skipped=None):   # skipped: from the hourly check, kept apart (a pass on GitHub replaces LAST_PASS)
    with contextlib.suppress(OSError):
        ts = int(os.path.getmtime(rc_path) if rc_path else (time.time() if at is None else at))    # when the run ended
        if skipped is not None:
            _write_state(HOST_SKIPS, {'skipped': skipped, 'at': ts})
        _write_state(LAST_PASS, {'tree': t, 'sha': sha, 'at': ts, 'here': not (rc_path and os.path.exists(rc_path[:-len('.rc')] + ELSEWHERE))})

def _write_state(name, data):             # atomic; a failed write only means the next card runs the suite
    import paths
    path = os.path.join(paths.STATE, name)
    tmp = f'{path}.{os.getpid()}.tmp'
    os.makedirs(paths.STATE, exist_ok=True)
    with open(tmp, 'w') as f:
        json.dump(data, f)
    os.replace(tmp, path)

def last_pass(here=False):               # (tree, sha, at) of the last full pass on main (here: only if it ran on this host); missing, unreadable or malformed -> None
    import paths
    try:
        with open(os.path.join(paths.STATE, LAST_PASS)) as f:
            d = json.load(f)
        got = d['tree'], d['sha']
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not all(isinstance(v, str) and v for v in got) or here and d.get('here') is False:
        return None
    at = d.get('at')
    return (*got, int(at) if isinstance(at, (int, float)) and not isinstance(at, bool) and at > 0 else None)

def rev(root):
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        r = wt_git.run(root, 'rev-parse', 'HEAD', timeout=30)
        return r.stdout.strip() if r.returncode == 0 else None
    return None

def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None

def skips(text):
    """How many tests a suite's output says it skipped; no finished suite in it -> None."""
    ends = re.findall(r'^(?:OK|FAILED)(?: \((.*)\))?$', text or '', re.M)
    return sum(int(n) for e in ends for n in re.findall(r'\bskipped=(\d+)', e)) if ends else None

def host_skips(logdir):
    """Skipped tests of the last full run that passed on this host, of the scheduler (its logs) or of the hourly check; none -> None."""
    import paths
    try:
        with open(os.path.join(paths.STATE, HOST_SKIPS)) as f:
            hourly = json.load(f)
        hourly = int(hourly['at']), int(hourly['skipped'])
    except (OSError, ValueError, KeyError, TypeError):
        hourly = 0, None
    logs = [p[:-len('.tree')] for p in glob.glob(os.path.join(logdir, '*.log.tree'))]
    for log in sorted((p for p in logs if _read(p + '.rc') == '0' and not os.path.exists(p + ELSEWHERE)), key=os.path.getmtime, reverse=True):
        if os.path.getmtime(log) < hourly[0]:
            break
        if (n := skips(_read(log))) is not None:         # None: the check was skipped for the same tree, nothing ran
            return n
    return hourly[1]

def passed_tree(st):
    """The tree that passed the whole suite in this round's test step, on this host or on GitHub (steps/test.py records it
    there); None after a run of selected tests, a failure, or 'only quarantined tests failed'."""
    ft = st.get('full_tree')
    return _read(ft[1] + '.tree') or None if ft and ft[0] == st.get('round') and _read(ft[1] + '.rc') == '0' else None

def same_tree(st, repo, logdir, note, now):
    """After the merge: the full suite passed (exit 0, not just 'only quarantined tests failed') on exactly this tree
    (main did not move after that run) -> write a passing verify log instead of rerunning it, and note it."""
    t, merged = passed_tree(st), st.get('merge_sha')
    if not t or not merged or t != tree(repo, merged) or t != checkout_tree(repo):
        return False
    log = os.path.join(logdir, f'{st["id"]}.verify.r{st.get("round")}.{int(now)}.log')
    for path, text in ((log, f'{SAME_TREE} {t[:12]}; full suite not rerun\n'), (log + '.tree', t + '\n'), (log + '.rc', '0\n')):
        open(path, 'w').write(text)
    if os.path.exists(st['full_tree'][1] + ELSEWHERE):
        open(log + ELSEWHERE, 'w').close()
    st.update(log=log, pid=None, step_started=int(now))
    note(st, 'verify-skipped', f'{SAME_TREE} {t[:12]}', now)
    return True

def deploy_cmd(st, script, lc, peers=()):
    """deploy.sh command, with the tree that passed the full suite on main (deploy.sh then need not rerun it): of this
    card and the cards deploying with it, the one whose verified tree is main's HEAD now (the newest merge)."""
    t, at = passed(st, script, peers)
    env = ([f'{TREE_ENV}={t}', f'{AT_ENV}={at}'] if t else []) + (['DEPLOY_LIVE_CHECKS=' + json.dumps(lc)] if lc else [])
    return (['env', *env] if env else []) + [script]

def passed(st, script, peers=()):
    """(tree, sha) of this card or a peer whose full pass on main is main's HEAD tree now, else of the last full pass on
    record (its card may be closed) when that is HEAD's tree and tracked files have no local edits, else (None, None)."""
    root = os.path.dirname(script) or '.'
    head = tree(root)
    if not head:
        return None, None
    if own := next((tuple(p['main_tree'][:2]) for p in (st, *peers) if (p.get('main_tree') or [None])[0] == head), None):
        return own
    last = last_pass()
    return last[:2] if last and last[0] == head == checkout_tree(root) else (None, None)

def needs_full(st, script, peers=()):
    """main's HEAD tree when hub-web/deploy.sh would run the full suite itself (inside the deploy timeout, its run.sh
    waiting for the slot): no full pass on it by this card, a peer or the last one on record (verify ran only selected tests, another card
    merged after it, or resumed at deploy). The deploy step runs the suite first, once per tree; else None."""
    if not script.endswith(os.path.join('hub-web', 'deploy.sh')) or passed(st, script, peers)[0]:
        return None
    head = tree(os.path.dirname(script) or '.')
    return head if head and st.get('full_verified') != head else None

def passed_on_main():                     # deploy.sh: 'tests ok: …' when the scheduler's marker is this tree, else None
    t = os.environ.get(TREE_ENV)
    return t and t == checkout_tree('.') and f'tests ok: same tree passed on main at {(os.environ.get(AT_ENV) or "?")[:12]}' or None

def main(argv):
    if argv[:1] == ['deploy-skip']:
        ok = passed_on_main()
        ok and print(ok)
        return 0 if ok else 1
    if argv[:1] == ['checks']:              # deploy.sh's post-restart checks: the unit-test row reuses the same marker
        import checks
        if ok := passed_on_main():
            checks.CHECKS = [(k, n, (lambda: (True, ok)) if k == 'tests' else f) for k, n, f in checks.CHECKS]
        sys.argv = [checks.__file__, *argv[1:]]
        return checks.main()
    print(__doc__.strip(), file=sys.stderr)
    return 2

if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
