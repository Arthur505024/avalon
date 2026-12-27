"""QUEST step: test. Moved out of quest_runner; write names of the runner as R.<name>, no from-import.
Tests patch _psi_cpu and _launch_tests on quest_runner: calls that moved here use R.<name> too.
CI takes no slot of the host: the local path still calls R._launch_tests; ci only pushes in this tick, then asks once a tick.
`auto` in test_runners: this host when its test slot is free, else the next place in the list (docs/settings/projects.md)."""
import contextlib, json, os, re, shlex, time
import quest_runner as R
import forge.branch as branch
import forge.github as gh

QUICK_TEST = 'tests/test_test_select.py'     # the quick test for a change that selects none (documents only)

def _selection(st, now):
    """What the test step runs for this branch -> (test files or None = the whole suite, the selection's record)."""
    try:
        r = R.test_select.branch(R._base(st), R._wt_path(st))
    except Exception as e:
        r = {'selected': 'ALL', 'total': None, 'reason': f'selection failed: {type(e).__name__}: {e}'[:300]}
    sel = r.get('selected')
    return R.test_loops.outer(st, (list(sel) or [QUICK_TEST]) if isinstance(sel, list) else None, r, R.state_dir('logs'), now)

def _is_core(st, pj):
    return (st.get('project') or R.projects.DEFAULT) == R.projects.DEFAULT and pj.get('test') == 'tests/run.sh'

def _branch_test_cmd(st, pj, now):
    """Test command for a branch. In core only the files test_select picks, or the whole suite when it says ALL or fails; other projects use their
    own command. The choice is written to logs/<id>.test.r<n>.<ts>.select.json (docs/test-selection.md)."""
    cmd = pj['test']
    if not _is_core(st, pj):
        return cmd
    files, r = _selection(st, now)
    sel = r.get('selected')
    rec = {'selected': sel, 'total': r.get('total'), 'mode': 'all' if files is None else 'list',
           'reason': r.get('reason'), 'started': int(now)}
    if files is not None and not sel:
        rec['quick'] = QUICK_TEST
    rec['estimate_s'] = st['test_estimate_s'] = R.test_estimate(len(files or []) or (1 if files is not None else None), r.get('total'))
    try:
        with open(os.path.join(R.state_dir('logs'), f'{st["id"]}.{st["step"]}.r{st["round"]}.{int(now)}.select.json'), 'w') as f:
            json.dump(rec, f, ensure_ascii=False)
    except OSError:
        pass
    return cmd if files is None else shlex.join([cmd, *files])

_CI_KEYS = ('ci_sha', 'ci_branch', 'ci_remote', 'ci_url', 'etag', 'test_runner', 'ci_pushed', 'runner_at', 'ci_retried', 'ci_state', 'runner_note')
ENV_STATES = ('cancelled', 'timed_out')   # forge/ci maps startup_failure, skipped, stale and the like to these two
CI_STUCK_S = 3600                          # no result an hour after the push: environment problem
PROBE_S = CI_STUCK_S + 600                  # longer than any run is waited for
ENV_WAIT_S = 900                           # wait before all runners are tried again
# Steps of .github/workflows/ci.yml that name no test but still judge the quest's own files.
CHECK_STEPS = ('Compile Python', 'Check Bash syntax', 'Scan tracked files for secrets')
ENV_TEXT = 'CI environment problem on every test runner'
SHORT_S = 60                               # auto: a selected list of at most this many seconds is not worth a run on GitHub
CI_PAUSE, CI_PAUSE_S = 'ci-paused.json', 86400   # GitHub gives no reason and no date with a refusal: one card asks again a day later

def _pauses():
    d = R.rjson(os.path.join(R.paths.STATE, CI_PAUSE))
    return d if isinstance(d, dict) else {}

def _pause(st):
    """This project's pause: {'until': epoch, 'probe': [card, epoch] once that card tries GitHub again}; {} = GitHub answered since."""
    d = _pauses().get(st.get('project') or R.projects.DEFAULT)
    return d if isinstance(d, dict) and isinstance(d.get('until'), (int, float)) else {}

