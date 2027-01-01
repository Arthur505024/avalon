#!/usr/bin/env python3
"""Rescue: put parked cards back to work when main has the fix, a chance failure has cooled down, or quota is back. It calls no model; the card
goes through scope, test and review again. The limits are constants. Switch off: <STATE>/rescue.off. Look: rescue.py status"""
import contextlib, fcntl, json, os, re, subprocess, sys, time

HERE = os.path.dirname(os.path.realpath(__file__))
HERE in sys.path or sys.path.insert(0, HERE)
import nightly, paths, scheduler, wt_git
from rules.start import waits_on

MAX_PER_CARD = 2                 # rescues per card
MAX_PER_DAY = 6                  # per day (UTC+8), all cards together
REASON_LEN = 120                 # same reason = same first 120 characters
TRANSIENT_WAIT_S = 15 * 60
BREAKER_WINDOW_S, BREAKER_COUNT, BREAKER_PAUSE_S = 3600, 3, 6 * 3600
TRANSIENT = ('LockTimeout', 'lock busy', 'timed out', 'timeout', 'Connection reset', 'temporarily unavailable')
TESTS = ('test still failing', 'tests failed', 'tests on main after merge')
QUOTA = ('waiting for quota', 'no quota to dispatch', 'quota exhausted')
NEVER = (('paused', ('paused by the owner', 'paused by arthur', 'paused on board')), ('locked', ('locked area', 'forbidden', 'relaxed-zone')),
         ('scope', ('scope check', 'needs scope:')), ('review', ('second review', 'review still failing')),
         ('refresh', ('refresh failed, caused by this card:',)),
         ('rollback', ('rollback', 'rolled back', 'merge undone', 'post-merge', 'live checks failed')))
# cause of the park (quest_runner.CAUSES) -> kind. 'other' or no cause: look at the text. guard, crash and review are never rescued
REC_KIND = {'test_fail': 'test', 'merge_conflict': 'merge', 'timeout': 'transient', 'build_timeout': 'transient', 'quota': 'quota',
            'guard': 'scope', 'crash': 'crash', 'review_reject': 'review', 'reviewer_failure': 'transient'}


NO_PROJECT = re.compile(r'unknown project (.+)')     # the whole reason of such a park (steps/post_confirm._set_project)


# Trouble with one card that must not stop the others: git or a file, or (ValueError) its project left the settings during the run
CARD_ERRORS = (OSError, ValueError, subprocess.SubprocessError)


def _p(*parts):
    return os.path.join(paths.STATE, *parts)


def _events(st, name):
    return [(i, h) for i, h in enumerate(st.get('history') or []) if isinstance(h, dict) and h.get('event') == name]


def _bare(detail):
    return re.sub(r'^parked at round \d+:\s*', '', str(detail or '')).strip()


def last_park(st):
    parks = _events(st, 'park')
    return parks[-1] if parks else (None, {})


def classify(st, task=None):
    """-> (kind, summary). test / transient / merge / quota / deploy can be rescued; parent-quota follows the child card; others are not rescued."""
    detail = _bare(last_park(st)[1].get('detail'))
    low = detail.lower()
    if st.get('needs_owner'):
        return 'owner', f'waits for the owner: {st.get("reason_code")}'
    if closed(task):
        return 'closed', 'card is closed'
    if task and scheduler.is_paused(task):
        return 'paused', 'paused flag set on card'
    if held(task):
        return 'paused', f'{task.get("paused_reason")}'[:160]
    if landed(st):                                      # before the text matching: the log tail behind the reason may contain any words
        return 'deploy', detail[:160]
    if NO_PROJECT.fullmatch(detail):                    # also before it: the name of a project may contain any words
        return 'project', detail[:160]
    for kind, pats in NEVER:
        if any(p in low for p in pats):
            return kind, detail[:160]
    rec = REC_KIND.get(last_park(st)[1].get('cause'))   # the recorded cause wins: a test failure may also mention quota
    if st.get('children') or low.startswith('child '):
        quota = rec == 'quota' if rec else any(p in low for p in QUOTA)
        return ('parent-quota' if quota else 'parent'), detail[:160]
    if rec:
        return rec, detail[:160]
    if any(p in low for p in QUOTA):
        return 'quota', detail[:160]
    if 'merge failed' in low:
        return 'merge', detail[:160]
    if 'tests on main after merge' not in low and (hit := next((p for p in TRANSIENT if p.lower() in low), None)):
        return 'transient', f'{hit}: {detail[:140]}'
    if any(p in low for p in TESTS):
        return 'test', detail[:160]
    return 'other', detail[:160] or 'unclassified park reason'


def closed(task):
    """Closed: done, or with any closed_as. Neither a rescue nor the release of a chain starts it again."""
    task = task or {}
    return task.get('status') == 'done' or bool(task.get('closed_as'))


def held(task):
    """Paused by a person: automatic paths leave it and its pause fields alone. Resuming by hand (Retry on the board) still works.
    Forms: the flag paused; paused_by; paused_reason as an object with owner; or status paused with a text that starts with 'paused by'."""
    task = task or {}
    why = task.get('paused_reason')
    return bool(scheduler.is_paused(task) or task.get('paused_by') or isinstance(why, dict) and why.get('owner')
                or task.get('status') == 'paused' and isinstance(why, str) and why.strip().casefold().startswith('paused by'))


def slots_full(qid, task, step, cfg, tasks):
    """'used/cap' when the step needs a slot and none is free, else None. The same check as for a manual resume."""
    if step in scheduler.FREE_STEPS:
        return None
    task, d = task or {'id': qid}, _p('quest-runs')
    steps = {n[:-5]: scheduler.slot_step(nightly.rjson(os.path.join(d, n))) for n in os.listdir(d)
             if n.endswith('.json') and n[:-5] != qid} if os.path.isdir(d) else {}
    running = [r for r in scheduler.dispatch_running(tasks) if r['id'] != qid]
    used = scheduler.live_slots(running, steps, tasks, joining=task)
    cap = scheduler.slot_cap(cfg, task.get('priority') or 'P2', 'wip_live')
    return f'{used}/{cap}' if used >= cap else None


def _wait_note(rst, qid, step, full, kind):
    """No free slot: the card stays where it is until the next tick. Logged once per card and count."""
    waits = rst.setdefault('slot_waits', {})
    if waits.get(qid) == full:
        return []
    waits[qid] = full
    return [{'id': qid, 'action': 'rescue-wait', 'step': 'parked', 'reason': f'rescue-wait: slots full ({full}); {kind} rescue to {step} retries next tick'}]


