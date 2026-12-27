"""The shared list of Avalon's services and scheduled jobs: this hand-written list (or this host's own, see below) plus what
plugins declare in plugin.json (orchestration/plugins.py). The first SCHEDULES must stay a plain literal list: reboot.py and
heal.py read it with ast and do not run this file."""

# The jobs install.sh creates (tests/test_plugins.py compares the two). A host with its own list keeps it in
# orchestration/schedules_host.json (private); while that file is valid it replaces these rows, so add a new timer or service
# of such a host there. The texts are for people, the state is read live from systemd.
SCHEDULES = [
    # (kind, systemd unit, owner, name, what it does)
    ('timer', 'avalon-scheduler.timer', 'hub', 'Scheduler', 'Starts waiting quests and moves running ones one step on, every minute'),
    ('timer', 'avalon-usage.timer', 'hub', 'Quota reading', 'Reads the quota of each signed-in AI tool when it is due and updates the estimates, every 10 minutes'),
    ('timer', 'avalon-quest-events.timer', 'hub', 'Measuring job', 'Runs measurement collectors and records quest status changes every 2 minutes'),
    ('service', 'avalon-site.service', 'hub', 'Avalon console', 'This website; also starts repeating tasks'),
]

import plugins as _plugins  # noqa: E402  avalon/__init__ has put orchestration on sys.path; this reads only JSON and imports no plugin code
PUBLIC_SCHEDULES = SCHEDULES                        # the rows above
CORE_SCHEDULES = _plugins.core_rows(SCHEDULES)      # those, or this host's own list; without the plugins' rows


def current():
    """Core + present plugins (schedules_host.json and plugin.json are read each time: a plugin removed while the site runs is gone)."""
    return _plugins.merge(PUBLIC_SCHEDULES)


SCHEDULES = current()    # the list at import time, for code that needs it only once at the start, such as HEAL_UNITS


def plugin_units():
    """Units that only a plugin declares: the plugin can be there without its job being installed."""
    return {row[1] for row in current()} - {row[1] for row in _plugins.core_rows(PUBLIC_SCHEDULES)}


def plugin_errors():
    """Broken plugins, which are left out of the list: [{plugin, error}], so that a page can show them."""
    return _plugins.plugin_errors()


def retired_units():
    """Units that a removed plugin left behind: recorded before, but declared by nobody now."""
    return _plugins.retired_units()
