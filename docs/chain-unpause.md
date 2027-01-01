# Cards in a chain

Status: **experimental**

Sometimes one card can only start when another one is merged. You say so with `after` in the [card file](cli.md#every-field-of-a-card). The child cards of a [mothership](quest-kinds.md#a-heavy-card) are put in such an order by the planner. The earlier card is
the *predecessor*, the later one the *follower*.

## What happens

| The predecessor | The follower |
|---|---|
| waits or runs | Waits, with the reason `waiting on <id> to merge` |
| is merged | Starts like any other card. It does not wait for the deploy |
| is parked | Waits. It is not parked with it |
| is put back to work and merged | Starts |
| is closed because another card replaced it or took it in (`closed_into`) | Waits for that other card instead, also in another chain. If that is the follower itself, it does not wait. `after` keeps the first id, so the first card counts again when you reopen it |
| is closed without being done, and no card took it over | **Waits for ever**, and the reason says that the card will not merge. Remove the entry from `after`, or close the follower |

## When a merged change is undone

After the merge the tests run again, and the project may be deployed. If one of these fails, the merge is undone. Followers in the same chain that have already started are then stopped, because their code is built on something that is
gone. They keep their work copy and hold no slot.

This also happens when the undone card had [taken over](#what-happens) the predecessor, even if you have reopened the predecessor since. The follower then waits for the reopened card.

When the predecessor is merged again, `main` is merged into the follower's branch, and it goes on. Its checks, tests and review run again. This does not count as a round, nor as a rescue.

If `main` cannot be merged into the follower's branch without a conflict, the follower stays where it is, and the event `chain-unpause-conflict` says so.

## A mothership

When a child card is parked, the mothership is parked too, with `child <id> was parked: …`. When that child is merged, or its reason has gone, the mothership goes back to waiting for its children by itself.

It stays parked when the child was cancelled, replaced or merged into another card: then you decide what should happen ([Card actions](quest-actions.md)).

## Older records

Earlier versions paused the followers instead of blocking them. Such cards have a `paused_reason` like `chain predecessor <id> parked`. They are still released when the predecessor is merged, or the card that took it over. Each release is an event `chain-unpause`.

This does not depend on `rescue.off` or on quiet hours.