def _git(cwd, *args):
    return wt_git.run(cwd, *args, errors='replace', timeout=60)


def _repo(st):
    return st.get('repo') or paths.CORE


def _main(st):
    """The branch the card is merged into ("main" below): the same ref as for the scope check and the merge. ValueError when the project is not known now:
    never guess a name, since an old branch `main` may still exist and would be merged into the card."""
    return __import__('quest_runner')._base(st)


# No restart (3), timeout, process gone; for the full suite before a deploy only the last two. Exit code 1 and really failed tests are for a person
DEPLOY_ONLY = re.compile(r'(?:deploy failed|NOT DEPLOYED: full suite on main failed before deploy) \((?:timeout|died)\)|deploy failed \(3\)')


def _on_main(st):
    """The merge of this card is still on main and was not undone."""
    m, repo = st.get('merge_sha'), _repo(st)
    if not m or st.get('reverted_merge') == m:
        return False
    try:
        main = _main(st)
    except ValueError:                                  # project not known now: cannot tell; nothing goes on without it anyway
        return False
    runner = __import__('quest_runner')
    if runner._undone(m, runner._guard().read_reverted()['reverted']):      # files restored without a revert commit are only in this record
        return False
    rv = _git(repo, 'rev-list', '-1', f'--grep=This reverts commit {m}', main)
    return _git(repo, 'merge-base', '--is-ancestor', m, main).returncode == 0 and rv.returncode == 0 and not rv.stdout.strip()


def landed(st):
    """Merged and verified, only the deploy is missing: True. The branch is gone, so it can resume only at deploy, not at scope / build."""
    return bool(DEPLOY_ONLY.match(_bare(last_park(st)[1].get('detail')))) and _on_main(st)


def main_advanced(st, park_ts):
    """main has new commits since the park that the branch lacks. The revert of this card itself does not count (else: merge, undo, again)."""
    repo, br, main = _repo(st), f'avalon/{st.get("wt")}', _main(st)
    if (rv := st.get('revert_sha')) and st.get('reverted_merge') == st.get('merge_sha'):
        since = _git(repo, 'rev-list', '-1', f'{rv}..{main}')
        if since.returncode == 0 and not since.stdout.strip():
            return False, f'{main} has no new commit since this card was reverted'
    if not st.get('wt') or _git(repo, 'rev-parse', '--verify', '--quiet', br).returncode:
        return False, f'branch {br} not found'
    ct = _git(repo, 'log', '-1', '--format=%ct', main).stdout.strip()
    if not ct.isdigit() or int(ct) <= park_ts:
        return False, f'{main} has no new commit since park'
    if _git(repo, 'merge-base', '--is-ancestor', main, br).returncode == 0:
        return False, f'branch already contains {main}'
    return True, f'{main} has new commits since park'


def merge_main(st):
    """Merge main into the branch, in its work copy. None on success; on a conflict the merge is undone and the reason returned."""
    repo, wt, main = _repo(st), st['wt'], _main(st)
    wt_dir = os.path.join(paths.WORKTREES, wt)
    if not os.path.isdir(wt_dir):
        _git(repo, 'worktree', 'prune')
        if (r := _git(repo, 'worktree', 'add', wt_dir, f'avalon/{wt}')).returncode:
            return f'could not attach worktree: {(r.stderr or r.stdout).strip()[:200]}'
    ident = ('-c', 'user.name=avalon', '-c', 'user.email=avalon@localhost')
    undone = 'tests on main after merge' in _bare(last_park(st)[1].get('detail')).lower() and st.get('merge_sha')
    if undone:                                     # main holds a revert of this card, which would wipe out its change: revert the revert
        rev = _git(repo, 'log', '-1', '--format=%H', main, f'--grep=This reverts commit {st["merge_sha"]}').stdout.strip()
        if not rev:
            return f'revert of merge {str(st["merge_sha"])[:7]} not found on {main}; not rescued'
        head = _git(wt_dir, 'rev-parse', 'HEAD').stdout.strip()
    r = _git(wt_dir, *ident, 'merge', '--no-edit', main)
    if r.returncode == 0:
        if undone and not _git(wt_dir, 'log', '-1', '--format=%H', f'--grep=This reverts commit {rev}').stdout.strip():
            if (v := _git(wt_dir, *ident, 'revert', '--no-edit', rev)).returncode:
                _git(wt_dir, 'revert', '--abort')
                _git(wt_dir, 'reset', '--hard', head)
                # The same conflict would come at every rescue. Do not park: at scope, the reapply step hands the files to the builder
                st.update(reverted_merge=st.get('reverted_merge') or st['merge_sha'], revert_sha=rev,
                          reapply_sha=None, redo_conflict=None, redo_brief=None, redo_conflict_sha=None, redo_stage=None)
        return None
    if _git(wt_dir, 'merge', '--abort').returncode:
        _git(wt_dir, 'reset', '--merge')
    tail = (r.stdout or r.stderr or 'conflict').strip().splitlines()[-1:] or ['conflict']
    return f'merge {main} conflict, aborted: {tail[0][:200]}'


def _branch_changed(st):
    """Files the branch really changed, counted like the scope check (both names of a rename). No branch, or git not readable: None, no block."""
    try:
        return __import__('quest_runner')._changed_names(st)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _scope_drift(st, changed):
    """The branch now changes other files than the last scope check noted: the reason, else None. Build output of the scheduler is left out."""
    built = __import__('quest_runner')._is_build_output
    had, now = ({f for f in fs or [] if isinstance(f, str) and not built(f, st)} for fs in (st.get('files'), changed))
    if not st.get('files') or had == now:
        return None
    return '; '.join(f'{what} file(s): {", ".join(sorted(fs)[:5])}' for what, fs in (
        ('branch diff dropped previously delivered', had - now), ('branch changes unrecorded', now - had)) if fs)


def _lacking(detail, roster):
    """Vendors that the reason of the park names as out of quota ('waiting for quota: codex, gemini has no quota ...'), else any roster name in
    it."""
    names = [a.get('agent') for a in roster['agents'] if isinstance(a, dict) and a.get('agent')]
    if m := re.search(r'waiting for quota:\s*([\w ,.-]+?)\s+has no quota', detail, re.I):
        return [v.strip() for v in m.group(1).split(',') if v.strip()]
    if m := re.search(r'no quota to dispatch:\s*([\w ,.-]+?)\s*(?:\(|$)', detail, re.I):
        return [v.strip() for v in m.group(1).split(',') if v.strip()]
    head = detail.split('ladder otherwise exhausted')[0]
    return [n for n in names if re.search(rf'\b{re.escape(n)}\b', head, re.I)]


