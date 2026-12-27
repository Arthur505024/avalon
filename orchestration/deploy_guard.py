#!/usr/bin/env python3
"""Check the site after a deploy, and undo the deploy when a check fails. hub-web/deploy.sh calls this for every deploy.

  deploy_guard.py baseline                 before the restart: print {"failing": checks that fail already, "head": HEAD}, to compare with
  deploy_guard.py verify BASELINE_JSON SITE_OK
                                           after the restart: run the checks. exit 0 = fine; exit 10 = undo (the reason is on stderr)
  deploy_guard.py record                   after a good deploy: note the version the site really loaded as the last good one (live_version: start
                                           time of the process + movements of HEAD). Not the HEAD of this moment: a card merged during the checks,
                                           or a second deploy whose restart comes later, is not live yet
  deploy_guard.py rollback                 put the deploy paths back to the last good deploy (see rollback()). exit 0 = something was undone
  deploy_guard.py last                     print the record of the last good deploy

Record: last-good-deploy in the state folder (JSON: commit, time, checks that failed even then).
Environment: DEPLOY_STATE_FILE = another place for the record (tests); DEPLOY_CHECKS = checks to run (default site,state2,pages,errors,js);
         DEPLOY_REPO = git folder (default paths.CORE); DEPLOY_LIVE_CHECKS = live checks of a contract, which must pass whatever the baseline
         says.

How it is undone, without a reset, so that the history stays whole:
  1. Uncommitted changes in the deploy paths go into git stash (the message has the time) and into a patch in state/rollback/.
  2. Every first-parent commit since the last good deploy that touches the deploy paths is reverted, newest first (merges with -m 1).
  3. If one of these reverts conflicts: git revert --abort, and one commit that restores the deploy paths of that version.
"""
import json, os, re, subprocess, sys, time

import paths

REPO = os.environ.get('DEPLOY_REPO', paths.CORE)
STATE = paths.STATE
LAST_GOOD = os.environ.get('DEPLOY_STATE_FILE') or f'{STATE}/last-good-deploy'
DEPLOY_PATHS = ('hub-web', 'orchestration', 'skills/dispatch', 'skills/claude-usage', 'plugins')     # code that the site loads
RUNTIME_CHECKS = ('site', 'state2', 'pages', 'errors')    # ask the running site: before the restart, that is the old version
FILE_CHECKS = ('js',)                           # read files, which are new before the restart: compare with the last good deploy
DEFAULT_CHECKS = RUNTIME_CHECKS + FILE_CHECKS


NO_HOOKS = ('-c', 'core.hooksPath=/dev/null')      # no commit hooks: one that refuses large direct commits would block the undo


def git(*a, check=False):
    hooks = NO_HOOKS if a and a[0] in ('commit', 'revert') else ()
    r = subprocess.run(['git', '-C', REPO, *hooks, *a], capture_output=True, text=True, timeout=120)
    if check and r.returncode:
        raise RuntimeError(f'git {" ".join(a)}: {(r.stderr or r.stdout).strip()[:300]}')
    return r


def read_last():
    try:
        d = json.load(open(LAST_GOOD))
        return d if isinstance(d, dict) and d.get('commit') else None
    except (OSError, ValueError):
        return None


def recorded_live_revs():
    """Versions the site may have loaded at the last good deploy. None without a record."""
    d = read_last()
    return [d['commit'], *(d.get('maybe') or [])] if d else None


def write_last(commit, failing, now=None, maybe=()):
    """maybe = other versions the site may run, because HEAD moved around its start. Who asks "does the live site do X?" must check each of them."""
    os.makedirs(os.path.dirname(LAST_GOOD), mode=0o700, exist_ok=True)
    tmp = f'{LAST_GOOD}.{os.getpid()}.tmp'
    d = {'commit': commit, 'ts': int(now or time.time()), 'failing': sorted(failing)}
    if maybe:
        d['maybe'] = sorted(set(maybe) - {commit})
    with open(tmp, 'w') as f:
        json.dump(d, f)
    os.replace(tmp, LAST_GOOD)


SKEW = 2            # seconds: times are rounded, so every HEAD this near to the start may have been loaded
STALE = 3600        # seconds: files passed on within one deploy.sh; older ones are from another deploy


