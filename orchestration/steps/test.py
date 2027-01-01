"""QUEST step: test. Moved out of quest_runner; write names of the runner as R.<name>, no from-import.
Tests patch _psi_cpu and _launch_tests on quest_runner: calls that moved here use R.<name> too.
CI takes no slot of the host: the local path still calls R._launch_tests; ci only pushes in this tick, then asks once a tick.
The scope step chooses the place and pushes in the tick in which it passes (after_scope), before it asks for the slot.
`ci-public`: the public tree is tested in the public repository (ci_name), and at the same time the tests that are not in it, or were skipped
there the last time (SKIPS_FILE), run here. ci_skipped = the test files with a skipped test by the log of the run there, None = its list is no
proof, and then all that can skip themselves run here (_not_public). What the part here has not run of them runs after it (_left_out).
ci_sha = GitHub has not answered; ci_public = the tree that passed there; ci_here = the tree of the part here (pid, log and cpu_wait belong to
it), ci_here_log = its log once it has passed. Both passed on one tree = a full test (_record_pass).
No verdict there: a part here that has started is kept (_kept). ci_second = this host runs more test files after that part: the others, or with
ci_public those of _left_out ('', then the log of that run). Nothing to keep: ci_all = [round, tree] for which this host runs the whole suite.
ci_whole = the runner `ci` passed instead (the tree when that is worth a full test, else None).
A project whose test files cannot be named has no ci_here: its test command runs here after the pass there.
`auto` in test_runners: this host when its test slot is free, else the next place in the list (docs/settings/projects.md)."""
import contextlib, json, os, re, shlex, time
import quest_runner as R
import forge.branch as branch
import forge.github as gh
from projects import PUBLIC_CI

_clock = time.monotonic                      # how long this tick has worked: a push may take a minute, and a run has its whole time limit after it
QUICK_TEST = 'tests/test_test_select.py'     # the quick test for a change that selects none (documents only)

def _selection(st, now):
    """What the test step runs for this branch -> (test files or None = the whole suite, the selection's record)."""
    try:
        r = R.test_select.branch(R._base(st), R._wt_path(st))
        if PUBLIC_CI in R.projects.test_runners(R._proj(st)) and branch.only_private(R._wt_path(st), R._base(st) or 'main'):
            r = dict(r, selected='ALL', reason='it changes no public file')
    except Exception as e:
        r = {'selected': 'ALL', 'total': None, 'reason': f'selection failed: {type(e).__name__}: {e}'[:300]}
    if 'ci_all' in st and st['ci_all'] == _attempt(st):
        r = dict(r, selected='ALL', reason='no result that counts from the public repository')
    sel = r.get('selected')
    return R.test_loops.outer(st, (list(sel) or [QUICK_TEST]) if isinstance(sel, list) else None, r, R.state_dir('logs'), now)

def _attempt(st):
    return [st['round'], R.test_loops.tree(R._wt_path(st))]

def _is_core(st, pj):
    return (st.get('project') or R.projects.DEFAULT) == R.projects.DEFAULT and pj.get('test') == 'tests/run.sh'

def _branch_test_cmd(st, pj, now):
    """Test command for a branch. In core only the files test_select picks, or the whole suite when it says ALL or fails; other projects use their
    own command. The choice is written to logs/<id>.test.r<n>.<ts>.select.json (docs/test-selection.md)."""
    cmd = pj['test']
    if not _is_core(st, pj):
        return cmd
    rest, second = _only_rest(st), 'ci_second' in st and bool(st.get('ci_here_log'))
    files, r = _not_public(st, second) if rest else _selection(st, now)
    if rest and not second:
        st.update(ci_here_list=files, ci_here_files=len(files or []))      # what this part really runs: a second run leaves these out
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

KNOWN_SUITE = 'tests/run.sh'                 # the only test command known to take -k <test id>

def main_cmd(st, tids=()):
    """argv of the project's test command everywhere but on the branch: after the merge, in the rerun, on main to compare, before a deploy. The same
    shell as on the branch. tids narrow KNOWN_SUITE only; any other command runs whole, and the caller looks for the ids in its output."""
    cmd = R._proj(st)['test']
    return ['bash', '-c', cmd] if runs_whole(st) else [cmd, *(a for t in tids for a in ('-k', t))]

def runs_whole(st):
    return R._proj(st)['test'] != KNOWN_SUITE

def _only_rest(st):
    """Do the public tests of this very tree run, or have they passed, in the public repository? Then only the others run here."""
    return bool({st.get('ci_public'), st.get('ci_here')} & {R.test_loops.tree(R._wt_path(st))} - {None})

def _tested_tree(st):
    """The tree that GitHub got, while the work copy holds exactly that (no edits in tracked files). Only core; else None."""
    tree = st.get('ci_tested')               # not noted (pushed by an older version): the part here runs, but nothing counts as a full test
    return tree if tree and tree == (st.get('ci_public') or st.get('ci_here')) and _is_core(st, R._proj(st)) and tree == R.test_loops.checkout_tree(R._wt_path(st)) else None

def _torn(st):
    """Both parts have passed, but not on one and the same work copy: it has edits now, or had some when the part here started.
    (ci_sha is still there: GitHub's part was all there is.) Pushed by an older version, which did not note the tree: False."""
    if not st.get('ci_tested') or not (st.get('ci_public') or st.get('ci_here')) or not _is_core(st, R._proj(st)):
        return False
    return not _tested_tree(st) or 'ci_sha' not in st and st.get('ci_rest_log') != st['log']

def _ran_here(st):
    """The test files of the part here. A card from an older version has no list: then from the record next to the log of that part. Not known: None."""
    if 'ci_here_list' in st:
        return st['ci_here_list']
    rec = R.rjson(re.sub(r'\.log$', '.select.json', st.get('ci_here_log') or st['log']))
    files = rec.get('selected') if isinstance(rec, dict) else None
    return files if isinstance(files, list) else None

CAN_SKIP = r'skipIf|skipUnless|skipTest|SkipTest|unittest\.skip'      # such a test may have skipped itself on GitHub

LOADS_OTHERS = r'def load_tests|loadTestsFrom'       # such a file runs the tests of other files, which may be not public, and no list names those

