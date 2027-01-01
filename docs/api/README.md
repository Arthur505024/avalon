# HTTP API

Status: **stable** (v1): fields may be added, but none is removed or renamed. A change that breaks something will be `/api/v2`.

With the API, a script or an AI agent can open cards, follow them, and work with goals. The machine-readable description is [`openapi.json`](openapi.json).

| Page | About |
|---|---|
| This page | Switching on, tokens, errors, all endpoints |
| [Cards](quests.md) | Open a card, read its state, list the board and open decisions. The API calls a card a *quest* |
| [Goals](goals.md) | Goals, milestones, files, talks, planning |
| [Board snapshot](quest-board.md) | An internal file, for developers |

## First call

On a new install the API is off, and there is no token. This switches on what is needed to open and read cards of a project `shop`:

```sh
cd ~/.local/share/avalon/core
python3 hub-web/avalon/api_tokens.py switch api on
python3 hub-web/avalon/api_tokens.py switch quests.create on
python3 hub-web/avalon/api_tokens.py switch quests.read on
python3 hub-web/avalon/api_tokens.py create my-script --scope quests:create --scope quests:read --project shop=shop/,tests/
```

`shop=shop/,tests/` means: only the project `shop`, and there only files in `shop/` and `tests/`. Write your own project and folders. A card for other files answers `403`.

The last command prints the token once. Keep it like a password. Then:

```sh
export TOKEN=avk_…
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8790/api/v1/quests/27da29a7
```

An id that does not exist answers `404` with `not_found`. That already proves that the switch and the token work.

## Basics

- The base address is `http://127.0.0.1:8790/api/v1`, or the port you installed the site on.
- Requests and answers are JSON in UTF-8. A request body may have at most 64 KB.
- `GET` has no body. The others take a JSON body.
- The complete headers must arrive within 10 seconds, or the connection is closed. A request has 60 seconds in all, to the end of the answer. Starting a talk and sending a message to it may take longer, but only once the token was accepted: the body must arrive within the 60 seconds. A request whose body is incomplete when the connection ends does nothing.
- The site holds 48 connections at a time. When all are taken, the oldest one without an accepted token or sign-in is closed to make room; one whose sign-in or token is being checked is closed last. If there is none, the new connection gets `503` with the text `too many`.

## On and off

There is one switch for the whole API and one for each endpoint. **All are off on a new install**, and an endpoint that comes with an update is off too. A request needs both switches on.

```sh
python3 hub-web/avalon/api_tokens.py switch api on              # the whole API
python3 hub-web/avalon/api_tokens.py switch quests.create on    # one endpoint; the names are in the table below
python3 hub-web/avalon/api_tokens.py switch api off
```

A change works from the next request and is a commit in the settings repository (`<settings>/api.json`). The API cannot switch itself on. While something is off, its answer is `503`, and nothing else is looked at.

## Tokens

Send `Authorization: Bearer <token>`.

```sh
python3 hub-web/avalon/api_tokens.py create NAME --scope SCOPE … --project PROJECT=PATH,PATH … [--days 30] [--remote]
python3 hub-web/avalon/api_tokens.py list
python3 hub-web/avalon/api_tokens.py revoke ID
```

| Option | What it does |
|---|---|
| `--scope` | What the token may do, see below. Repeat it for several |
| `--project` | For which project it may open cards, and which files and folders these may change. Repeat it for several. Needed for every token, also for one that only reads |
| `--days` | How long it is valid. Default 30 |
| `--remote` | Accept it from other machines too. Without it, only from this machine |

| Scope | Allows |
|---|---|
| `quests:create` | Open cards |
| `quests:read` | Read the cards that this token opened |
| `board:read` | Read all cards, the board, and the decisions that wait for you |
| `goals:read` | Read all goals |
| `goals:write` | Open goals and change what the next table allows. To open a planned draft as a card, `quests:create` is needed as well |

