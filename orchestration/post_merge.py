#!/usr/bin/env python3
"""Post-merge actions and live checks of a contract; the scheduler runs them after verify. Only these are allowed:

  post_merge = [{'action': 'install_user_timer', 'name': 'x'}       copy host/systemd-user/x.timer and .service to ~/.config/systemd/user/ and
  enable it
              | {'action': 'install_user_service', 'name': 'y'}    only host/systemd-user/y.service (no .timer): copy, then enable --now
              y.service
              | {'action': 'run_once', 'argv': ['scripts/a.sh', ...]}]  a tracked script of the repository; no shell, cwd=REPO, at most 600 s
  live_checks = [{'path': '/tasks', 'status': 302, 'location': '/quests'}]  asks http://127.0.0.1:$HUB_WEB_PORT, does not follow redirects

  post_merge.py apply     contract as JSON on stdin: check, then run in order. Before each timer it prints "installed: <name>
  new|enabled|disabled <token>",
                          needed to undo it (a service has "service" at the end). Files that were there are saved to
                          post-merge-backup/<name>.<token>.*
                          in the state folder and come back on undo. If several cards install one timer, <name>.stack.json lists them; undoing
                          one that is not the
                          newest hands its backup to the next, so any order leads back to the first state. exit 0 = all done
  post_merge.py live      live_checks as JSON on stdin: print those that fail, exit 1
What run_once did cannot be undone."""
import contextlib, fcntl, http.client, json, os, re, secrets, shutil, subprocess, sys
from urllib.parse import urlsplit

import paths

REPO = os.environ.get('POST_MERGE_REPO', paths.CORE)
NAME_RE = re.compile(r'^[a-z0-9-]+$')
RUN_ONCE_S = 600


def _unit_dir():
    return os.path.expanduser('~/.config/systemd/user')


def _backup_dir():
    return os.path.join(paths.STATE, 'post-merge-backup')


