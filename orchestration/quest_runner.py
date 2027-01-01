#!/usr/bin/env python3
"""The quest runner takes a card from its start to its deploy: build, scope, test, review, merge, verify (tests on main; a failure is undone),
post (if the contract has post_merge or live_checks), deploy, done. A card that cannot go on is parked. A tick moves a card one step and never
blocks: long work runs on its own and leaves a log and <log>.rc for a later tick. State: quest-runs/<id>.json; the work list only at the end."""
import collections, contextlib, datetime, fcntl, fnmatch, hashlib, importlib.util, json, os, re, shlex, signal, subprocess, sys, time

import cpu_queue, deploy_guard, environments, forge, language, observability, paths, pipelines, projects, review_cooldown, review_findings, sleep_gap, test_duration, test_loops, test_sandbox, test_select, wt_git
from jsonio import rjson, wjson
import owner_wait
from owner_wait import answer_confirm, confirm_file
from quest_requests import STAGES_MAX, capped_stages, finish_task, stages_before
from rules import outside
from steps.procs import _alive, _procs, _session_tree, _sweep, born, run_pid  # find and stop processes
from steps.report_check import check_report  # noqa: F401  check of reports (docs/report-format.md)

HERE = os.path.dirname(os.path.realpath(__file__))
HERE in sys.path or sys.path.insert(0, HERE)            # for modules of this folder that functions import later (nightly, heal, ...)
_CORE = projects.get(projects.DEFAULT)
MAIN = _CORE['repo']                            # repository of the project core; for that of a card see _repo
DISPATCH = f'{MAIN}/skills/dispatch/dispatch'
BACKLOG = None                                  # None = nightly.BACKLOG; tests set a temporary file
TEST_S, REVIEW_S, DEPLOY_S, GRACE_S, POST_S = 15 * 60, 15 * 60, 20 * 60, 60, 15 * 60
BUILD_OUTPUTS = set(_CORE['build_outputs'])    # built from *.src.html by hub-web/build.py
WT_RE = re.compile(r'worktree[::]\s*(wt-[0-9a-f]{8})(?:[((]路徑 ([^,,))]+))?')
VERDICT_RE = re.compile(r'VERDICT:\s*(ACCEPT|REJECT)(?:_WITH_FOLLOWUPS)?\b')   # yes or no; for all three verdicts see review_findings
Popen, run = subprocess.Popen, subprocess.run   # tests replace these two
# The prompts are in language.PROMPTS and are built in the work language. These two names are for the tests that read the rules
REVIEW_RULES, REREVIEW_END = language.review_bundle('zh-TW')[0], language.review_bundle('en')[1]

def state_dir(*sub):
    d = os.path.join(paths.STATE, 'quest-runs', *sub)
    os.makedirs(d, exist_ok=True)
    return d

def _path(qid, sub=()):
    return os.path.join(state_dir(*sub), f'{qid}.json')

def load(qid):
    try:
        with open(_path(qid)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None

def save(st):
    p = _path(st['id'])
    with open(p + '.tmp', 'w') as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(p + '.tmp', p)

def active():                                   # ids of the running cards
    return sorted(n[:-5] for n in os.listdir(state_dir()) if n.endswith('.json'))

def _note(st, event, detail='', now=None, agent=None, cause=None):
    row = {'ts': int(now or time.time()), 'step': st['step'], 'round': st['round'], 'event': event, 'detail': detail[:2000]}
    if event in CAUSED_EVENTS:
        row['cause'], summary = failure_cause(detail, cause)
        if event == 'retry':
            row['detail'] = summary
    elif cause:
        row['cause'] = cause
    if agent:
        row['agent'] = agent                    # who did it: stuck() counts how often two tools take turns
    st['history'].append(row)

ALL_LINES = 10 ** 9                             # _tail(path, ALL_LINES): the whole file

def _tail(path, n=40):
    try:
        with open(path, errors='replace') as f:
            return ''.join(f.readlines()[-n:])
    except (OSError, TypeError):
        return ''

def _act(st, action, reason, cause_text=None, cause=None):
    a = {'id': st['id'], 'action': action, 'step': st['step'], 'reason': reason[:500]}
    if action in CAUSED_ACTIONS:
        a['cause'], a['summary'] = failure_cause(cause_text or reason, cause)
    elif cause:
        a['cause'] = cause
    return a

# ---------- Why something failed: retry, park and wait each log one fixed class and one line of text; rescue uses the same patterns ----------
BUILD_TIMEOUT_TEXT = 'build hit the dispatch time limit'      # fixed first words when a build hits the time limit of dispatch
CAUSES = ('quota', 'reviewer_failure', 'review_reject', 'test_timeout', 'build_timeout', 'test_fail', 'guard', 'merge_conflict', 'timeout', 'crash', 'flapping', 'other')
CAUSED_ACTIONS = ('retry', 'park', 'wait')
CAUSED_EVENTS = ('retry', 'park', 'wait-quota', 'plan-fail', 'test-timeout')   # test-timeout: the board reads the reason from the history
_CAUSE_PATTERNS = (    # the first match in a line wins; the patterns of rescue.py are added
    ('build_timeout', (BUILD_TIMEOUT_TEXT,)),     # before quota: the log of a timed-out build may end with quota words
    ('quota', ('waiting for quota', 'no quota to dispatch', 'quota exhausted', 'quota reached', 'quota exceeded',
               'quota_exhausted', 'waited 26 h for quota', 'quota until', 'resource_exhausted', 'rate limit',
               'rate_limit_reached', 'usage limit', 'usage_limit_reached', 'out of quota', 'out of credits',
               'insufficient credits', "you've hit your", '額度')),       # the Chinese word is in the texts of dispatch
    ('reviewer_failure', ('reviewer failed', 'review gave no verdict', 'review output had no verdict')),
    ('review_reject', ('verdict: reject', 'review still failing', 'second review', 'review rejected', 'review reject',
                       'still reject')),
    ('test_timeout', ('tests timed out (host busy)', 'suite hit the time cap')),
    ('test_fail', ('test still failing', 'tests failed', 'tests on main after merge', 'checks on main', 'test fail',
                   'tests timed out', 'assertionerror')),
    ('guard', ('scope check', 'locked area', 'forbidden', 'relaxed-zone', 'allowed_paths', 'max_diff', 'guard',
               'paused by the owner', 'paused by arthur', 'paused on board', 'outside scope', 'tests removed without contract', '寫死數增加',
               '刪頁面', 'hardcode')),
    ('merge_conflict', ('merge failed', 'conflict', 'merge undone', 'rolled back', 'rollback')),
    ('timeout', ('timed out', 'timeout', 'lock busy', 'locktimeout', 'temporarily unavailable', 'connection reset')),
    ('crash', ('traceback', 'exited', 'exception', 'no worktree', 'error', 'killed', 'segmentation')),
)
_HEADLINE_FIRST = ('build_timeout', 'reviewer_failure', 'test_timeout', 'test_fail', 'review_reject', 'guard', 'merge_conflict', 'quota', 'timeout')

RESCUE_MOD = 'rescue'           # imported by name: the exported engine has no rescue module

def _cause_patterns():
    """The patterns, with those of rescue.py when it can be loaded."""
    pats = {k: list(v) for k, v in _CAUSE_PATTERNS}
    with contextlib.suppress(Exception):
        r = sys.modules.get(RESCUE_MOD) or __import__(RESCUE_MOD)
        extra = {'quota': r.QUOTA, 'test_fail': r.TESTS, 'timeout': r.TRANSIENT,
                 'guard': dict(r.NEVER).get('locked', ()) + dict(r.NEVER).get('scope', ()) + dict(r.NEVER).get('paused', ()),
                 'review_reject': dict(r.NEVER).get('review', ()), 'merge_conflict': dict(r.NEVER).get('rollback', ())}
        for k, v in extra.items():
            pats[k] += [p.lower() for p in v if p.lower() not in pats[k]]
    return [(k, pats[k]) for k in CAUSES if k in pats]

def failure_cause(text, kind=None):
    """Text of a failure -> (class, one line). The class is one of CAUSES; a class the caller knows (kind) is used as it is. The first line counts
    first, because the runner writes it ('tests failed ...', 'review REJECT ...', 'scope check ...'). Only when it says nothing (build exited
    1) is the rest searched: words like REJECT or quota in the test output must not win. The line has no diffstat and at most 160 characters."""
    text = re.sub(r'^parked at round \d+:\s*', '', str(text or '')).strip()
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not DIFFSTAT_RE.match(ln)]
    pats = _cause_patterns()
    head = lines[0].lower() if lines else ''
    hit = kind if kind in CAUSES else next((k for k, ps in pats if k in _HEADLINE_FIRST and any(p in head for p in ps)), None)
    line = lines[0] if lines else 'no failure text'
    if not hit:
        low = text.lower()
        for k, ps in pats:
            p = next((p for p in ps if p in low), None)
            if p:
                hit, line = k, next((ln for ln in lines if p in ln.lower()), line)
                break
    if hit == 'test_fail' and line == (lines[0] if lines else line):   # with the name of the first failed test
        first = next((ln for ln in lines[1:] if re.match(r'(FAIL|ERROR):|AssertionError', ln)), None)
        line = f'{line} — {first}' if first else line
    return hit or 'other', line[:160]

DIFFSTAT_RE = re.compile(r'^\s*(\S+\s+\|\s+\d+\s*[+-]*|\d+ files? changed\b.*)\s*$')

# ---------- Start a process, collect its result ----------
def tool_path(base=None):
    """A fixed PATH: Node of this install (if it is there) and ~/.local/bin first, then the old PATH."""
    home = paths.OWNER_HOME
    dirs = [d for d in (os.path.join(home, '.local/node/bin'),) if os.path.isdir(d)] + [os.path.join(home, '.local/bin')]
    return ':'.join(dirs + ([base] if base else [os.environ.get('PATH', '')]))

def cpu_limit(cfg, cores=None):
    """Number of test slots on this machine: cpu_slots in scheduler.json; "auto" (default) = cores - 1, at least 1 (test_select.py)."""
    return test_select.limit(cfg or {}, cores)

def cpu_take(limit, queued=True, purpose=None):
    """Take a free test slot -> fd; None when all are taken or (queued) others come first. The tests inherit the fd: their end frees the slot."""
    return test_select.take(limit) if queued else test_select.take_free(limit, purpose)

def cpu_used(limit):
    """Number of test slots in use now (tries each lock and lets it go)."""
    return test_select.used(limit)

def _with_cpu(st, cfg, now, fn, mode=None):
    """Run fn(slot) with a test slot. None free: note cpu_wait, return a wait, and try again next tick.
    Only a step (or mode, as the cmd of final) that declares 'test' in its pipeline may take one; anything else is a bug and raises."""
    name = f'{st.get("step")}-{mode}' if mode else st.get('step')
    if name not in pipelines.steps_using('test', st.get('kind') or 'change'):
        raise ValueError(f'step {name!r} does not declare the test (CPU) slot in its pipeline resources')
    limit = cpu_limit(cfg)
    st.setdefault('cpu_wait', int(now or time.time()))       # ranked line: step rank, P0, then first come (cpu_queue.py)
    slot, (place, why) = cpu_queue.step_take(st, name, limit, now, lambda n: cpu_take(n, False, f'card {st["id"]} {name}'), BACKLOG)
    if slot is None:
        save(st)
        return _act(st, 'wait', f'waiting for a CPU slot ({limit}/{limit} in use{place}){test_select.held_by_note(limit)}{why}')   # names a non-card holder (clock-shift, checks)
    try:
        st.pop('cpu_wait', None)
        return fn(slot)
    finally:
        os.close(slot)

def launch(st, cmd, stdin_text=None, cwd=None, now=None, slot=None, full=False, build=None, read=()):
    """Start cmd in its own process, do not wait. Output goes to a log, the exit code to log.rc. slot = fd of a test slot, inherited by cmd.
    A step that runs tests runs in the sandbox (test_sandbox.runs_tests); the shell around it writes log and exit code.
    build = {cmd, folder, message}: built and committed before cmd. read = files of the runner that cmd may read."""
    now = now or time.time()
    log = os.path.join(state_dir('logs'), f'{st["id"]}.{st["step"]}.r{st["round"]}.{int(now)}.log')
    os.path.exists(log + '.rc') and os.remove(log + '.rc')     # a restart in the same second must not read the old exit code
    inp = '/dev/null' if stdin_text is None else log[:-4] + '.in'
    if stdin_text is not None:
        with open(inp, 'w') as f:
            f.write(stdin_text)
    rc = shlex.quote(log + '.rc')                # written, then renamed: an .rc file is always complete
    env = test_sandbox.quiet_env(dict(os.environ, PATH=tool_path()), _proj(st))
    test_loops.tree_env(st, env, log, full)
    env.pop('TRACEPARENT', None)
    if slot is not None:                        # tests/run.sh sees this and takes no second slot
        env[test_select.ENV] = 'held'
    (st.get('step') in ('test', 'verify') or st.get('step') == 'deploy' and st.get('deploy_phase') == 'tests') and env.update(AVALON_TEST_TIMEOUT_S=test_duration.runner_limit(st, _proj(st), projects.DEFAULT))
    if tp := observability.traceparent(st):     # dispatch and tests belong to the trace of this card
        env['TRACEPARENT'] = tp
    line = (test_sandbox.launch_line(st, cmd, cwd or MAIN, _repo(st), _proj(st), env, harness=state_dir('harness'), build=build, log=log, read=read)
            if test_sandbox.runs_tests(st) else test_loops.run_line(cmd, env, cwd or MAIN, _repo(st), build))
    sh = f'{line} <{shlex.quote(inp)} >{shlex.quote(log)} 2>&1; echo $? >{rc}.tmp; mv -f {rc}.tmp {rc}'
    p = Popen(['bash', '-c', sleep_gap.awake(sh, slot)], cwd=cwd or MAIN, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **({'pass_fds': (slot,)} if slot is not None else {}))
    st.update(pid=p.pid, pid_born=born(p.pid), log=log, step_started=int(now))

def _kill_tree(pid):
    """Kill a process and the groups of its descendants: dispatch runs the vendor's program in a session of its own, which would go on."""
    _kill(pid)

def _kill(pid):
    """Freeze the groups of a run, then kill them together: a child with its own group (GNU timeout) could fork while its parent dies."""
    if not isinstance(pid, int) or pid <= 1 or pid in (os.getpgrp(), os.getsid(0)):
        return
    groups = _freeze(pid)
    left = _session_tree(pid)                   # first note the tree: when the group dies, init adopts the rest
    for group in groups:
        with contextlib.suppress(OSError):
            os.killpg(group, signal.SIGKILL)
    for kill in (os.killpg, os.kill):
        with contextlib.suppress(OSError):
            kill(pid, signal.SIGKILL)
            break
    _sweep(pid, left)

STOP_S = 20

def _group_alive(pgid):
    """Any non-zombie process still in this process group?"""
    with contextlib.suppress(OSError):          # reap it if it is our own child (ChildProcessError is an OSError)
        os.waitpid(pgid, os.WNOHANG)
    return any(f[0] != 'Z' and int(f[2]) == pgid for _, f in _procs())

def _group_pids(pgid):
    return [k for k, f in _procs() if int(f[2]) == pgid]

def _detached_groups(pid, known=()):
    """Process groups of the descendants of a run, apart from its own (GNU timeout calls setpgid, dispatch opens a session). Never the caller's
    group. known = groups found before: descendants of their members count too. If the run has its own session, all groups in it count: once
    the outer process has ended, the parent links are gone, but setpgid does not change the session."""
    ppid, pg, sid = {}, {}, {}
    for k, f in _procs():
        ppid.setdefault(int(f[1]), []).append(k)
        pg[k], sid[k] = int(f[2]), int(f[3])
    own_sid = os.getsid(0)
    roots = {pid} | set(known)
    same = [p for p in pg if sid[p] == pid != own_sid]
    kids, todo = list(same), [p for p, g in pg.items() if g in roots] + same or [pid]
    while todo:
        kids += (more := [c for p in todo for c in ppid.get(p, []) if c not in kids])
        todo = more
    skip = {pid, os.getpgid(0)}
    return sorted({pg[k] for k in kids if k in pg and pg[k] not in skip} | (set(known) - skip))

FREEZE_S = 5

def _freeze(pid, limit_s=FREEZE_S):
    """SIGSTOP to the group of the run and to all detached groups below it; then look again for those that forked in between."""
    with contextlib.suppress(ProcessLookupError):   # the outer process may be gone; freeze the rest anyway
        os.killpg(pid, signal.SIGSTOP)
    groups, quiet = [], 0
    end = time.monotonic() + limit_s
    while quiet < 2 and time.monotonic() < end:
        new = [g for g in _detached_groups(pid, groups) if g not in groups]
        for g in new:
            with contextlib.suppress(OSError):
                os.killpg(g, signal.SIGSTOP)
        groups += new
        tracked = {pid, *groups}
        stopping = any(int(f[2]) in tracked and f[0] not in ('T', 't', 'Z', 'X') for _, f in _procs())
        quiet = 0 if new or stopping else quiet + 1
        if stopping:
            time.sleep(0.01)
    return groups