def _marked(wt, mark):
    """The test files with this mark at HEAD; none = an empty set (git grep exits with 1). Git cannot tell: None."""
    with contextlib.suppress(OSError, R.subprocess.SubprocessError):
        r = R.wt_git.run(wt, 'grep', '--no-color', '-lzE', mark, 'HEAD', '--', *R.test_select.TEST_DIRS, env=branch._env(), timeout=60)
        if r.returncode in (0, 1) and not r.stderr:
            return {p.removeprefix('HEAD:') for p in r.stdout.split('\0') if p}
    return None

SKIPS_FILE = 'ci-skipped.json'               # {project: the test files with a skipped test in its last run in the public repository}

def _skip_lists():
    d = R.rjson(os.path.join(R.paths.STATE, SKIPS_FILE))
    return d if isinstance(d, dict) else {}

def _expected(st):
    """The test files that GitHub will probably skip tests in, so that the part here can start before its answer; not known: None."""
    files = _skip_lists().get(st.get('project') or R.projects.DEFAULT)
    return files if isinstance(files, list) and all(isinstance(p, str) for p in files) else None

def _skipped_there(st, counted):
    """The public test files that GitHub skipped a test in, by the log of this very run (test_loops.skipped_files). A log that does not name every
    public test file is not whole, so it proves nothing: None. Else the list is kept for the next card (_expected)."""
    wt = R._wt_path(st)
    try:
        every = _test_files(wt)
    except branch._GitError:
        return None
    public = set(every).difference(branch.private_paths(wt, 'HEAD', every))
    if not isinstance(counted, dict) or not public.issubset(counted):
        return None
    files = sorted(p for p in public if counted[p])
    with contextlib.suppress(OSError):       # not written: the part here of the next card is only larger, or has a second run
        R.wjson(os.path.join(R.paths.STATE, SKIPS_FILE), dict(_skip_lists(), **{st.get('project') or R.projects.DEFAULT: files}))
    return files

def _left_out(st):
    """The test files that count neither there nor here yet, once both parts have passed; None = git cannot tell."""
    if 'ci_second' in st or not st.get('ci_public') or not _is_core(st, R._proj(st)) or not _only_rest(st) or st.get('ci_here_list', []) is None:
        return []                            # the last: the part here was the whole suite
    return _not_public(st, True)[0]

def _test_files(wt):
    return [p for p in branch._git(wt, ['ls-tree', '-rz', '--name-only', 'HEAD']).split('\0') if p.endswith('.py') and R.test_select.is_test(p)]

def _not_public(st, second=False, expected=None):
    """_selection for a branch whose public tests run on GitHub: the test files that its public tree leaves out, and the public ones with a test that
    GitHub skipped. Its answer is not there yet: those expected, or what the part here has planned already. No list that counts: all that can skip
    themselves. A file that loads the tests of other files (LOADS_OTHERS) always runs here too. second: what the part here did not run (_ran_here) of these, or without a pass there of all test files.
    Not known, or git cannot tell: None = run all."""
    wt = R._wt_path(st)
    try:
        every = _test_files(wt)
    except branch._GitError:
        return None, {}
    if second and not st.get('ci_public'):
        files = None if (done := _ran_here(st)) is None else [p for p in every if p not in done]
        return files or None, {'selected': files, 'total': len(every), 'reason': 'the other test files have passed here'}
    plan = st.get('ci_here_list') or []
    skipped = st['ci_skipped'] if 'ci_skipped' in st else plan or expected
    if skipped is None and (skipped := _marked(wt, CAN_SKIP)) is None or (loaders := _marked(wt, LOADS_OTHERS)) is None:
        return None, {}
    here = set(skipped).union(loaders, branch.private_paths(wt, 'HEAD', every))
    files = [p for p in every if p in here] or plan          # never an empty list for a part that is waiting: that would be the whole suite
    if second:
        done = _ran_here(st) or []
        files = [p for p in files if p not in done]
    return files, {'selected': files, 'total': len(every), 'reason': 'the public tests run in the public repository'}

_PART_KEYS = ('ci_here', 'ci_here_round', 'ci_here_files', 'ci_here_list', 'ci_here_log', 'ci_rest_log', 'ci_tested')      # the part here
_CI_KEYS = (*_PART_KEYS, 'ci_all', 'ci_second', 'ci_whole', 'ci_name', 'ci_public', 'ci_skipped', 'ci_sha', 'ci_branch', 'ci_remote', 'ci_url', 'etag', 'test_runner', 'ci_pushed', 'runner_at', 'ci_retried', 'ci_state', 'runner_note')
ENV_STATES = ('cancelled', 'timed_out')   # forge/ci maps startup_failure, skipped, stale and the like to these two
CI_STUCK_S = 3600                          # no result an hour after the push: environment problem
PROBE_S = CI_STUCK_S + 600                  # longer than any run is waited for
ENV_WAIT_S = 900                           # wait before all runners are tried again
# Steps of .github/workflows/ci.yml that name no test but still judge the quest's own files.
CHECK_STEPS = ('Compile Python', 'Check Bash syntax', 'Scan tracked files for secrets')
LEFT_FILE, LEFT_GAP_S = 'ci-left.json', 300    # temporary branches that GitHub did not delete yet
ENV_TEXT = 'CI environment problem on every test runner'
SHORT_S = 60                               # auto: a selected list of at most this many seconds is not worth a run on GitHub
ANON_FILE, SWEEP_FILE, ANON_GAP_S = 'ci-anonymous.json', 'ci-sweep.json', 150   # without sign-in GitHub answers 60 requests an hour to one address; one question can take two
WHY_NOT = {'private': 'it changes no public file', 'private path': 'a public file names a changed file that is not public',
           'replaced': 'it changes a file that has other content there', 'classes': 'it makes a file public that was not public',
           'moved': 'it puts content of a file that is not public into a public one', 'unclassified': 'the list of public files is missing or does not fit a file it changes',
           'private_tests': 'its contract says private_tests', 'workflow': 'it changes .github/', 'push': 'the push failed',
           'repair': 'it holds a repair with private_tests that is not released yet', 'secretscan': 'something in it looks like a secret', 'dirty': 'there are changes without a commit',
           'refused': 'the public files have a private word, a path of this machine or a setting of the owner', 'no remote': 'the remote has no address'}
