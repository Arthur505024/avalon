"""/api/v1: the public API (docs/api/). ENDPOINTS registers each route and its switch; a route without a switch cannot exist.
Order per request: master switch -> route -> endpoint switch -> credentials -> handler. Off means nothing else is touched."""
import hashlib, json, os, re

from avalon import api_tokens
from avalon.config import BACKLOG, STATE_DIR
import board_view
import config_store
import goals as goal_store
import goals_files as goal_files
import goals_plan
import goals_talk
import projects
import quest_detail
import requests as quest_submit
import secretscan

FIELDS = quest_submit.CARD_FIELDS         # the same dicts requests.submit and the CLI use (name -> (type, who)); never a copy
CONTRACT = quest_submit.CONTRACT_FIELDS
_err = lambda path, message, hint, values=None: {'path': path, 'message': message, 'hint': hint, **({'values': values} if values else {})}  # noqa: E731


def _check(body):
    c, title = body.get('contract') if isinstance(body.get('contract'), dict) else None, body.get('title')
    try:
        project = projects.get(body.get('project', projects.DEFAULT))
    except (KeyError, ValueError, TypeError):
        project = None
    tests = [project.get('test')] + list(project.get('test_aliases') or []) if project else []
    rules = [(not quest_submit.valid_id(body.get('request_id')), 'request_id', 'is required: 1-64 letters, digits, _ or -', 'Pick a stable id and reuse it when you retry.'),
             (not isinstance(title, str) or not title.strip() or '\n' in title, 'title', 'is required: one line', 'Say what will be true when it is done.'),
             (body.get('priority', 'P1') not in ('P0', 'P1', 'P2', 'P3'), 'priority', 'must be one of P0, P1, P2, P3', 'Leave it out for the default P1.'),
             (body.get('grade', 'dev') not in ('simple', 'dev'), 'grade', 'must be simple or dev (heavy is owner-only)', 'Leave it out for the default dev.'),
             (project is None, 'project', f'unknown project {body.get("project")!r}', 'Use a key of the projects settings or leave it out.'),
             (not isinstance(body.get('note', ''), str), 'note', 'must be a string', 'Send free text or leave it out.'),
             (not isinstance(body.get('brief'), dict), 'brief', 'is required: an object with what, why, steps, scope, see', quest_submit.BRIEF_HINT),
             (c is None, 'contract', 'is required: an object', 'Send done_when, allowed_paths and verify.')]
    if c is not None:
        mdl = c.get('max_diff_lines', 1)
        rules += [(not isinstance(c.get('done_when'), str) or not c['done_when'].strip(), 'contract.done_when', 'is required', 'Write checkable sentence(s) a reviewer can judge the work against.'),
                  (c.get('verify') not in tests, 'contract.verify', "must be the project's configured test command", f'Use one of: {", ".join(map(str, tests))}', [t for t in tests if t]),
                  (type(mdl) is not int or mdl < 1, 'contract.max_diff_lines', 'must be a positive integer', 'Leave it out for the default by grade.')]
        rules += [(CONTRACT[k][1] == 'owner', f'contract.{k}', 'cannot be requested through the API', 'Remove it; the owner sets it.') for k in c if k in CONTRACT]
        rules += [(CONTRACT[k][1] != 'owner' and not quest_submit.type_ok(CONTRACT[k][0], v), f'contract.{k}', f'must be a JSON {CONTRACT[k][0]}',
                   'Fix the type or leave it out.') for k, v in c.items() if k in CONTRACT and v is not None]
    rules += [(not quest_submit.type_ok(FIELDS[k][0], v), k, f'must be a JSON {FIELDS[k][0]}', 'Fix the type or leave it out.')
              for k, v in body.items() if k in FIELDS and k not in ('brief', 'contract') and v is not None]
    errs = [_err(k, 'is not a known field', f'Remove it; known fields: {", ".join(FIELDS)}.') for k in sorted(set(body) - set(FIELDS))]
    errs += [_err(f'contract.{k}', 'is not a known field', f'Remove it; known contract fields: {", ".join(CONTRACT)}.')
             for k in sorted(set(c or {}) - set(CONTRACT))] + [_err(*r[1:]) for r in rules if r[0]]
    # null is not "left out": .get's default only applies when the key is missing, and a null list
    # would otherwise skip the path rules and make _refusal iterate None (500).
    paths = [] if c is None or c.get('allowed_paths') is None else c.get('allowed_paths')
    # The rules the command line enforces, from the same function (no second copy).
    return errs + (quest_submit.problems(brief=body['brief'] if isinstance(body.get('brief'), dict) else None, allowed_paths=paths,
                                         crew=c.get('crew'), crew_by=c.get('crew_by'), wide_scope_why=c.get('wide_scope_why'),
                                         verify_timeout_s=c.get('verify_timeout_s'), verify_timeout_why=c.get('verify_timeout_why'),
                                         title=title if isinstance(title, str) else '', done_when=c.get('done_when') or '',
                                         root=project.get('repo') if project else None,
                                         goal=body['goal'] if isinstance(body.get('goal'), str) else None, milestone=body.get('milestone'))
                   if c is not None else [])