def _drop_markers(pgid, pids):
    """dispatch-active markers of the stopped group: a killed dispatch may not get to remove its own. A marker counts
    when its pid was seen in the group or it records this pgid (the dispatch may have exited before the scan, and the
    QUEST holds the wrapper's pid, not the dispatch's). Only markers whose process is gone or reused are removed."""
    d = os.path.join(paths.STATE, 'dispatch-active')
    sys.path.insert(0, os.path.join(HERE, '..', 'skills', 'dispatch'))
    import activity
    try:
        names = os.listdir(d)
    except OSError:
        return
    for name in names:
        p = name[:-5]
        if not (name.endswith('.json') and p.isdigit()):
            continue
        try:
            with open(os.path.join(d, name)) as f:
                mine = int(p) in pids or json.load(f).get('pgid') == pgid
        except (OSError, ValueError, AttributeError):
            mine = int(p) in pids
        try:
            if mine and activity.stale(d, int(p)):
                os.remove(os.path.join(d, name))
        except OSError:
            pass

def stop(pid, wait_s=None):
    """SIGTERM the run's process group (dispatch forwards it to the agent), then wait, with a limit, until the group is
    gone. True = nothing runs any more. False = still running (never SIGKILL: that would orphan the agent)."""
    if not pid:
        return True
    groups = []
    try:
        members = _group_pids(pid) + [pid]
        groups = _freeze(pid) if pid != os.getpgid(0) else []   # freeze first: after the outer process ends, init adopts the rest
        with contextlib.suppress(ProcessLookupError):   # outer process gone: the detached groups may still run
            os.killpg(pid, signal.SIGTERM)
        for g in groups:                        # detached groups too (timeout has its own): no orphaned tests
            with contextlib.suppress(OSError):
                os.killpg(g, signal.SIGTERM)
    except (OSError, TypeError):
        return False
    finally:
        for g in groups + [pid]:                # Wake them, also after an error; now SIGTERM arrives, and dispatch passes it on. The outer one
                                                # last: if it ended first, the kernel would send SIGHUP to the frozen groups
            with contextlib.suppress(OSError, TypeError):
                os.killpg(g, signal.SIGCONT)
    end = time.time() + (STOP_S if wait_s is None else wait_s)
    while True:
        for g in [g for g in _detached_groups(pid, groups) if g not in groups]:   # also groups that appeared later; True only when none is left
            groups.append(g)
            with contextlib.suppress(OSError):
                os.killpg(g, signal.SIGTERM)
        if not _group_alive(pid) and not any(_group_alive(g) for g in groups):
            _drop_markers(pid, members)
            return True
        if time.time() >= end:
            return False
        time.sleep(0.1)

def poll(st, limit_s, now=None):
    """None while it runs, else the exit code; 'timeout' at the limit (everything below it is killed), 'died' when it is gone without a code
    or another program has its number (run_pid): at once, also past the limit, and that program is left alone.
    A test run is also cleaned up after its end. It was in time if the code was written in time, however late we read it."""
    now = time.time() if now is None else now
    started = st.get('step_started')
    deadline = (now if started is None else started) + limit_s + sleep_gap.slack(st)
    late = now > deadline
    testing = (st.get('step') in ('test', 'verify') or st.get('deploy_phase') == 'tests'
               or st.get('step') == 'final' and st.get('final_mode') == 'cmd')
    cutoff = deadline if late and testing else None
    pid = run_pid(st)
    rc = _rc(st, cutoff)
    if rc is None:
        if not late and _alive(pid):
            return None
        rc = _rc(st, cutoff)                    # it may have ended while we looked
        if rc is None and late and (pid or not st.get('pid')):
            _kill(pid)
            rc = _rc(st, cutoff)                # a normal result may have come meanwhile
            return 'timeout' if rc is None else rc
    if rc == 'timeout':
        _kill(pid)
    elif testing:
        _sweep(pid)
    return 'died' if rc is None else rc

def _rc(st, deadline=None):
    try:
        with open(st['log'] + '.rc') as f:
            rc = int(f.read().strip())          # an empty file: not written yet
            if rc != 0 and deadline is not None and os.fstat(f.fileno()).st_mtime > deadline:
                return 'timeout'
            return rc
    except (OSError, ValueError, TypeError):
        return None

# ---------- Contract and prompts ----------
def read_proposal(task):
    return task.get('source') == 'improve' and task.get('kind') in ('research', 'review', 'chore') and bool(task.get('title'))

def contract_ok(task):
    c = task.get('contract') or {}
    return all(c.get(k) for k in ('done_when', 'allowed_paths', 'verify'))

MATRIX_OFF = os.path.join(paths.STATE, 'model-matrix.off')

def _can_work(vendor):
    """Can this vendor build? It needs run.work in providers.json (it edits files in a work copy); local models have none."""
    try:
        with open(os.path.join(os.path.dirname(HERE), 'skills', 'dispatch', 'providers.json')) as f:
            return bool(((json.load(f).get(vendor) or {}).get('run') or {}).get('work'))
    except (OSError, ValueError):
        return False

def _matrix_crew(grade, cfg, agent, model):
    """Builder from the model matrix -> (vendor, model, effort, why not). Unchanged with the off file; crew_default wins over a cell nobody
    changed. An empty cell: the next vendor that has one and can build (ladder.vendors, then the row). Nothing usable: crew_default and why."""
    if os.path.exists(MATRIX_OFF):
        return agent, model, None, None
    try:
        import model_matrix
        notes = []                              # a broken layer or catalogue: use the default, but say why
        row = model_matrix.matrix(notes).get(grade)
        if not row:
            return agent, model, None, f'model matrix has no grade {grade}; using crew_default'
        order = [agent] + [v for v in _ladder(cfg)['vendors'] if v != agent]
        order += [v for v in row if v not in order]
        skipped = []
        for v in order:
            c = row.get(v)
            if not c or c.get('value') is None:
                continue
            if c.get('layer') == 'shipped' and v == agent and grade in (cfg.get('crew_default') or {}) and not model_matrix.stand_in(v, model):
                return agent, model, None, (f'model matrix: {"; ".join(notes)}; using crew_default' if notes else None)
            if v not in order[:1] + _ladder(cfg)['vendors'] and not _can_work(v):
                skipped.append(v)
                continue
            if not c.get('resolved_model'):
                return agent, model, None, f'model matrix {grade}/{v}: {c.get("reason") or "no model"}; using crew_default'
            return v, c['resolved_model'], c.get('effort'), None
        if skipped:
            return agent, model, None, f'model matrix {grade}: {",".join(skipped)} cannot run --mode work; using crew_default'
        return agent, model, None, f'model matrix: every vendor is off for {grade}; using crew_default'
    except Exception as e:                      # a broken matrix file must not stop the tick
        return agent, model, None, f'model matrix unreadable ({type(e).__name__}: {str(e)[:200]}); using crew_default'

def _effort(st):
    """Effort from the matrix cell -> --effort for dispatch ask; nothing when it is empty."""
    return ['--effort', st['effort']] if st.get('effort') else []

def owner_crew(task):
    """crew of the contract counts only with crew_by (who chose it and why) -> (crew, by whom); else (None, None), and the matrix chooses."""
    c = task.get('contract') or {}
    by = c.get('crew_by')
    if not (c.get('crew') and by):
        return None, None
    return c['crew'], str((by.get('by') if isinstance(by, dict) else by) or 'unknown')

def _note_once(st, event, detail):
    if not any(h.get('event') == event and h.get('detail') == detail for h in st.get('history', [])):
        _note(st, event, detail)

def _crew(task, cfg, st=None):
    """The builder. If the goal does not allow that vendor: the first of the ladder that it allows (logged as goal_vendor_not_allowed)."""
    agent, model = __import__('model_matrix').usable(*_crew_pick(task, cfg, st))
    import goals
    gid = goals.goal_of(task or {}) if st is not None else None   # a preview reads no file; the real start checks again
    if gid and not goals.vendor_allowed(gid, agent)[0]:
        alt = next((v for v in _ladder(cfg)['vendors'] if goals.vendor_allowed(gid, v)[0] and _ranked(v, cfg)), None)
        if st is not None:
            _note_once(st, 'goal_vendor', f'goal_vendor_not_allowed: {agent} is outside goal {gid} data boundary -> {alt or "none"}')
        agent, model = (alt, _ranked(alt, cfg)[0][1]) if alt else (None, None)
    return agent, model

def _crew_pick(task, cfg, st=None, *, use_matrix=True):
    if st is not None:
        st.update(effort=st['crew_effort']) if st.get('crew') and st.get('crew_effort') else st.pop('effort', None)
    if st and st.get('crew'):                   # changed by a climb
        return tuple(st['crew'])
    grade = (st or {}).get('grade') or task.get('grade') or 'simple'
    agent, model = (cfg.get('crew_default') or {}).get(grade) or ['claude', 'sonnet']
    c, by = owner_crew(task)
    if st is not None and (task.get('contract') or {}).get('crew') and not by:
        _note_once(st, 'crew', 'crew ignored: no crew_by')     # old cards: ignore it, use the matrix
    c = c.get('build') or c.get('impl') if isinstance(c, dict) else c
    m = (cfg.get('_configured_crew_default') or {}).get(grade, (agent, model))[1]
    if isinstance(c, (list, tuple)):
        c, m = (c[0] if c else None), (c[1] if len(c) > 1 and isinstance(c[1], str) and c[1] else m)
    if not (isinstance(c, str) and c):          # no valid choice in the contract: ask the matrix
        if not use_matrix:
            return agent, model
        agent, model, effort, why = _matrix_crew(grade, cfg, agent, model)
        if st is not None:
            if effort:
                st['effort'] = effort
            if why:
                _note_once(st, 'matrix', why)
        return agent, model
    got = (c, m)
    if st is not None and use_matrix:           # another choice than the matrix: note it, the board shows it
        mx = tuple(_matrix_crew(grade, cfg, agent, model)[:2])
        if got != mx:
            st['crew_override'] = {'crew': list(got), 'matrix': list(mx), 'by': by}
            _note_once(st, 'crew', f'crew override: {"/".join(got)} instead of {"/".join(map(str, mx))}, by {"owner" if by == "arthur" else by}')
        else:
            st.pop('crew_override', None)
    return got

def _pinned_model(task):
    """The model that the contract names (second entry of crew, only with crew_by), or None."""
    c = owner_crew(task)[0]
    c = c.get('build') or c.get('impl') if isinstance(c, dict) else c
    return c[1] if isinstance(c, (list, tuple)) and len(c) > 1 and isinstance(c[1], str) and c[1] else None

def _roster():
    return importlib.import_module('decide').rjson(os.path.join(paths.STATE, 'roster.json'))

def model_quota(task, cfg, crew, now=None, roster=None, st=None):
    """Quota window of the model itself (roster windows with its name, such as fable_week), judged by decide.gate -> (crew, reason to wait or
    None). No room: a model named in the contract waits. Otherwise the next lower role of the same vendor that has room is used (logged as
    model-quota), or the reason is returned. Without a roster there is no such window to protect; the main windows have a gate of their own."""
    agent, model = crew[0], crew[1]
    try:
        import decide
        roster = roster if roster is not None else _roster()
        x = next((a for a in decide._d(roster).get('agents') or [] if isinstance(a, dict) and a.get('agent') == agent), None)
        grade = (st or {}).get('grade') or task.get('grade') or 'dev'
        def short(m):
            w = decide.model_window(x, m)
            g = w and decide.gate(agent, w['name'], grade, now=now or time.time(), cfg=cfg, roster=roster)
            return g if g and not g['ok'] else None
        g = short(model)
        if not g:
            return crew, None
        when = time.strftime('%m/%d %H:%M', time.gmtime(g['resets_at'] + 8 * 3600)) + ' 台北'
        why = f'等 {model} 的週額度,{when} 恢復 (waiting for {model} weekly allowance; {g["reason"]})'
        if _pinned_model(task) == model:
            return crew, why
        order, m = _models_desc(agent, cfg), str(model).lower()
        rank = next((i for i, o in enumerate(order) if o.lower() in m or m in o.lower()), None)
        for alt in order[rank + 1:] if rank is not None else []:
            if not short(alt):
                if st is not None:
                    _note(st, 'model-quota', f'{model} -> {alt}: {g["reason"]}', now)
                return (agent, alt), None
        return crew, why
    except Exception as e:                      # do not stop the tick, but do not let the model through either
        return crew, f'model quota check failed for {model}: {type(e).__name__}: {e}'

def _impl(st, task, cfg):
    """(vendor, model) of the builder: from a climb (st['crew']), for an adopted card from its log, else from contract or defaults."""
    if st.get('crew') or not st.get('agent'):
        return _crew(task, cfg, st)
    st.pop('effort', None)
    return __import__('model_matrix').usable(st['agent'], st.get('model'))

def _public_title(value, body):
    sys.path.insert(0, os.path.join(os.path.dirname(HERE), 'skills', 'dispatch'))
    return importlib.import_module('activity').public_title(value, body)

def safe_title(qid, text, body):
    """A title that dispatch accepts (activity.public_title): the text itself, then only letters and digits, shorter, and at last 'Quest <id>'."""
    cjk, plain = (' '.join(re.sub(p, ' ', text).split()) for p in (r'[^A-Za-z0-9㐀-鿿 ]+', r'[^A-Za-z0-9 ]+'))
    for t in (' '.join(text.split())[:60], cjk[:60].strip(), plain[:60].strip(), plain[:30].strip(), f'Quest {qid[:8]}', f'Work for card {qid[:4]}'):
        if _public_title(t, body):
            return t
    return 'Quest scheduler job'

def guarded_words_rule(lang=None):
    """Rule for builders: tests put guarded words together at run time, or the content check stops the change. Classes from heal.FORBIDDEN_ADDED."""
    import heal
    def mask(w):        # split guarded words in the text itself, so that the check does not stop the prompt
        for rx, _ in heal.FORBIDDEN_ADDED:
            w = rx.sub(lambda m: m.group()[:1] + '·' + m.group()[1:], w)
        return w
    kinds = '; '.join(mask(w) for _, w in heal.FORBIDDEN_ADDED)
    return language.prompts(lang or language.work_language())['guarded'].format(kinds=kinds)

API_DATA = language.PROMPTS['en']['api_data']
_q = lambda task, v: json.dumps(v or '', ensure_ascii=False) if task.get('source') == 'api' else (v or '')  # noqa: E731  API text is quoted data
_api_never = lambda f: _submit_mod().api_never(f)  # noqa: E731

def _submit_mod():
    if (m := sys.modules.get('quest_submit')) is None:   # requests.py under another name: pip has a requests too
        spec = importlib.util.spec_from_file_location('quest_submit', os.path.join(HERE, 'requests.py'))
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        sys.modules['quest_submit'] = m
    return m

def owner_words(task):
    """The owner's own words, also those of a rejection, as prompt lines. A line that looks like a secret is left out. For change and report."""
    import secretscan
    w = task.get('origin_words')
    return [language.prompts(language.work_language(task))['owner_words'], *[x for x in w if isinstance(x, str) and not secretscan.scan_text('words.txt', x)]] if isinstance(w, list) and w else []

REVIEW_DIFF_BUDGET = 60000     # characters; above that, whole files are left out

def _omitted_note(omitted, t):
    if not omitted:
        return ''
    rows = '\n'.join(f'- {shown(f)} ' + (f'(+{a} -{d})' if a is not None else f'(binary, {d} bytes)' if d is not None else '(binary, deleted)') for f, a, d in omitted)
    return t['omitted'].format(rows=rows)

def review_prompt(task, st, diff, omitted=None):
    report = st.get('kind') == 'report'
    rng = 'report draft' if report else f'{_base(st)}...avalon/{st["wt"]}'
    work = language.work_language(task)
    t, (rules, end) = language.prompts(work), language.review_bundle(work, language.interface_language())
    if st.get('blockers'):           # second round: only the points of the first
        body = t['again'] + '\n'.join(st['blockers']) + f'\n\n{language.accepted_now(work, _q(task, (task.get("contract") or {}).get("done_when") or ""), task.get("source") == "api")}{t["diff_now"].format(rng=rng)}\n{diff}\n{_omitted_note(omitted, t)}\n' + end
    else:
        c = task.get('contract') or {}
        api = (f'{t["api_data"]} {t["api_flag"]}\n'
               + t['api'].format(note=_q(task, task.get('note')), brief=_q(task, task.get('brief')))) if task.get('source') == 'api' else ''
        body = (t['review'].format(id=task['id'], title=_q(task, task.get('title')), api=api, done=_q(task, c.get('done_when')),
                                   where=t['in_report'] if report else t['in_copy'].format(wt=st['wt']))
                + f'{rules}\n\n{since_full_review(st, t)}diff({rng}):\n{diff}\n{_omitted_note(omitted, t)}')
    return safe_title(task['id'], f'QUEST {task["id"]} review r{st["round"]}', body) + '\n' + body

