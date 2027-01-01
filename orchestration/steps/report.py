"""Steps of the report kind: compute, check-report, review, deliver.
It writes a report: no work copy, no merge, no deploy. Runner names are written R.<name> (docs/quest-kinds.md)."""
import contextlib, json, os, re, sys, tempfile
import quest_runner as R

REPORT_RE = re.compile(r'REPORT_BEGIN[ \t]*\n(.*?)\n[ \t]*REPORT_END', re.S)
PROBS_RE = re.compile(r'^CHECK_PROBLEMS (.*)$', re.M)
CHECKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'report_check.py')


def _put(path, text):
    """Write a temporary file in the same folder, then rename: after a failure (disk full) the old file is still whole."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.tmp-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def draft_path(st):
    return os.path.join(R.state_dir('reports'), f'{st["id"]}.md')


def draft(st):
    try:
        with open(draft_path(st), encoding='utf-8') as f:
            return f.read()
    except OSError:
        return ''


def compute_prompt(task, st):
    import language
    c = task.get('contract') or {}
    body = language.report_prompt(language.work_language(task), language.interface_language(), task['id'],
                                  R._q(task, task.get('title')), R._q(task, task.get('note')),
                                  R._q(task, c.get('done_when')), st.get('round'), st.get('fail') or None)
    tail = '\n'.join([R.guarded_words_rule(), *R.owner_words(task)])
    body = body + tail + '\n'
    return R.safe_title(task['id'], f'QUEST {task["id"]} {task.get("title") or ""}', body) + '\n' + body


def launch_compute(st, task, cfg, now, crew=None, edge=None):
    """Start a model that writes the report, read-only, in the project folder. edge = the back edge that leads here."""
    if edge:
        st['step'] = R.next_step(st, edge)
    agent, model = st['built_by'] = list(crew or st.get('built_by') or R._impl(st, task, cfg))
    st['wt_path'] = R._repo(st)                  # the reviewer reads the project folder: there is no work copy
    cmd = [R.DISPATCH, 'ask', agent, '--from', 'scheduler', '--mode', 'read', '--kind', 'research', '--request', st['id'],
           *(['--model', model] if model else []), *R._effort(st), '--dir', R._repo(st),
           '--timeout', str(R._build_limit(st, cfg)), '--title-stdin', '--', '-']
    R.launch(st, cmd, compute_prompt(task, st), now=now)
    R._note(st, 'launch', f'{agent} {model}', now)
    R.save(st)
    return R._act(st, 'advance' if edge else 'start', f'report compute launched by {agent} (round {st["round"]})')


def _redo(st, task, cfg, why, now, edge=None):
    """Not accepted: write it again with the reason, or park after max_rounds."""
    st['pid'], st['round'] = None, st['round'] + 1
    if st['round'] > st['max_rounds']:
        return R.park(st, f'{st["step"]} still failing after {st["max_rounds"]} round(s): {why}'[:800], now)
    st['fail'] = why[-4000:]
    R._note(st, 'retry', why.splitlines()[0][:300], now)
    return launch_compute(st, task, cfg, now, edge=edge)


def _step_compute(st, task, cfg, quota_ok, now):
    if not st.get('pid'):
        return launch_compute(st, task, cfg, now)
    if (rc := R.poll(st, R._build_limit(st, cfg) + R.GRACE_S, now)) is None:
        return None
    found = REPORT_RE.findall(R._tail(st['log'], R.ALL_LINES))
    if rc != 0 or not found or not found[-1].strip():
        return _redo(st, task, cfg, f'compute gave no report (exit {rc})', now)
    _put(draft_path(st), found[-1].strip() + '\n')
    st.update(pid=None, step=R.next_step(st, 'ok'))
    R.save(st)
    return R._act(st, 'advance', 'report written; checking citations and numbers')


def _step_check(st, task, cfg, quota_ok, now):
    """The check runs in its own process and does not hold the scheduler lock. It gets its test slot before: a busy slot is a wait, not a finding."""
    if not st.get('pid'):
        def go(slot):
            R.launch(st, [sys.executable, CHECKER, draft_path(st), R._repo(st)], cwd=R._repo(st), now=now, slot=slot,
                     read=[draft_path(st), os.path.dirname(os.path.dirname(CHECKER))])      # both can lie in a hidden folder
            R.save(st)
            return R._act(st, 'advance', 'check-report: re-running scripts')
        return R._with_cpu(st, cfg, now, go)
    if (rc := R.poll(st, R._build_limit(st, cfg) + R.GRACE_S, now)) is None:
        return None
    st['pid'], found = None, PROBS_RE.findall(R._tail(st['log'], R.ALL_LINES))
    if rc != 0 or not found:
        return R.park(st, f'check-report: checker failed (exit {rc})', now)
    if probs := json.loads(found[-1]):
        return _redo(st, task, cfg, 'check-report found problems:\n' + '\n'.join(probs[:20]), now, edge='retry')
    st['step'] = R.next_step(st, 'ok')
    R.save(st)
    return R._act(st, 'advance', 'check-report passed')


def _step_review(st, task, cfg, quota_ok, now):
    """As for a change: ACCEPT goes to deliver, REJECT back to compute, no verdict to another reviewer."""
    if not st.get('pid'):
        if (who := R._launch_review(st, task, cfg, quota_ok, now)) is None:
            return R._act(st, 'wait', 'waiting for a reviewer')
        R._note(st, 'review-launch', who, now)
        R.save(st)
        return R._act(st, 'advance', f'report review started by {who}')
    if (rc := R._poll_review(st, cfg, now)) is None:
        return None
    r = R.review_findings.parse(text := R._review_text(st, cfg, rc))
    if not r['verdict']:
        return R._reviewer_failed(st, task, cfg, quota_ok, text, now)
    st.pop('review_failed_by', None)
    if r['verdict'] in ('ACCEPT', 'ACCEPT_WITH_FOLLOWUPS'):
        st.update(step=R.next_step(st, 'accept'), pid=None)
        R._note(st, 'accepted', '', now)
        R.save(st)
        return R._act(st, 'advance', f'review {r["verdict"]}')
    st['blockers'] = [b['text'] for b in r['blockers']] or [R.review_findings.PLACEHOLDER]
    return _redo(st, task, cfg, '\n'.join(['review REJECT; fix these blockers:', *st['blockers']]), now, edge='reject')


def _step_deliver(st, task, cfg, quota_ok, now):
    """Put the report into reports/<id>.md of the project, without a commit, and link it from the card."""
    rel = f'reports/{st["id"]}.md'
    try:
        os.makedirs(os.path.join(R._repo(st), 'reports'), exist_ok=True)
        _put(os.path.join(R._repo(st), rel), draft(st))
    except OSError as e:
        return R.park(st, f'deliver failed: {e}', now)
    st.update(report_path=rel, step=R.next_step(st, 'ok'))
    summary = f'scheduler: report delivered to {rel} (project {st.get("project")}) after {st["round"]} round(s)'
    R._close(st, 'done', 'done', summary, now)
    return R._act(st, 'close', summary)


STEPS = {'compute': _step_compute, 'check-report': _step_check, 'review': _step_review, 'deliver': _step_deliver}