def create(ctx, body, token, dry=False):
    """dry: ?dry_run=1 runs every check and limit below, then stops before writing or counting anything."""
    if not isinstance(body, dict):
        return 400, {'error': 'malformed_json', 'message': 'Send a JSON object (at most 64 KB).'}
    # A client cannot ask which projects its token has, so the answers it gets before anything is created name them (the client kit picks from these).
    own = {'projects': sorted(token['projects'])} if token else {}
    unnamed = {} if body.get('project') else own
    # Before the rules: their hints name the test command of the project, and whether it exists. Without paths, refusal() judges the project only.
    if why := api_tokens.refusal({'project': str(body.get('project') or projects.DEFAULT), 'contract': {'allowed_paths': []}}, token):
        return 403, {'error': 'not_allowed', 'message': why, **own}
    if errs := _check(body):
        return 422, {'error': 'invalid_request', 'message': 'The quest breaks a rule; fix each path and send again.', 'errors': errs, **unnamed}
    if why := api_tokens.refusal(body, token):
        return 403, {'error': 'not_allowed', 'message': why, **own}
    c, digest = body['contract'], hashlib.sha256(json.dumps([body, token and token['id']], sort_keys=True).encode()).hexdigest()
    with api_tokens.creating(ctx.get('tokens', api_tokens.STORE)):      # check, write and count as one step: the server is threaded
        old = quest_submit._read(quest_submit._path(body['request_id'], ctx.get('requests_dir')))
        if old is not None and (old.get('api') or {}).get('digest') != digest:
            return 409, {'error': 'request_id_conflict', 'message': 'This request_id was used with different content; pick a new one.', **unnamed}
        if token and old is None and api_tokens.quests_today(token['id'], ctx.get('tokens', api_tokens.STORE)) >= token['per_day']:
            return 429, {'error': 'daily_cap', 'message': f'At most {token["per_day"]} quests a day per token.', **unnamed}
        if dry:
            return 200, {'dry_run': True, 'would_create': {'title': body['title'].strip(), 'status': 'queued'}, **(unnamed if token and len(token['projects']) > 1 else {})}
        api = {'source': 'api', 'token': token['id'] if token else None, 'trust': 'outside' if token else 'owner', 'digest': digest}
        try:                                                            # a rule submit() alone enforces is still a 422, never a 500
            rec = quest_submit.submit(body['request_id'], body['title'].strip(), body.get('note') or '', f'api:{api["token"] or "owner"}', state_dir=ctx.get('requests_dir'),
                                      backlog_path=ctx.get('backlog', BACKLOG), brief=body['brief'], api=api,
                                      **{k: body.get(k) for k in FIELDS if k not in ('request_id', 'title', 'note', 'brief', 'contract')},
                                      **{k: c.get(k) for k in CONTRACT if CONTRACT[k][1] != 'owner'})
        except ValueError as e:
            return 422, {'error': 'invalid_request', 'message': 'The quest breaks a rule; fix each path and send again.',
                         'errors': [_err('(root)', str(e), 'Fix it and send again.')]}
        if token and not rec.get('deduplicated'):
            api_tokens.count_quest(token['id'], ctx.get('tokens', api_tokens.STORE))
    return 200 if rec.get('deduplicated') else 201, {'id': rec['backlog_id'], 'request_id': rec['request_id'], 'status': 'queued',
                                                      'links': {'self': f'/api/v1/quests/{rec["backlog_id"]}'}}


PLAIN_CAUSE = {'quota': 'The AI vendor ran out of quota', 'reviewer_failure': 'The reviewer could not finish', 'review_reject': 'Review asked for changes',
               'test_timeout': 'Tests ran out of time', 'build_timeout': 'Building ran out of time', 'test_fail': 'Tests failed', 'guard': 'A safety rule stopped it',
               'merge_conflict': 'The change could not be merged cleanly', 'timeout': 'Something took too long', 'crash': 'A program crashed',
               'flapping': 'It kept failing and passing', 'other': 'Something else went wrong'}
BLOCKED = {'chain_parked': 'Waiting for an earlier quest that is parked', 'chain_unmerged': 'Waiting for an earlier quest to be merged',
           'main_red': 'Waiting for the main branch tests to pass again', 'quiet_window': 'Waiting for the quiet hours to end',
           'quota': 'Waiting for AI quota', 'deploy_lock': 'Waiting for another deployment to finish', 'goal_off': 'Waiting because its goal is switched off',
           'goal_budget': 'Waiting because its goal used up its budget', 'start_denied': 'Waiting because a start rule does not allow it yet',
           'scope_held': 'Waiting for another quest to release a file', 'environment': 'Waiting for a working test environment'}


def _plain(e):
    if e.get('event') == 'blocked':
        return BLOCKED.get(e.get('rule'), 'Blocked by a rule')
    word = e.get('cause') or e.get('event')
    return PLAIN_CAUSE.get(word) or (word.replace('-', ' ').replace('_', ' ') if isinstance(word, str) else None)


def _waiting(run, task, status):
    """Why a queued or running quest is not moving, from what the scheduler wrote; None when it is moving."""
    block = run.get('blocked_by') or (task.get('blocked_by') if status == 'queued' else None)
    if block:
        return BLOCKED.get(block.get('code'), 'Waiting because a rule blocks it')
    if run.get('waiting_quota'):
        return BLOCKED['quota']
    if run.get('refresh_wait'):
        return 'Waiting for the main branch to be fixed'
    if run.get('folder_wait') and run['folder_wait'] == run.get('step'):
        return "Waiting for the project's folder: its target branch must be checked out, without uncommitted changes"
    if not run.get('pid') and (run.get('cpu_wait') is not None or run.get('tt_wait') is not None):
        return 'Waiting for the test slot'
    return 'Waiting for its turn in the queue' if status == 'queued' else None


