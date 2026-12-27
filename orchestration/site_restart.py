"""One restart of the site after merges that changed engine files it has in memory (docs/confirm-before-deploy.md).

The site writes what it loaded (record). scheduler.tick calls tick(): when main has other content for one of those files, no quest is
between merge and deploy and none waits for a confirmation, it starts the project's deploy script as a deploy does (full pass of main's
tree reused, else the suite first), in the CPU test slot. While it runs its claim is first in the slot queue, so nothing merges, and
_deploy_holder names it, so no quest deploys. State: <STATE>/site-restart.json."""
import hashlib, importlib, importlib.util, os, shlex, subprocess, sys

import paths
from jsonio import rjson, wjson

KEY = 'site-restart'
CODE = ('hub-web', 'orchestration', 'plugins', 'skills', 'tests')     # a failed restart is tried again when one of these changes


def _path(name):
    return os.path.join(paths.STATE, name + '.json')


def blob(path):
    """The file's git blob id, None without the file."""
    try:
        with open(path, 'rb') as f:
            data = f.read()
    except OSError:
        return None
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest()


def record(root, files):
    """The site, at its start: files = {repo path: blob} of the code it has in memory."""
    r = subprocess.run(['git', '-C', root, 'rev-parse', 'HEAD'], capture_output=True, text=True, timeout=30)
    wjson(_path('site-loaded'), {'root': os.path.realpath(root), 'head': r.stdout.strip(), 'files': files})


def running():
    return bool((rjson(_path(KEY)) or {}).get('pid'))


def stale(R, repo):
    """(loaded files that main has replaced, the version the site started from). An edit nobody committed does not count."""
    rec = rjson(_path('site-loaded')) or {}
    files = rec.get('files')
    if not files or rec.get('root') != os.path.realpath(repo) or (out := R._git('ls-tree', 'HEAD', '--', *files, cwd=repo)) is None:
        return [], None
    main = {p: meta.split()[2] for meta, _, p in (line.partition('\t') for line in out.splitlines())}
    return sorted(f for f, had in files.items() if main.get(f) != had and main.get(f) == blob(os.path.join(repo, f))), rec.get('head')


def _stopped():
    """STOP (stopping.py, when the engine has it) or scheduler.off."""
    return os.path.exists(os.path.join(paths.STATE, 'scheduler.off')) or bool(
        importlib.util.find_spec('stopping') and importlib.import_module('stopping').current())


def _quest_in_the_way(R, st):
    steps = [R.owner_wait.step(o) for q in R.active() if (o := R.load(q))]
    return any(s in ('verify', 'post', 'post-stopped', 'confirm', 'deploy') for s in steps) or R._verifying_other(st) or R._unconfirmed(st)


def _hold_merges(now):
    """First in the slot queue whatever else waits: a merge needs the slot, also on a host with several."""
    import cpu_queue
    for t in (0, now):                          # claim() keeps the first time as 'since'
        cpu_queue.claim(None, KEY, 0, 'P0', None, t)


def _release(R):
    import cpu_queue
    cpu_queue.drop(KEY)
    R.test_loops.unqueue({'id': KEY})


def _code(R, repo):
    return R._git('ls-tree', 'HEAD', '--', *CODE, cwd=repo)


def tick(R, cfg, now):
    """One step, under the scheduler lock. Returns the action row of a finished restart, else []."""
    try:
        return _tick(R, cfg, now)
    except Exception as e:
        print(f'site restart failed: {type(e).__name__}: {e}', file=sys.stderr)
        return []


def _tick(R, cfg, now):
    st = {**(rjson(_path(KEY)) or {}), 'id': KEY, 'step': 'deploy', 'round': 0}
    if not st.get('pid') and not os.path.exists(_path('site-loaded')):       # no site here, or one from before this record
        return []
    repo = R._repo(st)
    if st.get('pid'):
        tests = st.get('deploy_phase') == 'tests'
        rc = R.poll(st, R._test_poll_s(st) if tests else R.DEPLOY_S, now)
        if rc is None:
            _hold_merges(now)
            return []
        st['pid'] = None
        st.pop('deploy_phase', None)
        if tests and rc == 0:
            st['main_tree'] = R.test_loops.main_pass(st, repo, True)
            wjson(_path(KEY), st)               # on to the deploy script, if still nothing is in the way
        else:
            try:
                return [] if rc == 2 and not tests else [_result(R, st, repo, rc, tests, now)]   # 2 = a job runs: next tick
            finally:
                _release(R)
                wjson(_path(KEY), st)
    script = R._proj(st).get('deploy')
    files, since = stale(R, repo) if script else ([], None)
    if not files or _stopped() or _code(R, repo) in st.get('tried', []) or _quest_in_the_way(R, st):
        _release(R)
        return []
    _launch(R, st, cfg, repo, os.path.join(repo, script), files, since, now)
    return []


def _launch(R, st, cfg, repo, script, files, since, now):
    import cpu_queue
    slot, _ = cpu_queue.step_take(st, 'deploy', R.cpu_limit(cfg), now, lambda n: R.cpu_take(n, False, 'site restart'), R.BACKLOG)
    if slot is None:                            # a quest's tests run: this is next in line
        return
    try:
        log = R._git('log', '--first-parent', '--format=%h', f'{since}..HEAD', '--', *files, cwd=repo) if since else ''
        st.update(files=files, merges=(log or '').split(), code=_code(R, repo))
        if head := R.test_loops.needs_full(st, script):
            st.update(deploy_phase='tests', full_verified=head)
            R.launch(st, shlex.split(R._proj(st)['test']), cwd=repo, now=now, slot=slot, full=True)
        else:
            R.launch(st, R.test_loops.deploy_cmd(st, script, []), cwd=os.path.dirname(script), now=now, slot=slot)
        wjson(_path(KEY), st)
        _hold_merges(now)
    finally:
        os.close(slot)


def _result(R, st, repo, rc, tests, now):
    merges = ', '.join(st['merges']) or 'none found'
    st['tried'] = [st['code']]                  # once per version of the code, whatever came of it
    if rc == 0:
        return {'id': KEY, 'action': KEY, 'step': 'deploy',
                'reason': f'the site was restarted; merges now live: {merges}; engine files: {", ".join(st["files"])}'[:500]}
    tail = R._tail(st['log'], 10)[-200:]
    if tests:
        st.pop('full_verified', None)
        why, also = f'site not restarted: the full suite on main failed ({rc})', []
    else:
        also = R.park_reverted_cards(st, now)
        gone = R._guard().read_reverted()['reverted']
        back = ', '.join(m for m in st['merges'] if R._undone(m, gone))
        why = f'site restart failed ({rc}); ' + (f'merges taken back: {back}' if back else 'no merge was taken back')
        st['tried'].append(_code(R, repo))      # the version after the rollback
    return {'id': KEY, 'action': KEY + '-failed', 'step': 'deploy', 'also_rolled_back': also,
            'reason': f'{why}; waiting merges: {merges}; quests parked or reopened: {", ".join(also) or "none"}: {tail}'[:500]}
