# Environments and quiet hours

`<settings>/environments.json` · status: **experimental** · schema: [`environments.json`](../../orchestration/schemas/environments.json)

This file does two things. Most people need only the first:

1. **Quiet hours**: a daily window in which no new work starts.
2. **Environments**: other system accounts on the same machine that run cards in their own repositories.

A new install has neither. Work may start at any time.

## Quiet hours

Add the rule `trading_window` under `rules`:

```json
{
  "environments": {},
  "rules": {
    "rules": [{"id": "trading_window", "params": {"window": ["12:00", "13:00"]}}]
  }
}
```

`window` is a start and an end, `["HH:MM", "HH:MM"]`. It may cross midnight, for example `["23:00", "06:00"]`.

> **The times are in Taipei time (UTC+8), whatever your time zone is.** For quiet hours from 09:00 to 17:00 in Berlin in winter (UTC+1), write `["16:00", "00:00"]`.

In the window:

- No card starts, and parked cards are not rescued.
- A card that already runs finishes its present step. It does not begin another build or review, gives its slot free and waits.
- Tests, merges and deploys of running cards go on.

If the window is missing or written wrongly, **no new work starts at all** until you correct it, and the scheduler prints the reason. To switch the rule off without deleting it, add `"enabled": false`.

## How your copy and the shipped file work together

| In your copy | Result |
|---|---|
| `rules` with rules | Your rules |
| `"rules": {"rules": []}` or an empty list | No quiet hours |
| No `rules` key, or a file that is not valid | The file that came with the code. It has no quiet hours in the public repository |

## Environments

An environment is another system account that takes cards from a queue folder and runs them in its own repository.

**This does not work on a new install.** Before a card is handed over, Avalon wants an exported copy of its engine for that account, and the program that makes this copy is not part of the public
repository. Without the copy, a card for an environment waits with `no engine export`.

| Field | Type | What it means |
|---|---|---|
| `environments.<name>.enabled` | true or false | Only enabled environments receive cards |
| `environments.<name>.account` | text | The system account. It must exist on this machine |
| `environments.<name>.project.repo` | path | The environment's repository |
| `environments.<name>.project.test` | command | Its test command |
| `environments.<name>.grades` | list of `simple`, `dev`, `heavy` | The grades it accepts |
| `rules` | object | A [rule layer](rules.md#layers) for this machine, applied last. Schema: [`rule-layer.json`](../../orchestration/schemas/rule-layer.json) |

An enabled environment needs `account`, `project.repo`, `project.test` and `grades`.
