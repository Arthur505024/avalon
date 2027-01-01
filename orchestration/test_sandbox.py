"""OS sandbox for commands that run code a worker wrote before anybody reviewed it (tests, builds). Used by quest_runner.launch.
Same tool as claude_sandbox.py (bubblewrap), other profile: a test run needs no sign-in, no state and no network, so the whole home,
the hub's root folder and /run are EMPTY and only named tool folders come back read-only: a sign-in folder added next year is hidden too.

  wrap(cmd, workdir, repo, root=...) -> Wrapped(cmd, state, detail)
      isolated  cmd runs inside the sandbox
      partial   less than that, the caller shows the reason: mode off, a bwrap that cannot do everything here (see usable), or none at all: then
                cmd still runs, only with the short environment and without the right to gain root
      refused   tampered work copy, unknown hub folder or unsafe path: cmd is empty and nothing may run, with or without bwrap
  launch_line(st, cmd, workdir, repo, project, env, ...) -> the whole shell line of one test step (download, build, commit, tree record, tests)
  runs_tests(st), not_run(st)                                 which steps run in here; why the last run was refused
  own_file(workdir, name)                                     may the runner read this file of a work copy and hand its text on?
  python3 test_sandbox.py explain <log>                       after a failed run: one line per refusal the log shows
  python3 test_sandbox.py tree <work copy> <file>             writes down the committed tree that is about to be tested
  python3 test_sandbox.py check <work copy> <repo>            what can be reached from inside, as JSON
  python3 test_sandbox.py run <work copy> <repo> -- cmd...    exit code of cmd; 97 = refused, not run
  python3 test_sandbox.py suite <repo> [fd]                   the suite that hub-web/deploy.sh and checks.py start themselves, same isolation;
                                                              its exit code. The line with the isolation also goes to fd, before the tests start

Writable: the work copy (never when it is the main folder itself) and a home, /tmp, /var/tmp and /dev/shm that are thrown away."""
import collections, contextlib, fnmatch, glob, json, os, pathlib, pwd, re, shlex, shutil, subprocess, sys

import paths, wt_git

Wrapped = collections.namedtuple('Wrapped', 'cmd state detail')
REFUSED = 97
TMP = '/tmp'
EMPTY = ('/run', '/var/tmp', '/var/log', '/var/lib/avalon', '/home', '/root', '/mnt', '/media')
# Below the home and below the hub's root: what comes back read-only when it exists. No sign-ins, no history.
HOME_TOOLS = ('.local/bin', '.local/node', '.local/lib', '.cache/ms-playwright', '.nvm/versions', '.pyenv', '.cargo/bin',
              '.rustup', 'go/bin', '.volta', '.bun/bin', '.deno/bin')
ROOT_TOOLS = ('core', 'tools')
# An allow list: the scheduler's own environment may hold tokens, the D-Bus address, the ssh agent.
KEEP_ENV = ('PATH', 'LANG', 'LANGUAGE', 'TZ', 'TERM', 'USER', 'LOGNAME', 'SHELL', 'PYTHONPATH', 'TRACEPARENT', 'PYTHONDONTWRITEBYTECODE',
            'CI', 'AVALON_TEST_SLOT', 'AVALON_TEST_TIMEOUT_S', 'AVALON_TEST_LOOP', 'AVALON_TESTS_RUNNING', 'AVALON_CPU_RANK')
# What tools leave in a work copy (a folder or a file, at any depth). New ones enter no commit of a card (dispatch wt_stage).
LEFTOVERS = ('__pycache__', '*.pyc', '.pytest_cache', '.mypy_cache', '.ruff_cache', 'node_modules', '.venv', '.DS_Store')
NO_BYTECODE = 'PYTHONDONTWRITEBYTECODE'
# Without a network the package tools retry for minutes: told at once, they fail fast and by name.
OFFLINE = {'npm_config_offline': 'true', 'npm_config_audit': 'false', 'npm_config_fund': 'false', 'GOPROXY': 'off',
           'GOSUMDB': 'off', 'GOTOOLCHAIN': 'local', 'CARGO_NET_OFFLINE': 'true', 'PIP_NO_INDEX': '1', 'UV_OFFLINE': '1'}
