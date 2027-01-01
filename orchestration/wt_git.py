"""git outside the sandbox on a work copy a worker could write. git reads programs to start from places in that folder: hooks
(core.hooksPath may be relative), the .git pointer file (another git folder brings its own config: filters, fsmonitor),
nested repositories (their own config; no command line setting switches that off for every command: .gitmodules can
turn it back on). So: the folder is checked first, then git runs without hooks and fsmonitor. Outside the work copies: plain git."""
import os
import stat
import subprocess
import sys

import paths

SAFE = ('-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', '-c', 'diff.ignoreSubmodules=all')


class Refused(subprocess.CalledProcessError):
    def __str__(self):                       # the runner writes the text of an exception on the parked card
        return self.stderr


def is_work_copy(d):
    base = os.path.realpath(paths.WORKTREES) + os.sep
    return (os.path.realpath(d) + os.sep).startswith(base)


def _pointer(p):
    """Where a .git FILE points to; None = not a plain file with a pointer. Read exactly as git does (one space, only line
    ends cut off): 'gitdir:  /x' is a folder named ' ' in the work copy for git, so it must not pass as /x here."""
    try:
        if not stat.S_ISREG(os.lstat(p).st_mode):
            return None
        with open(p) as f:
            line = f.read(8192).rstrip('\r\n')
        if not line.startswith('gitdir: ') or len(line) > 4096 or '\0' in line:
            return None
        return os.path.realpath(os.path.join(os.path.dirname(p), line[len('gitdir: '):]))
    except (OSError, ValueError):
        return None


def _common(repo):
    """The git folder of a project; the project folder may itself be a linked work tree (<common>/worktrees/<name>)."""
    dot = os.path.join(os.path.realpath(os.path.expanduser(repo)), '.git')
    own = _pointer(dot)
    return os.path.dirname(os.path.dirname(own)) if own and os.path.basename(os.path.dirname(own)) == 'worktrees' else own or dot


def _repos():
    import projects
    try:
        return [p['repo'] for p in projects.load().values()]
    except (OSError, ValueError):
        return [paths.CORE]


def _nested(d, common):
    """Folders below d with a git folder of their own (a real submodule points into the project's), and unreadable ones."""
    out = []

    def unreadable(e):
        if not isinstance(e, FileNotFoundError):
            out.append(os.path.relpath(e.filename, d))
    for top, dirs, files in os.walk(d, onerror=unreadable):
        if top != d and '.git' in dirs + files and not (_pointer(os.path.join(top, '.git')) or '').startswith(common + os.sep):
            out.append(os.path.relpath(top, d))
        dirs[:] = [x for x in dirs if x != '.git']
    return out


def problem(d, repo=None):
    """Why git must not run in this work copy, or None. repo = the project it belongs to when the caller knows it."""
    d = os.path.realpath(d)
    own = _pointer(os.path.join(d, '.git'))
    lost = f'{d}/.git does not point to its project any more'
    known = [repo] if repo and not is_work_copy(repo) else _repos()      # another work copy cannot vouch for this one
    common = next((c for c in map(_common, known) if own and os.path.dirname(own) == os.path.join(c, 'worktrees')), None)
    if not common:
        return lost
    try:
        with open(os.path.join(own, 'gitdir')) as f:                 # the project's own note of the work copy: a worker cannot write it
            if os.path.realpath(os.path.join(own, f.read().strip())) != os.path.join(d, '.git'):
                return f'{d}/.git points to another work copy'
    except OSError:
        return lost
    if nested := _nested(d, common):                                 # git never looks into an ignored folder, unless it is in the index as a repository
        git = lambda *a, **kw: subprocess.run(['git', *SAFE, '-C', d, *a], capture_output=True, text=True, errors='surrogateescape', timeout=60, **kw).stdout.split('\0')
        ignored = set(git('check-ignore', '-z', '--no-index', '--stdin', input='\0'.join(nested)))
        linked = {x.split('\t', 1)[1] for x in git('ls-files', '-s', '-z') if x.startswith('160000 ')}
        # below n counts too: git reaches an entry of the index by its name, also through a folder nobody can list
        if left := [n for n in nested if n not in ignored or any((x + '/').startswith(n + '/') for x in linked)]:
            return f'{d} contains another git repository or an unreadable folder ({ascii(left[0])}): remove it or ignore it'
    return None


def refused(d, repo=None):
    """problem() for any folder: None outside the work copies, and for a missing one (git says that itself)."""
    return problem(d, repo) if is_work_copy(d) and os.path.isdir(d) else None


def run(d, *args, conf=(), repo=None, runner=None, **kw):
    """subprocess.run of git in d. A refused work copy gives returncode 128 and the reason, like git's own errors.
    runner: the caller's subprocess.run (tests replace it; without this a test with a made-up work copy starts real git).
    conf: '-c' settings that go in front of -C."""
    kw = {'capture_output': True, 'text': True, **kw}
    cmd = ['git', *conf, '-C', d, *args]
    if is_work_copy(d) or args[:1] == ('worktree',):                  # worktree add runs post-checkout of the new copy
        cmd[1:1] = SAFE
        if why := refused(d, repo):
            why = f'refused: {why}'
            if kw.get('check'):
                raise Refused(128, cmd, '', why)
            return subprocess.CompletedProcess(cmd, 128, *(('', why) if kw['text'] else (b'', why.encode())))
    return (runner or subprocess.run)(cmd, **kw)


def commit(d, repo, folder, message):
    """Commit what changed below folder in the work copy d, without new files that only a tool left behind. Nothing changed is fine. Returns the
    exit code."""
    from test_sandbox import but_leftovers          # it imports this module
    r = run(d, 'ls-files', '--', folder, repo=repo)
    if r.returncode == 0 and r.stdout:              # without a tracked file there, add -u is an error
        r = run(d, 'add', '-u', '--', folder, repo=repo)
    if r.returncode == 0:
        r = run(d, 'add', '-A', '--', *but_leftovers(folder), repo=repo)
    if r.returncode == 0:
        r = run(d, 'diff', '--cached', '--quiet', repo=repo)
        if r.returncode == 1:
            r = run(d, 'commit', '-qm', message, repo=repo)
    print(r.stdout + r.stderr, end='', file=sys.stderr)
    return r.returncode


if __name__ == '__main__':          # wt_git.py <work copy> <project> <folder> <message>: for a shell line (steps/test.py, after the build)
    sys.exit(commit(*sys.argv[1:]))
