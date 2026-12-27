# Rule simulator

Status: **experimental**. For developers, and for owners who want to know what a [start gate](settings/rules.md#the-start-gates) costs them.

The simulator takes the cards that your Avalon has run and plays the weeks again, with other rules. It calls no model and changes nothing. You see, for example, whether three slots instead of two would have finished more cards.

It needs a history: with only a few cards the result says nothing.

## First: can it be trusted?

```sh
cd ~/.local/share/avalon/core/orchestration
python3 -m sim calibrate
```

This plays the last week with the present rules and compares it with what really happened. `calibrated` means that three numbers are within 20 percent: merged cards a day, the median time from start to end, and parks for each start. If it says `not calibrated`, do not believe the other commands.
`--explain` shows, card by card, where the simulation lost time.

## Compare

```sh
python3 -m sim ablate --rule overlap                      # without one rule
python3 -m sim ablate --rule slots,live_wip               # without several
python3 -m sim compare --a current --b my.json            # present rules, and the ones in a file
```

| Option | Default | What it does |
|---|---|---|
| `--n N` | 5 | Repeats with different random orders. More repeats make small differences visible |
| `--scenarios A B` | all | Which situations to play |
| `--target NAME` | none | The situation that must become better |
| `--seed S` | 0 | First random number. The same seed gives the same result |
| `--deck FILE` | made from your records | Use saved cards |
| `--state`, `--backlog` | this install | Other records |

| Situation | What it is |
|---|---|
| `last_week` | Your cards, in another order |
| `held_out_week` | The newest week. Do not use it to try things out, only for a last check |
| `p0_burst` | Eight urgent cards at once |
| `same_file_pileup` | 16 cards that all change one file |
| `vendor_no_quota` | Your busiest vendor has no quota all week |

If there is less than about two weeks of history, `last_week` and `held_out_week` are the same cards. `calibrate` then says `short history`.

## Read the result

| First line says | Meaning |
|---|---|
| `PASS` | The change is not worse in merged cards a day, better in the target if you named one, and nothing else became clearly worse |
| `FAIL` | One of these is not true. The reasons follow |
| `INSENSITIVE` | Nothing changed at all. The rule never mattered in these situations. **That does not mean that the change is safe** |

"Clearly worse" means more than 5 percent, and more than the difference between the repeats.

| Number | What it is |
|---|---|
| `merged_per_day` | Merged cards a day |
| `lead_p50_s`, `lead_p90_s` | Seconds from opening to merge: the middle card, and the slowest tenth |
| `heavy_wait_p50_s` | How long larger cards wait for their start |
| `run_p50_s` | Seconds from start to end |
| `parked_rate`, `park_per_start` | How often cards are parked. It comes from what really happened, so a start rule hardly changes it |
| `slot_idle_share`, `quota_unused_pct` | Slots and quota that nobody used |

Results are saved in `<state>/sim-results/`.

## Two traps

- **`slots` and `live_wip` hide each other.** Both limit the running cards. If you leave out only one, the other still holds, and the result is `INSENSITIVE`. Leave out both.
- **`drain` only concerns `P2` and `P3`.** If only `P0` and `P1` start in your install, there is nothing for it to hold back.

## How it calculates

A card takes as long as it took in reality, step by step. Slots, test slots, the limit for each vendor, the deploy lock, overlapping files and quota windows are simulated. A card that was parked and rescued starts twice. The quota that a card used is shared among all cards that ran at the same time, because the vendor only
reports one sum.

The code is in `orchestration/sim/`. The fixture `tests/fixtures/rule-sim-deck-2026-12-09.json` holds a real week to test with.
