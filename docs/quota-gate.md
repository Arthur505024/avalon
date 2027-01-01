# Quota gate

Status: **experimental**

The quota gate is the last check before a card starts. It makes sure that enough of your subscription is left, for the card and for your own work.

It looks at the vendor that would **build** the card, and at two windows: the last 5 hours and the week. In both, this must hold:

```
what is left  -  expected cost of the card  >=  floor
```

If it does not, the card waits, or another connected vendor builds it. Waiting is not a failure and costs nothing.

## See the present state

```sh
avalon get quota        # used percent and reset time of each window
avalon get blocked      # why each waiting card is waiting
```

A reason looks like this: `quota gate: claude 5h: left 18% - est 6.00% (dev, seed) = 12.00% < floor 15.00%, short by 3.00 pts`.

## The three numbers

**What is left** comes from the vendor. The service `avalon-usage` reads it every 10 minutes.

**The expected cost** starts as a guess and is measured later. The guesses are 2, 6, 15 and 30 percent of the 5-hour window for the grades `simple`, `dev`, `heavy` and `long`. The cost for the week is
derived from them. After 5 clean measurements of the same grade and vendor, Avalon uses the measured value that 80 percent of the cards stay below.

**The floor** is the part that cards never use:

| Window | At the start | Until the reset |
|---|---|---|
| 5 hours | 15 percent | Stays, and falls to 0 during the last 30 minutes |
| Week | 15 percent | Falls evenly to 0. In the middle of the week it is 7.5 percent |

The closer the reset, the less there is to save.

All these numbers are in the section `gate` of [`scheduler.json`](settings/scheduler.md#quota).

Models with a weekly limit of their own are checked in the same way. If that limit is reached, another model of the same vendor builds, or the card waits when it names that model.

## Old readings

A reading older than 30 minutes does not count.

1. The scheduler reads that vendor again, at most once in 5 minutes, and decides on the new value.
2. If it still cannot be read, another vendor builds, if there is one with quota.
3. If there is none, the card waits, for example with `claude 5h quota reading is older than 30 min`.

Besides that, the scheduler starts nothing at all when the last look at your tools is older than 15 minutes. Then the service `avalon-usage` is probably not running ([Troubleshooting](troubleshooting.md#4-the-card-waits-the-quota-reading-is-old-or-unreadable)).

To accept older readings, set `gate.fresh_s` in seconds, for all vendors or for one window of one vendor:

```json
"fresh_s": {"default": 1800, "claude": {"5h": 3600}}
```

## Another vendor builds instead

When the default vendor is below its floor, cannot be read, is paused or is not signed in, the scheduler goes through `ladder.vendors` in `scheduler.json` and takes the first that is connected, allowed by the card's goal, and has quota. **The vendor must
be switched on for the card's grade in the [model matrix](settings/model-matrix.md), and it uses the model of that cell.** A vendor for whose cell no model is known is passed over. Without a [list of models](settings/model-matrix.md#first-get-the-list-of-models), or with the matrix switched off, only the order counts.
The card's record says who built it and why.

A later round stays with the vendor that built the first one. If that vendor is paused, not signed in or out of quota, the card moves to another vendor or waits.

If the tool is not installed or not signed in, a [stand-in](setup.md#one-tool-is-enough) takes its place before this check. If no tool is connected, the reason is
`no AI tool is connected; install and sign in to one of them (…)`.

## Without a quota

A tool that is signed in with an API key has no such windows, and its quota has never been read. Avalon then runs **one card at a time and checks nothing**. The next card waits with `one card at a time until the first quota reading`, and `avalon doctor` says the same. With an API key
each call costs money: set a limit at the vendor.

## Fixed weekly reserve until a date

To keep more of a week for yourself until a certain day, add this to the section `gate`. It is not set by default:

```json
"fixed_floor_week": {"claude": {"pct": 25, "until": "2027-01-15T18:00+01:00"}}
```

Until then, cards leave 25 percent of Claude's week alone. The value does not fall toward the reset. After the date the entry has no effect, and you can delete it. `until` needs a time zone. Rounds after a failed build
follow the same rule.

## Not the same: the reserve for conversations

`policy.json` has a value `reserve`. It only applies when you, or a conversation, let `dispatch` choose a vendor. It has no effect on cards.

## Switch it off

`"quota_gate": false` at the top level of `scheduler.json`. Cards then start until the vendor refuses. A build that the vendor stopped waits for the reset and goes on in the same work copy.