NO_ANSWER = ('push', 'no remote')              # nothing against the card itself: the next place may take it. All other reasons keep it on this host
CI_PAUSE, CI_PAUSE_S = 'ci-paused.json', 86400   # GitHub gives no reason and no date with a refusal: one card asks again a day later

def _pauses():
    d = R.rjson(os.path.join(R.paths.STATE, CI_PAUSE))
    return d if isinstance(d, dict) else {}

def _pause_key(st, name=None):               # each runner has its own: used-up private minutes say nothing about the public repository
    return (st.get('project') or R.projects.DEFAULT) + (f':{PUBLIC_CI}' if (name or st.get('ci_name')) == PUBLIC_CI else '')

def _pause(st, name=None):
    """This project's pause: {'until': epoch, 'probe': [card, epoch] once that card tries GitHub again}; {} = GitHub answered since."""
    d = _pauses().get(_pause_key(st, name))
    return d if isinstance(d, dict) and isinstance(d.get('until'), (int, float)) else {}

def _set_pause(st, pause):
    with contextlib.suppress(OSError):          # not written: the next card finds out by itself
        R.wjson(os.path.join(R.paths.STATE, CI_PAUSE), dict(_pauses(), **{_pause_key(st): pause}))

def ci_paused(st, now, name='ci'):
    """Do this project's cards stay off GitHub, because it did not start a run? Until when (epoch), or True: the day is over and
    another card is trying GitHub now (its claim lapses, in case that card was closed); None = not paused."""
    pause = _pause(st, name)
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
    return bool({'ci', PUBLIC_CI} & set(R.projects.test_runners(R._proj(st))))

def _kept(st):
    """Does the part here count without the one on GitHub? It runs or has passed, and it started on a clean copy of the tree of now."""
    log = st.get('ci_here_log') or st.get('pid') and R._rc(st) in (None, 0) and st['log']
    return bool(log and log == st.get('ci_rest_log') and _tested_tree(st))

def _clear_ci(st, keep=False):
    """keep: only the GitHub side is given up; the part here goes on."""
    for key in _CI_KEYS:
        keep and key in _PART_KEYS or st.pop(key, None)
    if 'tt_done' in st and not keep:         # what runs next is another test, with its own rerun after a time-out (False: tt_pending)
        st['tt_done'] = False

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
    if st.get('ci_name') == PUBLIC_CI or R.projects.ci_tree(R._proj(st)) != 'full':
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

def _record_pass(st, log, tree):
    """The record a full run on this host leaves: the check after the merge reads it (test_loops.passed_tree)."""
    open(log + R.test_loops.ELSEWHERE, 'w').close()            # first: the hourly check here still has to run it (checks.c_tests)
    with open(log + '.tree', 'w', encoding='utf-8') as handle:
        handle.write(f'{tree}\n')
    st['full_tree'] = [st['round'], log]

def _write_ci_log(st, now, out, tree=None):
    now = int(now or time.time())
    log = os.path.join(R.state_dir('logs'), f'{st["id"]}.{st["step"]}.r{st["round"]}.{now}.log')
    if os.path.exists(log):                  # the part here started in this second: keep its log
        log = log[:-4] + '.ci.log'
    if out.get('verdict') == 'failure':
        names = [n for n in out.get('failed_tests') or [] if isinstance(n, str) and n]
        lines, rc = [*(out.get('trace') or []), *(_ci_line(n) for n in names)] if names else [], 1
        if not names:                       # no test to name: the failed step and its last lines tell the builder what to fix
            steps = ', '.join(out.get('failed_steps') or [])
            lines = [f'CI step failed: {steps}; its last lines:', *(out.get('log_tail') or [])] if steps else []
            lines += [*filter(None, [out.get('why')]), 'ERROR: ci (runner)']
        if here := out.get('failed_here'):       # the names once more in one last line: the builder gets the end of this log
            lines = [*out['trace_here'], *map(_ci_line, here), *lines, f'Failed on this machine too: {", ".join(here[:20])}' + (f' (+{len(here) - 20} more)' if here[20:] else '')]
    else:
        lines, rc = ['OK'], 0
    with open(log, 'w', encoding='utf-8') as handle:
        handle.write('\n'.join(lines) + '\n')
    if tree and rc == 0:
        _record_pass(st, log, tree)
    with open(log + '.rc', 'w', encoding='utf-8') as handle:
        handle.write(f'{rc}\n')
    st.update(log=log, pid=None, step_started=now)

def _stop_here(st):
    """End the part here and leave the CPU line -> the output of a run that had already failed, else ''."""
    rc, had, pid = R._rc(st), st.get('pid'), R.run_pid(st)
    if pid:
        R._kill(pid) if rc is None else R._sweep(pid)
    for key in ('cpu_wait', 'tt_wait', 'ci_here', 'ci_here_log'):
        st.pop(key, None)
    st['pid'] = None
    return R._tail(st['log'], R.ALL_LINES) if had and rc else ''

def _leave_line(st):
    """Out of the host's line now: a card that is stopped has no more turn in which the tick would do it."""
    R.cpu_queue._TOUCHED.discard(str(st['id']))
    R.cpu_queue.settle(st['id'])

def _drop_branch(st):
    """The card stops, falls back or has another tree: nothing stays of its CI run, nor of a part here that goes with it."""
    _leave_line(st)
    if here := st.get('ci_here'):
        _stop_here(st)
    _delete_branch(st)
    here and _clear_ci(st)

def _tell(st):
    """The board's line for a card with two parts: which one is running or done."""
    if st.get('ci_here'):
        run, passed = 'running' if st.get('pid') else 'waiting for a test slot', st.get('ci_here_log')
        there = 'running' if st.get('ci_sha') else 'passed' if st.get('ci_public') or 'ci_whole' in st else 'no result'
        st['runner_note'] = (f'{"public repository" if st.get("ci_name") in (None, PUBLIC_CI) else "GitHub"}: {there}; '
                             f'here: {st["ci_here_files"]} test files that are not public or can skip tests there, {"passed" if passed else run}'
                             + (f'; the {"files with other skipped tests" if st.get("ci_public") else "other test files"} here: {run if passed else "after that"}' if 'ci_second' in st else ''))