def _set_pause(st, pause):
    with contextlib.suppress(OSError):          # not written: the next card finds out by itself
        R.wjson(os.path.join(R.paths.STATE, CI_PAUSE), dict(_pauses(), **{st.get('project') or R.projects.DEFAULT: pause}))

def ci_paused(st, now):
    """Do this project's cards stay off GitHub, because it did not start a run? Until when (epoch), or True: the day is over and
    another card is trying GitHub now (its claim lapses, in case that card was closed); None = not paused."""
    pause = _pause(st)
    if now < pause.get('until', 0):
        return pause['until']
    card, at = pause.get('probe') or (None, 0)
    return True if card and card != st.get('id') and now - at < PROBE_S else None

def _pause_ci(st, now):
    until = int(now) + CI_PAUSE_S
    _set_pause(st, {'until': until})
    R._note(st, 'ci-paused', _pause_text(until), now)

def _probe_done(st, started):
    """The run of the card that tried GitHub again is over. started = it ran there: the pause is gone; else the next card may try."""
    pause = _pause(st)
    if (pause.get('probe') or [None])[0] == st.get('id') is not None:
        _set_pause(st, {} if started else {'until': pause['until']})

def _pause_text(until):
    if until is True:
        return 'GitHub did not start the tests; another card is trying it again now'
    return f'GitHub did not start the tests; next try {time.strftime("%m-%d %H:%M", time.localtime(until))}'

def _offers_ci(st):
    return 'ci' in R.projects.test_runners(R._proj(st))

def _clear_ci(st):
    for key in _CI_KEYS:
        st.pop(key, None)

def _should_choose(st):
    """Choose a runner only for a new round, not when one is set, running, waiting for a rerun, or CI is being asked."""
    if st.get('pid') or st.get('test_runner') == 'local' or tt_pending(st):
        return False
    if st.get('ci_sha') and st.get('cpu_wait') is None:
        return False
    return _offers_ci(st)

def _ci_line(name):
    module, _, test = name.rpartition('.')
    if module and test and ' ' not in name and ')' not in name:
        return f'FAIL: {test} ({module})'
    return 'ERROR: ci (runner)'

def _own_workflow(st):
    """Did this card change something under .github (its run was made by its own workflow file)? None = git cannot tell.
    forge/branch.py does not push such a card; this is the second lock, for a run that was pushed all the same.
    (A public tree always gets branch.WORKFLOW.)"""
    if R.projects.ci_tree(R._proj(st)) != 'full':
        return False
    try:                                     # three dots: what main changed since the push is not this card's
        return bool(branch._lines(R._wt_path(st), ['diff', '--name-only', '--no-renames', f'{R._base(st) or "main"}...{st["ci_sha"]}', '--', '.github']))
    except branch._GitError:
        return None

WHOLE = re.compile(r"""^\s*(?:-\s+)?(?:run:\s*)?(?:[^#\n]*&&\s*)?tests/run\.sh['"]?\s*$""", re.M)   # a command of its own, without arguments: not a list, not `|| true`

def _whole_tree(st, pj, skipped):
    """The tree GitHub tested, only when its pass is worth a full run on this host (test_loops.outer): the main project with the
    whole tree, tested by the workflow file that is on main, that file runs the whole suite and lets no step fail, and no more
    tests were skipped than in the last full run here (`skipped`; a test that cannot run there was not passed). Else None."""
    if not _is_core(st, pj) or R.projects.ci_tree(pj) != 'full' or _own_workflow(st) is not False:
        return None
    here = R.test_loops.host_skips(R.state_dir('logs'))
    if skipped is None or here is None or skipped > here:
        return None
    try:
        text = branch._git(R._wt_path(st), ['cat-file', 'blob', f'{st["ci_sha"]}:.github/workflows/{pj["ci_workflow"]}'])
    except branch._GitError:
        return None
    return R.test_loops.tree(R._wt_path(st), st['ci_sha']) if WHOLE.search(text) and not re.search(r'continue-on-error|\bset \+', text) else None

