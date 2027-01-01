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


def start_ticks(pid):
    """Start time of a process in clock ticks since boot (field 22 of /proc/<pid>/stat); None when it is gone or there is no /proc.
    The name in that line is cut at 15 bytes, also in the middle of a character: never decode it strictly."""
    try:
        with open(f'{PROC}/{pid}/stat', errors='replace') as f:
            return f.read().rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def _lstart(pid):
    """The same without /proc (macOS): the date ps prints, '' when the process is gone; OSError when ps itself cannot be asked."""
    try:
        return subprocess.run(['ps', '-o', 'lstart=', '-p', str(pid)], capture_output=True, text=True, timeout=10,
                              env={'PATH': os.environ.get('PATH', os.defpath), 'LC_ALL': 'C', 'TZ': 'UTC'}).stdout.strip()
    except subprocess.SubprocessError as e:
        raise OSError(f'ps failed: {e}') from e


def _boot():
    """Changes with every restart: the boot id and the number space processes live in (WSL and containers restart with the same kernel);
    without /proc the start of process 1."""
    if not os.path.isdir(PROC):
        return _lstart(1)
    with open(f'{PROC}/sys/kernel/random/boot_id') as f:
        return f'{f.read().strip()}/{os.readlink(f"{PROC}/self/ns/pid")}'


def born(pid):
    """What tells this process from a later one with the same number: [boot, start], start None when it is gone. None = cannot be read here."""
    try:
        return [_boot(), (start_ticks(pid) if os.path.isdir(PROC) else _lstart(pid)) or None]
    except OSError:
        return None


def run_pid(st):
    """The process number stored in a run record (pid, pid_born from launch), or None when it no longer stands for that run: another process
    has the number now, or it is from before a restart. Ask this before trusting or signalling a stored number. A record without
    pid_born (older) and a host where nothing can be read: the number as it is."""
    pid, was = (st or {}).get('pid'), (st or {}).get('pid_born')
    if not (pid and was and was[1] and (now := born(pid))):
        return pid
    # gone but the same boot: its number may still name the session of processes it left behind, which _sweep removes
    return pid if now[0] == was[0] and now[1] in (None, was[1]) else None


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
        with contextlib.suppress(OSError, ValueError, IndexError), open(f'/proc/{name}/stat', errors='replace') as f:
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