def read(ctx, qid, token):
    state, backlog = ctx.get('state_dir', STATE_DIR), ctx.get('backlog', BACKLOG)
    d = quest_detail.detail(qid, state, backlog)
    task = next((t for t in (quest_detail._read_json(backlog) or {}).get('tasks', []) if t.get('id') == qid), {})
    mine = not token or 'board:read' in token['scopes'] or (task.get('api') or {}).get('token') == token['id']
    if d is None or not mine:     # a token sees only its own quests, unless it may read the whole board
        return 404, {'error': 'not_found', 'message': f'No quest {qid} for these credentials.'}
    where, run = quest_detail._run(state, qid)
    causes = [e['cause'] for e in (run or {}).get('history') or [] if isinstance(e, dict) and e.get('cause')]
    status = 'closed' if task.get('closed_as') else 'parked' if where == 'parked' or d['status'] == 'paused' else \
        'done' if where == 'done' or d['status'] == 'done' else 'running' if where == 'running' else 'queued'
    hist = [e for h in ((run or {}).get('history'), task.get('history')) for e in h or [] if isinstance(e, dict)]   # queued cards log on the task
    events = [{'at': e.get('ts'), 'step': e.get('step'), 'cause': _plain(e)} for e in sorted(hist, key=lambda e: e.get('ts') or 0)[-5:]]
    waiting = (d['parked_reason'] or 'Parked: Avalon stopped it and will rescue it or ask the owner') if status == 'parked' else \
        _waiting(run or {}, task, status) if status in ('queued', 'running') else None
    return 200, {'id': qid, 'title': d['title'], 'status': status, 'step': (d['run'] or {}).get('step'), 'round': (d['run'] or {}).get('round'),
                 'last_cause': causes[-1] if causes else None, 'parked_reason': d['parked_reason'], 'merged_at': task.get('merged_at'),
                 'waiting': waiting, 'events': events,
                 'links': {'self': f'/api/v1/quests/{qid}', 'board': '/quests'}}


def board(ctx, query):
    """GET /api/v1/quests: the board quest_board.publish wrote this tick (the same file the site reads), paged, grouped by state."""
    from urllib.parse import parse_qs
    import quest_board
    q = {k: v[-1] for k, v in parse_qs(query).items()}
    state, page, per = q.get('state') or None, q.get('page', '1'), q.get('per_page', '20')
    if state not in (None, *quest_board.LANES) or not page.isdigit() or int(page) < 1 or not per.isdigit() or int(per) < 1:
        return 422, {'error': 'invalid_request', 'message': 'Bad query.', 'errors': [_err(
            'query', 'state, page or per_page is out of range', f'state is one of {", ".join(quest_board.LANES)}; page and per_page are whole numbers from 1.')]}
    lanes = (quest_detail._read_json(os.path.join(ctx.get('state_dir', STATE_DIR), 'quest-board.json')) or {}).get('lanes') or {}
    cards = [{'id': c['id'], 'title': c.get('title'), 'state': lane, 'step': c.get('step'),
              'waiting': 'Waiting for the test slot' if (c.get('run') or {}).get('waiting') == 'cpu' else c.get('reason_short') or c.get('reason') or (c.get('blocked_by') or {}).get('code')}
             for lane in quest_board.LANES if state in (None, lane) for c in lanes.get(lane) or [] if isinstance(c, dict) and c.get('id')]
    page, per = int(page), min(int(per), 100)
    return 200, {'quests': cards[(page - 1) * per:page * per], 'counts': {k: sum(c['state'] == k for c in cards) for k in quest_board.LANES},
                 'page': page, 'per_page': per, 'total': len(cards)}


ASK = {'deploy': 'This change is merged and tested. Should it go live?', 'live': 'This change is live. Does it look right?',
       'owner': 'This work waits for your confirmation. Is it done?', 'paused': 'This card is paused. Should it continue?',
       'review': 'The second review still asks for changes. Merge now, do one more round, or park it?',
       'child': 'A child of this card was cancelled. How should the card go on?', 'approval': 'This card needs your approval. What should happen next?', 'parked': 'This card is parked and waits for you. What should happen next?'}


def _question(task, wait, options):
    """One plain sentence, plus the reason recorded for the owner when there is one."""
    kind = 'review' if wait['kind'] == 'owner' else wait['step'] if wait['kind'] == 'confirm' else wait['kind']
    if any(o['code'] in ('detach_cancelled', 'add_replacement') for o in options):
        kind = 'child'
    why = [(task.get(k) or {}).get(w) for k, w in (('needs_arthur', 'because'), ('paused_reason', 'text'), ('blocked_on', 'text')) if isinstance(task.get(k), dict)]
    said = next((line for w in why if (line := quest_detail._line(w))), None) if kind in ('paused', 'parked', 'approval') else None
    return f'{ASK[kind]} Reason: {said}' if said else ASK[kind]


def owner_decisions(ctx):
    """GET /api/v1/owner-decisions: the cards waiting for the owner, with the options the site offers. Read only: answers go through the site."""
    import time
    import quest_runner, owner_questions  # noqa: E401,F401  (quest_runner before steps.review: they import each other)
    from steps import review  # noqa: F401  owner_questions needs it; named here so that the site loads it before it serves (preload.py)
    from avalon import decisions
    tasks = board_view.tasks_of(ctx.get('backlog', BACKLOG))
    out = [{'id': qid, 'title': task.get('title') or qid, 'question': _question(task, wait, opts),
            'options': [{k: o[k] for k in ('id', 'code', 'consequence')} for o in opts],
            'recommended': next((o['id'] for o in opts if o['default']), None), 'links': {'self': f'/api/v1/quests/{qid}'}}
           for qid, task, _, wait, opts in owner_questions.waiting(ctx.get('state_dir', STATE_DIR), tasks, ctx.get('now') or time.time(), decisions.build)]
    return 200, {'decisions': out, 'total': len(out)}


GOAL_FIELDS = {'sentence'}


def _goal(g):
    return {'id': g['id'], 'name': g.get('name'), 'purpose': g.get('purpose'), 'on': g.get('on'), 'links': {'self': f'/api/v1/goals/{g["id"]}'}}


def _progress(ctx, gid):
    return goal_store.progress(gid, ctx.get('backlog', BACKLOG), os.path.join(ctx.get('state_dir', STATE_DIR), 'quest-runs'))