def _write_ci_log(st, now, out, tree=None):
    now = int(now or time.time())
    log = os.path.join(R.state_dir('logs'), f'{st["id"]}.{st["step"]}.r{st["round"]}.{now}.log')
    if out.get('verdict') == 'failure':
        names = [n for n in out.get('failed_tests') or [] if isinstance(n, str) and n]
        lines, rc = [*(out.get('trace') or []), *(_ci_line(n) for n in names)] if names else [], 1
        if not names:                       # no test to name: the failed step and its last lines tell the builder what to fix
            steps = ', '.join(out.get('failed_steps') or [])
            lines = [f'CI step failed: {steps}; its last lines:', *(out.get('log_tail') or [])] if steps else []
            lines += [*filter(None, [out.get('why')]), 'ERROR: ci (runner)']
    else:
        lines, rc = ['OK'], 0
    with open(log, 'w', encoding='utf-8') as handle:
        handle.write('\n'.join(lines) + '\n')
    if tree and rc == 0:                     # the record a full run on this host leaves: the check after the merge reads it
        with open(log + '.tree', 'w', encoding='utf-8') as handle:
            handle.write(f'{tree}\n')
        open(log + R.test_loops.ELSEWHERE, 'w').close()        # the hourly check here still has to run it (checks.c_tests)
        st['full_tree'] = [st['round'], log]
    with open(log + '.rc', 'w', encoding='utf-8') as handle:
        handle.write(f'{rc}\n')
    st.update(log=log, pid=None, step_started=now)

def _drop_branch(st):
    if st.get('ci_branch') and st.get('ci_remote'):
        if branch.delete(R._wt_path(st), st['ci_remote'], st['ci_branch']):
            st.pop('ci_branch')              # gone: closing the card does not ask the remote again

def _no_verdict(st, out):
    """A failure that names no test and no check step says nothing about the quest (12-25: the suite was killed, exit code 137):
    the first one on a tree is an environment problem, the second one on the same tree counts."""
    if out.get('failed_tests') or set(out.get('failed_steps') or []) & set(CHECK_STEPS):
        return False
    try:
        tree = branch._git(R._wt_path(st), ['rev-parse', '--verify', f'{st.get("ci_sha")}^{{tree}}']).strip()
    except branch._GitError:
        tree = f'round {st.get("round")}'
    seen, st['ci_no_verdict'] = st.get('ci_no_verdict'), tree
    return seen != tree

def _poll_ci(st, now):
    """Ask once per tick. Only success and failure write a log (a result of this card). Cancelled, timeout, no start, not finished an hour after
    the push, or failed without a test name: 'env'. All else waits (failed polls too). When finished the temporary branch is deleted."""
    pj = R._proj(st)
    # the names of failed tests are in the job log
    names = {'parse': R.failed_tests, 'skips': R.test_loops.skips} if R.projects.ci_tree(pj) == 'full' else {}
    try:
        out = gh.poll(st, st.get('ci_sha'), pj.get('ci_token'), pj.get('ci_workflow'), st.get('ci_url'), **names)
    except gh.PollError:
        out = None
    out, broken = out if isinstance(out, dict) else {}, False
    if out.get('refused') == 'no_jobs' and _own_workflow(st):       # it changed .github/ and GitHub found no job to run: its own fault
        broken, out = True, {'verdict': 'failure', 'why': 'GitHub found no job to run: the change under .github/ broke the workflow file'}
    elif names and out.get('verdict') == 'failure' and _no_verdict(st, out):
        _probe_done(st, False)
        return 'env'
    if out.get('verdict') in ('success', 'failure'):
        _write_ci_log(st, now, out, _whole_tree(st, pj, out.get('skipped')) if out['verdict'] == 'success' else None)
        _drop_branch(st)
        _probe_done(st, not broken)
        return out['verdict']
    pushed, st['ci_state'] = st.get('ci_pushed'), out.get('state') or st.get('ci_state')
    stuck = isinstance(pushed, (int, float)) and (now or time.time()) - pushed >= CI_STUCK_S
    if (out.get('refused') or stuck and st['ci_state'] == 'queued') and _own_workflow(st) is False:
        _pause_ci(st, now or time.time())        # never started: the next cards need not find out one by one
    if out.get('state') in ENV_STATES or stuck:
        _probe_done(st, st['ci_state'] == 'running')
        return 'env'
    return None

