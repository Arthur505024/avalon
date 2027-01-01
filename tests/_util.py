"""Shared test helpers. Every test file imports this first: it makes HOME a temporary folder, so no test touches real state."""
import atexit, contextlib, functools, importlib.machinery, importlib.util, json, os, pwd, shutil, signal, subprocess, sys, tempfile, time, unittest
from unittest.mock import patch

CORE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
REAL_HOME = pwd.getpwuid(os.getuid()).pw_dir
_source_paths = [
    f'{CORE}/hub-web', f'{CORE}/orchestration', f'{CORE}/skills/dispatch', f'{CORE}/skills/claude-usage',
]
sys.path[:] = _source_paths + [path for path in sys.path if path not in _source_paths]

import paths

PATH_DEFAULTS = dict(paths.DEFAULTS)
_core_default = PATH_DEFAULTS['CORE'] or os.path.join(PATH_DEFAULTS['ROOT'], 'core')
MAIN_CHECKOUT = os.path.realpath(os.path.join(REAL_HOME, _core_default.removeprefix('~/')))
STATE_REL = PATH_DEFAULTS['STATE'].removeprefix('~/')

# Outer AVALON_* overrides would make paths.py resolve to real folders: remember them as forbidden places, then clear all but run.sh's own flags.
_LIMIT_ENV = os.environ.get('AVALON_TEST_TIMEOUT_S', '')    # time limit from run.sh or the scheduler: read it before AVALON_* is cleared below
def _outer_dirs(key):    # expand ~ to both homes: the caller's HOME (temporary under run.sh) and the real one (what the outer value meant)
    v = os.environ.get(key)
    if not v:
        return []
    return list(dict.fromkeys([os.path.expanduser(v), os.path.join(REAL_HOME, v[2:]) if v[:2] == '~/' else v]))
_OUTER_STATE = _outer_dirs('AVALON_STATE')
_OUTER_CORE = _outer_dirs('AVALON_CORE')    # the code folder: tests read it, only writes are blocked
for _k in [k for k in os.environ if k.startswith('AVALON_') and k != 'AVALON_TESTS_RUNNING']:
    del os.environ[_k]
os.environ.pop('XDG_CONFIG_HOME', None)    # git then reads its settings under the temporary HOME, not the caller's folder (a CI runner's may be unreadable: git warns)
# The code folder is always the checkout this test runs from. Code that asks "is this the live folder?" (for example the live
# check in dispatch) then behaves the same in a work copy and in the live folder. A test of the default value clears AVALON_CORE itself.
os.environ['AVALON_CORE'] = CORE
os.environ.setdefault('AVALON_TESTS_RUNNING', '1')    # also without run.sh: guards that read this flag (aistudio, notify: no connections) stay on

# when tests run with python3 -m unittest and not run.sh (which replaces HOME already), replace HOME here
if os.path.realpath(os.environ.get('HOME') or REAL_HOME) == os.path.realpath(REAL_HOME):
    _h = tempfile.mkdtemp(prefix='avalon-test-home-')
    os.environ['HOME'] = _h
    atexit.register(shutil.rmtree, _h, True)
os.environ.pop('XDG_CONFIG_HOME', None)    # git reads it before HOME: the caller's folder (another user's in CI) must not count
assert os.path.realpath(os.path.expanduser('~')) != os.path.realpath(REAL_HOME), 'tests must not run with the real HOME'

# Second safety net: any open, move, delete, mkdir or listdir of this process inside the real state folder raises an error.
# Compare the string prefix first (cheap) and call realpath only on a match, so the suite stays fast.
REAL_STATE = os.path.join(REAL_HOME, STATE_REL)
def _prefixes(dirs):
    return tuple({q for d in dirs for q in (os.path.abspath(d) + os.sep, os.path.realpath(d) + os.sep)})


_REAL_STATE_PREFIXES = _prefixes([REAL_STATE, *_OUTER_STATE])
_CORE_PREFIXES = _prefixes(_OUTER_CORE)    # may be read, not written (except the paths of this work copy)
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
_GUARDED_EVENTS = frozenset(('open', 'os.rename', 'os.replace', 'os.remove', 'os.mkdir', 'os.listdir', 'os.scandir', 'shutil.rmtree'))


