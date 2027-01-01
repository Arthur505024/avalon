"""One restart of the site after merges that changed engine files it has in memory (docs/confirm-before-deploy.md).

The site writes what it loaded (record). scheduler.tick calls tick(): when main has other content for one of those files, no quest is
between merge and deploy and none waits for a confirmation, it starts the project's deploy script as a deploy does (full pass of main's
tree reused, else the suite first), in the CPU test slot. It waits while the main checkout has uncommitted changes ('waiting' in the
state says so). While it runs its claim is first in the slot queue, so nothing merges, and
_deploy_holder names it, so no quest deploys. State: <STATE>/site-restart.json."""
import hashlib, importlib, importlib.util, os, re, shlex, subprocess, sys

import paths, test_sandbox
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
        tests or test_sandbox.note_from_log(st)
        if why := test_sandbox.not_run(st):
            rc = f'not run, refused by the sandbox: {why}'
        R.drop_main_copy(st)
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
    if why := R._dirty(st):                     # asked before the suite and again before the deploy script, as for a quest
        _release(R)                             # merges go on meanwhile; a suite that passed stays on record (main_tree)
        if st.get('waiting') != why:
            wjson(_path(KEY), dict(st, waiting=why))
            print(f'site restart waits: {why}', file=sys.stderr)
        return []
    if st.pop('waiting', None):
        wjson(_path(KEY), st)
    return _launch(R, st, cfg, repo, os.path.join(repo, script), files, since, now) or []


def _launch(R, st, cfg, repo, script, files, since, now):
    """Start the suite (in a temporary copy of main) or the deploy script. Rows only when there is no copy for the second time."""
    import cpu_queue
    slot, _ = cpu_queue.step_take(st, 'deploy', R.cpu_limit(cfg), now, lambda n: R.cpu_take(n, False, 'site restart'), R.BACKLOG)
    if slot is None:                            # a quest's tests run: this is next in line
        return
    try:
        log = R._git('log', '--first-parent', '--format=%h', f'{since}..HEAD', '--', *files, cwd=repo) if since else ''
        st.update(files=files, merges=(log or '').split(), code=_code(R, repo))
        if head := R.test_loops.needs_full(st, script):
            cwd, err = R.main_copy(st, 'HEAD')
            if err:                             # an environment problem: once more in the next tick
                return _no_copy(R, st, err)
            st.update(deploy_phase='tests', full_verified=head)
            R.launch(st, shlex.split(R._proj(st)['test']), cwd=cwd, now=now, slot=slot, full=True)
        else:
            R.launch(st, R.test_loops.deploy_cmd(st, script, []), cwd=os.path.dirname(script), now=now, slot=slot)
        wjson(_path(KEY), st)
        _hold_merges(now)
    except Exception:
        R.drop_main_copy(st)                    # nothing runs in it
        raise
    finally:
        os.close(slot)


def _no_copy(R, st, err):
    rows = []
    if st['copy_fails'] > 1:
        del st['copy_fails']
        st['tried'] = [st['code']]
        _release(R)
        rows = [{'id': KEY, 'action': KEY + '-failed', 'step': 'deploy', 'also_rolled_back': [],
                 'reason': f'site not restarted: environment problem, {err} twice; waiting merges: {", ".join(st["merges"]) or "none found"}'[:500]}]
    wjson(_path(KEY), st)
    return rows


# unittest's progress marks show a failed test before its summary is printed: a run cut off after one is no plain timeout
_FAILED_MARK = re.compile(r'(?m)[EF][.sxu]*Timeout \(|^(?=[sxuEF]*\.)[.sxuEF]*[EF]|^[sxu]*[EF][.sxuEF]*$')


def _result(R, st, repo, rc, tests, now):
    merges = ', '.join(st['merges']) or 'none found'
    out = R._tail(st['log'], R.ALL_LINES) if tests else ''
    cut = tests and not _FAILED_MARK.search(out) and R.suite_timed_out(124 if rc == 'timeout' else rc, out)   # by a time limit, no test failed
    again = cut and st.get('cut') != st['code']
    if again:
        st['cut'] = st['code']
    else:
        st['tried'] = [st['code']]              # once per version of the code; a run that was cut off gets one more
    if rc == 0:
        return {'id': KEY, 'action': KEY, 'step': 'deploy',
                'reason': f'the site was restarted; merges now live: {merges}; engine files: {", ".join(st["files"])}'[:500]}
    tail = R._tail(st['log'], 10)[-200:]
    if tests:
        st.pop('full_verified', None)
        ended = f'did not finish in {R._test_poll_s(st)} s' + ('; trying once more' if again else '') if cut else f'failed ({rc})'
        why, also = f'site not restarted: the full suite on main {ended}', []
    else:
        also = R.park_reverted_cards(st, now)
        gone = R._guard().read_reverted()['reverted']
        back = ', '.join(m for m in st['merges'] if R._undone(m, gone))
        why = f'site restart failed ({rc}); ' + (f'merges taken back: {back}' if back else 'no merge was taken back')
        st['tried'].append(_code(R, repo))      # the version after the rollback
    return {'id': KEY, 'action': 'wait' if again else KEY + '-failed', 'step': 'deploy', 'also_rolled_back': also,
            'reason': f'{why}; waiting merges: {merges}; quests parked or reopened: {", ".join(also) or "none"}: {tail}'[:500]}