# ---------- git and the scope check ----------
def _repo(st):
    """Repository of this card, noted at its start (on a Mac maybe in other letters than those of the disk); old state files have none: MAIN."""
    return paths.true_folder((st or {}).get('repo') or MAIN)

def _rgit(st, *args):
    """git in the repository of this card."""
    return _git(*args) if _repo(st) == MAIN else _git(*args, cwd=_repo(st))

# The engine's own git identity, so that a project without user.name can merge too. Set here only; environment variables change it
ENGINE_GIT_NAME = os.environ.get('AVALON_GIT_NAME') or 'avalon'
ENGINE_GIT_EMAIL = os.environ.get('AVALON_GIT_EMAIL') or 'avalon@localhost'
GIT_ID = ['-c', f'user.name={ENGINE_GIT_NAME}', '-c', f'user.email={ENGINE_GIT_EMAIL}']

_COMMITTING = ('commit', 'merge', 'revert', 'cherry-pick', 'rebase', 'am', 'pull')     # only commands that make commits need an identity

def _git_env():
    """For processes that make commits (dispatch wt merge): the engine as author and committer."""
    return {**os.environ, 'GIT_AUTHOR_NAME': ENGINE_GIT_NAME, 'GIT_AUTHOR_EMAIL': ENGINE_GIT_EMAIL,
            'GIT_COMMITTER_NAME': ENGINE_GIT_NAME, 'GIT_COMMITTER_EMAIL': ENGINE_GIT_EMAIL}

def _git_why(r, n=3):
    """The first lines of git's own error (stderr first, then stdout), as they are."""
    lines = [l.strip() for l in ((r.stderr or '') + '\n' + (r.stdout or '')).split('\n') if l.strip()]
    return ' / '.join(lines[:n])[:400]

def _git(*args, cwd=None):
    # errors='replace': git show may meet a binary file, such as a screenshot. -z (names) and diff (content): no line end is translated (a lone
    # carriage return would end the added line for the reader). A name keeps every byte (surrogateescape), so that git finds the file again; in
    # content each byte that is not UTF-8 is written out (storable): two different bytes must not look the same
    names, how = '-z' in args, {'text': False} if '-z' in args or 'diff' in args else {'errors': 'replace'}
    r = wt_git.run(cwd or MAIN, *args, conf=GIT_ID if args and args[0] in _COMMITTING else (), runner=run, timeout=60, **how)
    out = r.stdout if r.returncode == 0 else None
    out = out.decode('utf-8', 'surrogateescape') if isinstance(out, bytes) else out
    return storable(out) if out and not names and 'text' in how else out

def _refused(st):
    """Why git must not run in this card's work copy (wt_git.py), or None. The same copy would be refused every round: park, do not retry."""
    why = st.get('wt') and wt_git.refused(_wt_path(st), _repo(st))
    return f'work copy refused: {why}' if why else None

def _proj(st):
    """Settings of the card's project; core when none is noted. ValueError when it is not known (now): advance lets such a card wait."""
    return project_named((st or {}).get('project') or projects.DEFAULT)

def _target(st):
    """Target branch of the project (default_branch in projects.json, default main)."""
    return _proj(st).get('default_branch') or 'main'

def _base(st):
    """The ref to compare with. remote_branch: the fetched <remote>/<target>, since an old local one would count foreign changes for the card."""
    t, remote = _target(st), _remote_mode(st)
    ref = f'refs/remotes/{remote}/{t}' if remote else None
    return ref if ref and st and _rgit(st, 'rev-parse', '--verify', '-q', ref) else t

def _is_build_output(f, st=None):
    return f in (set(_proj(st).get('build_outputs') or []) if st is not None else BUILD_OUTPUTS)

def _allowed(f, globs):
    return any(f == g or fnmatch.fnmatch(f, g) or f.startswith(g.rstrip('/') + '/') for g in globs)

def _changed_names(st, real=False):
    """Files the branch changed: different since the fork point and different from main now (a file put back does not count). None: git failed.
    A byte that is not UTF-8 is written out (storable), as in st['files'] (JSON cannot hold it); real=True keeps it, for git and for the checks."""
    wt = f'avalon/{st["wt"]}'
    # a rename also changes the old file
    three, two = _rgit(st, 'diff', *NAMES, f'{_base(st)}...{wt}'), _rgit(st, 'diff', *NAMES, _base(st), wt)
    if three is None or two is None:
        return None
    differs = set(two.split('\0'))
    return [f if real else storable(f) for f in three.split('\0') if f and f in differs]

def scope_check(st, allowed, lines=True):
    """(problem or None, changed files). allowed=None: any path, lines=False: any size (adopted, no contract). Files of build.py never count."""
    rng = f'{_base(st)}...avalon/{st["wt"]}'
    files, nums = _changed_names(st, True), line_counts(st)
    if files is None or nums is None:
        return f'git diff {rng} failed', []
    if not files:
        return 'build produced no changes on the branch', []
    out = [] if allowed is None else [f for f in files if not _is_build_output(f, st) and not _allowed(f, allowed)]
    if out:
        return f'files outside allowed_paths {allowed}: {", ".join(map(shown, out))}', files
    code = test = 0
    for f, (added, removed, _) in nums.items():
        if added is None or _is_build_output(f, st) or f not in files:      # None: an image or the like has no lines
            continue
        n = added + removed
        if f.startswith('tests/'):
            test += n
        else:
            code += n
    if lines and code > st['max_diff']:
        return f'diff is 程式 {code} 行、測試 {test} 行(程式 > max_diff_lines {st["max_diff"]};tests/ 不計入)', files
    if lines and st.get('card_source') == 'heal' and test > HEAL_TEST_LINES:      # cards of heal keep heal's limit for test lines
        return f'heal fix: tests changed {test} lines (limit {HEAL_TEST_LINES})', files
    return None, files

HEAL_TEST_LINES = 80        # as heal.LIMIT_TEST_LINES

def unit_install_check(files, contract):
    """A changed host/systemd-user/ unit must be installed by post_merge, or the next host snapshot brings back the old one. Reason or None."""
    covered = set()
    for a in (contract or {}).get('post_merge') or []:
        if isinstance(a, dict) and isinstance(a.get('name'), str):
            if a.get('action') == 'install_user_service':
                covered.add(a['name'] + '.service')
            elif a.get('action') == 'install_user_timer':
                covered |= {a['name'] + '.service', a['name'] + '.timer'}
    miss = [f for f in files if f.startswith('host/systemd-user/') and f.count('/') == 2 and f.rsplit('/', 1)[1] not in covered]
    if miss:
        return ('branch changes ' + ', '.join(map(shown, miss)) + ' but post_merge does not install it; add install_user_service or '
                'install_user_timer for that unit to the contract, or the installed older copy will overwrite the merged change')
    return None

def _guard_target(f, text, exclude):
    """Files the hard-coding check counts: .py, .sh and scripts without a suffix in skills/. Not tests/, *.md, *.json and the excluded ones."""
    if f.startswith('tests/') or f.endswith(('.md', '.json')) or any(fnmatch.fnmatch(f, g) for g in exclude):
        return False
    if f.endswith(('.py', '.sh')):
        return True
    return fnmatch.fnmatch(f, 'skills/*/*') and '.' not in os.path.basename(f) and text.startswith('#!')

def _guard_base(st):
    """What the hard-coding check compares with: the fork point (what main removed later is not the branch's fault), and {new path: old path} of
    renamed files. Without a fork point: main, and a note. That can block too much, never too little."""
    wt = f'avalon/{st["wt"]}'
    base = (_rgit(st, 'merge-base', _base(st), wt) or '').strip()
    if not base:
        if 'history' in st:
            _note(st, 'hardcode_base', 'merge-base main 失敗,寫死檢查改用 main 版比較')
        return _base(st), {}
    renames = {}
    for p in name_status(_rgit(st, 'diff', '--find-renames', '--name-status', '-z', base, wt)):
        if p[0].startswith('R'):
            renames[p[2]] = p[1]
    return base, renames

def parse_exclude_lines(guard):
    """hardcode_guard.exclude_lines -> ([(file pattern, regex)], [bad entries]). Form: "glob:regex". Only the bad entry is skipped."""
    ok, bad = [], []
    for e in (guard or {}).get('exclude_lines') or []:
        g, _, r = str(e).partition(':')
        try:
            if not g or not r:
                raise ValueError(e)
            ok.append((g, re.compile(r)))
        except (re.error, ValueError):
            bad.append(str(e))
    return ok, bad

def hardcode_check(st, files, guard):
    """Count hard-coded values in each changed file at the fork point and in the branch (hardcode_guard in scheduler.json). More in any file: the
    reason, else None. A renamed file is compared with its old path; a new file starts from 0."""
    pats = [re.compile(p) for p in (guard or {}).get('patterns') or []]
    if not pats:
        return None
    exclude = list((guard or {}).get('exclude') or [])
    skip, bad = parse_exclude_lines(guard)
    for e in bad:
        _log_action(st.get('id'), 'hardcode-guard-bad-exclude', f'ignored malformed exclude_lines entry: {e}')
    base = renames = None
    for f in files:
        new = _rgit(st, 'show', f'avalon/{st["wt"]}:{f}') or ''
        if not _guard_target(f, new, exclude):
            continue
        rx = [r for g, r in skip if fnmatch.fnmatch(f, g)]      # lines that are rules, not paths, do not count
        count = lambda line, rx=rx: 0 if any(r.search(line) for r in rx) else sum(len(p.findall(line)) for p in pats)
        if base is None:
            base, renames = _guard_base(st)
        old_lines = (_rgit(st, 'show', f'{base}:{renames.get(f, f)}') or '').split('\n')
        new_lines = new.split('\n')
        a, b = sum(map(count, old_lines)), sum(map(count, new_lines))
        if b <= a:
            continue
        left, ex = collections.Counter(l for l in old_lines if count(l)), (0, '')
        for i, l in enumerate(new_lines, 1):         # the first such line that main does not have; a moved line is not new
            if count(l):
                left[l] -= 1
                if left[l] < 0:
                    ex = (i, l)
                    break
        return (f'寫死數增加:{shown(f)} {a} → {b},例:第 {ex[0]} 行 {one_line(ex[1].strip()[:120])};'
                f'請改用設定入口(orchestration/paths.py)')
    return None

PRIVACY_SETTING = 'engine-privacy.json'     # private setting {"words": [...]}: the words are not in the code

def _privacy_words():
    """Private words (people, machines, accounts, paths). None and a warning when there are none or they cannot be read: nothing is blocked then."""
    try:
        import config_store
        words = [w for w in (config_store.read(PRIVACY_SETTING, os.devnull, {}) or {}).get('words') or [] if isinstance(w, str) and w]
    except Exception as e:
        _log_action('', 'engine-privacy-warn', f'cannot read {PRIVACY_SETTING}: {type(e).__name__}: {e}')
        return None
    if not words:
        _log_action('', 'engine-privacy-warn', f'{PRIVACY_SETTING} missing or empty; engine privacy guard skipped')
        return None
    return re.compile('|'.join(re.escape(w) for w in words), re.I)

def engine_privacy_check(st, files):
    """Do the engine files (engine-files.json) contain more private words than at the fork point? Then the reason: file and first new line. Else
    None. Without a word list: a warning, no block."""
    cfg = rjson(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'engine-files.json'), {})
    pats, excl = cfg.get('files') or [], (cfg.get('exclude') or []) + (cfg.get('private') or [])     # private: exported to our own accounts, never published
    mine = [f for f in files if any(fnmatch.fnmatch(f, g) for g in pats) and not any(fnmatch.fnmatch(f, g) for g in excl)]
    rx = _privacy_words() if mine else None
    if not rx:
        return None
    base, renames = _guard_base(st)
    for f in mine:
        old = (_rgit(st, 'show', f'{base}:{renames.get(f, f)}') or '').split('\n')
        new = (_rgit(st, 'show', f'avalon/{st["wt"]}:{f}') or '').split('\n')
        a, b = sum(len(rx.findall(l)) for l in old), sum(len(rx.findall(l)) for l in new)
        if b <= a:
            continue
        left = collections.Counter(l for l in old if rx.search(l))
        for i, l in enumerate(new, 1):
            if rx.search(l):
                left[l] -= 1
                if left[l] < 0:
                    return f'引擎檔私有字詞增加:{shown(f)} {a} → {b},例:第 {i} 行 {one_line(l.strip()[:80])};引擎檔不可寫人名、環境名或主機路徑,改走設定'
    return None

def _wt_path(st):
    return st.get('wt_path') or os.path.join(paths.WORKTREES, st['wt'])

# ---------- Start, fix, park, close ----------
GATED = {}          # card id -> vendor that scheduler.quota_gate approved, for the tick and for a start by hand

class QuotaGateHeld(Exception):
    """The matrix changed between the quota gate and the start, and the new vendor does not pass: no start and no state file."""

class EnvHeld(QuotaGateHeld):
    """The environment of the card is off or has no engine: no start, no state file, the reason goes to the shadow log."""

def start(task, cfg, now=None):
    """Start a card: write the state file and start the build in its own process. Returns the action. If the vendor is not the one that the gate
    approved, it must pass the gate too, else QuotaGateHeld."""
    c = task.get('contract') or {}
    st = {'id': task['id'], 'kind': _kind(task), 'step': pipelines.PIPELINES[_kind(task)]['start'], 'round': 1, 'wt': None, 'pid': None, 'log': None,
          'started': int(now or time.time()), 'step_started': None, 'history': [], 'grade': task.get('grade') or 'simple',
          'max_rounds': int(c.get('max_rounds') or cfg.get('max_rounds', 2)), 'climbed': [], 'card_source': task.get('source'),
          'max_diff': int(c.get('max_diff_lines') or _ladder(cfg)['max_diff'].get(task.get('grade') or 'simple') or 200),
          **({'seq': n} if (n := _sent_seq(task['id'])) else {})}     # work orders sent so far: a park before the next one must not lose the count
    observability.begin(st)                     # one trace per card, when tracing is on
    st['stages_before'] = stages_before(task, state_dir('sent-back'), now)     # keep the log of earlier runs; closing puts it in front
    if why := _set_project(st, task, True):     # no such project: park before the build; its folder cannot be used now: EnvHeld
        GATED.pop(task['id'], None)
        save(st)
        return park(st, why, now)
    crew = _crew(task, cfg, st)                 # chosen once: gate and start use the same vendor
    if crew[0] is None:                         # no vendor of the ladder is allowed by the goal
        GATED.pop(task['id'], None)
        return park(st, 'goal_vendor_not_allowed: no vendor inside the goal data boundary can build this quest', now)
    gated = GATED.pop(task['id'], None)
    if gated and gated != crew[0]:
        import scheduler
        if why := scheduler.quota_gate(task, cfg, now, vendor=crew[0]):
            raise QuotaGateHeld(why[:500])
    crew, why = model_quota(task, cfg, crew, now, st=st)     # the model's own weekly window, as in scheduler.quota_gate
    if why:
        raise QuotaGateHeld(f'quota gate: {why}'[:500])
    if _stand_in_sticks(task):              # stand-in of the quota gate: stays only when the owner named no builder; a fix round keeps it
        st['crew'] = list(crew)
    if st['kind'] in KIND_START:                # report, plan: a model that only reads, no work copy
        return KIND_START[st['kind']](st, task, cfg, now, crew)
    if task.get('env'):                         # another machine does it: send a work order
        return _start_remote(st, task, cfg, crew, task['env'], now)
    if read_proposal(task):
        agent, model = st['built_by'] = list(crew)   # read-only research: who did it is logged in read
        work = language.work_language(task)
        cmd = [DISPATCH, 'ask', agent, '--from', 'scheduler', '--mode', 'read', '--kind', task['kind'], '--request', st['id'],
               *(['--model', model] if model else []), *_effort(st), '--work-language', work,
               '--timeout', str(_build_limit(st, cfg)), '--json', '--title-stdin', '--', '-']
        body = '\n'.join(filter(None, [task['title'], task.get('note'), c.get('done_when'), c.get('verify'),
                                       language.prompts(work)['read_end']]))
        launch(st, cmd, safe_title(task['id'], task['title'], body) + '\n' + body, now=now)
        _note(st, 'launch', f'{agent} {model}', now)
        save(st)
        return _act(st, 'start', 'read-only proposal launched')
    if st['grade'] == 'heavy':                  # heavy: only plan, and create a chain of child cards
        _launch_plan(st, task, cfg, now, crew)
        return _act(st, 'start', f'plan launched (pid {st["pid"]})')
    _launch_build(st, task, cfg, now, crew)
    return _act(st, 'start', f'build launched (pid {st["pid"]})')

def _sent_seq(qid):
    """How often this card was sent: the highest seq in our own state files, because we cannot list the inbox of another environment."""
    n = 0
    for sub in ((), ('done',), ('parked',)):
        try:
            with open(_path(qid, sub)) as f:
                n = max(n, int(json.load(f).get('seq') or 0))
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    return n

