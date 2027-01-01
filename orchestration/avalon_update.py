#!/usr/bin/env python3
"""avalon update: check the public repository's GitHub releases and move the install folder to one (docs/update.md).

No Avalon-run server and no telemetry: the only request is a read of the public releases (or tags) list,
made through fetch_json(), the single network function (tests replace it). The install folder is a git
checkout (install.sh); updating = fetch tags, put the release in a folder of its own, run `avalon doctor` and a health check
there, and only then move the checkout to it. So the code that the site and the scheduler use is never an unchecked version.
A note in the git folder (MARK) lets the next run undo an update that was killed.
"""
import argparse, contextlib, fcntl, http.client, json, os, re, shutil, signal, socket, subprocess, sys, time, types, urllib.error, urllib.request

sys.dont_write_bytecode |= __name__ == '__main__'     # a stop on the next lines writes nothing
import paths
if __name__ == '__main__':
    paths.stop_if_broken('avalon update')

CORE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
API = 'https://api.github.com/repos/{slug}/{what}?per_page=50'
CONFIG = os.path.expanduser('~/.config/avalon/update.json')
STOPS = signal.SIGINT, signal.SIGTERM, signal.SIGHUP
BUSY = 'another avalon update is running; nothing changed'
MARK = 'avalon-update.json'         # in the git folder while an update is not finished: {prev, prev_tag, branch, target}, and from the switch on {files, new}
# Runs the site under test: ends it, and all it started, when the updater is gone (its end of stdin closes, also after kill -9)
GUARD = '''import os, subprocess, sys, threading
p = subprocess.Popen([sys.executable, sys.argv[1]], stdin=subprocess.DEVNULL)
threading.Thread(target=lambda: (os.read(0, 1), os.killpg(0, 9)), daemon=True).start()
sys.exit(p.wait())'''


