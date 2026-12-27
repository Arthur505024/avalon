# API: goals

Status: **stable**

Open goals, change them, talk about them, and let Avalon plan their next cards. What a goal is, and all its settings and limits: [Goals](../settings/goals.md). Switches, tokens and errors: [HTTP API](README.md).

> Without the setting `project` the cards of a goal work on Avalon's own code. Set it before the first planning run ([Goals](../settings/goals.md)).

A token needs `goals:read` to read and `goals:write` to change. It sees all goals of the install. **Some changes are only for the owner**, a person who is signed in to the site; they are marked below, and a token gets `403` with `not_allowed`
([what a token may do](README.md#tokens)). A local install has no such sign-in yet. To create a token:

```sh
python3 hub-web/avalon/api_tokens.py create goals-script --scope goals:read --scope goals:write --project core=docs/
```

Every change is one commit in the settings repository, with the token's id. A change that breaks a rule answers `422`, names the field and changes nothing. A goal that does not exist answers `404`. Unknown fields are refused. Text that looks like a secret is refused.

## List goals

`GET /api/v1/goals` · scope `goals:read` · switch `api.endpoints.goals.list.enabled`

```json
{"goals": [{"id": "run-a-marathon", "name": "Run a marathon", "purpose": "Run a marathon", "on": true,
            "progress": {"done": 1, "total": 3}, "waiting": 0, "links": {"self": "/api/v1/goals/run-a-marathon"}}],
 "switch": {"on": true, "tz": "Asia/Taipei", "log": []}}
```

`progress` counts milestones. `waiting` counts cards that are parked, paused or wait for a confirmation. `switch` is the switch for all goals.

## Open a goal

`POST /api/v1/goals` · scope `goals:write` · switch `api.endpoints.goals.create.enabled`

```json
{"sentence": "Run a marathon"}
```

`201` with the goal. Its id is made from the sentence. All settings start with their defaults. Sending the sentence again opens a second goal.

## Read a goal

`GET /api/v1/goals/{id}` · scope `goals:read` · switch `api.endpoints.goals.read.enabled`

The same as in the list, and also `milestones` with their cards, `unassigned` (cards without a milestone), and `switch`: whether the goal is on, why it is off, and the last changes.

## Settings and limits

`PATCH /api/v1/goals/{id}` · scope `goals:write` · switch `api.endpoints.goals.settings.enabled`

Send only what changes: `name`, `purpose`, `on`, `approval`, `automation`, `data_boundary`, `vendors`, `drive_copy`, `project`, `relations`, `limits`, `weekly_budget`. `automation` and `limits` may be partial. **A token may only send `name`, `purpose` and `"on": false`.** [Every setting](../settings/goals.md#goaljson) with its default and range. `200` with the goal and all settings.

```json
{"name": "Marathon in autumn", "purpose": "Run a marathon in under four hours"}
```

## Milestones

`POST /api/v1/goals/{id}/milestones` · scope `goals:write` · switch `api.endpoints.goals.milestones.add.enabled`

```json
{"name": "Run 10 km without a break", "short": "10 km", "state": "now", "needs": [0]}
```

Adds a milestone at the end. The fields: [milestones.json](../settings/goals.md#milestonesjson). `201` with its `index` and all `milestones`.

`PATCH /api/v1/goals/{id}/milestones/{n}` · scope `goals:write` · switch `api.endpoints.goals.milestones.edit.enabled`

Changes the milestone at position `n`, counted from 0. `200` with all `milestones`.

`PUT /api/v1/goals/{id}/milestones/order` · scope `goals:write` · switch `api.endpoints.goals.milestones.order.enabled`

`{"order": [2, 0, 1]}` lists every present position once, in the new order.

## Memory

**Only the owner can change these.** What was decided, and what will not be done. An entry is called `decided-0` or `not_doing-2`: its kind and its position. Every answer contains both lists, `decided` and `not_doing`.

`POST /api/v1/goals/{id}/memory` · scope `goals:write` · switch `api.endpoints.goals.memory.add.enabled`

```json
{"kind": "decided", "title": "Morning runs", "words": "I only want to run in the morning.", "source": "chat", "date": "2026-12-20"}
```

`words` are kept exactly. `date` is optional. `201` with `entry` and both lists.

`PATCH /api/v1/goals/{id}/memory/{entry}` · scope `goals:write` · switch `api.endpoints.goals.memory.edit.enabled`

`DELETE /api/v1/goals/{id}/memory/{entry}` · scope `goals:write` · switch `api.endpoints.goals.memory.remove.enabled`

Both answer `200` with a token in `undo`, and both lists.

`POST /api/v1/goals/{id}/memory/undo` · scope `goals:write` · switch `api.endpoints.goals.memory.undo.enabled`

`{"token": "…"}` takes that change back. A token works once.

## Instructions

`PUT /api/v1/goals/{id}/instructions` · scope `goals:write` · switch `api.endpoints.goals.instructions.enabled`

`{"text": "…"}` replaces the whole text. An empty text clears it. `200` with `instructions` and `tokens`.

## Switches and weekly budget

`PUT /api/v1/goals/{id}/switch` · scope `goals:write` · switch `api.endpoints.goals.switch.enabled`

`{"on": false, "why": "Pausing while I travel"}`. Both fields are needed. A token can only switch off. `200` with `on`, `reason` and `log`. `reason` is `owner`, or `budget` when the weekly budget switched the goal off.

`PUT /api/v1/goals/switch` · scope `goals:write` · switch `api.endpoints.goals.switch_all.enabled`

`{"on": false, "why": "…", "tz": "Europe/Berlin"}` switches all goals. A token can only switch off, and without `tz`. `tz` is optional: your time zone, in which the budget week begins on Monday.

What happens to waiting and running cards: [Switches and weekly budget](../settings/goals.md#switches-and-weekly-budget).

## Files

`GET /api/v1/goals/{id}/files` · scope `goals:read` · switch `api.endpoints.goals.files.list.enabled`

`files`, `links`, and `list`: the text that talks and planning runs see.

`POST /api/v1/goals/{id}/files` · scope `goals:write` · switch `api.endpoints.goals.files.add.enabled`

`{"name": "plan.pdf", "content_base64": "…", "description": "Training plan"}`. A request may have at most 64 KB, so this is for small files. Link a folder for larger ones. `201` with the file.

`POST /api/v1/goals/{id}/files/link` · scope `goals:write` · switch `api.endpoints.goals.files.link.enabled`

**Only the owner.** `{"path": "/data/notes", "include": ["*.md"], "exclude": ["drafts/*"]}`. Also `max_file_bytes` and `max_files`. Avalon only reads the folder. Some places are [refused](../settings/goals.md#filesjson).

`GET /api/v1/goals/{id}/files/{file}/summary` · scope `goals:read` · switch `api.endpoints.goals.files.summary.enabled`

`{id, summary, stale, tokens, loaded}`. No program writes summaries yet, so `summary` is `null`.

`GET /api/v1/goals/{id}/files/{file}/original` · scope `goals:read` · switch `api.endpoints.goals.files.original.enabled`

`{id, name, text}`, at most 1 MB of text. PDF files are converted if `pdftotext` is installed. A linked file must still be in its folder, without symbolic links on the way.

`DELETE /api/v1/goals/{id}/files/{file}` · scope `goals:write` · switch `api.endpoints.goals.files.remove.enabled`

Removes a file. With the id of a link, removes the link and its entries. The folder itself is not touched.

## Talks

A talk is a conversation with a model that already knows the goal. Starting one costs nothing. Each message is a model call, waits for the answer, and uses your quota.

`POST /api/v1/goals/{id}/talks` · scope `goals:write` · switch `api.endpoints.goals.talks.start.enabled`

`{"why": "One line"}`, optional. `201` with the id of the talk and `loaded`: what the model will see. In this order: open questions, background, memory, list of files, progress. If that is more than `limits.per_talk`, the answer is `422` and names the largest part.

`GET /api/v1/goals/{id}/talks` · scope `goals:read` · switch `api.endpoints.goals.talks.list.enabled`

Earlier talks, oldest first, without their text.

`GET /api/v1/goals/{id}/talks/{sid}` · scope `goals:read` · switch `api.endpoints.goals.talks.read.enabled`

One talk with `messages` and `totals` (tokens and estimated cost). Once it is finished, the messages are left out. `?full=1` returns them.

`POST /api/v1/goals/{id}/talks/{sid}/messages` · scope `goals:write` · switch `api.endpoints.goals.talks.message.enabled`

`{"text": "…"}`. `200` with the answer of the model in `reply`. While one message waits for its answer, a second one gets `409` with `talk_busy`.

With a token, the message is recorded and sent as coming from an API caller, not from the owner. The [spend-origin check](../spend-origins.md) refuses such a call unless a reason for it is recorded: then the answer is `502` with `model_failed`.

### What a talk remembers

The model can propose to keep something as `decided` or `not_doing`. It is kept only if the words stand exactly so in a message of the signed-in owner. Everything else comes back in `dropped` with a reason. Each kept entry has an `undo` token.

### First session

The first talk about a new goal is different. The model asks one or two questions at a time, only about what it cannot know from the goal. It can propose milestones, instructions and a folder to link. They wait in `waiting` until you decide:

`POST /api/v1/goals/{id}/talks/{sid}/waiting/{n}` · scope `goals:write` · switch `api.endpoints.goals.talks.waiting.enabled`

**Only the owner.** `{"action": "accept"}` or `{"action": "dismiss"}`. `n` is the position in `waiting`, from 0. Each proposal is decided once.

### Finishing a talk

`POST /api/v1/goals/{id}/talks/{sid}/finish` · scope `goals:write` · switch `api.endpoints.goals.talks.finish.enabled`

`{"why": "One line"}`, optional. One more model call sums up the talk and writes a new background for the goal. The full text is kept in an archive that no model reads.

**Your decisions cannot be changed by this.** If one of them would be changed, moved or lost, if a new one is not in the owner's exact words, if a token finishes the talk and a new decision appears, or if the result is too long, nothing is written, the talk stays open, and the answer is `409` with `tidy_rejected` and the reasons.

A talk without a message for 30 minutes (`limits.talk_idle_minutes`) finishes in the same way by itself. **This is a model call that you did not start.** It only happens when the site runs on [port 8790](../install.md#another-port).

## Planning

`POST /api/v1/goals/{id}/plan` · scope `goals:write` · switch `api.endpoints.goals.plan.start.enabled`

Starts a [planning run](../settings/goals.md#planjson). No body is needed. `201` with `run`, the id of its card. `409` with `plan_busy` while another one is open. `422` while the goal is off.

`GET /api/v1/goals/{id}/plan` · scope `goals:read` · switch `api.endpoints.goals.plan.read.enabled`

`waiting`, the proposals that nobody has decided, and `runs`, the last 20 runs, newest first.

The four ways to decide a proposal. `wid` is its id. Each takes an optional `why` and answers with the remaining `waiting`:

`POST /api/v1/goals/{id}/plan/waiting/{wid}/open` · scope `goals:write` · switch `api.endpoints.goals.plan.open.enabled`

Opens a draft as a card. A token also needs `quests:create`, the files must be under its paths, and the card counts toward its 20 a day. Drafts that this one waits for must be opened first.

`POST /api/v1/goals/{id}/plan/waiting/{wid}/discard` · scope `goals:write` · switch `api.endpoints.goals.plan.discard.enabled`

Drops a draft. The same title is not proposed again for 30 days.

`POST /api/v1/goals/{id}/plan/waiting/{wid}/answer` · scope `goals:write` · switch `api.endpoints.goals.plan.answer.enabled`

**Only the owner.** `{"answer": "The owner's words", "source": "where they were said"}`. Both are needed. The answer becomes an entry in `decided`.

`POST /api/v1/goals/{id}/plan/waiting/{wid}/accept` · scope `goals:write` · switch `api.endpoints.goals.plan.accept.enabled`

Makes a proposed change of the milestones.