def _vendor_ready(vendor, model, st, task, park_ts, now, cfg, roster):
    entry = next((a for a in roster['agents'] if isinstance(a, dict) and a.get('agent') == vendor), None)
    if not entry or not entry.get('ready'):
        return f'{vendor}: not ready'
    q = entry.get('quota') or {}
    ts = [t for t in [q.get('checked_at'), roster.get('checked_at')] + [w.get('checked_at') for w in q.get('windows') or []
          if isinstance(w, dict)] if isinstance(t, (int, float))]
    read_at = max(ts) if ts else 0
    if read_at <= park_ts:
        return f'{vendor}: quota reading not newer than park'
    if now - read_at > scheduler.QUOTA_STALE_S:
        return f'{vendor}: quota reading is stale'
    t = dict(task or {}, grade=(task or {}).get('grade') or st.get('grade') or 'dev')
    if why := scheduler.quota_gate(t, cfg or {}, now, roster, vendor):
        return f'{vendor}: {why}'
    if model and (why := __import__('quest_runner').model_quota(t, cfg or {}, (vendor, model), now, roster)[1]):
        return f'{vendor}: {why}'                       # the weekly window of the model may be the reason of the park
    return None


def quota_ready(st, task, park_ts, now, cfg, roster, detail=''):
    """Is quota back? Same roster and quota_gate as at a start, and the reading must be newer than the park.
    Checked: the vendor of the builder with its model window, and every vendor that the reason of the park names."""
    if not isinstance(roster, dict) or not isinstance(roster.get('agents'), list):
        return False, 'roster unreadable'
    v = st.get('crew') or st.get('built_by')            # the builder's vendor, else as quest_runner chooses
    crew = list(v) if isinstance(v, (list, tuple)) else [v, None] if v else list(__import__('quest_runner')._crew(task or {}, cfg))
    need = [(crew[0], crew[1] if len(crew) > 1 else None)]
    need += [(n, None) for n in _lacking(detail, roster) if n != crew[0]]
    for vendor, model in need:
        if why := _vendor_ready(vendor, model, st, task, park_ts, now, cfg, roster):
            return False, why
    return True, f'{", ".join(n for n, _ in need)} has quota (read after park)'


def evaluate(st, task, now, used_today, rst, cfg, roster):
    """{kind, will, reason}; will = everything is ready, the card can go on."""
    kind, summary = classify(st, task)
    idx, pk = last_park(st)
    park_ts, rescues = pk.get('ts') or 0, len(_events(st, 'rescue'))
    out = {'id': st['id'], 'kind': kind, 'park_ts': park_ts, 'used': rescues, 'will': False}
    if kind == 'project':                               # no failure of the card: no limit and no count
        why = _project_missing(st, task)
        return dict(out, will=not why, reason=why or f'{summary[len("unknown "):]} is back')
    if kind not in ('test', 'transient', 'merge', 'quota', 'deploy'):
        return dict(out, final=True, reason=summary if kind != 'parent-quota' else f'waits for child: {summary}')
    try:
        __import__('quest_runner')._proj(st)
    except ValueError as e:                             # its main branch is not known now: merge nothing into the card
        return dict(out, reason=str(e))
    if rescues >= MAX_PER_CARD:
        return dict(out, final=True, reason=f'already rescued {rescues}/{MAX_PER_CARD} times')
    prev = [h for i, h in _events(st, 'park') if i < max([i for i, _ in _events(st, 'rescue')] or [-1])]
    if kind != 'quota' and prev and _bare(prev[-1].get('detail'))[:REASON_LEN] == _bare(pk.get('detail'))[:REASON_LEN]:
        return dict(out, final=True, reason='same park reason as before last rescue')
    if used_today >= MAX_PER_DAY:
        return dict(out, reason=f'daily limit reached ({used_today}/{MAX_PER_DAY})')
    if kind in ('transient', 'deploy'):
        ok, why = now - park_ts >= TRANSIENT_WAIT_S, f'waited {int(now - park_ts)}s of {TRANSIENT_WAIT_S}s'
    elif kind == 'quota':
        ok, why = quota_ready(st, task, park_ts, now, cfg, roster, _bare(pk.get('detail')))
    else:
        ok, why = main_advanced(st, park_ts)
    if ok and kind != 'deploy' and rst.get('conflicts', {}).get(st['id']) == _git(_repo(st), 'rev-parse', _main(st)).stdout.strip():
        ok, why = False, f'merge with this {_main(st)} already conflicted'      # every kind that merges main: no second try after a conflict with it
    return dict(out, will=ok, reason=f'{why}; {summary}' if ok and kind != 'quota' else why)


def _project_missing(st, task):
    """Why the project of a card parked as "unknown project" is still not known, or None; then a card with a branch has its repo again.
    Without a branch the card starts anew, so the project that the work list names now counts."""
    name = st.get('project') if st.get('wt') else (task or {}).get('project')
    return __import__('quest_runner')._set_project(st, {'project': name})


def _projects_back(now, backlog, exclude):
    """Cards parked as "unknown project" whose project is known again. Nothing had run: back to the queue, without the old state. An adopted
    branch goes on at scope, in the same round, once a slot is free (post_confirm._slot_wait); until then it is blocked and holds none.
    Not a rescue and not a start: quiet hours, the breaker and the limits do not count here."""
    from rules import blocked
    tasks = {t.get('id'): t for t in (nightly.rjson(backlog) or {}).get('tasks') or [] if isinstance(t, dict)}
    acts, twins = [], _twins()
    for st in _parked():
        qid, task = st['id'], tasks.get(st['id'])
        if qid in exclude or qid in twins or not task or classify(st, task)[0] != 'project' or _project_missing(st, task):
            continue
        step, why = 'scope' if st.get('wt') else 'todo', f'project {st["project"]} is known again'
        try:
            _unpause(backlog, [qid])                     # first: after a crash in between, the next tick finds the parked card and repeats this
        except (OSError, ValueError):                    # work list not writable now: the card stays parked until the next tick
            continue
        if st.get('wt'):
            blocked.mark(st, 'start_denied', __import__('quest_runner').NO_SLOT, now)
            _move_back(st, step, why, now, event='project-back', resume_step=step)
        else:
            os.remove(_p('quest-runs', 'parked', f'{qid}.json'))
        acts.append({'id': qid, 'action': 'project-back', 'step': step, 'reason': why})
    return acts


