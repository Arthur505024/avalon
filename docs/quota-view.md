# Quota view

Status: **experimental**

How much of each subscription is left, when it is full again, whether it will last, and how much of it Avalon used.

```sh
cd ~/.local/share/avalon/core
skills/dispatch/dispatch quota --view               # one line for each account and window
skills/dispatch/dispatch quota --view --closed 3    # also the last 3 windows that ended
skills/dispatch/dispatch quota --view --json        # everything, for programs
```

For the plain numbers, `avalon get quota` is enough.

## The columns

| Column | What it says |
|---|---|
| `pool` | Vendor and account |
| `win` | The window: `5h`, `week`, or the name the vendor gives |
| `left` | Percent left |
| `refill` | Time until it is full again |
| `pace/h` | Percent used per hour, over the last 3 hours |
| `outlook` | `dry in …`: at this pace it is used up before the reset. `~N% unused`: about this much will be left over |
| `Avalon / elsewhere` | What Avalon used, and what you or other programs used |

`?` and `unknown` mean that there are too few readings yet. `level unknown` means that Avalon cannot read this vendor's quota.

## Who used it

The vendor only reports one number for everything. Avalon calculates its own share: the price of its calls, at public API rates, times a factor that it measures over time. What remains is "elsewhere".

Both are estimates with a margin, for example `12±2.4%`. You see:

| Text | Meaning |
|---|---|
| `too small to tell` | The margin is larger than the value |
| `≥12±2.4%`, `≤40%` | Some calls had no known price. Avalon used at least this much, and elsewhere at most that much |
| `k not calibrated yet for …` | Avalon has not seen enough work with this vendor. Normal on a new install |
| `… exceeds the … reading; k not trustworthy` | The estimate is larger than the whole reading, so neither number is shown |

## For programs

`GET /api/quota` returns the same data to a signed-in user of the site. The output of `/metrics`, in Prometheus format, has these series besides `hub_quota_used_ratio`, `hub_quota_resets_timestamp_seconds` and
`hub_quota_read_timestamp_seconds`. Their labels are `pool`, `vendor`, `account` and `window`:

| Series | Value |
|---|---|
| `hub_quota_left_ratio` | Share left |
| `hub_quota_pace_ratio_per_hour` | Share used per hour |
| `hub_quota_runs_dry_timestamp_seconds` | When it is used up, if that is before the reset |
| `hub_quota_projected_unused_ratio` | Share that will be left over |
| `hub_quota_avalon_used_ratio`, `hub_quota_elsewhere_used_ratio` | Who used it. Only when the margin is smaller than the value |

The code is `orchestration/quota_view.py`. It reads `quota-history.jsonl`, the ledger of calls and `quest-k.json` in the state folder.