def _ci_env(st, now, cfg):
    """CI had an environment problem: once more on the same runner (with the checks before a push), then the next one. This machine as the next:
    None, and the caller queues for a slot. None left: blocked as 'environment', back to the queue. No round is counted."""
    at, retried = st.get('runner_at', 0), st.get('ci_retried')
    _drop_branch(st)
    _clear_ci(st)
    which = 'wait'
    if retried != at:
        st['ci_retried'] = at
        which = _start_runner(st, now, cfg, at, only=True)
    if which == 'wait':
        which = _start_runner(st, now, cfg, at + 1)
    if which == 'wait':
        _clear_ci(st)
        return R._block(st, 'environment', {}, now, f'{ENV_TEXT}; trying the list again in {ENV_WAIT_S // 60} minutes')
    if which == 'ci':
        R.save(st)
        return R._act(st, 'wait', 'CI is still running')
    return None

def _push_ci(st, project, repo):
    """Push to CI: the public tree, or with ci_tree = full the whole branch. Before every full push, ask whether that repository is private."""
    base = R._base(st) or 'main'
    if R.projects.ci_tree(project) != 'full':
        return branch.push(repo, st['id'], remote=project['ci_remote'], base=base)
    return branch.push_full(repo, st['id'], project['ci_remote'], base, lambda url: gh.is_private(url, project['ci_token']))

def _slot_free(st, now, cfg):
    """This card would get the host's test slot now: free, and nobody ahead of it. It leaves the line again, so that a card on GitHub
    holds up nobody. (Taken for real a moment later in the same tick; if a builder is quicker, the card waits in the host's line.)"""
    slot, _ = R.cpu_queue.step_take(st, 'test', R.cpu_limit(cfg), now, lambda n: R.cpu_take(n, False, f'card {st["id"]} test'), R.BACKLOG)
    if slot is not None:
        os.close(slot)
    R.cpu_queue._TOUCHED.discard(str(st['id']))
    R.cpu_queue.settle(st['id'])
    return slot is not None

def _short(st, now):
    """The branch needs only selected tests and they take at most SHORT_S by the recorded times. Not known = not short."""
    if not _is_core(st, R._proj(st)):
        return False
    files, r = _selection(dict(st), now)        # a copy: outer() notes the coming run in the state, and this is only a question
    took = files is not None and R.test_duration.list_seconds(files, r.get('total'), now=now)
    return bool(took) and took <= SHORT_S

def _on_host(st, at, until, wait=None):
    """wait = now: the card still has to queue for the slot; None: the caller holds it."""
    st.update(test_runner='local', runner_at=at)
    if wait is not None:
        st.setdefault('cpu_wait', int(wait))
    st.pop('runner_note', None)
    if until:                                # the board's line for this card (quest_board._card)
        st['runner_note'] = _pause_text(until)
    return 'local'