def _deleted(repo, remote, name):
    """Is this branch gone from the remote? branch.delete says False both for 'not there' and for 'no answer'."""
    if branch.delete(repo, remote, name):
        return True
    with contextlib.suppress(branch._GitError):
        return bool(url := branch._url(repo, remote)) and not branch._lines(repo, ['ls-remote', '--heads', url, f'refs/heads/{name}'])
    return False

def _delete_branch(st):
    """No answer: the branch is noted outside the card, which forgets it now, and _delete_left tries again."""
    name, remote = st.pop('ci_branch', None), st.get('ci_remote')
    if name and remote and not _deleted(R._wt_path(st), remote, name):
        path = os.path.join(R.paths.STATE, LEFT_FILE)
        R.wjson(path, dict(R.rjson(path) or {}, **{f'{remote} {name}': [st['id'], R._repo(st), remote, name, 0]}))

def _delete_left(now):
    """Every tick: the branches that could not be deleted. After one without an answer the others wait for the next tick, and that one LEFT_GAP_S."""
    path = os.path.join(R.paths.STATE, LEFT_FILE)
    left = R.rjson(path) or {}
    for key, (card, repo, remote, name, at) in list(left.items()):
        st = R.load(card) or {}
        if now < at or (st.get('ci_remote'), st.get('ci_branch')) == (remote, name):      # pushed again since: GitHub tests it now
            continue
        gone = _deleted(repo, remote, name) or not branch._url(repo, remote)              # a remote that is no longer set up: nothing to ask
        left.pop(key) if gone else left.update({key: [card, repo, remote, name, now + LEFT_GAP_S]})
        R.wjson(path, left)
        if not gone:
            return

def _no_verdict(st, out):
    """A failure that names no test and no check step says nothing about the quest (12-25: the suite was killed, exit code 137):
    the first one on a tree is an environment problem, also after a cancelled or late run; the second one on the same tree counts."""
    if out.get('failed_tests') or set(out.get('failed_steps') or []) & set(CHECK_STEPS):
        return False
    try:
        tree = branch._git(R._wt_path(st), ['rev-parse', '--verify', f'{st.get("ci_sha")}^{{tree}}']).strip()
    except branch._GitError:
        tree = f'round {st.get("round")}'
    seen, st['ci_no_verdict'] = st.get('ci_no_verdict'), tree
    return seen != tree

def _may_ask(st, now):
    """Without a token: is it this card's turn to ask GitHub? One question per ANON_GAP_S for all cards together, each in turn."""
    path = os.path.join(R.paths.STATE, ANON_FILE)
    rows = {k: v for k, v in (R.rjson(path) or {}).items() if v[1] > now - 4 * ANON_GAP_S}      # {card: [last question, last seen]}
    mine = rows.get(st['id'], [0, 0])[0]
    ok = now - max([v[0] for v in rows.values()], default=0) >= ANON_GAP_S and now - mine >= ANON_GAP_S * len({*rows, st['id']})
    R.wjson(path, dict(rows, **{st['id']: [int(now) if ok else mine, int(now)]}))
    return ok

def _rest_here(st, now):
    """The public tests passed on GitHub: now the test files that GitHub did not (surely) run, on this host. -> False when there are none.
    A part here that already waits, runs or has passed (ci_here) stays as it is."""
    # The tree that was pushed. The branch changed since: its tests run here as if nothing had passed. Pushed by an older version, which
    # did not note the tree: the tree of now, as that version did, so that the part here still runs (_tested_tree does not count it).
    st['ci_public'] = st.get('ci_tested') or R.test_loops.tree(R._wt_path(st))
    rest = _not_public(st)[0] if _is_core(st, R._proj(st)) and _only_rest(st) else None     # None = the test command; another project cannot name its files
    said = 'the test command' if rest is None else f'{len(rest)} test files that are not public or can skip tests there'
    why = '' if rest is None or st.get('ci_skipped') is not None else ' (its log has no whole list of skipped tests)'
    R._note(st, 'ci-public', f'public tests passed in the public repository{why}; here: {said}', now)
    if rest == [] and not st.get('ci_here'):
        return False
    st.pop('ci_sha'), st.pop('full_tree', None)      # set again when the part here has passed (_step_test)
    st.update(test_runner='local', runner_note=f'public repository: passed; here: {said}')
    st.get('ci_here') or st.update(cpu_wait=int(now), pid=None)
    _tell(st)
    return True

def sweep_ci(now=None):
    """Once a day, per project with a public CI remote: delete temporary branches older than a day. No answer: again in an hour.
    Every tick: those that a card could not delete."""
    now, path = int(now or time.time()), os.path.join(R.paths.STATE, SWEEP_FILE)
    due = R.rjson(path) or {}
    for name, pj in R.projects.load().items():
        if (remote := R.projects.for_runner(pj, PUBLIC_CI)['ci_remote']) and now >= due.get(name, 0):
            due[name] = now + (3600 if branch.sweep(pj['repo'], remote, now) is None else 86400)
            R.wjson(path, due)
    _delete_left(now)