def served_since():
    """When the main process of the site was started (epoch). None with another restart command (tests), or when it cannot be read."""
    if os.environ.get('HUB_WEB_RESTART'):
        return None
    try:
        r = subprocess.run(['systemctl', '--user', 'show', 'hub-web.service', '-p', 'MainPID', '--value'],
                           capture_output=True, text=True, timeout=10)
        pid = int(r.stdout.strip() or 0)
        if pid <= 0:
            return None
        with open(f'/proc/{pid}/stat') as f:
            ticks = int(f.read().rsplit(')', 1)[1].split()[19])
        with open('/proc/stat') as f:
            btime = next(int(l.split()[1]) for l in f if l.startswith('btime '))
        return btime + ticks / os.sysconf('SC_CLK_TCK')
    except (OSError, ValueError, IndexError, StopIteration, subprocess.SubprocessError):
        return None


def head_history(n=500):
    """Movements of HEAD, newest first: [(commit, epoch)]."""
    out = []
    for l in git('log', '-g', f'-n{n}', '--date=unix', '--format=%H%x09%gd', 'HEAD').stdout.splitlines():
        sha, _, gd = l.partition('\t')
        m = re.search(r'@\{(\d+)\}$', gd)
        if sha and m:
            out.append((sha, int(m.group(1))))
    return out


def live_at(since, history):
    """Version loaded by a site that started at since: (main one, [others possible]). The main one is HEAD at that time; possible are also the
    HEADs within SKEW seconds of it and the last one before. (None, []) when the log does not go back that far."""
    before = [c for c, t in history if t <= since]
    if not before:
        return None, []
    near = {c for c, t in history if abs(t - since) <= SKEW}
    settled = next((c for c, t in history if t < since - SKEW), None)
    return before[0], sorted((near | {settled}) - {before[0], None})


def live_version(lo=None):
    """Version the site runs now: (main one, [others possible]).
    From its start time and the movements of HEAD: merges during the checks, or another deploy, cannot confuse that.
    Start time unknown: HEAD before the restart (lo), and every version since then is possible."""
    since = served_since()
    if since is not None:
        main_, maybe = live_at(since, head_history())
        if main_:
            return main_, maybe
    head = git('rev-parse', 'HEAD', check=True).stdout.strip()
    if not lo or lo == head:
        return head, []
    between = git('rev-list', '--first-parent', f'{lo}..{head}').stdout.split()
    return lo, sorted(set(between) - {lo})


def _deploy_id():
    """verify, record and rollback are children of the same deploy.sh."""
    return os.getppid()


def _handoff(kind):
    return f'{LAST_GOOD}.{kind}.{_deploy_id()}'


def put_handoff(kind, data, now=None):
    os.makedirs(os.path.dirname(LAST_GOOD), mode=0o700, exist_ok=True)
    tmp = f'{_handoff(kind)}.tmp'
    with open(tmp, 'w') as f:
        json.dump(dict(data, ts=int(now or time.time())), f)
    os.replace(tmp, _handoff(kind))


def take_handoff(kind, now=None):
    """Read once, then delete. None when missing or too old (from another deploy)."""
    p = _handoff(kind)
    try:
        with open(p) as f:
            d = json.load(f)
        os.remove(p)
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and int(now or time.time()) - int(d.get('ts') or 0) <= STALE else None


def parse_baseline(text):
    """Output of baseline: {"failing": [...], "head": HEAD before the restart}, or the old form, a list."""
    d = json.loads(text) if text else []
    if isinstance(d, dict):
        return list(d.get('failing') or []), d.get('head') or None
    return list(d or []), None


def wanted_checks():
    v = os.environ.get('DEPLOY_CHECKS')
    keys = tuple(x for x in v.split(',') if x) if v is not None else DEFAULT_CHECKS
    return keys + ('live',) if os.environ.get('DEPLOY_LIVE_CHECKS') and 'live' not in keys else keys


def c_live():
    """Live checks of the contract (JSON in DEPLOY_LIVE_CHECKS): compare status and Location without following redirects (post_merge.live)."""
    import post_merge
    bad = post_merge.live(json.loads(os.environ['DEPLOY_LIVE_CHECKS']))
    return not bad, '; '.join(bad) or 'contract live checks pass'


def c_state_twice():
    """Ask for /api/state twice, past its cache of 8 seconds: some errors appear only when the state is computed the second time,
    for example when only the cached branch lacks a field."""
    import urllib.request
    port = os.environ.get('HUB_WEB_PORT', '8790')
    for i in range(2):
        time.sleep(9)
        req = urllib.request.Request(f'http://127.0.0.1:{port}/api/state', headers=paths.local_headers(port))
        with urllib.request.urlopen(req, timeout=20) as r:
            if r.status != 200:
                return False, f'/api/state answered {r.status} on request {i + 2}'
    return True, '/api/state answers after its cache refreshes'


