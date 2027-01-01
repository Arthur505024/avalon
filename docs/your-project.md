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

1. **Your tests run in a sandbox** on Linux, on code a model has just written. By default, with a fully working `bwrap`, they cannot read the sign-ins in your home
   folder or change your files outside the work copy. With `test_sandbox.mode` `off`, or only the basic part of `bwrap`, they can read them and change other files. If they need more, such as the network, allow it in the [project's settings](settings/projects.md#test-sandbox). Without a working `bwrap`
   there is no sandbox. See [Security model](security-model.md#the-test-sandbox-linux).
2. **Avalon merges into the folder you register**, into the project's `default_branch`. While another branch is checked out there, or a tracked file has
   uncommitted changes, cards wait. Use a separate clone, not the folder you work in.
3. **A card without a `project` changes Avalon itself.** Always name your project.

## 1. Make a clone for Avalon

```sh
git clone <address-of-your-repository> ~/avalon-projects/shop
cd ~/avalon-projects/shop
git checkout main
git status --short        # must print nothing
```

Use the address on your Git host. The path of a folder on this machine works too. The rest of this page uses the project name `shop`, and `~/code/shop` for your own folder.

If your default branch is not `main`, use its name here, in step 3, and wherever else a command on this page says `main`.

Git should ignore what your tools leave behind. If the repository has no `.gitignore` for that yet, add these lines, without the names your
repository keeps on purpose, and commit the file:

```sh
cat >> .gitignore <<'EOF'
__pycache__/
*.pyc
.pytest_cache/
.mypy_cache/
.ruff_cache/
node_modules/
.venv/
.DS_Store
EOF
git add .gitignore && git commit -m "Ignore what tools leave behind"
```

Avalon leaves new files with these names out of its commits in any case, unless `allowed_paths` of the card names them. It never changes your `.gitignore`. But
without it, `git status` in your own folder keeps listing them, and other tool files, such as `build/`, do end up in a change.

Python writes no `__pycache__` while Avalon builds and tests: `PYTHONDONTWRITEBYTECODE` is `1`, unless the scheduler's own environment has a value for it. To decide that yourself, add the name to `test_sandbox.env` in step 3
(then the value of the scheduler's own environment counts, also none), or set it in your test command.

## 2. Check the test command the way Avalon runs it

Avalon tests each change in a **new git worktree**. A worktree has only the files that are in git. Ignored files, such as `node_modules`, `.venv` or
`.env`, are not there. And on Linux **Avalon's tests have no network** by default, only `127.0.0.1`. On a Mac your
tests run without a sandbox, so they do have the network, and the `bwrap` line below does not work there. Try both:

```sh
cd ~/avalon-projects/shop
git worktree add /tmp/shop-check HEAD
cd /tmp/shop-check
bwrap --dev-bind / / --unshare-net python3 -m unittest; echo "exit code $?"
cd ~/avalon-projects/shop && git worktree remove --force /tmp/shop-check
```

Use your own test command instead of `python3 -m unittest`. `bwrap … --unshare-net` takes the network away. If the tests fail here, they fail in Avalon. The real sandbox also hides
[your home folder](settings/projects.md#test-sandbox).

If your tests need packages, download them with a command of its own, `test_sandbox.fetch`. It runs before the tests, in the same work copy, and has the network. The project's
entry for step 3 is then, for example:

```json
{
  "shop": {
    "repo": "/path/to/avalon-projects/shop",
    "test": "npm test",
    "default_branch": "main",
    "test_sandbox": {"fetch": "npm ci"}
  }
}
```

The packages must be in the work copy, in a folder that Git ignores: the sandbox's home folder is emptied after each command. For
Python that is, for example, a virtual environment in `.venv`. To try it, run the `fetch` command in the worktree first, without `bwrap`.

The scheduler service finds programs only in `~/.local/bin`, `~/.local/node/bin` and the system folders. If `npm` is somewhere else, for example under `nvm`, [give the service your `PATH`](troubleshooting.md#5-waiting-for-claude-quota-until--although-there-is-quota-left).

Short shell syntax can go into the test command itself, for example `cd backend && python3 -m unittest`. It runs through `bash -c` in the top folder of the
repository, on the branch and after the merge alike. See [Test command](settings/projects.md#test-command), also before you use a pipe.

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
    'default_branch': 'main',                               # work copies start here and are merged into it
    # 'test_sandbox': {'fetch': 'npm ci'},                  # only if the tests need packages (step 2)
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

An invalid file is not used: Avalon goes on with the last valid version that was committed, so your last edit is not in force.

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
avalon -o wide get events --since 1h     # every decision, with the reason
avalon describe quest 27da29a7     # one card; the first 8 characters of the id are enough
```

For a card that works the first time, `avalon -o wide get events` prints:

```
TS                        ID                ACTION   STEP    REASON                                                        ACTOR
2026-12-31T03:07:44+0000  27da29a75d83cada  start    build   build launched (pid 2747641)                                  -
2026-12-31T03:07:50+0000  27da29a75d83cada  advance  scope   build done in wt-fabc3248                                     -
2026-12-31T03:07:56+0000  27da29a75d83cada  advance  test    2 file(s) in scope; tests launched, limit 900 s (fallback)    -
2026-12-31T03:08:01+0000  27da29a75d83cada  advance  review  tests passed; review by claude                                -
2026-12-31T03:08:07+0000  27da29a75d83cada  advance  merge   review ACCEPT                                                 -
2026-12-31T03:08:13+0000  27da29a75d83cada  merge    verify  merged wt-fabc3248 at 33418b0e456e4b695c726c02ab7732d34cf0c…  -
2026-12-31T03:08:20+0000  27da29a75d83cada  advance  done    tests passed on main                                          -
2026-12-31T03:08:26+0000  27da29a75d83cada  close    done    same-vendor review; scheduler: merged (no hub-web change, n…  -
```

Without `-o wide` the reasons are missing. `avalon -o json get events` prints them in full. The last one says `no hub-web change, no deploy`, which is internal wording. It means: merged, and this project has no deploy command.

`avalon open` shows the same cards on the board, in a browser on this machine.

## 7. Look at the result

```sh
cd ~/avalon-projects/shop
git log --oneline --graph -5
git show HEAD^2                    # the change itself
```

```
*   33418b0 Merge branch 'avalon/wt-fabc3248'
|\
| * 1aae050 Edit cart.py, test_cart.py (+6 -1)
|/
* 221dede Ignore generated files
* 9c514d3 Shop library
```

**The change is only in this clone.** Avalon has not pushed anything. The next section brings it into your own folder.

## Keep the two folders in step

In the mode `local`, which is the default, Avalon never fetches: it builds on what is in the clone. So bring your new commits into the clone **before you open a card**:

```sh
cd ~/avalon-projects/shop
git pull --no-rebase --no-edit
```

If you cloned from a Git host, this brings only what you have pushed there.

**After the card is merged**, take the change into your own folder, and push from there:

```sh
cd ~/code/shop
git pull --no-rebase --no-edit ~/avalon-projects/shop main
```

With new commits on both sides, a plain `git pull` can stop with `Need to specify how to reconcile divergent branches`. `--no-rebase` merges them.

## Undo a change

Find the merge of the card in the clone, and revert it by its id:

```sh
cd ~/avalon-projects/shop
git log --merges --oneline -5
git revert --no-edit -m 1 33418b0
```

The line of a card says `Merge branch 'avalon/wt-…'`. Then bring the undo into your own folder, as in the section before. `HEAD` instead of the id is right only while nothing came after the merge.

**Send back** (退回重做) on a finished card does not take the change off the branch. It puts the card into the queue again, with your words, and the builder goes on from the merged change.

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
| `project shop waits: …` | The clone is on another branch, has uncommitted changes, or has no branch with the name in `default_branch`. Put that right, and the card goes on by itself |
| `merge failed` | Usually a conflict with a change that was merged in the meantime |
| `tests on main after merge failed`, and a commit `Revert "Merge branch …"` | The change passed on its branch and failed after the merge. Avalon undid the merge, and may, after another new commit on the project's `default_branch`, [try it again](rescue.md#a-change-that-was-undone) |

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
cd ~/avalon-projects/shop
git worktree list
git worktree remove --force ~/.local/share/avalon/worktrees/wt-76d6e812
git branch -D avalon/wt-76d6e812
```

More in [Troubleshooting](troubleshooting.md).

## Remove a project

Keep this order:

1. Finish the project's cards, or delete them. A running card cannot be deleted: let it finish or park.

   ```sh
   avalon get quests -l project=shop --state draft,queued,running,parked,awaiting_confirmation
   avalon delete quest ID --reason "project removed"
   ```

2. Remove the entry `shop` from `~/.config/avalon/private/settings/projects.json`, and check the file as in [step 3](#3-register-the-project).
3. Commit the settings: `git -C ~/.config/avalon/private commit -am "Remove shop"`.
4. Remove the work copies and the branches `avalon/wt-…` that are left in the clone, as [above](#when-it-does-not-work). `git branch --list 'avalon/wt-*'` lists the branches. After that you can delete the clone.

If you remove the entry first, waiting cards park with `unknown project shop`, and running ones wait. Both go on when the entry is back.
