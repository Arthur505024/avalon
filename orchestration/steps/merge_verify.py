"""Merge (here, or by a push), landing (wait until the remote merged it), and what to do when tests fail after a merge.
Runner names are written R.<name>, also between functions of this file, because tests patch them on quest_runner."""
import contextlib, fcntl, json, os, re, shlex, shutil, tempfile
import quest_runner as R
import wt_git

def _verifying_other(st):
    """Id of another card that is being verified on main (verify, or a running deploy). State files that cannot be read are skipped."""
    for qid in R.active():
        o = R.load(qid) if qid != st['id'] else None
        if isinstance(o, dict) and _waits_elsewhere(o, st):
            continue
        if isinstance(o, dict) and (o.get('step') in ('verify', 'post') or (o.get('step') in ('deploy', 'final') and (pid := R.run_pid(o)) and R._alive(pid))):
            return qid
    return None

def _waits_elsewhere(o, st):
    """o waits for its owner's folder, maybe for days, and st works in another one: only cards of that folder wait with it."""
    return o.get('folder_wait', 0) == o.get('step') and R._repo(o) != R._repo(st)

def _merge_env_timeout(st, now, what, key, abort_cwd=None):
    """Git hit a time limit or gave no answer in the merge: clean up, keep the branch and its review, try once more, then park as an environment problem."""
    if abort_cwd:
        with contextlib.suppress(R.subprocess.TimeoutExpired, OSError):
            R._git('merge', '--abort', cwd=abort_cwd)
    if st.get('merge_env_retry') != key:
        st.update(merge_env_retry=key, pid=None)
        R._note(st, 'env-timeout', what, now)
        R.save(st)
        return R._act(st, 'wait', f'{ENV_TEXT}: {what}; retrying once')
    return R.park(st, f'{ENV_TEXT}: {what} twice', now, cause='timeout')

def _refresh(st, head, now, slot=None):
    """Before a merge: the branch does not start at the present HEAD of main -> merge main into it in the work copy (once per round).
    Clean: back to test (None if that tree has passed the full suite). Conflict: restore the copy and park. Not behind, or not readable: None."""
    try:
        m = R.outside.merge_main(st, head, ' before merge')
    except R.subprocess.TimeoutExpired:
        return _merge_env_timeout(st, now, 'syncing main into the branch timed out', f'refresh:{head or "main"}', R._wt_path(st))
    if m:
        fork, n, ok, conflicts, mr = m
    elif st.get('refresh_wait') and head and (R._rgit(st, 'merge-base', head, f'avalon/{st["wt"]}') or '').strip() == head:
        fork, n, ok = head, '0', True        # main is merged in, but this branch was not tested yet
    else:
        return None
    st.pop('merge_env_retry', None)
    if ok and not st.get('refresh_wait') and (t := R.test_loops.passed_tree(st)) and t == R.test_loops.checkout_tree(R._wt_path(st)):
        st.pop('fix_offer', None)                 # GitHub tests the branch as merged with main: synced, this is the tree that passed
        st.update(refreshed=st['round'], refresh_head=head)
        R._note(st, 'refresh', f'{fork[:12]} -> {head[:12]} ({n} commit(s)); this tree already passed, tests not rerun', now)
        return None
    t0 = int(now)
    result = 'synced; tests rerun' if ok else 'conflict: ' + (', '.join(conflicts) or 'unknown files')
    R._CTX.pop(st.get('id'), None)                # log this step as refresh, not as merge
    st.setdefault('stages', []).append({'step': 'refresh', 'round': st.get('round'), 'actor': 'scheduler', 'started': t0,
                                        'ended': t0, 'seconds': 0, 'outcome': 'ok' if ok else 'fail', 'fork_before': fork[:12],
                                        'fork_after': (head if ok else fork)[:12], 'commits': n, 'summary': result[:600], 'log': None})
    if not ok:
        return R.park(st, f'merge failed: syncing main into the branch conflicts in {", ".join(conflicts) or "unknown files"}'
                    + ('' if conflicts else f' (git: {R._git_why(mr)})'), now)
    st.pop('refresh_wait', None)
    st.pop('refresh_fix_card', None)
    st.pop('fix_offer', None)                     # main is newer: compare its failures again
    st.update(step=R.next_step(st, 'refresh'), pid=None, refreshed=st['round'], refresh_head=head)
    R._launch_tests(st, st.get('files') or [], now, slot)
    if not st.get('pid'):                         # the place of the tests is chosen in the next tick
        R.cpu_queue.keep(st, 'refresh', now, R.BACKLOG)
    R._note(st, 'refresh', f'{fork[:12]} -> {head[:12]} ({n} commit(s))', now)
    R.save(st)
    return R._act(st, 'refresh', f'branch was {n} commit(s) behind main; merged main in, tests rerun before merging')

def _remote_mode(st):
    """Name of the remote when integration = remote_branch; None for a local merge."""
    pj = R._proj(st)
    return (pj.get('remote') or 'origin') if pj.get('integration') == 'remote_branch' else None

def _push(st, remote, now):
    """remote_branch: push avalon/<work copy> and wait in landing until someone merges it. No local merge, no deploy."""
    br, base = f'avalon/{st["wt"]}', R._target(st)
    sha = (R._rgit(st, 'rev-parse', br) or '').strip()
    R._rgit(st, 'fetch', '-q', remote, base)                    # note the target first: a quick squash merge would be missed otherwise
    before = (R._rgit(st, 'rev-parse', '--verify', '-q', f'refs/remotes/{remote}/{base}') or '').strip()
    if not sha or R._rgit(st, 'push', '-q', remote, f'{br}:refs/heads/{br}') is None:
        return R.park(st, f'push failed: could not push {br} to {remote}', now)
    st.update(step=R.next_step(st, 'pushed'), pid=None, pushed=sha, target_before=before or None)
    R._note(st, 'pushed', f'{sha[:12]} -> {remote}/{br}', now)
    R.save(st)
    return R._act(st, 'merge', f'waiting to land: pushed {sha[:12]} to {remote}/{br}')