def _poll_ci(st, now):
    """Ask once per tick. Only success and failure write a log (a result of this card). Cancelled, timeout, no start, not finished an hour after
    the push, or failed without a test name: 'env'. All else waits (failed polls too). When finished the temporary branch is deleted."""
    pj, public = R.projects.for_runner(R._proj(st), st.get('ci_name')), st.get('ci_name') == PUBLIC_CI
    # the names of failed tests are in the job log
    names = {'parse': R.failed_tests, 'skips': R.test_loops.skips} if R.projects.ci_tree(pj) == 'full' else {}
    if public:
        names = {'parse': R.failed_tests, **({'anonymous': True} if not pj.get('ci_token') else {'skips': R.test_loops.skipped_files} if _is_core(st, pj) else {})}
    try:
        out = None if 'anonymous' in names and not _may_ask(st, now or time.time()) else \
            gh.poll(st, st.get('ci_sha'), pj.get('ci_token'), pj.get('ci_workflow'), st.get('ci_url'), **names)
    except gh.PollError:
        out = None
    out, broken = out if isinstance(out, dict) else {}, False
    if out.get('refused') == 'no_jobs' and _own_workflow(st):       # it changed .github/ and GitHub found no job to run: its own fault
        broken, out = True, {'verdict': 'failure', 'why': 'GitHub found no job to run: the change under .github/ broke the workflow file'}
    elif names and out.get('verdict') == 'failure' and _no_verdict(st, out):
        _probe_done(st, False)
        return 'env'
    if out.get('verdict') in ('success', 'failure'):
        out.update(why='The names of the failed tests are not known: this project has no ci_public_token') if 'anonymous' in names else None
        if out['verdict'] == 'failure' and st.get('ci_here'):
            text = _stop_here(st)                # before the builder starts in this work copy
            out.update(failed_here=R.failed_tests(text), trace_here=gh._trace(text))
        if out['verdict'] == 'success' and public:
            st['ci_skipped'] = _skipped_there(st, out.get('skipped')) if _is_core(st, pj) else None
        if out['verdict'] == 'success' and st.get('ci_here') and not public:      # the whole suite passed there; the part here must pass too
            st.update(ci_whole=_whole_tree(st, pj, out.get('skipped')), test_runner='local')
            st.pop('ci_sha')
        elif not (public and out['verdict'] == 'success' and _rest_here(st, now or time.time())):
            _write_ci_log(st, now, out, None if out['verdict'] != 'success' else _tested_tree(st) if public else _whole_tree(st, pj, out.get('skipped')))
        _delete_branch(st)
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

def _ci_env(st, now, cfg, kept=None):
    """CI had an environment problem: once more on the same runner (with the checks before a push), then the next one. This machine as the next:
    None, and the caller queues for a slot. None left: blocked as 'environment', back to the queue. No round is counted."""
    at, retried, keep = st.get('runner_at', 0), st.get('ci_retried'), _kept(st)      # keep: the part here goes on, or its pass counts
    whole = not keep and (st.get('ci_name') == PUBLIC_CI or 'ci_all' in st)
    _delete_branch(st) if keep else _drop_branch(st)
    _clear_ci(st, keep)
    if whole:
        st['ci_all'] = _attempt(st)
    which = 'wait'
    if retried != at:
        st['ci_retried'] = at
        which = _start_runner(st, now, cfg, at, only=True, kept=kept)
    if which == 'wait':
        which = _start_runner(st, now, cfg, at + 1, kept=kept)
    if which == 'wait' and not st.get('pid'):
        return _no_place(st, now)
    if which == 'wait':                          # first the part here ends, then the card goes back to the queue (_step_test)
        st['test_runner'] = 'local'
        _tell(st)
    R.save(st)
    return R._act(st, 'wait', 'CI is still running') if which == 'ci' else None

def _no_place(st, now):
    _clear_ci(st, keep=bool(st.get('ci_here')))
    return R._block(st, 'environment', {}, now, f'{ENV_TEXT}; trying the list again in {ENV_WAIT_S // 60} minutes')

def _queue_second(st, now):
    """The part here has passed: now the other test files, a run with its own rerun after a time-out or after unstable tests."""
    st.update(cpu_wait=int(now), pid=None)
    st.pop('ci_rest_again', None)
    'tt_done' in st and st.update(tt_done=False)

def _never_public(st, remote=None):
    """Why this card stays out of the public repository, or None: it, or a card it grew out of, says private_tests (as does one missing in the work
    list), or its branch holds the merged work of such a card and no public release does."""
    import nightly
    tasks = {t.get('id'): t for t in (R.rjson(R.BACKLOG or nightly.BACKLOG) or {}).get('tasks') or []}
    def private(card):
        todo = [card]
        for qid in todo:                         # grows while it is read
            if (t := tasks.get(qid)) is None or (t.get('contract') or {}).get('private_tests'):
                return True
            todo += [t[k] for k in ('parent', 'detached_from', 'fix_of', 'replaces', 'followup_of') if t.get(k) and t[k] not in todo]
    if private(st['id']):
        return 'private_tests'
    runs = {q: [r for sub in ((), ('done',), ('parked',)) if (r := R.rjson(R._path(q, sub)))] for q in tasks if private(q)}
    merged = {r['merge_sha'] for rows in runs.values() for r in rows if r.get('merge_sha')}
    with contextlib.suppress(branch._GitError):
        if all(rows or tasks[q].get('status') != 'done' for q, rows in runs.items()):      # done without a record: nobody knows its commit
            return 'repair' if merged and merged & branch.unreleased(R._wt_path(st), remote) else None
    return 'repair'

def _push_ci(st, project, repo, name='ci', now=None):
    """Push to CI: the public tree, or with ci_tree = full the whole branch. Before every full push, ask whether that repository is private."""
    base, project = R._base(st) or 'main', R.projects.for_runner(project, name)
    if R.projects.ci_tree(project) != 'full':
        return branch._no(why) if (why := _never_public(st, project['ci_remote'])) else branch.push(repo, st['id'], remote=project['ci_remote'], base=base, now=now)
    return branch.push_full(repo, st['id'], project['ci_remote'], base, lambda url: gh.is_private(url, project['ci_token']))

def _stays_here(st, project, repo):
    """With ci-public in the list, a card that may not go there does not go to `ci` either, in any order, also while ci-public is paused. -> reason or None"""
    if PUBLIC_CI not in R.projects.test_runners(project) or not R.projects.ci_ready(project, PUBLIC_CI):
        return None
    return _never_public(st, R.projects.for_runner(project, PUBLIC_CI)['ci_remote']) or branch.check(repo, R._base(st) or 'main')[0] or None

@contextlib.contextmanager
def _keeping():
    """A list for the slot that the choice of the place has taken (_slot_free): the run of this tick gets it, and this process lets it go."""
    kept = []
    try:
        yield kept
    finally:
        for slot in kept:
            os.close(slot)