def _start_runner(st, now, cfg, start=0, only=False):
    """In the order of the project (from number start; only = just that one). CI cannot push: the next one; none left: wait without slot, park or
    round. auto = the host when its slot is free or the list is short, else the next place; when no place is left, the host's line. While
    GitHub is paused its place is skipped, unless the list has no host in it."""
    project, repo = R._proj(st), R._wt_path(st)
    runners = R.projects.test_runners(project)
    until = ci_paused(st, now) if {'local', 'auto'} & set(runners) else None
    github = R.projects.ci_ready(project) and not until
    for i, name in enumerate(runners[start:start + 1] if only else runners[start:], start):
        if name == 'local' or name == 'auto' and (not github or _slot_free(st, now, cfg) or _short(st, now)):
            return _on_host(st, i, until, now)
        if name != 'ci' or not github:
            continue
        out = _push_ci(st, project, repo)
        if isinstance(out, dict) and out.get('reason') == 'workflow':      # it changes .github/: this host, also when the list has no local
            return _on_host(st, i, None, now)
        if not isinstance(out, dict) or not out.get('pushed') or not out.get('sha'):
            continue
        st.update(test_runner='ci', runner_at=i, ci_pushed=int(now), ci_sha=out['sha'], ci_branch=out.get('branch'), ci_remote=out.get('remote'),
                  ci_url=branch._url(repo, out.get('remote')))
        for key in ('cpu_wait', 'pid', 'runner_note'):
            st.pop(key, None)
        if pause := _pause(st):              # the first card after the day: the others wait for its answer here
            _set_pause(st, dict(pause, probe=[st['id'], int(now)]))
        return 'ci'
    if 'auto' in runners and not only:
        return _on_host(st, runners.index('auto'), until, now)
    st.pop('cpu_wait', None)
    return 'wait'

def _launch_tests(st, files, now, slot=None):
    """Run the tests in the work copy (first build and commit if hub-web sources changed); returns whether it built.
    If the project has ci and this run is not set to local (or a rerun after a host timeout), nothing is pushed or started here:
    the caller gives its slot back, and in the next tick the test step pushes; CI takes no slot of the host.
    The caller holds the slot and `auto` comes first: that is a free host, so the tests start here."""
    if st.get('test_runner') != 'local' and _offers_ci(st) and not tt_pending(st):
        _clear_ci(st)
        if slot is None or R.projects.test_runners(R._proj(st))[0] != 'auto':
            return False
        _on_host(st, 0, ci_paused(st, now or time.time()))
    st['test_runner'] = 'local'
    pj, now = R._proj(st), now or time.time()
    need_build = bool(pj.get('build')) and any(f.startswith('hub-web/') and f.endswith('.src.html') for f in files)
    commit = shlex.join(['python3', os.path.join(R.HERE, 'wt_git.py'), R._wt_path(st), R._repo(st), 'hub-web', 'build hub-web'])   # the engine's copy, not the branch's
    sh = (f'{pj["build"]} && {commit} && ' if need_build else '') + R._harness_cmd(st, _branch_test_cmd(st, pj, now))
    R.launch(st, ['bash', '-c', sh], cwd=R._wt_path(st), now=now, slot=slot)
    return need_build

def _commit_refused(st, text):
    """The reason wt_git.py wrote in the log when it refused to commit the build in this card's work copy, or None."""
    m = re.search(rf'refused: ({re.escape(os.path.realpath(R._wt_path(st)))}.*)', text)
    return m and f'work copy refused: {m.group(1)}'

TT_WAIT_S = 600

def _psi_cpu():
    """some avg10 of /proc/pressure/cpu, or None."""
    try:
        with open('/proc/pressure/cpu') as f:
            return float(re.search(r'avg10=([\d.]+)', f.readline()).group(1))
    except (OSError, AttributeError, ValueError):
        return None

def suite_timed_out(rc, text):
    """The suite hit a time limit (faulthandler prints 'Timeout (0:..)!', timeout exits with 124), without a FAIL or ERROR line."""
    if rc != 124 and not re.search(r'Timeout \(0:[\d:.]+\)!', text):     # progress dots can stand on the same line
        return False
    return not re.search(r'^(FAIL|ERROR):', text, re.M)

TT_TEXT = 'tests timed out (host busy)'
def tt_pending(st):     # a suite timed out and its one rerun has not started: waiting for less pressure, or for a slot
    return (st or {}).get('step') == 'test' and (st.get('tt_wait') is not None or not st.get('pid') and st.get('cpu_wait') is not None
                                                 and (last := _last_own(st)).get('event') == 'test-timeout' and last.get('round') == st.get('round'))

def _last_own(st):
    """Last entry of the history that is not blocked / unblocked: such entries may follow a test-timeout."""
    from rules import blocked
    return next((h for h in reversed(st.get('history') or []) if isinstance(h, dict) and h.get('event') not in blocked.EVENTS), {})