def run_checks(keys):
    """{key: (ok, detail)}. A check that raises has failed."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import checks
    fns = {k: fn for k, _, fn in checks.CHECKS}
    fns['state2'] = c_state_twice
    fns['live'] = c_live
    out = {}
    for k in keys:
        if k not in fns:
            continue
        try:
            ok, detail = fns[k]()
        except Exception as e:
            ok, detail = False, f'{type(e).__name__}: {e}'[:200]
        out[k] = (bool(ok), detail)
    return out


def decide(site_ok, baseline_failing, after, last_failing=()):
    """Undo the deploy? after = {key: (ok, detail)}. Returns (undo, reasons).
    If the site did not come back: always. Otherwise only when something got worse: a check fails that passed before the restart (checks of the
    running site) or at the last good deploy (checks of files). What was broken before is not the fault of this deploy."""
    if not site_ok:
        return True, 'the site did not come back after the restart'
    base = set(baseline_failing or ())
    bad = []
    for k, (ok, detail) in sorted(after.items()):
        if ok:
            continue
        was_bad = k != 'live' and (k in base if k not in FILE_CHECKS else k in set(last_failing or ()))     # live: must always pass
        if not was_bad:
            bad.append(f'{k}: {detail}')
    if bad:
        return True, 'checks that passed before now fail: ' + '; '.join(bad)
    return False, 'checks pass' if all(ok for ok, _ in after.values()) else 'only checks that were already failing still fail'


def _changed(c, parent, paths):
    return bool(git('diff', '--name-only', parent, c, '--', *paths).stdout.strip())


def plan_reverts(last, head, paths=DEPLOY_PATHS):
    """First-parent commits since the last good deploy that touch the deploy paths, newest first: [(sha, is_merge)]."""
    out = []
    for c in git('rev-list', '--first-parent', f'{last}..{head}').stdout.split():
        parents = git('rev-list', '--parents', '-n', '1', c).stdout.split()[1:]
        if parents and _changed(c, parents[0], paths):
            out.append((c, len(parents) > 1))
    return out


def read_reverted():
    """All commits that were ever undone here (full sha; they are unique, so no time is needed)."""
    try:
        d = json.load(open(LAST_GOOD + '.reverted'))
        return d if isinstance(d, dict) and isinstance(d.get('reverted'), list) else {'reverted': []}
    except (OSError, ValueError):
        return {'reverted': []}


def write_reverted(shas, now=None):
    """Written only after the undo worked; the scheduler parks the cards whose merge is in it."""
    os.makedirs(os.path.dirname(LAST_GOOD), mode=0o700, exist_ok=True)
    allr = (read_reverted()['reverted'] + [c for c in shas if c])[-300:]
    tmp = f'{LAST_GOOD}.reverted.{os.getpid()}.tmp'
    with open(tmp, 'w') as f:
        json.dump({'ts': int(now or time.time()), 'reverted': allr}, f)
    os.replace(tmp, LAST_GOOD + '.reverted')


def rollback(paths=DEPLOY_PATHS, now=None):
    """Put the deploy paths back to the last good deploy. Returns (something undone?, notes)."""
    now = int(now or time.time())
    notes = []
    last = (read_last() or {}).get('commit')
    if not last:
        return False, ['no record of a last good deploy, so there is nothing to roll back to']
    if git('rev-parse', '--verify', '--quiet', f'{last}^{{commit}}').returncode:
        return False, [f'the last good commit {last[:10]} is not in the repository']
    if os.path.exists(os.path.join(REPO, '.git', 'MERGE_HEAD')) or os.path.exists(os.path.join(REPO, '.git', 'REVERT_HEAD')):
        return False, ['a merge or revert is in progress in the repository; not touching it']
    changed = False
    # 1. Uncommitted changes to tracked files in the deploy paths
    dirty = [l[3:].split(' -> ')[-1] for l in git('status', '--porcelain', '--', *paths).stdout.splitlines() if l and not l.startswith('??')]
    if dirty:
        os.makedirs(f'{STATE}/rollback', mode=0o700, exist_ok=True)
        patch = f'{STATE}/rollback/uncommitted-{now}.patch'
        with open(patch, 'w') as f:
            f.write(git('diff', 'HEAD', '--', *dirty).stdout)
        msg = f'avalon deploy rollback {now}'
        r = git('stash', 'push', '-m', msg, '--', *dirty)
        if r.returncode:
            return False, [f'could not set aside uncommitted changes: {(r.stderr or r.stdout).strip()[:200]}']
        changed = True
        notes.append(f'uncommitted changes in {", ".join(dirty[:5])} were set aside (git stash "{msg}"; patch {patch})')
    head = git('rev-parse', 'HEAD').stdout.strip()
    if head == last:
        return changed, notes or ['the deployed commit is already the last good one and nothing was uncommitted']
    # 2. One revert after the other
    ancestor = git('merge-base', '--is-ancestor', last, head).returncode == 0
    reverted = []
    if ancestor:
        plan = plan_reverts(last, head, paths)
        for c, merge in plan:
            r = git('revert', '--no-edit', *(['-m', '1'] if merge else []), c)
            if r.returncode:
                git('revert', '--abort')
                notes.append(f'git revert of {c[:10]} did not apply cleanly; restoring the files instead')
                break
            reverted.append(c)
        else:
            if reverted:
                write_reverted(reverted, now)
                notes.append(f'reverted {len(reverted)} commit(s) since the last good deploy {last[:10]}: {", ".join(c[:10] for c in reverted)}')
            return bool(reverted) or changed, notes or ['no commit since the last good deploy touched the deployed code']
    # 3. Otherwise one commit that restores the files
    now_files = set(git('diff', '--name-only', '--no-renames', last, 'HEAD', '--', *paths).stdout.split())    # a rename must list the old file too
    if not now_files:
        return bool(reverted) or changed, notes + ['the deployed code already matches the last good deploy']
    in_last = set(git('ls-tree', '-r', '--name-only', last, '--', *paths).stdout.split())
    keep = sorted(now_files & in_last)
    gone = sorted(now_files - in_last)
    if keep:
        git('checkout', last, '--', *keep, check=True)
    if gone:
        git('rm', '-q', '--', *gone, check=True)
    git('commit', '-q', '-m', f'Rollback: restore deployed code to last good deploy {last[:10]} (automatic deploy rollback)', '--', *(keep + gone), check=True)
    if ancestor:
        write_reverted([c for c, _ in plan_reverts(last, head, paths)], now)      # the one commit has undone all of these
    notes.append(f'restored {len(keep) + len(gone)} file(s) to the last good deploy {last[:10]} in one commit')
    return True, notes


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ''
    if cmd == 'baseline':
        head = git('rev-parse', 'HEAD').stdout.strip()      # HEAD before the restart, for live_version when the start time is unknown
        res = run_checks([k for k in wanted_checks() if k in RUNTIME_CHECKS])
        print(json.dumps({'failing': sorted(k for k, (ok, _) in res.items() if not ok), 'head': head}))
        return 0
    if cmd == 'verify':
        base, lo = parse_baseline(argv[2] if len(argv) > 2 else '')
        lo = (take_handoff('rolled') or {}).get('head') or lo        # after an undo, that version was started
        site_ok = len(argv) > 3 and argv[3] == '1'
        time.sleep(float(os.environ.get('DEPLOY_SETTLE', '3')))   # give background threads a moment to log their errors
        after = run_checks(wanted_checks()) if site_ok else {}
        roll, why = decide(site_ok, base, after, (read_last() or {}).get('failing', ()))
        for k, (ok, d) in sorted(after.items()):
            print(f'  {"ok  " if ok else "FAIL"} {k}: {d}')
        if roll:
            print(why, file=sys.stderr)
            return 10
        print(why)
        live, maybe = live_version(lo)          # what the site loaded passed the checks, not the HEAD of this moment
        put_handoff('verified', {'commit': live, 'maybe': maybe,
                                 'failing': sorted(k for k, (ok, _) in after.items() if not ok)})     # only for record in this deploy
        return 0
    if cmd == 'record':
        v = take_handoff('verified')
        if not v or not v.get('commit'):
            live, maybe = live_version()
            v = {'commit': live, 'maybe': maybe, 'failing': []}
        write_last(v['commit'], v.get('failing') or [], maybe=v.get('maybe') or ())
        print(f'last good deploy: {v["commit"][:10]}')
        return 0
    if cmd == 'rollback':
        try:
            did, notes = rollback()
        except Exception as e:
            did, notes = False, [f'{type(e).__name__}: {e}']
        if did:
            put_handoff('rolled', {'head': git('rev-parse', 'HEAD').stdout.strip()})     # this version is built and started next
        for n in notes:
            print(n)
        return 0 if did else 1
    if cmd == 'last':
        print(json.dumps(read_last()))
        return 0
    print(__doc__)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv))
