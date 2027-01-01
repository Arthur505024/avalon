"""What waits for the owner: the one list behind GET /api/ui/waiting (the new pages, docs/new-pages.md) and GET /api/v1/owner-decisions.

waiting() finds the cards; questions() turns them into two groups. asked: only the owner can answer. on_hold: cards he put off himself, a
number and a list, never a question. Codes, times and recorded text only: every sentence is the page's. Read only."""
import os
import re

import board_view

REVIEW_CHOICES = (('merge', 'merges_with_followups'), ('round', 'one_more_round'), ('park', 'parks_card'))   # steps/review.py OWNER_CHOICES; no answer = round
APPROVAL = {'hand_to_system': 'finds_alternative', 'snooze': 'asks_again_tomorrow', 'dismiss': 'card_closed'}   # hub-web/avalon/decisions.py: the site's decision card
# What an option leads to → (can it be taken back: 'until_used' = until the scheduler takes the answer, 'until_time' = also for a while after, 'no'; what it touches).
# Anything that is not in this table counts as final.
OUTCOMES = {
    'deploys': ('until_used', ('production',)), 'merges_with_followups': ('until_used', ('production',)),
    'reverts_merge': ('until_used', ()), 'marks_confirmed': ('until_used', ()), 'parks_card': ('until_used', ()), 'requeued_with_words': ('until_used', ()),
    'reruns_from_step': ('until_used', ()), 'back_to_queue': ('until_used', ()), 'new_builder_round1': ('until_used', ()), 'one_more_round': ('until_used', ()),
    'back_to_children': ('until_used', ()), 'drops_wait': ('until_used', ()), 'opens_talk': ('until_used', ()), 'card_cancelled': ('until_time', ()),
    'finds_alternative': ('no', ()), 'asks_again_tomorrow': ('no', ()), 'card_closed': ('no', ())}
FIRST_ANSWER = ('review', 'confirm.deploy')                                 # review.answer_owner and owner_wait.answer_visual keep the first answer: final at once
GOES_ON = ('reruns_from_step', 'back_to_queue', 'new_builder_round1')      # the card starts again, with whatever it needs a yes for
NEEDS = {'money': 'money', 'access': 'access', 'account': 'access'}        # needs_arthur category → what a yes touches
WORDS = {'send_back': 'must', 'reject': 'may', 'cancel': 'may', 'add_replacement': 'may', 'merge': 'may', 'round': 'may', 'park': 'may'}
WITHOUT_ANSWER = {'review': 'one_more_round'}                              # by kind; every other question waits for as long as it takes
COVERS = ('confirm', 'review', 'approval', 'child', 'parked')
NOT_COVERED = ('goals', 'signins', 'rules', 'handed_over')                 # questions other pages hold: a page may not say "nothing waits" for these
FOLLOWS = ('child_stuck', 'predecessor_stuck')                             # stuck only because another card is: that one is the question
LINK = re.compile(r'(?:https://|/design/)[^\s"\'<>]+\Z')
URGENCY = ('now', 'today', 'whenever')
DAY = 86400


def _approval(task, deferrals, now, build):
    """Options of the site's decision card for a card that needs the owner's approval (needs_arthur); [] when there is none or it is snoozed."""
    import quest_board
    card = next(iter(build([], [task], [], deferrals, now)), None)
    if not card and not quest_board._owner_decision(task, deferrals, now):
        return []
    codes = [o['act'] for o in (card or {}).get('options') or []] or list(APPROVAL)       # no written card yet: its fallback choices
    best = codes[card['recommended']['index']] if card and card.get('recommended') else 'snooze'
    return [{'id': c, 'code': c, 'consequence': APPROVAL.get(c, 'marks_confirmed'), 'default': c == best} for c in codes]