def check_failure(rc, text):
    """Why the check failed, never just its last line: the test it hung in, the failed tests, or the exit code."""
    tids = R.failed_tests(text)
    out = f'failed ({rc})'
    if rc in ('timeout', 124) or re.search(r'Timeout \(0:[\d:.]+\)!', text or ''):
        dump = (text or '').split('Timeout (')[-1]
        hung = re.search(r'File "[^"]*?(test_\w+)\.py", line \d+ in (test\w*)', dump)
        out = 'timed out' + (f' in {hung[1]}.{hung[2]}' if hung else '')
    if tids:
        return out + ': ' + ', '.join(tids[:5]) + (f' (+{len(tids) - 5} more)' if len(tids) > 5 else '')
    if out.startswith('timed out'):
        return out
    err = [l.strip() for l in (text or '').splitlines() if re.search(r'error|fail|assert', l, re.I)]
    return out + ': ' + (err[-1][:200] if err else 'no FAIL/ERROR lines in the output')

def _step_test(st, task, cfg, quota_ok, now):
    if st.get('refresh_tests'):                 # failed tests run again on main, or wait for a slot
        return R._refresh_check(st, cfg, now, task)
    if (st.get('blocked_by') or {}).get('code') == 'environment':   # handled here: elsewhere an unknown code counts as cleared
        n = now or time.time()
        if n - (st['blocked_by'].get('since') or 0) < ENV_WAIT_S or R.ROOM is not None and not R.ROOM(st):
            return R._act(st, 'wait', f'{ENV_TEXT}; waiting {ENV_WAIT_S // 60} minutes before trying the list again')
        from rules import blocked
        blocked.clear(st, n)
        st.pop('resume_step', None)
        _clear_ci(st)                            # start again with the first runner
    if st.get('blocked_by'):                    # main was broken: test again, or go on to the review
        if w := R._resume_or_wait_quota(st, quota_ok, now, task if st.get('resume_step') == 'review' else None, cfg):
            return w
        if st['step'] != 'test':
            R.save(st)
            return R._act(st, 'advance', f'{st["step"]} next (block cleared)')
    if st.get('tt_wait') is not None:          # busy machine: wait for less pressure or 10 minutes, then run it once more
        st.setdefault('cpu_wait', st['tt_wait'])   # place in the queue
        if not ((p := R._psi_cpu()) is not None and p < cfg.get('psi_cpu_max', 20) or (now or time.time()) - st['tt_wait'] >= TT_WAIT_S):
            R.save(st)
            return R._act(st, 'wait', f'{TT_TEXT}; waiting for CPU pressure to drop before one re-run', cause='test_timeout')
        st.pop('tt_wait')                        # try for a slot in this tick; until then tt_pending keeps the reason
    if st.get('cpu_wait') is not None and st.get('ci_sha') and not tt_pending(st):
        _clear_ci(st)                            # forget the old commit, or the poll would ask for it again
    if st.get('ci_sha') and not st.get('pid') and st.get('test_runner') == 'ci':
        st.pop('cpu_wait', None)                 # CI does not queue for a test slot here
        if (got := _poll_ci(st, now)) is None:
            R.save(st)
            return R._act(st, 'wait', 'CI is still running')
        if got == 'env' and (a := _ci_env(st, now or time.time(), cfg)):
            return a
    elif _should_choose(st):
        which = _start_runner(st, now or time.time(), cfg)
        if which == 'wait':
            R.save(st)
            return R._act(st, 'wait', 'waiting for a test runner')
        if which == 'ci':
            R.save(st)                           # only push now; the next tick asks for this commit
            return R._act(st, 'wait', 'CI is still running')
    if st.get('cpu_wait') is not None:          # scope passed, waiting for a test slot
        def go(slot, tt=tt_pending(st)):
            R._launch_tests(st, st.get('files') or [], now, slot)
            R.save(st)
            return R._act(st, 'advance', f'{TT_TEXT}; host calmer, re-running the tests once' if tt else f'got a CPU slot; tests launched{R.limit_text(st, ", ")}')
        a = R._with_cpu(st, cfg, now, go)          # a wait for a slot must not replace the reason test_timeout
        return R._act(st, 'wait', f'{TT_TEXT}; host calmer, waiting for a CPU slot for the one re-run', cause='test_timeout') if a['action'] == 'wait' and tt_pending(st) else a
    if (rc := R.poll(st, R._test_poll_s(st), now)) is None:
        return None
    with contextlib.suppress(Exception):      # a hint for builders; a failure here does not matter
        R.test_loops.save_often(R.state_dir('logs'), st['log'], R.failed_tests, now or time.time())
    refreshed = st.get('refreshed') == st['round']
    text = R._tail(st['log'], R.ALL_LINES) if rc != 0 else ''
    if rc == 128 and (why := _commit_refused(st, text)):     # the tests never ran; every round would be refused again
        return R.park(st, why, now, cause='guard')
    if 'auto' in R.projects.test_runners(R._proj(st)) and not suite_timed_out(rc, text):
        st.pop('test_runner', None)          # the next run of this card asks again where there is room; a rerun after a timeout stays here
    if refreshed and rc != 0:                 # failures after merging main have their own way: _refresh_failed
        tids, timed_out = R._blocking(st, text), R._refresh_timed_out(rc, text)
        if timed_out or not isinstance(rc, int) or tids != []:  # only quarantined tests failed: fine
            return R._refresh_failed(st, cfg, rc, tids, timed_out, now, task)
    elif rc != 0 and suite_timed_out(rc, text):    # an environment problem: no round
        if st.get('tt_done'):
            # The text avoids "timed out" and "timeout": a rescue would take that as chance and run it a third time. The board shows TT_TEXT
            return R.park(st, 'test suite hit the time cap twice on the same base (host busy); not re-run', now,
                        cause='test_timeout', board=f'{TT_TEXT} twice on the same base')
        st.update(tt_done=True, tt_wait=int(now or time.time()), pid=None)
        R._note(st, 'test-timeout', TT_TEXT, now, cause='test_timeout')
        R.save(st)
        return R._act(st, 'wait', TT_TEXT, cause='test_timeout')
    elif rc != 0 and (not isinstance(rc, int) or R._blocking(st, text) != []):   # no exit code (died, timeout) is never a pass
        if st.get('refresh_fix'):                    # the one fix round after merging main failed: park, no climb
            return R.park(st, 'refresh fix did not pass: ' + (' '.join(R._blocking(st, text) or []) or f'tests failed ({rc})')[:300], now)
        if rc != 'timeout' and (red := R.outside.main_red(st, text)) is not None:   # all of them fail on main too
            return R._block(st, 'main_red', red, now, 'tests failed only where main is red; waiting for the P0 test fix')
        return R._retry(st, task, cfg, f'tests {"timed out" if rc == "timeout" else f"failed ({rc})"}; last 40 lines:\n'
                      + R._tail(st['log']), now, quota_ok)
    if refreshed:                            # merging main brought only reviewed changes: no new review
        st.update(step=R.next_step(st, 'refreshed'), pid=None)
        R._note(st, 'tests-ok', 'after main refresh', now)
        R.save(st)
        return R._act(st, 'advance', 'tests passed after syncing main; merging without a new review')
    if o := R._outside(st, task):                 # quiet hours or a start rule says no: back to the queue
        a = R._block(st, o[0], o[1], now, o[2])
        st['resume_step'] = 'review'
        R.save(st)
        return a
    who = R._launch_review(st, task, cfg, quota_ok, now)
    if who is None:
        return R._act(st, 'wait', f'tests passed; waiting for a reviewer from a different vendor than {st.get("agent")}')
    R._note(st, 'tests-ok', who, now)
    R.save(st)
    return R._act(st, 'advance', f'tests passed; review by {who}' + (' (second pass, round-1 list only)' if st.get('blockers') else '') + R._skip_text(st))
