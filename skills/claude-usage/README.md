# Claude quota

Shows how much of your Claude subscription is used, and when it is full again. The usage service runs it for you; you rarely need it by hand.

```sh
cd ~/.local/share/avalon/core/skills/claude-usage
./claude-usage.sh                 # one line. The text is in Traditional Chinese
./claude-usage.sh --json          # for programs, and in English
./claude-usage.sh --gate 70       # exit code 3 if 70 percent or more of the 5 hours is used
```

`avalon get quota` shows the last saved reading without asking again.

## What it reads

| Key | What it is |
|---|---|
| `five_hour` | The 5-hour window |
| `seven_day` | The week, for all models together |
| `fable_week` | A separate weekly limit for the largest model, if your plan has one |

Each has `used_pct` (percent used), `resets_at` and `checked_at`.

It runs `claude -p /usage`, a built-in command that calls no model. Reset times are understood in any time zone. If the name of the zone is unknown, the whole reading counts as failed, instead of showing a wrong time. A window at 0 percent has no reset time: it has not begun. If that gives nothing, it would send a very small request to a small model. That costs quota, needs the automation `usage` ([Spend origins](../../docs/spend-origins.md)), and is refused on a new install.

`--model NAME` skips the free way and asks with that model. This costs quota.

## Options and exit codes

| Option | What it does |
|---|---|
| `--json` | Print JSON |
| `--write FILE` | Also save the reading. For each window the newer reading is kept. Can be given several times |
| `--gate N` | End with code 3 when N percent or more of the 5-hour window, or 95 percent of the week, is used |
| `--model NAME` | Ask with this model instead of the free command |

| Code | Meaning |
|---|---|
| 0 | Fine |
| 2 | Could not read: signed out, no network, or the request was refused |
| 3 | At or over `--gate` |

With only an API key there is no such quota, and the result is code 2.