def _he_parked(run):
    """He chose park after the second review (steps/review.py notes the choice, then the park), and nothing has moved the card since."""
    hist = [h for h in run.get('history') or [] if isinstance(h, dict)]
    last = next((i for i in range(len(hist) - 1, -1, -1) if hist[i].get('event') == 'park'), 0)
    return last > 0 and hist[last - 1].get('event') == 'owner-choice' and str(hist[last - 1].get('detail') or '').startswith('park ')


def waiting(state, tasks, now, build, stuck=None):
    """Every card that waits for the owner: (id, task, run, what it waits for, options). build = avalon.decisions.build, which lives with
    the site. stuck: more parked cards to list, the ones nothing automatic will move; with it also those he chose to park."""
    import quest_board, quest_detail, quest_options, quest_runner, scheduler  # noqa: E401,F401  (quest_runner before steps.review: they import each other)
    from steps import review
    deferrals, cfg = quest_detail._read_json(os.path.join(state, 'decision-deferrals.json')) or {}, quest_options._cfg()
    for qid, task in tasks.items():
        if task.get('status') == 'done' and scheduler._quest_state(task) != 'awaiting_confirmation':
            continue                      # finished cards still offer Confirm on their own page, but nothing waits for it
        run, offered = quest_detail._run(state, qid)[1] or {}, quest_options.for_card(qid, state, task, tasks, cfg)
        wait, opts = offered['waiting_for'], offered['options']
        if wait and wait['kind'] == 'owner':          # open exactly as long as review.answer_owner takes an answer
            until = (run.get('owner_since') or 0) + review._owner_default_hours(cfg) * 3600
            if review._owner_answer(qid, state) or now >= until:
                continue
            wait, opts = dict(wait, until=until), [{'id': c, 'code': c, 'consequence': why, 'default': c == 'round'} for c, why in REVIEW_CHOICES]
        elif not wait:
            wait, opts = {'kind': 'approval'}, _approval(task, deferrals, now, build)
        elif not (wait['kind'] == 'confirm' or wait['kind'] == 'paused' and task.get('paused_by') or quest_board._owner_wait(task, run)
                  or stuck is not None and (qid in stuck or _he_parked(run))):
            continue                      # parked for the system to pick up
        if opts:
            yield qid, task, run, dict(wait, cancel_children=offered.get('cancel_children')), opts


def _merged(state, tasks, qid):
    """Is it on main, so that the cards after it go on? The rule of steps/chain._pred_state, on this state folder."""
    import quest_detail, scheduler  # noqa: E401
    where, run = quest_detail._run(state, qid)
    if run and where in ('running', 'parked'):
        return where == 'running' and run.get('step') in ('deploy', 'done')
    task = tasks.get(qid) or {}
    return where == 'done' or task.get('status') == 'done' and task.get('closed_as') not in scheduler.DROPPED_STATES


def _blocked(state, board, tasks, looks):
    """{card: the cards that cannot go on until it is settled}: held from going live by its unconfirmed look, waiting for it, or the mothership
    it belongs to, one behind the other. The snapshot names one reason per card, so all of them come from the cards: every card in `after` that
    is not merged, and every unconfirmed look (looks: card -> project) of the project whose deploy is held."""
    import quest_board, scheduler  # noqa: E401
    from projects import DEFAULT
    behind, then, held, merged = {}, {}, set(), {}
    for lane in (board.get('lanes') or {}).values():
        for c in lane if isinstance(lane, list) else ():
            b, look = c.get('blocked_by') or {}, board_view.held_by(c)
            on = {look} | {q for q, p in looks.items() if p == ((tasks.get(c['id']) or {}).get('project') or DEFAULT)} if look else set()
            if b.get('code') in ('chain_parked', 'chain_unmerged'):
                on.add((b.get('params') or {}).get('after'))
            for q in on - {None, c['id']}:
                behind.setdefault(q, set()).add(c['id'])
            if look:
                held.add(c['id'])

    def on_main(qid):
        if qid not in merged:
            merged[qid] = qid in held or _merged(state, tasks, qid)
        return merged[qid]
    for qid, t in tasks.items():
        if t.get('status') == 'done':
            continue
        waits = {a for a in scheduler._list(t.get('after')) if not on_main(a)}
        if m := quest_board.CHAIN_PAUSE.match(str(t.get('paused_reason') or '')):          # paused together with the card before it
            waits.add(m[1])
        if waits and on_main(qid):
            waits = set()
        if (tasks.get(t.get('parent')) or {'status': 'done'}).get('status') != 'done':      # a mothership waits for every child
            behind.setdefault(qid, set()).add(t['parent'])
            then.setdefault(qid, set()).add(t['parent'])
        for a in waits:
            behind.setdefault(a, set()).add(qid)
            then.setdefault(a, set()).add(qid)
    for on, found in behind.items():
        todo = list(found)
        while todo:
            more = then.get(todo.pop(), set()) - found - {on}
            found |= more
            todo += more
    return behind