def _step_landing(st, task, cfg, quota_ok, now):
    """Wait until the remote merges the pushed branch into the target. Without a forge adapter that can tell, plain git finds out."""
    remote, br, base = R._remote_mode(st) or 'origin', f'avalon/{st["wt"]}', R._target(st)
    wait = f'waiting to land: pushed {st["pushed"][:12]} to {remote}/{br}'
    if R._rgit(st, 'fetch', '-q', '--prune', remote) is None:
        return R._act(st, 'wait', wait + f' (fetch from {remote} failed)')
    git = (lambda *a: R._rgit(st, *a))
    r = R.forge.call(R.forge.get(R._proj(st).get('forge')), 'landed_state', git, remote, br, base, st['pushed'], st.get('target_before')) or {}
    state = r.get('state')
    if state in ('landed', 'squashed'):
        st['landed'] = f'{state} in {remote}/{base}' + (' (squash heuristic: branch deleted after target moved)' if state == 'squashed' else '')
        st['merge_sha'] = st['pushed']
        return R.done(st, now)
    if state == 'deleted':
        return R.park(st, f'remote branch {remote}/{br} was deleted but {remote}/{base} did not move; not landed', now)
    if state == 'updated':
        if R._git('merge', '-q', '--ff-only', r['sha'], cwd=R._wt_path(st)) is None:
            return R.park(st, f'{remote}/{br} was rewritten ({r["sha"][:12]}); cannot fast-forward the local branch', now)
        st.update(step=R.next_step(st, 'updated'), pid=None, refreshed=st['round'])        # new commits: check scope and tests, then push again
        R._note(st, 'remote-update', r['sha'][:12], now)
        R.save(st)
        return R._act(st, 'advance', f'new commits on {remote}/{br} ({r["sha"][:12]}); re-running scope and tests')
    return R._act(st, 'wait', wait)

def _hooks_again(st, task, now):
    """The question of the scope step about git hooks, asked again right before the push or merge: the project may have set core.hooksPath since then."""
    names = R._changed_names(st, True)                         # None after a merge whose end was not saved: the branch is gone
    if names is None and not st.get('merging'):
        R.test_loops.unqueue(st)                               # once more, then park: the work copy may have been thrown away meanwhile
        return _merge_env_timeout(st, now, f'git could not list the changed files of avalon/{st["wt"]}', 'hooks')
    if hits := R.unnamed_hooks(st, task, names or []):
        return R.park(st, 'scope check failed: files in a locked area: ' + ', '.join(f'{R.shown(f)} ({r})' for f, r in hits), now, cause='guard')
    return None

def _step_merge(st, task, cfg, quota_ok, now):
    remote = R._remote_mode(st)
    if a := R.folder_hold(st, 'not pushing' if remote else 'not merging'):      # the owner works in that folder: leave it alone
        return a
    if remote:                                                 # remote mode only pushes
        return _hooks_again(st, task, now) or R._push(st, remote, now)
    if waiting := st.get('refresh_wait'):
        head = R.main_head(st)
        if not head or head == st.get('refresh_head'):
            return R.test_loops.unqueue(st) or R._act(st, 'wait', waiting)   # main is broken too: wait until it moves
        if R.ROOM is not None and not R.ROOM(st):
            return R.test_loops.unqueue(st) or R._act(st, 'wait', f'{waiting}; waiting for a free slot to re-sync')
    other = R._verifying_other(st)
    if other:                                                  # one at a time: the tests of card A must not see the change of card B
        return R.test_loops.unqueue(st) or R._act(st, 'wait', f'waiting for {other} to finish verifying on main before merging')
    if a := _hooks_again(st, task, now):
        return a
    return R._with_cpu(st, cfg, now, lambda slot: R._merge_with_slot(st, now, slot))     # the tests after the merge need a test slot

def _merge_with_slot(st, now, slot):
    repo = R._repo(st)
    try:
        base = R.main_head(st)
        sha = _merge_done(st)
    except R.subprocess.TimeoutExpired:
        return _merge_env_timeout(st, now, 'reading main HEAD before merge timed out', 'merge:head')
    if sha:                                                    # merged, but stopped before the state was saved: verify, do not merge again
        return _merged(st, sha, now, slot)
    waiting = st.get('refresh_wait')
    if waiting and (not base or base == st.get('refresh_head')):
        return R._act(st, 'wait', waiting)
    if (waiting or st.get('refreshed') != st['round']) and (a := R._refresh(st, base, now, slot)):
        return a
    if waiting:
        return R._act(st, 'wait', f'{waiting}; could not sync with main {base[:12]}')
    st.pop('landed', None)                                     # text left by an earlier merge
    st['pre_merge'] = base                                     # where a one-click undo goes back to
    st['merging'] = base                                       # saved first, so that a later tick finds the merge; empty = main unreadable
    R.save(st)
    try:
        r = R.run([R.DISPATCH, 'wt', 'merge', st['wt'], '--dir', repo, '--request', st['id'], *R.branch_args(st)], capture_output=True, text=True, timeout=300, env=R._git_env())
    except R.subprocess.TimeoutExpired:
        return _merge_env_timeout(st, now, 'git merge command timed out', f'merge:{base or "main"}', repo)
    st.pop('merge_env_retry', None)
    if r.returncode != 0:
        if sha := _merge_done(st):                             # the command failed after the merge (for example while cleaning up): the merge counts
            return _merged(st, sha, now, slot)
        st.pop('merging', None)                                # not merged: next time start from the new main
        # dispatch prints git's own words on stdout and its explanation on stderr: show both
        out = (r.stdout or '').strip().split('\n')[:3]
        return R.park(st, f'merge failed: git said: {" / ".join(l.strip() for l in out if l.strip())[:300]} | {(r.stderr or "").strip()[-300:]}', now)
    return _merged(st, _merge_point(st, base), now, slot)

def _merge_point(st, base):
    """First merge with the work copy's branch line, in the subject or body. Card titles may mention other work copies."""
    branch_line = f"^Merge branch 'avalon/{st['wt']}'$"
    mine = (R._rgit(st, 'log', '--merges', '--first-parent', '--reverse', '--format=%H', f'--grep={branch_line}',
                 f'{base}..{R.main_ref(st)}' if base else R.main_ref(st)) or '').split()
    return mine[0] if mine else None

