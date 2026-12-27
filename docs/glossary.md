# Glossary

What the words on these pages mean, one name for each thing. The right column is for people who write pages: it lists words that mean the same and should not be used in new text, except where they are part of an exact
name (a command, a path, a key in a file or a message) or a quotation.

## Work

| Word | Meaning | Do not write |
|---|---|---|
| **card** | One unit of work: what to change, which files it may touch, how to tell it is done. The command line, the API, the site and the file names call it a *quest* (`avalon get quests`, `/api/v1/quests`, `quest-runs/`) | task, ticket, job, QUEST |
| **contract** | The part of a card that a program checks: `allowed_paths`, `max_diff_lines`, `done_when`, `verify` | spec |
| **brief** | The part of a card written for people: `what`, `why`, `steps`, `scope`, `see` | description, summary |
| **scope** | The files a card may change (`allowed_paths`), and the step that checks it | |
| **grade** | How hard a card is: `simple`, `dev` or `heavy`. It selects the model, the time limit and the size limit | difficulty, level |
| **kind** | Which pipeline a card runs: `change`, `report`, `plan`, `goal-plan` | type |
| **pipeline** | The steps of a kind and the moves between them | flow |
| **step** | One stage of a pipeline, for example `build` or `review` | phase, stage |
| **round** | One build together with the checks after it. A failed check starts the next round | attempt, iteration, try |
| **climb** | To move a failing card up: a higher grade, a stronger model, then another vendor. Each step up is a **rung** of the **ladder** (`ladder` in the settings) | escalate |
| **park** | To stop a card because no automatic step is left. A **parked** card keeps its branch and holds no slot | shelve, fail, suspend |
| **blocked** | Waiting for something outside the card: quota, an earlier card, a broken `main`. The card goes on by itself when that ends | on hold, stuck |
| **paused** | Stopped by a person. Only a person starts it again | |
| **rescue** | The scheduler puts a parked card back to work by itself | auto-recovery, self-healing |
| **resume** | A person puts a parked or paused card back to work | un-park, restart |
| **undo a merge** | Avalon takes a merge back with `git revert`, because the tests on `main` or the deploy failed. The branch is kept | roll back, revert |
| **chain** | Cards that run one after another. The earlier card is the **predecessor**, the later one the **follower** | sequence |
| **mothership** | A `heavy` card that a model splits into **child cards**. It waits for them and then checks the whole | parent, epic, mother card |
| **follow-up** | A review finding that does not stop the merge | |

## The engine

| Word | Meaning | Do not write |
|---|---|---|
| **scheduler** | The program that starts cards and moves them on. It is not a model | conductor, orchestrator |
| **tick** | One run of the scheduler, once a minute | cycle, loop |
| **slot** | A place for a running card. `wip_live` sets the number | lane, WIP |
| **test slot** | A place for a running test suite. One set for the whole machine; `cpu_slots` sets the number | CPU slot, CPU test slot |
| **gate** | A check that must pass before something may start. The **start gates** decide whether a card may start, the **quota gate** is the last of them | |
| **rule** | One start gate as the rule engine names it, for example `overlap` | |
| **rule layer** | A file that switches rules on or off or sets their values | |
| **work copy** | The git worktree in which a card is built, `wt-<8 hex digits>`, on the branch `avalon/wt-<8 hex digits>` | sandbox, checkout |
| **sandbox** | The operating system limit around a job (`bwrap`, Landlock) | |
| **Merlin** | The name of the rule engine and of its page on the site | |

## Tools, models and quota

| Word | Meaning | Do not write |
|---|---|---|
| **AI tool** | A vendor's command-line program: Claude Code, Codex, Antigravity, Grok. *AI agent* is used only when tools of this kind are meant in general | crew, worker |
| **job** | One run of an AI tool, started by `dispatch`. A card has at least two | task, call |
| **vendor** | The company behind a tool, and the short id used in settings: `claude`, `codex`, `gemini`, `agclaude`, `grok`, `local` | provider, agent |
| **stand-in** | A connected tool that takes the place of a tool that is not installed or not signed in | fallback vendor |
| **builder**, **reviewer** | The tool and model that did the build, or the review | implementer, crew |
| **quota** | What a subscription lets you use | budget, allowance |
| **window** | The period after which a quota is full again: 5 hours or a week | |
| **reading** | A measurement of how much of a window is used, with its time | |
| **floor** | The part of a window that cards never use | reserve |
| **reserve** | The part of a week that `dispatch` leaves for your own conversations. Not the same as the floor | |
| **roster** | The file `roster.json`: which tools are ready, and their quota | |
| **weekly budget** | The most a goal may spend in a week, in API-equivalent dollars | |

## Goals

| Word | Meaning | Do not write |
|---|---|---|
| **goal** | Something you want over weeks, in one sentence. The site calls it *Grail* | |
| **milestone** | One step toward a goal | |
| **planning run** | A `goal-plan` card that proposes the next cards of a goal | generation |
| **draft** | A card that a planning run proposed and nobody has opened yet | |
| **talk** | A conversation about one goal | session |

## Places and people

| Word | Meaning | Do not write |
|---|---|---|
| **owner** | The person this install belongs to | user (when the owner is meant), any personal name |
| **maintainer** | The person who makes Avalon. *The maintainer's own server* is the machine where Avalon is developed. It has parts that a new install does not have | any personal name |
| **fake model**, **fake Claude** | A small program that answers like Claude Code and calls nobody. Used for tests | stand-in, mock |
| **install folder** | `~/.local/share/avalon` by default, `<dir>` in commands. The code is in `<dir>/core` | the hub, this host |
| **state folder** | `<dir>/state`, `<state>` in paths. Run records, logs, readings | state dir, STATE |
| **settings repository** | `~/.config/avalon/private`, `<settings>` in paths. A local git repository; every change is a commit | private repo, PRIVATE |
| **list of cards** | `<dir>/core/backlog/tasks.json` | Backlog, task list |