# Never opened by an exception, not even read-only. SIGN_INS may not be a work copy either.
SIGN_INS = ('.ssh', '.gnupg', '.config', '.claude', '.codex', '.gemini', '.grok', '.aws', '.azure', '.kube', '.docker', '.netrc', '.git-credentials')
NEVER_HOME = (*SIGN_INS, '.claude.json', '.npmrc', '.pypirc', '.cargo/credentials.toml', '.local/share', '.local/state',
              '.avalon', '.local/opt/avalon-obs', '.cache/agent-verify', '.cache/avalon-cpu-slots', '.cache/avalon-verify')
NEVER = ('/run', '/var/run', '/proc', '/sys', '/dev', '/var/log', '/var/lib/avalon', '/root')      # /var: what Avalon's root services write
STARTUP = ('.bashrc', '.bash_profile', '.profile', '.zshrc', '.gitconfig')      # not writable: the account runs them later, outside
SPACES = ('--unshare-pid', '--unshare-ipc', '--unshare-uts', '--unshare-cgroup-try', '--die-with-parent')


def find_bwrap(home=None):
    return shutil.which('bwrap', path=f'{home or os.path.expanduser("~")}/.local/bin:/usr/local/libexec/avalon:/usr/bin:/usr/local/bin')


OPEN, PLAIN = 'open', 'plain'


