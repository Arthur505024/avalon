"""Deploy step, one deploy at a time. An undone deploy also parks the other cards it took back, even finished ones. Runner names: R.<name>."""
import contextlib, importlib, json, os, time
import quest_runner as R
import site_restart

def _deploys(st):
    """Does this card deploy? The project needs a deploy command; in core, only a change in hub-web/ deploys."""
    if not R._proj(st).get('deploy'):
        return False
    return (st.get('project') or R.projects.DEFAULT) != R.projects.DEFAULT or any(f.startswith('hub-web/') for f in st.get('files') or [])

def _installed(st):
    """Timers installed by the post-merge step. Read from the whole log: with only the last lines, some would be missed and never removed."""
    return R._pm().installed(R._tail(st['log'], R.ALL_LINES))

def _timers(st):
    return st.get('post_timers') or (R._installed(st) if st.get('step') == 'post' and st.get('log') else [])

def _deploy_holder(st):
    """One deploy at a time: the id of the card whose deploy.sh runs, or that waits for the deploy and comes first (started, id); it has the lock.
    A site restart for engine files counts too. Only steps that declare the lock deploy block; order matters only within the same step."""
    if site_restart.running():
        return site_restart.KEY
    lock = R.pipelines.steps_using('deploy', st.get('kind') or 'change')
    for qid in R.active():
        o = R.load(qid) if qid != st['id'] else None
        if o and o.get('step') in lock and (o.get('step') != st['step'] or o.get('pid') or (o.get('started', 0), qid) < (st.get('started', 0), st['id'])):
            return qid        # its merge is not verified yet: do not deploy it with ours
    return None

def _deploy_turn(st):
    return R._deploy_holder(st) is None

def _undone(sha, gone):
    return bool(sha) and any(g.startswith(sha) or sha.startswith(g) for g in gone)

def _is_reverted(sha):
    """True when this merge is no longer part of main: not in the history, reverted, or listed as undone (files restored without a revert)."""
    return bool(sha and (R._git('merge-base', '--is-ancestor', sha, 'HEAD') is None
                         or R._undone(sha, R._guard().read_reverted()['reverted'])
                         or (R._git('rev-list', '-1', f'--grep=This reverts commit {sha}', 'HEAD') or '').strip()))

def _guard():
    return importlib.import_module('deploy_guard')

def park_reverted_cards(st, now):
    """A deploy failed and was undone: park every other card whose merge went with it. Returns their ids.
    Finished cards are included: the undo takes back all merges since the last good deploy."""
    gone, out = R._guard().read_reverted()['reverted'], []
    for qid in R.active():
        o = R.load(qid) if qid != st['id'] else None
        if o and o.get('step') != 'parked' and R._undone(o.get('merge_sha'), gone):
            R._kill(o.get('pid'))
            with contextlib.suppress(Exception):
                R._keep_reverted_branch(o, now)
            R.park(o, f'上線失敗被退回,合併已撤銷 (deploy failed and was rolled back; merge point {o["merge_sha"]})', now, rollback=True)
            out.append(qid)
    return out + R._reopen_reverted_done(gone, now)

def _log_action(qid, action, reason, now=None):
    """Write one line to scheduler-actions.jsonl, for actions that no tick returns."""
    os.makedirs(R.paths.STATE, exist_ok=True)
    row = {'ts': time.strftime('%Y-%m-%dT%H:%M:%S%z', time.localtime(now or time.time())), 'id': qid, 'action': action,
           'step': 'parked', 'reason': reason[:500]}
    with open(os.path.join(R.paths.STATE, 'scheduler-actions.jsonl'), 'a') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')

def dedupe_done_parked(now=None):
    """The same card in done/ and parked/ (a crash while it was moved): keep parked/, delete the other, log it. Returns the ids."""
    d, p, out = R.state_dir('done'), R.state_dir('parked'), []
    for name in sorted(os.listdir(d)):
        if name.endswith('.json') and os.path.exists(os.path.join(p, name)):
            os.remove(os.path.join(d, name))
            R._log_action(name[:-5], 'dedupe-done-parked', 'state file in both done/ and parked/; kept parked', now)
            out.append(name[:-5])
    return out