def _with_slot(st, cfg, now, go, kept):
    """go(slot) with the slot that this tick already has; without one, ask for it as every step does."""
    if not kept:
        return R._with_cpu(st, cfg, now, go)
    st.pop('cpu_wait', None)
    return go(kept[0])

def _slot_free(st, now, cfg, kept=None):
    """This card gets the host's test slot now: free, and nobody ahead of it. If not, it leaves the line again, so that a card on GitHub
    holds up nobody. The slot stays in kept for the run of this tick: given back and taken again, somebody else could get it in between.
    While the part here runs this is only a question, asked without taking a slot or a place in the line."""
    if st.get('ci_here') and st.get('pid'):
        q, used = R.cpu_queue, R.cpu_used(n := R.cpu_limit(cfg))
        mine = {'key': str(st['id']), 'rank': q.RANKS['refresh' if st.get('refreshed') == st['round'] else 'test'], 'priority': q.priority(str(st['id']), R.BACKLOG), 'since': now}
        first = lambda c: q._order(c, now, q.starve_min(cfg) * 60)  # noqa: E731
        return isinstance(used, int) and used < n and all(first(mine) < first(c) for c in q.live_claims(now=now, cfg=cfg))
    slot, _ = R.cpu_queue.step_take(st, 'test', R.cpu_limit(cfg), now, lambda n: R.cpu_take(n, False, f'card {st["id"]} test'), R.BACKLOG)
    if slot is not None:
        os.close(slot) if kept is None else kept.append(slot)
    _leave_line(st)
    return slot is not None

def _short(st, now):
    """The branch needs only selected tests and they take at most SHORT_S by the recorded times. Not known = not short."""
    if st.get('ci_here') or not _is_core(st, R._proj(st)):      # after a kept part all the other files run
        return False
    files, r = _selection(dict(st), now)        # a copy: outer() notes the coming run in the state, and this is only a question
    took = files is not None and R.test_duration.list_seconds(files, r.get('total'), now=now)
    return bool(took) and took <= SHORT_S

def _on_host(st, at, until, wait=None, why=None):
    """wait = now: the card still has to queue for the slot; None: the caller holds it."""
    st.update(test_runner='local', runner_at=at)
    if st.get('ci_here'):                        # a kept part: only the other test files, once it has passed
        st['ci_second'] = ''
        st.get('pid') or _queue_second(st, wait)
    elif wait is not None:
        st.setdefault('cpu_wait', int(wait))
    st.pop('runner_note', None)
    if note := '; '.join(dict.fromkeys(filter(None, [why, until and _pause_text(until)]))):      # the board's line for this card (quest_board._card)
        st['runner_note'] = note
    _tell(st)
    return 'local'

def _start_runner(st, now, cfg, start=0, only=False, kept=None):
    """In the order of the project (from number start; only = just that one). CI cannot push: the next one; none left: wait without slot, park or
    round. auto = the host when its slot is free or the list is short, else the next place; when no place is left, the host's line. While
    GitHub is paused its place is skipped, unless the list has no host in it, or this is the one retry in the public repository."""
    began = _clock()
    project, repo = R._proj(st), R._wt_path(st)
    runners = R.projects.test_runners(project)
    paused = {n: ci_paused(st, now, n) if {'local', 'auto'} & set(runners) else None for n in ('ci', PUBLIC_CI)}
    if only:
        paused[PUBLIC_CI] = None
    until, why = next(filter(None, (paused.get(n) for n in runners)), None), None       # why = why not in the public repository
    github = [n for n in runners if n in paused and not paused[n] and R.projects.ci_ready(project, n)]
    for i, name in enumerate(runners[start:start + 1] if only else runners[start:], start):
        if name == 'local' or name == 'auto' and (not github or _slot_free(st, now, cfg, kept) or _short(st, now)):
            return _on_host(st, i, until, now, why)
        if name not in github:
            why = _pause_text(paused[name]) if name == PUBLIC_CI and paused[name] else why
            continue
        if name == PUBLIC_CI and (build := _page_build(project, st.get('files') or [])) and st.get('ci_built') != R.test_loops.tree(repo):
            st.pop('cpu_wait', None)             # the pushed tree must hold the built page: build and commit it here, then choose again
            R.launch(st, ['true'], cwd=repo, now=now + _clock() - began, build=build)
            st.update(ci_building=st['log'], runner_note='building the page here before the tests')
            return 'ci'
        tree, line = R.test_loops.tree(repo), st.get('cpu_wait')      # read before the push: a commit during the push makes it another tree, which never counts
        held = _stays_here(st, project, repo) if name == 'ci' else None
        out = branch._no(held) if held else _push_ci(st, project, repo, name, now)
        reason = (out or {}).get('reason')
        if (public := name == PUBLIC_CI or held) and not (out or {}).get('pushed'):
            why = f'not in the public repository: {WHY_NOT.get(reason, "it could not be checked")}'
        if reason == 'workflow' or public and reason and reason not in NO_ANSWER:      # this host, also when the list has no local
            return _on_host(st, i, None, now, why)
        if not isinstance(out, dict) or not out.get('pushed') or not out.get('sha'):
            continue
        st.update(test_runner='ci', ci_name=name, runner_at=i, ci_pushed=int(now), ci_tested=tree, ci_sha=out['sha'], ci_branch=out.get('branch'), ci_remote=out.get('remote'),
                  ci_url=branch._url(repo, out.get('remote')))
        kept = st.get('ci_here')             # it is not started again
        for key in ('cpu_wait', 'runner_note', 'ci_skipped', *(() if kept else ('pid', 'ci_here_list'))):
            st.pop(key, None)
        if note := 'public repository; then the tests that are not public, here' if name == PUBLIC_CI else why:
            st['runner_note'] = note
        if not kept and name == PUBLIC_CI and tree and _is_core(st, project) and (rest := _not_public(st, expected=_expected(st))[0]):      # the part here, from the next tick on
            st.pop('full_tree', None)            # set again when both parts have passed (_step_test)
            st.update(ci_here=tree, ci_here_round=st['round'], ci_here_list=rest, ci_here_files=len(rest), cpu_wait=int(now if line is None else line))
        _tell(st)
        if pause := _pause(st):              # the first card after the day: the others wait for its answer here
            _set_pause(st, dict(pause, probe=[st['id'], int(now)]))
        return 'ci'
    if 'auto' in runners and not only:
        return _on_host(st, runners.index('auto'), until, now, why)
    st.pop('cpu_wait', None)
    return 'wait'