def _touches_real_state(path, prefixes=None):
    prefixes = prefixes or _REAL_STATE_PREFIXES
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    elif not isinstance(path, str):
        if not hasattr(path, '__fspath__'):
            return False        # fd、None
        path = os.fsdecode(os.fspath(path))
    p = os.path.abspath(path) + os.sep
    if not p.startswith(prefixes):
        return False
    return (os.path.realpath(path) + os.sep).startswith(prefixes)


def _inside_worktree(path):
    try:
        return (os.path.realpath(os.fsdecode(path)) + os.sep).startswith(CORE + os.sep)
    except (TypeError, ValueError):
        return True


def _state_guard(event, args):
    if event in _GUARDED_EVENTS:
        for a in args[:2] if event in ('os.rename', 'os.replace') else args[:1]:
            if _touches_real_state(a):
                raise RuntimeError(f'test touched the real state folder ({event}): {a}')
        if _CORE_PREFIXES:
            writes = event != 'open' or (len(args) > 2 and isinstance(args[2], int) and args[2] & _WRITE_FLAGS)
            a = args[0] if args else None
            if writes and not _inside_worktree(a) and _touches_real_state(a, _CORE_PREFIXES):
                raise RuntimeError(f'test wrote the real core folder ({event}): {a}')


sys.addaudithook(_state_guard)

# Third safety net: a test never signals a process it did not start. A made-up process number can be real: on a fresh CI
# runner numbers are low, and 4000 + n was the suite's own parent there (12-25: exit code 137 after two minutes, no failed test).
NO_PID = 1 << 22    # made-up process numbers start here: Linux gives out none this high (PID_MAX_LIMIT), macOS stops at 99998
_TEST_PID = os.getpid()
_RUN_KEY = 'STARTED_BY_TEST'        # what this process starts inherits the mark, so an orphan can be told from a stranger (safe_env keeps it)


class ForeignSignal(AssertionError):
    """The code under test tried to signal a process that this test run did not start."""


def _proc(pid):
    """(parent, process group, start time) from /proc; None = no such process (or no /proc: then nothing is checked)."""
    try:
        with open(f'/proc/{pid}/stat', encoding='utf-8', errors='replace') as f:      # the name in brackets may hold anything
            v = f.read().rsplit(')', 1)[1].split()
        return int(v[1]), int(v[2]), int(v[19])
    except (OSError, IndexError, ValueError):
        return None


def _marked(pid, _sleep=time.sleep):
    """Does the process carry our mark? A dead one that nobody collected yet has no memory left (its environment is then refused,
    like a stranger's): nothing to protect there. One in the middle of exec may show no environment yet: ask again, at most a second."""
    for _ in range(200):
        env = None
        try:
            with contextlib.suppress(PermissionError), open(f'/proc/{pid}/environ', 'rb') as f:
                env = f.read()
            with open(f'/proc/{pid}/statm', encoding='utf-8') as f:
                if f.read().startswith('0 '):
                    return True
        except (FileNotFoundError, ProcessLookupError):
            return True
        if env != b'':
            return env is not None and _MARK in env      # None: another user's process
        _sleep(0.005)
    return False


def _started_here(pid):
    """Is pid a process of this test run? Yes when it descends from the test process, or when it is an orphan of it: younger,
    its line ends at one of our own ancestors (init, or the reaper in run.sh), and it or its parent carries our mark."""
    me, line, up = _proc(_TEST_PID), {_TEST_PID}, _TEST_PID
    while (p := _proc(up)) and p[0] > 0 and p[0] not in line:
        up = p[0]
        line.add(up)
    if pid in line:
        return False            # the test process itself, timeout, run.sh, the shell of the CI job ...
    marked = False
    while (p := _proc(pid)) and me and (p[2], pid) > (me[2], _TEST_PID):      # start times count in 10 ms steps: the number decides a tie
        if p[0] == _TEST_PID:
            return True
        marked = marked or _marked(pid)
        if p[0] in line or p[0] == 0:
            return marked
        pid = p[0]
    return p is None            # ended meanwhile: the kernel answers with "no such process"