def _reopen_reverted_done(gone, now):
    """Finished cards whose merge was undone: remove their timers, set the card to paused and move its state file to parked/.
    The new file is written completely before the old one is deleted. After a crash in between, dedupe_done_parked cleans up."""
    out, d = [], R.state_dir('done')
    R.dedupe_done_parked(now)
    for name in sorted(os.listdir(d)):
        try:
            with open(os.path.join(d, name)) as f:
                o = json.load(f)
        except (OSError, ValueError):
            continue
        if not name.endswith('.json') or not R._undone(o.get('merge_sha'), gone):
            continue
        why = f'結案後被上線退回撤銷 (closed, then its merge point {o["merge_sha"]} was reverted by a failed deploy\'s rollback)'
        with contextlib.suppress(Exception):
            why += ''.join('; ' + n for n in R._pm().undo(o.get('post_timers') or []))
        o['step'] = 'parked'
        with contextlib.suppress(Exception):
            R._keep_reverted_branch(o, now)
        R._note(o, 'park', why, now)
        try:
            R._finish_task(o['id'], why, paused=why)
        except Exception as e:                  # an error in the work list does not stop this, but it is logged
            R._log_action(o['id'], 'backlog-write-failed', f'{type(e).__name__}: {e}', now)
        dst = R._path(o['id'], ('parked',))
        with open(dst + '.tmp', 'w') as f:
            json.dump(o, f, ensure_ascii=False, indent=1)
        os.replace(dst + '.tmp', dst)
        os.remove(os.path.join(d, name))
        out.append(o['id'])
    return out

def _step_deploy(st, task, cfg, quota_ok, now):
    if st.get('blocked_by') and (w := R._resume_or_wait_quota(st, quota_ok, now, None, cfg)):   # waited for the deploy lock
        return w
    if not st.get('pid'):
        if R._is_reverted(st.get('merge_sha')):
            R._keep_reverted_branch(st, now)
            return R.park(st, f'merge point {st["merge_sha"]} is no longer in main or was reverted; merge undone, not deploying', now, rollback=True)
        if (w := R._unconfirmed(st)):
            return R._act(st, 'wait', f'{R.VISUAL_WAIT} ({w})')
        if h := R._deploy_holder(st):              # back to the queue without a slot; it returns as soon as the lock is free
            return R._block(st, 'deploy_lock', {'holder': h}, now, f'deploy lock held by {h}; one deploy at a time') if R.OUTSIDE is not None \
                else R._act(st, 'wait', 'another card is deploying or ahead in line; one deploy at a time')
        lc, peers = list((task.get('contract') or {}).get('live_checks') or []), [o for o in (R.load(q) for q in R.active() if q != st['id'])
                                                                              if o and o.get('step') == 'deploy' and not R._is_reverted(o.get('merge_sha'))]
        for o in peers:                                        # other merged cards go live with this one: check them too
            lc += [c for c in o.get('live_checks') or [] if c not in lc]
        script = os.path.join(R._repo(st), R._proj(st)['deploy'])
        if head := R.test_loops.needs_full(st, script, peers):   # no full pass on main's HEAD: selected tests only, main moved, or resumed here
            return R._deploy_tests(st, cfg, now, head)
        st.pop('deploy_phase', None)
        R.launch(st, R.test_loops.deploy_cmd(st, script, lc, peers), cwd=os.path.dirname(script), now=now)     # tests that passed on this tree
        R.save(st)
        return R._act(st, 'deploy', 'deploy.sh launched')
    if st.get('deploy_phase') == 'tests':
        return R._deploy_tests_done(st, now)
    if (rc := R.poll(st, R.DEPLOY_S, now)) is None:
        return None
    if rc == 2:
        st['pid'] = None
        R._note(st, 'deploy-busy', '', now)
        R.save(st)
        return R._act(st, 'wait', 'deploy.sh exit 2 (jobs running); retry next tick')
    if rc != 0:
        also = R.park_reverted_cards(st, now) if rc in (1, 4) else []
        undone = rc in (1, 4) and R._undone(st.get('merge_sha'), R._guard().read_reverted()['reverted'])
        last = rc == 4 and not undone and st.get('merge_sha') and R._guard().read_last()
        if last and R.run(['git', '-C', R.MAIN, 'merge-base', '--is-ancestor', st['merge_sha'], last['commit']], capture_output=True, text=True, timeout=60).returncode == 0:
            return dict(R.done(st, now), also_parked=also, also_rolled_back=also)     # only other cards were undone; this one is live
        not undone and R._open_followups(st, now)             # a failed deploy can keep a verified merge
        head = f'上線失敗被退回,合併已撤銷 (merge point {st["merge_sha"]}); ' if undone else ''
        undone and R._keep_reverted_branch(st, now)           # undone too: keep the branch, so that a resume can go on
        st['undo_timers'] = undone
        why = f'{head}deploy failed ({rc})' + (f'; also parked (merge undone by the rollback): {", ".join(also)}' if also else '')
        a = R.park(st, f'{why}: {R._tail(st["log"], 10)[-300:]}', now, rollback=rc == 4)
        if undone:    # also possible with exit code 1
            a['rolled_back'] = True
        if also:
            a['also_rolled_back'] = also
        return a
    return R.done(st, now)