def _broken(task, run):
    """It repairs an incident or a broken main, or its own merge could not be taken out of main. Reads the whole recorded text: the runner names
    the failed revert after the list of tests, behind the part that _said shows."""
    park = next((h for h in reversed(run.get('history') or []) if isinstance(h, dict) and h.get('event') == 'park'), {})
    return bool(task.get('incident') or task.get('test_fix') and task.get('priority') == 'P0'
                or any('revert failed' in str(x or '').lower() for x in (task.get('paused_reason'), park.get('detail'))))


def _option(o, category, run=None, first=False):
    """first: the first answer counts (FIRST_ANSWER), so it cannot be taken back. Undoing a merge also undoes the timers it installed on this machine."""
    back, touches = OUTCOMES.get(o['consequence'], ('no', ()))
    back = 'no' if first else back
    if o['consequence'] == 'reverts_merge' and (run or {}).get('post_timers'):
        touches += ('production',)
    if o['consequence'] in GOES_ON and category in NEEDS:
        touches += (NEEDS[category],)
    import quest_requests
    return {'id': o['id'], 'code': o['code'], 'consequence': o['consequence'], 'params': o.get('params') or {}, 'recommended': bool(o.get('default')),
            'words': WORDS.get(o['code'], 'no'), 'take_back': back, 'take_back_s': quest_requests.UNDO_CANCEL_S if back == 'until_time' else None,
            'touches': list(touches), 'confirm': 'second_press' if back == 'no' or touches else 'none', 'send': {'option': o['id']}}


def _options(kind, wait, opts, category, run, first):
    """In order, the recommended one marked. Cancelling a card with children is two options; send = what goes back to /api/ui/answer, None = not from here."""
    out = []
    for o in (_option(o, category, run, first) for o in opts):
        for kids in (wait['cancel_children'] or (None,)) if o['code'] == 'cancel' else (None,):
            out.append(dict(o, id=f'{o["id"]}:{kids}', params={'children': kids}, send=dict(o['send'], children=kids)) if kids else dict(o, send=None) if kind == 'approval' else o)
    return out


def _since(task, run, kind):
    """None when nobody wrote it down. An approval waits since its card was made: only the self-healing also asks on a card that exists already."""
    past = lambda event: next((h.get('ts') for h in reversed(run.get('history') or []) if isinstance(h, dict) and h.get('event') == event), None)  # noqa: E731
    return {'confirm': run.get('confirm_since') or past('owner-wait'), 'review': run.get('owner_since')}.get(kind) or past('park') or \
        (task.get('added') if isinstance(task.get('needs_arthur'), dict) and task.get('source') != 'heal' else None)


def _said(kind, task, run):
    """The reason on record, as somebody or something wrote it: short lines without paths and secrets. A page marks them as quotes."""
    import quest_board, quest_detail  # noqa: E401
    if kind == 'review':
        lines = [quest_detail._line(b) for b in ((run.get('owner_question') or {}).get('blockers') or [])[:5]]
    elif kind in ('confirm', 'child'):
        lines = []
    else:
        lines = [quest_detail._line((task.get(k) or {}).get(w)) for k, w in (('needs_arthur', 'because'), ('paused_reason', 'text'), ('blocked_on', 'text')) if isinstance(task.get(k), dict)]
        lines = lines if any(lines) else [quest_board._park_reason(task, run, None)]
    return [x for x in lines if x][:5]


