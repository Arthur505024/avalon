"""Steps post and confirm, and undoing or resuming a card after its merge. With confirm_before_deploy a visible change waits for the owner after
verify; the card is parked and holds no slot, and other cards of the project wait too. confirm deploys, reject reverts the merge and parks.
Runner names: R.<name>. _set_project and _project_gone decide in which repository a card works, also for the actions after the merge."""
import contextlib, functools, importlib, json, os, re
from jsonio import rjson, wjson
import quest_runner as R
import wt_git

def _undo_merge(st, why, tail, now, cause=None):
    """A failure after the merge: revert the merge commit and park, which also removes installed timers."""
    R._clear_verify(st)
    _clear_flags(st)                       # also after a failed undo: confirmation and tested tree must not carry over
    ok, rv = _revert_on_main(st)
    if ok:
        _drop_rejected(st)
        try:
            _keep_reverted_branch(st, now)     # kept in the state file only; the reason of the park stays
        except (OSError, R.subprocess.SubprocessError) as e:     # main is already reverted: no second undo after a git timeout
            R._note(st, 'branch-kept', f'branch NOT kept: {type(e).__name__}', now)
    st['undo_timers'] = True
    return R.park(st, f'{why}; {rv}; {tail}', now, rollback=ok, cause=cause)

def _revert_on_main(st):
    """Revert the merge on main -> (done?, result for the reason of the park)."""
    if not (sha := st.get('merge_sha')):
        return False, 'REVERT FAILED: merge sha unknown'
    if away := R.folder_wait(st, clean=False):      # another branch is checked out: the revert would land there
        return False, f'REVERT FAILED: {away}; {STILL_THERE}'
    try:                                   # merges are always --no-ff: the first parent is main
        r = R.run(['git', *R.GIT_ID, '-C', R._repo(st), 'revert', '--no-edit', '-m', '1', sha], capture_output=True, text=True, timeout=120)
        if r.returncode == 0:
            return True, f'reverted {sha}'
        why = (r.stderr or r.stdout or '').strip()[-300:]
    except (OSError, R.subprocess.SubprocessError) as e:
        why = f'git revert did not finish ({type(e).__name__})'
    return False, f'REVERT FAILED: {_revert_stopped(st, why)}'

STILL_THERE = 'the change is still on main and must be taken out by hand'

def _revert_stopped(st, why):
    """The revert on main failed: restore the main folder (the running code is there, no conflict marks may stay); return files and effect."""
    try:
        if (R._rgit(st, 'rev-parse', '-q', '--verify', 'REVERT_HEAD') or '').strip().startswith(st['merge_sha']):   # not somebody else's revert
            if files := (R._rgit(st, 'diff', '--name-only', '--diff-filter=U') or '').splitlines():
                why = f'conflicts in {", ".join(files)[:300]}'
            if R._rgit(st, 'revert', '--abort') is None:
                why += '; revert --abort failed, the main checkout still holds the conflict'
    except (OSError, R.subprocess.SubprocessError) as e:
        why += f'; could not check or clean the main checkout ({type(e).__name__})'
    return f'{why}; {STILL_THERE}'

def _wt_git(cwd, *args):
    return wt_git.run(cwd, *args, conf=R.GIT_ID if args[0] in R._COMMITTING else (), runner=R.run, errors='replace', timeout=120)

def _restore_branch(st):
    return _pm().restore_worktree(R._repo(st), f'avalon/{st["wt"]}', R._wt_path(st), st.get('reverted_merge') or st.get('merge_sha'),
                                  git=_wt_git, git_why=R._git_why)

def _find_revert(st):
    """The commit on main that reverted the merge of this card. Found by its message, not taken from HEAD, because main may have moved.
    None when the deploy guard restored files instead of reverting."""
    m = st.get('reverted_merge') or st.get('merge_sha')
    return ((R._rgit(st, 'rev-list', '-1', '--first-parent', f'--grep=This reverts commit {m}', main_ref(st)) or '').strip() or None) if m else None

LANDING_FLAGS = ('confirmed', 'post_applied', 'main_tree', 'full_verified')     # for one merge only: owner's yes, timers, tree tested on main

