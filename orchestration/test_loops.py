#!/usr/bin/env python3
"""Inner and outer test loops on the one CPU test slot (docs/test-slot.md). Inner: a builder's tests/run.sh runs a
capped selection without the slot. Outer: scheduler test/verify steps go first in the slot queue; shared-machinery
changes rerun the full suite before merge; a full pass on the tree that lands on main is not run again.
`test_loops.py deploy-skip`: exit 0 + 'tests ok: same tree passed on main at <sha>' when AVALON_PASSED_TREE = HEAD^{tree}.
`test_loops.py tree <folder> <file>`: write down the committed tree of the folder; none when tracked files have uncommitted changes.
`test_loops.py checks [--json]`: checks.py, whose unit-test row says the same instead of rerunning the suite.
"""
import contextlib, errno, fcntl, fnmatch, glob, json, os, re, shlex, stat, subprocess, sys, time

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
    if end is not None and (st := look(path)) and end < st.st_mtime <= time.time() + 1:
        return                           # the step is polled again (waiting for a reviewer): this run is counted already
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
    write_file(path, json.dumps(dict(sorted(count.items(), key=lambda x: (-x[1], x[0]))[:OFTEN_MAX])))

def often():                             # test files that failed most often first; missing or unreadable -> []
    d = read_json(os.path.join(test_select.slot_dir(), OFTEN)) or {}
    try:
        return sorted((f for f in d if test_select.is_test(f)), key=lambda f: (-d[f], f))[:OFTEN_MAX]
    except TypeError:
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

# ---- Files below the slot folder. Builds can write there too, so no name in it is trusted: every access goes through the descriptor of a
# real folder, no link is followed, and a new text goes to a new file. An entry of another kind is skipped or replaced, and noted once.
SUBFOLDERS = ('runs', 'queue', 'claims')
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ_MAX = 65536
ODD, ODD_MAX = 'slot-folder-odd.json', 500     # in the state dir: entries noted already; when it is full, the last line says so
_TOLD = set()

def _odd(st, kind=stat.S_IFREG):
    """What is wrong with an entry that should be a regular file (or a folder); fine -> None."""
    if stat.S_IFMT(st.st_mode) == kind:
        if kind == stat.S_IFREG and st.st_nlink > 1:
            return 'has a second name'          # which can be outside: neither read nor used
        return None if st.st_mode & 0o400 else 'cannot be read'
    return 'is a link' if stat.S_ISLNK(st.st_mode) else f'is not a {"folder" if kind == stat.S_IFDIR else "regular file"}'

def _look(at, name, kind=stat.S_IFREG):
    """(lstat, what is wrong) of an entry in the opened folder at, with its owner's rights given back; nothing there -> (None, None)."""
    rights = 0o700 if kind == stat.S_IFDIR else 0o600
    try:
        st = os.stat(name, dir_fd=at, follow_symlinks=False)
        if stat.S_IFMT(st.st_mode) == kind and ~st.st_mode & rights and _give_back(at, name, rights):
            st = os.stat(name, dir_fd=at, follow_symlinks=False)
    except OSError:
        return None, None
    why = _odd(st, kind)
    why and _note_odd(name, st, why)
    return st, why

def _give_back(at, name, rights):
    """Give our own file or folder the owner's rights back, which a build can take away. A new one in its place would be a second lock on the same slot.
    Never through a link, and not for a file with a second name, which can be outside. -> done?"""
    with contextlib.suppress(OSError):
        if not (path := getattr(os, 'O_PATH', 0)):                  # macOS
            st = os.stat(name, dir_fd=at, follow_symlinks=False)
            if (ok := _ours(st)) and os.chmod in os.supports_follow_symlinks:
                os.chmod(name, stat.S_IMODE(st.st_mode) | rights, dir_fd=at, follow_symlinks=False)
            return ok
        fd = os.open(name, path | os.O_NOFOLLOW, dir_fd=at)
        try:
            if ok := _ours(st := os.fstat(fd)):
                os.chmod(f'/proc/self/fd/{fd}', stat.S_IMODE(st.st_mode) | rights)
            return ok
        finally:
            os.close(fd)
    return False

def _ours(st):
    return st.st_uid == os.geteuid() and (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode) and st.st_nlink == 1)

