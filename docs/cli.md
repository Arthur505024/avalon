# Command line

Status: **experimental**

`avalon` shows what is going on, opens cards, and changes or resumes them. Reading never changes anything. Before it writes, you can always look first with `avalon plan`.

If the command is not found, use `~/.local/share/avalon/core/bin/avalon`.

## All commands

| Command | What it does |
|---|---|
| [`avalon get quests`](#look) | Lists cards |
| `avalon get quest ID` | One card, as the board has it |
| `avalon get blocked` | Waiting cards, grouped by reason |
| `avalon get events` | What the scheduler did |
| `avalon get quota` | Used percent and reset of each window |
| `avalon describe quest ID` | Everything about one card |
| `avalon logs ID --fail` | The failed tests of a card |
| [`avalon plan -f FILE`](#open-a-card) | Checks a card file. Writes nothing |
| `avalon apply -f FILE` | Opens the card |
| [`avalon apply -f FILE --id ID --why "…"`](#change-a-card) | Changes a card |
| `avalon set priority ID P1 --why "…"` | Changes the priority |
| [`avalon resume ID STEP --cause CODE`](manual-resume.md) | Puts a parked card back to work |
| `avalon delete quest ID --reason "…"` | Closes a card without doing it |
| [`avalon setup`](setup.md), [`avalon doctor`](doctor.md), [`avalon update`](update.md), [`avalon uninstall`](install.md#uninstall) | About the install |

Commands use the word *quest* for a card.

**ID** is the start of the card's id, as long as only one card begins like that. Eight characters are enough.

**Output.** Put `-o` before the command: `avalon -o json get quests`. The formats are `table` (default), `wide`, `json` and `yaml`. `yaml` needs the Python package PyYAML, which Avalon does not install.

**Exit code.** 0 when it worked. 1 when it was refused, with a line that begins `avalon: refused:`. 2 when the command line itself is wrong, for example an option is missing. `avalon plan` ends with 0 even when it found problems: read its last line.

## Look

```sh
avalon get quests                                 # all cards
avalon get quests --state running,parked          # some states
avalon get quests --priority P0 -l grade=dev      # by priority and by grade
avalon get events --since 1h                      # s, m, h or d
avalon get events --quest 27da29a7 --action park,resume
avalon -o wide get events --since 1h              # with the reasons
```

| State | Meaning |
|---|---|
| `queued` | Waits for its turn |
| `draft` | Its contract is not complete |
| `running` | Is being worked on. The column `step` says where it is |
| `parked` | Stopped. `avalon describe` says why |
| `awaiting_confirmation` | Waits for your answer |
| `closed`, `live`, `merged` | Done: without a deploy, with a deploy, or merged and still being finished |
| `cancelled`, `superseded`, `merged_into`, `expired` | Closed without being done |

`get quests`, `get quest` and `get blocked` read the board that the scheduler writes on each tick. Before the first tick they are refused with `quest-board.json not published yet`. `avalon describe quest` works at once.

`avalon describe quest ID` shows the contract, the brief, the step and round, the last eight events, the failed tests, the last review, and why a waiting card waits. With `-o json` you also get the calls and their cost.

`avalon logs` always needs `--fail` today. It prints only lines that say `FAIL`, `ERROR` or `timed out`, as Python's `unittest` writes them. The full logs are in `<state>/quest-runs/logs/`.

## Open a card

Write a file and check it:

```sh
avalon plan -f card.json          # the last line must say: 0 problem(s)
avalon apply -f card.json         # prints created: and the id
```

A minimal card:

```json
{
  "project": "shop",
  "title": "Apply the discount once",
  "note": "total([100], 0.1) returns 81.0. It must return 90.0.",
  "origin": "me",
  "brief": {
    "what": "Fix the cart total so a discount is applied once.",
    "why": "Customers with a discount are charged too little.",
    "steps": ["Fix the calculation.", "Add a test for a discount.", "Run the tests."],
    "scope": "Only the cart calculation and its test.",
    "see": ["A 10 percent discount on 100 gives 90."]
  },
  "contract": {
    "done_when": "total([100], 0.1) returns 90.0 and a test covers it",
    "allowed_paths": ["shop/cart.py", "tests/test_cart.py"],
    "verify": "All tests pass, including one for a discount"
  }
}
```

Applying the same file twice opens one card. A longer example: [Your project](your-project.md#4-write-a-card).

### Every field of a card

| Field | Required | Default | What to write |
|---|---|---|---|
| `title` | yes | | One line: what will be true when it is done |
| `note` | yes | | What the builder must know. Give a concrete input and the right output |
| `origin` | yes | | Who wants it, in a word |
| `project` | no, but see right | `core` | The name in [`projects.json`](settings/projects.md). **Without it the card changes Avalon itself** |
| `priority` | no | `P1` | `P0` to `P3`. `P2` and `P3` do not start with the shipped settings |
| `grade` | no | `dev` | `simple` or `dev`. `heavy` cards are [split into child cards](quest-kinds.md#a-heavy-card); for the first card of your own project use `dev` |
| `brief` | in practice yes | | For people. **A card without one never starts.** Fields below |
| `contract` | yes | | For the program. Fields below |
| `after` | no | | Full ids of cards that must be merged first |
| `goal`, `milestone` | no | | The id of a [goal](settings/goals.md), and the position of its milestone, from 0 |
| `crew`, `crew_by` | no | | A vendor and a model for the build, for example `["claude", "opus"]`, and who asked for it. Use both or neither. Without them the [model matrix](settings/model-matrix.md) decides |
| `region` | no | `hub` | A label for sorting. It shows in `-l region=…` |

**`brief`**, in the [interface language](settings/language.md). `what`, `why` and `see` must not contain code, file names or paths:

| Field | Length |
|---|---|
| `what`, `why` | up to 200 characters |
| `steps` | 3 to 5 lines, each up to 80 characters |
| `scope` | up to 100 characters: what it will not do |
| `see` | 1 to 3 lines, each up to 80 characters: what one can see when it is done |

**`contract`**:

| Field | Required | Default | What to write |
|---|---|---|---|
| `allowed_paths` | yes | | Files and folders the card may change, relative to the project, without `*` or `..`. Exact files are better: a folder blocks other cards. Rules: [Contract admission](contract-admission.md) |
| `done_when` | yes, to start | the note | What the reviewer checks |
| `verify` | yes, to start | a general sentence | What the builder should check. It is not executed: the project's `test` command is |
| `max_diff_lines` | no | 200, 400 or 800, by grade | Added plus removed lines, without files under `tests/` |
| `wide_scope_why` | for a large folder | | One line: why the card needs the whole folder |
| `removes_tests` | when tests go | | Names of tests, or test files, that the card may delete |
| `verify_timeout_s`, `verify_timeout_why` | no | the project's limit | Seconds for one test run, 60 to 3600, and one line why |
| `confirm_before_deploy` | no | `true` for pages of Avalon's site, else `false` | Wait for you between the merge and the deploy ([Confirm before deploy](confirm-before-deploy.md)) |
| `post_merge` | no | | Actions after the merge, see below |
| `live_checks` | no | | Addresses of the local site to check after the deploy: `[{"path": "/", "status": 200}]` |

`post_merge` is a list of actions. Only these are allowed:

| Action | What it does |
|---|---|
| `{"action": "run_once", "argv": ["scripts/migrate.sh", "--all"]}` | Runs a script of the repository once, for at most 600 seconds. **What it did cannot be undone**, even if the merge is |
| `{"action": "install_user_timer", "name": "x"}` | Installs `host/systemd-user/x.timer` and `x.service` for your user |
| `{"action": "install_user_service", "name": "x"}` | The same for `x.service` alone |

## Change a card

Put only what changes into a file, and name the card:

```sh
avalon plan  -f change.json --id 27da29a7
avalon apply -f change.json --id 27da29a7 --why "the test file was missing"
```

```json
{"contract": {"allowed_paths": ["shop/cart.py", "tests/test_cart.py", "tests/helpers.py"]}}
```

You can change `title`, `note`, `priority`, `grade`, `brief`, `contract`, `goal`, `milestone` and `after`. Inside `contract` and `brief`, fields you leave out keep their value. Your reason is added to the card's note.

A field that the present step of a running card reads cannot be changed. Wait until the step has ended.

## Stop working on a card

```sh
avalon delete quest 27da29a7 --reason "not needed"
```

This closes the card. Its history stays. `--as superseded` or `--as merged_into --into ID` say more exactly why. A running card is refused: let it finish or park, or stop the whole scheduler with
[`scheduler.off`](settings/README.md#switches-in-the-state-folder). Its work copy and branch stay in your repository until you [remove them](your-project.md#when-it-does-not-work).

## Who did it

Avalon records who changed a card: the environment variable `AVALON_ACTOR`, else your user name. Set `AVALON_ACTOR` in scripts, so that you can tell them apart.

## Not built yet

`avalon wait`, `watch`, `diagnose`, `config`, `branch`, `get tests`, `get reviews`, `get stats`, a flag for the project, and a way to use a remote Avalon. Kinds of cards other than a change, such as [`report`](quest-kinds.md), cannot be opened
from the command line either.
