# Goals

`~/.config/avalon/private/goals/<id>/` · status: **experimental**

A goal is something you want over weeks, written as one sentence. Avalon can plan the next cards for it, open them after your approval, and watch a weekly budget.

> **Name the project first.** A goal without the setting [`project`](#goaljson) works on Avalon's own code. Set it before the first planning run; the cards of the goal then change that project.

There is no goal command. You work with goals through the [HTTP API](../api/goals.md) or on the site. On a local install, [`avalon open`](../install.md#good-to-know) signs your browser in. The page uses the API too, so [its switches](../api/README.md#on-and-off) must be on. Settings such as `approval` or the
weekly budget can be changed there, or in the files [by hand](README.md#change-a-file-by-hand), but not with an [API token](../api/README.md#tokens). This page describes the files, every setting and the limits.

## Files of a goal

Each goal is a folder in the settings repository.

| File | What is in it | Schema |
|---|---|---|
| `goal.json` | The settings of the goal | [`goal.jsonschema`](../../orchestration/schemas/goal.jsonschema) |
| `milestones.json` | The steps toward it | [`goal-milestones.jsonschema`](../../orchestration/schemas/goal-milestones.jsonschema) |
| `memory.json` | What a model should know: background, your decisions, notes | [`goal-memory.jsonschema`](../../orchestration/schemas/goal-memory.jsonschema) |
| `instructions.md` | How you want work on this goal to be done | |
| `files.json` | A list of files, with short descriptions | [`goal-files.jsonschema`](../../orchestration/schemas/goal-files.jsonschema) |
| `plan.json` | What a planning run proposed and what you have not decided yet | [`goal-plan.jsonschema`](../../orchestration/schemas/goal-plan.jsonschema) |
| `talks/`, `archive/` | Records of conversations | [`goal-talk.jsonschema`](../../orchestration/schemas/goal-talk.jsonschema) |

A new goal needs one sentence. Its id is made from the sentence, for example `run-a-marathon`. Everything else starts with the defaults on this page.

Every change is checked first and then saved as one commit. A change that breaks a rule is refused, names the field, and changes nothing. Do not put large files into the folder. List where they are.

## goal.json

| Field | Type and default | What it means |
|---|---|---|
| `id` | text | Name of the folder |
| `name` | text | Short name: the first 80 characters of the sentence |
| `purpose` | text | The sentence |
| `on` | true or false. Default `true` | `false`: no card of this goal starts. See [Switches](#switches-and-weekly-budget) |
| `approval` | `guarded`, `manual`, `model`, `auto`. Default `guarded` | Who opens the cards that a planning run proposes. See [Who approves](#who-approves) |
| `automation.batch` | true or false. Default `true` | Plan again when all cards of the last plan are finished |
| `automation.sched` | true or false. Default `false` | Plan again at a fixed interval |
| `automation.every` | `day`, `week`, `month` (30 days). Default `week` | The interval, counted from the last planning run |
| `limits` | object | How much text a model gets. See [Limits](#limits) |
| `limits.background`, `limits.instructions`, `limits.file_list`, `limits.summary`, `limits.per_talk`, `limits.files_per_quest`, `limits.talk_idle_minutes` | whole numbers | See [Limits](#limits) |
| `weekly_budget` | 2 to 60. Default 2 | The most this goal may spend in a week, in US dollars, estimated from API prices |
| `data_boundary` | list of texts. Default `This host.`, `Every vendor you use.` | A note for people about where the data of this goal may go. **No program enforces it** |
| `vendors` | list of vendor ids, or `null`. Default: every vendor | Only these vendors may build, review, plan or talk for this goal. This one is enforced |
| `project` | text, or `null`. Default: not set, which means Avalon's own code | The [project](projects.md) this goal works on. Its planning runs read that repository, and every card it opens changes it. It must be a name in `projects.json`. Only the owner may set it |
| `drive_copy` | true or false. Default `false` | Allows the goal's name, purpose and file list in the upload of the optional Drive plugin |
| `relations` | list. Default: empty | Links to other goals |
| `relations[].goal` | text | The other goal's id |
| `relations[].kind` | `part_of`, `depends_on`, `related` | How they belong together |
| `conversation` | `ready`, `talked`, `busy` | Whether a first talk has taken place. Written by Avalon |
| `created_by` | text | Who opened the goal |

## Switches and weekly budget

You can switch one goal off, or all goals together. The switch for all goals is in `goals/_all.json`, with your time zone (`tz`, default `Asia/Taipei`).

- While a goal is off, its cards do not start. A build or review of a running card is **stopped**, its work copy is kept, and the card waits. The stopped step starts again when the goal is on. Tests, merges and deploys finish.
- Cards that belong to no goal are not affected.

Once a minute Avalon adds up what the cards of each goal used since Monday 00:00 in that time zone. When the sum reaches `weekly_budget`, **the goal is switched off and stays off**, also in the next week. One line in
`<state>/goal-notices.jsonl` says which card used how much. You switch the goal on again, on the site or through the API, and that works

- after you raised `weekly_budget` above the sum (60 is the highest), or
- once the next week has begun: Monday 00:00 in your time zone.

Before that, switching on is refused, whoever switched the goal off: the goal stays off and nothing starts. The answer names the sum, the budget and both ways out. When the sum cannot be read, for example because the
Backlog is broken, switching on works. A switch changed by hand in `goal.json` is not checked: while the budget is used up, the next count switches the goal off again.

When the files of one goal are broken or its `goal.json` is missing, the budgets of the other goals are still checked. The log of the scheduler names the broken goal: `budget check of goal <id> failed, its budget is NOT enforced`.

The sum is an estimate from public API prices, not what your subscription costs. Calls without a known price do not count.

## Limits

Sizes are in tokens, estimated as one token for each Chinese, Japanese or Korean character and one for every 4 bytes of other text.

| Setting | Default | Range | Step | What it limits |
|---|---|---|---|---|
| `background` | 3000 | 1000 to 20000 | 500 | `background` in `memory.json`. In a planning run also: all notes and decisions together, and each list of cards |
| `instructions` | 800 | 300 to 3000 | 100 | `instructions.md` |
| `file_list` | 2000 | 500 to 10000 | 500 | The list of files |
| `summary` | 400 | 100 to 2000 | 100 | Each summary. In a planning run also: each decision, and each milestone with its cards |
| `per_talk` | 6000 | 1000 to 40000 | 1000 | Everything that is loaded for one message in a talk |
| `files_per_quest` | 3 | 0 to 10 | 1 | **Has no effect yet.** Meant for files handed to one card |
| `talk_idle_minutes` | 30 | 5 to 1440 | 5 | A talk without a message for this long finishes by itself |
| `weekly_budget` | 2 | 2 to 60 | any | Dollars a week. It cannot be removed |

A value outside its range is refused. So is a limit below what the goal already holds: shorten the text first. A goal whose text is over a limit anyway, for example after a change by hand, can still be switched off.

## milestones.json

| Field | Type | What it means |
|---|---|---|
| `milestones` | list. Default: empty | The steps toward the goal, in order |
| `milestones[].name` | text | One line |
| `milestones[].short` | text | Short name |
| `milestones[].state` | `done`, `now`, `next`, `later` | Where it stands |
| `milestones[].needs` | list | What must be done first, see below |
| `milestones[].quests` | list of card ids, optional | Cards that work on this step. They [belong to the goal](#cards-of-a-goal) without a field of their own |

### What a milestone needs

- A number is a milestone of the same goal, counted from 0. `[0, 2]` waits for the first and the third.
- A text `other-goal · 3` is the third milestone of another goal, counted from 1. The separator is a space, a middle dot (U+00B7) and a space.

A need that points to nothing is refused, and so are needs that form a circle, also across goals. When you change the order of the milestones, the numbers are corrected for you.

## memory.json

| Field | Type | What it means |
|---|---|---|
| `background` | text. Default: empty | What a model must know first |
| `summaries` | list. Default: empty | Short notes, one for each topic |
| `summaries[].topic` | text | What the note is about |
| `summaries[].text` | text | The note |
| `summaries[].updated` | text, optional | Date of the last change |
| `decided` | list, optional | What you decided |
| `not_doing` | list, optional | What you decided not to do |
| `decided[].title` | text | Short name |
| `decided[].words` | text | Your words, kept exactly |
| `decided[].date` | text | When. Today if you leave it out |
| `decided[].source` | text | Where you said it |
| `files` | list. Default: empty | Where large originals are |
| `files[].path` | text | Path or address |
| `files[].summary` | text, optional | One line about it |

The entries of `not_doing` have the same fields as those of `decided`. Changing or removing an entry gives you a token that undoes the change once.

## files.json

Three levels: the list, a summary of each file, and the original. A talk or a planning run gets only the list.

| Field | Type | What it means |
|---|---|---|
| `files` | list | One entry for each file |
| `files[].id` | text | Short id |
| `files[].name` | text | File name, or the path inside a linked folder |
| `files[].sha256` | text | Hash of the content |
| `files[].size` | whole number | Bytes |
| `files[].source` | text | `upload`, or where the file is in a linked folder |
| `files[].description` | text | One line |
| `files[].summary` | text or `null` | A summary by a model. **Nothing writes it by itself yet**, so it stays `null` |
| `files[].summary_hash` | text or `null` | The hash of the version that was summarized |
| `files[].added` | text | When it was added |
| `files[].mtime`, `files[].available` | whole number; true or false | Linked files only: last change, and whether the folder can be read |
| `links` | list | Linked folders. Avalon only reads them |
| `links[].id` | text | Id of the link |
| `links[].path` | text | Full path |
| `links[].include`, `links[].exclude` | lists of patterns | What to list (default `*`), and what to leave out |
| `links[].max_file_bytes`, `links[].max_files` | whole numbers. Default 20 MB and 500 | Larger files and further files are left out |
| `links[].available` | true or false | `false` when the folder is missing. Its entries stay in the list |

Uploaded files are stored in `~/.local/share/avalon/goal-files`, never in git.

Only the owner can link a folder. It is refused when it is, contains, or lies in a protected place: anything in your home folder whose name begins with a dot, the settings repository, the state folder, another user's home,
`/etc`, `/root`, `/proc` or `/sys`, or when its path contains `vault` or `credential`. Capitals make no difference.

## plan.json

A planning run is a card of the kind [`goal-plan`](../quest-kinds.md#the-goal-plan-pipeline). A model reads the goal and proposes three things:

| Proposal | What it is |
|---|---|
| Question | Something only you can answer, with two to four choices. You can always answer in your own words |
| Draft | A card with its contract, and optionally a milestone, cards it waits for and an estimated price |
| Milestone change | Add one, change the order, or mark one |

The model gets the cards of the goal with their ids, so that a draft can name the cards it waits for, and the list of files and folders a draft may not touch.
When a list of cards is over its limit, the oldest cards are left out, and the list says how many. When notes and decisions are longer than `limits.background`, the oldest decisions are left out first, then the oldest notes. What you ruled out and your newest decision stay; if they are too long together, the longest are shortened. Only when there are too many for even a short line each, the oldest of what you ruled out are left out. One line tells the model how many entries are missing.

A program checks each proposal. What waits for your decision already (a question, a draft, a new milestone), or a milestone the goal has, is dropped. A draft is dropped too, with the reason in the record of the run, when

- its contract is incomplete, or it touches files that may [never be changed through the API](../api/README.md#what-a-token-can-never-do),
- a card with the same title is open, or you turned down the same title in the last 30 days,
- it waits for a draft that was dropped, or drafts wait for each other in a circle,
- it is the ninth or later draft of the run, or its estimated price does not fit into what is left of the weekly budget.

What remains waits in this file until it is decided.

### Who approves

| `approval` | What happens with drafts and milestone changes |
|---|---|
| `guarded`, `manual` | They wait for you |
| `model` | A model from another vendor decides. What it does not approve waits for you |
| `auto` | All of them are opened |

Questions always wait for you.

If an [API token](../api/README.md#tokens) opened the goal or changed its name, purpose or instructions, drafts are opened by themselves only within the limits of that token.

### Automatic planning

At every tick, a new planning run starts by itself in two cases:

| Trigger | When |
|---|---|
| `batch_done`, if `automation.batch` is on | All cards that earlier plans opened are finished |
| `schedule`, if `automation.sched` is on | `every` has passed since the last planning run |

Neither happens while the goal, or all goals, are off, or while a card of an earlier plan is not finished. The first planning run is started by you, or by the schedule. A planning run is a model call and counts toward the
weekly budget. **`automation.batch` is on by default**, so a goal goes on planning after its first batch until you switch that off or the goal's budget is used up.

### Fields

| Field | Type | What it means |
|---|---|---|
| `waiting[].id`, `waiting[].type`, `waiting[].state` | text | Id of the proposal; `question`, `draft` or `milestone`; always `waiting` |
| `waiting[].run`, `waiting[].added`, `waiting[].item` | text; text; object | The run that proposed it, when, and the proposal |
| `runs[].id`, `runs[].at`, `runs[].trigger` | text | Id and time of the run; `manual`, `batch_done` or `schedule` |
| `runs[].inputs`, `runs[].cost`, `runs[].proposed` | object; number; list | Tokens of each part it read, dollars, and one line for each proposal that was kept |
| `runs[].dropped[].type`, `runs[].dropped[].index`, `runs[].dropped[].reason` | text; whole number; text | What was dropped, and why |

The last 200 runs are kept.

## instructions.md

Plain text about how you want this work done, for example "Write for beginners". Planning runs and talks read it, and every build prompt of the goal's cards contains it, up to `limits.instructions` tokens. It is sent only to vendors
the goal allows. The cost ledger of a card records which version of the text its build used.

## Cards of a goal

A card can say which goal it belongs to, with `goal` and `milestone` (the position, counted from 0). Both are optional. See [every field of a card](../cli.md#every-field-of-a-card). A card without `goal` belongs to the goal whose milestone lists it in `quests`.

Cards that grow out of a card of the goal stay in the goal and at its milestone: the child cards of a `heavy` card, fix cards, replacement cards, the follow-ups of a review, the fix card of a [second look](../review.md#a-second-look-afterwards) and the cards of a `plan` card. What they use counts toward the weekly budget, and the switch holds them too.
A goal written on the card they grow out of wins over a milestone that lists that card. When the goal is gone or its files are broken, the new card is opened all the same.
A draft of a `plan` card that names a `goal` or `project` itself keeps it. When that is another one than the plan card's, only you can approve the plan, whatever the approval mode.

A goal shows how many of its milestones are done, and which of its cards are waiting for someone: parked, paused, or waiting for your confirmation before a deploy.

## Background template

For developers. The background that a finished talk writes has five parts, always in this order:

| Heading | What follows |
|---|---|
| `## Decided` | Entries `### <title> [<length>]`, each followed by the owner's exact words. `<length>` is their number of characters |
| `## Not doing` | Text |
| `## Current state` | Text |
| `## Open questions` | Text |
| `## Short discussion` | Text |

`render_background` and `parse_background` in `orchestration/goals_talk.py` convert between this text and a dictionary. A line in the text that looks like one of these headings gets a backslash in front, and the file then begins with
`<!-- header lines escaped -->`. Text that does not follow the template is read as one short discussion.