def _signal_guard(name, real):
    @functools.wraps(real)
    def guarded(pid, sig):
        if sig and isinstance(pid, int):
            if name == 'kill' and pid > 0:
                hit = [pid]
            else:               # a process group: killpg(n), kill(-n); 0 = our own group, 1 = every process there is
                group = abs(pid) or os.getpgrp()
                hit = [_TEST_PID] if group in (1, os.getpgrp()) else [
                    int(d) for d in (os.listdir('/proc') if os.path.isdir('/proc') else ()) if d.isdigit() and (_proc(d) or (0, 0))[1] == group]
            for p in hit:
                if not _started_here(p):
                    raise ForeignSignal(f'os.{name}({pid}, {signal.Signals(sig).name}) would hit process {p}, which this test did not start; '
                                        'a made-up process number is _util.NO_PID + n')
        return real(pid, sig)
    return guarded


_MARK = '{}-{};'.format(_TEST_PID, (_proc(_TEST_PID) or (0, 0, 0))[2]).encode()
os.environ[_RUN_KEY] = os.environ.get(_RUN_KEY, '') + _MARK.decode()       # an outer test process keeps its own mark
os.kill, os.killpg = _signal_guard('kill', os.kill), _signal_guard('killpg', os.killpg)

# Avalon caches its settings on import, so clear the caller's test-site environment first.
os.environ.pop('HUB_WEB_PORT', None)
os.environ.pop('AVALON_TEST_OWNER', None)

if CORE != MAIN_CHECKOUT:
    class _WorktreePathFinder(importlib.machinery.PathFinder):
        """A guarded module may put the main folder back on sys.path; tests in a work copy still skip it."""

        @classmethod
        def find_spec(cls, fullname, path=None, target=None):
            local_paths = []
            for entry in sys.path if path is None else path:
                if isinstance(entry, str):
                    resolved = os.path.realpath(entry)
                    if resolved != MAIN_CHECKOUT and not resolved.startswith(MAIN_CHECKOUT + os.sep):
                        local_paths.append(entry)
            return super().find_spec(fullname, local_paths, target)

    _finder_index = sys.meta_path.index(importlib.machinery.PathFinder)
    sys.meta_path[_finder_index] = _WorktreePathFinder


def load(name, path):
    """Load a script without a .py suffix (vault, dispatch), or a module at any path."""
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def skipUnless(*files):
    """Decorator for a test that reads a file which the public repository leaves out: there it is skipped and says why. The name keeps the check
    against added skip marks (quest_runner.SKIP_MARK) working."""
    gone = [f for f in files if not os.path.exists(os.path.join(CORE, f))]
    return unittest.skipIf(gone, 'not in this copy: ' + ', '.join(gone))


def golden_placeholders(root):
    """Golden files hold no host paths: <ROOT> is the install folder of the tested code, <STATE_REL> is the state folder below the home folder."""
    return {'<ROOT>': root, '<STATE_REL>': STATE_REL}


def load_golden(path, root):
    """Read a golden file and replace the placeholders with this machine's values."""
    with open(path, encoding='utf-8') as f:
        text = f.read()
    for k, v in golden_placeholders(root).items():
        text = text.replace(k, v)
    return json.loads(text)


def to_golden_text(text, root):
    """When recording, turn this machine's values back into placeholders, longest first."""
    for k, v in sorted(golden_placeholders(root).items(), key=lambda kv: -len(kv[1])):
        text = text.replace(v, k)
    return text


def fixture_config(name='scheduler.json', load=False):
    """A frozen settings file in tests/fixtures/: returns its path, or its content with load=True. Tests read these, never the real settings."""
    path = f'{CORE}/tests/fixtures/{name}'
    if not load:
        return path
    with open(path) as f:
        return json.load(f)


def use_fixture_policy(test, *mods):
    """Point every module constant read from policy.json or capabilities.json to the frozen copies in tests/fixtures; restored after the test."""
    for m in mods:
        if hasattr(m, 'POLICY'):
            pats = [patch.object(m, a, fixture_config(n)) for a, n in (('POLICY', 'policy.json'), ('CAPS', 'capabilities.json')) if hasattr(m, a)]
        else:   # a module with no constant that reads {HERE}/policy.json directly (improve): intercept the read
            real, live = m.rjson, os.path.join(m.HERE, 'policy.json')
            pats = [patch.object(m, 'rjson', lambda p, *a, **k: real(fixture_config('policy.json') if p == live else p, *a, **k))]
        for p in pats:
            p.start()
            test.addCleanup(p.stop)