def _note_odd(name, st, why):
    """One line on stderr (the scheduler's journal). The state dir remembers it: every tick is a new process, and two can run at once."""
    import paths
    key, old = f'{name} {st.st_ino} {st.st_mtime_ns}', []
    if key in _TOLD:
        return
    _TOLD.add(key)
    with contextlib.ExitStack() as stack:
        with contextlib.suppress(OSError):          # a builder's sandbox has no state dir
            fcntl.flock(stack.enter_context(open(os.path.join(paths.STATE, ODD + '.lock'), 'a')), fcntl.LOCK_EX)
        with contextlib.suppress(OSError, ValueError), open(os.path.join(paths.STATE, ODD)) as f:
            old = json.load(f)
        old = old if isinstance(old, list) else []
        if key not in old and len(old) < ODD_MAX:
            last = f' ({ODD_MAX} noted: no more are, until {ODD} is removed)' if len(old) == ODD_MAX - 1 else ''
            print(f'test slot folder: {name!r} {why}: not used{last}', file=sys.stderr)
            with contextlib.suppress(OSError):
                _write_state(ODD, [*old, key])

def _clear(at, name, kind=stat.S_IFREG):
    """Take an entry of the wrong kind out of the way; a link is removed, not what it points to. The lock on the folder keeps two
    processes from removing each other's new file; when it is taken, this try fails."""
    if not _look(at, name, kind)[1]:
        return
    fcntl.flock(at, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        st, why = _look(at, name, kind)
        if why and stat.S_ISDIR(st.st_mode):
            os.rename(name, f'.odd-{os.urandom(8).hex()}', src_dir_fd=at, dst_dir_fd=at)      # it can be full: never emptied
        elif why:
            os.unlink(name, dir_fd=at)
    finally:
        fcntl.flock(at, fcntl.LOCK_UN)

def _real_dir(name, at=None):
    """Descriptor of a real folder. One that its owner cannot read or change (a build can set that) gets the owner's rights back."""
    try:
        fd = os.open(name, DIR_FLAGS, dir_fd=at)
    except PermissionError:
        if not _give_back(at, name, 0o700):
            raise
        fd = os.open(name, DIR_FLAGS, dir_fd=at)
    with contextlib.suppress(OSError):
        if ~(mode := stat.S_IMODE(os.fstat(fd).st_mode)) & 0o700:
            os.fchmod(fd, mode | 0o700)
    return fd

def _open_dir(at, name):
    for left in (2, 1, 0):
        try:
            return _real_dir(name, at)
        except OSError:
            if not left:
                raise
        _clear(at, name, stat.S_IFDIR)
        with contextlib.suppress(FileExistsError):
            os.mkdir(name, dir_fd=at)

@contextlib.contextmanager
def opened(d):
    """Descriptor of a slot folder, or of one of its SUBFOLDERS opened inside it. Made when missing."""
    base, sub = os.path.split(d) if os.path.basename(d) in SUBFOLDERS else (d, None)
    fds = []
    try:
        try:
            fds.append(_real_dir(base))
        except OSError:
            os.makedirs(os.path.dirname(base), exist_ok=True)
            fds.append(os.open(os.path.dirname(base), os.O_RDONLY | os.O_DIRECTORY))
            fds.append(_open_dir(fds[0], os.path.basename(base)))
        if sub:
            fds.append(_open_dir(fds[-1], sub))
        yield fds[-1]
    finally:
        for fd in fds:
            os.close(fd)

def _at(d, at):
    """The opened folder at, or without one the folder d. Who scans a folder and then uses its files does both through one descriptor."""
    return opened(d) if at is None else contextlib.nullcontext(at)

def look(p):
    """lstat of a regular file; missing or anything else -> None."""
    with contextlib.suppress(OSError), opened(os.path.dirname(p)) as at:
        st, why = _look(at, os.path.basename(p))
        return None if why else st
    return None

def listing(d, form, at=None):
    """{name: lstat} of the regular files in folder d whose whole name matches form, sorted by name."""
    out = {}
    with contextlib.suppress(OSError), _at(d, at) as at:
        for name in sorted(os.listdir(at)):
            st, why = (None, None) if name.startswith('.odd-') else _look(at, name)
            if st and not why and form.fullmatch(name):
                out[name] = st
    return out

def open_file(p, flags=os.O_RDONLY, at=None):
    """Descriptor of a regular file; OSError for anything else."""
    with _at(os.path.dirname(p), at) as at:
        name = os.path.basename(p)
        if why := _look(at, name)[1]:            # first: a file that lost its owner's rights opens after this
            raise OSError(errno.EINVAL, why, name)
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=at)      # NONBLOCK: a pipe never makes us wait
        if why := _odd(os.fstat(fd)):
            os.close(fd)
            _look(at, name)
            raise OSError(errno.EINVAL, why, name)
        return fd

