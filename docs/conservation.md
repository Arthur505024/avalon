# Conservation checks

Status: **experimental**. For developers of Avalon. Not needed to use it.

What goes in must come out, or still be there. If a change loses a card, counts a cost twice or forgets an hour, one of four sums no longer adds up. This check calculates them from the records in the state folder. It only reads, and calls no model.

```sh
python3 orchestration/sim/conservation.py                                   # yesterday
python3 orchestration/sim/conservation.py --from 2026-12-20 --to 2026-12-22 # a range; the end is not included
```

It prints JSON and ends with exit code 1 if a sum does not add up. `--state` and `--backlog` point to other records.

## The four sums

| Name | What must be equal |
|---|---|
| `flow` | For each status: cards that came in, minus cards that left, and the difference between the cards there at the end and at the start |
| `ledger` | The cost of a card, and the sum of its steps, and the sum by vendor |
| `mothership` | The stored total of a mothership, and its own cost plus that of all child cards |
| `time` | The time from opening to closing a card, and the sum of its steps, its waiting, parked and blocked time |

- Child cards without a price are listed in `unpriced_children`. They are not an error.
- In `time`, some seconds between two steps always belong to nothing. That is reported, not counted as an error. More time in the parts than in the whole is one.
- The tolerance is 0.005 dollars and 60 seconds.
- Quota is not checked. Vendors report whole percents, which is too coarse.

A day begins at midnight in Taipei (UTC+8).

## Every day

`python3 orchestration/nightly.py conservation` checks yesterday once. It writes `<state>/conservation/<date>.json`, and one line in `<state>/conservation-notes.jsonl` when something is wrong. The installer sets up no timer for it.

The same sums are tested with invented records in `tests/test_conservation.py`. If such a test fails after your change, the change loses or doubles something. Correct the change. Do not raise the tolerance.
