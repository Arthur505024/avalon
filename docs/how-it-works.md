# How it works

Status: **experimental**. This page describes what the code does today, including the parts that are weaker than you
might expect.

Avalon is a scheduler. It is a program, not a model. It decides which card runs, which AI tool gets it and what happens
next. A model is called for two things in a normal card: writing the change and reviewing it. Everything else on this
page is ordinary code. What the words mean: [Glossary](glossary.md).

## The path of one card

A unit of work is a **card** (also called a quest). You write it, or a tool writes it for you, and `avalon apply` puts it
in the queue.

```mermaid
flowchart TD
    A[Card with a contract] --> B{Start gates:<br/>quota, slots, overlap,<br/>machine load}
    B -- not yet --> A
    B -- yes --> C[Build<br/>AI tool, own work copy]
    C --> D[Scope check<br/>files, size, removed tests]
    D --> E[Tests on the branch<br/>one test slot]
    E --> F[Review<br/>new session, another vendor if there is one]
    F --> G[Merge<br/>sync main first if it moved]
    G --> H[Tests again on main]
    H -- pass --> I[Done, or deploy if the project has a deploy command]
    H -- fail --> J[Merge is undone, card is parked]
    J -. rescue, at most twice .-> D
    D -- retry --> C
    E -- fail --> C
    F -- reject --> C
    C -- out of rounds --> K[Higher grade, stronger model,<br/>another vendor, then parked]
    F -- second reject --> L[Parked, waits for you]
```

The scheduler runs once a minute (`avalon-scheduler.timer` on Linux, a LaunchAgent on macOS). Each run, a **tick**, looks at the state
on disk, moves cards forward and exits. Long steps, such as a build or a test run, are separate processes that go on between two ticks. A card moves one step per tick, so even a
one-line change takes at least eight minutes.

## The contract

Every card carries a contract. The scheduler refuses to start a card without `done_when`, `allowed_paths` and `verify`.

| Field | Used for |
|---|---|
| `allowed_paths` | Files and folders the card may change. Checked against `git diff` after the build |
| `max_diff_lines` | Added plus removed lines. Files under `tests/` do not count. Without it: 200, 400 or 800 by grade |
| `done_when` | Text given to the builder and the reviewer |
| `verify` | Text given to the builder. **It is not executed.** The command that runs is the project's `test` |

It protects against a request that grows while it is being built.

`avalon plan` also refuses a scope that is a folder with more than 10 tracked files (20 for a Python package), unless you
give a reason in `wide_scope_why`. Details: [Contract admission](contract-admission.md).

## Each step and what it protects against