def _start_remote(st, task, cfg, crew, env, now=None):
    """Send the card to another environment: write the work order, step = remote, start nothing here. EnvHeld when it is off or has no engine."""
    try:
        ok, err = environments.enabled(env), ''
    except (OSError, ValueError) as e:
        ok, err = False, f' ({e})'
    if not ok:
        raise EnvHeld(f'env {env}: not enabled{err}'[:500])
    engine = environments.engine_version()
    if engine is None:
        raise EnvHeld(f'env {env}: no engine export')
    agent, model = crew
    now = now or time.time()
    seq, lease = _sent_seq(task['id']) + 1, int(cfg.get('remote_lease_s') or _build_limit(st, cfg))
    ticket = environments.build_ticket(task, agent, model, seq, lease, engine, now)
    try:
        environments.write_ticket(env, ticket)
    except OSError as e:
        st['env'] = env; save(st)
        return park(st, f'remote: {e}', now)
    st.update(step=next_step(st, 'remote'), env=env, seq=seq, lease_until=ticket['lease_until'], engine=engine, agent=agent, model=model,
              step_started=int(now))
    _note(st, 'remote', f'{env} seq {seq} {agent} {model}', now)
    save(st)
    return _act(st, 'start', f'handed to env {env}')

PROTECTED = ('backlog/tasks.json', 'HANDOFF.md', 'status/')    # an adopted branch may not change these

def seen(qid):
    """Is there a state file for this card: running, done/ or parked/?"""
    return any(os.path.exists(_path(qid, sub)) for sub in ((), ('done',), ('parked',)))

def adopt(task, wt, cfg, now=None, agent=None, model=None, wt_path=None):
    """Adopt a finished branch avalon/<wt>: write a state file (source=adopted) and begin at scope, without a build."""
    c = task.get('contract') or {}
    st = {'id': task['id'], 'kind': _kind(task), 'step': 'scope', 'round': 1, 'wt': wt, 'wt_path': wt_path, 'pid': None, 'log': None, 'source': 'adopted',
          'agent': agent, 'model': model, 'started': int(now or time.time()), 'step_started': None, 'history': [],
          'grade': 'dev' if task.get('grade') == 'heavy' else task.get('grade') or 'simple',   # there is a branch: nothing to plan
          'max_rounds': int(c.get('max_rounds') or cfg.get('max_rounds', 2)),
          'max_diff': int(c.get('max_diff_lines') or 200), 'full_contract': contract_ok(task)}
    st['stages_before'] = stages_before(task, state_dir('sent-back'), now)     # keep the log of earlier runs here too
    why = _set_project(st, task)
    _note(st, 'adopt', f'{wt} by {agent}', now)
    save(st)
    if why:
        return park(st, why, now)
    return _act(st, 'adopt', f'adopted branch avalon/{wt} (from {agent}); scope next')

def _restore_protected(st):
    """An adopted branch changed PROTECTED files: put main's version back, in one commit. Reason of a failure or None."""
    wt = _wt_path(st)
    if why := _refused(st):
        return why
    names = _changed_names(st, True)
    if names is None:
        return f'git diff {_base(st)}...avalon/{st["wt"]} failed'
    bad = [f for f in names if any(f == p or (p.endswith('/') and f.startswith(p)) for p in PROTECTED)]
    for f in bad:
        if _git('checkout', _base(st), '--', f, cwd=wt) is None and _git('rm', '-qf', '--', f, cwd=wt) is None:
            return f'could not restore {shown(f)} on the branch'
    if bad and _git('commit', '-qm', 'restore protected files to main', cwd=wt) is None:
        return 'commit of restored files failed'
    return None

def _locked(files, st=None, task=None):
    """The locked files among these, by the list in heal.py (policies/, skills/vault/, AGENTS*.md, .claude/, ...): [(file, why)]. With a card: as
    its scope step decides about git hooks (locked_files in steps/scope.py)."""
    if task is not None:
        return locked_files(st, task, files)
    return [(f, why) for f in files if (why := importlib.import_module('heal').forbidden_path(f))]

def _relaxed_added(st, files):
    """The branch touches the relaxed zone (heal.relaxed_path): check its whole diff once with heal.FORBIDDEN_ADDED (sudo, setpriv, pkexec,
    trading bot, cloudflared, files of root). Returns the problems, [] when it does not touch the zone. No diff counts as a problem."""
    import heal
    if not any(heal.relaxed_path(f) for f in files):
        return []
    rng = f'{_base(st)}...avalon/{st["wt"]}'
    text, every = _rgit(st, 'diff', *SHOW, '--text', rng), _rgit(st, 'diff', *NAMES, rng)
    if text is None or every is None:
        return [f'git diff {rng} failed']
    back = set(every.split('\0')) - set(files)         # put back as in main. A name that git writes in quotes is not in here: it counts
    return heal.forbidden_added({p: f for p, f in heal.parse_diff(text).items() if p not in back and not _is_build_output(p, st)})