def load_improve_gate(test, improve):
    """Get the work copy's gate through improve's own loader; the cache is restored after the test."""
    cache = patch.object(improve, '_gate_mod', None)
    cache.start()
    test.addCleanup(cache.stop)
    with patch.object(improve, 'CORE', CORE):
        gate = improve._gate()
    test.assertEqual(os.path.realpath(gate.__file__), f'{CORE}/skills/jev/gate.py')
    return gate


def safe_env(home, **extra):
    """Environment for child processes: temporary HOME and only the system PATH, so no AI tool is found, and no agent identity."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(('AVALON_', 'HUB_WEB_', 'CLAUDE', 'GEMINI'))}
    env.update(HOME=home, PATH='/usr/bin:/bin', GIT_CONFIG_NOSYSTEM='1', LANG='C.UTF-8')
    env.update(extra)
    return env

# Safety net: 20 seconds before run.sh's limit (or its timeout ends us first), print the stack of every thread and exit.
import faulthandler
def _limit_s(v=None, default=900):
    """run.sh's limit in seconds (AVALON_TEST_TIMEOUT_S), read before the environment is cleared; 900 when unset or not a positive integer."""
    v = _LIMIT_ENV if v is None else v
    return int(v) if v.isdigit() and int(v) > 0 else default
def _dump_after(lim):
    """Print the stacks 20 seconds before the limit; when run.sh passes a small remaining time (selected files), keep at least half of it."""
    return max(lim - 20, lim // 2, 1)
faulthandler.dump_traceback_later(_dump_after(_limit_s()), exit=True)    # fallback 900 → 880 s (measured 2026-12-08: 134 s idle, 197–212 s in scheduler runs)


BROWSER_TIMEOUT = 90    # longest wait in seconds for one node/playwright child, so that one stuck browser cannot use up the time of the whole suite
BROWSER_GRACE = 5       # for children started at import: the 90 seconds count from the start; if they are already over, wait only this much longer

def browser_popen(argv, **kw):
    """Start a node/playwright child and record the start time; the 90 seconds of browser_output count from here."""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kw)
    proc.started = time.monotonic()
    return proc

def browser_output(proc, timeout=BROWSER_TIMEOUT):
    """Return (stdout, stderr) of a node/playwright child; `timeout` seconds after its start, kill it and fail only the calling test class."""
    started = getattr(proc, 'started', None)
    wait = timeout if started is None else max(timeout - (time.monotonic() - started), min(BROWSER_GRACE, timeout))
    try:
        return proc.communicate(timeout=wait)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise AssertionError(f'browser subprocess hung: no result within {timeout} s of its start (killed); only this test class fails')


# Import graph of the real repository (orchestration/test_select.build). It scans every tracked file and takes 3 to 12 seconds.
# The repository does not change during a run, so build it once, on first use, and share it. Callers only read it.
_REPO_GRAPHS = {}


def repo_graph(test_select, root=None):
    """(graph, broken) for the checkout at root (default: test_select.REPO), built on first use."""
    key = os.path.realpath(root or test_select.REPO)
    if key not in _REPO_GRAPHS:
        _REPO_GRAPHS[key] = test_select.build(root or test_select.REPO)
    return _REPO_GRAPHS[key]


def hub_folder(test):
    """An empty hub folder for a test whose test steps really start: without one the sandbox refuses them, and not every machine has it."""
    d = tempfile.mkdtemp()
    test.addCleanup(shutil.rmtree, d, True)
    test.enterContext(patch.dict(os.environ, {'AVALON_ROOT': d}))


def plain_launch_line(st, cmd, workdir, repo, project, env, build=None, **kw):
    """Stand-in for test_sandbox.launch_line where the folders are made up or the shell line is compared: the same parts, no sandbox."""
    import test_loops
    return test_loops.run_line(cmd, env, workdir, repo, build)


def fs_clock():
    """The clock that stamps new files. Tests that compare mtime with time.time() pin it here, so a shifted process clock does no harm."""
    fd, p = tempfile.mkstemp(prefix='fsclock-')
    try:
        return os.fstat(fd).st_mtime
    finally:
        os.close(fd)
        os.remove(p)