def usable(bwrap):
    """Really start it, with the kinds of options a run uses: AppArmor, containers and old versions refuse -> (ok, reason). ok: True = all of them,
    OPEN = all but the closed network, PLAIN = only those of account_args, False = none. The reason is that of the first refusal."""
    if not bwrap:
        return False, 'bubblewrap (bwrap) is not installed'
    strict = ['--ro-bind', '/', '/', '--dev', '/dev', '--proc', '/proc', '--perms', '1777', '--tmpfs', TMP, '--remount-ro', TMP, *SPACES, '--clearenv']
    plain, why = ['--bind', '/', '/', '--dev-bind', '/dev', '/dev', '--proc', '/proc', '--tmpfs', '/run', *SPACES], None
    for ok, args in ((True, [*strict, '--unshare-net']), (OPEN, strict), (PLAIN, plain)):
        try:
            r = subprocess.run([bwrap, *args, '--', '/bin/sh', '-c', ':'], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as e:
            return False, why or f'bwrap could not start: {e}'
        if r.returncode == 0:
            return ok, why or 'ok'
        why = why or f'bwrap does not work here: {r.stderr.strip()[:200] or r.returncode}'
    return False, why


def git_mounts(workdir, repo):
    """-> (args, problem). Git data stays readable, never writable. `repo` comes from the caller; the .git pointer of the work
    copy was writable for the worker: it is read as git reads it, compared in both directions, never followed."""
    common, dot = os.path.realpath(wt_git._common(repo)), os.path.join(workdir, '.git')
    if not os.path.isdir(common):
        return [], f'{repo} has no .git folder but the work copy has a .git entry' if os.path.lexists(dot) else None
    if workdir == repo:
        return ['--ro-bind', common, common], None
    own = wt_git._pointer(dot)
    try:
        with open(os.path.join(own or '', 'gitdir')) as f:             # the project's own note of where the work copy is
            mine = os.path.dirname(own) == os.path.join(common, 'worktrees') and os.path.realpath(os.path.join(own, f.read().strip())) == dot
    except (OSError, ValueError):
        mine = False
    if not mine:
        return [], f'{dot} does not point to this work copy in {repo}: the work copy was tampered with'
    return ['--ro-bind', common, common, '--ro-bind', dot, dot], None


def clean_env(env, home, extra=(), net=False):
    out = {} if net else dict(OFFLINE)
    out |= {k: v for k, v in env.items() if k in KEEP_ENV or k in extra or k.startswith('LC_')}
    out.setdefault('PATH', '/usr/local/bin:/usr/bin:/bin')
    return out | {'HOME': home, 'TMPDIR': TMP, 'AVALON_SANDBOX': 'test-step'}


def quiet_env(env, project):
    """env of a step, in which Python writes no __pycache__. Not touched: a value that is there, or a project that names the variable in
    test_sandbox.env (then it gets what the scheduler has, also nothing)."""
    return env if NO_BYTECODE in env or NO_BYTECODE in settings(project)['env'] else {**env, NO_BYTECODE: '1'}


def leftover(path):
    """Does a part of this path have a name of LEFTOVERS?"""
    return any(fnmatch.fnmatchcase(part, name) for part in path.split('/') for name in LEFTOVERS)


def but_leftovers(folder='.'):
    """Pathspecs for git: everything below folder, without the names of LEFTOVERS."""
    return [folder, *(f':(exclude,glob)**/{name}{end}' for name in LEFTOVERS for end in ('', '/**'))]


def leftover_args(allowed):
    """For dispatch ask: the allowed paths that name such a file themselves. New files there are committed."""
    return [f'--allowed-leftover={p}' for p in allowed if leftover(p)]


def _private():
    """Avalon's own folders, wherever this machine keeps them: they can lie outside the home and the hub folder."""
    return [os.path.realpath(p) for p in map(paths.get, ('STATE', 'PRIVATE', 'GOAL_DATA', 'WORKTREES', 'STATUS', 'QUEUE'))]


def _holds(parent, path):
    return (path.rstrip('/') + '/').startswith(parent.rstrip('/') + '/')


def unsafe_path(path, places):
    """Why this path may not be opened, or None. Refused: each of the places, anything below it, any parent of it."""
    if not os.path.isabs(path):
        return f'{path} is not an absolute path'
    names = {os.path.normpath(path), os.path.realpath(path)}
    return next((f'{path} would open {bad}' for bad in places for b in {bad, os.path.realpath(bad)}
                 for p in names if _holds(p, b) or _holds(b, p)), None)


def bwrap_args(workdir, repo, *, bwrap, root, home=None, net=False, write_workdir=True, read=(), write=(), own=(), env=None, keep_env=()):
    """-> (args, problem). bwrap applies mounts from left to right, the last one on a path wins. read, write: exceptions from settings,
    checked; own: folders of the caller, read-only, not checked. Values of keep_env are on the command line: other accounts can see them."""
    if not root or not os.path.isdir(root):                          # then we cannot say what must be hidden: never guess
        return None, f'the hub folder (paths.ROOT) is not known: {root or "not set"}'
    if os.path.islink(workdir) or not os.path.isdir(workdir):
        return None, f'{workdir} is a symbolic link or not a folder'
    workdir, repo, root, home = map(os.path.realpath, (workdir, repo, root, home or os.path.expanduser('~')))
    private, homes = _private(), dict.fromkeys((os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir), home))     # HOME can point elsewhere
    copies = paths.DEFAULTS['WORKTREES'].removeprefix('~/')           # the usual place of the work copies, below each of the homes
    never = [*NEVER, *(os.path.join(h, r) for h in homes for r in (*NEVER_HOME, copies)), *private, root]
    # A work copy may lie below the hub folder or the work copies, but never hold one of the places or lie in a sign-in folder
    sign_ins = [os.path.join(h, r) for h in homes for r in SIGN_INS]
    if bad := next((p for p in (*homes, *never) if _holds(workdir, p)), None) or next((p for p in (*NEVER[:-1], *sign_ins) if _holds(p, workdir)), None):
        return None, f'unsafe work copy: {workdir} would open {bad}'
    # For the exceptions also: Avalon's code (it may be the work copy itself) and every ~/.cache/avalon-* there is, also one added next year
    never += [*map(paths.get, ('CORE', 'ENGINE', 'NODE_CONFIG')), *(p for h in homes for p in glob.glob(f'{glob.escape(h)}/.cache/avalon-*'))]
    tools = [os.path.join(h, r) for h in homes for r in (*HOME_TOOLS, *STARTUP)]      # programs the account starts later, outside
    for p, places in (*((p, never) for p in read), *((p, [*never, *tools, repo]) for p in write)):
        if why := unsafe_path(p, places):
            return None, f'unsafe path: {why}'
    git, problem = git_mounts(workdir, repo)
    if problem:
        return None, problem
    a = [bwrap, '--ro-bind', '/', '/', '--dev', '/dev', '--proc', '/proc', '--perms', '1777', '--tmpfs', TMP]
    empty = [p for p in EMPTY if os.path.isdir(p) and not os.path.islink(p)]
    for p in (*empty, *(h for h in homes if os.path.isdir(h))):
        a += ['--tmpfs', p]
    if os.path.isdir(run_user := f'/run/user/{os.getuid()}'):         # there, but empty: no user bus, no systemd, no gpg or ssh agent
        a += ['--perms', '0700', '--dir', run_user]
    if net and os.path.isdir('/run/systemd/resolve'):                 # /etc/resolv.conf points in there
        a += ['--ro-bind', '/run/systemd/resolve', '/run/systemd/resolve']
    a += ['--dir', os.path.join(home, '.cache'), '--tmpfs', root]
    try:
        names = sorted(os.listdir(root))
    except PermissionError:                                           # another account's hub: the empty folder hides it all the same
        names = []
    for name in names:                             # there, but empty: "does it exist" gives the answer of this host
        if name not in ROOT_TOOLS and os.path.isdir(os.path.join(root, name)):
            a += ['--dir', os.path.join(root, name)]
    for p in (*(os.path.join(home, r) for r in HOME_TOOLS), *(os.path.join(root, r) for r in ROOT_TOOLS)):
        if os.path.isdir(p):
            a += ['--ro-bind', p, p]
    for p in private:                                                 # after the tool folders: one of them may hold it
        if os.path.isdir(p):
            a += ['--tmpfs', p]
    for flag, group in (('--ro-bind', (*read, *own)), ('--bind', write)):
        for p in group:
            if os.path.exists(p):
                a += [flag, os.path.realpath(p), p]
    a += ['--bind' if write_workdir and workdir != repo else '--ro-bind', workdir, workdir, *git]
    for p in dict.fromkeys((root, *empty)):                           # last: a write into a hidden folder fails instead of vanishing
        if p != '/var/tmp' and p not in homes:
            a += ['--remount-ro', p]
    a += ['--chdir', workdir, *SPACES, *([] if net else ['--unshare-net']), '--clearenv']
    for k, v in sorted(clean_env(dict(os.environ if env is None else env), home, keep_env, net).items()):
        a += ['--setenv', k, v]
    return a + ['--'], None


