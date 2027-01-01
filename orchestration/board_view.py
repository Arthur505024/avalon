"""The board for the new pages (GET /api/ui/board, docs/new-pages.md): quest-board.json without what a page does not draw, plus what it needs.

The scheduler's snapshot carries every finished card it ever saw, about 2 MB here, and the site used to read each one's run file on top.
Here the open cards come in full, the finished ones only since midnight, the rest as numbers. Codes and numbers only, no sentence of our
own. Read only; quest-board.json, its schema and /api/quest-board stay as they are."""
import datetime
import json
import os
import re
import time

import conductor_ledgers
import goals
import pipelines
import quest_board
import quest_detail
import quest_ledger
import quest_options
import quest_requests
from projects import DEFAULT
from scheduler import DROPPED_STATES

OPEN = ('queued', 'running', 'review', 'deploy', 'parked')
DEPLOYED = 'scheduler: deployed at '          # quest_runner.done writes it into last_run.summary
HELD = re.compile(re.escape(quest_board.VISUAL_WAIT) + r' \((\S+)\)')


def tasks_of(backlog):
    data = quest_detail._read_json(backlog)
    return {t['id']: t for t in (data.get('tasks') if isinstance(data, dict) else None) or [] if isinstance(t, dict) and isinstance(t.get('id'), str)}


def _goals():
    """{card id: (goal, milestone position)} for cards that only a milestone names, as in goals.goal_of; read once for the whole board."""
    out = {}
    for goal in goals._all_goals():
        for i, m in enumerate(goals.milestones_of(goal.get('id')) or []):
            for qid in m.get('quests') or []:
                out.setdefault(qid, (goal['id'], i))
    return out


def _belongs(qid, task, listed):
    """(goal, milestone): the card's own fields first, then the milestone that names it, when that is of the same goal."""
    goal, at = listed.get(qid) or (None, None)
    mine, own = task.get('goal') or goal, task.get('milestone')
    return mine, at if own is None and mine == goal else own


def held_by(card):
    """The id of the card whose unconfirmed new look keeps this one from going live, or None (quest_board.publish writes it into the reason)."""
    m = HELD.match(str(card.get('reason') or ''))
    return m[1] if m else None


def _ran(card):
    """Its recorded steps, without the row the scheduler adds when it closes a card by itself: that one is filed as confirm, but nobody confirmed."""
    return [s for s in card.get('stages') or [] if isinstance(s, dict) and s.get('step') and not (s['step'] == 'confirm' and s.get('actor') == 'auto')]


def _lights(task, card):
    """The bar of a card that stopped: how far it got, from its recorded steps when the snapshot starts again at zero. None = it never started."""
    ran = [{'step': s['step']} for s in _ran(card)]
    told = card.get('lights') or {}
    if not ran and not (told.get('index') or told.get('progress') or (card.get('run') or {}).get('started')):
        return None
    mine = quest_board._lights(task, 'parked', None, ran)
    far = lambda x: x.get('index', x.get('progress')) or 0  # noqa: E731
    return mine if ran and far(mine) >= far(told) else told


def _last_step(card, wait=None):
    """wait = its waiting_for: a card that waits for the owner's yes has reached confirm, though its run record says parked."""
    if wait and wait.get('kind') == 'confirm' and wait.get('step') != 'live':
        return 'confirm'
    names = [s['step'] for s in _ran(card)] + [card.get('step')]
    return next((n for n in reversed(names) if n and n not in pipelines.TERMINAL), None)


def _times(card, task):
    """(finished, went live). Older cards have no run file: the Backlog's closed_at or last_run says when they ended. Went live = the last
    deploy that worked, by its steps, else by the scheduler's closing line or the run's own state; None when no deploy is recorded."""
    out = [s.get('ended') for s in _ran(card) if s['step'] in ('deploy', 'landing', 'remote') and s.get('outcome') == 'ok']
    last = task.get('last_run') if isinstance(task.get('last_run'), dict) else {}
    ended = (card.get('run') or {}).get('ended') or task.get('closed_at') or last.get('ts') or (out[-1] if out else None)
    deployed = card.get('state') == 'live' or last.get('ok') and DEPLOYED in str(last.get('summary') or '')
    return ended, out[-1] if out else ended if deployed else None


def _closed(task):
    return task.get('closed_as') if task.get('status') == 'done' and task.get('closed_as') in DROPPED_STATES else None


def _fleet(fleet, tasks):
    """A child that was closed without being done says so, with how and why, and does not count as done."""
    rows = []
    for row in fleet.get('children') or []:
        task = tasks.get(row.get('id')) or {}
        if how := _closed(task):
            row = dict(row, state='closed_not_done', closed_as=how, reason=quest_detail._scanned(task.get('closed_reason')))
        rows.append(row)
    done = sum((tasks.get(r.get('id')) or {}).get('status') == 'done' and r.get('state') != 'closed_not_done' for r in rows)
    return dict(fleet, children=rows, done=done, closed=sum(r.get('state') == 'closed_not_done' for r in rows))