| Step | What happens | Protects against |
|---|---|---|
| [Start gates](settings/rules.md#the-start-gates) | Look at cards that must be merged first, slots (2 cards at once, one more for `P0`), other running cards that touch the same files, CPU and memory pressure, and the [quota gate](quota-gate.md) | Starting work that cannot finish; two cards editing the same file |
| Build | The AI tool works in a new git worktree, the **work copy**, on a branch `avalon/wt-…`. Avalon commits what it left behind | Half-finished edits in your checkout |
| Scope check | Compares the branch with the contract, and with the project's [size budget](settings/projects.md#file-size-budget) if it has one, and looks for secrets in the added lines | Unrelated changes, very large changes, deleted tests, keys in the code |
| Test | Runs the project's `test` command in the work copy | Broken code reaching review |
| Review | A new session reads the diff and must end with a verdict. It has no write mode | Mistakes the tests do not cover |
| Merge | If `main` moved, `main` is merged into the branch and the tests run again. Then `git merge --no-ff` | Two changes that pass alone and fail together |
| Verify | Runs the `test` command once more, on the merged result in your repository | The same, for what the branch run missed |
| Undo | If verify fails and the failure belongs to this card, the merge is undone with `git revert` | A `main` that stays broken |

### The scope check is not a wall

Read this before you rely on it.

- The first time a card touches files outside `allowed_paths`, the scheduler does **not** reject the change. It raises the card one
  grade, adds the touched files to the allowed list, raises the size limit to that grade's limit, and goes on to test and review. The
  event says `escalate … files outside allowed_paths`.
- A card that already used its grade step, or already has the highest live grade (`heavy`), is parked instead.
- Outside the contract, some paths are refused whatever the grade: `.env` files, key and credential files, `policies/`, `.claude/`, `AGENTS.md`,
  `CLAUDE.md` and a few more (`FORBIDDEN_PATHS` in `orchestration/heal.py`). Upper and lower case count as the same here, because many disks open
  `.Claude/` when asked for `.claude/`.
- Git hooks that you keep in the repository are refused in the same way, because a merge starts them [outside the sandbox](security-model.md#git-hooks-of-your-project):
  every file below `core.hooksPath` of the registered folder and, without that setting too, `.husky/`, `.githooks/`, `.lefthook/`, and the settings files
  of lefthook and pre-commit at the top. Such a card is parked, also when a pattern or a folder in `allowed_paths` covers the file. To change a hook,
  write the exact name of the file in `allowed_paths`. A card from the API can never change one.
  Avalon asks this again right before the merge, because `core.hooksPath` can change while a card is under way.
- File names are compared as they are, also with accents, spaces or line breaks. A file outside the contract whose name is not valid UTF-8 parks
  the card, because a contract cannot name it. Such a byte is written with its number, for example `�[FF]`, also in the text for the review.
- Cards opened through the [API](api/README.md) do not get the raise. They park.

So the contract limits a small card, and it tells you when a card went outside. It is not a permission system. If a file must never change,
protect it in your own repository, for example with a required review on your Git host.

### Deleted tests

The check compares the names of `def test_…` functions in `tests/*.py`, and looks for deleted files under `tests/`. If a test
disappears and the contract does not list it in `removes_tests`, the card goes back to the builder. Tests in other
languages, or outside `tests/`, are only covered by the rule about deleted files under `tests/`.

### One test slot

Test suites are heavy, so they take a machine-wide slot. The number of slots is the number of CPU cores minus one, at least one
(`cpu_slots` in `orchestration/scheduler.json`). On a 2-core machine, one suite runs at a time. Cards waiting for the slot
say so on the board. Details: [Test slot](test-slot.md).

### Review by another vendor

The reviewer is chosen from the connected AI tools. A tool from another vendor than the builder comes first. The idea is that two models
from the same vendor are more likely to miss the same thing.

- With **one** AI tool, the same tool reviews in a new session, one model higher if there is one. The closing summary then says `same-vendor
  review`.
- The reviewer gets the title, `done_when` and the change, and can read the work copy. It does not see the builder's
  conversation.
- A rejection has to name a concrete input, a file with a line, and the wrong result. The second review only checks the first list.
- A diff over 60,000 characters is shortened by leaving out whole files. The prompt names them, and the card records which.
- Programs and text are always shown as text, and their lines count for `max_diff_lines`, even when Git takes the file for binary because of a zero
  byte or a line in `.gitattributes`. Avalon knows them by their name, a first line that starts with `#!`, or the executable bit. Any other file
  that Git takes for binary, such as an image or a font, is named with its size and counts no lines.
- A review without a verdict counts as a reviewer failure, not as an approval. Another reviewer is tried.

Details: [Review](review.md).

## When something fails

1. **Same card, next round.** The failure text goes back to the builder, in the same work copy. Two rounds by default (`max_rounds`).
2. **Climb.** If the build or the tests still fail after the last round, the card moves up: next grade, then a stronger model of the same
   vendor, then another vendor. Each rung of this ladder is used once and starts the rounds again. A second rejection by the reviewer does not climb. It
   parks the card.
3. **Parked.** With no rung left, the card stops, gives its slot free and shows the reason. The work copy and the branch are
   kept.
4. **[Automatic rescue](rescue.md).** For a few causes the scheduler puts a parked card back by itself: a timeout (after 15 minutes), a quota that has
   been reset, or a `main` that has moved. At most 2 times for each card and 6 times a day in total. It calls no model to decide. It never rescues a
   card parked for scope or for a second rejection. It does rescue a card whose merge was undone, once `main` has another new commit, so **the same change can be merged and undone up to three times**. To switch it off, create an empty file `rescue.off` in
   the state folder.
5. **You.** `avalon describe quest ID` shows the reason. `avalon resume ID build --cause other --why "…"` starts it again.

Each retry is a real model call. See [Costs and quota](costs-and-quota.md).

## Where the work lands

- Projects use `integration: local` unless you say otherwise. Avalon merges into the repository folder you registered, into the project's
  **`default_branch`**. While another branch is checked out there, or a tracked file has uncommitted changes, the card waits and the folder is left alone. So register a separate clone.
- With `integration: remote_branch`, Avalon pushes `avalon/wt-…` to your remote and waits. You open and merge the pull request. Avalon never
  merges in this mode, but a card waits for the folder in the same way. See [Projects](settings/projects.md#integration-modes).
- Commits are made as `avalon <avalon@localhost>`. Set `AVALON_GIT_NAME` and `AVALON_GIT_EMAIL` for the scheduler to change that. The message names only the files, for example `Edit cart.py (+1 -0)`.

## What is recorded

Everything is in plain files in the state folder (`~/.local/share/avalon/state`):

| File | What |
|---|---|
| `scheduler-actions.jsonl` | Every decision with its reason |
| `quest-runs/`, `quest-runs/logs/` | State and logs of each card |
| `spend-origins.jsonl` | Every model call: who asked and why |
| `roster.json` | Which tools are ready, and their quota |

## The parts, and where their code is

![The parts of Avalon with their file names: the ways in, the scheduler, the steps, the AI tools, and the files they write.](images/architecture.svg)

| Folder or file | What is in it |
|---|---|
| `bin/avalon`, `orchestration/avalon_cli.py` | The command line |
| `orchestration/scheduler.py` | The tick: which card may start, which one moves on |
| `orchestration/rules/` | The start gates and the choice of the reviewer, as rules |
| `orchestration/pipelines.py` | The steps of each kind of card, as data. A good file to begin with |
| `orchestration/quest_runner.py`, `orchestration/steps/` | What each step does |
| `orchestration/rescue.py` | Rescue and resume |
| `orchestration/spend_origin.py` | The check that every model call has a reason |
| `skills/dispatch/` | Starts the AI tools. `claude_sandbox.py` is the sandbox |
| `hub-web/` | The site, the board and the HTTP API |
| `orchestration/schemas/` | The shape of every settings file |
| `tests/` | The tests. `orchestration/test_select.py`, `test_loops.py`, `test_rules.py` and `test_duration.py` are parts of the engine, in spite of their names |

A card is called a *quest* in the code. The steps in detail: [Kinds of cards and their steps](quest-kinds.md).

## Read next

- [Use it on your own project](your-project.md)
- [Security model](security-model.md)
- [Limits](limits.md)
