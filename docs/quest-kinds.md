# Kinds of cards and their steps

Status: **experimental**

A card goes through a fixed list of steps, its *pipeline*. Which one depends on its kind. A short description with the reasons behind it is in [How it works](how-it-works.md). This page is the reference.

| Kind | Result | How you open one |
|---|---|---|
| `change` | A change in your repository | `avalon apply`. Every card without a kind is one |
| `report` | A text in `reports/`, with checked numbers and quotations | Not from the command line or the API yet. A [goal](settings/goals.md) can propose one |
| `plan` | New cards, after an approval | Not yet, like `report` |
| `goal-plan` | Proposals for a goal | `POST /api/v1/goals/{id}/plan`, or [by itself](settings/goals.md#automatic-planning) |

## The `change` pipeline

### A `simple` or `dev` card

`build` → `scope` → `test` → `review` → `merge` → `verify` → `done`

| Step | What happens | If it fails |
|---|---|---|
| `build` | An AI tool changes the code in a work copy | Next round |
| `scope` | Avalon looks at which files changed, how much, whether tests were removed, and whether a secret was added | Next round, a [wider scope](how-it-works.md#the-scope-check-is-not-a-wall), or parked |
| `test` | The project's tests, on the branch | Next round |
| `review` | Another model reads the change | Next round; parked after the second rejection |
| `merge` | If `main` has moved, `main` is merged into the branch and the tests run again. Then the merge | Parked on a conflict |
| `verify` | The tests, on `main` | The merge is undone, and the card is parked |

The builder never commits; Avalon commits for it. The first line is the card's title, at most 72 characters, or a line such as `Edit cart.py (+1 -0)` when the title may hold a secret or a private word. Below it are the card id and the changed files. The merge commit is `Merge <card id>: <title>` and names the branch `avalon/wt-<code>` in its text. Work without a card keeps the short messages.

These steps come in some cases:

| Step | When |
|---|---|
| `read` | The first moment of every card. It passes at once |
| `post` | The contract has actions after the merge |
| `confirm` | The card waits for you before the deploy ([Confirm before deploy](confirm-before-deploy.md)) |
| `deploy` | The project has a `deploy` command |
| `landing` | The project uses [`remote_branch`](settings/projects.md#remote_branch): the branch is pushed, and Avalon waits until somebody merges it |
| `remote` | The card runs in another [environment](settings/environments.md#environments) |
| `post-stopped` | Something after the merge failed. Leads to `parked` |

### A `heavy` card

The child cards, a fix card and a replacement card keep the `project`, `goal` and `milestone` of the card they come from. This is new; for the first card of your own project use `dev`.

`plan` → `children` → `final` → `done`

1. **`plan`**: a model reads the code and splits the work into 1 to 8 child cards, each `simple` or `dev`, each with a contract. It changes nothing. A plan that is not complete is sent back.
2. **`children`**: the child cards run one after another. The mothership waits and holds no slot.
3. **`final`**: the whole is checked on `main`. If the mothership's `verify` names a `.py` or `.sh` file of the repository, that file is run. Otherwise a model compares the result with `done_when`.
4. If that fails, one more child card is opened to repair it, at most twice. After the third failure the mothership is parked.

`avalon -o json describe quest ID` shows what the planning cost and what all child cards cost together.

### Ways back

| From | To | When |
|---|---|---|
| `scope`, `test` | `build` | The check failed |
| `review` | `build` | The reviewer rejected it |
| `merge` | `test` | `main` has moved |
| `test` | `merge` | The tests passed after that. There is no second review |
| `landing` | `scope` | Somebody added commits to the pushed branch |
| `final` | `children` | The whole does not work yet |

## The `report` pipeline

`compute` → `check-report` → `review` → `deliver` → `done`

A model writes a text in the format of [Report format](report-format.md). It can only read. A program checks the quotations and runs the scripts behind the numbers again. A second model reviews the text. Then it is saved as `reports/<card id>.md` in the project, without a commit.

A failed check or a rejection leads back to `compute`, up to `max_rounds` times.

## The `plan` pipeline

`plan` → `check-plan` → `approve` → `spawn` → `done`

A model proposes 1 to 8 cards that do not depend on each other. Their contracts are checked with the same rules as cards you write. Then somebody approves them, and only then are they opened. The new cards belong to the same goal and project as the plan, unless a draft names another; then only you can approve it.

Who approves depends on [`approval_mode`](settings/rules.md#who-approves-a-rule-change). With the default, `guarded`, new cards always wait for you. An approval holds for exactly the drafts it was given for. When the plan card moves to another goal or project after a mode or a model approved, and a draft would then land outside it, the plan goes back to `approve` and waits for you. `approve` cannot be skipped, not even by a resume.

## The `goal-plan` pipeline

The same steps, for one [goal](settings/goals.md). The model reads the goal's purpose, background, instructions, decisions, milestones and list of files, each up to its limit. It proposes questions, drafts of cards and changes of milestones. It is also shown the cards without a milestone and what already waits for you, so that neither is proposed again. If the goal names a [`project`](settings/goals.md#goaljson), the model reads that repository and the drafts are checked against it; when the project no longer exists, the run is parked with `unknown project`.

What passes the check is stored in the goal's `plan.json`. What is opened depends on the goal's [`approval`](settings/goals.md#who-approves). If the goal is switched off or over its budget in the meantime, the run waits without holding a slot (`goal_off`, `goal_budget`), opens nothing, and goes on when the goal is on again.

While a planning card of the goal is open, no second one starts. A parked planning card holds back only the automatic starts: when you start planning by hand, it is closed as `superseded` and a new run begins.

## Slots

Each step says what it needs:

| Needs | Steps |
|---|---|
| A slot, `wip_live` | All steps except `children`, `confirm`, `approve`, `done` and `parked` |
| The [test slot](test-slot.md) | `test`, `merge`, `verify`, `check-report`, and `final` when it runs a file |
| That nobody else is deploying | `deploy`. Cards at `verify` and `post` hold it back too |

## For developers

The pipelines are data in `orchestration/pipelines.py`. The scheduler, the runner and the board read from it which steps exist, how they are connected and what each needs. The shape is `orchestration/schemas/pipeline.jsonschema`.

### Rules for a pipeline

A pipeline that breaks one of these is refused when the module is loaded:

1. All steps named in an edge exist. `done` and `parked` exist and lead nowhere.
2. Every step can be reached, and every path ends at `done` or `parked`.
3. A way back must be marked `back: true`. Without these there is no circle.
4. `merge` and `push` cannot be reached without `scope`, `test` and `review`. `deploy` cannot be reached without `merge` and `verify`.
5. A pipeline of the family `report` has no `merge`, `push` or `deploy`. In the family `plan`, `spawn` cannot be reached without `approve`.
6. The steps of the mothership (`plan`, `children`, `final`) are connected exactly as shown above.
7. Every step says in `resources` what it uses (`model`, `test`, `deploy`) and whether it holds a slot (`live`).
8. `slots`, the lights on the board, are 1 to 7 labels of up to 8 characters. Each step belongs to exactly one. A pipeline with more stages uses `"progress"` instead.

`apply_template(kind, template)` makes a variant. It may only set `max_children`, `final_cmd`, `child_kind` and `child_template`.

### Where the code of a step is

| Steps | File in `orchestration/` |
|---|---|
| `build` | `steps/build.py` |
| `scope` | `steps/scope.py` |
| `test` | `steps/test.py` |
| `review`, and the question to the owner | `steps/review.py` |
| `merge`, `verify`, `landing` | `steps/merge_verify.py` |
| `post`, `confirm`, undoing a merge | `steps/post_confirm.py` |
| `deploy` | `steps/deploy.py` |
| `read`, `remote` | `steps/read_remote.py` |
| Help for `build`: stand-ins, and the vendor of a later round | `steps/crew.py` |
| All steps of `report` | `steps/report.py`, `steps/report_check.py` |
| All steps of `plan` and `goal-plan` | `steps/plan_kind.py`, `steps/goal_plan.py` |
| `plan`, `children`, `final` of a mothership; rounds, climbing, parking | `quest_runner.py` |

A step reaches names of the runner as `R.<name>`, never with a from-import, so that tests can replace them.

### Step outcome log

One line for each finished step in `<state>/quest-runs/step-outcomes.jsonl`. Nothing reads it to decide anything. The shape is `orchestration/schemas/step-outcome.jsonschema`.

| Key | What it is |
|---|---|
| `ts`, `card`, `kind`, `step`, `round` | When, and what |
| `result` | `ok`, `fail`, `running` or `blocked` |
| `cause` | Why it failed: `quota`, `reviewer_failure`, `review_reject`, `test_fail`, `guard`, `merge_conflict`, `timeout`, `crash` or `other` |
| `detail` | The first lines of the message, up to 300 characters |
| `crew`, `elapsed_s`, `evidence` | Who did it, how many seconds it took, and the log file |

### What a card cost

When a card closes, `orchestration/quest_ledger.py` adds up its model calls. For a mothership:

| Key | What it is |
|---|---|
| `equiv_usd_total` | Its own calls: planning, and a final review if there was one |
| `children_usd_total` | The calls of all child cards |
| `total_with_children` | Both together |
| `children_priced`, `children_count`, `children_unpriced` | How many child cards have a price, how many there are, and which have none yet |
| `own_by_step` | Its own calls by step |

The amounts are estimates from public API prices.
