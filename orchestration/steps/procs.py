"""Find and stop processes, without using the runner. _procs reads /proc (on macOS: ps); _session_tree and _sweep catch everything a run left
behind. quest_runner imports these names. psi and host_pressure are the readings for the scheduler."""
import contextlib, os, re, signal, subprocess

PROC = '/proc'


def _alive(pid):
    """Does this pid exist? A zombie counts, as it does in /proc."""
    if not pid or os.path.isdir(PROC):
        return bool(pid) and os.path.exists(f'{PROC}/{pid}')
    try:
        os.kill(pid, 0)
    except PermissionError:                     # belongs to another user: it exists
        return True
    except (OSError, TypeError, OverflowError):
        return False
    return True


def _ps():
    """_procs without /proc, with the same fields. The session comes from getsid, because ps on macOS does not print it.
    A failing ps raises OSError: it must not look like "nothing is running"."""
    try:
        out = subprocess.run(['ps', '-axo', 'pid=,ppid=,pgid=,stat='], capture_output=True, text=True, timeout=10, check=True).stdout
    except subprocess.SubprocessError as e:
        raise OSError(f'ps failed: {e}') from e
    for pid, ppid, pgid, stat in (line.split()[:4] for line in out.splitlines() if line.strip()):
        with contextlib.suppress(OSError):      # ended just now
            yield int(pid), [stat[0], ppid, pgid, str(os.getsid(int(pid)))]


def _procs():
    """Yields (pid, fields of /proc/<pid>/stat after the name): [1] parent, [2] group, [3] session."""
    if not os.path.isdir(PROC):
        yield from _ps()
        return
    for name in os.listdir('/proc'):
        with contextlib.suppress(OSError, ValueError, IndexError), open(f'/proc/{name}/stat') as f:
            yield int(name), f.read().rsplit(')', 1)[1].split()


def _session_tree(pid):
    """Processes of the session pid, and all descendants of them and of pid. Needed because timeout opens a new group and dispatch a new session."""
    if not (isinstance(pid, int) and 1 < pid != os.getsid(0)):
        return []
    ppid, out = {}, []
    for k, f in _procs():
        ppid.setdefault(int(f[1]), []).append(k)
        int(f[3]) == pid and out.append(k)
    todo = out + [pid]
    while todo:
        out += (todo := [c for p in todo for c in ppid.get(p, []) if c not in out])
    return [k for k in out if k != os.getpid()]


def _sweep(pid, known=()):
    """Kill what a run left behind. The outer shell has ended, so everything that lives in its session or below is an orphan.
    Two passes: a process may fork while the first one kills."""
    for k in known:
        with contextlib.suppress(OSError):
            os.kill(k, signal.SIGKILL)
    for _ in range(2):
        for k in _session_tree(pid):
            with contextlib.suppress(OSError):
                os.kill(k, signal.SIGKILL)


def psi(kind):
    """some avg10 of /proc/pressure/<kind>, or None."""
    try:
        with open(f'/proc/pressure/{kind}') as f:
            m = re.search(r'^some .*?avg10=([\d.]+)', f.read(), re.M)
        return float(m.group(1)) if m else None
    except OSError:
        return None


def host_pressure(cpu, mem, root='/proc/pressure'):
    """Pressure of the machine. load_per_cpu only where there is no PSI (macOS). PSI that cannot be read stays unknown: nothing starts."""
    got = {'psi_cpu': cpu, 'psi_mem': mem}
    if cpu is None and mem is None and not os.path.exists(root):
        with contextlib.suppress(OSError):
            got['load_per_cpu'] = os.getloadavg()[0] / (os.cpu_count() or 1)      # not rounded: 0.996 must not become 1.0 and block a start
    return got
