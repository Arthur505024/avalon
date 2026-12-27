# Card actions

Status: **experimental**

What you can do with a card on the board of the site: answer it, pause it, move it, cancel it. **A local install has no browser sign-in yet, so these buttons do not work there.** This table shows what you can do instead:

| On the board | On the command line |
|---|---|
| Resume | `avalon resume ID STEP --cause …` ([Resume a parked card](manual-resume.md)) |
| Cancel | `avalon delete quest ID --reason "…"`. It cannot be undone |
| Edit the contract | `avalon apply -f change.json --id ID --why "…"` |
| Move up or down | `avalon set priority ID P0 --why "…"` |
| Pause, confirm, send back | Nothing yet |

The rest of this page is for sites with a sign-in in front, and for developers.

## How it works

The site writes down what you want. The scheduler decides at its next tick whether that is possible, and does it. So the answer can take a minute. A request that is not possible changes nothing and gives a reason.

## The actions

| Action | What it does |
|---|---|
| `start` | Starts a waiting card now, if all [gates](settings/rules.md#the-start-gates) allow it |
| `pause` | Stops a running card, or holds a waiting one. The branch is kept |
| `reorder` | Moves a waiting card before or after another. `P0` stays on top, and a chain moves as a whole |
| `link` | Makes a card wait for another |
| `resume` | Continues a parked or paused card |
| `cancel` | Closes a card that is not merged. A running card is stopped first. Refused while it is being merged or deployed. For a mothership you say whether its children are cancelled too (`children: cancel`) or go on alone (`children: detach`) |
| `undo_cancel` | Takes a cancellation back, within 10 minutes |
| `confirm`, `send_back` | For a card that is done or waits for your confirmation: it is right, or it goes back into the queue with your words |
| `choose` | Takes one of the options that the card offers |

## Options

A card that waits for you offers what fits to its reason. The first is the default.

| It waits because | Options |
|---|---|
| it wants to be [confirmed before the deploy](confirm-before-deploy.md) | `confirm`: deploy. `reject` or `send_back`: undo the merge and park it |
| it is live and not confirmed | `confirm`, `send_back` |
| it asks for your confirmation in general | `confirm`, `reject`, `send_back` |
| you paused it | `resume`, `cancel` |
| a child of a mothership was cancelled | `detach_cancelled`: go on without the child. `add_replacement`: open a copy of the child, with your notes. `cancel` |
| it is parked for failed tests, running out of time or a missing reviewer | `resume` from `scope` |
| it is parked for a crash, a conflict or another reason | `resume` from `build` |
| it is parked after a second rejection, or for leaving its scope | `retry_other_builder`. There is no simple resume: the same work would be rejected again |

Parked cards also offer, where it makes sense, `retry_other_builder` (another vendor starts again at round 1), `remove_dependency` (do not wait for that card), `edit_contract` and `cancel`.

An option never makes the scope larger. After a resume from the board, the scope check, the tests and the review run again with the card's first contract.

A second rejection can lead to a question with other answers: [Review](review.md#when-you-are-asked).

## For developers

`POST /api/quest-request` takes `action` and `quest`, and depending on the action `target`, `where` (`before` or `after`), `words` (up to 500 characters), `option` or `children`. It needs a signed-in session, the site's own origin and the header `X-Avalon: 1`. It answers `202`
with an id. `GET /api/quest-request/<id>` returns the scheduler's answer.

`GET /api/quest/<id>` and the cards in `/api/quest-board` carry `waiting_for` and `options`. Each option has `id`, `code`, `params`, `consequence`, `est_cost_usd`, `est_minutes` and `default`. An estimate of `null` means unknown, 0 means that no model is called. Codes are translated by the page. The code is in
`orchestration/quest_requests.py` and `orchestration/quest_options.py`. Every action is recorded in `<state>/scheduler-actions.jsonl` with `actor` and `why`.