def _page_build(pj, files):
    if pj.get('build') and any(f.startswith('hub-web/') and f.endswith('.src.html') for f in files):
        return {'cmd': pj['build'], 'folder': 'hub-web', 'message': 'build hub-web'}

def _undecided(st):
    """Is the place of the next run still to be chosen? Forgets the runs on GitHub that no longer count."""
    if _moved(st) or 'ci_second' in st and not _tested_tree(st):      # also edits without a commit: a kept part no longer fits
        _drop_branch(st)
    if st.get('test_runner') == 'local' or not _offers_ci(st) or tt_pending(st) or st.get('ci_here'):
        return False
    _clear_ci(st)
    return True

def after_scope(st, files, now, cfg, go):
    """The tick in which the scope check passes: choose the place and push now, before anybody holds the slot. If something is to run on this
    host, go(slot, time of the start) in this tick, or the card joins the line. 'advance', not 'wait', if nothing does: the scope step has passed."""
    began, now = _clock(), now or time.time()
    with _keeping() as kept:
        if _undecided(st):
            R.save(st)                           # stopped during the push: the test step goes on, and pushes again
            which = _start_runner(st, now, cfg, kept=kept)
            R.save(st)                           # stopped before the start here: the part here waits, and nothing is pushed twice
            if st.get('cpu_wait') is None:
                said = 'waiting for a test runner' if which == 'wait' else 'building the page before the tests' if st.get('pid') else 'tests run on GitHub'
                return R._act(st, 'advance', f'{len(files)} file(s) in scope; {said}')
        return _with_slot(st, cfg, now, lambda slot: go(slot, now + _clock() - began), kept)

def _launch_tests(st, files, now, slot=None):
    """Run the tests in the work copy (first build and commit if hub-web sources changed); returns whether it built.
    If the project has ci and this run is not set to local (or a rerun after a host timeout), nothing is pushed or started here:
    the caller gives its slot back, and in the next tick the test step pushes; CI takes no slot of the host. (After the scope check
    after_scope has already done that.) The caller holds the slot and `auto` comes first: that is a free host, so the tests start here."""
    if _undecided(st):
        if slot is None or R.projects.test_runners(R._proj(st))[0] != 'auto':
            return False
        _on_host(st, 0, ci_paused(st, now or time.time()))
    if not (st.get('ci_here') and st.get('ci_sha')):
        st['test_runner'] = 'local'
    pj, now = R._proj(st), now or time.time()
    build = None if _only_rest(st) else _page_build(pj, files)
    R.launch(st, ['bash', '-c', R._harness_cmd(st, _branch_test_cmd(st, pj, now))], cwd=R._wt_path(st), now=now, slot=slot, build=build)
    if slot is not None and _tested_tree(st):    # without a slot tests/run.sh may leave files out
        st['ci_rest_log'] = st['log']
    if 'ci_second' in st and st.get('ci_here_log'):
        st['ci_second'] = st['log']
    _tell(st)
    return bool(build)