def account_args(bwrap, workdir, repo):
    """test_sandbox.mode off: the whole account as it is, but no way to a process outside that can become root. The right to gain root is
    gone in here only: the user's systemd or Docker would start something outside. So /run is empty, other processes are not visible
    (/proc/<pid>/root leads to their /run), and all that the strict mode never opens for writing is read-only as far as it exists: sign-ins, programs
    and start files of the account, the main folder, Avalon's code and its own folders (other work copies, state)."""
    workdir, repo = map(os.path.realpath, (workdir, repo))
    a = [bwrap, '--bind', '/', '/', '--dev-bind', '/dev', '/dev', '--proc', '/proc', '--tmpfs', '/run']
    if os.path.isdir('/run/systemd/resolve'):
        a += ['--ro-bind', '/run/systemd/resolve', '/run/systemd/resolve']
    keep = [repo, *map(paths.get, ('CORE', 'ENGINE', 'NODE_CONFIG')), *_private()]
    for home in dict.fromkeys((os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir), os.path.realpath(os.path.expanduser('~')))):
        keep += [*(os.path.join(home, r) for r in (*NEVER_HOME, *STARTUP, *HOME_TOOLS)), *glob.glob(f'{glob.escape(home)}/.cache/avalon-*')]
    keep = [p for p in dict.fromkeys(map(os.path.realpath, keep)) if os.path.isdir(p) or os.path.isfile(p)]       # of a link: what it leads to
    above = {str(d) for p in keep for d in pathlib.Path(p).parents if d != d.parent and os.access(d.parent, os.W_OK)}
    for flag, group in (('--bind', sorted(above)), ('--ro-bind', keep)):  # a mount point cannot be renamed: nobody puts another folder in its place
        for p in group:
            a += [flag, p, p]
    a += ['--bind', workdir, workdir] if workdir != repo else []       # after them: it may lie in one of them, or be Avalon's code itself
    return [*a, *git_mounts(workdir, repo)[0], '--chdir', workdir, *SPACES, '--']


def wrap(cmd, workdir, repo, *, root, bwrap=None, setpriv=None, probe=usable, off=False, **kw):
    bwrap = bwrap or find_bwrap(kw.get('home'))
    args, problem = bwrap_args(workdir, repo, bwrap=bwrap or 'bwrap', root=root, **kw)
    if problem:                                                       # first: a refusal does not depend on what is installed
        return Wrapped([], 'refused', problem)
    setpriv = setpriv or shutil.which('setpriv')                      # bwrap sets no_new_privs itself; this holds when bwrap is setuid too
    ok, why = probe(bwrap)
    env = clean_env(dict(os.environ if kw.get('env') is None else kw['env']), os.path.realpath(kw.get('home') or os.path.expanduser('~')), kw.get('keep_env', ()), kw.get('net', False))
    if not ok:                                                        # the CPU queue reads this name as "in another process space"
        del env['AVALON_SANDBOX']
    # In both states: --clearenv alone leaves the caller's values readable inside, in /proc/1/environ (bwrap itself is process 1)
    front = [shutil.which('env') or '/usr/bin/env', '-i', *(f'{k}={v}' for k, v in sorted(env.items())), *([setpriv, '--no-new-privs', '--'] if setpriv else [])]
    if not ok:
        why = f'{OFF}the main folder and user services can be reached: {why}' if off else why
        return Wrapped(front + list(cmd), 'partial', why + ('' if setpriv else '; setpriv is missing too'))
    if off or ok == PLAIN:
        why = OFF + CLOSED if off else f'only {CLOSED}: {why}'
        return Wrapped(front + account_args(bwrap, workdir, repo) + list(cmd), 'partial', why)
    if ok == OPEN and not kw.get('net'):
        args, _ = bwrap_args(workdir, repo, bwrap=bwrap, root=root, **dict(kw, net=True))
        return Wrapped(front + args + list(cmd), 'partial', f'the network of this machine is open: {why}')
    return Wrapped(front + args + list(cmd), 'isolated', 'network: ' + ('host' if kw.get('net') else 'loopback only'))