def _clear_flags(st):
    for k in (*LANDING_FLAGS, 'full_tree'):
        st.pop(k, None)

def new_landing(st):
    """A new merge starts: nothing of the last one counts (full_tree was tested on the branch before this merge and stays for same_tree)."""
    for k in (*LANDING_FLAGS, 'post_timers', 'undo_timers'):
        st.pop(k, None)
    _drop_rejected(st)

def _keep_reverted_branch(st, now):
    """Undone after the merge: remember the revert, and keep (or recreate) branch and work copy, so that a resume has something to work on."""
    _clear_flags(st)                         # confirmation and installation were undone with this merge: after the redo both are needed again
    if not st.get('wt') or not st.get('merge_sha'):
        return
    st.update(reverted_merge=st['merge_sha'], reapply_sha=None, redo_main_sha=None, **REDO_CLEAR)
    st['revert_sha'] = _find_revert(st)
    err = _restore_branch(st)
    st['branch_kept'] = not err
    R._note(st, 'branch-kept', f'branch NOT kept: {err}' if err else
          f'avalon/{st["wt"]} kept for redo; revert {st["revert_sha"] or "not found (files restored instead)"}', now)

def _redo_reverted(st, now):
    """Resume a card that was undone: merge main into the branch, then revert the revert there, so that the branch has its change again.
    Returns the reason of a failure; on success the commits are recorded."""
    if st.get('reapply_sha') or not st.get('wt'):
        return None
    if st.get('redo_conflict'):                 # The builder has the conflict: do not reapply again, unless the branch was lost
        sha = st.get('redo_conflict_sha')
        if sha and not _restore_branch(st) and not _wt_git(R._wt_path(st), 'merge-base', '--is-ancestor', sha, 'HEAD').returncode:
            return None
        R._note(st, 'reapply-conflict-lost', f'branch no longer has {str(st.get("redo_conflict_sha"))[:12]}; redoing', now)
        st.update(REDO_CLEAR)
    rv = st.get('revert_sha') or _find_revert(st)
    if not (rv or st.get('reverted_merge')):
        return None
    st['revert_sha'] = rv
    if err := _restore_branch(st):
        return err
    m = st.get('reverted_merge') or st.get('merge_sha')
    conflicts = []
    synced, reapplied, err = _pm().reapply_reverted(R._wt_path(st), R._base(st), m, rv, git=_wt_git, git_why=R._git_why, conflicts=conflicts)
    if err and conflicts:                       # the same conflict would come every time: the builder resolves it
        _redo_handoff(st, m, rv, conflicts, err, now)
        return None
    if err:
        return err
    st.update(redo_main_sha=synced, reapply_sha=reapplied, branch_kept=True)
    R._note(st, 'reapplied', f'main merged at {synced}; ' +
          (f'revert {rv} undone by {reapplied}' if rv else f'merge {m} re-applied by {reapplied}'), now)
    R.save(st)
    return None

REDO_CLEAR = {'redo_conflict': None, 'redo_brief': None, 'redo_conflict_sha': None, 'redo_stage': None}
MARKER_RE = re.compile(r'^(<<<<<<<|>>>>>>>)( |$)', re.M)

def redo_pending(st):
    """The builder still has to resolve a reapply conflict: the text for the build prompt, else None.
    Kept in redo_brief and not in 'fail', because a resume clears 'fail'."""
    return st.get('redo_brief') if st.get('redo_conflict') and not st.get('reapply_sha') else None

def _markers_left(st):
    left = []
    for f in st.get('redo_conflict') or []:
        with contextlib.suppress(OSError), open(os.path.join(R._wt_path(st), f), errors='replace') as fh:
            if MARKER_RE.search(fh.read()):
                left.append(f)
    return left

