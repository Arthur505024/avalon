"""Running cards that went back to the queue because quota or a goal blocked them (quest_runner._block). They hold no slot; when the block is over
and a slot is free, they go on at resume_step. See docs/blocked-queue.md. The scheduler is imported in the functions: no circular import."""
import contextlib

import pipelines

BLOCKED_STEP = 'blocked'      # what scheduler.slot_step says for a blocked card
MOTHER_WAIT = 'children'      # a mothership waits for its child cards
assert MOTHER_WAIT in pipelines.steps_using('live', held=False)


def holdless(step):
    """This step holds no slot: blocked, or waiting for the owner. OWNER_WAITS is read each time, because it can change."""
    return step == BLOCKED_STEP or step in pipelines.OWNER_WAITS


def idle(step):
    """A running card in this step holds no slot: holdless, or a mothership that waits for its child cards. The slots of a mothership are those of
    its running child cards, and are free again when these are blocked. If it held one itself, the child cards could wait for that slot while
    it waits for them, for ever."""
    return holdless(step) or step == MOTHER_WAIT


def room(st, snap, cfg, tasks):
    """May a card whose block is over come back? Only when a slot is free; it does not hold one itself."""
    import quest_runner, scheduler
    steps = {r: scheduler.slot_step(quest_runner.load(r)) for r in quest_runner.active()}
    steps[st['id']] = BLOCKED_STEP
    seen = {r['id'] for r in snap.get('running') or []}
    running = list(snap.get('running') or []) + [{'id': r} for r in steps if r not in seen]
    task = tasks.get(st['id']) or {}
    return scheduler.live_slots(running, steps, tasks, joining=task) < scheduler.slot_cap(cfg, task.get('priority') or 'P2', 'wip_live')


@contextlib.contextmanager
def rooms(quest_runner, snap, cfg, tasks):
    """Sets quest_runner.ROOM and OUTSIDE (broken main, quiet hours, start rules) while scheduler.tick moves the cards, and clears them after."""
    from rules import outside
    quest_runner.ROOM = lambda st: room(st, snap, cfg, tasks)
    quest_runner.OUTSIDE = outside.Outside(snap, cfg, tasks)
    try:
        yield
    finally:
        quest_runner.ROOM = quest_runner.OUTSIDE = None