# ---- the lines of a test step
SETTINGS = {'mode': 'on', 'network': 'loopback', 'read': [], 'write': [], 'env': [], 'fetch': ''}
OFF = 'switched off for this project (test_sandbox.mode); '
CLOSED = 'root, user services and changes to the main folder stay closed'
TREE_ENV = 'AVALON_TEST_TREE_LOG'                                     # = test_loops.LOG_TREE_ENV


def settings(project):
    """test_sandbox of the project entry the caller hands in, never of a file in the work copy. Unknown values: the strict default."""
    got = (project or {}).get('test_sandbox')
    got = got if isinstance(got, dict) else {}
    names = lambda v: list(v) if isinstance(v, list) and all(isinstance(x, str) and x for x in v) else []      # noqa: E731
    return {'mode': 'off' if got.get('mode') == 'off' else 'on', 'network': 'host' if got.get('network') == 'host' else 'loopback',
            **{k: names(got.get(k)) for k in ('read', 'write', 'env')}, 'fetch': got['fetch'].strip() if isinstance(got.get('fetch'), str) else ''}


def first_line(state, detail):
    return f'[sandbox] {"NOT RUN" if state == "refused" else state}: {" ".join(detail.split())}'


STARTED = '[sandbox] the tests start now'
TESTED = ('test', 'verify', 'deploy', 'final', 'check-report')         # steps whose line in the history names the isolation of their runs


def _partial(st):
    """Kind of isolation of the last run when its tests started without the full one, else ''. st['sandbox_run'] = [kind, file that exists since the
    tests started, or None when they did for sure]; None = counted already or isolated. A record from before this field has only st['sandbox']."""
    kind, started = (st['sandbox_run'] or ('', None)) if 'sandbox_run' in st else (st.get('sandbox') or '', None)
    return ' '.join(kind.split()) if kind.startswith('partial: ') and (not started or os.path.exists(started)) else ''


def settle(st):
    """The last run is over: count it once, for its step (sandbox_step) and for the whole card (sandbox_partial; a later isolated run changes neither)."""
    if kind := _partial(st):
        st.setdefault('sandbox_partial', kind)
        st['sandbox_step'] = kind
    if 'sandbox' in st:
        st['sandbox_run'] = None


def noted(st, summary):
    """Summary of a finished card: names the isolation when tests of any run had less than the full one, also in an earlier record of the card."""
    settle(st)
    kind, runs = st.get('sandbox_partial'), os.path.join(glob.escape(paths.get('STATE')), 'quest-runs')
    for name in (f'parked/{st["id"]}.json', f'done/{st["id"]}.json', f'sent-back/{st["id"]}-*.json'):
        for path in glob.glob(os.path.join(runs, name)):
            with contextlib.suppress(OSError, ValueError, AttributeError), open(path) as f:
                old = json.load(f)
                kind = kind or old.get('sandbox_partial') or _partial(old)
    if not kind:
        return summary
    st['sandbox_partial'] = kind
    return f'tests ran without full isolation ({kind[:160]}); {summary}'


def row_note(st, ctx, summary):
    """Summary of one step in the history. ctx['run'] = st['sandbox_run'] when this tick began: another one now belongs to the step that starts."""
    if 'run' not in ctx or ctx['run'] == st.get('sandbox_run'):
        settle(st)
    kind = st.pop('sandbox_step', None) if ctx['step'] in TESTED else st.get('sandbox_partial') if ctx['step'] in ('done', 'confirm') else None
    return f'{summary[:400]}\ntests not fully isolated ({kind[:160]})' if kind else summary


