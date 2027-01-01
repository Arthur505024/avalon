# Scheduler

`orchestration/scheduler.json`, in the code folder (`~/.local/share/avalon/core`) · status: **experimental**

How many cards run at once, how long a step may take, how much quota is kept back, and who builds and reviews when nothing else says so.

> **This file is part of the installed code. While it is changed, `avalon update` refuses to run.** Keep a note of your changes. Before an update, restore the file with
> `git -C ~/.local/share/avalon/core checkout orchestration/scheduler.json`, and put your changes back after it.

The next tick, within a minute, uses the new values. Check the time limits after a change:

```sh
cd ~/.local/share/avalon/core && python3 orchestration/scheduler_config.py      # prints: scheduler.json: ok
```

The column "Shipped" is the value in the file that comes with Avalon. If you delete a key, the value in the column "Without the key" applies.

## How much runs at once

| Key | Shipped | Without the key | What it does |
|---|---|---|---|
| `wip` | 2 | 2 | Slots for running cards, first check |
| `wip_live` | 2 | 1 | Slots for running cards, second check. It also counts merged cards that are being deployed. **The lower of the two numbers counts: to run more cards, raise both** |
| `p0_extra_slots` | 1 | 1 | Extra slots that only `P0` cards may use |
| `drain_at` | 3 | 3 | When this many finished branches are not merged yet, `P2` and `P3` cards wait |
| `live_priorities` | not there | `["P0", "P1"]` | Priorities that start. Add `"P2"` to let `P2` cards start |
| `live_grades` | `["simple", "dev", "heavy"]` | `["simple"]` | Grades that start |
| `cpu_slots` | `"auto"` | `"auto"` | Test suites at once on this machine. `"auto"` is the number of CPU cores minus one, at least 1 ([Test slot](../test-slot.md)) |
| `cpu_starve_min` | 30 | 30 | After this many minutes, a waiting test run goes before the other test runs, but never before a merge or the tests on `main` ([Who is first](../test-slot.md#who-is-first)) |
| `psi_cpu_max` | 20 | 20 | No card starts while work waits for the CPU at least this many percent of the time (Linux pressure reading, 10-second average) |
| `psi_mem_max` | 10 | 10 | The same for memory |
| `load_per_cpu_max` | not there | 1.0 | Used instead of the two above where the system has no pressure reading, such as macOS: the 1-minute load for each CPU core |

## What waits for what

| Key | Shipped | Without the key | What it does |
|---|---|---|---|
| `overlap_ignore` | `[]` | `[]` | Path patterns that two running cards may both change |
| `soft_overlap` | `docs/*.md`, `orchestration/file-owners.json`, `orchestration/engine-files.json`, `tests/test_*.py` | `["docs/*.md"]` | Paths that do not keep a card from starting. If both cards change the same lines, the later merge fails and that card is parked |
| `brief_required_from` | `"2026-12-06"` | no check | Cards opened since this day need a brief to start |
| `run_rules` | not there | `["trading_window", "post_merge"]` | Which start gates also hold back the next step of a card that already runs. Quiet hours always do |
| `flap_max` | not there | 3 | A card that lost its slot and got it back this many times … |
| `flap_window_min` | not there | 60 | … within this many minutes is parked with the cause `flapping` ([Blocked cards](../blocked-queue.md)) |

## Rounds, sizes and time limits

| Key | Shipped | Without the key | What it does |
|---|---|---|---|
| `max_rounds` | 2 | 2 | Builds before the card climbs to a higher grade or a stronger model |
| `timeouts_min` | `simple` 15, `dev` 30, `heavy` 45, `heavy_plan` 30, `long` 60 | the next higher grade | Minutes for one build. `heavy_plan` is for planning a `heavy` card. A build that ran out of time is repeated once with half as much again, up to `long` |
| `ladder.models` | `{"claude": ["sonnet", "opus"]}` | the same | Models of a vendor, from weaker to stronger |
| `ladder.vendors` | `claude`, `codex`, `agclaude`, `gemini`, `grok` | `claude`, `codex` | Vendors that may build, in this order |
| `ladder.max_diff` | `simple` 200, `dev` 400, `heavy` 800 | the same | Changed lines allowed for a card whose contract has no `max_diff_lines` |

A review, and the check of a whole mothership, may take 15 minutes. A deploy may take 20. These limits are not settings.

## Who builds

| Key | Shipped | Without the key | What it does |
|---|---|---|---|
| `crew_default` | `simple`: Claude Sonnet; `dev` and `heavy`: Claude Opus | Claude Sonnet | Vendor and model for each grade. The [model matrix](model-matrix.md) can change it without touching this file |

## Quota

Section `gate`. The meaning of each value: [Quota gate](../quota-gate.md).

| Key | Shipped | Without the key | What it does |
|---|---|---|---|
| `quota_gate` | `true` | `true` | `false` switches the quota gate off. Not inside `gate` |
| `gate.floor_5h` | 15 | 10 | Percent of the 5-hour window that cards do not use |
| `gate.floor_5h_ramp_min` | 30 | 30 | In the last minutes before the reset, that floor falls to 0 |
| `gate.floor_week` | 15 | 15 | Percent of the week that cards do not use. It falls evenly to 0 until the reset |
| `gate.est_5h` | `simple` 2, `dev` 6, `heavy` 15, `long` 30 | the same | First guess of what a card costs, in percent of the 5-hour window |
| `gate.min_samples` | 5 | 5 | Measurements needed before the measured cost replaces the guess |
| `gate.quantile` | 0.8 | 0.8 | Which measured cost is used: 0.8 means that 80 percent of the cards cost less |
| `gate.fixed_floor_week` | not there | none | A fixed share of one vendor's week that is kept until a date: `{"claude": {"pct": 25, "until": "2030-01-01T00:00+00:00"}}`. `until` needs the offset from UTC |
| `gate.fresh_s` | not there | 1800 seconds | How old a quota reading may be |

## Review

| Key | Shipped | Without the key | What it does |
|---|---|---|---|
| `review_vendors` | `codex`, `gemini`, `grok`, `claude` | `ladder.vendors` | Vendors that may review, in this order |
| `vendor_family` | `{"agclaude": "claude"}` | none | Vendor ids that count as the same vendor |
| `review.merge_on` | `ACCEPT`, `ACCEPT_WITH_FOLLOWUPS` | the same | Verdicts that let a card merge. Without `ACCEPT`, accepted cards are parked and wait for you |
| `review.owner_default_h` | 2 | 2 | Hours to wait for your answer after a second rejection ([Review](../review.md#when-you-are-asked)) |
| `review_cooldown.window_min` | 60 | 60 | Two reviews without a verdict within this many minutes … (5 to 720) |
| `review_cooldown.cooldown_min` | 60 | 60 | … leave the vendor out of new reviews for this long (5 to 720) |
| `review_cooldown.silent_min` | `grok` and `gemini`: 13 for a full review | 8 | One number, or for each vendor `{"full": …, "list": …}`; `list` is the second review, and what is missing counts as 8. A review that wrote nothing for this long counts as one without a verdict (2 to 60). The tools write their answer at the end, so this is in fact the time limit of a review |
| `recheck.per_day` | 3 | 3 | Finished cards a day that a second vendor reads again, when the first review came from the builder's vendor |

## Old and automatic cards

| Key | Shipped | Without the key | What it does |
|---|---|---|---|
| `ttl_p2_days` | 14 | 14 | A `P2` card that an automation or the [API](../api/README.md) opened is closed when it has not started after this many days. Cards you open yourself do not expire |
| `ttl_p3_days` | 7 | 7 | The same for `P3` |
| `p2_per_day` | 2 | 2 | `P2` cards a day that one automation may open |
| `p2_cap` | 15 | 15 | With this many `P2` cards waiting, automations open no more |

## Other keys

| Key | Shipped | What it does |
|---|---|---|
| `rules.edition` | `"personal"` | The [rule layer](rules.md#layers) for this kind of install |
| `undo_s` | 5 | Seconds the board offers "undo" after you start a card there |
| `hardcode_guard` | patterns for `/home/<name>` and `.local/state/<name>` | A card may not add such a path to a `.py` or `.sh` file. It goes back to the builder. `exclude` lists files that are not checked, `exclude_lines` single lines as `file pattern:regular expression` |
| `test_duration.warn_ratio` | 0.67 | A maintainer's check warns when 90 percent of the test runs need more than this share of the time limit |
| `test_loops.first_files` | nine test files of Avalon | Tests that a builder's own test run begins with. Only for work on Avalon itself. The other keys of `test_loops` are not there ([Test slot](../test-slot.md#testsrunsh)) |
| `survival.max_rewritten` | 0.5 | A statistic: a merged card counts as "survived" when at most this share of its lines was rewritten within 7 days |
| `k.*` | | Values for the estimate of how much quota an amount of work uses. The code is `orchestration/quest_k.py` |
| `auto_close_h`, `wait_on_owner_h`, `tick_s` | 24, 12, 30 | **No effect.** No program reads them. The timer runs the scheduler once a minute |

## When something in the file is wrong

The scheduler goes on. For a value of the wrong type, such as `"wip": "3"`, it uses the value of the committed file (`git show HEAD:orchestration/scheduler.json`), or the value in the column "Without the key" when there is none. If the file is not valid JSON, it uses
the whole committed file. The log gets one `config-warning` that names the key, and `avalon doctor` shows the same text until you correct the file.