def redo_resolved(st, now):
    """After a build: is the reapply conflict resolved? (reason, True if the builder gets it again); (None, False) = go on. Markers left: the
    reason, and the caller counts a fix round. Only the merge of main resolved: reapply the card's change, which may conflict again."""
    if not redo_pending(st):
        return None, False
    if left := _markers_left(st):
        return f'conflict markers still in {", ".join(left)[:300]} (reapply after revert)', False
    head = (_wt_git(R._wt_path(st), 'rev-parse', 'HEAD').stdout or '').strip()
    R._note(st, 'reapply-resolved', f'conflict in {", ".join(st["redo_conflict"])[:300]} resolved by the builder at {head[:12]}', now)
    if st.get('redo_stage') == 'merge':         # main is merged, but the change of the card is not back yet
        st.update(REDO_CLEAR)
        if err := _redo_reverted(st, now):
            return f'redo after revert: {err}', False
        return (f'reapply after revert conflicts ({", ".join(st["redo_conflict"])[:200]})', True) if redo_pending(st) else (None, False)
    st['reapply_sha'] = head or 'builder'
    return None, False

def _redo_handoff(st, merge, rv, files, err, now):
    """A reapply conflict: the scheduler has committed the files with conflict markers. Note them and a text for the builder (redo_brief). It asks
    for edits only, because the sandbox has no git; dispatch commits. Nothing is reapplied automatically after that."""
    base, stage = R._base(st), 'merge' if err.startswith('merging') else 'reapply'
    what = (f'syncing {base} into your branch' if stage == 'merge' else
            f'putting this card\'s change back (revert of {rv[:12]})' if rv else f'putting this card\'s change back (merge {merge[:12]})')
    head = (_wt_git(R._wt_path(st), 'rev-parse', 'HEAD').stdout or '').strip()
    item = (f'BLOCKER: this card was merged, then reverted; {what} conflicts with {base} in: {", ".join(files)[:600]}. '
            f'The scheduler already committed that state on your branch, so those files now contain conflict markers '
            f'(<<<<<<< / ======= / >>>>>>>). Edit them: keep both what {base} changed since and this card\'s change, and remove every marker. '
            f'Do not run git commands; just edit the files, your edits are committed for you.'
            + (' After that the scheduler puts this card\'s change back by itself.' if stage == 'merge' else ''))
    st.update(redo_conflict=files, redo_brief=item, redo_conflict_sha=head or None, redo_stage=stage, branch_kept=True)
    R._note(st, 'reapply-conflict', f'{stage}: ' + ', '.join(files)[:500] + f'; git said: {err[:200]}', now)
    R.save(st)

def _elsewhere(st):
    """A project of the owner's own. Not Avalon itself, and not a node: that has its own settings and folder (node.bind)."""
    return (st.get('project') or R.projects.DEFAULT) != R.projects.DEFAULT and st.get('card_source') != 'node'

def branch_args(st):
    """dispatch --branch: work copies start from default_branch (remote_branch: as last fetched) and are merged into it. Nothing for Avalon itself."""
    return ['--branch', R._base(st)] if _elsewhere(st) else []

def main_ref(st):
    """Where main is for this card: HEAD of Avalon's own checkout; for another project its target branch, never what the owner has checked out."""
    if not _elsewhere(st):
        return 'HEAD'
    base = R._base(st)
    return base if base.startswith('refs/') else f'refs/heads/{base}'          # in full: a tag may have the same name

def main_head(st):
    """The commit a work copy is brought up to date with."""
    return (R._rgit(st, 'rev-parse', main_ref(st)) or '').strip()

def folder_hold(st, what):
    """folder_wait for a card under way: the action to return, or None = go on. While it waits it holds no slot (folder_wait = the step, see
    scheduler.slot_step); when the folder is free it goes on once there is a slot. After its merge it goes on without one: the card that took the slot
    may itself wait until this merge is verified (_verifying_other)."""
    if why := R.folder_wait(st):
        st['folder_wait'] = st['step']
        R.save(st)
        R.test_loops.unqueue(st)
        return R._act(st, 'wait', f'{why}; {what}')
    if st.get('folder_wait') == st['step'] == 'merge' and R.ROOM is not None and not R.ROOM(st):
        return R._act(st, 'wait', f'the folder of project {st.get("project")} is free again; waiting for a free slot')
    if st.pop('folder_wait', None):
        R.save(st)
    return None

