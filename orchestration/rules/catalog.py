"""Texts of the rules page: names, explanations, parameter labels and ranges, and the table of decision points. The page has no texts of its own.
Order, layer and function of the start rules are in start.py. Where a parameter comes from:
('cfg', path, default) = scheduler.json; ('param', key) = params of that rule in the layered settings (rules/layers.py)."""

# id -> (name, explanation, [(label, source, allowed range or None)])
START = {
    'quota_data': ('Quota readings are fresh', 'Nothing starts while the quota readings are missing or older than 15 minutes.', []),
    'trading_window': ('Quiet window', "No new work inside this host's quiet window.",
                       [('Window', ('param', 'window'), None)]),
    'chain': ('One card per chain', 'Cards that belong to one mothership run one at a time.', []),
    'drain': ('Finish before starting', 'When too many branches wait to merge, P2 and P3 cards wait.',
              [('Unmerged branches', ('cfg', ('drain_at',), 3), '2–6')]),
    'slots': ('Slots', 'How many cards may be at work at once. A P0 may take extra slots.',
              [('Cards at work', ('cfg', ('wip',), 2), '1–4'), ('Extra for P0', ('cfg', ('p0_extra_slots',), 1), '0–2')]),
    'after': ('Dependencies', 'A card waits until every card it depends on is merged.', []),
    'excl': ('Declared exclusions', 'Two cards that name each other as exclusive never run together.', []),
    'overlap': ('Same files', 'A card waits while a running card changes the same files. '
                'A built card blocks only on the files it really changed.',
                [('Ignored paths', ('cfg', ('overlap_ignore',), []), None)]),
    'quota_ok': ('A vendor has quota', 'At least one vendor the card can use has quota to dispatch.', []),
    'pressure_unknown': ('Host pressure is readable', 'Without CPU and memory pressure readings, nothing starts.', []),
    'cpu': ('CPU pressure', "No new card while the host's CPU pressure is above the limit.",
            [('Limit', ('cfg', ('psi_cpu_max',), 20), '10–60')]),
    'memory': ('Memory pressure', "No new card while the host's memory pressure is above the limit.",
               [('Limit', ('cfg', ('psi_mem_max',), 10), '5–30')]),
    'p3': ('P3 only on spare quota', "P3 cards start only when some vendor's quota would otherwise go to waste.", []),
    'dispatch_running': ('Not already running', 'A card that already has a job running is never started twice.', []),
    'goal_off': ('Goal is switched on', "A quest of a goal that is switched off, or any goal's quest while all goals "
                 'are off, does not start. Running quests finish.', []),
    'children': ('Mothership waits for its cards', 'A mothership that has sent out its cards does not start again.', []),
    'live_grade': ('Difficulty is switched on', 'Only difficulties that are switched on may start.',
                   [('Switched on', ('cfg', ('live_grades',), ['simple']), None)]),
    'live_priority': ('Priority is switched on', 'Only priorities that are switched on may start.',
                      [('Switched on', ('cfg', ('live_priorities',), ['P0', 'P1']), None)]),
    'contract': ('Contract is complete', 'A card needs done-when, allowed paths and a verify command.', []),
    'post_merge': ('After-merge actions are allowed ones', 'Actions that run after the merge must be on the allowed list.', []),
    'brief': ('Brief is complete', 'Cards added after the start date need a plain-language brief.',
              [('Required from', ('cfg', ('brief_required_from',), None), None)]),
    'live_wip': ('Cards really at work', 'Counts cards that hold a slot right now, including ones being deployed.',
                 [('Cards at work', ('cfg', ('wip_live',), 1), '1–4')]),
    'quota_gate': ('Quota floor', "The vendor that will build must keep a floor of its 5-hour and weekly quota "
                   "after this card's estimated use.",
                   [('5-hour floor', ('cfg', ('gate', 'floor_5h'), 10), '5–40'),
                    ('Weekly floor', ('cfg', ('gate', 'floor_week'), 15), '5–40')]),
    'model_quota': ('The model\'s own weekly quota', 'A model with its own weekly window must have room, '
                    'or a weaker model of the same vendor takes the card.', []),
}

# Rules that do not decide about a start: for "Crew" on the rules page and "Reviews it" on a card. Same form as START
CREW = {
    'review_pick': ('Reviewer model', 'Another vendor reviews first, in the review order. The reviewer model is at least '
                    "the builder's level and the lowest one that meets it, never simply the strongest; vetoed models or "
                    'no quota skip that vendor. The build model matrix does not affect review.',
                    [('Levels above the builder', ('param', 'raise_levels'), '0–1')]),
}

# Which direction makes a number stricter (blocks more): (rule id, param) -> 'lower' or 'higher'. Proposals for other params are refused
TIGHTER = {
    ('drain', 'drain_at'): 'lower', ('slots', 'wip'): 'lower', ('slots', 'p0_extra_slots'): 'lower',
    ('cpu', 'psi_cpu_max'): 'lower', ('memory', 'psi_mem_max'): 'lower', ('live_wip', 'wip_live'): 'lower',
    ('quota_gate', 'floor_5h'): 'higher', ('quota_gate', 'floor_week'): 'higher',
}

# Decision points. The number of start rules comes from the engine; the others are counted by hand
POINTS = (
    ('start', 'Start', None, True, 'Whether a queued card may start now.'),
    ('crew', 'Crew', 6, False, 'Who builds and who reviews.'),
    ('failure', 'Failure', 21, False, 'What happens after a failed build, test or review.'),
    ('rescue', 'Rescue', 8, False, 'Whether and how a parked card is brought back.'),
    ('merge', 'Merge', 21, False, 'Whether a finished branch may merge and go live.'),
)
