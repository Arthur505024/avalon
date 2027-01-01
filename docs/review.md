# Review

Status: **experimental**

After its tests pass, every change is read by a model in a new session. This page says what the reviewer can answer, what each answer does, and when you are asked.

The reviewer gets the title, the card's `done_when` and the change, and can read the work copy. It does not see what the builder said. Who reviews: [Rules](settings/rules.md#how-the-reviewer-is-chosen).

## The three answers

| Answer | Meaning | What happens |
|---|---|---|
| `ACCEPT` | Nothing to correct | The change is merged |
| `ACCEPT_WITH_FOLLOWUPS` | Good enough to merge, something is worth doing later | The change is merged, and the remarks are kept |
| `REJECT` | At least one fault | Back to the builder for the next round |

The reviewer also writes its findings, one on each line:

- `BLOCKER: …` is a fault: wrong behaviour, lost data, a security problem, or `done_when` is not met. It must name a concrete case and a file.
- `FOLLOWUP: …` is a remark that does not stop the merge, for example a better name.

**No answer is not an approval.** An `ACCEPT` or `ACCEPT_WITH_FOLLOWUPS` counts only as the last line of the answer, and only if the AI tool ended without an error. If the reviewer runs out of time or answers without a verdict, another reviewer is tried. When that happens twice, the card is parked.

A reviewer with no verdict in at least 5 of its last 10 full reviews is asked last. Only the results of the past seven days count, so after that it is asked in its normal place again.

## The second round

After a rejection the builder repairs the change and the tests run again. The second review looks only at the points of the first one.

If the first rejection names a test and the project's [`default_branch`](settings/projects.md) has moved in the meantime, it is merged into the branch of the card and the tests run again before a new build is started.

A second rejection parks the card, except in the cases below.

## A card that is reviewed in full again

When a card gets another builder or a higher grade, or the `default_branch` was merged into its branch in between, the next review reads the whole change again. It knows more than the first one:

- It gets the findings of the last review, and checks each of them.
- It gets the lines that changed since the last full review, and reviews those fully.
- Older lines stop the card only for lost data, a leak, money spent without permission, work that stops or repeats, or a part of `done_when` that is not met. Everything else about them is a `FOLLOWUP`.

If the branch was built anew in the meantime, the review is a normal full one. The card's record keeps this in `full_review`.

## When you are asked

After a second rejection, Avalon asks you if one of these is true:

- each remaining point carries the mark `(could be a follow-up)`, which the reviewer adds when the point would not stop a merge by itself;
- other cards of the same chain wait for this one;
- another waiting card names this one as its reason.

| Your choice | What happens |
|---|---|
| `merge` | Merge now. The remaining points become new cards |
| `round` | One more round. **This is what happens when you do not answer within 2 hours** |
| `park` | Park it |

You are asked once for each card. While it waits, the card holds no slot. You answer on the card's page of the site. On a local install, [`avalon open`](install.md#good-to-know) signs your browser in. Without an answer the question ends with one more round after 2 hours. The time is
`review.owner_default_h` in [`scheduler.json`](settings/scheduler.md#review).

For programs: `POST /api/quest-owner` with `quest`, `choice` and optionally `reason`, from a signed-in session with the header `X-Avalon: 1`.

## What becomes of the remarks

After the merge has passed its tests:

| Finding | What happens |
|---|---|
| A `BLOCKER` that was allowed to wait | Becomes a new card with priority `P2`, for the files it names, or else for the scope of the first card. `P2` cards do not start with the shipped settings: raise the priority if you want it done |
| A `FOLLOWUP` | One line in `<state>/followups-index.jsonl`. No card |

Read the list from time to time. Nothing else reads it.

## When a fault is outside the card's files

A reviewer sometimes finds that a file outside `allowed_paths` must change. Avalon then widens the scope by that file and builds again. For each card it adds at most three files, and up to 20 more under `tests/` and `docs/`. This happens only when

- the finding says that the file must change, not only that it exists, and
- the file is under `tests/` or `docs/`, or in a top folder where the card already works.

Otherwise the card is parked with `needs scope: <path>`. A builder can ask in the same way with lines `NEEDS_SCOPE: <path> — <why>`, one for each file, all at once.

## Long changes

A change of more than 60,000 characters is shortened: whole files are left out, and the card records which. The reviewer can still open them in the work copy.

## A second look afterwards

If the builder's vendor also reviewed the change, and a second vendor is connected later, Avalon can let that vendor read the merged change once more, up to three cards a day (`recheck.per_day`). This does not undo anything. Each fault it finds becomes part of one new card
of the same project, with priority `P1`, so **it starts by itself**.

> **With English as the interface language this ends in an error.** Avalon writes the new card in Traditional Chinese and then refuses it itself. The events say `recheck error` once a minute. Set `"recheck": {"per_day": 0}` before you connect a second vendor. If the error is
> already there, delete `<state>/recheck-queue.json` as well.

## Settings

In [`scheduler.json`](settings/scheduler.md#review): `review.merge_on` (which answers merge), `review.owner_default_h`, `review_vendors`, `review_cooldown` and `recheck`.