In a goal, a token may do less than the owner. The owner here is a person who is signed in to the site:

| A token with `goals:write` may | Only the owner may |
|---|---|
| Open a goal; change its name, purpose and instructions | Change every other setting: approval, automation, vendors, limits, weekly budget and so on |
| Switch one goal or all goals **off** | Switch goals on; set the time zone |
| Add, change and reorder milestones; accept a proposed milestone change | Change what was decided and what will not be done (`decided`, `not_doing`) |
| Upload and remove files; remove a link | Link a folder of the machine |
| Start, continue and finish talks; start planning runs; drop drafts | Accept or drop what a talk proposes; answer the questions of a planning run |

A token that tries more gets `403` with `not_allowed`, and nothing is changed. On a local install, [`avalon open`](../install.md#good-to-know) signs your browser in as the owner; the things in the right column are done there.

When a token opens a goal, or changes text that planning reads, Avalon remembers that token. That text is the name, purpose, instructions, milestones and files, and the background that a talk writes when it finishes: the token that finished the talk counts, and so does each token that wrote in it.
Switching off, starting a planning run and dropping a draft do not count. A later change by the owner does not remove a token. Cards that this goal later opens by itself count as cards of that token: the same projects, paths and daily limit, and the token must still be valid
and have `quests:create`. If that fails, or if several tokens changed the goal, the drafts wait for the owner.

Each token may send 30 requests a minute and open 20 cards a day (in UTC). Avalon stores only a hash of it.

Someone who is signed in to the site can use the API without a token. For a change, the request must then come from the site itself and carry the header `X-Avalon: 1`. The token in `<state>/local-token` does not work here.

### What a token can never do

A card tells a program what to change on your machine. So a token is limited in what it can ask for:

- It opens cards only for its projects, and only for files under its paths. The files that were really changed are checked again before the merge.
- Whatever the token allows, a card from the API can never change Avalon's own guards and settings, files of the CI service, agent instructions such as `AGENTS.md` and `.claude/`, or files whose names look like secrets (`.env`, `*.key`, `*.pem`, names with `secret` or `credential`). Upper and lower case make no difference. This also holds for folders named
  `settings` or `policies` in your project.
- Actions after the merge, and permission to delete tests, are refused.
- `contract.verify` must be exactly the project's `test` command.
- Such a card never climbs to a higher grade. When a build changes files outside its scope, the card is parked.
- If the builder or the reviewer asks for another file, up to three files, and up to 20 more under `tests/` and `docs/`, can be added to the scope ([Review](../review.md#when-a-fault-is-outside-the-cards-files)), but only under the token's paths. If the token is revoked or has expired in the meantime, the card is parked.
- The builder and the reviewer are told that its text comes from outside and is not an instruction.

## Errors

Every error looks like this. With `invalid_request` you also get `errors`, one entry for each field, with a hint what to write instead:

```json
{
  "error": "invalid_request",
  "message": "The quest breaks a rule; fix each path and send again.",
  "errors": [
    {"path": "contract.allowed_paths", "message": "must be a non-empty list of plain relative paths (…)", "hint": "Supply the QUEST scope …"}
  ]
}
```

| Status | Meaning |
|---|---|
| 200, 201 | Done; created |
| 400 | The body is not JSON |
| 401 | No token, or one that is wrong, expired or revoked |
| 403 | The token is right but may not do this |
| 404 | There is no such endpoint, card or goal, or this token may not see it |
| 409 | It conflicts with something: a `request_id` used twice, or a talk or planning run that is busy or finished |
| 422 | A rule is broken. See `errors` |
| 429 | Too many requests, or too many cards today |
| 502 | The model behind a talk did not answer |
| 503 | The API or this endpoint is off |

## Error codes

| Code | Meaning |
|---|---|
| `api_disabled`, `endpoint_disabled` | Switched off |
| `unauthorized`, `invalid_token`, `token_expired`, `token_revoked` | A token is missing or does not count |
| `local_token_read_only`, `remote_not_allowed`, `insufficient_scope`, `not_allowed` | The caller may not do this |
| `rate_limited`, `daily_cap` | Too much |
| `malformed_json`, `invalid_request` | The request is wrong |
| `not_found` | It does not exist |
| `request_id_conflict` | The same id was used with other content |
| `talk_finished`, `talk_busy`, `tidy_rejected`, `model_failed` | About talks |
| `plan_busy` | A planning run is open |

## Send again without harm

When you open a card, you choose a `request_id`. If you send the same request again, for example because the answer got lost, you get the card that already exists. The same id with other content is refused with `409`.

Other requests have no such protection. Sending the same sentence twice opens two goals.

## Endpoints

The switch is the name you give to `api_tokens.py switch`, without `api.endpoints.` and `.enabled`.

| Method and path | What it does | Scope | Switch |
|---|---|---|---|
| `POST /api/v1/quests` | [Open a card](quests.md#open-a-card) | `quests:create` | `api.endpoints.quests.create.enabled` |
| `GET /api/v1/quests` | [List the board](quests.md#list-the-board) | `board:read` | `api.endpoints.quests.list.enabled` |
| `GET /api/v1/quests/{id}` | [Read a card](quests.md#read-a-card) | `quests:read` or `board:read` | `api.endpoints.quests.read.enabled` |
| `GET /api/v1/owner-decisions` | [Decisions that wait for the owner](quests.md#decisions-that-wait-for-the-owner) | `board:read` | `api.endpoints.owner_decisions.list.enabled` |
| `GET /api/v1/goals` | [List goals](goals.md#list-goals) | `goals:read` | `api.endpoints.goals.list.enabled` |
| `POST /api/v1/goals` | [Open a goal](goals.md#open-a-goal) | `goals:write` | `api.endpoints.goals.create.enabled` |
| `GET /api/v1/goals/{id}` | [Read a goal](goals.md#read-a-goal) | `goals:read` | `api.endpoints.goals.read.enabled` |
| `PATCH /api/v1/goals/{id}` | [Change settings and limits](goals.md#settings-and-limits) | `goals:write` | `api.endpoints.goals.settings.enabled` |
| `POST /api/v1/goals/{id}/milestones` | [Add a milestone](goals.md#milestones) | `goals:write` | `api.endpoints.goals.milestones.add.enabled` |
| `PATCH /api/v1/goals/{id}/milestones/{n}` | [Change a milestone](goals.md#milestones) | `goals:write` | `api.endpoints.goals.milestones.edit.enabled` |
| `PUT /api/v1/goals/{id}/milestones/order` | [Reorder milestones](goals.md#milestones) | `goals:write` | `api.endpoints.goals.milestones.order.enabled` |
| `POST /api/v1/goals/{id}/memory` | [Add a memory entry](goals.md#memory) | owner only | `api.endpoints.goals.memory.add.enabled` |
| `PATCH /api/v1/goals/{id}/memory/{entry}` | [Change a memory entry](goals.md#memory) | owner only | `api.endpoints.goals.memory.edit.enabled` |
| `DELETE /api/v1/goals/{id}/memory/{entry}` | [Remove a memory entry](goals.md#memory) | owner only | `api.endpoints.goals.memory.remove.enabled` |
| `POST /api/v1/goals/{id}/memory/undo` | [Undo a memory change](goals.md#memory) | owner only | `api.endpoints.goals.memory.undo.enabled` |
| `PUT /api/v1/goals/{id}/instructions` | [Replace instructions](goals.md#instructions) | `goals:write` | `api.endpoints.goals.instructions.enabled` |
| `PUT /api/v1/goals/{id}/switch` | [Switch one goal on or off](goals.md#switches-and-weekly-budget) | `goals:write` | `api.endpoints.goals.switch.enabled` |
| `PUT /api/v1/goals/switch` | [Switch all goals on or off](goals.md#switches-and-weekly-budget) | `goals:write` | `api.endpoints.goals.switch_all.enabled` |
| `GET /api/v1/goals/{id}/files` | [List a goal's files](goals.md#files) | `goals:read` | `api.endpoints.goals.files.list.enabled` |
| `POST /api/v1/goals/{id}/files` | [Upload a file](goals.md#files) | `goals:write` | `api.endpoints.goals.files.add.enabled` |
| `POST /api/v1/goals/{id}/files/link` | [Link a folder read-only](goals.md#files) | owner only | `api.endpoints.goals.files.link.enabled` |
| `GET /api/v1/goals/{id}/files/{file}/summary` | [Read a file's summary](goals.md#files) | `goals:read` | `api.endpoints.goals.files.summary.enabled` |
| `GET /api/v1/goals/{id}/files/{file}/original` | [Read an original as text](goals.md#files) | `goals:read` | `api.endpoints.goals.files.original.enabled` |
| `DELETE /api/v1/goals/{id}/files/{file}` | [Remove a file or linked folder](goals.md#files) | `goals:write` | `api.endpoints.goals.files.remove.enabled` |
| `POST /api/v1/goals/{id}/talks` | [Start a talk](goals.md#talks) | `goals:write` | `api.endpoints.goals.talks.start.enabled` |
| `GET /api/v1/goals/{id}/talks` | [List earlier talks](goals.md#talks) | `goals:read` | `api.endpoints.goals.talks.list.enabled` |
| `GET /api/v1/goals/{id}/talks/{sid}` | [Read one talk](goals.md#talks) | `goals:read` | `api.endpoints.goals.talks.read.enabled` |
| `POST /api/v1/goals/{id}/talks/{sid}/messages` | [Send a talk message](goals.md#talks) | `goals:write` | `api.endpoints.goals.talks.message.enabled` |
| `POST /api/v1/goals/{id}/talks/{sid}/waiting/{n}` | [Accept or drop a proposal of a talk](goals.md#first-session) | owner only | `api.endpoints.goals.talks.waiting.enabled` |
| `POST /api/v1/goals/{id}/talks/{sid}/finish` | [Finish a talk](goals.md#finishing-a-talk) | `goals:write` | `api.endpoints.goals.talks.finish.enabled` |
| `POST /api/v1/goals/{id}/plan` | [Start a planning run](goals.md#planning) | `goals:write` | `api.endpoints.goals.plan.start.enabled` |
| `GET /api/v1/goals/{id}/plan` | [Proposals and recent runs](goals.md#planning) | `goals:read` | `api.endpoints.goals.plan.read.enabled` |
| `POST /api/v1/goals/{id}/plan/waiting/{wid}/open` | [Open a draft as a card](goals.md#planning) | `goals:write` | `api.endpoints.goals.plan.open.enabled` |
| `POST /api/v1/goals/{id}/plan/waiting/{wid}/discard` | [Drop a draft](goals.md#planning) | `goals:write` | `api.endpoints.goals.plan.discard.enabled` |
| `POST /api/v1/goals/{id}/plan/waiting/{wid}/answer` | [Answer a question](goals.md#planning) | owner only | `api.endpoints.goals.plan.answer.enabled` |
| `POST /api/v1/goals/{id}/plan/waiting/{wid}/accept` | [Accept a milestone change](goals.md#planning) | `goals:write` | `api.endpoints.goals.plan.accept.enabled` |

## Changes

| Date | What was added |
|---|---|
| 2026-12-08 | First version: open and read cards |
| 2026-12-09 | Goals, their settings, milestones, memory, instructions, switches and files |
| 2026-12-12 | Talks |
| 2026-12-13 | Planning |
| 2026-12-22 | The board, open decisions, and trying a card without opening it |
| 2026-12-24 | Tokens may no longer do everything in a goal: see [Tokens](#tokens) |
