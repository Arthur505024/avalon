# Use Avalon on your own project

Status: **experimental**. This page goes from "I have a repository with tests" to the first merged change.

Every command here was run on Linux on a fresh install, on a small Python repository, with a fake Claude that answers
like the real one. The install used `--no-services`, and the scheduler was started by hand. It has not been checked with
a paid model.

## Before you start

You need:

- Linux with Avalon installed, and `avalon doctor` without a `FAIL` ([Install](install.md), [First run](setup.md)).
- Claude Code, signed in. Other tools: see [Limits](limits.md#vendors).
- A git repository with **one command that runs the tests** and exits with 0 when they pass.

Read these three points first. They are the ones that surprise people:

1. **Your tests run as you, without a sandbox**, on code a model has just written. See [Security model](security-model.md).
2. **Avalon merges into the folder you register**, into whatever branch is checked out there. Use a separate clone, not the folder you
   work in.
3. **A card without a `project` changes Avalon itself.** Always name your project.

## 1. Make a clone for Avalon

```sh
git clone <address-of-your-repository> ~/avalon-projects/shop
cd ~/avalon-projects/shop
git checkout main
git status --short        # must print nothing
```

Use the address on your Git host. The path of a folder on this machine works too. The rest of this page uses the project name `shop`.

If your default branch is not `main`, remember its name for step 3.

## 2. Check the test command the way Avalon runs it

Avalon tests each change in a **new git worktree**. A worktree has only the files that are in git. Ignored files, such as `node_modules`, `.venv` or
`.env`, are not there. Try it:

```sh
cd ~/avalon-projects/shop
git worktree add /tmp/shop-check HEAD
cd /tmp/shop-check && python3 -m unittest; echo "exit code $?"
cd ~/avalon-projects/shop && git worktree remove --force /tmp/shop-check
```

Use your own test command instead of `python3 -m unittest`. If it fails here, it fails in Avalon.

If your tests need installed packages, put the steps in a script, commit it, and use the script as the test command:

```sh
cat > avalon-test.sh <<'EOF'
#!/bin/sh
set -e
npm ci
npm test
EOF
git add avalon-test.sh && git commit -m "Test script for Avalon"
```

The test command would then be `sh avalon-test.sh`.

Use a script as well when you need `&&`, `|`, `cd` or variables. **Do not put shell syntax in the test command itself.** The command runs twice: on the branch
through a shell, and after the merge without one. The check after the merge then fails or checks nothing, whatever the state of your code.

## 3. Register the project

There is no command and no page for this yet. You edit a JSON file:
`~/.config/avalon/private/settings/projects.json`. `avalon setup` created it. This adds one entry and leaves the rest alone:

```sh
python3 - <<'PY'
import json, os
path = os.path.expanduser('~/.config/avalon/private/settings/projects.json')
data = json.load(open(path))
data['shop'] = {
    'repo': os.path.expanduser('~/avalon-projects/shop'),   # full path of the clone
    'test': 'python3 -m unittest',                          # your test command
    'default_branch': 'main',
}
with open(path, 'w') as f:
    f.write(json.dumps(data, indent=1) + '\n')
PY
```

Check the file, then save the change in the settings repository:

```sh
python3 ~/.local/share/avalon/core/orchestration/schema_check.py    # every line must start with ok
git -C ~/.config/avalon/private commit -am "Register shop"
```

An invalid file is not used: Avalon falls back to its own defaults, and your project is then "unknown".

All fields are described in [Projects](settings/projects.md). Leave out `deploy` for now.

## 4. Write a card

Start with something small that a test can prove. Save this as `card.json`:

```json
{
  "project": "shop",
  "title": "Apply the discount once",
  "note": "total([100], 0.1) returns 81.0. It must return 90.0. The discount is multiplied in twice.",
  "origin": "me",
  "priority": "P1",
  "grade": "simple",
  "brief": {
    "what": "Fix the cart total so a discount is applied once.",
    "why": "Customers with a discount are charged too little.",
    "steps": ["Fix the calculation.", "Add a test for a discount.", "Run the tests."],
    "see": ["A 10 percent discount on 100 gives 90."],
    "scope": "Only the cart calculation and its test."
  },
  "contract": {
    "allowed_paths": ["shop/cart.py", "tests/test_cart.py"],
    "max_diff_lines": 30,
    "done_when": "total([100], 0.1) returns 90.0 and a test covers it",
    "verify": "python3 -m unittest passes and includes a discount test"
  }
}
```

| Field | What to write |
|---|---|
| `project` | The name from step 3 |
| `note` | What is wrong and what is right. Give a concrete input and output |
| `priority` | `P0` or `P1`. **`P2` and `P3` do not start** with the shipped settings |
| `grade` | `simple` or `dev`. It selects the model and the time limit (15 or 30 minutes for a build). Start with these two; [`heavy`](quest-kinds.md#a-heavy-card) splits the work into child cards |
| `brief` | A short explanation for people, in your interface language, without file names. **Without a brief the card never starts.** `avalon plan` does not say so |
| `contract.allowed_paths` | The files the card may change. Include the test file. New files are fine in a folder that exists |
| `contract.max_diff_lines` | Added plus removed lines. Files under `tests/` are not counted |
| `contract.verify` | Text for the builder. The command that runs is the project's `test` |

The same card is in the repository as [card.json](examples/card.json). JSON works everywhere. A YAML file needs the Python package PyYAML, which Avalon does not install.

## 5. Check the card, then open it

```sh
avalon plan -f card.json
```

`plan` writes nothing. The last line must say `0 problem(s)`. Lines with `!` say what to fix. Read that line yourself: the exit code is 0 in both cases.

```sh
avalon apply -f card.json
```

It prints `created:` and the card id. If you apply the same file again, it prints the same id and does not create a second card.

## 6. Watch it

With the background services, the scheduler looks at the queue once a minute and nothing more is needed. If you installed with `--no-services`, keep the two loops from
[Start by hand](install.md#start-by-hand) running: the quota refresh and the scheduler.

```sh
avalon get quests                  # the board as a table
avalon get blocked                 # why a waiting card is waiting
avalon get events --since 1h       # every decision
avalon describe quest 27da29a7     # one card; the first 8 characters of the id are enough
```

The events of a card that works the first time look like this:

```
start    build    build launched
advance  scope    build done in wt-cf0ff500
advance  test     2 file(s) in scope; tests launched, limit 900 s (fallback)
advance  review   tests passed; review by claude
advance  merge    review ACCEPT
merge    verify   merged wt-cf0ff500 at 3d6bd875; tests launched on main
advance  done     tests passed on main
close    done     same-vendor review; scheduler: merged (no hub-web change, no deploy) at 3d6bd87 after 1 round(s); files: shop/cart.py, tests/test_cart.py
```

`no hub-web change, no deploy` is internal wording. It means: merged, and this project has no deploy command.

The board in the browser does not work on a local install yet. Use the commands.

## 7. Look at the result

```sh
cd ~/avalon-projects/shop
git log --oneline --graph -5
git show HEAD^2                    # the change itself
```

```
*   3d6bd87 Merge branch 'avalon/wt-cf0ff500'
|\
| * b175422 Edit cart.py, test_cart.py (+5 -1)
|/
* d083f15 Shop library
```

**The change is only in this clone.** Avalon has not pushed anything. Push it when you agree with it:

```sh
git push origin main
```

If you cloned a folder on this machine, Git refuses this push. Fetch the change from your own folder instead: `git pull ~/avalon-projects/shop main`.

If you do not want the change, undo the merge: `git revert -m 1 HEAD`.

## Work with pull requests instead

For a repository where a person merges, let Avalon push a branch and stop there. Set two more fields in step 3:

```json
"integration": "remote_branch",
"remote": "origin"
```

After the review, Avalon pushes `avalon/wt-…` to the remote and the card waits with `waiting to land: pushed …`. Open the pull request yourself. Once the branch is merged into the
default branch, the card closes. Avalon needs a `git push` that works without a question, for example with an SSH key or a credential
helper.

## When it does not work

| You see | Meaning |
|---|---|
| `parked` | The card gave up. `avalon describe quest ID` shows why, and `avalon logs ID --fail` shows the failed tests |
| `escalate … files outside allowed_paths` | The change went outside the contract. **Avalon widened the scope and went on**: check the diff. See [How it works](how-it-works.md#the-scope-check-is-not-a-wall) |
| `merge failed` | Usually uncommitted changes in the clone, or a conflict |
| `tests on main after merge failed`, and a commit `Revert "Merge branch …"` | The change passed on its branch and failed after the merge. Avalon undid the merge, and may, after another new commit on `main`, [try it again](rescue.md#a-change-that-was-undone) |

To start a parked card again, after you have fixed the cause:

```sh
avalon resume ID build --cause other --why "fixed the test database"
```

To give up on it:

```sh
avalon delete quest ID --reason "not needed"
```

This leaves the card's branch and work copy behind. Remove them in the clone:

```sh
git worktree list
git worktree remove --force ~/.local/share/avalon/worktrees/wt-76d6e812
git branch -D avalon/wt-76d6e812
```

More in [Troubleshooting](troubleshooting.md).