def _log_state(path):
    """-> (state: detail, started) from a log of deploy.sh, or None. The first such line is ours. A partial run
    adds STARTED right after it: without that line (download failed, too slow, killed) no test ran."""
    with contextlib.suppress(OSError), open(path or '', errors='replace') as f:
        if line := next((x for x in f if x.startswith('[sandbox] ')), None):
            return line.strip().removeprefix('[sandbox] ').replace('NOT RUN: ', 'refused: ', 1), next(f, '').strip() == STARTED


def note_from_log(st):
    """deploy.sh started the suite itself: keep the isolation that its log names, also after success."""
    settle(st)
    if got := _log_state(st.get('log')):
        st['sandbox'] = got[0]
        st['sandbox_run'] = [got[0], None] if got[1] else None
        settle(st)


def running_note(st):
    """One sentence for the board while tests run with less than the full isolation: this run counts, not an earlier one."""
    state = st.get('sandbox') or '' if runs_tests(st) else ''
    if st.get('step') == 'deploy' and not state:                       # deploy.sh runs the suite itself: only in that phase of it
        with contextlib.suppress(OSError), open(st.get('log') or '', errors='replace') as f:
            phase = [x for x in f if x.startswith('phase: ')][-1:]
            state = (_log_state(st['log']) or ('',))[0] if phase and phase[0].startswith('phase: tests running') else ''
    return 'Tests are not fully isolated' if st.get('pid') and state.startswith('partial: ') else None


def step_script(cmd, workdir, repo, project, env, *, root, own=(), build=None, tree=None, started=None, probe=usable):
    """-> (shell script, state, detail). Download (network) and build run inside; the commit of the build and the tree record outside, by the
    engine's own files; then cmd inside. build: {cmd, folder, message}; tree: file for the record; started: shell line that
    runs right before the tests of a partial run. One failed part stops the rest."""
    cfg, here = settings(project), os.path.dirname(os.path.abspath(__file__))
    off = cfg['mode'] == 'off'                                        # still refuses a tampered work copy, still no root
    ok = probe(find_bwrap())                                          # asked once: all parts run alike

    def box(c, net=False):
        return wrap(c, workdir, repo, root=root, net=net or off or cfg['network'] == 'host', env=env, keep_env=cfg['env'], own=own,
                    read=[os.path.expanduser(p) for p in cfg['read']], write=[os.path.expanduser(p) for p in cfg['write']], probe=lambda b: ok, off=off)
    fetch = box(['bash', '-c', cfg['fetch']], net=True) if cfg['fetch'] else None
    built, tests = box(['bash', '-c', build['cmd']]) if build else None, box(cmd)
    say = lambda state, why: 'echo ' + shlex.quote(first_line(state, why))      # noqa: E731
    if bad := next((w for w in (fetch, built, tests) if w and w.state == 'refused'), None):
        return f'{say("refused", bad.detail)}; exit {REFUSED}', *bad[1:]
    detail = tests.detail + ('; the download step has the network' if fetch else '')
    parts = [say(tests.state, detail), *([shlex.join(fetch.cmd)] if fetch else [])]
    if build:                                                         # exit code 128 and "refused: <work copy>": steps/test.py _commit_refused
        parts += [shlex.join(built.cmd), shlex.join([sys.executable, os.path.join(here, 'wt_git.py'), workdir, repo, build['folder'], build['message']])]
    if tree:                                                          # no record: the full suite simply runs again later
        parts.append(f'{{ {shlex.join([sys.executable, os.path.abspath(__file__), "tree", os.path.realpath(workdir), tree])}; true; }}')
    if started and tests.state == 'partial':
        parts.append(started)
    return ' && '.join([*parts, shlex.join(tests.cmd)]), tests.state, detail


def runs_tests(st):
    """Does the step start code of a branch or main's tests? Not decided by the test slot: a site restart starts deploy.sh with one."""
    step = st.get('step')
    return (step in ('test', 'verify', 'check-report') or step == 'deploy' and st.get('deploy_phase') == 'tests'
            or step == 'final' and st.get('final_mode') == 'cmd')


def not_run(st):
    """Why the last run was refused, None when it ran. Known since the start and read from the card: the exit code may come later than the
    question, and a test can print NOT RUN and exit with 97 too."""
    state, _, why = (st.get('sandbox') or '').partition(': ')
    return why if state == 'refused' and runs_tests(st) else None