def goals_list(ctx):
    out = []
    for g in goal_store.list_goals():
        p = _progress(ctx, g['id'])
        out.append(dict(_goal(g), progress={'done': p['done'], 'total': p['total']}, waiting=p['waiting']))
    return 200, {'goals': out, 'switch': goal_store.all_switch()}


def goals_create(ctx, body, token):
    if not isinstance(body, dict):
        return 400, {'error': 'malformed_json', 'message': 'Send a JSON object (at most 64 KB).'}
    s = body.get('sentence')
    errs = [_err(k, 'is not a known field', 'Remove it; see docs/api/goals.md.') for k in sorted(set(body) - GOAL_FIELDS)]
    if not isinstance(s, str) or not s.strip():
        errs.append(_err('sentence', 'is required: one non-empty sentence', 'Say in one sentence what the goal is for.'))
    try:
        g = None if errs else goal_store.create(s, f'api:{token["id"] if token else "owner"}')
    except config_store.SettingsError as e:
        errs = [_err(x.get('path') or 'sentence', x.get('message') or 'breaks a rule', x.get('hint') or 'Shorten or rephrase the sentence.') for x in e.errors]
    except ValueError as e:
        errs = [_err('sentence', str(e), 'Rephrase it without secrets.')]
    if errs:
        return 422, {'error': 'invalid_request', 'message': 'The goal breaks a rule; fix each path and send again.', 'errors': errs}
    return 201, dict(_goal(g), progress={'done': 0, 'total': 0}, waiting=0, milestones=[])


def goals_read(ctx, gid):
    try:
        whole, p = goal_store.read(gid), _progress(ctx, gid)
    except (KeyError, ValueError):
        return 404, {'error': 'not_found', 'message': f'No goal {gid}.'}
    g = whole['goal']
    return 200, dict(_goal(g), progress={'done': p['done'], 'total': p['total']}, waiting=p['waiting'], milestones=p['milestones'],
                     unassigned=p['unassigned'], switch=goal_store.switch_state(g), **_memory(whole), instructions=whole['instructions'], rev=_revs(whole))


def _goal_write(gid, body, token, keys, fn, code=200):
    """Run one goals.py writer as the token (or owner): its limits, ranges, cycles and schema errors come back as 422, unchanged."""
    if goal_store.milestones_of(gid) is None:           # read-only check; bad ids included
        return 404, {'error': 'not_found', 'message': f'No goal {gid}.'}
    if not isinstance(body, dict):
        return 400, {'error': 'malformed_json', 'message': 'Send a JSON object (at most 64 KB).'}
    errs = [_err(k, 'is not a known field', 'Remove it; see docs/api/goals.md.') for k in sorted(set(body) - set(keys))] if keys is not None else []
    try:
        out = None if errs else fn(body, f'api:{token["id"] if token else "owner"}')
    except api_tokens.DraftDenied as e:
        return e.status, {'error': e.code, 'message': str(e)}
    except KeyError:
        return 404, {'error': 'not_found', 'message': f'No goal {gid}.'}
    except config_store.SettingsError as e:
        errs = [dict(_err(x.get('path') or '(root)', x.get('message') or 'breaks a rule', x.get('hint') or 'See docs/api/goals.md.'),
                     **({'over_budget': x['over_budget']} if 'over_budget' in x else {})) for x in e.errors]
    except ValueError as e:
        errs = [_err('(root)', str(e), 'Rephrase it without secrets.')]
    if errs:
        return 422, {'error': 'invalid_request', 'message': 'The change breaks a rule; fix each path and send again.', 'errors': errs}
    return code, out


def _entry(entry):
    kind, _, i = entry.rpartition('-')                  # decided-0, not_doing-2
    return kind, int(i) if i.isdigit() else i


def _miles(gid):
    return {'milestones': goal_store.read(gid)['milestones']}


def _memory(whole):
    m = whole['memory'] if isinstance(whole, dict) else goal_store.read(whole)['memory']     # a goal as read, or its id
    return {k: [dict(e, entry=f'{k}-{i}') for i, e in enumerate(m.get(k, []))] for k in goal_store.MEMORY_KINDS}


def _revs(whole):
    """One mark for each part of a goal that a person edits; it changes with every change of that part, so also when positions moved."""
    parts = {**{k: whole['memory'].get(k, []) for k in goal_store.MEMORY_KINDS}, 'instructions': whole['instructions']}
    return {k: hashlib.sha256(json.dumps(v, sort_keys=True).encode()).hexdigest()[:16] for k, v in parts.items()}


def _unchanged(gid, part, b, write):
    """write(fn, *args) runs a goals.py writer. With `rev` in the body: only while that part is still as it was read, checked and written
    under the one lock all writers of a goal take. That lock does not nest, so the writer runs without its own."""
    if 'rev' not in b:
        return write(lambda fn, *a: fn(*a))

    def run():
        if _revs(goal_store.read(gid)).get(part) != b['rev']:
            raise config_store.SettingsError(gid, [_err('rev', 'is not the present one: this was changed after it was read', 'Read the goal again and send its new rev.')])
        return write(lambda fn, *a: fn.__wrapped__(*a))
    return goal_store._serial(run)()


def _edit_memory(gid, entry, b, who):
    kind, i = _entry(entry)
    fields = {k: v for k, v in b.items() if k != 'rev'}
    undo = _unchanged(gid, kind, b, lambda call: call(goal_store.edit_memory, gid, kind, i, fields, who, f'edit memory {entry}'))
    return dict(undo=undo, **_memory(gid))


def _remove_memory(gid, entry, b, who):
    kind, i = _entry(entry)
    undo = _unchanged(gid, kind, b, lambda call: call(goal_store.remove_memory, gid, kind, i, who, f'remove memory {entry}'))
    return dict(undo=undo, **_memory(gid))