def _move_back(st, step, detail, now, mark=None, event='rescue', note=None, keep_fail=False, **extra):
    if st.get('refresh_tests') or st.get('refresh_running'):
        __import__('quest_runner').clear_refresh_check(st)    # old records may hold the state of a rerun on main
    if step != 'merge':
        for key in ('refreshed', 'refresh_head', 'refresh_wait', 'refresh_fix_card'):
            st.pop(key, None)
    if (st.get('blocked_by') or {}).get('code') == 'scope_held':   # waited for a path: widen_check asks again before the build
        from rules import blocked
        blocked.clear(st, now)
        st.pop('resume_step', None)
    __import__('quest_runner').drop_owner(st)    # an old question to the owner would win over the step given here
    st.update(step=step, pid=None, log=None, **({} if keep_fail else {'fail': None}), **extra)
    st.pop('review_failed_by', None)          # after a rescue every reviewer may be tried again
    for key in ('tt_done', 'refresh_fix', 'refresh_fix_crew', 'verify_env_retry', 'verify_errors'):  # once per run: a new run gets them again
        st.pop(key, None)
    if step == 'deploy':
        st.pop('full_verified', None)         # no full pass for this tree of main yet: run it in a test slot, not in deploy.sh under its time limit
    st.setdefault('history', []).append({'ts': int(now), 'step': step, 'round': st.get('round') or 1, 'event': event,
                                         'detail': detail, **({'with_child': mark} if mark else {}), **(note or {})})
    nightly.wjson(_p('quest-runs', f'{st["id"]}.json'), st)
    with contextlib.suppress(FileNotFoundError):
        os.remove(_p('quest-runs', 'parked', f'{st["id"]}.json'))


def _unpause(backlog, ids):
    """Set rescued cards, and the followers parked with them, back to todo, so that their mothership does not find them paused."""
    follow = {f'chain predecessor {i} parked' for i in ids}

    def fn(tasks):              # locked read, change, write; a bad file raises and stays as it is. Named ids are released, paused followers are not
        done = []
        for t in tasks:
            if t.get('status') != 'paused' or closed(t):
                continue
            explicit = t.get('id') in ids
            follow_hit = isinstance(t.get('paused_reason'), str) and t['paused_reason'] in follow
            if not (explicit or follow_hit) or follow_hit and not explicit and held(t):
                continue
            t['status'] = 'todo'
            t.pop('paused_reason', None)
            t.pop('paused_by', None)
            done.append(t.get('id'))
        return done
    return nightly.backlog_edit(backlog, fn)


CHAIN_RE = re.compile(r'^chain predecessor (\S+) (?:parked$|was rolled back after landing)')


def _merged(qid, tasks):
    """Is the predecessor merged? Done in the work list, or in done/, or past its merge (the steps the scheduler counts as merged). Not when it was
    closed without a merge (cancelled, replaced, folded in, expired)."""
    task = tasks.get(qid) or {}
    if task.get('closed_as') in scheduler.DROPPED_STATES:
        return False
    if task.get('status') == 'done' or os.path.exists(_p('quest-runs', 'done', f'{qid}.json')):
        return True
    st = nightly.rjson(_p('quest-runs', f'{qid}.json'))
    return isinstance(st, dict) and st.get('step') in ('deploy', 'done')


CHILD_RE = re.compile(r'^child (\S+) was parked:')        # _bare removes the blank when the child card gave no reason


def _child_done(qid, tasks):
    """Child card merged, for a parked mothership. Cancelled, replaced, folded in or expired does not count: a person decides then."""
    return _merged(qid, tasks)


def chain_unpause(now, backlog, exclude=(), cfg=None):
    """Once a tick (scheduler lock): cards paused by "chain predecessor X parked / was rolled back" go back to todo once X is merged. A mothership
    parked only for these cards goes back to children. Not moved: X not merged, card closed, paused by a person or for another reason.
    A card with both a running and a parked copy (power cut between two writes) waits; the rescue run compares the histories first."""
    data = nightly.rjson(backlog) or {}
    tasks = {t.get('id'): t for t in data.get('tasks') or [] if isinstance(t, dict)}
    twins = _twins()
    parked = {st['id']: st for st in _parked()}
    acts, back = [], []
    for qid, t in tasks.items():
        m = CHAIN_RE.match(str(t.get('paused_reason') or ''))
        if (t.get('status') != 'paused' or not m or qid in exclude or qid in twins or (parked.get(qid) or {}).get('needs_owner')
                or held(t) or closed(t)):
            continue
        preds = waits_on({'id': qid, 'after': m[1]}, tasks)      # when m[1] was closed: the card that took its work over
        if not all(_merged(p, tasks) for p in preds):
            continue
        why = f'chain predecessor {preds[0]} merged; back to todo' if preds else f'took over its chain predecessor {m[1]}; back to todo'
        if (st := parked.get(qid)) and (full := slots_full(qid, t, 'scope' if st.get('wt') else 'build', cfg or scheduler.load_config(), tasks)):
            rst = nightly.rjson(_p('rescue.json'))
            rst = rst if isinstance(rst, dict) else {}
            if note := _wait_note(rst, qid, 'scope' if st.get('wt') else 'build', full, 'chain-unpause'):
                nightly.wjson(_p('rescue.json'), rst)
                acts += note
            continue
        if st:                                           # it had started: merge main in, then go on at scope
            try:
                err = merge_main(st) if st.get('wt') else None
            except CARD_ERRORS as e:                     # only this card waits: the ones moved before it still get their work list entry
                rst = nightly.rjson(_p('rescue.json'))
                rst = rst if isinstance(rst, dict) else {}
                if note := _wait(rst, qid, f'{type(e).__name__}: {e}'):
                    nightly.wjson(_p('rescue.json'), rst)
                    acts += note
                continue
            if err:
                acts.append({'id': qid, 'action': 'chain-unpause-conflict', 'step': 'parked', 'reason': err[:500]})
                continue
            _move_back(st, 'scope' if st.get('wt') else 'build', why, now)
        back.append(qid)
        acts.append({'id': qid, 'action': 'chain-unpause', 'step': 'todo', 'reason': why})
    for pst in parked.values():                          # no child card is paused any more: back to children, once
        kids = pst.get('children') or []
        detail = _bare(last_park(pst)[1].get('detail'))
        if not kids or not detail.startswith('child ') or pst['id'] in exclude or pst['id'] in twins or pst.get('needs_owner') \
                or closed(tasks.get(pst['id'])) or held(tasks.get(pst['id'])):
            continue
        x = (m := CHILD_RE.match(detail)) and m[1] in kids and m[1]
        if x and (tasks.get(x) or {}).get('closed_as') in scheduler.DROPPED_STATES:
            continue                                     # the child card was dropped or replaced: a person decides
        if x and _child_done(x, tasks):                  # the child card is merged, by whatever way
            why = reason = f'child {x} merged; back to children'   # if another one is paused, that step parks it again
            if others := [k for k in kids if k != x and (tasks.get(k) or {}).get('status') == 'paused' and k not in back]:
                reason += f'; child {others[0]} still paused, children step re-parks on it'
            _move_back(pst, 'children', why, now, mark=x)   # with_child: not counted as rescued and parked again
        elif 'chain predecessor' in detail:              # paused by a chain: the mothership follows its child cards
            if any((tasks.get(k) or {}).get('status') == 'paused' and k not in back for k in kids):
                continue
            reason = 'children unpaused; back to children'
            _move_back(pst, 'children', 'parent: chain-paused children back to todo', now)
        else:                                            # child card parked or not merged: leave it
            continue
        back.append(pst['id'])
        acts.append({'id': pst['id'], 'action': 'chain-unpause', 'step': 'children', 'reason': reason})
    if back:
        _unpause(backlog, back)
    return acts


