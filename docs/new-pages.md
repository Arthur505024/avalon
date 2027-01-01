# The new pages

Status: **experimental**. The redesigned pages are built beside today's ones at `/next/<page>`. No page links there yet. A page takes over its old address in a quest of its own, which asks the owner first.

## Where things are

| File | What it is |
|---|---|
| `hub-web/ui/<page>.html`, `<page>.js` | One page: its markup (one `<main id="main">`) and its script |
| `hub-web/ui/kit.css` | Shared styles. Part 1 is `quest.html`'s own rules, compared by a test; part 2 is only for the new pages |
| `hub-web/ui/core.js` | Shared helpers: words, money, times, asking the server, reading again, writing a part of the page again |
| `hub-web/ui/_shell.html` | The document around every page. Not a page itself |
| `hub-web/i18n/ui/`, `hub-web/i18n/ui-<page>/` | Words: shared ones, and those of one page (which win). Four languages, see [Interface languages](i18n.md) |
| `hub-web/avalon/ui_routes.py` | Puts a page together, draws the shared header, answers `/api/ui/*` |
| `tests/ui_pages.py` (not in the public copy) | One browser run for all new pages |

There is no build step and nothing generated in git. The server puts the parts of a page into one document when it starts and keeps that copy until it restarts, so a merge that is not deployed shows nothing new.

## Add a page

1. Write `hub-web/ui/<page>.html` and `<page>.js`. A page that needs more shared files names them in its first line: `<!--uses cards.js ask.js-->`; they come after `core.js`. Style sheets work the same way.
2. Put its words into `hub-web/i18n/ui-<page>/strings.<lang>.json`, the window title as `doc.<page>`. Add the folder to the list in `tests/test_i18n.py` (not in the public copy) and the files to `hub-web/i18n/converted.json`.
3. Add its states to `PAGES` in `tests/ui_pages.py` (not in the public copy). Every state is then checked at 320, 390 and 1280 px and in four languages: script errors, sideways scroll, small or pale text, empty places in sentences, reach by the Tab key, reduced motion.

`/next/kit` shows the shared parts with made-up data.

## Rules the helpers rely on

- **The server sends codes, numbers and times; the page has the words.** `known('stage.' + code, code)` shows a code the table does not know as it came.
- **What is not known is said.** `usd(null)` and `when(null)` say that nothing was recorded; they never show 0.
- **Write a part again with `draw(box, html)`.** Focus, half-written text, the caret and scroll positions stay, and a word in an input method is not cut. A control is found again by its `id` or its `data-*` attributes, so give each one of them. When the focused control is gone, the focus stays on its part of the page. Clear a field yourself after its text was sent.
- **Read with `poll(fn, seconds)`.** It never runs twice at once and rests while the tab is hidden.
- **`get()` and `post()` answer `{state, data}`.** `state` is `ok`, `signin`, `demo`, `refused`, `unavailable` or `offline`; the words are `read.<state>`.
- Times come from the host's clock and are shown in the time zone of the person who looks.
- The header is `ui_routes.header()`. Its last box, `#stop`, is the place for STOP on every page; nothing else goes there. Use no `#…` link in a page: an installed copy takes them out.

## Data

Reading, the pages included, needs the signed-in owner (on an installed copy also the holder of the local token), writing the signed-in owner on the site's own origin with `X-Avalon: 1`. A public site on a host that holds private data answers `404` to all of `/api/ui/`, like `/api/quest-board`.

| Address | Answer |
|---|---|
| `GET /next/<page>` | The page, `404` when there is none of that name, `403` without the owner's sign-in |
| `GET /api/ui/<name>`, `POST /api/ui/<name>` | JSON. Unknown names: `404` |
| `GET /api/ui/board` | The board, below |
| `GET /api/ui/waiting` | What waits for the owner, below |

### `GET /api/ui/board`

The scheduler's snapshot ([quest board](api/quest-board.md)) made small by `orchestration/board_view.py`: about 180 KB instead of 2 MB on a host with 90 open and 560 finished quests. `503 {"error": "no_snapshot"}` until the scheduler has run once.

| Field | What it is |
|---|---|
| `updated_at`, `age_s` | When the scheduler wrote it, and how old it is by the host's clock |
| `day_start` | Midnight in the owner's time zone (`tz` in the [goal settings](settings/goals.md)). Today begins there |
| `lanes` | `queued`, `running`, `review`, `deploy`, `parked`: every open card. `live`: finished since `day_start`, and work that still waits to be accepted, however old. `dropped`: the latest 30 |
| `counts` | `live_today`, `live_week` (today and the six days before), `live` (ever), `dropped` (ever) |
| `slots`, `drain`, `sky` | As in the snapshot |