def _order(gid, b, who):
    o = b.get('order')
    if not isinstance(o, list) or not all(type(x) is int for x in o):
        raise config_store.SettingsError(gid, [_err('order', 'is required: a list of positions', 'List every current position (from 0) once, in the new order.')])
    goal_store.reorder_milestones(gid, o, who, 'reorder milestones')
    return _miles(gid)


def _week(ctx, gid, b):
    """What the goal spent this week, read only for a request that switches it on, and before the writer takes the lock of the goals."""
    return goal_store.this_week(gid, ctx.get('backlog', BACKLOG), ctx.get('state_dir', STATE_DIR), ctx.get('now')) if b.get('on') is True else None


def _settings(ctx, gid, b, who):
    goal_store.patch_settings(gid, b, who, 'change goal settings', week=_week(ctx, gid, b), now=ctx.get('now'))
    g = goal_store.read(gid)['goal']
    return dict(_goal(g), **{k: g.get(k) for k in goal_store.SETTINGS})


def _add_memory(gid, b, who):
    i = goal_store.add_memory(gid, b.get('kind'), b.get('title'), b.get('words'), b.get('source'), who, 'add goal memory', b.get('date'))
    return dict(_memory(gid), entry=f'{b["kind"]}-{i}')


def _instructions(gid, b, who):
    if not isinstance(b.get('text'), str):
        raise config_store.SettingsError(gid, [_err('text', 'is required: a string', 'Send the whole instructions text; an empty string clears them.')])
    _unchanged(gid, 'instructions', b, lambda call: call(goal_store.put_instructions, gid, b['text'], who, 'set goal instructions'))
    return {'instructions': b['text'], 'tokens': goal_store.tokens(b['text'])}


def _switch(ctx, gid, b, who):
    goal_store.set_switch(gid, b.get('on'), who, b.get('why'), week=_week(ctx, gid, b), now=ctx.get('now'))
    return dict(id=gid, **goal_store.switch_state(goal_store.read(gid)['goal']))


def goals_switch_all(body, token):
    """PUT /api/v1/goals/switch: the all-goals switch (and the owner's time zone for the weekly budget)."""
    if not isinstance(body, dict):
        return 400, {'error': 'malformed_json', 'message': 'Send a JSON object (at most 64 KB).'}
    errs = [_err(k, 'is not a known field', 'Remove it; see docs/api/goals.md.') for k in sorted(set(body) - {'on', 'why', 'tz'})]
    try:
        out = None if errs else goal_store.set_all(body.get('on'), f'api:{token["id"] if token else "owner"}', body.get('why'), body.get('tz'))
    except config_store.SettingsError as e:
        errs = [_err(x.get('path') or '(root)', x.get('message') or 'breaks a rule', x.get('hint') or 'See docs/api/goals.md.') for x in e.errors]
    except ValueError as e:
        errs = [_err('why', str(e), 'Rephrase it without secrets.')]
    if errs:
        return 422, {'error': 'invalid_request', 'message': 'The change breaks a rule; fix each path and send again.', 'errors': errs}
    return 200, out


def _w(name, method, path, fn, keys=None, code=200):
    return {'method': method, 'path': '/api/v1/goals/{id}' + path, 'name': name, 'scope': 'goals:write',
            'fn': lambda ctx, m, b, t: _goal_write(m['id'], {} if b is None and method == 'DELETE' else b, t, keys,
                                                   lambda body, who: fn({**m, 'ctx': ctx}, body, who), code)}


GOAL_WRITES = [
    _w('goals.settings', 'PATCH', '', lambda m, b, who: _settings(m['ctx'], m['id'], b, who)),
    _w('goals.milestones.add', 'POST', '/milestones', lambda m, b, who: dict(
        index=goal_store.add_milestone(m['id'], b, who, 'add milestone'), **_miles(m['id'])), code=201),
    _w('goals.milestones.edit', 'PATCH', '/milestones/{n}', lambda m, b, who: (
        goal_store.edit_milestone(m['id'], int(m['n']) if m['n'].isdigit() else m['n'], b, who, f'edit milestone {m["n"]}'), _miles(m['id']))[1]),
    _w('goals.milestones.order', 'PUT', '/milestones/order', lambda m, b, who: _order(m['id'], b, who), keys={'order'}),
    _w('goals.memory.add', 'POST', '/memory', lambda m, b, who: _add_memory(m['id'], b, who),
       keys={'kind', 'title', 'words', 'source', 'date'}, code=201),
    _w('goals.memory.edit', 'PATCH', '/memory/{entry}', lambda m, b, who: _edit_memory(m['id'], m['entry'], b, who)),
    _w('goals.memory.remove', 'DELETE', '/memory/{entry}', lambda m, b, who: _remove_memory(m['id'], m['entry'], b, who), keys={'rev'}),
    _w('goals.memory.undo', 'POST', '/memory/undo', lambda m, b, who: (
        goal_store.undo_memory(m['id'], b.get('token'), who, 'undo memory change'), _memory(m['id']))[1], keys={'token'}),
    _w('goals.instructions', 'PUT', '/instructions', lambda m, b, who: _instructions(m['id'], b, who), keys={'text', 'rev'}),
]


def _goal_read(gid, fn):
    """GET a goal's files (goals:read): 404 for a missing goal or file, 422 for a limit."""
    try:
        return 200, fn()
    except KeyError:
        return 404, {'error': 'not_found', 'message': f'No goal or file {gid}.'}
    except config_store.SettingsError as e:
        return 422, {'error': 'invalid_request', 'message': 'Over a limit.', 'errors': e.errors}


def _add_file(gid, b, who):
    import base64, binascii
    try:
        data = base64.b64decode(b.get('content_base64') or '', validate=True)
    except (binascii.Error, TypeError):
        raise config_store.SettingsError(gid, [_err('content_base64', 'is not base64', 'Send the file bytes base64-encoded.')])
    return goal_files.add(gid, b.get('name'), data, who, b.get('description') or '')