def _hist(st):
    return [h for h in (st.get('history') or []) if isinstance(h, dict)]


def _further(a, b):
    """>0: the history of a goes further than b: one continues the other, else the time of the last entry decides, then the length."""
    ha, hb = _hist(a), _hist(b)
    if len(ha) > len(hb) and ha[:len(hb)] == hb:
        return 1
    if len(hb) > len(ha) and hb[:len(ha)] == ha:
        return -1
    ta, tb = (ha[-1].get('ts') if ha else None), (hb[-1].get('ts') if hb else None)
    if isinstance(ta, (int, float)) and isinstance(tb, (int, float)) and ta != tb:
        return 1 if ta > tb else -1
    return (len(ha) > len(hb)) - (len(hb) > len(ha))


def _load(path):
    try:
        with open(path) as f:
            st = json.load(f)
    except (OSError, ValueError) as e:
        return None, e
    return (st, None) if isinstance(st, dict) else (None, ValueError('not a card'))


def _paths(qid):
    return _p('quest-runs', f'{qid}.json'), _p('quest-runs', 'parked', f'{qid}.json')


def _twins():
    """Ids with both a running and a parked copy. The chain does not move them now, so that a shorter history cannot replace the other."""
    d = _p('quest-runs', 'parked')
    try:
        names = os.listdir(d)
    except OSError:
        return set()
    return {n[:-5] for n in names if n.endswith('.json') and os.path.exists(_p('quest-runs', n))}


def _wait(rst, qid, why):
    """Note the same reason for the same card only once; the next tick tries again. With rst None repeats are not filtered."""
    why = str(why).replace('\n', ' ')[:300]
    if rst is not None:
        waits = rst.setdefault('slot_waits', {})
        if waits.get(qid) == why:
            return []
        waits[qid] = why
    return [{'id': qid, 'action': 'rescue-wait', 'step': 'parked', 'reason': f'rescue-wait: {why}; retries next tick'}]


def _split_qid(qid, rst=None):
    """Both copies exist (power cut between two writes): keep the one whose history goes further, delete the other, note it. Unreadable: skip."""
    run_p, park_p = _paths(qid)
    if not os.path.exists(park_p):
        return [], False
    park, err_p = _load(park_p)
    if err_p or park is None or park.get('id') != qid:
        return _wait(rst, qid, f'cannot read: {err_p or "not a card"}'), True
    if not os.path.exists(run_p):
        return [], False
    run, err_r = _load(run_p)
    if err_r or run is None:
        return _wait(rst, qid, f'cannot read: {err_r or "not a card"}'), True
    diff = _further(run, park)
    if not diff:
        return _wait(rst, qid, 'running and parked copies; neither history goes further'), True
    keep_run = diff > 0
    os.remove(park_p if keep_run else run_p)
    which = 'running' if keep_run else 'parked'
    return [{'id': qid, 'action': 'rescue-copy', 'step': which,
             'reason': f'kept the {which} copy and removed the other; its history goes further'}], keep_run


def _split_copies(rst=None):
    d, notes, skip = _p('quest-runs', 'parked'), [], set()
    try:
        names = os.listdir(d)
    except FileNotFoundError:
        return notes, skip          # no folder for parked cards yet: there are none; this is not a read error
    except OSError as e:
        return _wait(rst, None, f'cannot read: {e}'), skip
    for n in names:
        if n.endswith('.json'):
            got, sk = _split_qid(n[:-5], rst)
            notes += got
            sk and skip.add(n[:-5])
    return notes, skip


def _parked():
    d, out = _p('quest-runs', 'parked'), []
    with contextlib.suppress(OSError):
        for n in os.listdir(d):
            st = nightly.rjson(os.path.join(d, n)) if n.endswith('.json') else None
            if isinstance(st, dict) and st.get('id') == n[:-5]:
                out.append(st)
    return sorted(out, key=lambda st: (last_park(st)[1].get('ts') or 0, st['id']))


def _reparked(cards, now, since):
    """How many cards were rescued and parked again within an hour."""
    n = 0
    for st in cards:
        rs = [h.get('ts') or 0 for _, h in _events(st, 'rescue') if not h.get('with_child')]
        p = last_park(st)[1].get('ts') or 0
        n += bool(rs and since < p and rs[-1] < p and now - rs[-1] <= BREAKER_WINDOW_S and now - p <= BREAKER_WINDOW_S)
    return n


def _today(rst, now):
    return rst.get('count', 0) if rst.get('day') == scheduler._tpe_day(now) else 0


def _log(acts, now):
    with open(_p('scheduler-actions.jsonl'), 'a') as f:
        for a in acts:
            f.write(json.dumps(dict(ts=time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(now)), **a), ensure_ascii=False) + '\n')


def metrics():
    """orchestration/metrics.py, loaded by its path, because sim/metrics.py has the same name."""
    if 'avalon_metrics' not in sys.modules:
        import importlib.util
        spec = importlib.util.spec_from_file_location('avalon_metrics', os.path.join(HERE, 'metrics.py'))
        spec.loader.exec_module(sys.modules.setdefault('avalon_metrics', importlib.util.module_from_spec(spec)))
    return sys.modules['avalon_metrics']