@contextlib.contextmanager
def _locked(n):
    os.makedirs(_backup_dir(), exist_ok=True)
    with open(f'{_backup_dir()}/{n}.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        yield


def _stack(n, new=None):
    p = f'{_backup_dir()}/{n}.stack.json'
    if new is not None:
        with open(p + '.tmp', 'w') as f:
            json.dump(new, f)
        return os.replace(p + '.tmp', p)
    try:
        return json.load(open(p))
    except (OSError, ValueError):
        return []


def _tracked(path, repo):
    r = subprocess.run(['git', '-C', repo, 'ls-files', '--error-unmatch', '--', path], capture_output=True, text=True, timeout=60)
    return r.returncode == 0


def _resolve(p, repo):
    """argv[0] as an absolute path inside the repository, never through PATH. None with '..' or outside."""
    if not p or os.path.isabs(p) or '..' in p.split('/'):
        return None
    root = os.path.realpath(repo)
    full = os.path.realpath(os.path.join(repo, p))
    return full if full.startswith(root + os.sep) else None


def validate(contract, repo=None, check_files=True):
    """Problems in post_merge and live_checks; empty = fine.
    check_files=False: only the form, when a card is sent or started. Its files exist only after the merge, and apply looks for them."""
    repo, bad = repo or REPO, []
    pm, lc = contract.get('post_merge', []), contract.get('live_checks', [])
    if not isinstance(pm, list):
        return ['post_merge must be a list']
    for i, a in enumerate(pm):
        act = a.get('action') if isinstance(a, dict) else None
        if act == 'install_user_timer' and set(a) == {'action', 'name'}:
            n = a['name']
            if not isinstance(n, str) or not NAME_RE.match(n):
                bad.append(f'post_merge[{i}]: timer name {n!r} must match [a-z0-9-]+')
            elif check_files and not all(os.path.isfile(f'{repo}/host/systemd-user/{n}.{s}') for s in ('timer', 'service')):
                bad.append(f'post_merge[{i}]: host/systemd-user/{n}.timer and .service must both exist')
        elif act == 'install_user_service' and set(a) == {'action', 'name'}:
            n = a['name']
            if not isinstance(n, str) or not NAME_RE.match(n):
                bad.append(f'post_merge[{i}]: service name {n!r} must match [a-z0-9-]+')
            elif check_files and (not os.path.isfile(f'{repo}/host/systemd-user/{n}.service') or os.path.exists(f'{repo}/host/systemd-user/{n}.timer')):
                bad.append(f'post_merge[{i}]: host/systemd-user/{n}.service must exist without a .timer (use install_user_timer)')
        elif act == 'run_once' and set(a) == {'action', 'argv'}:
            argv = a['argv']
            if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
                bad.append(f'post_merge[{i}]: argv must be a non-empty list of strings')
                continue
            p = argv[0]
            if _resolve(p, repo) is None or ('/' not in p and not os.path.isfile(f'{repo}/{p}')):   # a bare name looks like a command of PATH
                bad.append(f'post_merge[{i}]: script {p!r} must be a relative path inside the repo (write ./{p} for a new top-level script)')
            elif check_files and not _tracked(p, repo):
                bad.append(f'post_merge[{i}]: script {p} is not tracked by git in the repo')
        else:
            bad.append(f'post_merge[{i}]: only install_user_timer(name), install_user_service(name) and run_once(argv) are allowed, got {a!r}'[:300])
    if not isinstance(lc, list):
        return bad + ['live_checks must be a list']
    for i, c in enumerate(lc):
        ok = isinstance(c, dict) and {'path', 'status'} <= set(c) <= {'path', 'status', 'location'}
        if not ok or not isinstance(c['path'], str) or not c['path'].startswith('/') or c['path'].startswith('//') \
                or type(c['status']) is not int or not isinstance(c.get('location', ''), str):
            bad.append(f'live_checks[{i}]: needs path (local, starting with /), status (int), optional location (str)')
    return bad


def _systemctl(*a):
    r = subprocess.run(['systemctl', '--user', *a], capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise RuntimeError(f'systemctl --user {" ".join(a)}: {(r.stderr or r.stdout).strip()[:300]}')


def _missing(contract, repo):
    """After the merge, before running: units and scripts must exist (problems of the form are named too)."""
    bad = validate(contract, repo, check_files=False)
    for i, a in enumerate(contract.get('post_merge') or []):
        if not isinstance(a, dict):
            continue
        if a.get('action') in ('install_user_timer', 'install_user_service') and isinstance(a.get('name'), str):
            miss = [s for s in _files(a['action'] == 'install_user_service') if not os.path.isfile(f"{repo}/host/systemd-user/{a['name']}.{s}")]
            if miss:
                bad.append(f"post_merge[{i}]: host/systemd-user/{a['name']}.{'/'.join(miss)} must exist after merge")
        elif a.get('action') == 'run_once' and a.get('argv') and (x := _resolve(a['argv'][0], repo)) and not os.path.isfile(x):
            bad.append(f"post_merge[{i}]: script {a['argv'][0]} must exist after merge")
    return bad


def apply(contract, repo=None, out=lambda s: print(s, flush=True)):     # flush: the undo needs these lines after an abort
    """Run post_merge in order: 0 = done, 1 = failed."""
    repo = repo or REPO
    if bad := _missing(contract, repo):      # before the merge only the form could be checked
        out('FAILED: ' + '; '.join(bad)[:380])
        return 1
    for a in contract.get('post_merge') or []:
        try:
            if a['action'] in ('install_user_timer', 'install_user_service'):
                svc = a['action'] == 'install_user_service'
                n, dst, tok, unit = a['name'], _unit_dir(), secrets.token_hex(6), _unit(a['name'], svc)
                os.makedirs(dst, exist_ok=True)
                with _locked(n):
                    old = [s for s in _files(svc) if os.path.exists(f'{dst}/{n}.{s}')]
                    prior = 'new' if not old else 'enabled' if subprocess.run(
                        ['systemctl', '--user', 'is-enabled', '--quiet', unit], capture_output=True, timeout=60).returncode == 0 else 'disabled'
                    for s in old:
                        shutil.copyfile(f'{dst}/{n}.{s}', f'{_backup_dir()}/{n}.{tok}.{s}')
                    _stack(n, _stack(n) + [{'token': tok, 'prior': prior}])
                    out(f'installed: {n} {prior} {tok}' + (' service' if svc else ''))
                    for s in _files(svc):
                        shutil.copyfile(f'{repo}/host/systemd-user/{n}.{s}', f'{dst}/{n}.{s}')
                _systemctl('daemon-reload')
                _systemctl('enable', '--now', unit)
                out(f'enabled {unit}')
            else:
                exe = _resolve(a['argv'][0], repo)
                if exe is None:
                    raise RuntimeError(f'run_once {a["argv"][0]} must be a relative path inside the repo')
                r = subprocess.run([exe, *a['argv'][1:]], cwd=repo, timeout=RUN_ONCE_S)
                if r.returncode:
                    raise RuntimeError(f'run_once {a["argv"][0]} exited {r.returncode}')
                out(f'ran {a["argv"][0]}')
        except Exception as e:
            out(f'FAILED: {type(e).__name__}: {e}'[:400])
            return 1
    return 0


def installed(log_text):
    """Installs noted in a log: [name, prior, token(, 'service')]; old lines have no token. Needs the whole log, not only its end."""
    return [[n, p or 'new', *([t] if t else []), *([k] if k else [])] for n, p, t, k in
            re.findall(r'^installed: ([a-z0-9-]+)(?: (new|enabled|disabled))?(?: ([0-9a-f]+))?(?: (service))?$', log_text or '', re.M)]


def _unit(n, svc):
    return f'{n}.service' if svc else f'{n}.timer'


def _files(svc):
    return ('service',) if svc else ('service', 'timer')


def _restore(n, prior, bk, notes, restart, svc=False):
    """Put the timer (svc=True: the service) back from backup bk (<bk>.timer / .service); prior=new: there was none, so delete it."""
    unit = _unit(n, svc)
    try:
        prior == 'enabled' or _systemctl('disable', '--now', unit)
    except Exception as e:
        notes.append(f'disable {unit} failed: {e}'[:200])
    for s in _files(svc):
        with contextlib.suppress(OSError):
            os.remove(f'{_unit_dir()}/{n}.{s}')
        if prior != 'new' and os.path.exists(f'{bk}.{s}'):
            shutil.move(f'{bk}.{s}', f'{_unit_dir()}/{n}.{s}')
        elif prior != 'new':
            notes.append(f'backup {os.path.basename(bk)}.{s} is missing; {n}.{s} not restored')
    notes.append(f'removed {unit}' if prior == 'new' else f'restored the previous {n} ({prior})')
    prior == 'enabled' and restart.append(unit)


def undo(names):
    """Undo the timers of apply ([name, prior, token]). The newest install: bring back its backup (a new one is disabled and deleted, one that was
    enabled stays enabled). An older one: leave the files and hand its backup to the next. Without a token: the backup <name>.timer / .service."""
    notes, restart, bd = [], [], _backup_dir()
    for e in names:
        e = [e] if isinstance(e, str) else list(e)
        n, prior, tok, svc = e[0], (e[1:2] or ['new'])[0], (e[2:3] or [None])[0], e[3:4] == ['service']
        if not tok:
            _restore(n, prior, f'{bd}/{n}', notes, restart)
            continue
        with _locked(n):
            st = _stack(n)
            i = next((k for k, x in enumerate(st) if x['token'] == tok), None)
            if i is None:
                notes.append(f'{n} install {tok} already undone')
            elif i < len(st) - 1:
                up = st[i + 1]
                for s in ('timer', 'service'):
                    with contextlib.suppress(OSError):
                        os.remove(f'{bd}/{n}.{up["token"]}.{s}')
                    with contextlib.suppress(OSError):
                        os.replace(f'{bd}/{n}.{tok}.{s}', f'{bd}/{n}.{up["token"]}.{s}')
                up['prior'] = st[i]['prior']
                notes.append(f'kept {n}: a later install is still in place and will restore the earlier version')
            else:
                _restore(n, st[i]['prior'], f'{bd}/{n}.{tok}', notes, restart, svc)
            i is None or _stack(n, st[:i] + st[i + 1:])
    for a in (['daemon-reload'], *(['restart', t] for t in restart)) if names else ():
        try:
            _systemctl(*a)
        except Exception as e:
            notes.append(str(e)[:200])
    return notes


def live(checks, port=None):
    """Live checks, without following redirects. Returns those that fail; empty = fine."""
    port, bad = int(port or os.environ.get('HUB_WEB_PORT', '8790')), []
    for c in checks or []:
        try:
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=20)
            conn.request('GET', c['path'], headers=paths.local_headers())      # the site wants the token; without it the check fails
            r = conn.getresponse()
            loc = r.getheader('Location')
            conn.close()
        except Exception as e:
            bad.append(f'{c["path"]}: {type(e).__name__}: {e}'[:200])
            continue
        want, u = c.get('location'), urlsplit(loc or '')
        local = u.netloc in (f'127.0.0.1:{port}', f'localhost:{port}') and u._replace(scheme='', netloc='').geturl() == want
        if r.status != c['status']:
            bad.append(f'{c["path"]}: answered {r.status}, expected {c["status"]}')
        elif want is not None and loc != want and not local:
            bad.append(f'{c["path"]}: Location {loc!r}, expected {want!r}')
    return bad


def restore_worktree(repo, branch, worktree, merge, *, git, git_why):
    """The work copy is gone after the merge: bring its branch back from the second parent of the merge commit."""
    if git(repo, 'rev-parse', '-q', '--verify', f'refs/heads/{branch}').returncode:
        if not merge:
            return f'could not recreate {branch}: merge sha unknown'
        if (r := git(repo, 'branch', branch, f'{merge}^2')).returncode:
            return f'could not recreate {branch} from {merge}^2: {git_why(r)}'
    if not os.path.isdir(worktree):
        git(repo, 'worktree', 'prune')
        if (r := git(repo, 'worktree', 'add', worktree, branch)).returncode:
            return f'could not add worktree for {branch}: {git_why(r)}'
    return None


def _unmerged(worktree, git):
    r = git(worktree, 'diff', '--name-only', '--diff-filter=U', '-z')
    return [] if r.returncode else r.stdout.split('\0')[:-1]


def _keep_conflicts(worktree, git, what, out):
    """Commit a conflict with its markers. No reapply mark in the message, or it would count as done. True and the files in out when it worked."""
    files = _unmerged(worktree, git)
    if not files or git(worktree, '--literal-pathspecs', 'add', '-u', '--', *files).returncode or \
            git(worktree, 'commit', '--no-verify', '-m', f'Conflicts left for the builder: {what}').returncode:
        return False
    out.extend(files)
    return True


def reapply_reverted(worktree, base, merge, revert, *, git, git_why, conflicts=None):
    """Merge the target branch in, then bring the change of the card back. Returns (commit of the merge, commit of the reapply, error).
    With conflicts (a list): commit the files with their markers and put their names in, so that the builder can resolve them. The builder's
    sandbox has no git, so it only edits; and with a commit on it the branch is not deleted as empty."""
    mark = f'This reverts commit {revert}' if revert else f'cherry picked from commit {merge}'
    # A resume by hand may have done it already, or the state was not saved the last time
    prior = git(worktree, 'log', '-1', '--format=%H %P', '--fixed-strings', f'--grep={mark}', f'{base}..HEAD')
    if prior.returncode:
        return None, None, f'could not check for prior reapply: {git_why(prior)}'
    if prior.stdout.strip():
        reapplied, synced = prior.stdout.split()[:2]
        return synced, reapplied, None
    if (r := git(worktree, 'merge', '--no-edit', base)).returncode:
        if conflicts is not None and _keep_conflicts(worktree, git, f'merge {base}', conflicts):
            return None, None, f'merging {base} failed: {git_why(r)}'
        git(worktree, 'merge', '--abort')
        return None, None, f'merging {base} failed: {git_why(r)}'
    # The deploy guard may have restored files in one commit. Then take the change from the original merge
    cmd = ('revert', '--no-edit', revert) if revert else ('cherry-pick', '-x', '-m', '1', merge)
    if (r := git(worktree, *cmd)).returncode:
        if conflicts is not None and _keep_conflicts(worktree, git, ' '.join(cmd[:1] + cmd[-1:]), conflicts):
            return None, None, f'{" ".join(cmd)} failed: {git_why(r)}'
        git(worktree, cmd[0], '--abort')
        return None, None, f'{" ".join(cmd)} failed: {git_why(r)}'
    head = git(worktree, 'rev-parse', 'HEAD', 'HEAD^')
    if head.returncode:
        return None, None, f'could not read the reapply commit: {git_why(head)}'
    reapplied, synced = head.stdout.splitlines()
    return synced, reapplied, None


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ''
    if cmd == 'apply':
        c = json.load(sys.stdin)
        bad = validate(c)
        for b in bad:
            print('REJECTED:', b)
        return 1 if bad else apply(c)
    if cmd == 'live':
        bad = live(json.load(sys.stdin))
        for b in bad:
            print('FAIL', b)
        return 1 if bad else 0
    print(__doc__)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv))