def fetch_json(url, timeout=10):
    """The one network call. Read-only, no identifying data beyond a generic user agent."""
    req = urllib.request.Request(url, headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'avalon-update'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def git(core, *args, check=True, **kw):
    p = subprocess.run(['git', '-C', core, '-c', 'core.fsmonitor=false', *args], capture_output=True, text=True, **kw)
    if check and p.returncode:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout.strip()


def parse_version(tag):
    m = re.fullmatch(r'v?(\d+)\.(\d+)(?:\.(\d+))?', tag or '')
    return tuple(int(x or 0) for x in m.groups()) if m else None


def repo_slug(core):
    """owner/name of the public GitHub repository: AVALON_GITHUB_REPO, else the checkout's origin."""
    if os.environ.get('AVALON_GITHUB_REPO'):
        return os.environ['AVALON_GITHUB_REPO']
    url = git(core, 'remote', 'get-url', 'origin', check=False)
    m = re.search(r'github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$', url)
    return m.group(1) if m else None


def releases(slug, fetch=None):
    """Published releases (no drafts, no pre-releases), newest first; tags only when the repo has no releases at all."""
    fetch = fetch or fetch_json
    raw = fetch(API.format(slug=slug, what='releases')) or []
    rows = [{'tag': r['tag_name'], 'notes': (r.get('body') or '').strip(), 'name': r.get('name') or r['tag_name']}
            for r in raw if not r.get('draft') and not r.get('prerelease')]
    if not raw:
        rows = [{'tag': t['name'], 'notes': '', 'name': t['name']} for t in fetch(API.format(slug=slug, what='tags')) or []]
    rows = [r for r in rows if parse_version(r['tag'])]
    return sorted(rows, key=lambda r: parse_version(r['tag']), reverse=True)


def current(core):
    """The release tag the checkout sits on (or the nearest one below it); None if no tag is reachable."""
    return git(core, 'describe', '--tags', '--abbrev=0', check=False) or None


def load_config(path=CONFIG):
    try: return json.load(open(path))
    except (OSError, ValueError): return {}


def run_doctor(core):
    """`doctor` of avalon_cli.py in the version now checked out. Where avalon_cli.py has no such command, the step counts as passed and the
    output says so (docs/update.md)."""
    p = subprocess.run([sys.executable, os.path.join(core, 'orchestration', 'avalon_cli.py'), 'doctor'],
                       capture_output=True, text=True)
    if p.returncode == 2 and "invalid choice: 'doctor'" in p.stderr:
        return True, 'doctor: not in this version, skipped'
    return p.returncode == 0, 'doctor: ' + ((p.stdout + p.stderr).strip().splitlines() or ['ok' if not p.returncode else 'failed'])[-1]


def health_check(core, deadline=30):
    """Start the NEW site on a spare 127.0.0.1 port, wait for any answer < 500 (the running site has old code)."""
    server = os.path.join(core, 'hub-web', 'server.py')
    if not os.path.exists(server):
        return False, 'health: hub-web/server.py missing in the new version'
    local = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # http_proxy must not answer for the site
    with socket.create_server(('127.0.0.1', 0)) as s:
        port = s.getsockname()[1]
    p = subprocess.Popen([sys.executable, '-c', GUARD, server], cwd=core, start_new_session=True, stdin=subprocess.PIPE,
                         env={**os.environ, 'HUB_WEB_PORT': str(port), 'AVALON_CORE': core},      # not the task list and modules in use
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        end = time.monotonic() + deadline
        while time.monotonic() < end:
            try:
                with local.open(f'http://127.0.0.1:{port}/', timeout=2) as r:
                    code = r.status
            except urllib.error.HTTPError as e:
                code = e.code
            except (OSError, http.client.HTTPException):
                try:
                    return False, f'health: new site exited with {p.wait(timeout=0.2)} before answering'
                except subprocess.TimeoutExpired:
                    continue                                # still starting
            return code < 500, f'health: new site answered {code} on a spare port'
        return False, f'health: new site did not answer within {deadline}s'
    finally:
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        p.stdin.close()


class Stopped(BaseException):
    """Ctrl-C, SIGTERM or SIGHUP (closed terminal): undo first, then end."""


class NotBack(RuntimeError):
    """The way back could not end (the disk stays full). The note and the copies are kept: the next run goes on from there."""
    def __init__(self, why):
        super().__init__(f'the old version is not back yet ({" ".join(str(why).split())}); make room on the disk and run avalon update again')


def _stop(signum, _frame):
    for s in STOPS:                             # only the first one counts: a second Ctrl-C must not stop the way back
        signal.signal(s, _wait)
    raise Stopped(signal.Signals(signum).name)


def _wait(_signum, _frame):
    pass


@contextlib.contextmanager
def _signals(handler):
    old = {}
    with contextlib.suppress(ValueError):       # not in the main thread
        for s in STOPS:
            if signal.getsignal(s) != signal.SIG_IGN:       # nohup: a closed terminal is no reason to stop
                old[s] = signal.signal(s, handler)
    try:
        yield
    finally:
        for s, h in old.items():
            signal.signal(s, h)


@contextlib.contextmanager
def _update_lock(core):
    """One update at a time. Gives the places in the git folder, or None when another update is running. `fds`: the locks we hold. Our git
    gets them too, so after a kill -9 they stay taken until that git has ended."""
    gitdir = git(core, 'rev-parse', '--absolute-git-dir')
    shared = os.path.join(core, git(core, 'rev-parse', '--git-common-dir'))      # one lock for all work copies: they share the branches
    with open(os.path.join(shared, 'avalon-update.lock'), 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        tmp = os.path.join(gitdir, 'avalon-update')
        yield types.SimpleNamespace(core=core, git=gitdir, mark=os.path.join(gitdir, MARK), tmp=tmp, new=os.path.join(tmp, 'new'),
                                    old=os.path.join(tmp, 'old'), fds=[lock.fileno()])


@contextlib.contextmanager
def _hold(up, path, say, waiting):
    with open(path, 'a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            say(waiting)
            fcntl.flock(f, fcntl.LOCK_EX)
        up.fds.append(f.fileno())
        try:
            yield
        finally:
            up.fds.pop()


def _no_ticks(up, say):
    """The scheduler's lock: a tick that is running finishes first, and none starts during the update."""
    os.makedirs(paths.STATE, exist_ok=True)
    return _hold(up, os.path.join(paths.STATE, 'scheduler.lock'), say, 'waiting for the scheduler to finish its current round')


def _no_cards(up, say):
    """The lock of the task list, which can be a tracked file: no card is written while files are replaced."""
    path = os.path.join(up.core, 'backlog')
    return _hold(up, path + '/tasks.json.lock', say, 'waiting for the task list') if os.path.isdir(path) else contextlib.nullcontext()


def _git(up, *args):
    # its own session: Ctrl-C in the terminal reaches us, not git in the middle of writing files
    git(up.core, *args, start_new_session=True, pass_fds=up.fds)


def _note(up, was):
    with open(up.mark + '.tmp', 'w') as f:
        json.dump(was, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(up.mark + '.tmp', up.mark)


def _drop_new(up):
    shutil.rmtree(up.new, ignore_errors=True)
    git(up.core, 'worktree', 'remove', '-f', '-f', up.new, check=False)       # git's record of it


def _undo(up, say):
    """Back to the version before the update. Only renames and deletes (the copies were made before the switch): it needs no room on the disk,
    except for a folder that the new version does not have. What cannot be put back does not keep the rest from it: NotBack at the end."""
    with _signals(_wait):
        with open(up.mark) as f:
            was = json.load(f)
        _drop_new(up)
        if 'files' in was:                       # the switch had begun
            ref = f'refs/heads/{was["branch"]}' if was['branch'] else 'HEAD'
            for n in ('index', 'HEAD', ref):     # left by our own git when it was stopped
                with contextlib.suppress(FileNotFoundError):
                    os.remove(os.path.join(up.git, n + '.lock'))
            if git(up.core, 'rev-parse', 'HEAD') != was['prev']:
                try:
                    _git(up, 'update-ref', ref, was['prev'])
                except (RuntimeError, OSError) as e:
                    raise NotBack(e) from e      # git had ended the switch, so the files are whole: all of it waits for the next run
            for n in was['new']:
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(up.core, n))
                    os.removedirs(os.path.dirname(os.path.join(up.core, n)))
            back = [(os.path.join(up.core, n), str(i)) for i, n in enumerate(was['files'])]
            failed = None
            for path, kept in back + [(os.path.join(up.git, 'index'), 'index')]:
                if not os.path.lexists(os.path.join(up.old, kept)):   # a stopped undo has done this one
                    continue
                try:
                    if os.path.isdir(path) and not os.path.islink(path):
                        shutil.rmtree(path)
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    os.replace(os.path.join(up.old, kept), path)
                except OSError as e:
                    failed = failed or e
            if failed:
                raise NotBack(failed)
        os.remove(up.mark)
        shutil.rmtree(up.tmp, ignore_errors=True)
        say(f'rolled back to {was["prev_tag"]} ({was["prev"][:10]})' if 'files' in was else f'still on {current(up.core) or was["prev_tag"]}')


def _recover(up, say):
    """An update that was killed left its note: undo it before anything else is compared with this folder."""
    if not os.path.exists(up.mark):
        return
    say('the last update did not finish')
    with _no_ticks(up, say), _no_cards(up, say):
        with open(up.mark) as f:
            was = json.load(f)
        head = git(up.core, 'rev-parse', 'HEAD')
        if 'files' in was and head != was['prev'] and (
                head != was['target'] or git(up.core, 'status', '--porcelain', '--untracked-files=no')):
            os.remove(up.mark)                  # the switch was complete (so it was checked), and the folder was used since: that is the owner's
            return say('the install folder was changed since then; it stays as it is')
        _undo(up, say)


def _settled(core, say=print):
    """(True, the version here), after undoing an update that was killed; (False, None) while another update may still change it."""
    with _update_lock(core) as up:
        if not up:
            return say(BUSY) or False, None
        _recover(up, say)
        return True, current(core)


def _switch(up, was, target, say):
    """Move the checked release into the install folder, whole or not at all. False when the folder has moved on during the check."""
    with _no_cards(up, say):
        if git(up.core, 'rev-parse', 'HEAD') != was['prev']:
            return say('the install folder was changed during the check') or False
        differ = lambda kind: [n for n in git(up.core, 'diff', '--name-only', '--no-renames', '--diff-filter=' + kind, '-z',
                                              was['prev'], was['target']).split('\0') if n]
        full = {n: os.path.join(up.core, n) for n in differ('A')}
        was = {**was, 'files': differ('a'), 'new': [n for n, p in full.items() if not (os.path.isfile(p) or os.path.islink(p))]}
        os.makedirs(up.old)
        shutil.copy2(os.path.join(up.git, 'index'), os.path.join(up.old, 'index'))
        for i, n in enumerate(was['files']):
            shutil.copy2(os.path.join(up.core, n), os.path.join(up.old, str(i)), follow_symlinks=False)
        os.sync()                               # the copies must outlive a power cut
        try:
            _note(up, was)
            _git(up, 'checkout', '--quiet', *(['-B', was['branch']] if was['branch'] else ['--detach']), target)
            os.sync()
            with _signals(_wait):               # from here on the new version stays
                os.remove(up.mark)
                shutil.rmtree(up.tmp, ignore_errors=True)
                say(f'switched {was["prev_tag"]} -> {target}')
        except BaseException:
            if os.path.exists(up.mark):
                _undo(up, say)
            raise
    return True


def update(core, target, say=print, doctor=None, health=None):
    """Check tag `target` in a folder of its own, then move the checkout to it (keeping its branch, for install.sh's pull). If doctor
    or health fails or anything stops it, the old version stays. One update at a time. Returns True when the new version is in place."""
    doctor, health = doctor or run_doctor, health or health_check
    with _update_lock(core) as up:
        if not up:
            return say(BUSY) or False
        _recover(up, say)
        prev_tag = current(core) or 'previous commit'
        if (parse_version(prev_tag) or (0, 0, 0)) >= parse_version(target):
            say(f'already on {prev_tag}; {target} is not newer, nothing changed')
            return True
        branch = git(core, 'symbolic-ref', '--short', '-q', 'HEAD', check=False)
        git(core, 'fetch', '--tags', '--quiet', 'origin')
        with _no_ticks(up, say), _signals(_stop):
            prev = git(core, 'rev-parse', 'HEAD')           # only now: the last tick may have committed
            if git(core, 'status', '--porcelain', '--untracked-files=no') or branch and subprocess.run(
                    ['git', '-C', core, 'merge-base', '--is-ancestor', 'HEAD', target]).returncode:
                return say(f'the install folder has local changes or commits not in {target}; nothing changed') or False
            was = {'prev': prev, 'prev_tag': prev_tag, 'branch': branch, 'target': git(core, 'rev-parse', target + '^{commit}')}
            try:
                _note(up, was)
                _drop_new(up)
                shutil.rmtree(up.tmp, ignore_errors=True)
                _git(up, 'worktree', 'add', '--quiet', '-f', '-f', '--detach', up.new, target)
                for step in (doctor, health):
                    ok, msg = step(up.new)
                    say(('  ok   ' if ok else '  FAIL ') + msg)
                    if not ok:
                        _undo(up, say)
                        return False
                _drop_new(up)                   # also makes room for the switch
                if not _switch(up, was, target, say):
                    _undo(up, say)
                    return False
            except NotBack:                     # said once, and not tried again without room
                raise
            except BaseException:               # Ctrl-C, a closed terminal, a full disk, a bug in a check: never stay half way
                if os.path.exists(up.mark):
                    _undo(up, say)
                raise
        return True


def pick(rows, to=None, patch_only=False, cur=None):
    if to:
        return next((r for r in rows if r['tag'] == to), None)
    if patch_only:
        base = parse_version(cur or '') or (0, 0, 0)
        rows = [r for r in rows if parse_version(r['tag'])[:2] == base[:2]]
    return rows[0] if rows else None


def main(argv=None, fetch=None, doctor=None, health=None, core=None, config=None):
    ap = argparse.ArgumentParser(prog='avalon update', description=__doc__.splitlines()[0])
    ap.add_argument('--check', action='store_true', help='only report newer releases, change nothing')
    ap.add_argument('--to', help='release tag to switch to (default: the newest)')
    ap.add_argument('--yes', action='store_true', help='do not ask before switching')
    ap.add_argument('--auto', action='store_true', help='apply a newer patch release only if automatic patch updates are on')
    ap.add_argument('--auto-patch', choices=('on', 'off'), help='turn automatic patch updates on or off (default off)')
    a = ap.parse_args(argv)
    try:
        return _run(a, core or CORE, config or CONFIG, fetch, doctor, health)
    except (RuntimeError, OSError) as e:         # git said no, or the disk did: its own words, no traceback
        return print(f'avalon update: {e}') or 1
    except (KeyboardInterrupt, Stopped):
        return print('avalon update: stopped') or 1


def _run(a, core, config, fetch, doctor, health):
    if not _settled(core)[0]:
        return 1
    if a.auto_patch:
        os.makedirs(os.path.dirname(config), exist_ok=True)
        with open(config, 'w') as f:
            json.dump({**load_config(config), 'auto_patch': a.auto_patch == 'on'}, f)
        return print(f'automatic patch updates: {a.auto_patch}') or 0
    if a.auto and not load_config(config).get('auto_patch'):
        return print('automatic patch updates are off (avalon update --auto-patch on)') or 0
    slug = repo_slug(core)
    if not slug:
        return print('avalon update: no GitHub repository found (origin is not on github.com; set AVALON_GITHUB_REPO)') or 1
    try:
        rows = releases(slug, fetch)
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError) as e:    # a sign-in page, other JSON
        return print(f'avalon update: could not read releases of {slug} ({e}); nothing changed') or 1
    free, cur = _settled(core)                   # only now: another update may have run while we read the list
    if not free:
        return 1
    found = [r for r in rows if parse_version(r['tag']) > (parse_version(cur or '') or (0, 0, 0))]
    if not found:
        return print(f'up to date ({cur or "no release tag"})') or 0
    print(f'you have {cur or "no release tag"}; newer: ' + ', '.join(r['tag'] for r in found))
    for r in found:
        print(f"\n{r['tag']}  {r['name'] if r['name'] != r['tag'] else ''}".rstrip())
        print('\n'.join('  ' + ln for ln in (r['notes'] or '(no release notes)').splitlines()[:20]))
    if a.check:
        return 0
    target = pick(found, a.to, a.auto, cur)
    if not target:
        return print(f"\nnothing to apply ({'no newer patch release' if a.auto else f'{a.to} is not a newer release'})") or (0 if a.auto else 1)
    if not (a.yes or a.auto):
        try:
            said = input(f"\nswitch to {target['tag']}? [y/N] ")
        except EOFError:                         # no terminal to ask in
            return print('\nnothing changed; run it in a terminal, or with --yes') or 1
        if said.strip().lower() != 'y':
            return print('nothing changed') or 0
    if not update(core, target['tag'], doctor=doctor, health=health):
        return 1
    hint = f'launchctl kickstart -k gui/{os.getuid()}/dev.avalon.site' if sys.platform == 'darwin' else \
        'systemctl --user try-restart avalon-site.service'
    print(f'The site still runs the old version. Restart it: {hint}\n(started by hand: stop it and start it again)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