def read_json(p, at=None):
    """The JSON object in a file (a path, or a descriptor, which stays open); missing, unreadable or anything else -> None."""
    try:
        with contextlib.nullcontext(p) if isinstance(p, int) else os.fdopen(open_file(p, at=at), 'rb') as f:
            d = json.loads(os.pread(f if isinstance(f, int) else f.fileno(), READ_MAX, 0))
    except (OSError, ValueError, RecursionError):
        return None
    return d if isinstance(d, dict) else None

def _create(at, name):
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        return os.open(name, flags, 0o600, dir_fd=at)
    except FileExistsError:
        _clear(at, name)
        return os.open(name, flags, 0o600, dir_fd=at)

def write_file(p, text):
    """Write a new file, then rename it to p."""
    with opened(os.path.dirname(p)) as at:
        name, tmp = os.path.basename(p), f'.tmp-{os.urandom(8).hex()}'
        fd = _create(at, tmp)
        try:
            with os.fdopen(fd, 'w') as f:
                f.write(text)
                f.flush()
                if (st := _look(at, tmp)[0]) is None or not os.path.samestat(st, os.fstat(fd)):
                    raise OSError(errno.ESTALE, 'another entry took its place', tmp)      # not published
            st, _ = _look(at, name)
            if st and stat.S_ISDIR(st.st_mode):      # a rename replaces everything else
                _clear(at, name)
            os.replace(tmp, name, src_dir_fd=at, dst_dir_fd=at)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp, dir_fd=at)
            raise

def write_locked(p, text):
    """Descriptor of a new file p with a shared lock. Locked under a hidden name first, then renamed: a scan never sees it unlocked."""
    with opened(os.path.dirname(p)) as at:
        name = os.path.basename(p)
        fd = _create(at, '.' + name)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            os.write(fd, text.encode())
            os.rename('.' + name, name, src_dir_fd=at, dst_dir_fd=at)
        except OSError:
            os.close(fd)
            with contextlib.suppress(OSError):
                os.unlink('.' + name, dir_fd=at)
            raise
        return fd

def remove(p, form, at=None):
    """Delete a regular file whose name has the form this code writes; anything else stays. A link put there meanwhile goes itself, not its target."""
    with contextlib.suppress(OSError), _at(os.path.dirname(p), at) as at:
        name = os.path.basename(p)
        st, why = _look(at, name)
        if st and not why and form.fullmatch(name):
            os.unlink(name, dir_fd=at)

# ---- slot queue, in the slot folder so a builder's sandbox sees it too: scheduler steps first (a `step-<cpu_wait>-<card>`
# marker the waiting step touches every tick; untouched for FRESH_S = not waiting), oldest cpu_wait first; then other
# waiters (main checkout, a builder asking for more, hourly checks), oldest ticket first (a file locked by the waiter).
STEP_RE, TICKET_RE = re.compile(r'step-([0-9]+)-(.+)'), re.compile(r't[0-9]{20}-[0-9]+')

def _qdir():
    return os.path.join(test_select.slot_dir(), 'queue')

def _ls():
    return list(listing(_qdir(), re.compile(f'{STEP_RE.pattern}|{TICKET_RE.pattern}')))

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
    for name, st in listing(_qdir(), STEP_RE).items():
        w, q = STEP_RE.fullmatch(name).groups()
        time.time() - st.st_mtime <= FRESH_S and _waiting(q) and out.append((int(w), q))
    return sorted(out)

def unqueue(st):                         # the card is not waiting for the slot (got it, or blocked on something else)
    with contextlib.suppress(OSError), opened(_qdir()) as at:
        for name in listing(None, STEP_RE, at):
            if STEP_RE.fullmatch(name)[2] == str(st.get('id')):
                remove(name, STEP_RE, at)

def _enqueue(st, since):
    with contextlib.suppress(OSError):
        write_file(os.path.join(_qdir(), f'step-{int(since):012d}-{st["id"]}'), '')

def other_waiters():                     # [(ticket name, who)] of live tickets, oldest first; dead ones removed
    out = []                             # a live ticket untouched for FRESH_S (its waiter stopped asking) is skipped
    with contextlib.suppress(OSError), opened(_qdir()) as at:
        for name, st in listing(None, TICKET_RE, at).items():
            try:
                fd = open_file(name, at=at)
            except OSError:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:             # locked: the waiter is alive
                if time.time() - st.st_mtime <= FRESH_S:
                    out.append((name, os.read(fd, 300).decode(errors='replace') or '?'))
            else:
                remove(name, TICKET_RE, at)
            finally:
                os.close(fd)
    return out