def folder_wait(st, clean=True):
    """Why the project's folder cannot be used now, or None: default_branch must exist and be checked out, and (clean) tracked files must have no
    uncommitted change. The same with remote_branch. Only looks; --no-optional-locks keeps out of the way of the owner's own git commands."""
    if not _elsewhere(st):
        return None
    where = f'project {st.get("project")} waits:'
    try:
        want = R._target(st)
        if R._rgit(st, 'rev-parse', '-q', '--verify', main_ref(st)) is None:
            return f'{where} its folder has no branch {want}; create it or set default_branch in the project settings'
        if (on := (R._rgit(st, 'symbolic-ref', '-q', 'HEAD') or '').strip().removeprefix('refs/heads/')) != want:
            return f'{where} its folder is on {f"branch {on}" if on else "no branch"}, not on {want}'
        if clean and (out := R._rgit(st, '--no-optional-locks', 'status', '--porcelain', '--untracked-files=no')) != '':
            files = [l[3:] for l in (out or '').splitlines()]
            return f'{where} ' + (f'uncommitted changes in {", ".join(files[:3])}{f" and {len(files) - 3} more" if len(files) > 3 else ""}'
                                  if files else 'git status failed in its folder')
    except (OSError, R.subprocess.SubprocessError) as e:            # at the start an error would end the whole tick
        return f'{where} git did not answer in its folder ({type(e).__name__})'
    return None

def _set_project(st, task, starting=False):
    """Write project and repository into the state: R.MAIN for core, else from projects.json. Returns the reason if there is no such project.
    starting: a model is about to start. If the project's folder cannot be used now, the card stays in the queue with the reason (EnvHeld)."""
    st['project'] = task.get('project') or R.projects.DEFAULT
    try:
        st['repo'] = R.MAIN if st['project'] == R.projects.DEFAULT else project_named(st['project'])['repo']
    except ValueError:
        return f'unknown project {st["project"]}'
    if starting and not task.get('env') and (why := R.folder_wait(st)):       # env: another machine builds it, in its own folder
        R.GATED.pop(st['id'], None)
        raise R.EnvHeld(why[:500])
    return None

def _project_gone(st, now):
    """Asked once per tick, before the card moves; never fall back to core. A card that has its repo waits while its project is not known.
    State without a repo: the project was missing when the card started. Still missing: park again (next tick if the work list cannot be
    written). Back: add the repo and go on (None), or queue the card anew if nothing ran yet."""
    if (st.get('project') or R.projects.DEFAULT) == R.projects.DEFAULT:
        return None
    (_HELD or {}).pop(st['project'], None)       # another card of this project may have been taken up earlier in this tick
    if st.get('repo'):
        try:
            R._proj(st)                           # not projects.json itself: a node answers with its own settings (node.bind)
        except ValueError:
            return _project_wait(st, now)
        return _slot_wait(st, now)
    if not (why := _set_project(st, {'project': st['project']})):
        if st.get('wt') or st.get('log'):
            R.save(st)
            return None
        os.remove(R._path(st['id']))
        return R._act(st, 'wait', f'project {st["project"]} is back; queued to start again')
    try:
        return R.park(dict(st), why, now)         # a copy: if writing fails, the state stays for the next tick
    except OSError as e:
        return R._act(st, 'wait', f'{why}; could not park yet: {type(e).__name__}: {e}')

def _project_wait(st, now):
    why = f'unknown project {st["project"]}; the card waits until projects.json has it again'
    if (st.get('history') or [{}])[-1].get('event') != 'project-wait':
        R._note(st, 'project-wait', why, now)
        R.save(st)
    return R._act(st, 'wait', why)

def _slot_wait(st, now):
    """An adopted branch whose project came back (rescue._projects_back) holds no slot until one is free; then it goes on at scope."""
    from rules import blocked
    cur = st.get('blocked_by') or {}
    if st.get('step') != 'scope' or cur.get('code') != 'start_denied' or cur.get('params') != NO_SLOT:
        return None
    if R.ROOM is not None and not R.ROOM(st):
        return R._act(st, 'wait', 'waiting for a free slot to resume at scope')
    blocked.clear(st, now)
    st.pop('resume_step', None)
    R.save(st)
    return None