def tick(now=None, cfg=None, backlog=None, locked=False, exclude=()):
    """Once a tick. locked=True: scheduler.tick() holds scheduler.lock and logs the actions. Alone it takes the lock and logs them itself."""
    now = time.time() if now is None else now
    with contextlib.suppress(Exception):          # once a day: sort the manual resumes, find rule candidates
        metrics().daily(now, backlog)
    if os.path.exists(_p('rescue.off')):
        return []
    quiet = scheduler.in_quiet(scheduler.taipei_hm(now))
    os.makedirs(paths.STATE, exist_ok=True)
    with open(_p('scheduler.lock'), 'a') as lk:
        if not locked:
            try:
                fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return []
        acts = _tick(now, cfg or scheduler.load_config(), backlog or scheduler.BACKLOG, set(exclude), quiet)
        acts and not locked and _log(acts, now)
        return acts


def _tick(now, cfg, backlog, exclude, quiet=False):
    known = _projects_back(now, backlog, exclude)
    return known + ([] if quiet else _rescue_cards(now, cfg, backlog, exclude | {a['id'] for a in known}))


def _rescue_cards(now, cfg, backlog, exclude):
    rst = nightly.rjson(_p('rescue.json'))
    rst = rst if isinstance(rst, dict) else {}
    if (rst.get('paused_until') or 0) > now:
        return []
    copy_notes, skip = _split_copies(rst)          # two copies: keep the longer history first; an unreadable one is noted and does not stop the run
    cards = [st for st in _parked() if st['id'] not in exclude and st['id'] not in skip and not st.get('needs_owner')]
    if (n := _reparked(cards, now, rst.get('tripped_at') or 0)) >= BREAKER_COUNT:
        why = f'{n} rescued cards parked again within 1h; rescue paused 6h'
        nightly.wjson(_p('rescue.json'), dict(rst, paused_until=int(now + BREAKER_PAUSE_S), tripped_at=int(now), paused_reason=why))
        return copy_notes + [{'id': None, 'action': 'rescue-paused', 'step': 'parked', 'reason': why}]
    tasks = {t.get('id'): t for t in (nightly.rjson(backlog) or {}).get('tasks') or [] if isinstance(t, dict)}
    cards = [st for st in cards if not closed(tasks.get(st['id']))]   # closed cards are not rescued (replaced, merged into another, expired, done)
    roster, used = nightly.rjson(_p('roster.json')), _today(rst, now)
    skipped, conflicts = rst.setdefault('skipped', {}), rst.setdefault('conflicts', {})
    acts, notes, back = [], [], []
    for st in cards:
        if st['id'] in back:
            continue
        try:
            ev = evaluate(st, tasks.get(st['id']), now, used, rst, cfg, roster)
        except CARD_ERRORS as e:
            notes += _wait(rst, st['id'], f'{type(e).__name__}: {e}')
            continue
        qid, sig = st['id'], f'{ev["park_ts"]}:{"transient" if ev["kind"] == "deploy" else ev["kind"]}'     # the board knows only the four kinds
        if ev['kind'] == 'project':                    # _projects_back has looked at it
            continue
        if not ev['will']:
            if ev.get('final') and ev['kind'] != 'parent-quota' and skipped.get(qid) != sig:
                skipped[qid] = sig
                notes.append({'id': qid, 'action': 'rescue-skip', 'step': 'parked', 'reason': f'{ev["kind"]}: {ev["reason"]}'[:500]})
            continue
        # read-only kinds start again
        step = scheduler.pipelines.PIPELINES[k]['start'] if (k := st.get('kind') or 'change') != 'change' else 'scope' if st.get('wt') else 'build'
        step = 'deploy' if ev['kind'] == 'deploy' else step
        if full := slots_full(qid, tasks.get(qid), step, cfg, tasks):     # no free slot: try again next tick
            notes += _wait_note(rst, qid, step, full, ev['kind'])
            continue
        try:                                           # an error skips only this card: earlier rescues are still written back and counted
            err = merge_main(st) if st.get('wt') and step != 'deploy' else None
            if err:
                conflicts[qid] = _git(_repo(st), 'rev-parse', _main(st)).stdout.strip()
        except CARD_ERRORS as e:
            notes += _wait(rst, qid, f'{type(e).__name__}: {e}')
            continue
        rst.get('slot_waits', {}).pop(qid, None)
        if err:
            _park_event(st, f'rescue ({ev["kind"]}) refused: {err}', now)       # the history shows this conflict too
            notes.append({'id': qid, 'action': 'rescue-conflict', 'step': 'parked', 'reason': f'{ev["kind"]}: {err}'[:500],
                          'cause': 'merge_conflict'})
            continue
        conflicts.pop(qid, None)
        detail = f'{ev["kind"]}: {ev["reason"]}'[:1000]
        _move_back(st, step, detail, now, **({} if step == 'deploy' else {'round': 1}), **({'climbed': []} if ev['kind'] == 'quota' else {}))
        back.append(qid)
        used += 1
        for pst in cards if ev['kind'] == 'quota' else ():        # its mothership was parked for the same quota: back to children
            if pst['id'] not in back and qid in (pst.get('children') or []) and classify(pst, tasks.get(pst['id']))[0] == 'parent-quota':
                _move_back(pst, 'children', f'parent: child {qid} rescued (quota)', now, mark=qid)
                back.append(pst['id'])
                detail += f'; parent {pst["id"]} back to children'
        acts.append({'id': qid, 'action': 'rescue', 'step': step, 'reason': detail[:500]})
    if back:
        with contextlib.suppress(OSError, ValueError):
            _unpause(backlog, back)
    rst.update(day=scheduler._tpe_day(now), count=used)
    nightly.wjson(_p('rescue.json'), rst)
    return copy_notes + notes + acts


CJK = r'[\u3000-\u30ff\u3400-\u9fff\uf900-\ufaff\uff00-\uffef]'
ENGLISH = (('節點沒回應', 'the node did not answer'), ('上線失敗被退回,合併已撤銷 ', ''))     # fixed park reasons of steps/; the second has its English behind it


def _english(text):
    """A reason for status(). Recorded reasons can hold any words (a person, a node, an old record): what has no English here becomes [...]."""
    for zh, en in ENGLISH:
        text = text.replace(zh, en)
    short = re.sub(rf'{CJK}+(?:\s*{CJK}+)*', '[...]', text)
    return short if short == text else f'{short} (not in English; full text on the card)'