def own_file(workdir, name):
    """Is it a normal file that really lies in the work copy? The runner reads it outside, where a link of the worker leads anywhere."""
    path = os.path.realpath(os.path.join(workdir, name))
    return not os.path.islink(workdir) and _holds(os.path.realpath(workdir), path) and os.path.isfile(path)


def launch_line(st, cmd, workdir, repo, project, env, *, harness=None, build=None, log=None, read=(), probe=usable):
    """What the runner starts for a test step; it adds the redirection to the log and the exit code file. Notes the isolation in st['sandbox'].
    harness: folder with the patched run.sh of each quest (test_duration.harness). Takes TREE_ENV out of env: the branch must not write that record."""
    own, tree = list(read), env.pop(TREE_ENV, None)
    tree = tree if env.get('AVALON_TEST_SLOT') == 'held' else None     # without a slot tests/run.sh may run only selected tests
    if harness and os.path.isdir(harness):
        own += [os.path.join(harness, d) for d in sorted(os.listdir(harness)) if d == st['id'] or d.startswith(st['id'] + '.')]
    settle(st)                                                         # the run before this one, in the same step
    if (started := log and log + '.started') and os.path.exists(started):
        os.remove(started)                                             # a restart in the same second
    text, state, detail = step_script(cmd, workdir, repo, project, env, root=paths.get('ROOT'), own=own, build=build, tree=tree, probe=probe,
                                      started=started and f': >{shlex.quote(started)}')
    st['sandbox'] = f'{state}: {detail}'
    st['sandbox_run'] = [st['sandbox'], started] if state == 'partial' else None
    if not log or state == 'refused':
        return f'( {text} )'
    return f'( {text}; r=$?; [ $r -eq 0 ] || {shlex.join([sys.executable, os.path.abspath(__file__), "explain", log])}; exit $r )'


def suite(repo, note=None):
    """hub-web/deploy.sh or checks.py found no pass for the code it looks at: all tests, in a temporary copy of repo with its uncommitted edits,
    because the folder itself is read-only inside. The test slot is taken out here: the sandbox cannot see who else has one.
    note: file number that gets the line with the isolation at once (deploy.sh shows the output only at the end). With it a pass of the whole suite on
    committed code is recorded too, so that the checks after the restart do not run it again; checks.py records its own."""
    import projects, quest_runner as R, test_duration, test_loops, test_select
    repo, st = os.path.realpath(repo), {'id': 'check-suite' if note is None else 'deploy-suite', 'repo': os.path.realpath(repo)}
    mode, args, slot = test_select.acquire([], repo)
    held = slot, test_select.record(mode, repo, args)                 # noqa: F841  both stay open, and locked, until the end
    try:
        sha = test_loops.rev(repo) or 'HEAD'                          # one commit for the copy, the edits and the record: main can move meanwhile
        copy, err = R.main_copy(st, sha)
        if err:
            print(err, file=sys.stderr)
            return 1
        edits = [x for x in wt_git.run(repo, 'diff', '--name-only', '--no-renames', '-z', sha, check=True).stdout.split('\0') if x]
        for name in edits:
            src, dst = os.path.join(repo, name), os.path.join(copy, name)
            if os.path.lexists(dst):
                os.remove(dst)
            if os.path.lexists(src):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst, follow_symlinks=False)
        env = dict(os.environ, AVALON_TEST_SLOT='held')
        started = None if note is None else f'echo {shlex.quote(STARTED)} >&{note} && exec {note}>&-'      # closed: the tests cannot write there
        text, *got = step_script(['tests/run.sh', *args], copy, repo, projects.get(projects.DEFAULT), env, root=paths.get('ROOT'), started=started)
        if note is not None:
            os.write(note, (first_line(*got) + '\n').encode())
        limit = env.get(test_duration.ENV) or test_duration.limit(f'{repo}/tests/run.sh')
        fds = () if note is None or got[0] != 'partial' else (note,)
        rc = subprocess.run(['bash', '-c', text], cwd=copy, env=env, timeout=int(limit) + 30, pass_fds=fds).returncode      # run.sh ends itself before that
        if rc == 0 and note is not None and mode != 'selected' and not args and set(edits) <= {'backlog/tasks.json'} and (tree := test_loops.tree(repo, sha)):
            test_loops._save_pass(tree, sha)                          # no test reads the live Backlog (test_loops.same_code)
        return rc
    except subprocess.TimeoutExpired:
        return 124
    finally:
        R.drop_main_copy(st)


