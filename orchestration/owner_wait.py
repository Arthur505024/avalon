"""Run state for steps that wait for an owner decision, under the scheduler lock."""
import contextlib
import os
import re
import time

import paths
import pipelines
from jsonio import rjson, wjson

LINK_RE = re.compile(r'''(?:https?://|/design/)[^\s)>\]"'\x60]+''')
ANSWERS = ('confirm', 'reject')


def step(run):
    return run.get('owner_step') or run.get('step')


def pending_step(run, where):
    name = step(run)
    if name == 'owner':  # Review's timed question stays active so the scheduler can apply its default.
        return name if where == 'running' and run.get('step') == 'review' and not run.get('owner_decision') else None
    if (where == 'running' or where == 'parked' and run.get('needs_owner')) and name in pipelines.OWNER_WAITS:
        return name
    return None


def _read(path):
    value = rjson(path)
    return value if isinstance(value, dict) else {}


def _waiting_run(state_dir, qid):
    root = os.path.join(state_dir or paths.STATE, 'quest-runs')
    for folder, where in (('', 'running'), ('parked', 'parked')):
        run = _read(os.path.join(root, folder, f'{qid}.json'))
        if run.get('id') == qid:
            return run if pending_step(run, where) else {}
    return {}


def reason(state_dir, qid):
    run = _waiting_run(state_dir, qid)
    return pipelines.OWNER_WAITS.get(step(run))


def visual_run(state_dir, qid):
    run = _waiting_run(state_dir, qid)
    return run if step(run) == 'confirm' else {}


def confirm_file(qid, base=None):
    return os.path.join(base or paths.STATE, 'quest-runs', 'confirm', f'{qid}.json')


def _answer(qid, state_dir=None):
    answer = _read(confirm_file(qid, state_dir))
    return answer if answer.get('answer') in ANSWERS else None


def answered(state_dir, qid):
    return _answer(qid, state_dir) is not None


def answer_confirm(qid, answer, reason='', base=None):
    if answer not in ANSWERS:
        raise ValueError('answer must be confirm or reject')
    wjson(confirm_file(qid, base), {'answer': answer, 'reason': ' '.join(str(reason or '').split())[:300], 'ts': time.time()})


def answer_visual(state_dir, qid, answer, words):
    """Both the request processor and the visual confirmation route hold the scheduler lock."""
    if not visual_run(state_dir, qid) or answered(state_dir, qid):
        return False
    answer_confirm(qid, answer, words, state_dir)
    return True


def parked(name=None):
    import quest_runner as qr
    folder = qr.state_dir('parked')
    for filename in sorted(os.listdir(folder)):
        if filename.endswith('.json'):
            run = _read(os.path.join(folder, filename))
            current = pending_step(run, 'parked')
            if current and run.get('id') == filename[:-5] and name in (None, current):
                yield run


def _edit_card(qid, fields):
    import quest_requests
    import quest_runner as qr
    with contextlib.suppress(quest_requests._Refused):
        quest_requests._edit(qr.BACKLOG, {qid: fields})


def park(st, task, now):
    """Save the wait before moving the run file so an interrupted move can be retried."""
    import quest_runner as qr
    from quest_requests import DROP

    name = step(st)
    code = pipelines.OWNER_WAITS[name]
    detail = 'visual change merged and tested; waits for the owner before deploy' if name == 'confirm' else 'waiting for the owner'
    why = f'{code}: {detail}'
    if not st.get('needs_owner'):
        _edit_card(st['id'], {'status': 'paused', 'state': DROP, 'paused_reason': why})
        if name == 'confirm' and 'confirm_since' not in st:
            contract = task.get('contract') or {}
            text = '\n'.join(map(str, [*(contract.get('screenshots') or []), contract.get('done_when') or '', task.get('note') or '']))
            st.update(confirm_since=now, confirm_links=list(dict.fromkeys(LINK_RE.findall(text)))[:10])
        qr._note(st, 'owner-wait', why, now)
        st.update(owner_step=name, step='parked', needs_owner=True, reason_code=code, pid=None, log=None)
        qr.save(st)
    qr._CTX.pop(st['id'], None)  # Record completion when the answer is applied.
    os.replace(qr._path(st['id']), qr._path(st['id'], ('parked',)))
    return dict(qr._act(st, 'park', why, cause='other'), reason_code=code, needs_owner=True)


def advance(st, task, now, on_answer):
    """Apply a recorded answer, or park the run at its declared owner wait."""
    import quest_runner as qr
    from quest_requests import DROP

    answer = _answer(st['id'])
    if not answer or not on_answer:
        return park(st, task, now)
    if st.get('needs_owner'):
        code = st['reason_code']

        def resume_fields(task):
            if task.get('status') == 'paused' and str(task.get('paused_reason')).startswith(f'{code}:'):
                return {'status': 'todo', 'paused_reason': DROP}
            return {}

        _edit_card(st['id'], resume_fields)
        st['step'] = st.pop('owner_step')
        st.pop('needs_owner')
        st.pop('reason_code')
        qr._note(st, 'owner-answered', answer['answer'], now)
    result = on_answer(st, answer, now)
    with contextlib.suppress(OSError):
        os.remove(confirm_file(st['id']))
    return result


def resume_answered():
    """Move answered runs back to the active directory for their answer handlers."""
    import quest_runner as qr
    with contextlib.suppress(OSError):
        for st in parked():
            qid = st['id']
            if answered(paths.STATE, qid) and not os.path.exists(qr._path(qid)):
                with contextlib.suppress(OSError):
                    os.replace(qr._path(qid, ('parked',)), qr._path(qid))