NO_SLOT = {'rule_id': 'live_wip'}       # as rules/queued.py marks a queued card that waits for a slot

_HELD = None        # {name: project} while a tick moves the cards

def one_lookup(run):
    """For advance and advance_all: while they run, a project is read from projects.json when a card is taken up (_project_gone) and then kept.
    So a project that disappears never stops a step half-way (a test noted but not started); the card waits from the next tick on."""
    @functools.wraps(run)
    def held(*args, **kw):
        global _HELD
        if _HELD is not None:                     # advance inside advance_all
            return run(*args, **kw)
        _HELD = {}
        try:
            return run(*args, **kw)
        finally:
            _HELD = None
    return held

def project_named(name):
    if _HELD is None or name == R.projects.DEFAULT:
        return R.projects.get(name)
    if name not in _HELD:
        _HELD[name] = R.projects.get(name)
    return dict(_HELD[name])

def before_tick(check):
    """For scope_check: the scheduler also asks it before the cards move (retries from the board). A project that is not known then is no
    violation and must not stop the tick: no finding, because _project_gone lets the card wait next. While the cards move, the error stays."""
    @functools.wraps(check)
    def asked(st, *args, **kw):
        try:
            return check(st, *args, **kw)
        except ValueError as e:
            if _HELD is not None or not str(e).startswith('unknown project '):
                raise
            return None, []
    return asked

def _pm():
    return importlib.import_module('post_merge')

def _post_cmd(repo):
    """The post-merge command. Always the engine's own post_merge.py, since other projects have none; POST_MERGE_REPO names the repository."""
    if repo == R.MAIN:
        return ['python3', 'orchestration/post_merge.py', 'apply']
    return ['env', f'POST_MERGE_REPO={repo}', 'python3', os.path.join(R.HERE, 'post_merge.py'), 'apply']

def _step_post(st, task, cfg, quota_ok, now):
    """Run the post-merge actions of the contract in a process of their own; then deploy, or run live_checks here."""
    c = task.get('contract') or {}
    if c.get('post_merge') and not st.get('post_applied'):
        if not st.get('pid'):
            if a := R.folder_hold(st, 'the post-merge actions start once the folder is free'):     # they install files from that folder
                return a
            R.launch(st, _post_cmd(R._repo(st)), json.dumps(c), cwd=R._repo(st), now=now)
            R._note(st, 'post-launched', '', now)
            R.save(st)
            return R._act(st, 'post', 'post-merge actions launched')
        if (rc := R.poll(st, R.POST_S, now)) is None:
            return None
        st['post_timers'] = R._installed(st)
        if rc != 0:
            R._note(st, 'post-failed', R._tail(st['log'], 10)[-500:], now)
            return _undo_merge(st, f'post-merge actions failed ({rc}); run_once side effects (if any ran) cannot be undone',
                               f'last lines: {R._tail(st["log"], 10)[-500:]}', now)
        st.update(post_applied=True, pid=None)
        R._note(st, 'post-applied', ', '.join(e[0] for e in st['post_timers']), now)
    if not R._deploys(st) and c.get('live_checks'):
        bad = _pm().live(c['live_checks'])
        R._note(st, 'live-failed' if bad else 'live-ok', '; '.join(bad), now)
        if bad:
            return _undo_merge(st, 'live checks failed: ' + '; '.join(bad)[:500], 'run_once side effects cannot be undone' if c.get('post_merge') else '', now)
    st.update(step=_to_deploy(st, task, now) if R._deploys(st) else R.next_step(st, 'ok'), pid=None, log=None)
    R.save(st)
    return R._act(st, 'advance', f'post-merge done; {st["step"]} next')

VISUAL_WAIT = 'an unconfirmed visual change is on main'

def _merged_files(st):
    """Files that really went into main: the diff of the merge, plus the files the scope step saw (in case git cannot be read)."""
    sha = st.get('merge_sha')
    out = (R._rgit(st, 'diff', '--name-only', f'{sha}^1', sha) or '') if sha else ''
    return sorted({*(st.get('files') or []), *(f.strip() for f in out.splitlines() if f.strip())})