def _merge_done(st):
    """The merge started last time (merging = main at that time) did finish: its commit, else None. Only if main was readable then and the branch
    is gone or its tip is in main: commits that are not in main are new work that is not merged yet."""
    if not (base := st.get('merging')):
        return None
    tip = R._rgit(st, 'for-each-ref', '--format=%(objectname)', f'refs/heads/avalon/{st["wt"]}')
    if tip is None or tip.strip() and R._rgit(st, 'merge-base', '--is-ancestor', tip.strip(), R.main_ref(st)) is None:
        return None
    return _merge_point(st, base)

def _merged(st, sha, now, slot):
    """Merged: save the merge commit before the tests start. If the start fails, the card stays in verify and the next tick starts them again."""
    st.update(step=R.next_step(st, 'merged'), merge_sha=sha, pid=None, log=None)
    for k in ('merging', 'merge_env_retry'):
        st.pop(k, None)
    R.new_landing(st)
    R._clear_verify(st)                                          # results of an earlier undo must not be read as this run
    R._note(st, 'merged', st['merge_sha'] or '', now)
    R.save(st)
    if not (reused := R.test_loops.same_tree(st, R._repo(st), R.state_dir('logs'), R._note, now)):
        cwd, err = R.main_copy(st, sha or R.main_ref(st))
        if err:                                                  # no log yet: the next tick starts at _verify_suite
            st.pop('full_tree', None)
            a = _no_copy(st, err, now)
            return dict(a, action='merge') if a['action'] == 'wait' else a      # the merge itself is done
        R.launch(st, R.main_cmd(st), cwd=cwd, now=now, slot=slot, full=not R.runs_whole(st))
    st.pop('full_tree', None)                                    # the tree tested on the branch counts for this one merge only
    R.save(st)
    return R._act(st, 'merge', f'merged {st["wt"]} at {st["merge_sha"]}; ' + (R.test_loops.SAME_TREE if reused else 'tests launched on main'))

FAIL_RE = re.compile(r'^(?:FAIL|ERROR): (\S+) \(([^)\s]*)\)', re.M)
QUARANTINE = 'test-quarantine.json'                # in the state folder: unstable tests run, but do not block a merge

def failed_tests(text):
    """Ids of the failed tests in unittest output. They work as -k patterns; the first part is the test module."""
    out = []
    for name, where in R.FAIL_RE.findall(text or ''):
        tid = name if where.startswith('unittest.') else where if where.endswith('.' + name) or name.startswith(('setUp', 'tearDown')) \
            else f'{where}.{name}'
        tid in out or out.append(tid)
    return out

def _own_tests(st, tids):
    """The failed tests whose file this card added or changed."""
    mine = {os.path.basename(f)[:-3] for f in st.get('files') or [] if f.endswith('.py')}
    return [t for t in tids if t.split('.')[0] in mine]

def quarantined():
    """{test id: {since, quest, card, why}}; empty when it cannot be read."""
    try:
        with open(os.path.join(R.paths.STATE, R.QUARANTINE)) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}

def _listed(st, tid):
    """The name of a test in the quarantine list: with its project, unless that is Avalon itself. Two projects can have a test of the same name."""
    name = st.get('project') or R.projects.DEFAULT
    return tid if name == R.projects.DEFAULT else f'{name}:{tid}'

def quarantine(tids, st, card, why, now):
    d = R.quarantined()
    for t in tids:
        d.setdefault(_listed(st, t), {'since': int(now), 'quest': st['id'], 'card': card, 'why': why})
    os.makedirs(R.paths.STATE, exist_ok=True)
    tmp = os.path.join(R.paths.STATE, f'{R.QUARANTINE}.{os.getpid()}.tmp')
    with open(tmp, 'w') as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, os.path.join(R.paths.STATE, R.QUARANTINE))

def _blocking(st, text):
    """Failures that block the merge. Quarantined ones do not, unless this card changed their file. None = no test name in the output."""
    tids = R.failed_tests(text)
    if not tids:
        return None
    q, mine = R.quarantined(), R._own_tests(st, tids)
    return [t for t in tids if t in mine or _listed(st, t) not in q]

# Public edition: no card for tests this quest did not break; the owner decides. A ready card file waits in the state folder and the
# quest's summary gives the command that opens it (fix_note). The brief is in the interface language: a card without one never starts.
FIX_BRIEF = {
    'en': ('Fix tests that fail or are unstable on the main version.', 'They can block or mislead the checks of other cards.',
           ['Run the tests and find the cause.', 'Fix the cause.', 'Run all tests three times.'], 'The listed tests pass every time.', 'Only these tests and the code they need.'),
    'zh-TW': ('修好主線上失敗或不穩定的測試。', '它們可能擋住或誤導其他卡片的檢查。', ['執行測試並找出原因', '修正原因', '全部測試連跑三次'], '列出的測試每次都通過', '只修這些測試與它們需要的程式'),
    'zh-CN': ('修好主线上失败或不稳定的测试。', '它们可能挡住或误导其他卡片的检查。', ['运行测试并找出原因', '修正原因', '全部测试连跑三次'], '列出的测试每次都通过', '只修这些测试与它们需要的代码'),
    'ja': ('メイン版で失敗する、または不安定なテストを直します。', 'ほかのカードの確認を止めたり誤らせたりするためです。',
           ['テストを実行して原因を調べます。', '原因を直します。', 'すべてのテストを三回実行します。'], '挙げたテストが毎回通ります。', 'これらのテストと、それに必要なコードだけです。'),
}

NO_CARD = 'no fix card opened'

def _public():
    return R.paths.get('EDITION') == 'public'

SEEN = {'pre-existing': 'already failed on main before this quest', 'flaky': 'failed once on main and passed on a rerun'}

def _offer_fix(tids, why, st):
    """Add the tests to st['fix_offer'] ({test id: why}, kept from the sync check through the merge) and write the ready card file."""
    import nightly
    offer = st.setdefault('fix_offer', {})
    offer.update({t: why for t in tids if why == 'pre-existing' or t not in offer})
    what, reason, steps, see, limit = FIX_BRIEF[R.projects.interface_language()]
    name, scope = st.get('project') or R.projects.DEFAULT, _fix_scope(st, ['orchestration/', 'tests/'])
    names = ' '.join(offer)
    card = {'project': name, 'title': f'Fix {" and ".join(k for k in SEEN if k in offer.values())} test(s): {names}'[:200], 'origin': f'quest {st["id"]}',
            'priority': 'P1', 'grade': 'simple', 'note': f'Seen at {st.get("merge_sha") or st.get("refresh_head")}: {_offered(offer)}',
            'brief': {'what': what, 'why': reason, 'steps': steps, 'see': [see], 'scope': limit},
            'contract': {'done_when': f'{names} pass every time on main', 'allowed_paths': scope, 'max_diff_lines': 150,
                         'verify': f'{R._proj(st)["test"]} passes three times in a row', 'wide_scope_why': WIDE_WHY}}
    path = _offer_path(st)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    nightly.wjson(path, card)