def join(who):
    """Ticket for a waiting run, locked until leave() or exit -> (fd, name)."""
    name = f't{time.time_ns():020d}-{os.getpid()}'
    return write_locked(os.path.join(_qdir(), name), who), name

def leave(ticket):
    if ticket:
        remove(os.path.join(_qdir(), ticket[1]), TICKET_RE)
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
        os.utime(ticket[0])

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
    runner writes the tree about to be tested (after any build commit) to <log>.tree, <log>.rc says if it passed."""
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
    """Request a tree record for this full-suite invocation of the main project; run_line takes the name out of env again."""
    import projects
    env.pop(LOG_TREE_ENV, None)
    if (st.get('project') or projects.DEFAULT) == projects.DEFAULT and (full or st.get('full_tree') == [st.get('round'), log]):
        path = log + '.tree'
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)
        env[LOG_TREE_ENV] = path

def run_line(cmd, env, cwd, repo, build=None):
    """The shell line of a run, in separate parts: the build, its commit, the tree record, cmd. A failed part stops the rest.
    Commit and record are made by the engine's own files. Takes LOG_TREE_ENV out of env: a branch must not write its own record.
    build: {cmd, folder, message}. Without a test slot there is no record: tests/run.sh may then run only selected tests."""
    path, parts = env.pop(LOG_TREE_ENV, None), []
    engine = lambda name, *a: shlex.join([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), name), *a])  # noqa: E731
    if build:
        parts += [shlex.join(['bash', '-c', build['cmd']]), engine('wt_git.py', cwd, repo, build['folder'], build['message'])]
    if path and env.get(test_select.ENV) == 'held':          # no record: verification runs normally
        parts.append(f'{{ {engine("test_loops.py", "tree", cwd, path)}; true; }}')
    return f'( {" && ".join([*parts, shlex.join(cmd)])} )' if parts else shlex.join(cmd)

def write_tree(root, path):              # what is there already is not ours (the build could have left it)
    with contextlib.suppress(FileNotFoundError):
        os.remove(path)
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

_LISTED = re.compile(r'^((?:(?:FILE|SKIP): .*\n)+)-{70}\nRan \d+ tests? in .*\n\nOK(?: \((.*)\))?$', re.M)

def skipped_files(text):
    """{test file: how many of its tests were skipped} from the output of tests/run.sh with AVALON_TEST_LIST_SKIPS. A list counts only as a whole:
    it stands directly before the count of a run that passed. No such list, or one that does not match its count: None."""
    out = {}
    for lines, end in _LISTED.findall(text or ''):
        files = re.findall(r'^FILE: (.+)$', lines, re.M)
        skipped = [x.split() for x in re.findall(r'^SKIP: (.+?) : ', lines, re.M)]
        if len(files) + len(skipped) != lines.count('\n') or len(skipped) != sum(map(int, re.findall(r'\bskipped=(\d+)', end))) or \
                not set(files).issuperset(p for paths in skipped for p in paths):
            return None
        for path in files:
            out[path] = out.get(path, 0) + sum(path in paths for paths in skipped)
    return out or None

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
    """The tree that passed the whole suite in this round's test step, on this host, on GitHub, or in two parts (steps/test.py
    records the last two); None after a run of selected tests, a failure, or 'only quarantined tests failed'."""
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

def same_code(root, t):
    """Are the tracked files those of tree t? Only the live Backlog may differ, also committed (snapshot.sh): no test reads it. Tests read files in
    host/ and the names of all tracked files, so a snapshot of host/ or state/ during a deploy means that the tests run again."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        return wt_git.run(root, '--no-optional-locks', 'diff', '--quiet', t, '--', ':(top)', ':(top,exclude,literal)backlog/tasks.json', timeout=30).returncode == 0
    return False

def passed_on_main():                     # deploy.sh: 'tests ok: …' when the scheduler's marker is this code, else None
    t = os.environ.get(TREE_ENV)
    return t and same_code('.', t) and f'tests ok: same tree passed on main at {(os.environ.get(AT_ENV) or "?")[:12]}' or None

def main(argv):
    if argv[:1] == ['tree'] and len(argv) == 3:
        write_tree(*argv[1:])
        return 0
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
