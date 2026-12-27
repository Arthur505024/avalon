# Costs and quota

Status: **experimental**.

## Whose quota is spent

Yours. Avalon starts the vendor's own program (`claude`, `agy`, …) on your machine, signed in with your account. It has no account, no
server and no price of its own. A card uses the same quota as a conversation you have with the AI tool yourself.

That also means a busy Avalon can use up the quota you wanted for your own work today. The sections below show how to prevent that.

## The rule: nothing is spent unless you started it

Every model call must name a reason: a card, a button you pressed, a conversation, or an automation you switched on. A call without a reason is
refused and recorded. On a new install every automation is **off**, so an install without cards makes no model calls.

Check it yourself:

```sh
wc -l ~/.local/share/avalon/state/spend-origins.jsonl     # one line per model call or refused call; no file = none yet
tail -n 3 ~/.local/share/avalon/state/spend-origins.jsonl
```

Reading your quota is not a model call for Claude: Avalon runs `claude -p /usage`, a built-in command. If that reading fails, there is a
second way that costs a few tokens. It belongs to the automation `usage` and is refused on a new install, so lines with `"caller": "usage"` and
`"allowed": false` are normal. The settings are described in
[Spend origins](spend-origins.md).

"You started it" covers everything a card needs. One card can lead to more than two calls:

| When | Model calls |
|---|---|
| A card that works the first time | 2: one build, one review |
| Tests fail or the review rejects | One more build, and one more review if the tests pass, per round |
| Builds or tests still fail after 2 rounds | The card [climbs](how-it-works.md#when-something-fails) to a higher grade, a stronger model, then another vendor, with new rounds each time |
| The review rejects twice | No more calls. The card is parked |
| A parked card is [rescued](rescue.md) | At least one more review, at most 2 rescues for each card |
| A `heavy` card | A planning call first, then the calls of its child cards, then an overall check. For the first cards of [your own project](limits.md#your-own-project) use `dev` |
| You connect a second vendor later | Up to 3 finished cards a day that only had a same-vendor review can be read again (`recheck.per_day`) |

In a test with a fake Claude, one AI tool and tests that could never pass, a `simple` card used **4 builds** and no review before it was parked. With a second
vendor connected there is one more rung on the ladder, with two more rounds.

## When a card may start

The scheduler checks the quota of the tool that would build. It reads the 5-hour window and the weekly window and starts the card only if

```
what is left  −  estimate for this card  ≥  floor
```

| | 5-hour window | Weekly window |
|---|---|---|
| Floor (never used by cards) | 15%, shrinking to 0 in the last 30 minutes before the reset | 15%, shrinking evenly to 0 until the reset |
| Starting estimate | `simple` 2%, `dev` 6%, `heavy` 15%, `long` 30% | Derived from the 5-hour estimate |

The estimates are starting values. After 5 clean measurements for a grade, the measured value is used.

- If the reading is older than 30 minutes, it is read again. If a quota that was readable before stays unreadable, the card waits.
- If the quota is too low, the card waits, or another connected AI tool takes it, with the model that the [model matrix](settings/model-matrix.md) names for it. Waiting is not a failure.
- The gate applies to starting a build. A card that is already running goes on to its review.
- A tool whose quota has **never** been readable, for example one that only uses an API key, runs one card at a time **without any quota
  check**. With an API key that is real money, and Avalon has no cap for it. Set a spending limit at the vendor. See
  [Limits](limits.md#subscriptions-plans-and-api-keys).

Avalon cannot see how much of your quota you will use yourself. It only sees the total after the fact.

To see the current reading:

```sh
avalon get quota
avalon get blocked      # why each waiting card is waiting
```

## How to cap it

From the bluntest tool to the finest:

1. **Stop starting anything.** This file stops the whole scheduler. A job that is already running finishes, and nothing follows it.

   ```sh
   touch ~/.local/share/avalon/state/scheduler.off      # remove the file to continue
   ```

2. **Do not queue it.** Cards with priority `P2` or `P3` stay in the queue and do not start with the shipped settings. Raise one when you want it:

   ```sh
   avalon set priority ID P1 --why "start this now"
   ```

3. **Keep more for yourself.** Change the floors in `~/.local/share/avalon/core/orchestration/scheduler.json`, section `gate`:
   `floor_5h` and `floor_week` are percentages. `fixed_floor_week` keeps a fixed share of one vendor's week until a date
   ([Quota start gate](quota-gate.md#fixed-weekly-reserve-until-a-date)).
4. **Fewer cards at once, fewer rounds.** Same file: `wip` and `wip_live` (2 cards at once; the lower of the two numbers counts), `max_rounds` (2 rounds before the card climbs).
5. **Only at certain hours.** The rule `trading_window` in `~/.config/avalon/private/settings/environments.json` stops new work in a
   daily window. Its times are in Taipei time (UTC+8), whatever your time zone is ([Environments](settings/environments.md)).

`scheduler.json` is part of the installed code, and there is no separate file for your own values yet. While it is changed, `avalon update` refuses to
run. Keep a note of your changes, restore the file before an update with
`git -C ~/.local/share/avalon/core checkout orchestration/scheduler.json`, and apply them again after it.

There is **no overall limit in money or tokens per day** for ordinary cards. A weekly budget exists only for [goals](settings/goals.md#switches-and-weekly-budget).

## One subscription

One tool is enough for the whole pipeline.

- The builder and the reviewer come from the same vendor. The review runs in a new session, one model higher if there is one. With Claude and a `simple`
  card that is Sonnet for the build and Opus for the review.
- The closing summary says `same-vendor review`.
- When the quota is used up, cards wait for the reset.

## What a second subscription adds

- The reviewer is from another vendor than the builder.
- When one tool is out of quota, the other can build.
- There is one more rung on the ladder when a card keeps failing.

It does not make a single card faster, and two cards at once stay the limit until you raise both `wip` and `wip_live`. On a new install, only some tools can be a second one today: see
[Limits](limits.md#vendors).

## What a card did cost

Token counts are written to the state folder for each call. `avalon -o json describe quest ID` shows the ledger of a card. Dollar
amounts in Avalon are **API-equivalent estimates** from list prices. They are not what your subscription charges you.