def _confirm_reason(st, task):
    """Why this card waits for the owner before it deploys, or None. False in the contract = no wait; without an entry the merged files decide."""
    flag = (task.get('contract') or {}).get('confirm_before_deploy')
    if flag:
        return 'contract says confirm_before_deploy'
    if flag is False:
        return None
    hit = [f for f in _merged_files(st) if R._submit_mod().visual_default([f])]
    return f'merged diff touches hub-web pages or styles: {", ".join(hit[:5])}' if hit else None

def _to_deploy(st, task, now=None):
    """The step after verify or post. An answer from an earlier round is deleted before a new wait starts."""
    if st.get('confirmed') or not (why := _confirm_reason(st, task)):
        return 'deploy'
    R._note(st, 'confirm-required', why, now)
    with contextlib.suppress(OSError):
        os.remove(R.confirm_file(st['id']))
    st.pop('confirm_since', None)
    return 'confirm'

def _rejected_file(st):
    """A merge that the owner rejected but that may still be on main: a file of its own, because a restart of the card replaces the state file."""
    return os.path.join(R.state_dir('rejected'), f'{st["id"]}.json')

def _drop_rejected(st):
    with contextlib.suppress(FileNotFoundError):
        os.remove(_rejected_file(st))

def still_on_main(st, sha):
    """The merge is on main, not reverted and not in the record of undone deploys: True. No answer from git counts as True: better wait."""
    try:
        r = R.run(['git', '-C', R._repo(st), 'merge-base', '--is-ancestor', sha, main_ref(st)], capture_output=True, text=True, timeout=60)
        if r.returncode == 1 or (R._rgit(st, 'rev-list', '-1', f'--grep=This reverts commit {sha}', main_ref(st)) or '').strip():
            return False
    except (OSError, R.subprocess.SubprocessError):
        return True
    return not (R._repo(st) == R.MAIN and R._undone(sha, R._guard().read_reverted()['reverted']))

def _closed(qid):
    """Closed or no longer in the list of cards; list not readable: False."""
    import nightly
    tasks = (rjson(R.BACKLOG or nightly.BACKLOG) or {}).get('tasks')
    t = next((t for t in tasks if t.get('id') == qid), {'status': 'done'}) if isinstance(tasks, list) else {}
    return t.get('status') == 'done' or bool(t.get('closed_as'))

def _rejected(proj):
    """Id of a card of this project that the owner rejected but that could not be undone on main. Ends with the undo, a new merge or the closing."""
    folder = R.state_dir('rejected')
    for name in sorted(os.listdir(folder)):
        o = rjson(os.path.join(folder, name)) if name.endswith('.json') else None
        if o and (o.get('project') or R.projects.DEFAULT) == proj and still_on_main(o, o['merge_sha']) and not _closed(o['id']):
            return o['id']
    return None

def _unconfirmed(st):
    """Id of another merged card of this project that waits for the owner's yes, or of any (this one too) that was rejected but is still on main."""
    proj = st.get('project') or R.projects.DEFAULT
    waits = [o for q in R.active() if (o := R.load(q)) and R.owner_wait.step(o) == 'confirm']
    waits.extend(R.owner_wait.parked('confirm'))
    return next((o['id'] for o in waits if o['id'] != st['id']
                 and (o.get('project') or R.projects.DEFAULT) == proj), None) or _rejected(proj)

def _step_confirm(st, ans, now):
    if ans.get('answer') == 'confirm':
        _drop_rejected(st)                       # this merge was rejected before and is accepted now
        st.update(step=R.next_step(st, 'ok'), confirmed=True)
        R._note(st, 'confirmed', '', now)
        R.save(st)
        return R._act(st, 'advance', 'The owner confirmed the visual change; deploy next')
    if st.get('merge_sha'):                      # note first, then undo: if the undo fails, all deploys of the project wait (_rejected)
        wjson(_rejected_file(st), {k: st.get(k) for k in ('id', 'project', 'repo', 'merge_sha')})
    return _undo_merge(st, f'The owner rejected the visual change before deploy: {ans.get("reason") or "no reason given"}', 'not deployed', now)
