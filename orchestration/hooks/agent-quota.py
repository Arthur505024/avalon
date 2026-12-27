#!/usr/bin/env python3
"""Hook of Claude Code before its Agent tool: shows how much of each Claude window is used and when it resets, before a subagent starts.
Reads roster.json only, always exits with 0, never blocks. For tests: AVALON_STATE = state folder, AVALON_NOW = the time in seconds."""
import json, os, sys, time


def summary(roster, now):
    parts = []
    for a in (roster or {}).get('agents') or []:
        if a.get('agent') != 'claude':
            continue
        for w in (a.get('quota') or {}).get('windows') or []:
            if w.get('group') == 'other' or not isinstance(w.get('used_pct'), (int, float)):
                continue
            reset = w.get('resets_at')
            if isinstance(reset, (int, float)) and reset <= now:
                # resets_at has passed: only a reading from before it is out of date (time of the window, else of the vendor).
                # A newer one was read after the reset: show it, without the time to the reset
                read = w.get('checked_at') if isinstance(w.get('checked_at'), (int, float)) else (a.get('quota') or {}).get('checked_at')
                if isinstance(read, (int, float)) and read < reset:
                    parts.append(f'{w.get("name")} {w["used_pct"]:g}% used (reset passed, reading is stale)')
                else:
                    parts.append(f'{w.get("name")} {w["used_pct"]:g}% used')
            elif isinstance(reset, (int, float)):
                h = (reset - now) / 3600
                parts.append(f'{w.get("name")} {w["used_pct"]:g}% used, resets in ' + (f'{h:.1f} h' if h < 48 else f'{h / 24:.1f} d'))
            else:
                parts.append(f'{w.get("name")} {w["used_pct"]:g}% used')
    return 'Claude quota: ' + '; '.join(parts) if parts else ''


def main():
    try:
        sys.stdin.read()
    except Exception:
        pass
    try:
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        import paths            # AVALON_STATE, then paths.json, then the default
        state = paths.get('STATE')
        with open(f'{state}/roster.json') as f:
            try:                        # AVALON_NOW (seconds) replaces the time, for tests
                now = int(os.environ['AVALON_NOW'])
            except (KeyError, ValueError):
                now = time.time()
            text = summary(json.load(f), now)
        if text:
            print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext': text}}))
    except Exception:
        pass


if __name__ == '__main__':
    main()
    sys.exit(0)