def _moved(st):
    """Has the work copy another tree than the one whose two parts are tested, or is it a new round? Then neither result counts."""
    return bool(st.get('ci_here') and (st.get('ci_here_round', st['round']) != st['round'] or (tree := R.test_loops.tree(R._wt_path(st))) and tree != st['ci_here']))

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
    return (st or {}).get('step') == 'test' and (st.get('tt_wait') is not None or st.get('tt_done') is not False and not st.get('pid') and st.get('cpu_wait') is not None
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
    err = [l.strip() for l in (text or '').splitlines() if re.search(r'error|fail|assert', l, re.I) and not l.startswith('[sandbox]')]
    return out + ': ' + (err[-1][:200] if err else 'no FAIL/ERROR lines in the output')

def _step_test(st, task, cfg, quota_ok, now):
    with _keeping() as kept:
        return _test_step(st, task, cfg, quota_ok, now, kept, _clock())

def _test_step(st, task, cfg, quota_ok, now, kept, began):
    if st.get('refresh_tests'):                 # failed tests run again on main, or wait for a slot
        return R._refresh_check(st, cfg, now, task)
    if (st.get('blocked_by') or {}).get('code') == 'environment':   # handled here: elsewhere an unknown code counts as cleared
        n = now or time.time()
        if n - (st['blocked_by'].get('since') or 0) < ENV_WAIT_S or R.ROOM is not None and not R.ROOM(st):
            return R._act(st, 'wait', f'{ENV_TEXT}; waiting {ENV_WAIT_S // 60} minutes before trying the list again')
        from rules import blocked
        blocked.clear(st, n)
        st.pop('resume_step', None)
        _clear_ci(st, _kept(st))                 # start again with the first runner; a part that passed here still counts
    if st.get('blocked_by'):                    # main was broken: test again, or go on to the review
        if w := R._resume_or_wait_quota(st, quota_ok, now, task if st.get('resume_step') == 'review' else None, cfg):
            return w
        if st['step'] != 'test':
            R.save(st)
            return R._act(st, 'advance', f'{st["step"]} next (block cleared)')
    if _moved(st):
        _drop_branch(st)                         # choose a runner again, for the tree of now
    got, here, seen = None, st.get('ci_here'), st.get('ci_no_verdict')      # here: this host has a part of its own, which queues and runs while GitHub is asked
    if st.get('cpu_wait') is not None and st.get('ci_sha') and not here and not tt_pending(st):
        _clear_ci(st)                            # forget the old commit, or the poll would ask for it again
    if st.get('ci_sha') and (here or not st.get('pid') and st.get('test_runner') == 'ci'):
        here or st.pop('cpu_wait', None)         # CI alone does not queue for a test slot here
        if (got := _poll_ci(st, now)) is None and not here:
            R.save(st)
            return R._act(st, 'wait', 'CI is still running')
        if got == 'env' and here and st.get('pid') and R.poll(st, R._test_poll_s(st), now) not in (None, 0):      # the part here has failed, or is
            got, st['ci_no_verdict'] = None, seen      # gone without a code: that comes first, without a fallback; if it runs once more, GitHub is asked again
            st.pop('etag', None)
        if got == 'env' and (a := _ci_env(st, now or time.time(), cfg, kept)):
            return a
        here and got == 'success' and R.save(st)
    elif _should_choose(st):
        which = _start_runner(st, now or time.time(), cfg, kept=kept)
        if which == 'wait':
            R.save(st)
            return R._act(st, 'wait', 'waiting for a test runner')
        if which == 'ci':
            R.save(st)                           # only push now; the next tick asks for this commit
            return R._act(st, 'wait', 'CI is still running')
    if st.get('tt_wait') is not None:          # busy machine: wait for less pressure or 10 minutes, then run it once more
        st.setdefault('cpu_wait', st['tt_wait'])   # place in the queue
        if not ((p := R._psi_cpu()) is not None and p < cfg.get('psi_cpu_max', 20) or (now or time.time()) - st['tt_wait'] >= TT_WAIT_S):
            R.save(st)
            return R._act(st, 'wait', f'{TT_TEXT}; waiting for CPU pressure to drop before one re-run', cause='test_timeout')
        st.pop('tt_wait')                        # try for a slot in this tick; until then tt_pending keeps the reason
    if st.get('cpu_wait') is not None:          # scope passed, waiting for a test slot
        def go(slot, tt=tt_pending(st)):
            R._launch_tests(st, st.get('files') or [], now and now + _clock() - began, slot)      # a push may have failed first, slowly
            R.save(st)
            return R._act(st, 'advance', f'{TT_TEXT}; host calmer, re-running the tests once' if tt else f'got a CPU slot; tests launched{R.limit_text(st, ", ")}')
        _tell(st)
        a = _with_slot(st, cfg, now, go, kept)     # a wait for a slot must not replace the reason test_timeout
        return R._act(st, 'wait', f'{TT_TEXT}; host calmer, waiting for a CPU slot for the one re-run', cause='test_timeout') if a['action'] == 'wait' and tt_pending(st) else a
    if done := not st.get('pid') and st.get('ci_here_log'):
        st['log'] = done                         # a blocked card has lost it
    rc = 0 if done else R.poll(st, R._test_poll_s(st), now)
    both = st.get('ci_public') or 'ci_whole' in st or st.get('ci_second') and st['ci_second'] == st['log']      # else the part here is not all
    if st.get('ci_here') and not both and (rc == 0 or rc is None and st.get('ci_sha')):
        if rc == 0:
            st.update(ci_here_log=st['log'], pid=None)
            if not st.get('ci_sha') and 'ci_second' not in st:
                return _no_place(st, now or time.time())
            st.get('ci_sha') or _queue_second(st, now or time.time())
        _tell(st)                                # GitHub has not answered: the step waits for it, also when the part here has passed
        R.save(st)
        return R._act(st, 'wait', st['runner_note'])
    if rc is None:
        return None
    if st.pop('ci_building', None) == st['log'] and rc == 0:     # only the page was built: no test has run yet
        st.update(pid=None, ci_built=R.test_loops.tree(R._wt_path(st)))
        R.save(st)
        return R._act(st, 'wait', 'page built; waiting for a test runner')
    with contextlib.suppress(Exception):      # a hint for builders; a failure here does not matter
        R.test_loops.save_often(R.state_dir('logs'), st['log'], R.failed_tests, now or time.time())
    refreshed = st.get('refreshed') == st['round']
    text = R._tail(st['log'], R.ALL_LINES) if rc != 0 else ''
    if rc == 128 and (why := _commit_refused(st, text)):     # the tests never ran; every round would be refused again
        return R.park(st, why, now, cause='guard')
    stops = R._blocking(st, text)
    public, there = st.get('ci_public') or st.get('ci_here'), got == 'failure' and (here or st.get('ci_name') == PUBLIC_CI)      # there: this log is GitHub's
    if (public or there) and stops == [] and isinstance(rc, int):     # both parts must pass: the quarantine list excuses nothing
        if not there and st.get('ci_rest_again') != public:
            st.update(ci_rest_again=public, cpu_wait=int(now or time.time()), pid=None)
            _tell(st)
            R.save(st)
            return R._act(st, 'wait', 'only quarantined tests failed; running this part of the tests once more')
        stops = R.failed_tests(text)
    if rc == 0 and _torn(st):                # no pass: choose again; while the edits stay, that is all tests on this host
        _drop_branch(st), _clear_ci(st), st.pop('cpu_wait', None)
        st.update(pid=None, ci_all=_attempt(st))
        R._note(st, 'ci-public', text := 'the work copy changed during the tests; they start again', now)
        R.save(st)
        return R._act(st, 'wait', text)
    if rc == 0 and (left := _left_out(st)) != []:
        st.update(ci_here_log=st['log'], ci_second='')
        _queue_second(st, now or time.time())
        _tell(st)
        R._note(st, 'ci-public', text := f'{len(left or []) or "all"} more test files run here, because the public repository skipped tests in them', now)
        R.save(st)
        return R._act(st, 'wait', text)
    if rc == 0 and st.get('ci_rest_log') == st['log'] and (tree := st['ci_whole'] if 'ci_whole' in st else _tested_tree(st)):     # both parts passed on this tree
        _record_pass(st, st['log'], tree)
    lost = suite_timed_out(rc, text) or here and refreshed and (not isinstance(rc, int) or R._refresh_timed_out(rc, text))      # runs once more
    if (public or there) and not lost:
        _delete_branch(st), _clear_ci(st)        # the step is decided: GitHub is not asked again, and the next run is pushed again
    elif not lost and 'auto' in R.projects.test_runners(R._proj(st)):
        st.pop('test_runner', None)          # the next run of this card asks again where there is room; a rerun after a timeout stays here
    if refreshed and rc != 0:                 # failures after merging main have their own way: _refresh_failed
        tids, timed_out = stops, R._refresh_timed_out(rc, text)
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
    elif rc != 0 and (not isinstance(rc, int) or stops != []):   # no exit code (died, timeout) is never a pass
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