def status(now=None):
    now = time.time() if now is None else now
    rst = nightly.rjson(_p('rescue.json'))
    rst = rst if isinstance(rst, dict) else {}
    hm, used = scheduler.taipei_hm(now), _today(rst, now)
    block = ('rescue.off exists' if os.path.exists(_p('rescue.off')) else f'quiet hours ({hm} Taipei)'
             if scheduler.in_quiet(hm) else 'breaker paused' if (rst.get('paused_until') or 0) > now else '')
    tasks = {t.get('id'): t for t in (nightly.rjson(scheduler.BACKLOG) or {}).get('tasks') or [] if isinstance(t, dict)}
    cfg, roster, sim = scheduler.load_config(), nightly.rjson(_p('roster.json')), used
    lines = [f'rescued today: {used}/{MAX_PER_DAY} (Taipei {time.strftime("%m-%d", time.gmtime(now + 28800))} {hm})' + (f'; paused now: {block}' if block else '')]
    for st in _parked():
        ev = evaluate(st, tasks.get(st['id']), now, sim, rst, cfg, roster)
        back = ev['kind'] == 'project'                 # only the switch stops it, and it does not count
        will = ev['will'] and not (block.startswith('rescue.off') if back else block)
        sim += will and not back
        lines.append(f'- {st["id"]} | {ev["kind"]} | will resume: {"yes" if will else "no"} | rescued {ev["used"]}/{MAX_PER_CARD} | {_english(ev["reason"][:200])}')
    return '\n'.join(lines if len(lines) > 1 else lines + ['(no parked cards)'])


CAUSES = {  # why a manual resume; metrics.py counts them weekly. 'other' needs --why
          'stale_pause_after_merge': 'card or child left paused after its chain predecessor merged',
          'sandbox_artifact': 'a file made inside the build sandbox (state dir unreadable) got the card rejected',
          'flaky_check': 'a test or check failed by chance and passes when rerun',
          'quota_window': 'parked for quota and the window has reset',
          'main_moved': 'main changed under the branch (conflict or the fix landed on main)',
          'wrong_contract': 'the card contract was wrong and has been corrected',
          'owner_request': 'the owner asked for the card to continue',
          'other': 'none of the above; --why must say what'}
LOCK_WAIT_S = 120


REBUILD_STEPS = ('build', 'scope')     # a resume at one of these builds again
LANDED_STEPS = ('verify', 'post', 'deploy')     # steps after the merge: the branch is gone, no need to merge main into it
SECOND_REJECT = 'second review still REJECT:'
SECOND_TAG = '(複審仍退件) '


def _last_review_blockers(st):
    """The last rejection before a resume -> (blockers that are still open, blockers that a newer review found fixed). After a second rejection
    (its text is in the reason of the park) only its points count: what it did not repeat is fixed, and the builder should not see it again.
    Without a newer review: the blockers of the first one, and those an earlier resume brought along."""
    old = {}                                                   # each point once; brought-along ones carry a mark
    for b in [*str(st.get('review_blockers') or '').splitlines(), *(st.get('blockers') or [])]:
        if b := str(b).strip():
            old.setdefault(b.removeprefix(SECOND_TAG), b)
    old = list(old.values())
    for h in reversed(st.get('history') or []):
        if h.get('event') in ('accepted', 'resume'):           # only reviews after this; older points are in review_blockers
            break
        if SECOND_REJECT in (d := str(h.get('detail') or '')):
            latest = list(dict.fromkeys(b.strip() for b in d.split(SECOND_REJECT, 1)[1].split(' | ') if b.strip()))
            fixed = [b for b in old if b.removeprefix(SECOND_TAG) not in latest]
            return '\n'.join(SECOND_TAG + b for b in latest), fixed
    return '\n'.join(old), []


def _drop_fixed(fail, fixed):
    """The failure text of the last round without the blockers that a newer review found fixed."""
    gone = {b.removeprefix(SECOND_TAG) for b in fixed}
    return '\n'.join(ln for ln in str(fail).splitlines() if ln.strip() not in gone) if fail and gone else fail