WIDE_WHY = 'the cause of the failing tests is not known yet'

def _fix_scope(st, core):
    """What a card that repairs tests may change: core in Avalon itself; the layout of another project is unknown here, so all of it."""
    if (st.get('project') or R.projects.DEFAULT) == R.projects.DEFAULT:
        return core
    return [p for p in (R._rgit(st, 'ls-tree', '--name-only', R.main_ref(st)) or '').splitlines() if re.fullmatch(r'\w[\w .-]*', p)] or ['tests/']

def _offer_path(st):
    return os.path.join(R.paths.STATE, 'fix-quests', f'{st["id"]}.json')

def _offered(offer, limit=None):
    """'tests that <seen>: <ids>' for each kind; with a limit, a longer list is its first id and a count."""
    out = []
    for why, seen in SEEN.items():
        if tids := [t for t in offer if offer[t] == why]:
            names = ' '.join(tids)
            out.append(f'tests that {seen}: ' + (f'{tids[0]} and {len(tids) - 1} more' if limit and len(names) > limit and len(tids) > 1 else names))
    return '; '.join(out)

def fix_note(st):
    """The offered fix for a summary, '' without one. The command comes first (the Backlog keeps 400 characters) and has the
    full path of avalon: the installer links the short name only when ~/.local/bin is on the PATH."""
    if not (offer := st.get('fix_offer')):
        return ''
    cmd = shlex.join([os.path.join(R.paths.CORE, 'bin', 'avalon'), 'apply', '-f', _offer_path(st)])
    return f'to open a quest that fixes them, run `{cmd}`; {_offered(offer, 90)}'

def backlog_with(path, task):
    """nightly.backlog_read, for a writer that adds to or changes a card it has already read: a missing list starts with that card."""
    import nightly
    return nightly.backlog_read(path) if os.path.exists(path) or not task else {'tasks': [dict(task)]}


def card_gone(qid):
    """The tick did not see this card: is it really gone? Asks the Backlog as it is now, because the tick may have read a broken one.
    A Backlog that is missing or no task list says nothing about a card, so it is not known to be gone."""
    import nightly
    path = R.BACKLOG or nightly.BACKLOG
    try:
        return os.path.exists(path) and all(t.get('id') != qid for t in nightly.backlog_read(path)['tasks'])
    except ValueError:
        return False


def _unfinished():
    return os.path.join(R.paths.STATE, 'quest-runs', 'unfinished')


_SEEN = (None, {})      # (path, {id: card}) of the Backlog as the tick read it, set by finish_kept()


def _missing_list(path, qid):
    """The list to start when the Backlog is gone at a close: the cards this tick has read, so that the other running cards do not
    look removed at the next tick; without them, only the closed card."""
    seen = _SEEN[1] if _SEEN[0] == path and qid in _SEEN[1] else {qid: {'id': qid, 'title': (R.load(qid) or {}).get('title') or qid}}
    return {'tasks': [dict(t) for t in seen.values()]}


def _finish_once(path, qid, result):
    """finish_task on a private copy, under the Backlog lock: the file is read once and replaced once, so it cannot turn unreadable
    between a check and the write, with the result lost in silence. Raises ValueError, file untouched, when it is no task list."""
    import nightly
    with open(f'{path}.lock', 'a') as lk, tempfile.TemporaryDirectory() as tmp:
        fcntl.flock(lk, fcntl.LOCK_EX)
        data = nightly.backlog_read(path) if os.path.exists(path) else _missing_list(path, qid)
        copy = os.path.join(tmp, 'tasks.json')
        nightly.wjson(copy, data)
        R.finish_task(copy, qid, **result)
        if (new := nightly.backlog_read(copy)) != data:
            nightly.wjson(path, new)


def finish_or_keep(qid, **result):
    """finish_task; while the Backlog cannot be read, keep what it would write, for finish_kept()."""
    import nightly
    kept = os.path.join(_unfinished(), f'{qid}.json')
    try:
        _finish_once(R.BACKLOG or nightly.BACKLOG, qid, result)
    except ValueError:
        os.makedirs(_unfinished(), exist_ok=True)
        nightly.wjson(kept, result)
        return
    with contextlib.suppress(FileNotFoundError):
        os.remove(kept)


def finish_kept(tasks_by_id=None):
    """Write the kept closing results once the Backlog can be read; a card that runs again drops its old one. Returns a close or park
    action for each result, also one that has to wait longer: the tick has read these cards as open, and must not start them again."""
    global _SEEN
    import nightly
    _SEEN, acts = (R.BACKLOG or nightly.BACKLOG, tasks_by_id or {}), []
    names = os.listdir(_unfinished()) if os.path.isdir(_unfinished()) else []
    for name in sorted(n for n in names if n.endswith('.json')):
        with contextlib.suppress(Exception):     # one bad record stays for the next tick and stops nothing
            qid, kept = name[:-len('.json')], os.path.join(_unfinished(), name)
            if qid in R.active():
                os.remove(kept)
                continue
            result = nightly.rjson(kept)
            why = result.get('paused')
            acts.append(R._act({'id': qid, 'step': 'parked' if why else 'done'}, 'park' if why else 'close', why or result.get('summary') or ''))
            finish_or_keep(qid, **result)
    return acts


