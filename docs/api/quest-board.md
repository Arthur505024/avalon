# Board snapshot

Status: **experimental**. For developers of the site. These files are internal and not part of `/api/v1`.

After every tick the scheduler writes two files into the state folder:

| File | What it is | Shape |
|---|---|---|
| `quest-board.json` | The board: all cards by state, the slots, the queue with its reasons. Served as `/api/quest-board` | `orchestration/specs/quest-board.schema.json` |
| `quest-board-causes.json` | More about single cards, by id | Below |

Both are written by `publish()` in `orchestration/quest_board.py`. They are two separate writes, so a reader may see one from this tick and one from the last.

## `quest-board-causes.json`

| Key | What it holds |
|---|---|
| `updated_at` | Time of the tick, in seconds since 1970 |
| `cards` | `{id: {category, summary, ts}}`: the last failure or wait of a card |
| `owner_wait` | `{id: code}`: parked cards that wait for the owner |
| `holder` | `{id: {who, reason, used, limit, title}}`: for every parked card, who moves it next |

### Who moves a parked card next

`used` and `limit` count the [automatic rescues](../rescue.md) of the card.

| `who` | `reason` | Meaning |
|---|---|---|
| `owner` | the code from `owner_wait` | You: it was paused by you or needs your answer |
| `auto` | `retry` | Rescue: it will try again when its condition is met |
| `auto` | `chain`, `child` | It goes on when the card before it, or its child card, does |
| `avalon` | `cap_reached` | Nobody by itself: its rescues are used up |
| `avalon` | `same_reason` | Nobody: it failed again for the same reason |
| `avalon` | `not_rescuable` | Nobody: this cause is never rescued |
| `avalon` | `circuit_open` | Nobody: rescue is stopped or switched off |
| `avalon` | `predecessor_closed`, `predecessor_stuck`, `child_stuck`, `chain_loop` | Nobody: the card it waits for will not come, or the cards wait for each other in a circle |

The value `avalon` means "a person has to look", in spite of its name.

## Fields of a card on the board

| Field | What it is |
|---|---|
| `lights` | The row of lights. `{slots, index, state}`: the labels, which one is lit, and `active`, `done` or `parked`. For a pipeline with many stages `{progress, state}`, with a share from 0 to 1 |
| `report` | For a card of the kind `report`: the path of the text in its project |
| `holder` | For a parked card: the same as in the second file |
| `blocked_by` | For a waiting card: [why it is blocked](../blocked-queue.md#reasons) |