def _test_names(rev, path='tests/*.py', repo=None):
    """Counts the names of def test_ in tests/*.py at rev. None when git fails; no match is an empty count."""
    try:
        r = run(['git', '-C', repo or MAIN, 'grep', '-hE', r'^\s*def test_\w+', rev, '--', path], capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        return None
    if r.returncode not in (0, 1):
        return None
    return collections.Counter(m.group(0) for m in re.finditer(r'def test_\w+', r.stdout or ''))

def removed_tests(st, task):
    """Tests and test files the branch removed, except those in removes_tests. Counted by name: moving is fine. A git error does not block."""
    br = f'avalon/{st["wt"]}'
    repo = _repo(st)
    base = (_git('merge-base', _base(st), br, cwd=repo) or '').strip()
    old, new = (_test_names(base, repo=repo), _test_names(br, repo=repo)) if base else (None, None)
    gone = _git('diff', '--diff-filter=D', '--name-only', '-z', f'{_base(st)}...{br}', '--', 'tests/', cwd=repo)
    if old is None or new is None or gone is None:
        _note(st, 'test-guard-skipped', 'git failed')
        return []
    ok = set((task.get('contract') or {}).get('removes_tests') or [])
    left = old - new                             # name -> how many are gone
    for f in ok & set(gone.split('\0')):             # a whole file: only its own tests, not the same name elsewhere
        left.subtract(_test_names(base, f, repo) or {})
    lost = [n[4:] for n in sorted(left.elements()) if n[4:] not in ok and n not in ok] + [f for f in gone.split('\0') if f and f not in ok]
    return lost

SKIP_MARK = re.compile(r'\.skip(If|Unless)?\(|@\w*\.?skip\b|\bskipTest\(|expectedFailure|pytest\.mark\.(skip|xfail)|raise \w*\.?SkipTest')

def related_test_check(st, files, allowed, related):
    """Files in related_tests of the contract (tests that import code in the scope, found at intake) may be changed outside the scope, but not
    deleted or skipped. Returns (reason or None, files used)."""
    used = [f for f in files if f in related and not _allowed(f, allowed)]
    if not used:
        return None, []
    rng, repo = f'{_base(st)}...avalon/{st["wt"]}', _repo(st)
    at = [literal(f) for f in used]
    gone = (_git('diff', '--diff-filter=D', '--name-only', '-z', rng, '--', *at, cwd=repo) or '').split('\0')[:-1]
    added = [l[1:] for l in (_git('diff', '-U0', *SHOW, '--text', rng, '--', *at, cwd=repo) or '').split('\n') if l.startswith('+') and not l.startswith('+++')]
    if gone:
        return 'related tests may be edited, not deleted: ' + ', '.join(map(shown, sorted(gone))), used
    if any(SKIP_MARK.search(l) for l in added):
        return 'related tests may be edited, not given skip markers: ' + ', '.join(map(shown, used)), used
    return None, used

PAGE_SERVER = 'hub-web/server.py'               # its calls _page('<file>') tell which pages exist

def _served_pages(rev, repo=None):
    """Pages that server.py serves with _page('x') at rev, relative to hub-web/. None when it cannot be read or has none."""
    text = rev and _git('show', f'{rev}:{PAGE_SERVER}', cwd=repo)
    names = set(re.findall(r'''_page\(\s*['"]([^'"]+)['"]''', text or ''))
    return names or None

def _ever_served(rev, page, repo=None):
    """Did server.py ever serve this page before rev? For the clean-up card after a redirect: the page is no longer in main."""
    rx = r"""_page\([[:space:]]*['"]""" + re.escape(page) + r"""['"]"""
    return bool((_git('log', '-1', '--format=%H', '--pickaxe-regex', '-S', rx, rev, '--', PAGE_SERVER, cwd=repo) or '').strip())

def page_delete_check(st, task):
    """Deleting or renaming a page (hub-web/*.html, *.src.html) needs removes_pages in the contract, and neither main nor the live version may
    serve it any more. Returns the reason, or None. An unreadable server.py on main does not block; an unreadable live version does (for core)."""
    br = f'avalon/{st["wt"]}'
    repo = _repo(st)
    out = _git('diff', '--find-renames', '--diff-filter=DR', '--name-status', '-z', f'{_base(st)}...{br}', '--', 'hub-web/', cwd=repo)
    gone = [f for _, f, *_ in name_status(out) if f.count('/') == 1 and f.endswith('.html')]
    if not gone:
        return None
    now_served = _served_pages(_base(st), repo)
    if now_served is None:
        _note(st, 'page-guard-skipped', f'cannot parse _page calls in {_base(st)}:{PAGE_SERVER}')
        return None
    live_served = set()                                 # None = unknown; no version that may be live may serve the page
    for rev in ((deploy_guard.recorded_live_revs() or [None]) if repo == MAIN else []):
        served = _served_pages(rev, repo)
        live_served = None if served is None or live_served is None else live_served | served
    base = (_git('merge-base', _base(st), br, cwd=repo) or '').strip()
    pages = now_served | (live_served or set()) | ((_served_pages(base, repo) if base else None) or set())
    ok = set((task.get('contract') or {}).get('removes_pages') or [])
    bad, unknown = [], []
    for f in gone:
        name = os.path.basename(f)
        page = name[:-len('.src.html')] + '.html' if name.endswith('.src.html') else name
        if page not in pages and not _ever_served(_base(st), page, repo):
            continue
        if not ({f, name} & ok) or page in now_served or page in (live_served or ()):
            bad.append(name)
        elif live_served is None:
            unknown.append(name)
    if bad:
        return f'刪頁面要先上線轉址,下一張卡再刪檔:{", ".join(map(shown, bad))}'
    return f'讀不到正式站正在跑的版本,無法確認舊網址已轉址,先不刪檔:{", ".join(map(shown, unknown))}' if unknown else None

def _tests_delta(st):
    """'tests N → M | ' for the closing text when there are fewer tests than before the merge, else ''."""
    if not (st.get('pre_merge') and st.get('merge_sha')):
        return ''
    a, b = _test_names(st['pre_merge'], repo=_repo(st)), _test_names(st['merge_sha'], repo=_repo(st))
    if a is None or b is None or sum(b.values()) >= sum(a.values()):
        return ''
    return f'tests {sum(a.values())} → {sum(b.values())} | '

def _relaxed_note(st, files):
    """A merge into the relaxed zone: a text with the version before it and the command to undo it, also kept in st['relaxed_zone'].
    It comes first, because the work list cuts the summary at 400 characters."""
    import heal
    hit = sorted({heal.relaxed_path(f) for f in files} - {None})
    if not hit:
        return ''
    pre, sha = (st.get('pre_merge') or '')[:7] or 'unknown', (st.get('merge_sha') or '')[:7] or '?'
    st['relaxed_zone'] = {'categories': hit, 'pre_merge': st.get('pre_merge'), 'merge_sha': st.get('merge_sha')}
    return f'relaxed-zone: {", ".join(hit)}; pre-merge version {pre} (revert: git revert -m 1 {sha}) | '

TIMEOUT_GRADES = ('simple', 'dev', 'heavy', 'long')    # low to high; timeouts_min needs all of them, and *_plan
PLAN_TIMEOUTS = ('heavy_plan',)

def timeout_problems(cfg):
    """Problems in timeouts_min: missing, not positive, or shorter than dev. Checked every tick and in tests; by hand: scheduler_config.py."""
    t, out = cfg.get('timeouts_min') or {}, []
    for g in (*TIMEOUT_GRADES, *PLAN_TIMEOUTS, *sorted(k for k in t if k.endswith('_plan') and k not in PLAN_TIMEOUTS)):
        v = t.get(g)
        if v is None:
            out.append(f'timeouts_min has no entry for grade {g!r}')
        elif not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0:
            out.append(f'timeouts_min[{g!r}] must be a positive number of minutes (got {v!r})')
    dev = t.get('dev')
    for g in TIMEOUT_GRADES[2:]:
        if isinstance(t.get(g), (int, float)) and isinstance(dev, (int, float)) and t[g] < dev:
            out.append(f'timeouts_min[{g!r}] = {t[g]} is below dev ({dev})')
    return out

def _grade_minutes(cfg, grade):
    """Minutes for a grade. Missing: the smallest higher grade, else the largest lower one, so that heavy never falls to 15 minutes."""
    t = {k: v for k, v in (cfg.get('timeouts_min') or {}).items() if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0}
    i = TIMEOUT_GRADES.index(grade) if grade in TIMEOUT_GRADES else 1
    hi, lo = [t[g] for g in TIMEOUT_GRADES[i + 1:] if g in t], [t[g] for g in TIMEOUT_GRADES[:i] if g in t]
    v = t[grade] if grade in t else min(hi) if hi else max(lo + [15])
    return max([v] + lo) if i > 1 else v     # above dev, never less than a lower grade

def _build_limit(st, cfg):
    """Time limit of a build in seconds. After a timeout (timeout_boost) 1.5 times as long, at most 'long' or that of its own grade."""
    base = _grade_minutes(cfg, st.get('grade') or 'dev')
    if st.get('timeout_boost'):
        base = min(base * 1.5, max(base, _grade_minutes(cfg, 'long')))
    return int(base * 60)

def config_warnings(cfg, now=None):
    """Check the settings and log config-warning when the problems are not those of last time (marker file in STATE). Returns the problems."""
    probs = timeout_problems(cfg)
    text, mark = '; '.join(probs), os.path.join(paths.STATE, 'config-warning.txt')
    with contextlib.suppress(OSError):
        last = ''
        if os.path.exists(mark):
            with open(mark) as f:
                last = f.read()
        if text != last:
            if text:
                os.makedirs(paths.STATE, exist_ok=True)
                with open(mark, 'w') as f:
                    f.write(text)
                _log_action(None, 'config-warning', f'scheduler.json: {text}', now)
            else:
                os.remove(mark)
    return probs

def _launch_build(st, task, cfg, now=None, crew=None):
    # Who builds: st['crew'] after a climb, for an adopted card its own vendor, else contract or defaults; or what start has chosen
    if st['step'] != 'build':                   # back to build over a declared edge
        st['step'] = next_step(st, {'read': 'simple', 'review': 'reject'}.get(st['step'], 'retry'))
    if hold := _widen_held(st, task, cfg, now):  # a running card holds a widened path: wait in build (steps/scope.py)
        return hold
    if pin := st.get('refresh_fix_crew'):     # fix round after merging main: the same builder, or wait
        crew = __import__('model_matrix').usable(*pin)      # its model may be gone by now
        import goals                            # the goal no longer allows this builder: park, take no other
        if (gid := goals.goal_of(task)) and not goals.vendor_allowed(gid, crew[0])[0]:
            return park(st, f'goal_vendor_not_allowed: {crew[0]} is outside goal {gid} data boundary; refresh fix keeps the original builder', now)
        if o := _outside(st, task):
            return _block(st, o[0], o[1], now, o[2])
        alt, why = model_quota(task, cfg, crew, now)
        if why or tuple(alt) != crew:
            return _enter_waiting_quota(st, crew[0], f'waiting for quota: {why or f"{crew[1]} weekly allowance"}', now, model=crew[1] or '?')
        if why := _fixed_reserve_short(crew[0], st, task, cfg, now):
            _note(st, _hold_event(why), why, now, cause='quota')
            return _enter_waiting_quota(st, crew[0], f'waiting for quota: {why}', now)
    elif crew is None:                          # after a round or climb: no quota for the model, back to the queue
        if o := _outside(st, task):             # quiet hours or a start rule: back to the queue
            return _block(st, o[0], o[1], now, o[2])
        crew, why = model_quota(task, cfg, _impl(st, task, cfg), now, st=st)
        if why:
            return _enter_waiting_quota(st, crew[0], f'waiting for quota: {why}', now, model=crew[1] or '?')
        if why := _fixed_reserve_short(crew[0], st, task, cfg, now):   # a fix round must not use the owner's reserve either
            _note(st, _hold_event(why), why, now, cause='quota')
            return _repick_build(st, task, cfg, crew[0], _GateOk(st, task, cfg, now), now) or \
                _enter_waiting_quota(st, crew[0], f'waiting for quota: {why}', now)
    agent, model = st['built_by'] = list(crew)  # the last one who really built; the review goes by this
    repo = _repo(st)
    cmd = [DISPATCH, 'ask', agent, '--from', 'scheduler', '--mode', 'work', '--request', st['id'], '--kind', 'write',
           *language.dispatch_language_args(task, repo), *test_sandbox.leftover_args(_scope_paths(st, task)),
           *(['--model', model] if model else []), *_effort(st), '--dir', repo, '--timeout', str(_build_limit(st, cfg)), '--title-stdin']
    cmd += [*(['--use-worktree', st['wt']] if st.get('wt') else ['--worktree']), *branch_args(st)]
    _BUILD_NUMS.pop((st['id'], st.get('wt')), None)  # numbers of an earlier build do not count
    st['launch_head'] = (_rgit(st, 'rev-parse', '-q', '--verify', f'avalon/{st["wt"]}') or '').strip() or None if st.get('wt') else None
    st.pop('refreshed', None)                   # new code: the review is not covered any more
    st.pop('synced_r2', None)                   # main may be merged in once more after a rejection
    launch(st, cmd + ['--', '-'], build_prompt(task, st), now=now)
    _note(st, 'launch', f'{agent} {model}' + (f' effort {st["effort"]}' if st.get('effort') else ''), now)
    save(st)

def _retry(st, task, cfg, why, now=None, quota_ok=None, cause=None):
    """Failed: next round, back to build with the reason. After max_rounds climb, and park at the end of the ladder.
    The fix round after merging main (refresh_fix) gets no more rounds and no climb: park."""
    if bad := _refused(st):
        return park(st, bad, now, cause='guard')
    if st.get('refresh_fix'):
        return park(st, 'refresh fix did not pass: ' + (why.splitlines() or [''])[0][:300], now, cause=cause)
    st['round'] += 1
    if st['round'] > st['max_rounds']:
        head, rest = (why.split('\n', 1) + [''])[:2]   # keep the first line, the reason; only the tail is cut
        brief = why if len(why) <= 600 else f'{head[:300]}\n…{rest[-(590 - min(len(head), 300)):]}'
        return climb(st, task, cfg, f'{st["step"]} still failing after {st["max_rounds"]} round(s): {brief}', now,
                     quota_ok=quota_ok, fail=why)
    st['fail'] = why[-4000:]
    _note(st, 'retry', why, now, cause=cause)   # the history gets the reason, not the diffstat
    return _launch_build(st, task, cfg, now) or _act(st, 'retry', f'round {st["round"]}: {why.splitlines()[0] if why else ""}', why, cause)

# ---------- No quota is not a failure: the card goes back to the queue and waits without a slot, as long as it takes ----------
QUOTA_EXHAUSTED_MARKERS = ('quota exhausted:', 'is paused until', 'quota exhausted until', '現在不可調度', 'usage balance exhausted')   # texts of dispatch

def _vendors():
    d = os.path.join(os.path.dirname(HERE), 'skills', 'dispatch')
    d in sys.path or sys.path.insert(0, d)
    return importlib.import_module('vendors')

def _exhausted_until(vendor, now=None):
    with contextlib.suppress(Exception):
        return vendor and _vendors().exhausted_until(vendor, now=now) or None

def _json_objs(text):
    out = []
    for cand in [text.strip()] + text.strip().splitlines()[-5:]:
        with contextlib.suppress(ValueError):
            if isinstance(j := json.loads(cand), dict):
                out.append(j)
    return out

def is_quota_exhausted(text, vendor=None, now=None):
    """Did it fail for lack of quota? By err_class / error in the reply of dispatch, one of its fixed texts, or exhausted_until of the vendor."""
    text = str(text or '')
    if any(j.get('err_class') == 'quota_exhausted' or j.get('error') == 'quota_exhausted' for j in _json_objs(text)):
        return True
    return any(m in text.lower() for m in QUOTA_EXHAUSTED_MARKERS) or _exhausted_until(vendor, now) is not None

def _taipei(ts):
    return time.strftime('%m/%d %H:%M', time.gmtime(int(ts) + 8 * 3600)) + ' Taipei'

def _quota_until(vendor, text, now):
    with contextlib.suppress(Exception):
        return _exhausted_until(vendor, now) or _vendors().resets_in(text, now=now) or _vendors().next_midnight_taipei(now)

BUILD_QUOTA_WAIT_S = 30 * 60        # wait only for a reset this near, else another vendor

def _repick_build(st, task, cfg, vendor, quota_ok, now, why='out of quota', cause='quota'):
    """The build ran out of quota: go on in the same work copy with another vendor that has quota and a matrix cell. None = wait."""
    if st.get('refresh_fix_crew'):              # the fix round after merging main keeps its builder: wait
        return None
    grade, lad = st.get('grade') or task.get('grade') or 'simple', _ladder(cfg)
    names = list(lad['vendors'])
    with contextlib.suppress(Exception):
        import model_matrix
        names += [v for v in model_matrix.matrix().get(grade) or {} if v not in names]
    for v in names:
        if v == vendor or not (quota_ok or {}).get(v) or not _can_work(v):
            continue
        a, m, effort, _ = _matrix_crew(grade, cfg, v, (lad['models'].get(v) or [None])[-1])
        if a != v:
            continue
        st['crew'] = [a, m]
        _note(st, 'matrix', f'build {cause or why}: {vendor} -> {a} {m or ""}'.strip(), now, cause=cause)
        st.update(pid=None, log=None)
        return _launch_build(st, task, cfg, now) or _act(st, 'advance', f'{vendor} {why}; build re-picked to {a} in the same worktree', cause=cause)

def _block(st, code, params, now, reason):
    """Quota or a goal blocks a running card: it keeps its step (resume_step), branch and work copy, gets blocked_by and goes back to the queue.
    Meanwhile it holds no slot, and no round or rescue is counted (docs/blocked-queue.md)."""
    from rules import blocked
    st['resume_step'] = st['step']
    blocked.mark(st, code, params, now)
    st.update(pid=None, log=None)
    save(st)
    return _act(st, 'wait', reason, cause='quota' if code == 'quota' else None)

def _enter_waiting_quota(st, vendor, text, now, model=None):
    now = int(now)
    until = _quota_until(vendor, text, now)
    _record(st, 'skipped', 'stopped: vendor out of quota', now)
    st['waiting_quota'] = {'vendor': vendor, 'since': now, 'until': int(until or now), **({'model': model} if model else {})}
    reason = text[:300] if model else f'waiting for {vendor} quota until {_taipei(st["waiting_quota"]["until"])}'
    _note(st, 'wait-quota', reason, now)
    return _block(st, 'quota', {'vendor': vendor, **({'model': model} if model else {})}, now, reason)

def _quota_recovered(vendor, since, quota_ok):
    """Has the vendor quota again? By quota_ok, as at a start, and with a reading of its main windows newer than since."""
    if not (quota_ok or {}).get(vendor):
        return False
    entry = next((a for a in (_roster() or {}).get('agents') or [] if isinstance(a, dict) and a.get('agent') == vendor), None)
    q = (entry or {}).get('quota') or {}
    ws = [w for w in q.get('windows') or [] if isinstance(w, dict) and w.get('group', 'main') != 'other' and not w.get('model')]
    times = [w.get('checked_at') or q.get('checked_at') for w in ws] or [q.get('checked_at')]
    return all(isinstance(t, (int, float)) and t > since for t in times)

ROOM = None    # set by scheduler.tick: callable(st) -> is a slot free for a blocked card? None = no limit
OUTSIDE = None  # set by it too: rules/outside.Outside (broken main, quiet hours, start rules); None = no check
FINISHING = ('deploy',)   # merged, only the end is left: goes on without waiting for a slot

def chain_step(qid, step, blocked):
    """Step of a card for its chain: a merged card that waits in a finishing step gives that step, not 'blocked'."""
    resume_step = (load(qid) or {}).get('resume_step') if step == blocked else None
    return resume_step if resume_step in FINISHING else step

def _outside(st, task):
    """Something outside that blocks the next step: (code, params, reason) or None. An error in the check does not block."""
    with contextlib.suppress(Exception):
        return OUTSIDE.hold(st, task) if OUTSIDE is not None and task is not None else None
    return None

def _flapped(st, task, cfg, now):
    """A blocked card comes back to a slot: too often within an hour, and it is parked with cause flapping (rules/flapping.py).
    Not checked when something outside sends it back in the same tick."""
    from rules import flapping
    if _outside(st, task) is None and (why := flapping.check(st, task, cfg or {}, now)):
        return park(st, why, now, cause='flapping')
    return None

def _goal_hold(task):
    """Goal switched off: (code, params, reason), else None. goal_budget when its budget did it, goal_off otherwise."""
    with contextlib.suppress(Exception):
        import goals
        if held := goals.hold(task or {}):
            why, p = held
            return ('goal_budget' if p.get('reason') == 'budget' else 'goal_off'), {'goal': p.get('goal')}, why
    return None

def _resume_or_wait_quota(st, quota_ok, now, task=None, cfg=None):
    """Before a model step (plan, build, review). Goal off: stop the step, mark goal_off or goal_budget. Blocked: when the reason is gone
    and a slot is free, clear it and return None (the caller starts resume_step again); else wait. A wait for quota never parks a card."""
    from rules import blocked
    g = _goal_hold(task)
    if g and (st.get('blocked_by') or {}).get('code') != g[0]:
        if st.get('pid') and _rc(st) is None and not stop(run_pid(st)):
            return _act(st, 'wait', f'{g[2]}; waiting for the running step to stop')
        st.get('blocked_by') or _record(st, 'skipped', f'stopped: {g[0]}', now)
        return _block(st, g[0], g[1], now, g[2])
    if not g and not st.get('blocked_by') and not st.get('waiting_quota') and not st.get('pid') and (o := _outside(st, task)):
        return _block(st, o[0], o[1], now, o[2])   # only before a start: a step that runs may finish
    cur = st.get('blocked_by') or ({'code': 'quota'} if st.get('waiting_quota') else None)   # old records have waiting_quota only
    if not isinstance(cur, dict):
        return None
    wq = st.get('waiting_quota') or {}
    if cur.get('code') == 'quota':
        ok = (not model_quota(task, cfg, _impl(st, task, cfg), now)[1]) if wq.get('model') and task is not None \
            else _quota_recovered(wq.get('vendor'), wq.get('since') or 0, quota_ok)
        why = f'waiting for {wq.get("vendor")} quota until {_taipei(wq.get("until") or now)}'
    elif cur.get('code') in ('goal_off', 'goal_budget'):
        ok, why = g is None, (g[2] if g else '')
    elif cur.get('code') == 'scope_held':        # who holds the path now? free: back to build
        if st['step'] != 'build' or st.get('pid'):   # moved on by a rescue or by hand: clear the mark, no more
            blocked.clear(st, now)
            st.pop('resume_step', None)
            return None
        if w := _widen_held(st, task or {}, cfg, now):
            return w
        ok, why = True, ''
    else:
        why = outside.still_out(st, task, cur.get('code'), now)
        ok = why is None
    if not ok:
        return _act(st, 'wait', why, cause='quota' if cur.get('code') == 'quota' else None)
    if ROOM is not None and st.get('resume_step') not in FINISHING and not ROOM(st):
        return _act(st, 'wait', f'{cur.get("code")} cleared; waiting for a free slot to resume at {st.get("resume_step") or st["step"]}')
    blocked.clear(st, now)
    st.pop('waiting_quota', None)
    st['step'] = st.pop('resume_step', None) or st['step']
    if st['step'] not in FINISHING and (p := _flapped(st, task, cfg, now)):      # those hold no slot that they could lose
        return p
    if cur.get('code') == 'main_red' and (p := outside.sync_main(st, now)):
        return p                                   # conflict while merging main in: parked
    if st['step'] == 'test' and not st.get('pid'):
        st['cpu_wait'] = int(now)                  # queue for a test slot again
    return None

# ---------- Climbing the ladder ----------
GRADES = ('simple', 'dev', 'heavy')

def _ladder(cfg):
    lad = cfg.get('ladder') or {}
    return {'models': lad.get('models', {'claude': ['sonnet', 'opus']}), 'vendors': lad.get('vendors', ['claude', 'codex']),
            'max_diff': lad.get('max_diff', {'simple': 200, 'dev': 400, 'heavy': 800})}

def _owner_pinned(st, task):
    c, by = owner_crew(task)
    return bool(((c.get('build') or c.get('impl') if isinstance(c, dict) else c) and by != 'scheduler') or (isinstance(ov := st.get('crew_override'), dict) and ov.get('by') != 'scheduler'))

def _up_within(st, task, cfg):
    """The owner chose the crew: climb within that vendor: effort in the model name, then a stronger model, then --effort. (dict, climbed?)."""
    import model_catalogue as mc
    ce, ov, (oc, ob) = st.get('crew_effort') or st.get('effort'), st.get('crew_override'), owner_crew(task)
    oc = (oc.get('build') or oc.get('impl') if isinstance(oc, dict) else oc) if ob != 'scheduler' else None
    agent, model = tuple(ov['crew'][:2]) if isinstance(ov, dict) and ov.get('by') != 'scheduler' and len(ov.get('crew') or []) >= 2 and not st.get('crew') and not oc else _impl(st, task, cfg)
    info, (base, suff) = (mc.resolve().get('vendors') or {}).get(agent) or {}, mc.split_effort(model) if isinstance(model, str) else (model, None)
    ev = lambda b: ((info.get('models') or {}).get(b) or {}).get('efforts') or info.get('efforts') or []
    es, order, bl = ev(base), _models_desc(agent, cfg), str(base or model or '').lower()
    nxt = order[r - 1] if (r := next((i for i, x in enumerate(order) if (xb := mc.split_effort(x)[0].lower()) and (xb in bl or bl in xb)), None) if bl else None) else None
    nm = (f'{base}-{es[es.index(suff) + 1]}' if suff and suff in es and es.index(suff) + 1 < len(es) else
          (f'{nxt}-{ev(nxt)[-1]}' if suff and not mc.split_effort(nxt)[1] and ev(nxt) else nxt) if nxt else model)
    i = es.index(ce) + 1 if ce in es else (es.index('high') if ce is None and 'high' in es else len(es) - (ce is None))
    ne = es[i] if nm == model and not suff and 0 <= i < len(es) else ce
    return {'crew': [agent, nm], **({'effort': ne} if ne else {})}, (nm, ne) != (model, ce)

def next_rung(st, task, cfg, kind='rounds', quota_ok=None):
    """The next rung, or None. kind='scope': only a higher grade. Else grade, stronger model, other vendor (not if the owner chose the crew)."""
    lad, done, pinned = _ladder(cfg), st.get('climbed') or [], _owner_pinned(st, task)
    up = GRADES[GRADES.index(g) + 1] if (g := st.get('grade') or task.get('grade') or 'simple') in GRADES[:-1] else None
    if 'grade' not in done and up and task.get('source') != 'api' and up in (cfg.get('live_grades') or ['simple']):
        return {'rung': 'grade', 'grade': up, **(_up_within(st, task, cfg)[0] if pinned else {'crew': list((cfg.get('crew_default') or {}).get(up) or _crew(task, cfg, st))})}
    if kind == 'scope': return None
    if pinned: return {'rung': 'model', **p[0]} if 'model' not in done and (p := _up_within(st, task, cfg))[1] else None
    agent, model = _impl(st, task, cfg)
    if 'model' not in done and model in (models := lad['models'].get(agent) or []) and models.index(model) + 1 < len(models): return {'rung': 'model', 'crew': [agent, models[models.index(model) + 1]]}
    return next(({'rung': 'vendor', 'crew': [v, (lad['models'].get(v) or [None])[-1]]} for v in lad['vendors'] if 'vendor' not in done and v != agent and (quota_ok is None or quota_ok.get(v))), None)

def _scope_paths(st, task, extra=False):
    """Paths a card may change: allowed_paths of the work list as it is now, plus those a climb added (allowed_extra; allowed in old records)."""
    seq = lambda v: [v] if isinstance(v, str) else list(v or [])
    got = seq(st.get('allowed_extra')) + seq(st.get('allowed')) if extra else seq((task.get('contract') or {}).get('allowed_paths')) + _scope_paths(st, task, True)
    return list(dict.fromkeys(got))

def climb(st, task, cfg, why, now=None, quota_ok=None, kind='rounds', fail=None, files=()):
    """Climb one rung and go on, or park when there is none. scope: a new contract (paths really changed, size limit of the new grade), checked
    again in the next tick. Else: round 1 again, in the same work copy, with the reason of the failure."""
    if st.get('refresh_fix'):                   # the fix round after merging main never climbs: park
        return park(st, 'refresh fix did not pass: ' + (why.splitlines() or [''])[0][:300], now)
    r, pinned = next_rung(st, task, cfg, kind, quota_ok), _owner_pinned(st, task)
    if not r:
        agent = _impl(st, task, cfg)[0]
        off = {*__import__('model_matrix').connections()[1], *(a.get('agent') for a in (_roster() or {}).get('agents') or [] if re.search('not signed in|沒有登入', str(a.get('why_not') or '')))}     # not installed / not signed in (a damaged sign-in shows only in why_not): no quota to wait for
        lack = [v for v in _ladder(cfg)['vendors'] if v != agent and v not in off and quota_ok is not None and not quota_ok.get(v)]
        if kind != 'scope' and not pinned and 'vendor' not in (st.get('climbed') or []) and lack:
            return park(st, f'{why}; ladder exhausted, and no quota to dispatch: {", ".join(lack)} (reset time: see dispatch who)',
                        now, cause='quota' if (real := failure_cause(why)[0]) == 'other' else real)
        return park(st, f'ladder exhausted ({", ".join(st.get("climbed") or []) or "no rung available"}): {why}', now)
    st.setdefault('climbed', []).append(r['rung'])
    st['crew'] = r['crew']
    st.update(crew_effort=r['effort']) if r.get('effort') else st.pop('crew_effort', None)
    st['crew_override'].update(crew=list(r['crew'])) if pinned and st.get('crew_override') else st.pop('crew_override', None)
    if r.get('grade'):
        st['grade'] = r['grade']
        if task.get('source') != 'heal':
            st['max_diff'] = max(st['max_diff'], _ladder(cfg)['max_diff'].get(r['grade'], 0))
        if files:                               # only what the climb adds; the contract is read each time
            st['allowed_extra'] = _scope_paths(st, task, True) + [f for f in files if f not in _scope_paths(st, task)]
            st.pop('allowed', None)
    keep_findings(st)                           # the next review is a full one again, but knows what the last one found (steps/review.py)
    st.update(round=1, blockers=None, refreshed=None)   # new code needs a new review
    _note(st, 'escalate', f'{r["rung"]} -> {r.get("grade") or "/".join(str(x) for x in r["crew"] if x)}: {why}', now)
    if st['grade'] == 'heavy' and not st.get('wt'):      # with a work copy it goes back to build, not to plan
        st['fail'] = (fail or why)[-4000:]
        _launch_plan(st, task, cfg, now)
    elif kind == 'scope':                       # stay in scope: checked against the new contract next tick
        save(st)
    else:
        st['fail'] = (fail or why)[-4000:]
        if held := _launch_build(st, task, cfg, now):
            return held
    return _act(st, 'escalate', f'{r["rung"]}: {why}')

def _brief():
    return importlib.import_module('brief')

# ---------- The log of steps (stages): advance notes the step at its start, and a line is added when it ends ----------
_CTX = {}                                       # id -> {step, log} at its start; not in the state file
LOG_STEPS = ('read', 'plan', 'build', 'test', 'review', 'verify', 'post', 'deploy')
NOTES_RE = re.compile(r'(備註|不擋合併|\bnotes?\b)', re.I)
BULLET_RE = re.compile(r'^\s*(?:[-*•]|\d+[.)、])\s+(.*\S)')
RAN_RE = re.compile(r'^Ran (\d+) tests? in ([\d.]+)s', re.M)
RESULT_RE = re.compile(r'^(OK\b.*|FAILED \(([^)]*)\))', re.M)

def _lines(text, n=3):
    return '\n'.join([l.strip() for l in str(text or '').splitlines() if l.strip()][-n:])

def review_notes(text):
    """Points under "notes", "does not block" or the Chinese headings in a review: at most 10, of 200 characters each."""
    out, on = [], False
    for line in (text or '').splitlines():
        m = BULLET_RE.match(line)
        if on and m:
            out.append(m.group(1)[:200])
        elif NOTES_RE.search(line) and not m and len(line.strip()) <= 40:
            on = True
        elif on and line.strip() and out:
            on = False
    return out[:10]

def test_summary(text):
    """unittest output -> '12 tests OK (3.1s)' or '12 tests FAILED (failures=1) (3.1s)'; else 'unknown'."""
    ran, res = RAN_RE.findall(text or ''), RESULT_RE.findall(text or '')
    if not ran or not res:
        return 'unknown'
    bad = [r[1] for r in res if r[1]]
    n, secs = sum(int(a) for a, _ in ran), sum(float(b) for _, b in ran)
    return f'{n} tests ' + (f'FAILED ({"; ".join(bad)})' if bad else 'OK') + f' ({secs:.1f}s)'

_MISS = object()

def _stage_detail(st, c, outcome, why):
    """(actor, summary, notes) for this step."""
    step, text = c['step'], _tail(c['log'], 400) if c['log'] else ''
    actor = ' '.join(x for x in (st.get('built_by') or []) if x) or 'scheduler'
    if ans := c.get('owner'):
        ok = ans.get('answer') == 'confirm'
        return 'owner', ('confirmed by the owner' if ok else f'rejected by the owner: {ans.get("reason") or "no reason given"}'), []
    if outcome == 'skipped':                    # stopped for lack of quota
        return (st.get('review_actor') or actor) if step == 'review' else actor, why, []
    if step == 'build':
        nums = _BUILD_NUMS.pop((st.get('id'), st.get('wt')), _MISS)
        if nums is _MISS:
            nums = _rgit(st, 'diff', '--numstat', f'{_base(st)}...avalon/{st["wt"]}') if st.get('wt') else None
        rows = [p for p in (l.split('\t') for l in (nums or '').splitlines()) if len(p) == 3]
        add, dele = (sum(int(p[i]) for p in rows if p[i].isdigit()) for i in (0, 1))
        head = f'{len(rows)} file(s), +{add} -{dele}' if nums is not None else 'diff unknown'
        return actor, _lines(head + '\n' + (why if outcome != 'ok' else _lines(_tail(c['log']), 2))), []
    if step in ('test', 'verify'):
        return 'scheduler', _lines(test_summary(text) + limit_text(st, '; ') + ('' if outcome == 'ok' else '\n' + why)), []
    if step == 'review':
        verdict = review_findings.parse(text)['verdict'] or 'none'
        notes = review_notes(text)
        pick = lambda keys: [l.strip() for l in text.splitlines() if outcome != 'ok' and l.strip().startswith(keys)]
        tail = f'\n{len(notes)} note(s) (non-blocking)' if notes else ''
        head = f'VERDICT: {verdict}{_skip_text(st)}'          # keep the verdict and every finding; long ones are cut
        groups = [g for g in (review_findings.finding_lines(text) if outcome != 'ok' else [], pick('白話原因')) if g] or [[l] for l in _lines(why, 2 - bool(tail)).splitlines()]
        groups = [sum(groups, [])] if tail and len(groups) > 1 else groups          # three lines at most
        room = max(40, (590 - len(head) - len(tail)) // max(1, sum(map(len, groups))) - 3)
        rest = '\n'.join(' | '.join(x if len(x) <= room else x[:room - 1] + '…' for x in g) for g in groups)
        return st.get('review_actor') or st.get('reviewed_by') or 'reviewer', head + (f'\n{rest}' if rest else '') + tail, notes
    if step == 'merge' and outcome == 'ok':
        return 'scheduler', f'merged at {st.get("merge_sha") or "unknown"}', []
    if step == 'deploy':
        return 'scheduler', _lines(('deployed; post-deploy checks passed' if outcome == 'ok' else 'not deployed or rolled back') + '\n' + why), []
    if step == 'done':
        return 'auto', time.strftime('closed automatically by the scheduler at %Y-%m-%d %H:%M', time.localtime(c['ended'])), []
    return (actor if step in ('read', 'plan') else 'scheduler'), _lines(why), []

def _record(st, outcome, why='', now=None):
    """Close the step that advance opened and add its line to stages. Nothing when none is open (a park from outside advance)."""
    c = _CTX.pop(st.get('id'), None)
    if not c:
        return
    stages = st.setdefault('stages', [])
    ended = int(now or time.time())
    started = max(stages[-1]['ended'], int(c.get('step_started') or 0)) if stages else int(st.get('step_started') or st.get('started') or ended)
    if ans := c.get('owner'):                  # the owner's step ended when he answered, not when we read it
        ended = max(started, min(ended, int(ans['ts'])))
    c['ended'] = ended
    if outcome == 'fail' and c['step'] == 'review' and review_findings.parse(_tail(c['log'], 400))['verdict'] in ('REJECT', 'ACCEPT_WITH_FOLLOWUPS'):
        outcome = 'reject'
    try:
        actor, summary, notes = _stage_detail(st, c, outcome, why or '')
    except Exception as e:                       # a broken log does not stop the card
        actor, summary, notes = 'scheduler', f'record error: {type(e).__name__}', []
    summary = test_sandbox.row_note(st, c, summary)
    row = {'step': 'confirm' if c['step'] == 'done' else c['step'], 'round': c.get('round') or st.get('round'), 'actor': actor,
           'started': started, 'ended': ended, 'seconds': max(0, ended - started), 'outcome': outcome,
           'summary': summary[:600], 'log': c['log']}
    if notes:
        row['notes'] = notes
    row.update(test_duration.limit_fields(st) if c['step'] in ('test', 'verify') else {})
    stages.append(row)
    observability.step(st, row)
    _emit_outcome(st, row, why)

STEP_OUTCOMES = 'step-outcomes.jsonl'          # one StepOutcome per step (schemas/step-outcome.jsonschema); no decision reads it
_RESULT = {'ok': 'ok', 'fail': 'fail', 'reject': 'fail', 'skipped': 'blocked'}

def _emit_outcome(st, row, why=''):
    """Add one line with outcome, actor and seconds from _record. If it cannot be written, the tick goes on."""
    try:
        out = row['outcome']
        cause = None if out == 'ok' else failure_cause(why, 'review_reject' if out == 'reject' else None)[0]
        cause = 'timeout' if cause in ('test_timeout', 'build_timeout') else cause     # the schema has no names for these two
        detail = '\n'.join([l.strip() for l in str(why or '').splitlines() if l.strip()][:3])[:300]   # only the first lines of the text
        rec = {'ts': row['ended'], 'card': st.get('id'), 'kind': st.get('kind') or 'change', 'step': row['step'], 'round': row['round'],
               'result': _RESULT.get(out, 'running'), 'cause': cause, 'detail': detail,
               'crew': row['actor'], 'elapsed_s': row['seconds'], 'evidence': row.get('log')}
        with open(os.path.join(state_dir(), STEP_OUTCOMES), 'a') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        pass

def _append_review_notes(st, now=None):
    """At the end: keep the notes of the reviews that did not block the merge in review-notes.jsonl. No card is opened for them."""
    rows = [{'ts': int(now or time.time()), 'card': st['id'], 'round': s.get('round'), 'reviewer': s.get('actor'),
             'notes': s['notes']} for s in st.get('stages') or [] if s.get('step') == 'review' and s.get('notes')]
    if rows:
        os.makedirs(paths.STATE, exist_ok=True)
        with open(os.path.join(paths.STATE, 'review-notes.jsonl'), 'a') as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + '\n' for r in rows)

def _finish_task(qid, summary, paused=None, result=None, stages=None, report=None, before=()):
    finish_or_keep(qid, summary=summary, paused=paused, result=result, stages=stages, report=report,
                   before=before, sent_back_dir=os.path.join(paths.STATE, 'quest-runs', 'sent-back'))

def _close(st, sub, event, summary, now=None, paused=None, already_closed=False, result=None, cause=None):
    summary = test_sandbox.noted(st, summary) if event == 'done' else summary
    _record(st, 'ok' if event == 'done' else 'fail', summary, now)
    if event == 'done' and (st.get('stages') or [{}])[-1].get('step') != 'confirm':
        _CTX[st['id']] = {'step': 'done', 'log': None}
        _record(st, 'ok', summary, now)
    with contextlib.suppress(Exception):
        _append_review_notes(st, now)
    with contextlib.suppress(Exception):        # parked or cancelled during a CI run: its temporary branch goes too
        _drop_branch(st)
    _note(st, event, summary, now, cause=cause)
    try:                                        # cost ledger, once at the end; an error does not matter
        import quest_ledger
        gi = {'goal_instructions': st['goal_instructions']} if st.get('goal_instructions') else None   # version used by the build
        st['ledger'] = quest_ledger.record_close(st['id'], st.get('started') or 0, now or time.time(), extra=gi)
    except Exception:
        st['ledger'] = None
    with contextlib.suppress(Exception):        # calibrate the estimates with the new ledger row
        import quest_k; quest_k.calibrate(now=now)
    observability.close(st, now)                # spans for the jobs and the card
    if not already_closed:
        _finish_task(st['id'], summary, paused=paused, result=result, report=st.get('report_path'),
                     stages=st.get('stages'), before=st.get('stages_before'))
    save(st)
    for other in {'done', 'parked'} - {sub}:   # closed again after a park: remove the old file, or dedupe would delete the new one
        with contextlib.suppress(FileNotFoundError):
            os.remove(_path(st['id'], (other,)))
    os.replace(_path(st['id']), _path(st['id'], (sub,)))

def _kind(task):
    k = pipelines.kind_of(task)             # kind can also be the kind of a job (write, review, ...): then it is a change
    return k if k in pipelines.PIPELINES else 'change'

def next_step(st, edge):
    """The step that edge leads to, from the pipeline of the card (default: change)."""
    return pipelines.next_step(st.get('kind') or 'change', st['step'], edge)

def park(st, reason, now=None, rollback=False, cause=None, board=None):
    """rollback=True: undone after a merge or deploy. The action carries rolled_back, and the tick stops the followers (chain_parked).
    A park in the middle of the post-merge step is a failure: the merge is undone, and the timers of the contract are removed."""
    if st.get('step') == 'post' and not rollback:
        st['post_timers'], st['step'] = _timers(st), 'post-stopped'
        return _undo_merge(st, f'{reason} during post-merge actions; run_once side effects cannot be undone', '', now)
    if (rollback or st.pop('undo_timers', False)) and (tm := _timers(st)):
        reason += '; ' + '; '.join(_pm().undo(tm))
    if st.get('id') not in _CTX and st.get('step_started') and st.get('step') not in ('parked', 'done', None):
        _CTX[st['id']] = {'step': st['step'], 'log': st.get('log') if st['step'] in LOG_STEPS else None,   # parked from outside advance:
                          'step_started': st.get('step_started'), 'round': st.get('round')}               # log the stopped step
    if offered := fix_note(st):                         # public edition: the command must fit into the 400 characters
        cause = cause or failure_cause(reason)[0]
        room = max(90, 370 - len(offered))
        cut = len(reason) if len(reason) <= room else max(reason.rfind(' ', 0, room), 0) or room
        reason = f'{reason[:cut].rstrip(" :;")} ({offered})' + (f'; {rest}' if (rest := reason[cut:].strip()) else '')
    clear_refresh_check(st); st['step'] = 'parked'      # also remove the work copy of a rerun on main
    drop_owner(st)                                      # drop an open question to the owner
    st.pop('refresh_fix_crew', None)                    # that fix round is over: the builder is free again
    _close(st, 'parked', 'park', f'parked at round {st["round"]}: {reason}', now, paused=board or reason, cause=cause)   # text for the board
    return dict(_act(st, 'park', board or reason, cause=cause), **({'rolled_back': True} if rollback else {}))

def _open_followups(st, now):
    if st.get('followups'):
        try:
            target = f'refs/remotes/{remote}/{_target(st)}' if (remote := _remote_mode(st)) else None
            reverted = _guard().read_reverted()['reverted'] if not remote and _repo(st) == MAIN else ()
            _submit_mod().after_merge(st, now, BACKLOG, lambda *args: _rgit(st, *args), target,
                                      lambda sha: _undone(sha, reverted), _note, _note_once)
        except Exception as e:
            _note_once(st, 'followup-failed', f'{type(e).__name__}: {str(e)[:300]}')

def done(st, now=None):
    _open_followups(st, now)
    ver, files = (st.get('merge_sha') or '')[:7], st.get('files') or []
    if not ver:
        ver = ((_rgit(st, 'rev-parse', '--short', main_ref(st)) or '').strip() or 'unknown') + ' (HEAD at close)'
    live = st['landed'] if st.get('landed') else f'merged in env {st["env"]}' if st.get('env') else 'deployed' if _deploys(st) else 'merged (no hub-web change, no deploy)'
    use = f'; usage: {json.dumps(st["remote_usage"], ensure_ascii=False)[:200]}' if st.get('remote_usage') else ''
    lad = f' (escalated: {", ".join(st["climbed"])})' if st.get('climbed') else ''
    fb = 'same-vendor review; ' if st.get('review_fallback') == 'same-vendor' else ''
    if fb and st.get('review_same_model_session'):
        fb += 'fresh session with the same model; '
    summary = fb + _tests_delta(st) + _relaxed_note(st, files) + f'scheduler: {live} at {ver} after {st["round"]} round(s){lad}{use}; files: {", ".join(shown(f, False) for f in files)}'
    st['step'] = 'done'
    _close(st, 'done', 'done', summary, now, result=st.get('result'))
    with contextlib.suppress(Exception):         # same-vendor review: another one later; errors do not matter
        __import__('recheck').enqueue(st, now)
    _engine_refresh(st, now)
    return _act(st, 'close', summary)

ENGINE_TOOL = 'engine_release'

def _engine_refresh(st, now=None):
    """A closed card changed engine files (engine-files.json): export the engine again. A failure is only logged."""
    try:
        if not (st.get('pre_merge') and st.get('merge_sha')) or _repo(st) != MAIN:
            return
        er = __import__(ENGINE_TOOL)                 # imported by name: not part of the engine itself
        out = _rgit(st, 'diff', '--name-only', '-z', st['pre_merge'], st['merge_sha'])
        cfg = er.load_config()
        pats = cfg['files'] + ['orchestration/engine-files.json']
        if any(fnmatch.fnmatch(f, g) for f in (out or '').split('\0') if f for g in pats):
            er.export(MAIN, cfg)
    except Exception as e:
        with contextlib.suppress(Exception):
            _log_action(st.get('id', ''), 'engine-export-failed', f'{type(e).__name__}: {e}', now)

# ---------- The steps: each returns an action, or None while it runs ----------
_BUILD_NUMS = {}

test_estimate, limit_text = test_duration.safe_estimate, test_duration.limit_text   # seconds (None = no data); limit for the board
_test_poll_s = lambda st: test_duration.poll_s(st, TEST_S)   # noqa: E731  the watchdog = the limit of this run
def _harness_cmd(st, cmd, wt=None, tag=''):
    wt = wt or _wt_path(st)                          # a run.sh that links out of the work copy is not read here: it fails inside the sandbox
    return test_duration.harness(cmd, wt, lambda: state_dir('harness', st['id'] + tag)) if test_sandbox.own_file(wt, 'tests/run.sh') else cmd

def _deploy_tests(st, cfg, now, head):
    """Full suite on main before deploy.sh, in a CPU slot with the deploy rank (pipeline mode deploy-tests) and under the
    test watchdog, not the deploy timeout. The card holds the deploy lock and, while it runs, blocks merges (_verifying_other),
    so the tree it passes is the tree deploy.sh gets. Once per HEAD tree (full_verified)."""
    def go(slot):
        cwd, err = main_copy(st, main_ref(st))
        if err:                                          # "deploy failed (timeout)": rescue.py resumes such a card at deploy
            return copy_failed(st, err, now, lambda why: park(st, f'deploy failed (timeout): environment problem, {why}; nothing was restarted', now, cause='timeout'))
        st.update(deploy_phase='tests', full_verified=head)
        launch(st, main_cmd(st), cwd=cwd, now=now, slot=slot, full=True)
        _note(st, 'deploy-tests', head[:12], now)
        save(st)
        return _act(st, 'deploy', 'no full-suite pass on main for this tree; running the full suite before deploy.sh (outside its timeout)')
    return _with_cpu(st, cfg, now, go, mode='tests')

def _deploy_tests_done(st, now):
    if (rc := poll(st, _test_poll_s(st), now)) is None:
        return None
    drop_main_copy(st)
    st.pop('deploy_phase', None)
    if rc != 0:                                          # same outcome as deploy.sh's own suite failing: not deployed, nothing restarted
        st.pop('full_verified', None)                    # resumed at deploy: run it again in the slot, not inside deploy.sh
        return park(st, f'NOT DEPLOYED: full suite on main failed before deploy ({rc}); nothing was restarted: {_tail(st["log"], 10)[-300:]}', now)
    st.update(pid=None, main_tree=test_loops.main_pass(st, _repo(st), True))
    _note(st, 'deploy-tests-ok', (st['main_tree'] or ['?'])[0][:12], now)
    save(st)
    return _act(st, 'deploy', 'full suite passed on main; deploy.sh next')

# ---------- heavy cards: plan (strongest model, read-only) creates a chain of child cards and starts none; children waits without a slot until all
# are closed; final checks the whole. If it fails: one more child card and back to children, at most twice ----------
PLAN_RE = re.compile(r'PLAN_BEGIN\s*(.*?)\s*PLAN_END', re.S)
PLAN_GRADES, PLAN_MAX_CARDS = ('simple', 'dev'), 8
STUCK_SAME, STUCK_PINGPONG = 4, 6               # same action 4 times, or two tools taking turns 6 times

def stuck(st):
    """Is a heavy card stuck? Reason when the same (step, event) came 4 times or two tools took turns more than 6 times, else None."""
    hist = st.get('history') or []
    for (step, ev), n in collections.Counter((e.get('step'), e.get('event')) for e in hist).items():
        if n >= STUCK_SAME:
            return f'same action repeated {n} times ({step}/{ev})'
    agents = [e['agent'] for e in hist if e.get('agent')]
    flips = sum(a != b for a, b in zip(agents, agents[1:]))
    return f'two agents went back and forth {flips} times (> {STUCK_PINGPONG})' if flips > STUCK_PINGPONG else None

def _plan_limit(cfg):
    return int((cfg.get('timeouts_min') or {}).get('heavy_plan', 30)) * 60

def plan_prompt(task, st, cfg):
    c, lim = task.get('contract') or {}, _ladder(cfg)['max_diff']
    lines = [f'你是 QUEST {task["id"]} 的規劃者(排程器派工,只讀;不要改任何檔案、不要開工)。',
             *([API_DATA] if task.get('source') == 'api' else []),
             f'任務:{_q(task, task.get("title"))}', _q(task, task.get('note')),
             *([f'說明:{_q(task, task.get("brief"))}'] if task.get('source') == 'api' else []), '', '父卡合約:',
             f'- done_when:{_q(task, c.get("done_when"))}', f'- allowed_paths:{json.dumps(c.get("allowed_paths"), ensure_ascii=False)}',
             f'- verify:{c.get("verify")}', f'- not_doing:{c.get("not_doing") or "(無)"}', '',
             f'把它拆成一條依序執行的 chain,{PLAN_MAX_CARDS} 張以內。每張子卡的 grade 只能是 simple 或 dev,不准 heavy;'
             '每張要能獨立完成、合併後主線仍可測試;前一張合併後下一張才開工。每張必須有完整合約:',
             '- title、note(可省)、grade、done_when(他會在哪裡看到什麼)、allowed_paths(檔案或目錄清單,相對於 repo 根目錄)、'
             f'verify(怎麼驗證)、max_diff_lines(程式行數上限;simple <= {lim.get("simple")}、dev <= {lim.get("dev")};tests/ 不計)。',
             '不要把禁區(policies/、policy.json、skills/vault/、AGENTS*.md、CLAUDE.md、.claude/ 等)放進 allowed_paths。', '',
             language.child_brief_line(language.work_language(task), language.interface_language()),
             '輸出格式:最後輸出一個 JSON 區塊,前後各一行標記,其餘文字隨意(標記之間只能放 JSON):',
             'PLAN_BEGIN',
             '{"cards": [{"title": "...", "grade": "simple", "done_when": "...", "allowed_paths": ["..."], "verify": "...", "max_diff_lines": 100, "note": "...",'
             ' "brief": {"what": "...", "why": "...", "steps": ["..."], "see": ["..."], "scope": "..."}}]}',
             'PLAN_END']
    if st.get('fail'):
        lines += ['', f'這是第 {st["round"]} 次規劃。上一次沒過的原因:', st['fail']]
    body = '\n'.join(lines) + '\n'
    return safe_title(task['id'], f'QUEST {task["id"]} plan', body) + '\n' + body

def _launch_plan(st, task, cfg, now=None, crew=None):
    agent, model = st['plan_by'] = list(crew or _crew(task, cfg, st))
    cmd = [DISPATCH, 'ask', agent, '--from', 'scheduler', '--mode', 'read', '--kind', 'plan', '--request', st['id'],
           *(['--model', model] if model else []), *_effort(st), '--dir', _repo(st), '--timeout', str(_plan_limit(cfg)), '--title-stdin', '--', '-']
    if st['step'] != 'plan':                    # from read, or a climb before there was a work copy
        st['step'] = next_step(st, 'heavy')
    launch(st, cmd, plan_prompt(task, st, cfg), now=now)
    _note(st, 'plan-launch', f'{agent} {model}', now, agent=agent)
    save(st)

def parse_plan(text, task, cfg):
    """Text of the planner -> (child cards, None) or (None, reason). Only contracts that can start: grade simple or dev, done_when, verify and
    allowed_paths present, size within the limit of the grade, no locked path, no '..' and no absolute path."""
    blocks = PLAN_RE.findall(text or '')
    if not blocks:
        return None, 'no PLAN_BEGIN ... PLAN_END block in the planner output'
    raw = re.sub(r'^```\w*\s*|\s*```$', '', blocks[-1].strip())
    try:
        data = json.loads(raw)
    except ValueError as e:
        return None, f'plan is not valid JSON: {e}'
    cards = data.get('cards') if isinstance(data, dict) else data
    if not isinstance(cards, list) or not 1 <= len(cards) <= PLAN_MAX_CARDS:
        return None, f'plan must be a list of 1..{PLAN_MAX_CARDS} cards'
    lim, errs = _ladder(cfg)['max_diff'], []
    for i, c in enumerate(cards, 1):
        if not isinstance(c, dict):
            errs.append(f'card {i}: not an object')
            continue
        bad = [k for k in ('title', 'done_when', 'verify') if not (isinstance(c.get(k), str) and c[k].strip())]
        paths, n, g = c.get('allowed_paths'), c.get('max_diff_lines'), c.get('grade')
        if bad:
            errs.append(f'card {i}: missing {", ".join(bad)}')
        if g not in PLAN_GRADES:
            errs.append(f'card {i}: grade must be one of {"/".join(PLAN_GRADES)} (got {g!r})')
        if not (isinstance(paths, list) and paths and all(isinstance(x, str) and x.strip() for x in paths)):
            errs.append(f'card {i}: allowed_paths must be a non-empty list of strings')
        else:
            for x in paths:
                x = x.strip()
                if x.startswith('/') or '..' in x.split('/'):
                    errs.append(f'card {i}: path {x!r} must be relative inside the repo')
            for f, why in _locked([x.strip() for x in paths], load(task['id']), task):      # a hook only when the parent names it
                errs.append(f'card {i}: {f} is in a locked area ({why})')
        if not (isinstance(n, int) and not isinstance(n, bool) and n > 0) or (g in lim and n > lim[g]):
            errs.append(f'card {i}: max_diff_lines must be an integer 1..{lim.get(g)} for grade {g}')
    return (None, '; '.join(errs)[:1500]) if errs else (cards, None)

def write_children(task, cards, now=None):
    """Write the child cards to the list of cards (locked): a chain in order; priority, source, project and goal from the parent; fixed ids."""
    import nightly
    from quest_requests import inherited
    path, chain = BACKLOG or nightly.BACKLOG, f'plan-{task["id"]}'
    with open(f'{path}.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        d = backlog_with(path, task)
        tasks = d.setdefault('tasks', [])
        parent = next((t for t in tasks if t.get('id') == task['id']), None)
        if parent is None:
            raise ValueError(f'parent card {task["id"]} is not in the Backlog')
        if parent.get('children'):               # written before, but the state was not saved: use them again
            return list(parent['children'])
        have, ids, prev = {t.get('id') for t in tasks}, [], None
        b = _brief()
        pb = b.normalize(parent.get('brief'))   # a child without a brief gets the one of the parent
        for i, c in enumerate(cards):
            cid = hashlib.sha1(f'{task["id"]}{":%s" % parent["sent_back"] if parent.get("sent_back") else ""}:{i}'.encode()).hexdigest()[:8]
            if cid in have:
                raise ValueError(f'child id {cid} already exists')
            contract = {'done_when': c['done_when'].strip(), 'allowed_paths': [x.strip() for x in c['allowed_paths']],
                        'verify': c['verify'].strip(), 'max_diff_lines': c['max_diff_lines']}
            if isinstance(c.get('not_doing'), str) and c['not_doing'].strip():
                contract['not_doing'] = c['not_doing'].strip()
            tasks.append({'id': cid, 'title': c['title'].strip()[:200],
                          'note': (str(c.get('note') or '').strip() + f'\n\nPlanned by the scheduler from heavy QUEST {task["id"]} (step {i + 1}/{len(cards)}).').strip(),
                          'agent': 'hub', 'status': 'todo', 'run_as': None, 'kind': 'write', 'added': int(now or time.time()),
                          'added_by': 'scheduler:plan', 'source': parent.get('source') or 'system',
                          'priority': parent.get('priority') or 'P2', 'grade': c['grade'], 'chain': chain,
                          'after': [prev] if prev else [], 'parent': task['id'], 'contract': contract, **inherited(parent)})
            cb = b.normalize(c.get('brief'))
            if cb is None and pb:
                tag = f'（第 {i + 1}/{len(cards)} 步）'   # shorten first: the whole must stay within 200
                cb = b.normalize(dict(pb, what=pb['what'][:b.TEXT['what'] - len(tag)].rstrip() + tag))
            if cb:
                tasks[-1]['brief'] = cb
            ids.append(cid)
            prev = cid
        parent['children'] = ids
        nightly.wjson(path, d)
        return ids

def _step_plan(st, task, cfg, quota_ok, now):
    if w := _resume_or_wait_quota(st, quota_ok, now, task, cfg):
        return w
    if not st.get('pid'):
        _launch_plan(st, task, cfg, now)
        return _act(st, 'advance', 'plan relaunched')
    if (rc := poll(st, _plan_limit(cfg) + GRACE_S, now)) is None:
        return None
    if (new := gone_crew(st, rc, st.get('plan_by'), now)) and new[1]:
        _launch_plan(st, task, cfg, now, new)
        return _act(st, 'advance', f'model gone; plan runs again with {" ".join(new)}')
    err = f'planner {"timed out" if rc == "timeout" else f"exited {rc}"}' if rc != 0 else None
    cards = ids = None
    if not err:
        cards, err = parse_plan(_tail(st['log'], 4000), task, cfg)
    if rc not in (0, 'timeout') and is_quota_exhausted(tail := _tail(st['log'], 400), (vendor := _crew(task, cfg, st)[0]), now):
        return _enter_waiting_quota(st, vendor, tail, now)
    if not err:
        try:
            ids = write_children(task, cards, now)
        except Exception as e:                   # counts as a failed plan; stuck() ends endless retries
            err = f'could not write child cards: {type(e).__name__}: {e}'
    if err:
        st['fail'] = err[-1500:]
        _note(st, 'plan-fail', err, now)
        why = stuck(st)
        if why:
            return park(st, f'heavy plan stuck ({why}); last problem: {err}', now)
        st['round'] += 1
        _launch_plan(st, task, cfg, now)
        return _act(st, 'retry', f'plan attempt {st["round"]}: {err.splitlines()[0][:200]}', err)
    st.update(step=next_step(st, 'ok'), pid=None, children=ids, fail=None)
    _note(st, 'planned', ', '.join(ids), now)
    save(st)
    return _act(st, 'advance', f'planned {len(ids)} child card(s) in chain plan-{task["id"]}: {", ".join(ids)}')

def _step_children(st, task, cfg, quota_ok, now):
    """Wait for the child cards: all closed = go on; one parked or missing = park the parent. Reads only the work list and holds no slot."""
    import nightly
    by = {t.get('id'): t for t in (nightly.rjson(BACKLOG or nightly.BACKLOG) or {}).get('tasks', [])}
    kids = st.get('children') or []
    gone = [k for k in kids if k not in by]
    if gone or not kids: return park(st, f'child card(s) missing from the Backlog: {", ".join(gone) or "(none planned)"}', now)
    for k in kids:
        if by[k].get('closed_as') == 'cancelled': return park(st, f'child cancelled: {k}', now)   # done, but not finished
        if by[k].get('status') == 'paused' and not owner_wait.reason(paths.STATE, k):
            return park(st, f'child {k} was parked: {str(by[k].get("paused_reason") or "")[:300]}', now)
    if all(by[k].get('status') == 'done' for k in kids):    # all closed: check the whole before closing
        st.update(step=next_step(st, 'ok'), pid=None, log=None, final_mode='cmd' if _final_cmd(st, task) else 'review')   # tells which slot it needs
        _note(st, 'final-start', f'{len(kids)} child card(s) closed', now)
        save(st)
        return _act(st, 'advance', f'all {len(kids)} child card(s) closed; overall check next')
    return None

FINAL_FIX_MAX = 2                                # fix cards per mothership; the third failure parks it

def _final_cmd(st, task):
    """Commands for the check: the .py and .sh files that verify names and the repository has. None: a read-only review instead."""
    repo, out = _repo(st), []
    for tok in re.findall(r'[\w./-]+\.(?:py|sh)\b', str((task.get('contract') or {}).get('verify') or '')):
        if '..' not in tok.split('/') and os.path.isfile(os.path.join(repo, tok)) and tok not in out and _rgit(st, 'cat-file', '-e', f'{main_ref(st)}:{tok}') is not None:
            out.append(tok)
    return ' && '.join(f'{"python3" if t.endswith(".py") else "bash"} {shlex.quote(t)}' for t in out) or None

def final_prompt(task, kids):
    c = task.get('contract') or {}
    rows = '\n'.join(f'- {k.get("id")} {k.get("title") or ""}: {str(k.get("summary") or "")[:300]}' for k in kids)
    body = language.prompts(language.work_language(task))['final'].format(id=task['id'], title=task.get('title') or '', done=c.get('done_when'), kids=rows)
    return safe_title(task['id'], f'QUEST {task["id"]} final', body) + '\n' + body

def _launch_final(st, task, cfg, quota_ok, kids, now, slot=None):
    """Check the whole on the newest main (slot = test slot), or by a read-only review when verify names no script. Text, None = no reviewer, or
    an action = no copy of main to run in."""
    cmd = _final_cmd(st, task)
    if cmd:
        st['final_mode'] = 'cmd'
        cwd, err = main_copy(st, main_ref(st))
        if err:
            return copy_failed(st, err, now, lambda why: park(st, f'overall check not started: environment problem, {why}', now, cause='timeout'))
        launch(st, ['bash', '-c', cmd], cwd=cwd, now=now, slot=slot)
        return cmd
    who = _reviewer(st, quota_ok, task, cfg, now)
    if who is None:
        return None
    st['final_mode'], st['reviewed_by'], st['review_actor'] = 'review', who[0], ' '.join(w for w in who if not w.startswith('--'))
    launch(st, [DISPATCH, 'ask', *who, '--from', 'scheduler', '--mode', 'read', '--kind', 'review', '--request', st['id'],
                '--work-language', language.work_language(task),
                '--dir', _repo(st), '--timeout', str(REVIEW_S - GRACE_S), '--title-stdin', '--', '-'],
           final_prompt(task, kids), now=now)
    return 'review by ' + who[0]

def write_fix_child(task, why, n, cfg, now=None):
    """The check of the whole failed: add one more child card (parent and fix_of = the mothership). Returns its id."""
    import nightly
    path, c = BACKLOG or nightly.BACKLOG, task.get('contract') or {}
    with open(f'{path}.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        d = backlog_with(path, task)
        tasks = d.setdefault('tasks', [])
        mom = next((t for t in tasks if t.get('id') == task['id']), None)
        if mom is None:
            raise ValueError(f'mother card {task["id"]} is not in the Backlog')
        from quest_requests import child_card, child_id   # Backlog shape shared with the replacement child
        cid = child_id(task['id'], 'fix', n)
        if cid not in (mom.get('children') or []):
            by = {t.get('id'): t for t in tasks}
            paths = []
            for k in mom.get('children') or []:
                paths += [p for p in ((by.get(k) or {}).get('contract') or {}).get('allowed_paths') or [] if p not in paths]
            tasks.append(child_card(mom, cid, f'Fix overall check of {task.get("title") or task["id"]}',
                          f'Overall check of mother QUEST {task["id"]} failed (fix {n}/{FINAL_FIX_MAX}).', now, 'scheduler:final',
                          fix_of=task['id'],
                          contract={'done_when': f'整體驗收沒過的原因:{why}\n母卡的 done_when:{c.get("done_when")}',
                                       'allowed_paths': paths or list(c.get('allowed_paths') or []),
                                       'verify': c.get('verify') or "the project's test command passes",
                                       'max_diff_lines': _ladder(cfg)['max_diff'].get('dev') or 200},
                          brief={'what': '整體驗收沒過,補修這一項', 'why': '子卡都合併了,但合起來還沒達成母卡要的結果',
                                    'steps': ['看驗收沒過的原因', '在原本子卡改過的範圍內補修', '重跑檢查'],
                                    'see': ['母卡重新整體驗收並通過'], 'scope': '只修這次沒過的地方'}))
            mom['children'] = list(mom.get('children') or []) + [cid]
            nightly.wjson(path, d)
        return cid

def _model_slot_wait(st, task, cfg, by):
    """A check by review needs a free slot (steps.review.live_full): the reason to wait, or None."""
    return f'overall check: waiting for a model slot ({full} in use)' if (full := live_full(st, task, cfg, by)) else None

def _step_final(st, task, cfg, quota_ok, now):
    """Check of the whole, after other tests on main (_verifying_other). Passed: close. Failed: a fix card and back to children; third time: park."""
    import nightly
    by = {t.get('id'): t for t in (nightly.rjson(BACKLOG or nightly.BACKLOG) or {}).get('tasks', [])}
    kids = st.get('children') or []
    if not st.get('pid'):
        if other := _verifying_other(st):
            return _act(st, 'wait', f'waiting for {other} to finish verifying on main before the overall check')
        go = lambda slot=None: _launch_final(st, task, cfg, quota_ok, [by.get(k) or {'id': k} for k in kids], now, slot)
        if _final_cmd(st, task):                 # by command: needs a test slot, first come, first served
            what = _with_cpu(st, cfg, now, go, mode='cmd')
        elif why := _model_slot_wait(st, task, cfg, by):     # by review: its slot is already counted while it waits
            return _act(st, 'wait', why)
        else:
            what = go()
        if isinstance(what, dict):
            return what
        if what is None:
            return _act(st, 'wait', 'overall check: waiting for a reviewer with quota')
        _note(st, 'final-launch', what, now)
        save(st)
        return _act(st, 'advance', f'overall check started: {what}')
    review = st.get('final_mode') == 'review'
    rc = _poll_review(st, cfg, now) if review else poll(st, TEST_S, now)
    if rc is None:
        return None
    drop_main_copy(st)
    text = _review_text(st, cfg, rc) if review else _tail(st['log'], 400)
    if review:
        verdict = review_findings.parse(text, rc)['verdict']
        if not verdict:                            # no verdict is not a failure: start it again, stuck() ends it
            if not (gone := gone_crew(st, rc, (st.get('review_actor') or '').split(), now)) and (c := review_cooldown.record_no_verdict(st.get('reviewed_by'), cfg, now)):   # cooldown
                _note(st, 'review-cooldown', f'{st.get("reviewed_by")} {c}', now, cause='reviewer_failure')
            st.update(pid=None, log=None)
            gone or _note(st, 'final-retry', f'review gave no verdict ({rc})', now)
            if why := stuck(st):
                return park(st, f'overall check stuck ({why})', now)
            save(st)
            return _act(st, 'wait', 'overall check review gave no verdict; relaunching')
        ok = verdict in review_findings.ACCEPTS
        why = next((l[8:].strip() for l in review_findings.finding_lines(text) if l.startswith('BLOCKER:')), 'review REJECT')
    else:
        ok = rc == 0
        why = 'checks on main ' + check_failure(rc, _tail(st['log'], ALL_LINES))
    st.update(pid=None, log=None)
    if ok:
        _note(st, 'final-ok', st.get('final_mode') or '', now)
        st['step'] = 'done'
        summary = f'scheduler: heavy plan finished; overall check passed; all {len(kids)} child card(s) closed: {", ".join(kids)}'
        _close(st, 'done', 'done', summary, now)
        return _act(st, 'close', summary)
    why = why.splitlines()[0][:300]
    _note(st, 'final-fail', why, now)
    fails = st.setdefault('final_fails', [])
    fails.append(why)
    if len(fails) > FINAL_FIX_MAX:
        return park(st, 'overall check failed 3 times: ' + ' | '.join(f'{i}) {w}' for i, w in enumerate(fails, 1)), now)
    cid = write_fix_child(task, why, len(fails), cfg, now)
    st.update(step=next_step(st, 'fix'), children=kids + [cid] if cid not in kids else kids)
    save(st)
    return _act(st, 'advance', f'overall check failed ({why[:120]}); fix child {cid} added ({len(fails)}/{FINAL_FIX_MAX})')

def advance(st, task, cfg, quota_ok=None, now=None):
    """Move one card by one step. Returns the action, or None while it still runs."""
    now = now or time.time()
    if task.get('source') == 'heal' and task.get('status') == 'done' and st['step'] in (*PRE_MERGE, 'done'):
        if st.get('pid') and _rc(st) is None and not stop(run_pid(st)):
            return _act(st, 'wait', 'waiting for the closed fix card to stop')
        st['step'] = 'done'
        summary = task.get('summary') or 'fix card already closed'
        _close(st, 'done', 'done', summary, now, already_closed=True)
        return _act(st, 'close', summary)
    if gone := _project_gone(st, now):
        return gone
    if st.get('ci_branch') and st.get('blocked_by'):     # stopped during a CI run; what cannot be deleted now is left to sweep_ci
        with contextlib.suppress(Exception):
            _drop_branch(st)
        st.pop('ci_branch', None)
    if (w := _chain_wait(st, now)) is not None:      # stopped because the predecessor was undone
        return (w.get('action') == 'advance' and _flapped(st, task, cfg, now)) or w
    step = owner_wait.step(st)
    kind = st.get('kind') or 'change'           # by (kind, step) first: plan of a plan card is not the plan of a mothership
    fn = KIND_STEPS.get((kind, step)) or (STEPS.get(step) if kind == 'change' or step in pipelines.PIPELINES[kind]['steps'] else None)
    st.update(contract_timeout_s=ct) if (ct := (task.get('contract') or {}).get('verify_timeout_s')) is not None else st.pop('contract_timeout_s', None)
    _CTX[st['id']] = {'step': step, 'log': st.get('log') if step in LOG_STEPS else None, 'step_started': st.get('step_started'), 'round': st.get('round'), 'run': st.get('sandbox_run')}
    if step in pipelines.OWNER_WAITS:
        if (ans := owner_wait._answer(st['id'])) and isinstance(ans.get('ts'), (int, float)):   # the answer counts for the owner, at his time
            _CTX[st['id']]['owner'] = ans
        a = owner_wait.advance(st, task, now, fn)
    elif st.get('pid') and (why := test_sandbox.not_run(st)):   # nothing ran: no round, not back to the builder, no merge undone
        a = park(st, f'tests not run, refused by the sandbox: {why}', now, cause='guard')
    else:
        a = fn(st, task, cfg, quota_ok, now) if fn else park(st, f'unknown step {st["step"]}', now)
    if st['id'] in _CTX and a and (a.get('action') in ('retry', 'escalate', 'merge') or st['step'] != step):
        _record(st, 'ok' if a['action'] in ('advance', 'merge') or st.get('cpu_wait') else 'fail', a.get('reason') or '', now)
        save(st)
    _CTX.pop(st['id'], None)
    if a and st['step'] != step and st['step'] in pipelines.OWNER_WAITS:
        return owner_wait.park(st, task, now)
    return a

def advance_all(tasks_by_id, cfg, quota_ok=None, now=None):
    """Move all running cards. An error parks that card and does not stop the others. Returns the actions."""
    with contextlib.suppress(Exception):        # the first check of the new settings; a problem is logged once
        config_warnings(cfg, now)
    with contextlib.suppress(Exception):
        sweep_ci(now)
    blocked, began = set(), time.monotonic()
    with contextlib.suppress(OSError):          # left over from a crash while a card was moved
        dedupe_done_parked(now)
    acts = finish_kept(tasks_by_id)             # closed earlier: the tick reads the list again
    owner_wait.resume_answered()
    runs = [st for qid in active() if (st := load(qid))]
    # Cards after their merge come first: if one is undone, its followers must not merge before the tick has stopped them
    runs.sort(key=lambda st: (st['step'] not in ('verify', 'post', 'deploy'), st.get('cpu_wait') or float('inf')))   # first come, first served
    for st in runs:
        qid, at = st['id'], now and now + int((time.monotonic() - began) // 5 * 5)     # a slow push of a card before it takes nothing off its time limit
        if not (st := load(qid)):                # parked in this tick by the failed deploy of another card
            continue
        if (qid in blocked and st['step'] in PRE_MERGE) or (qid not in tasks_by_id and not card_gone(qid)):
            continue
        task, was_waiting = tasks_by_id.get(qid), owner_wait.step(st) in (*pipelines.OWNER_WAITS, 'owner')
        try:
            a = park(st, 'card no longer in backlog', now) if task is None else advance(st, task, cfg, quota_ok, at)
        except Exception as e:                  # one broken card must not stop the tick
            why = f'runner error at {st.get("step")}: {type(e).__name__}: {e}'
            if isinstance(e, OSError) and (was_waiting or owner_wait.step(st) in pipelines.OWNER_WAITS):
                _CTX.pop(qid, None)
                a = _act(st, 'wait', why)        # both the run record and any answer survive a failed state write
            else:
                a = landing_error(st, why, now) or park(st, why, now)
        cpu_queue.settle(qid)                   # left the step or took the slot: out of the CPU line
        if a:
            acts.append(a)
            for r in rolled_back(a):              # undone in this tick: the followers of these cards do not move now
                blocked.update(_descendants(r, tasks_by_id))
    return acts

# ---------- Steps in steps/ (docs/quest-kinds.md says which is where) ----------
from steps.read_remote import _step_read, _epoch, _remote_stage, _str_list, _step_remote  # noqa: E402  so that qr._step_read still works
from steps.build import build_prompt, build_timed_out, gone_crew, DISPATCH_TIMEOUT_RE, _step_build  # noqa: E402
from steps.scope import SCOPE_WIDEN_MAX, locked_files, unnamed_hooks, _branch_unchanged, _widen_card, _widen_scope, _REVIEW_CITATION, _cited_files, _needs_scope, _step_scope, _widen_held  # noqa: E402
from steps.test import QUICK_TEST, main_cmd, runs_whole, _branch_test_cmd, _drop_branch, _launch_tests, TT_WAIT_S, _psi_cpu, suite_timed_out, sweep_ci, TT_TEXT, tt_pending, check_failure, _step_test  # noqa: E402
from steps.review import _models_desc, _same_vendor_model, _review_vendors, _family, _ranked, _review_levels, _rank_of, review_basis, review_chain, _reviewer, _launch_review  # noqa: E402
from steps.review import keep_findings, since_full_review, NAMES, SHOW, one_line, shown, storable, literal, name_status, line_counts, _review_diff  # noqa: E402
from steps.review import _step_review, OWNER_CHOICES, owner_file, answer_owner, drop_owner, live_full, _owner_why, _step_owner, _skip_text, _poll_review, _review_text, _review_silent, _reviewer_failed  # noqa: E402
from steps.merge_verify import _verifying_other, _refresh, _remote_mode, _push, _step_landing, _step_merge, _merge_with_slot, _verify_run, _clear_verify, _step_verify, landing_error  # noqa: E402
from steps.merge_verify import FAIL_RE, QUARANTINE, failed_tests, backlog_with, card_gone, finish_or_keep, finish_kept, _own_tests, quarantined, quarantine, _blocking, open_test_card, fix_note  # noqa: E402
from steps.merge_verify import _detached_wt, main_copy, drop_main_copy, copy_failed, _refresh_timed_out, _refresh_failed, clear_refresh_check, _refresh_check  # noqa: E402
from steps.post_confirm import _undo_merge, _wt_git, _restore_branch, _find_revert, _keep_reverted_branch, _redo_reverted, redo_pending, redo_resolved, _pm, _step_post  # noqa: E402
from steps.post_confirm import VISUAL_WAIT, _merged_files, _confirm_reason, _to_deploy, _unconfirmed, _step_confirm, new_landing, still_on_main, _set_project, _project_gone, project_named, one_lookup, before_tick, NO_SLOT, branch_args, folder_wait, folder_hold, main_ref, main_head  # noqa: E402
scope_check, advance, advance_all = before_tick(scope_check), one_lookup(advance), one_lookup(advance_all)
from steps.chain import PRE_MERGE, _descendants, park_followers  # noqa: E402
from steps.chain import CHAIN_CODES, REBUILT_FROM_SCOPE, _pred_state, _stop_step, chain_block, block_running_followers, park_running_followers, _chain_wait, rolled_back, chain_after_advance  # noqa: E402
from steps.deploy import _deploys, _installed, _timers, _deploy_holder, _deploy_turn, _deploy_wait, _dirty, _undone, _is_reverted, _guard  # noqa: E402
from steps.deploy import park_reverted_cards, _log_action, dedupe_done_parked, _reopen_reverted_done, _step_deploy  # noqa: E402
from steps.crew import _fixed_reserve_short, _GateOk, card_for_start, dispatch_pause, _stand_in_sticks, _hold_event  # noqa: E402

STEPS = {'read': _step_read, 'plan': _step_plan, 'children': _step_children, 'final': _step_final, 'build': _step_build, 'scope': _step_scope, 'test': _step_test, 'review': _step_review,
         'merge': _step_merge, 'verify': _step_verify, 'post': _step_post, 'confirm': _step_confirm, 'owner': _step_owner, 'deploy': _step_deploy, 'done': lambda st, *a: done(st, a[-1]),
         'remote': _step_remote, 'landing': _step_landing}
from steps import report as report_steps, plan_kind as plan_steps, goal_plan as goal_plan_steps  # noqa: E402
KIND_STEPS = {(k, s): f for k, m in (('report', report_steps), ('plan', plan_steps), ('goal-plan', goal_plan_steps)) for s, f in m.STEPS.items()}
KIND_START = {'report': report_steps.launch_compute, 'plan': plan_steps.launch_plan, 'goal-plan': plan_steps.launch_plan}