def open_test_card(tids, why, st, now, priority='P2'):
    """Open a card for test failures that are not this card's fault: unstable, or already broken on main (P0: they hold up every card). An open
    card of the same project for the same tests is used again. Returns its id. The public edition opens none: _offer_fix writes a card file, fix_note
    shows the command."""
    if _public():
        return _offer_fix(tids, why, st)
    import nightly
    path, key, pre = R.BACKLOG or nightly.BACKLOG, ' '.join(sorted(tids)), why == 'pre-existing'
    proj = st.get('project') or R.projects.DEFAULT
    with open(f'{path}.lock', 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        d = nightly.backlog_read(path)       # a broken file raises and is left as it is
        tasks = d.setdefault('tasks', [])
        old = next((t for t in tasks if t.get('test_fix') == key and t.get('status') != 'done' and (t.get('project') or R.projects.DEFAULT) == proj), None)
        # the cause can be code or settings, so the scope is more than tests
        what, see, scope = (('主線上有測試在這次合併前就已失敗,擋住所有上線與每張卡的測試,要修好讓主線恢復綠燈', '排程頁上這張卡完成後,主線測試恢復全部通過', ['orchestration/', 'tests/']) if pre else ('有測試偶爾失敗、重跑會過,已先隔離,要把它改成穩定通過再解除隔離', '排程頁上這張卡完成後,隔離清單裡不再有這幾個測試', ['tests/']))
        scope = _fix_scope(st, scope)
        brief = {'what': what, 'why': '主線紅燈或測試不穩時,上線與正常的合併都會被擋下或誤判', 'see': [see], 'scope': '只修這幾個失敗的測試與它們直接牽涉的地方', 'steps': ['在主線上重跑這幾個測試確認失敗原因', '修正造成失敗的程式、設定或測試', '整套測試連跑三次都通過']}
        if old:
            priority == 'P0' != old.get('priority') and (old.update(priority='P0', brief=old.get('brief') or brief, contract=dict(
                c := old.get('contract') or {}, allowed_paths=sorted({*(c.get('allowed_paths') or []), *scope}))), nightly.wjson(path, d))
            return old['id']
        when = (f'after merging {st["id"]} ({st.get("merge_sha")})' if st.get('merge_sha')
                else f'after syncing main {st.get("refresh_head")} into {st["id"]}')
        new = {'id': os.urandom(4).hex(), 'agent': 'hub', 'run_as': None, 'status': 'todo', 'added': int(now), 'added_by': 'scheduler', 'brief': brief,
               'source': 'verify', 'test_fix': key, 'kind': 'write', 'owner': 'system', 'priority': priority, 'grade': 'simple', 'title': f'Fix {why} test(s): {key}'[:200],
               'contract': {'done_when': f'{key} pass on main (they fail on the pre-merge commit too)' if pre else f'{key} pass reliably under full-suite load (state-based '
                                         'waits, no wall-clock bounds); the test ids are removed from the quarantine list', 'allowed_paths': scope,
                            'verify': 'tests/run.sh passes three times in a row', 'max_diff_lines': 150},
               'note': f'Opened by the scheduler: {when}, these tests failed on main ({why}, baseline {st.get("baseline_sha") or st.get("refresh_head")}).'}
        if proj != R.projects.DEFAULT:                       # it works in the repository where the tests fail, and runs the tests of that project
            new['project'] = proj
            new['contract'].update(verify=f'{R._proj(st)["test"]} passes three times in a row', wide_scope_why=WIDE_WHY)
        tasks.append(new)
        nightly.wjson(path, d)
        return new['id']

def _detached_wt(st, tag, rev=None):
    """A detached work copy <WORKTREES>/<tag>-<id> to compare tests in; an old one is removed, and rev says what to check out. Returns (path,
    error of git or None). Not in the state folder: the test guard blocks access there, and every test would look broken before the merge."""
    cwd = os.path.join(R.paths.WORKTREES, f'{tag}-{st["id"]}')
    git = lambda *a: wt_git.run(R._repo(st), 'worktree', *a, runner=R.run, timeout=120)
    try:
        r = git('remove', '--force', '--force', cwd)   # twice: also one that a stopped "add" left locked
        if r.returncode and os.path.isdir(cwd) and not os.path.islink(cwd):   # git gave up on it, for example on a folder the tests made read-only
            for top, _, _ in os.walk(cwd):
                with contextlib.suppress(OSError):
                    os.chmod(top, 0o700)
            shutil.rmtree(cwd, ignore_errors=True)
            git('remove', '--force', '--force', cwd)
        if rev is None:
            return cwd, None
        r = git('add', '--detach', '--force', cwd, rev)
    except R.subprocess.TimeoutExpired:
        return cwd, 'git worktree command timed out'
    except OSError as e:
        return cwd, str(e)
    return cwd, ((r.stderr or '').strip()[-300:] or 'git worktree add failed') if r.returncode else None

def main_copy(st, rev):
    """A temporary work copy of main at rev for a test run, which may write into its folder: (path, None), or (path, why it could not be made)
    with the failures in a row in st['copy_fails']. Whoever sees the end of the run calls drop_main_copy; a park does it too."""
    st['main_copy'] = True                     # first, so that a half-made one is removed too
    cwd, err = R._detached_wt(st, 'main', rev)
    if not err:
        st.pop('copy_fails', None)
        return cwd, None
    drop_main_copy(st)
    st['copy_fails'] = st.get('copy_fails', 0) + 1
    return cwd, f'no temporary work copy of main {rev[:12]} to run the tests in ({err[:200]})'

def drop_main_copy(st):
    if st.pop('main_copy', None):
        R._detached_wt(st, 'main')

def copy_failed(st, why, now, give_up):
    """main_copy failed: wait for the next tick once, then give_up(text). An environment problem, never a failed test."""
    if st['copy_fails'] > 1:
        del st['copy_fails']
        return give_up(f'{why} twice')
    st['pid'] = None
    R._note(st, 'copy-retry', why, now)
    R.save(st)
    return R._act(st, 'wait', f'{ENV_TEXT}: {why}; retrying once')

def _no_copy(st, err, now):
    return R.copy_failed(st, err, now, lambda why: R._undo_merge(
        st, f'{ENV_TEXT}: tests on main after merge could not be started, {why}', 'not caused by this card', now, cause='timeout'))

def _refresh_timed_out(rc, text):
    return rc in ('timeout', 124) or re.search(r'Timeout \(0:[\d:.]+\)!|Timeout: test limit ', text)

def _refresh_failed(st, cfg, rc, tids, timed_out, now, task=None):
    """Tests failed after main was merged in: run them on main as well. If they timed out or the process vanished, first run the same again."""
    tests = ' '.join(tids or [])
    if timed_out or not isinstance(rc, int):    # busy machine or reboot: once more in this round, then park as environment
        what = f'{tests or "branch tests"} ({"timed out" if timed_out else f"run ended without an exit code: {rc}"})'
        key = f'{st["round"]}:{st.get("refresh_head") or ""}'   # once per round and version of main
        if st.get('refresh_env_retry') != key:
            st.update(refresh_env_retry=key, pid=None, cpu_wait=int(now or R.time.time()))
            R._note(st, 'refresh-env-retry', what[:300], now)
            R.save(st)
            return R._act(st, 'wait', f'{ENV_TEXT} after syncing main: {what[:200]}; re-running the tests once')
        return _env_park(st, f'post-sync {what}', now)
    if not tids:
        return _refresh_park(st, f'tests failed ({rc}), ids unreadable', now)
    if not st.get('refresh_head'):
        return _refresh_park(st, f'{tests} (synced main version unknown)', now)
    st.update(refresh_tests=tids, pid=None)
    return R._refresh_check(st, cfg, now, task)

def clear_refresh_check(st):
    st.pop('refresh_tests', None)
    if st.pop('refresh_running', None):
        R._detached_wt(st, 'refresh')
    if st.get('verify_phase') == 'baseline' and (R._rc(st) is not None or R.test_sandbox.not_run(st)):      # parked with the comparison run over, or never started
        R._detached_wt(st, 'baseline')
    if st.get('main_copy'):                    # parked while the tests on main run: nothing may write into the copy any more
        if st.get('pid') and R._rc(st) is None:
            R._kill(R.run_pid(st))
        drop_main_copy(st)

ENV_TEXT = 'environment (host busy or test process lost), not this card'

def _env_park(st, what, now):
    """Timed out or vanished twice: park as an environment problem (cause=timeout). A rescue treats it as chance, not as a fault of the card."""
    return R.park(st, f'{ENV_TEXT}: {what[:300]} twice', now, cause='timeout')

def _main_env(st, cfg, now, task, what, head, later=False):
    """The comparison on main could not start, timed out or vanished: an environment problem. First time for this version of main: run it again
    (later = in the next tick). Second time: park, and do not blame the card."""
    if st.get('refresh_main_retry') == head:
        return _env_park(st, what, now)
    st.update(refresh_main_retry=head, pid=None)
    if st.pop('refresh_running', None) and later:
        R._detached_wt(st, 'refresh')
    R._note(st, 'refresh-env-retry', what[:300], now)
    if later:
        R.save(st)
        return R._act(st, 'wait', f'{ENV_TEXT} on main: {what[:200]}; re-running once')
    return _refresh_check(st, cfg, now, task)

def _refresh_park(st, what, now):
    return R.park(st, f'refresh failed, caused by this card: {what[:300]}', now)

def _refresh_fix(st, task, cfg, now, mine, head):
    """Only the branch fails: the same builder fixes it, once, without a new round or a climb. The review after it looks at this point only."""
    tests = ' '.join(mine)
    if st.get('refresh_fix'):
        return R.park(st, f'refresh fix did not pass: {tests[:300]}', now)
    crew = st.get('built_by') or st.get('crew') or ([st['agent'], st.get('model')] if st.get('agent') else None)   # an adopted card: its own tool
    if task is None or not crew:                # nobody to give it back to: park it as a fault of the card
        return _refresh_park(st, f'{tests} (failure not reproduced on main {head[:12]})', now)
    item = f'BLOCKER: after syncing main {head[:12]} these tests fail on the branch but pass on main: {tests[:300]}'
    clear_refresh_check(st)
    # Keep the follow-ups and the same-vendor mark of the first review: the short review looks at one point only and would erase them
    kept = {k: st[k] for k in ('followups', 'review_fallback') if st.get(k)}
    st.update(refresh_fix=st['round'], refresh_fix_crew=list(crew)[:2], refresh_fix_kept=kept, blockers=[item], pid=None,
              fail=(item + '\nlast 40 lines:\n' + R._tail(st['log']))[-4000:])
    R._note(st, 'refresh-fix', tests[:300], now)
    # refresh_fix_crew fixes the builder. Quiet hours and quota still apply: if they block, the card waits in build for the same builder
    return R._launch_build(st, task, cfg, now) or \
        R._act(st, 'retry', f'one fix round on the same builder: {tests[:200]}')

def _refresh_check(st, cfg, now, task=None):
    """Run the failed tests on main itself. All fail there too: P0 card for main, and wait in merge until main moves. Otherwise _refresh_fix."""
    tids, head = st['refresh_tests'], st['refresh_head']
    if not st.get('refresh_running'):
        def go(slot):
            st['refresh_running'] = True       # so that a half-made work copy is removed too
            cwd, err = R._detached_wt(st, 'refresh', head)
            if err:                            # no checkout of main: not the card's fault
                return _main_env(st, cfg, now, task, f'{" ".join(tids)} (could not check out main {head[:12]}: {err})', head, later=True)
            cmd = shlex.join(R.main_cmd(st, tids))
            try:
                R.launch(st, ['bash', '-c', R._harness_cmd(st, cmd, cwd, '.refresh')], cwd=cwd, now=now, slot=slot)
            except OSError as e:
                return _main_env(st, cfg, now, task, f'{" ".join(tids)} (could not start tests on main {head[:12]}: {e})', head, later=True)
            R.save(st)
            if st.get('refresh_main_retry') == head:
                return R._act(st, 'advance', f'{ENV_TEXT}: re-running {len(tids)} test(s) once on main {head[:12]}')
            return R._act(st, 'advance', f'{len(tids)} test(s) failed after syncing main; re-running them on main {head[:12]}')
        return R._with_cpu(st, cfg, now, go)
    if (rc := R.poll(st, R._test_poll_s(st), now)) is None:
        return None
    text = R._tail(st['log'], R.ALL_LINES)
    if (out := _refresh_timed_out(rc, text)) or not isinstance(rc, int):   # environment: once more on main, then park
        what = ' '.join(tids) + (f' (main rerun timed out at {head[:12]})' if out else f' (main rerun did not finish at {head[:12]}: {rc})')
        return _main_env(st, cfg, now, task, what, head)
    failed = set(R.failed_tests(text)) if rc != 0 else set()
    if mine := [t for t in tids if t not in failed]:
        return _refresh_fix(st, task, cfg, now, mine, head)
    card = R.open_test_card(tids, 'pre-existing', st, now, priority='P0')
    clear_refresh_check(st)
    if card is None:                            # public edition: nobody was asked to fix main, so waiting for it could last forever; the summary names them (fix_offer)
        st.update(step=R.next_step(st, 'refreshed'), pid=None)
        R._note(st, 'refresh-main-red', f'also fail on main {head[:12]}, not caused by this card: {" ".join(tids)[:300]}', now)
        R.save(st)
        return R._act(st, 'advance', f'{len(tids)} test(s) also fail on main {head[:12]}; merging, no fix card opened')
    st.update(step=R.next_step(st, 'refreshed'), pid=None, refresh_fix_card=card,
              refresh_wait=f'main needs a fix: {" ".join(tids)[:300]} (P0 card {card})')
    R._note(st, 'refresh-main-red', st['refresh_wait'], now)
    R.save(st)
    return R._act(st, 'wait', st['refresh_wait'])

def _verify_run(st, cfg, now, phase, tids):
    """Failures on main outside this card's files. rerun = again on the merge; baseline = on the version before it. Needs a test slot."""
    def go(slot):
        cmd = R.main_cmd(st, tids)
        if phase == 'baseline':
            cwd, err = R._detached_wt(st, 'baseline', f'{st["merge_sha"]}^1')
            if err:                            # no checkout of the old version: environment, try again next tick
                what = f'could not check out the pre-merge version to compare ({err[:200]})'
                if st.get('verify_env_retry') != 'baseline-checkout':
                    st.update(verify_env_retry='baseline-checkout', pid=None)
                    R._note(st, 'verify-env-retry', f'{what}: {" ".join(tids)[:300]}', now)
                    R.save(st)
                    return R._act(st, 'wait', f'{ENV_TEXT}: {what}; retrying once')
                return R._undo_merge(st, f'{ENV_TEXT}: tests on main after merge could not be compared, {what} twice',
                                     f'not caused by this card: {" ".join(tids)[:300]}', now, cause='timeout')
            st['baseline_sha'] = (wt_git.run(cwd, 'rev-parse', 'HEAD', runner=R.run, timeout=30).stdout or '').strip() or None
            cmd = cmd if (h := R._harness_cmd(st, shlex.join(cmd), cwd, '.baseline')) == shlex.join(cmd) else ['bash', '-c', h]  # with a time limit
        else:
            cwd, err = R.main_copy(st, st.get('merge_sha') or R.main_ref(st))
            if err:                            # verify_next is still set: the next tick comes back here
                return _no_copy(st, err, now)
        st.update(verify_phase=phase, pid=None, log=None)      # drop the last log: if the start fails, the next tick must not judge by it
        st.pop('verify_next', None)
        R.launch(st, cmd, cwd=cwd, now=now, slot=slot)
        R._note(st, f'verify-{phase}', ' '.join(tids)[:500], now)
        R.save(st)
        if st.get('verify_env_retry') == phase:
            where = 'main' if phase == 'rerun' else 'the pre-merge version'
            return R._act(st, 'verify', f'{ENV_TEXT}: re-running {len(tids)} test(s) once on {where}')
        return R._act(st, 'verify', f'{len(tids)} test(s) outside this card failed on main; '
                    + ('rerunning them once' if phase == 'rerun' else 'running them on the pre-merge version'))
    if not st.get('merge_sha') and phase == 'baseline':
        return R._undo_merge(st, 'tests on main after merge failed again on rerun', 'merge sha unknown', now)
    st.update(verify_next=phase, verify_tests=tids)     # no test slot: go on here next tick
    return R._with_cpu(st, cfg, now, go)

def _clear_verify(st):
    for k in ('verify_phase', 'verify_tests', 'verify_next', 'baseline_sha', 'verify_env_retry', 'verify_errors', 'held_rc'):
        st.pop(k, None)

def _verify_suite(st, cfg, now):
    """This merge has no test run on main yet: start the project's tests with a test slot, or wait for one. Merge no longer on main: park."""
    if (sha := st.get('merge_sha')) and not R.still_on_main(st, sha):
        R._keep_reverted_branch(st, now)
        return R.park(st, f'merge point {sha} is no longer in main or was reverted; merge undone, nothing to verify', now, rollback=True)
    def go(slot):
        st.pop('verify_phase', None)
        cwd, err = R.main_copy(st, sha or R.main_ref(st))
        if err:
            return _no_copy(st, err, now)
        R.launch(st, R.main_cmd(st), cwd=cwd, now=now, slot=slot, full=not R.runs_whole(st))
        R._note(st, 'verify-relaunch', st.get('merge_sha') or '', now)
        R.save(st)
        return R._act(st, 'verify', 'no finished test run on main for this merge; tests launched on main')
    return R._with_cpu(st, cfg, now, go)

LANDING_ERRORS_MAX = 3

def landing_error(st, why, now):
    """The runner failed during a merge or the check after it: the code may be on main unverified, so do not just park. Try again next tick;
    the 3rd time a card in verify is undone and parked; in merge: None (the caller parks; merging stays for a resume). Other steps: None.
    A Backlog that cannot be read (nightly.backlog_read, so no fix card) is not counted: a card in verify waits for the file."""
    verify = st.get('step') == 'verify'
    if not verify and not (st.get('step') == 'merge' and st.get('merging')):
        return None
    unread = verify and 'cannot read the Backlog' in why
    st['verify_errors'] = st.get('verify_errors', 0) + (not unread)
    if not unread and st['verify_errors'] >= LANDING_ERRORS_MAX:
        return R._undo_merge(st, f'{why}, {LANDING_ERRORS_MAX} times; tests on main could not be run', 'not caused by a test', now, cause='crash') if verify else None
    R._CTX.pop(st['id'], None)
    R._note(st, 'landing-error', why, now)
    with contextlib.suppress(OSError):          # not saved: the disk still has the last state, and the next tick tries from there
        R.save(st)
    return R._act(st, 'wait', f'{why}; retrying next tick, the card is not parked while its change may be on main')

def _passed_on_main(st):
    """All tests passed after the merge: main_tree for Avalon itself. Another project has no record in its log; the run was on its merge, so the deploy
    step finds that tree in full_verified."""
    if not R.branch_args(st):
        return R.test_loops.main_pass(st, R._repo(st))
    if st.get('merge_sha'):
        st['full_verified'] = R.test_loops.tree(R._repo(st), st['merge_sha'])
    return None

def _step_verify(st, task, cfg, quota_ok, now):
    phase, tids = st.get('verify_phase'), st.get('verify_tests') or []
    if st.get('verify_next'):                               # waited for a test slot last time
        return _verify_run(st, cfg, now, st['verify_next'], tids)
    if not st.get('log'):                                   # no log, so no test has run: not a failure. A rerun or comparison repeats that phase
        st.pop('held_rc', None)
        return _verify_run(st, cfg, now, phase, tids) if phase and tids else _verify_suite(st, cfg, now)
    held = st.get('held_rc')                                 # the run is over, but the folder was not free for an undo
    lost = held is None and not R._alive(R.run_pid(st)) and R._rc(st) is None     # ask for the process first: past the limit poll only says timeout (and ends it)
    if (rc := R.poll(st, R._test_poll_s(st), now) if held is None else held) is None:
        return None
    R.drop_main_copy(st)
    passed = rc == 0 and (not phase or phase == 'rerun' and R.runs_whole(st))      # all tests, and not one failed: not so when only known failures are left
    if lost and rc == 'timeout':
        rc = 'died'
    if rc == 'died' and not phase and st.get('verify_env_retry') != 'suite':     # process gone (reboot): environment, run the suite once more
        st.update(verify_env_retry='suite', pid=None, log=None)
        R._note(st, 'verify-env-retry', 'the run on main ended without an exit code', now)
        return _verify_suite(st, cfg, now)
    if rc != 0:                                              # the tests ran in a copy, but an undo needs the owner's folder
        st['held_rc'] = rc
        if a := R.folder_hold(st, 'the tests after the merge failed; the result is judged once the folder is free'):
            return a
        del st['held_rc']
    text, note = R._tail(st['log'], R.ALL_LINES), ''
    if phase in ('rerun', 'baseline') and ((timed_out := _refresh_timed_out(rc, text)) or not isinstance(rc, int)):
        if phase == 'baseline':
            R._detached_wt(st, 'baseline')
        what = (f'the {"rerun on main" if phase == "rerun" else "run on the pre-merge version"} '
                + ('timed out' if timed_out else f'ended without an exit code ({rc})'))
        if st.get('verify_env_retry') != phase:            # the same phase once more
            st['verify_env_retry'] = phase
            R._note(st, 'verify-env-retry', f'{what}: {" ".join(tids)[:300]}', now)
            return _verify_run(st, cfg, now, phase, tids)
        return R._undo_merge(st, f'{ENV_TEXT}: tests on main after merge could not be compared, {what} twice',
                             f'not caused by this card: {" ".join(tids)[:300]}', now, cause='timeout')
    if phase == 'baseline':
        R._detached_wt(st, 'baseline')
        at, failed = st.get('baseline_sha') or f'{st.get("merge_sha")}^1', set(R.failed_tests(text)) if rc != 0 else set()
        # broken before the merge
        card = (pre := [t for t in tids if t in failed]) and R.open_test_card(pre, 'pre-existing', st, now, priority='P0')
        if gone := [t for t in tids if t not in failed]:
            return R._undo_merge(st, f'tests on main after merge failed twice and not on the pre-merge commit {at[:12]}: {" ".join(gone)[:300]}', f'pre-merge run '
                               f'rc={rc}; failed there: {" ".join(sorted(failed))[:200]}' + (f'; P0 fix card {card} for the pre-existing ones' if card else ''), now)
        note = f'pre-existing failure(s) also on the pre-merge commit {at[:12]}, not reverted; {f"P0 fix card {card}" if card else NO_CARD}: {" ".join(tids)[:300]}'
    elif phase == 'rerun':
        if rc != 0 and R.runs_whole(st):                     # the whole command ran again: judged like the first run, so another test that fails now counts too
            block = R._blocking(st, text)
            if not block and block is not None:
                rc = 0
            elif not block or R._own_tests(st, block):
                return R._undo_merge(st, f'tests on main after merge failed again on rerun ({rc})', f'last lines: {R._tail(st["log"], 10)[-500:]}', now)
            else:
                tids = block
        if rc != 0:
            return _verify_run(st, cfg, now, 'baseline', tids)
        card = R.open_test_card(tids, 'flaky', st, now)
        R.quarantine(tids, st, card, 'failed once on main after a merge, passed on rerun', now)
        note = f'flaky test(s) quarantined, not reverted; {f"fix card {card}" if card else NO_CARD}: {" ".join(tids)[:300]}'
    elif rc != 0:
        why = f'tests on main after merge {"timed out" if rc == "timeout" else f"failed ({rc})"}'
        block = R._blocking(st, text) if isinstance(rc, int) else None     # output of an unfinished run (timeout, process gone) is not a full result
        if not block and block is not None:
            note = 'only quarantined tests failed: ' + ' '.join(R.failed_tests(text))[:300]
        elif not block or R._own_tests(st, block):
            return R._undo_merge(st, why, f'last lines: {R._tail(st["log"], 10)[-500:]}', now)
        else:
            return _verify_run(st, cfg, now, 'rerun', block)
    _clear_verify(st)
    note and R._note(st, 'verify-not-blamed', note, now)
    if offered := fix_note(st):                              # also when the full suite passes now
        live = f'merged in env {st["env"]}' if st.get('env') else 'deployed' if R._deploys(st) else 'merged'
        st['landed'] = f'{live} ({offered})'
    c = task.get('contract') or {}
    nxt = R.next_step(st, 'ok') if c.get('post_merge') or (c.get('live_checks') and not R._deploys(st)) else R._to_deploy(st, task, now) if R._deploys(st) else 'done'
    st.update(step=nxt, pid=None, log=None, main_tree=_passed_on_main(st) if passed else None, **({'live_checks': c['live_checks']} if c.get('live_checks') else {}))
    R._note(st, 'verified', '', now)
    R.save(st)
    return R._act(st, 'advance', (note or 'tests passed on main') + (f'; {nxt} next' if nxt != 'done' else ''))