def questions(state, backlog, now, build):
    """The answer of GET /api/ui/waiting."""
    import quest_board, quest_detail  # noqa: E401
    from projects import DEFAULT
    tasks, board = board_view.tasks_of(backlog), quest_detail._read_json(os.path.join(state, 'quest-board.json')) or {}
    stuck = {c['id'] for c in (board.get('lanes') or {}).get('parked') or [] if (h := c.get('holder') or {}).get('who') == 'avalon' and h.get('reason') not in FOLLOWS}
    found, asked, held = list(waiting(state, tasks, now, build, stuck)), [], []
    from steps import review                      # after waiting(): it loads the runner first
    behind = _blocked(state, board, tasks, {qid: task.get('project') or DEFAULT for qid, task, _, wait, _ in found if (wait['kind'], wait.get('step')) == ('confirm', 'deploy')})
    for qid, task, run, wait, opts in found:
        need = task.get('needs_arthur') if isinstance(task.get('needs_arthur'), dict) else {}
        child = next((o['params']['child'] for o in opts if o['code'] in ('detach_cancelled', 'add_replacement')), None)
        kind = 'child' if child else {'owner': 'review', 'paused': 'on_hold'}.get(wait['kind'], wait['kind'])
        put_off = kind == 'on_hold' or kind == 'parked' and quest_board._owner_wait(task, run) in ('owner-paused', 'owner-hold') or kind == 'parked' and _he_parked(run)
        why = (run.get('owner_question') or {}).get('why')
        detail = {'confirm': wait.get('step'), 'review': next((c for c, text in review.OWNER_WHY.items() if text == why), None), 'approval': need.get('category'), 'parked': 'approval' if need else wait.get('cause')}.get(kind)
        code = f'{kind}.{detail}' if detail else kind
        said, project = _said(kind, task, run), task.get('project') or DEFAULT
        row = {'quest': {'id': qid, 'title': str(task.get('title') or qid)[:200], 'priority': task.get('priority') or 'P2', 'project': project, 'goal': task.get('goal'), 'parent': task.get('parent')},
               'said': said, 'since': _since(task, run, kind),
               'options': _options(kind, wait, opts, need.get('category'), run, kind in FIRST_ANSWER or code in FIRST_ANSWER)}
        if put_off:
            held.append(row)
            continue
        blocks, by = len(behind.get(qid, ())), wait.get('until')
        urgency = 'now' if _broken(task, run) else 'today' if blocks or by and by - now <= DAY else 'whenever'
        asked.append(dict(row, kind=kind, code=code, params={'child': child} if child else {'category': need.get('category')} if need else {}, group=f'{code}:{project}',
                          blocks=blocks, urgency=urgency, answer_by=by, without_answer={'code': WITHOUT_ANSWER.get(kind, 'nothing'), 'at': by},
                          links=[u for u in run.get('confirm_links') or [] if isinstance(u, str) and LINK.match(u)] if kind == 'confirm' else []))
    asked.sort(key=lambda q: (URGENCY.index(q['urgency']), q['answer_by'] or float('inf'), -q['blocks'], q['since'] or float('inf')))
    known = COVERS if tasks or isinstance(quest_detail._read_json(backlog), dict) else ()                   # no Backlog to read: nothing is known
    known = [k for k in known if k != 'parked' or isinstance(board.get('lanes'), dict)]                    # only the snapshot says which parked cards are stuck
    return {'now': now, 'asked': asked, 'on_hold': {'count': len(held), 'cards': held}, 'covers': known, 'not_covered': [k for k in COVERS if k not in known] + list(NOT_COVERED)}
