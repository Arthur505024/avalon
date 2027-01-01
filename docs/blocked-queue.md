# Blocked cards

Status: **experimental**

A card is **blocked** when it could go on, but something outside it has to happen first. It holds no slot, its rounds do not count up, and it goes on by itself. That is the difference to a **parked** card, which has given up and
needs a [rescue](rescue.md) or you.

```sh
avalon get blocked                 # waiting cards, grouped by reason
avalon describe quest ID           # one card
```

## Reasons

| Code | The card waits for | It goes on when |
|---|---|---|
| `quota` | A vendor with enough quota | A newer reading shows that there is some |
| `chain_unmerged` | The card before it, which is not merged yet | That card is merged, or the card that [took it over](chain-unpause.md#what-happens) |
| `chain_parked` | The card before it, which is parked | That card is put back to work and merged ([Cards in a chain](chain-unpause.md)) |
| `scope_held` | A file that its scope was widened to, and that another running card is using | The other card is finished |
| `quiet_window` | The end of the [quiet hours](settings/environments.md#quiet-hours) | They are over |
| `goal_off`, `goal_budget` | Its [goal](settings/goals.md#switches-and-weekly-budget), which is off, or has used up its budget | The goal is switched on again |
| `deploy_lock` | Its turn to be deployed: another card is being deployed, a [visual change on `main`](confirm-before-deploy.md#what-happens) is not confirmed or was rejected and is still there, or the main checkout has uncommitted changes. The reason says which | None of these is left. In the main checkout, commit or undo the changes; `backlog/tasks.json` and untracked files do not count |
| `main_red` | A repair of tests that already fail on `main` | The repair is merged. Then `main` is merged into this card's branch and its tests run again. Does not occur in the public edition, where Avalon [does not open repair cards](public-edition.md#failing-tests-that-no-card-caused) |
| `environment` | A CI service that did not work | After 15 minutes it is tried again. With `local` or `auto` in the [list of test runners](settings/projects.md#tests-on-a-ci-service) the tests run on this machine instead, and the card does not wait |
| `start_denied` | Another [start gate](settings/rules.md#the-start-gates), named in `rule_id` | The gate says yes |

A build that is stopped by used-up quota or by a switched-off goal keeps its work copy and what was done so far. It goes on at the same step as soon as the reason is gone and a slot is free. A card that waits to be deployed does not need a free slot.

## Waiting cards and running cards

For a card that has **not started**, the reason is worked out again at every tick, and replaced when it changes. Cards that you paused, and cards that wait for your answer, are left alone.

A **running** card is blocked only between steps. Its present test run or merge is finished first. The exception is a goal that is switched off: it stops a running build or review.

These are the card's own faults and never count as blocked: its own failing tests, a second rejection by the reviewer, a change outside its scope. They lead to another round, or the card is parked.

## Cards that keep losing their slot

A card that lost its slot and got it back three times within an hour is parked with the cause `flapping`. Otherwise it could take a slot again and again without getting anywhere. Cards that wait to be deployed are not counted: they hold no slot. The numbers are `flap_max` and `flap_window_min` in
[`scheduler.json`](settings/scheduler.md#what-waits-for-what).

## How long cards waited

Every change is one line in `<state>/blocked-events.jsonl`:

```json
{"event": "blocked", "who": "system", "rule": "quota", "params": {"vendor": "claude"}, "ts": 1796639053, "step": "build", "card": "27da29a7"}
```

A card's record has the present reason in `blocked_by` and the seconds spent on each reason in `blocked_seconds`. For a sum over all cards, `blocked.summary(now, since=…)` in `orchestration/rules/blocked.py` adds up the file.