def resume(qid, step, cause, why='', actor=None, fresh=False, force=False, now=None, cfg=None, backlog=None,
           locked=False, crew=None):
    """Resume by hand (docs/manual-resume.md). Returns the action for scheduler-actions.jsonl.
    locked=True: the caller holds scheduler.lock and logs it. crew=[vendor, model]: another builder."""
    now = time.time() if now is None else now
    for bad, msg in ((cause not in CAUSES, f'cause must be one of: {", ".join(CAUSES)}'),
                     (cause == 'other' and not (why or '').strip(), "cause 'other' needs --why"),
                     (step == 'test', "refusing step 'test': it only polls tests already running; resume from 'scope'")):
        if bad:
            raise ValueError(msg)
    cfg, backlog = cfg or scheduler.load_config(), backlog or scheduler.BACKLOG
    os.makedirs(paths.STATE, exist_ok=True)
    with (contextlib.nullcontext() if locked else open(_p('scheduler.lock'), 'a')) as lk:
        if lk is not None:
            for _ in range(LOCK_WAIT_S):
                with contextlib.suppress(OSError):
                    fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                time.sleep(1)
            else:
                raise RuntimeError('scheduler lock busy; try again')
        copy_notes, _skip = _split_qid(qid)       # two copies: keep the one whose history goes further, not always parked/
        if any(n.get('action') == 'rescue-wait' for n in copy_notes):
            raise RuntimeError(copy_notes[0]['reason'])
        path = next((f for f in (_p('quest-runs', 'parked', f'{qid}.json'), _p('quest-runs', f'{qid}.json'))
                     if os.path.exists(f)), None)
        if not isinstance(st := nightly.rjson(path) if path else None, dict):
            raise LookupError(f'no quest state for {qid}')
        tasks = {t.get('id'): t for t in (nightly.rjson(backlog) or {}).get('tasks') or [] if isinstance(t, dict)}
        task, running = tasks.get(qid) or {'id': qid}, scheduler.dispatch_running(tasks)
        if closed(task):
            copy_notes and _log(copy_notes, now)
            raise RuntimeError(f'{qid} is closed; reopen it before resuming')
        if st.get('wt'):                                 # its main branch is not known without the project: merge and compare nothing
            try:
                __import__('quest_runner')._proj(st)
            except ValueError as e:
                copy_notes and _log(copy_notes, now)
                raise RuntimeError(f'{qid}: {e}; add the project again before resuming') from None
        if step == 'spawn' and st.get('kind') == 'plan' and not __import__('quest_runner').plan_steps.approved(st):
            raise RuntimeError(f"{qid}: refusing step 'spawn': the current drafts carry no approval; resume from 'approve'")
        if st.get('needs_owner'):                        # waits for an answer of the owner; a resume would run a merged branch again
            raise RuntimeError(f'{qid} waits for the owner ({st.get("reason_code")}); answer it instead of resuming')
        moved = ''
        if step in REBUILD_STEPS and landed(st):         # the branch was deleted by the merge: scope / build would always fail
            step, moved = 'deploy', '; moved to deploy: the change is already on main and only the deploy is unfinished'
        # The process still runs (its pid, or a dispatch job): a resume would lose the pid, and the next tick would start it twice
        qr = __import__('quest_runner')
        if ('parked' not in path and qr._alive(qr.run_pid(st))) or any(r['id'] == qid for r in running):
            raise RuntimeError(f'{qid} is still running (step {st.get("step")}); nothing to resume')
        if not force and step not in scheduler.FREE_STEPS:
            steps = {n[:-5]: scheduler.slot_step(nightly.rjson(_p('quest-runs', n))) for n in os.listdir(_p('quest-runs'))
                     if n.endswith('.json') and n[:-5] != qid}
            used, cap = (scheduler.live_slots([r for r in running if r['id'] != qid], steps, tasks, joining=task),
                         scheduler.slot_cap(cfg, task.get('priority') or 'P2', 'wip_live'))
            if used >= cap:
                raise RuntimeError(f'live slots full ({used}/{cap}); wait for the next tick or use --force')
        actor, detail = actor or os.environ.get('AVALON_ACTOR') or os.environ.get('USER') or 'unknown', (f'manual resume ({cause}): {why}'.strip() + moved)[:1000]
        if locked:                                       # a board retry requires a new review even after a previous merge refresh
            st.pop('refreshed', None)
            st.pop('allowed', None)                      # use the original contract, not a previous escalation's scope
            if crew:
                st.pop('waiting_quota', None)
            st['strict_scope'] = True
        if cause == 'main_moved' and st.get('wt') and step not in scheduler.FREE_STEPS and not (step in LANDED_STEPS and _on_main(st)) and (err := merge_main(st)):
            copy_notes and _log(copy_notes, now)                # do not test the old branch: the same test would fail again
            return copy_notes + _conflict_park(st, path, err, actor, now)
        if step not in REBUILD_STEPS and st.get('wt') and (st.get('reverted_merge') or st.get('redo_conflict')) and not st.get('reapply_sha'):
            # The undone change is not back on the branch yet; only scope and build reapply it. review, verify or merge would go on with
            # a branch that lacks the change, so start at scope
            detail = f'{detail}; moved to scope: the reverted change is not back on the branch yet (reapply runs at scope)'[:1000]
            step = 'scope'
        elif step in ('review', 'merge', 'verify') and st.get('wt') and (changed := _branch_changed(st)) is not None:
            if not changed:
                raise RuntimeError(f"{qid}: refusing step '{step}': branch avalon/{st['wt']} has no changes against {_main(st)}; resume from 'scope' or 'build'")
            if drift := _scope_drift(st, changed):
                detail = f'{detail}; moved to scope: {drift}'[:1000]
                step = 'scope'
        st.pop('rescuer_why', None)                     # notes of an earlier resume do not count for this one
        if step in REBUILD_STEPS:                        # notes and open blockers go into the next build prompt (steps/build.py)
            if (why or '').strip():                      # in full: the fix is often at the end
                st['rescuer_why'] = f'{why.strip()}\n(by {actor}, cause {cause})'
            rb, fixed = _last_review_blockers(st)
            st['fail'] = _drop_fixed(st.get('fail'), fixed)   # only blockers that are still open
            if rb:
                st['review_blockers'] = rb
            else:
                st.pop('review_blockers', None)
        else:
            st.pop('review_blockers', None)
        _move_back(st, step, detail, now, event='resume', note={'actor': actor, 'cause': cause, 'why': why[:1000]},
                   keep_fail=step in REBUILD_STEPS,       # so the builder knows what to fix
                   **({'round': 1, 'climbed': []} if fresh else {}), **({'crew': list(crew)} if crew else {}))
        # The first entry is this resume; notes about the two copies come after it, because callers read the first one as the resume.
        acts = [{'id': qid, 'action': 'resume', 'step': step, 'reason': detail[:500], 'actor': actor, 'cause': cause}] + copy_notes
        with contextlib.suppress(OSError, ValueError):
            acts += [{'id': i, 'action': 'resume-backlog', 'step': 'todo', 'reason': f'resume of {qid}: status todo',
                      'actor': actor} for i in _unpause(backlog, [qid]) or []]
        if not locked:
            _log(acts, now)
        return acts


def _park_event(st, reason, now):
    """main could not be merged in: the card goes back to parked/, with cause merge_conflict in its history."""
    st.update(step='parked', pid=None)
    st.setdefault('history', []).append({'ts': int(now), 'step': 'parked', 'round': st.get('round') or 1, 'event': 'park',
                                         'detail': f'parked at round {st.get("round") or 1}: {reason}', 'cause': 'merge_conflict'})
    nightly.wjson(_p('quest-runs', 'parked', f'{st["id"]}.json'), st)


def _conflict_park(st, path, err, actor, now):
    """A resume with main_moved hit a conflict: the card stays in parked/ (or goes back), with cause merge_conflict."""
    reason = f'resume (main_moved) refused: {err}'
    _park_event(st, reason, now)
    if 'parked' not in path:
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)
    acts = [{'id': st['id'], 'action': 'park', 'step': 'parked', 'reason': reason[:500], 'actor': actor, 'cause': 'merge_conflict'}]
    _log(acts, now)
    return acts


def _cli(argv):
    import argparse
    ap = argparse.ArgumentParser(prog='rescue.py', epilog='causes: ' + '; '.join(f'{k} = {v}' for k, v in CAUSES.items()))
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('status')
    r = sub.add_parser('resume', help='resume a parked card by hand, with a cause')
    r.add_argument('id'), r.add_argument('step')
    r.add_argument('--cause', required=True, choices=list(CAUSES))
    r.add_argument('--why', default=''), r.add_argument('--actor'), r.add_argument('--force', action='store_true', help='skip the slot check')
    r.add_argument('--fresh', action='store_true', help='reset the round count (keeps the worktree)')
    sub.add_parser('interventions', help='weekly grouping of manual resumes; --write saves the report').add_argument('--write', action='store_true')
    a = ap.parse_args(argv)
    if a.cmd != 'resume':
        return print(status() if a.cmd == 'status' else metrics().weekly(write=a.write)['markdown'])
    try:
        for act in resume(a.id, a.step, a.cause, a.why, a.actor, a.fresh, a.force):
            print(f'{act["action"]}: {act["id"]} -> {act["step"]}')
    except (ValueError, LookupError, RuntimeError) as e:
        sys.exit(f'resume refused: {e}')


if __name__ == '__main__':
    _cli(sys.argv[1:])
