"""Check live activity before building or restarting hub-web."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys


def blocking_jobs(state, external, own_pid=None, independent=0):
    """independent: dispatches left out of external because they do not need hub-web (see independent_of_site);
    the site's full-state total may still include them, so they come off that total too."""
    total = state['jobs_running']
    site = state.get('site_jobs_running')
    if type(total) is not int or total < 0:
        raise ValueError('invalid total job count')
    if 'site_jobs_running' not in state:
        return max(total, len(external))
    if type(site) is not int or not 0 <= site <= total:
        raise ValueError('invalid site job count')
    excluded = int(own_pid in external)
    return max(total - independent - excluded, site + len(external) - excluded)


DISPATCH = re.compile(
    r'^(?:(?:\S*/)?python3(?:\.\d+)?\s+)?(?:\S*/)?dispatch ask(?:\s|$)'
)


def dispatch_options(args):
    """Options of a `dispatch ask` argv (python3 prefix allowed), stopping at `--`; None if it is not one."""
    if args and re.fullmatch(r'python3(?:\.\d+)?', Path(args[0]).name):
        args = args[1:]
    if len(args) < 3 or Path(args[0]).name != 'dispatch' or args[1] != 'ask':
        return None
    opts = args[3:]
    return opts[:opts.index('--')] if '--' in opts else opts


INDEPENDENT_SOURCES = {'scheduler', 'avalon-request'}


def independent_of_site(pid, source, activity, site_dir):
    """True when restarting hub-web cannot hurt this dispatch, so it must not delay the restart.

    The scheduler service and the conductor start these themselves (--from scheduler / avalon-request) or
    in their own worktree (--worktree / --use-worktree): they write to that copy and report back through
    their own launcher, never through the website. Only the site's Talk jobs live inside the hub-web
    process tree and die with it, so any dispatch under hub-web still blocks. Unknown or unreadable
    cases block (conservative)."""
    try:
        opts = dispatch_options(activity.process_args(pid))
        if opts is None or not (source in INDEPENDENT_SOURCES
                                or any(o in ('--worktree', '--use-worktree') or o.startswith('--use-worktree=')
                                       for o in opts)):
            return False
        server = Path(site_dir, 'server.py').resolve()
        parent = activity.process_parent(pid)
        while parent > 1:
            cwd = Path(f'/proc/{parent}/cwd')
            if any(a.endswith('server.py') and Path(cwd, a).resolve() == server for a in activity.process_args(parent)[:3]):
                return False  # started by hub-web: a restart kills it
            parent = activity.process_parent(parent)
        return True
    except (OSError, ValueError, IndexError):
        return False


def running_dispatches(lines, activity, directory=None):
    for line in lines:
        fields = line.split(None, 2)
        if len(fields) != 3 or not DISPATCH.match(fields[2]):
            continue
        pid, account = int(fields[0]), fields[1]
        if directory and activity.stale(directory, pid):
            continue  # exited, or pid reused and the marker belongs to an older process
        try:
            args = activity.process_args(pid)
        except FileNotFoundError:
            continue  # exited since the ps snapshot
        if args == ['']:
            continue  # exited but still awaiting reap
        # Use NUL-separated argv. A task can contain spaces and flag-like text.
        opts = dispatch_options(args)
        if opts is None:
            continue
        source = None
        for i, arg in enumerate(opts):
            if arg.startswith('--from='):
                source = arg.partition('=')[2]
            elif arg == '--from':
                source = opts[i + 1] if i + 1 < len(opts) else None
        yield pid, account, source, '--conductor' in opts


def own_conductor(rows, requested, parent, activity, core):
    if not requested or not requested.isascii() or not requested.isdecimal():
        return None
    requested = int(requested)
    if not any(pid == requested and account == 'hub' and flagged
               and source in activity.CONDUCTOR_SOURCES for pid, account, source, flagged in rows):
        return None
    while parent > 1:
        if parent == requested:
            return requested if activity.round_parent(core, activity.process_parent(parent)) else None
        parent = activity.process_parent(parent)
    return None


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills' / 'dispatch'))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'orchestration'))
    import activity
    try:
        import paths  # where all host paths come from
    except ImportError:  # a copy with only hub-web and dispatch (as in the deploy tests): skip the leftover markers, the rest works
        paths = None

    try:
        state = json.load(sys.stdin)
        ps = subprocess.run(['ps', '-ww', '-eo', 'pid=,user:32=,args='],
                            capture_output=True, text=True, check=True, timeout=5)
        rows = list(running_dispatches(ps.stdout.splitlines(), activity,
                                       os.path.join(paths.STATE, 'dispatch-active') if paths else None))
        site_dir = Path(__file__).resolve().parent
        free = {pid for pid, account, source, _ in rows if account == 'hub' and source != 'arthur'
                and independent_of_site(pid, source, activity, site_dir)}
        external = {pid for pid, account, source, _ in rows
                    if (account != 'hub' or source != 'arthur') and pid not in free}
        own = own_conductor(rows, os.environ.get('DEPLOY_ALLOW_PID'), os.getppid(),
                            activity, Path(__file__).resolve().parents[1])
        print(blocking_jobs(state, external, own, len(free)))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f'Cannot verify running jobs ({type(exc).__name__})')


if __name__ == '__main__':
    main()