def _r(name, path, fn):
    return {'method': 'GET', 'path': '/api/v1/goals/{id}/files' + path, 'name': name, 'scope': 'goals:read',
            'fn': lambda ctx, m, b, t: _goal_read(m['id'], lambda: fn(m))}


FILE_ENDPOINTS = [
    _r('goals.files.list', '', lambda m: dict(goal_files.manifest(m['id']), list=goal_files.file_list(m['id']))),
    _r('goals.files.summary', '/{file}/summary', lambda m: goal_files.summary(m['id'], m['file'])),
    _r('goals.files.original', '/{file}/original', lambda m: goal_files.read_original(m['id'], m['file'])),
    _w('goals.files.add', 'POST', '/files', lambda m, b, who: _add_file(m['id'], b, who),
            keys={'name', 'content_base64', 'description'}, code=201),
    _w('goals.files.link', 'POST', '/files/link', lambda m, b, who: goal_files.link(m['id'], b.get('path'), who, **{k: v for k, v in b.items() if k != 'path'}),
            keys={'path', 'include', 'exclude', 'max_file_bytes', 'max_files'}, code=201),
    _w('goals.files.remove', 'DELETE', '/files/{file}', lambda m, b, who: goal_files.remove(m['id'], m['file'], who), keys=set()),
]


def _talk_start(ctx, gid, b, t):
    runs = os.path.join(ctx.get('state_dir', STATE_DIR), 'quest-runs')
    return _goal_write(gid, {} if b is None else b, t, {'why'},
                       lambda body, who: goals_talk.start(gid, who, body.get('why'), ctx.get('backlog', BACKLOG), runs), 201)


TALK_MODEL = None       # server.py sets this: (prompt, goal id, who) -> {reply, tokens_in, tokens_out, cost, agent, model}; tests pass ctx['talk_model']


def _talk_message(ctx, gid, sid, b, t):
    model = ctx.get('talk_model') or TALK_MODEL
    if model is None:
        return 503, {'error': 'model_failed', 'message': 'No model is wired to talks on this install.'}
    runs = os.path.join(ctx.get('state_dir', STATE_DIR), 'quest-runs')
    try:
        return _goal_write(gid, b, t, {'text'}, lambda body, who: goals_talk.send(
            gid, sid, body.get('text'), who, model, ctx.get('backlog', BACKLOG), runs))
    except goals_talk.Finished:     # a missing goal or session (KeyError) is already a 404 inside _goal_write
        return 409, {'error': 'talk_finished', 'message': f'Talk {sid} is finished; start a new talk.'}
    except goals_talk.Busy:
        return 409, {'error': 'talk_busy', 'message': f'Talk {sid} is still waiting on the reply to the last message; send again after it.'}
    except RuntimeError as e:
        return 502, {'error': 'model_failed', 'message': f'The model did not answer: {e}'[:300]}


def _talk_finish(ctx, gid, sid, b, t):
    model = ctx.get('talk_model') or TALK_MODEL
    if model is None:
        return 503, {'error': 'model_failed', 'message': 'No model is wired to talks on this install.'}
    try:
        return _goal_write(gid, {} if b is None else b, t, {'why'}, lambda body, who: goals_talk.finish(gid, sid, who, model, body.get('why')))
    except goals_talk.Rejected as e:     # nothing was written; the talk stays open
        return 409, {'error': 'tidy_rejected', 'message': f'Talk {sid} stays open: {e}'[:500], 'reasons': e.reasons}
    except goals_talk.Finished:
        return 409, {'error': 'talk_finished', 'message': f'Talk {sid} is already finished.'}
    except goals_talk.Busy:
        return 409, {'error': 'talk_busy', 'message': f'Talk {sid} is still waiting on a reply; finish after it.'}
    except RuntimeError as e:
        return 502, {'error': 'model_failed', 'message': f'The model did not answer: {e}'[:300]}


def _talk_waiting(gid, sid, n, b, t):         # decisions run one at a time inside decide_waiting: a second one waits, then sees the first
    return _goal_write(gid, b, t, {'action'}, lambda body, who: {'waiting': goals_talk.decide_waiting(
        gid, sid, int(n) if n.isdigit() else n, body.get('action'), who)})


TALK_ENDPOINTS = [
    {'method': 'POST', 'path': '/api/v1/goals/{id}/talks', 'name': 'goals.talks.start', 'scope': 'goals:write',
     'fn': lambda ctx, m, b, t: _talk_start(ctx, m['id'], b, t)},
    {'method': 'GET', 'path': '/api/v1/goals/{id}/talks', 'name': 'goals.talks.list', 'scope': 'goals:read',
     'fn': lambda ctx, m, b, t: _goal_read(m['id'], lambda: {'talks': goals_talk.list_talks(m['id'])})},
    {'method': 'GET', 'path': '/api/v1/goals/{id}/talks/{sid}', 'name': 'goals.talks.read', 'scope': 'goals:read',
     'fn': lambda ctx, m, b, t: _goal_read(m['id'], lambda: goals_talk.read_talk(m['id'], m['sid'], m.get('full') == '1'))},
    {'method': 'POST', 'path': '/api/v1/goals/{id}/talks/{sid}/messages', 'name': 'goals.talks.message', 'scope': 'goals:write',
     'fn': lambda ctx, m, b, t: _talk_message(ctx, m['id'], m['sid'], b, t)},
    {'method': 'POST', 'path': '/api/v1/goals/{id}/talks/{sid}/waiting/{n}', 'name': 'goals.talks.waiting', 'scope': 'goals:write',
     'fn': lambda ctx, m, b, t: _talk_waiting(m['id'], m['sid'], m['n'], b, t)},
    {'method': 'POST', 'path': '/api/v1/goals/{id}/talks/{sid}/finish', 'name': 'goals.talks.finish', 'scope': 'goals:write',
     'fn': lambda ctx, m, b, t: _talk_finish(ctx, m['id'], m['sid'], b, t)},
]