class _Costs:
    """What a card cost, in dollars at API prices: its ledger, or for a card in work what its finished calls add up to so far."""

    def __init__(self, state, cards):
        self.kids = {c['id']: [r['id'] for r in c['fleet']['children']] for c in cards if c.get('fleet')}
        ids = {c['id'] for c in cards} | {k for kids in self.kids.values() for k in kids}
        self.ledgers = quest_ledger.ledgers(state, ids)
        # a mothership that waits for its children stands in the queue, but its run has begun
        self.working = {c['id']: [] for c in cards if c['lane'] in OPEN[1:4] or c['lane'] == 'queued' and c['run'].get('started')}
        try:
            lines = conductor_ledgers.peek_lines(state) if self.working else []
        except OSError:
            lines = []
        for line in lines:                     # ten megabytes: only the lines of the few cards in work are parsed
            if any(q in line for q in self.working):
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get('request') in self.working:
                    self.working[row['request']].append(row)

    def own(self, qid):
        if self.working.get(qid):
            return quest_ledger.build(qid, 0, 0, self.working[qid])          # the same sum as quest_ledger.so_far, without reading every line again
        return self.ledgers.get(qid) or {}

    def of(self, card):
        """{cost_usd, cost_partial}. None when nothing with a price is known; partial when some calls or children have none."""
        parts = [self.own(i) for i in (card['id'], *self.kids.get(card['id'], ()))]
        priced = [p for p in parts if p.get('equiv_usd_by_provider')]
        missing = any(p.get('unpriced') for p in parts) or len(priced) < len(parts) > 1
        return {'cost_usd': round(sum(p['equiv_usd_total'] for p in priced), 6) if priced else None, 'cost_partial': bool(priced and missing)}


def _owner_zone():
    """The owner's time zone; None = this computer's. orchestration/localtime.py answers it where that file exists, else the setting of the goals."""
    try:
        import localtime
    except ImportError:
        return goals._zone(goals.all_switch()['tz'])
    return localtime.zone()


def view(state, backlog, now=None, tz=None):
    """The whole answer, or None when the scheduler has not written a snapshot. tz: whose midnight begins the day; the owner's, as set for goals."""
    board, now = quest_detail._read_json(os.path.join(state, 'quest-board.json')), time.time() if now is None else now
    if not isinstance(board, dict) or not isinstance(board.get('lanes'), dict) or not isinstance(board.get('updated_at'), (int, float)):
        return None
    tz = tz or _owner_zone()
    day = datetime.datetime.fromtimestamp(now, tz).astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    today, week = day.timestamp(), (day - datetime.timedelta(days=6)).timestamp()
    tasks, listed, cfg, cards, counts = tasks_of(backlog), _goals(), quest_options._cfg(), [], {'live_today': 0, 'live_week': 0, 'live': 0}
    for lane, rows in board['lanes'].items():
        for card in rows if isinstance(rows, list) else ():
            task = tasks.get(card['id']) or {}
            waits = lane in OPEN or lane == 'live' and quest_requests.awaits_owner(task)          # the snapshot files work that waits to be accepted under live
            done, live = _times(card, task) if not waits else (None, None)
            if lane == 'live' and not waits:
                counts = {'live_today': counts['live_today'] + ((done or 0) >= today), 'live_week': counts['live_week'] + ((done or 0) >= week), 'live': counts['live'] + 1}
                if (done or 0) < today:
                    continue
            goal, milestone = _belongs(card['id'], task, listed)
            card = dict(card, run={k: v for k, v in (card.get('run') or {}).items() if v is not None}, lane=lane, project=task.get('project') or DEFAULT, goal=goal, milestone=milestone, last_step=_last_step(card),
                        held_by=held_by(card), finished_at=done, went_live=live if lane == 'live' else None)
            if lane in ('parked', 'dropped'):
                card['lights'] = _lights(task, card)
            if card.get('fleet'):
                card['fleet'] = _fleet(card['fleet'], tasks)
            if waits:
                # a card that has left the Backlog since the snapshot offers nothing
                card.update(quest_options.for_card(card['id'], state, task, tasks, cfg, now) if task else {'waiting_for': None, 'options': []})
                card['last_step'] = _last_step(card, card['waiting_for'])
            else:                              # finished: its history is not drawn on a board
                card.pop('stages', None)
                mark = task.get('cancelled') or {}
                until = (mark.get('at') or 0) + quest_requests.UNDO_CANCEL_S
                card['undo_until'] = until if _closed(task) == 'cancelled' and not mark.get('parent') and now <= until else None
            cards.append(card)
    costs, lanes = _Costs(state, cards), {lane: [] for lane in board['lanes']}
    for card in cards:
        card.update(costs.of(card))
        lanes[card.pop('lane')].append(card)
    counts['dropped'] = sum(_closed(t) is not None for t in tasks.values())
    return dict(board, lanes=lanes, counts=counts, day_start=today, age_s=max(0, int(now - board['updated_at'])))
