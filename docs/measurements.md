# Measurements

The measuring job reads files the engine already writes. It does not call a model or the network.
A fresh install starts it every 2 minutes: `avalon-quest-events.timer` on Linux and `dev.avalon.quest-events` on macOS,
both run `orchestration/quest_events.py sync`. That command calls the job last. A collector that fails is recorded
and does not change the command's output or exit code. `avalon uninstall` removes the timer (see [Install](install.md)).

A collector is one module in `orchestration/measure/` with `name` (string), `every` (seconds, or a `timedelta`) and
`collect(now)` (returns a row count). No collector ships in this package yet. One new file adds one; nothing else changes.
A second run while one is active leaves at once. A run stops starting collectors after 60 seconds.

## Records

### `<STATE>/measure/heartbeat.jsonl`

One JSON object per line, one line per collector per run. Kept 35 days: a later run drops a line once its `ts` is older than that.

| Field | Type | What |
|---|---|---|
| `ts` | string | Time the run was given, ISO 8601 with offset, to the second |
| `collector` | string | The collector's `name` |
| `ok` | boolean | `true` when `collect` returned |
| `rows` | integer | Count returned; `0` when `ok` is false |
| `seconds` | number | How long the call took |
| `error_class` | string or null | Exception class name when `ok` is false; otherwise null |

A gap is a stretch, inside a window, with no `ok: true` line for that collector and longer than three times its `every`.
The job reports gaps. It does not fill them, and it does not invent rows from before it was installed.