PLAN_RUNS = 20          # GET .../plan lists this many recent runs, newest first
AVK = re.compile(r'avk_[0-9a-f]{6,}_[A-Za-z0-9_-]{16,}')     # our own API tokens (api_tokens.create); secretscan does not know them


def _leaks(k, v):
    return isinstance(v, str) and bool(AVK.search(v) or secretscan.scan_text(k, v))


class _Conflict(Exception):
    """A planning run is already open: escapes _goal_write (which turns ValueError into 422) to become 409 plan_busy."""


def _refused(e, hint):
    """A goals_plan refusal (ValueError) -> SettingsError, so _goal_write answers 422 with path, message and hint."""
    if isinstance(e, (config_store.SettingsError, api_tokens.DraftDenied)):
        return e
    first = str(e).split(' ', 1)[0]
    return config_store.SettingsError('plan', [_err(first if first in ('after', 'milestone') else '(root)', str(e), hint)])


def _plan_start(ctx, gid, b, t):
    def run(body, who):
        try:
            cid = goals_plan.start_run(gid, 'manual', who, now=ctx.get('now'), backlog=ctx.get('backlog', BACKLOG))
        except goals_plan.Busy as e:
            raise _Conflict(str(e))
        except ValueError as e:         # the goal or the all-goals switch is off
            raise config_store.SettingsError('plan', [_err('on', str(e), 'Switch the goal (and all goals) on, then start again.')])
        return {'run': cid, 'trigger': 'manual', 'links': {'plan': f'/api/v1/goals/{gid}/plan'}}
    try:
        return _goal_write(gid, {} if b is None else b, t, set(), run, 201)
    except _Conflict as e:
        return 409, {'error': 'plan_busy', 'message': f'{e}; wait until it finishes.'}


def _plan_read(gid):
    if goal_store.milestones_of(gid) is None:
        raise KeyError(gid)
    return {'waiting': goals_plan.waiting(gid), 'runs': goals_plan.runs(gid)[-PLAN_RUNS:][::-1]}


def _answer(ctx, gid, wid, b, who):
    errs = [_err(k, 'is required: a non-empty string', hint) for k, hint in (
        ('answer', "Send the owner's words, unchanged."), ('source', 'Say where the owner said it, e.g. chat 2026-12-01.'))
        if not isinstance(b.get(k), str) or not b[k].strip()]
    if errs:
        raise config_store.SettingsError('plan', errs)
    i = goals_plan.answer_question(gid, wid, b['answer'], b['source'], who, b.get('why') or f'answer planned question {wid}', now=ctx.get('now'))
    return {'entry': f'decided-{i}'}


PLAN_ACTIONS = {        # action -> (waiting item type, body keys, writer, hint for a refusal)
    'open': ('draft', {'why'}, lambda ctx, g, w, b, who: {'card': goals_plan.open_draft(
        g, w, who, b.get('why') or f'open planned draft {w}', backlog=ctx.get('backlog', BACKLOG), state_dir=ctx.get('requests_dir'),
        token_path=ctx.get('tokens'))},
        'Open the drafts it waits on first, or discard it.'),
    'discard': ('draft', {'why'}, lambda ctx, g, w, b, who: goals_plan.discard_draft(
        g, w, who, b.get('why') or f'discard planned draft {w}', now=ctx.get('now')) or {}, 'See docs/api/goals.md#planning.'),
    'answer': ('question', {'answer', 'source', 'why'}, _answer, 'See docs/api/goals.md#planning.'),
    'accept': ('milestone', {'why'}, lambda ctx, g, w, b, who: goals_plan.accept_milestone_change(
        g, w, who, b.get('why') or f'accept planned milestone change {w}') or _miles(g), 'Change the milestones by hand, or discard the item.'),
}


def _plan_item(ctx, action, gid, wid, b, t):
    kind, keys, fn, hint = PLAN_ACTIONS[action]
    w = next((w for w in goals_plan.waiting(gid) if w['id'] == wid and w['type'] == kind), None) \
        if goal_store.milestones_of(gid) is not None else {}
    if w is None:
        return 404, {'error': 'not_found', 'message': f'No waiting {kind} {wid} in goal {gid}.'}
    b = {} if b is None else b
    if isinstance(b, dict) and (bad := [k for k in sorted(set(b) & keys) if _leaks(k, b[k])]):
        return 422, {'error': 'invalid_request', 'message': 'The change breaks a rule; fix each path and send again.',
                     'errors': [_err(k, 'looks like a secret (it would be kept in the history)', 'Rephrase it without secrets.') for k in bad]}

    def run(body, who):
        try:
            return dict(fn(ctx, gid, wid, body, who), waiting=goals_plan.waiting(gid))
        except ValueError as e:
            raise _refused(e, hint)
    return _goal_write(gid, b, t, keys, run)


PLAN_ENDPOINTS = [
    {'method': 'POST', 'path': '/api/v1/goals/{id}/plan', 'name': 'goals.plan.start', 'scope': 'goals:write',
     'fn': lambda ctx, m, b, t: _plan_start(ctx, m['id'], b, t)},
    {'method': 'GET', 'path': '/api/v1/goals/{id}/plan', 'name': 'goals.plan.read', 'scope': 'goals:read',
     'fn': lambda ctx, m, b, t: _goal_read(m['id'], lambda: _plan_read(m['id']))},
] + [{'method': 'POST', 'path': f'/api/v1/goals/{{id}}/plan/waiting/{{wid}}/{a}', 'name': f'goals.plan.{a}', 'scope': 'goals:write',
      'fn': lambda ctx, m, b, t, a=a: _plan_item(ctx, a, m['id'], m['wid'], b, t)} for a in PLAN_ACTIONS]