A card has the snapshot's fields (empty ones of `run` left out; a finished card without `stages`) and these:

| Field | What it is |
|---|---|
| `project`, `goal`, `milestone` | Where it belongs; `goal` and `milestone` (its position in the goal, from 0) are `null` without one. A card that only a milestone names has them too |
| `last_step` | The last step it reached, `null` when none is recorded (it never started, or it is an old card). `confirm` = it waits for the owner's yes or has it; a card the scheduler closed by itself keeps the step before |
| `lights` | A parked or dropped card keeps how far it came; `null` when it never started |
| `finished_at`, `went_live` | Epoch seconds; `went_live` is the last deploy that worked, `null` when none is recorded |
| `cost_usd`, `cost_partial` | At API prices, a mothership with its children, a card in work so far. `null` = nothing with a price is recorded, never 0. `cost_partial`: some calls or children have no price |
| `held_by` | The card whose unconfirmed new look keeps this one from going live |
| `waiting_for`, `options`, `cancel_children` | Cards that are open or wait to be accepted: what it waits for and what can be chosen ([card actions](quest-actions.md)) |
| `undo_until` | Dropped cards: until when a cancel can be taken back |
| `fleet` | A mothership's children. One that was closed without being done has `state: closed_not_done`, `closed_as` and `reason`; it counts in `closed`, not in `done` |

### `GET /api/ui/waiting`

The one list of what waits for the owner (`orchestration/owner_questions.py`). `GET /api/v1/owner-decisions` reads the same cards. The answer:

| Field | What it is |
|---|---|
| `asked` | The questions, most urgent first |
| `on_hold` | `{count, cards}`: cards the owner paused, put off or chose to park after a second review. A number and a list, never a question. Each has `quest`, `said`, `since`, `options` |
| `covers`, `not_covered` | The kinds in this list, and the questions other pages hold (`goals`, `signins`, `rules`, `handed_over`). A page may say "nothing waits" only about what is covered. Without a readable Backlog no kind is covered, without the scheduler's snapshot `parked` is not |

A question:

| Field | What it is |
|---|---|
| `quest` | `id`, `title`, `priority`, `project`, `goal`, `parent` |
| `kind` | `confirm`, `review` (the second review still says no), `approval`, `child` (a child was cancelled), `parked` (nothing automatic will move it) |
| `code`, `params` | Which question: `confirm.deploy`, `confirm.owner`, `review.<why the owner is asked>` (`followups`, `chain`, `named`; only `review` when that is not on record), `approval.<category>`, `child`, `parked.<cause>` |
| `group` | Same kind, project and reason: such questions can stand in one row |
| `said` | The recorded reason, as it was written. Show it as a quote |
| `since` | When the wait began (an approval: when the card was made), `null` when nobody wrote it down |
| `urgency` | `now`: it repairs an incident or a broken main, or its own merge could not be taken out of main. `today`: a deadline within 24 hours, or it holds up other cards. `whenever`: the rest |
| `answer_by`, `without_answer` | The latest time, and `{code, at}`: `one_more_round` for a second review, `nothing` for all others |
| `blocks` | How many cards cannot go on until it is answered: deploys it holds, cards after it, its mothership, and those behind them. A card that waits for two questions counts for both |
| `links` | What to look at before a `confirm` |
| `options` | In order, below |

Order: `urgency`, then `answer_by`, then `blocks`, then the oldest.

An option:

| Field | What it is |
|---|---|
| `id`, `code`, `params`, `consequence`, `recommended` | As in [card actions](quest-actions.md). Cancelling a card with children is two options |
| `words` | `must`, `may` or `no`: does it take a sentence of the owner's |
| `take_back`, `take_back_s` | `until_used`: until the scheduler takes the answer. `until_time`: also `take_back_s` seconds after. `no`: also every answer to `review` and `confirm.deploy`, where the first answer counts |
| `touches` | `production` (also when undoing a merge removes or restores timers it installed), `money`, `access` |
| `confirm` | `none`: one press sends it. `second_press`: it is final or touches something above, so the first press only selects it |
| `send` | What to send back with the quest's id, `null` for an approval, which is answered on the site's decision card |

`take_back` and `touches` come from one table, `OUTCOMES`, with `FIRST_ANSWER` for the questions whose first answer counts; an outcome that is not in it counts as final.