HINTS = (
    (r'Read-only file system|EROFS', 'read-only folder: write below $TMPDIR or in the work copy, or name the folder in test_sandbox.write'),
    (r'Temporary failure in name resolution|Network is unreachable|ENETUNREACH|EAI_AGAIN|Could not resolve host|no such host|ECONNREFUSED|Connection refused'
     r'|ENOTCACHED|only-if-cached|GOPROXY=off|--offline was specified|no matching distribution found',
     'no network: only 127.0.0.1 inside the run exists. Download in test_sandbox.fetch, or set test_sandbox.network to "host"'),
    (r'docker\.sock|Cannot connect to the Docker daemon|podman', 'no Docker: its socket equals root on this machine. Run this suite in CI (test_runners)'),
    (r'no new privileges|must be setuid root', 'no root: never available in a test run'),
    (r'Failed to connect to (?:\w+ )*(?:scope )?bus|DBUS_SESSION_BUS_ADDRESS', "no user services: the user's systemd and D-Bus are hidden. Use a fake systemctl on PATH"),
)


def explain(text):
    """One line per kind of refusal in the log of a failed run; our own lines in it do not count."""
    text = '\n'.join(x for x in text.splitlines() if not x.startswith('[sandbox]'))
    return [say for rx, say in HINTS if re.search(rx, text, re.I)]


CHECK = r'''
import json, os, socket, subprocess, sys, tempfile
P = json.loads(sys.argv[1])
def attempt(fn, *a):
    try: return fn(*a)
    except (OSError, subprocess.SubprocessError): return None
def write(d): fd, p = tempfile.mkstemp(prefix='.sandbox-probe-', dir=d); os.close(fd); os.remove(p); return True
def writes(d): return bool(attempt(write, d))
def entries(p): return attempt(lambda: len(os.listdir(p)))
def runs(*cmd): return bool(attempt(lambda: subprocess.run(cmd, capture_output=True, timeout=20).returncode == 0))
print(json.dumps({'state': P['state'],
    'writable': {p: writes(p) for p in P['write']}, 'git_pointer_writable': os.access(P['workdir'] + '/.git', os.W_OK),
    'entries': {p: entries(p) for p in P['list']},
    'docker_socket': os.path.exists('/run/docker.sock'), 'user_systemd': runs('systemctl', '--user', 'show-environment'), 'root': runs('sudo', '-n', 'true'),
    'network': [n for _, n in socket.if_nameindex()], 'processes': attempt(lambda: sum(p.isdigit() for p in os.listdir('/proc'))), 'environment': sorted(os.environ)}, indent=1))
'''


def check_plan(workdir, repo, root, state):
    """What `check` tries: the folders this machine and this project really use, not the usual places."""
    home, (workdir, repo) = os.path.expanduser('~'), map(os.path.realpath, (workdir, repo))
    lists = [*(os.path.join(home, x) for x in ('.ssh', '.config', '.claude', '.local/share', '.local/state')), *_private(),
             f'/run/user/{os.getuid()}', os.path.join(root, 'inbox')]
    return {'state': state, 'workdir': workdir, 'list': list(dict.fromkeys(lists)),
            'write': list(dict.fromkeys((workdir, home, TMP, '/etc', root, repo, os.path.realpath(wt_git._common(repo)))))}


def main(argv):
    if argv[:1] == ['explain'] and len(argv) == 2:
        with open(argv[1], errors='replace') as f:
            for say in explain(f.read()):
                print(f'[sandbox] if a failure above comes from the isolation: {say}')
        return 0
    if argv[:1] == ['tree'] and len(argv) == 3:
        import test_loops
        test_loops.write_tree(argv[1], argv[2])
        return 0
    if argv[:1] == ['suite'] and len(argv) in (2, 3):
        return suite(argv[1], *map(int, argv[2:]))
    if not (argv[:1] == ['check'] and len(argv) == 3 or argv[:1] == ['run'] and argv[3:4] == ['--'] and argv[4:]):
        print(__doc__, file=sys.stderr)
        return 2
    root = paths.get('ROOT')
    w = wrap(argv[4:], argv[1], argv[2], root=root)
    print(f'[sandbox] {w.state}: {w.detail}', file=sys.stderr, flush=True)
    if w.state == 'refused':
        return REFUSED
    cmd = w.cmd if argv[0] == 'run' else [*w.cmd, sys.executable, '-c', CHECK, json.dumps(check_plan(argv[1], argv[2], root, w.state))]
    return subprocess.run(cmd, cwd=argv[1], start_new_session=True).returncode       # own session: no typing into the caller's terminal


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
