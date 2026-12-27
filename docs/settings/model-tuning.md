# Model tuning

`<settings>/model-tuning.json` · status: **experimental** · written by Avalon, not by hand · schema: [`model-tuning.json`](../../orchestration/schemas/model-tuning.json)

What Avalon learned about models from its own results: which cheaper model reviews as well as a stronger one, and which model fails too often at a kind of work.

These adjustments are used when `dispatch` or a conversation picks a model for a job that is **not** a card. The models for cards come from the [model matrix](model-matrix.md).

```json
{
  "adjustments": [
    {"rule": "cheaper", "agent": "claude", "kind": "review", "from": "opus", "to": "sonnet",
     "basis": "reviews", "reason": "sonnet reviews as well as opus: …", "since": 1796639053, "evidence_ts": 1796661505}
  ]
}
```

| Field | Type | What it means |
|---|---|---|
| `adjustments` | list | One entry for each decision. `rule`, `agent`, `kind`, `from` and `to` are required |
| `rule` | `cheaper` or `weak` | `cheaper`: a cheaper model does this work as well. `weak`: the model fails at this work, use a stronger one |
| `agent` | text | The vendor id |
| `kind` | text | The kind of work, for example `review` or `write` |
| `from`, `to` | text | The model that is replaced, and the one that replaces it |
| `basis` | `reviews` or `completion` | The evidence: verdicts of reviewers from another vendor, or whether jobs finished |
| `reason` | text | The numbers in a sentence |
| `since`, `evidence_ts` | seconds since 1970 | When it took effect, and the time of the newest evidence |

An entry stops counting when there is no new evidence for 14 days (`model_choice.tune_decay_days` in `orchestration/policy.json`).

**On a new install nothing calculates these entries by itself.** The maintainer's server does it once an hour. To do it by hand:

```sh
cd ~/.local/share/avalon/core
python3 orchestration/tune.py            # calculate and save
python3 orchestration/tune.py --show     # show the entries that count now
```

To undo an entry, revert its commit in the settings repository.