# The one table: method, path pattern, switch name, scope, handler. Switches and docs are generated/checked from it.
ENDPOINTS = [{'method': 'POST', 'path': '/api/v1/quests', 'name': 'quests.create', 'scope': 'quests:create', 'fn': lambda ctx, m, b, t: create(ctx, b, t, m.get('dry_run') == '1')},
             {'method': 'GET', 'path': '/api/v1/quests', 'name': 'quests.list', 'scope': 'board:read', 'fn': lambda ctx, m, b, t: board(ctx, m['query'])},
             {'method': 'GET', 'path': '/api/v1/quests/{id}', 'name': 'quests.read', 'scope': 'quests:read', 'or_scope': 'board:read',
              'fn': lambda ctx, m, b, t: read(ctx, m['id'], t)},
             {'method': 'GET', 'path': '/api/v1/owner-decisions', 'name': 'owner_decisions.list', 'scope': 'board:read', 'fn': lambda ctx, m, b, t: owner_decisions(ctx)},
             {'method': 'GET', 'path': '/api/v1/goals', 'name': 'goals.list', 'scope': 'goals:read', 'fn': lambda ctx, m, b, t: goals_list(ctx)},
             {'method': 'POST', 'path': '/api/v1/goals', 'name': 'goals.create', 'scope': 'goals:write', 'fn': lambda ctx, m, b, t: goals_create(ctx, b, t)},
             {'method': 'PUT', 'path': '/api/v1/goals/switch', 'name': 'goals.switch_all', 'scope': 'goals:write', 'fn': lambda ctx, m, b, t: goals_switch_all(b, t)},
             {'method': 'GET', 'path': '/api/v1/goals/{id}', 'name': 'goals.read', 'scope': 'goals:read', 'fn': lambda ctx, m, b, t: goals_read(ctx, m['id'])}] + GOAL_WRITES + [
    _w('goals.switch', 'PUT', '/switch', lambda m, b, who: _switch(m['ctx'], m['id'], b, who), keys={'on', 'why'})] + FILE_ENDPOINTS + TALK_ENDPOINTS + PLAN_ENDPOINTS
BODY_METHODS = ('POST', 'PATCH', 'PUT', 'DELETE')                       # JSON bodies; GET has none
ERRORS = ('api_disabled', 'endpoint_disabled', 'not_found', 'malformed_json', 'invalid_request', 'not_allowed', 'request_id_conflict', 'unauthorized',
          'local_token_read_only', 'invalid_token', 'token_expired', 'token_revoked', 'remote_not_allowed', 'insufficient_scope', 'rate_limited', 'daily_cap',
          'talk_finished', 'talk_busy', 'model_failed', 'tidy_rejected', 'plan_busy')


def _owner_only(name, body):
    if name.startswith('goals.memory.'):
        return 'Only the owner can change or undo decisions and exclusions.'
    if isinstance(body, dict):
        if name == 'goals.settings' and (set(body) - {'name', 'purpose', 'on'} or body.get('on', False) is not False):
            return 'A token can only change name, purpose or set on to false here. Only the owner can change other settings.'
        if name in ('goals.switch', 'goals.switch_all') and (body.get('on', False) is not False or set(body) - {'on', 'why'}):
            return 'A token can only switch goals off. Only the owner can switch them on or set the time zone.'
    return {'goals.files.link': 'Only the owner can link a folder on this host.',
            'goals.talks.waiting': 'Only the owner can accept or dismiss talk proposals.',
            'goals.plan.answer': 'Only the owner can answer plan questions.'}.get(name)


def handle(method, path, headers, raw, loopback, session, ctx=None):
    """-> (status, body). session() is called only after the switches pass and returns the owner's name or None."""
    ctx = ctx or {}
    path, _, query = path.partition('?')                                # read today: GET .../talks/{sid}?full=1, POST /api/v1/quests?dry_run=1
    if not api_tokens.is_on():
        return 503, {'error': 'api_disabled', 'message': 'The API is switched off on this install; the owner can switch it on.'}
    e, m = next(((e, m) for e in ENDPOINTS if e['method'] == method and (m := re.fullmatch(
        re.sub(r'\{(\w+)\}', r'(?P<\1>[A-Za-z0-9_-]{1,64})', e['path']), path))), (None, None))
    if not e:
        return 404, {'error': 'not_found', 'message': f'No endpoint {method} {path}.'}
    if not api_tokens.is_on(e['name']):
        return 503, {'error': 'endpoint_disabled', 'endpoint': e['name'], 'message': f'{e["name"]} is switched off on this install.'}
    auth, token = headers.get('Authorization') or '', None
    if auth.startswith('Bearer '):
        token, why = api_tokens.use(auth[7:].strip(), (e['scope'], e.get('or_scope', e['scope'])), loopback, ctx.get('tokens', api_tokens.STORE))
        if why:
            return why[0], {'error': why[1], 'message': why[2]}
    elif headers.get('X-Avalon-Local'):
        return 403, {'error': 'local_token_read_only', 'message': 'The local read token cannot use the API; send an API token.'}
    elif not session():
        return 401, {'error': 'unauthorized', 'message': 'Send Authorization: Bearer <API token>.'}
    try:
        args = dict(m.groupdict(), query=query, **({'full': '1'} if method == 'GET' and 'full=1' in query.split('&') else {}),
                    **({'dry_run': '1'} if method == 'POST' and 'dry_run=1' in query.split('&') else {}))
        body = json.loads(raw or b'null') if method in BODY_METHODS else None
        if token and (reason := _owner_only(e['name'], body)):
            return 403, {'error': 'not_allowed', 'message': reason}
        return e['fn'](ctx, args, body, token)
    except json.JSONDecodeError:
        return 400, {'error': 'malformed_json', 'message': 'The body is not valid JSON (at most 64 KB).'}
