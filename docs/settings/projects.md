# Projects

`<settings>/projects.json` · status: **stable** · schema: [`projects.json`](../../orchestration/schemas/projects.json)

The repositories Avalon works on, and how to test, build and deploy each of them. A card names its project in the field `project`.

For a step-by-step start with your own repository, read [Use Avalon on your own project](../your-project.md). This page describes every setting.

> **A card without a `project` works on `core`, which is Avalon's own code in the install folder.** Always name your project.

## Example

```json
{
  "interface_language": "en",
  "work_language": "en",
  "shop": {
    "repo": "/path/to/avalon-projects/shop",
    "test": "python3 -m unittest",
    "default_branch": "main"
  }
}
```

`repo` and `test` are all a project needs. If its tests need packages, add [`test_sandbox.fetch`](../your-project.md#2-check-the-test-command-the-way-avalon-runs-it). How to edit and check the file: [Settings](README.md#change-a-file-by-hand).

## Every field

| Field | Type and default | What it does |
|---|---|---|
| key | text | The project's name. Cards use it in `project` |
| `repo` | path or `null` | The repository folder. `null` means the install's own code. Use a clone that nobody else works in |
| `test` | command | Runs on every card before the review, and again after the merge. Must exit with 0 when all is well. Shell syntax such as `cd backend && pytest` works. See [Test command](#test-command) |
| `test_timeout_s` | 60 to 3600, or `"auto"`. Default: none | Time limit of one test run, in seconds. See [Test time limit](#test-time-limit) |
| `test_runners` | list of `local`, `ci`, `ci-public` and `auto`, each at most once. Default `["local"]` | Where the tests of a branch may run, in order of preference. See [Tests on a CI service](#tests-on-a-ci-service) |
| `ci_remote` | text. Default: none | For `ci`: the Git remote to which the test branch is pushed |
| `ci_tree` | `public` or `full`. Default `public` | For `ci`: whether only files on the public list are pushed, or the whole branch |
| `ci_workflow` | text. Default: none | For `ci`: the workflow to wait for |
| `ci_token` | text. Default: none | For `ci`: the name of the vault item with the credential, never the credential itself |
| `ci_public_remote` | text. Default: none | For `ci-public`: the Git remote of the public repository. See [Tests in the public repository](#tests-in-the-public-repository) |
| `ci_public_workflow` | text. Default: none | For `ci-public`: the workflow to wait for, `ci.yml` |
| `ci_public_token` | text. Default: none | For `ci-public`: the name of the vault item with the credential. Can be left out |
| `test_sandbox` | object. Default: none, which means the strict values below | What a test run may reach. See [Test sandbox](#test-sandbox) |
| `test_sandbox.mode` | `on` or `off`. Default `on` | `off` opens the files and the network of your account to the tests. See [Test sandbox](#test-sandbox) for what stays closed |
| `test_sandbox.network` | `loopback` or `host`. Default `loopback` | `host` gives the tests this machine's network, with its local services |
| `test_sandbox.read`, `test_sandbox.write` | lists of paths, absolute or with `~/`. Default: none | More folders that the tests may read, or also change |
| `test_sandbox.env` | list of names. Default: none | More environment variables that are passed on. The tests can read their values. `PYTHONDONTWRITEBYTECODE` is `1`, unless its name is in this list or the scheduler's own environment has a value for it, also an empty one: then that value is passed on |
| `test_sandbox.fetch` | command. Default: none | Runs before the tests, in the same sandbox but with the network, for example to download packages into the work copy |
| `build` | command. Default: none | Rebuilds generated files before the tests. **Only works for Avalon's own site**, see [Limits of this file](#limits-of-this-file) |
| `build_outputs` | list of files. Default: none | Files that `build` writes. They do not count toward a card's scope or size |
| `deploy` | command. Default: none | Runs after a merge that passed its tests. Without it a merged card is finished |
| `default_allowed` | list of paths. Default: none | **Has no effect.** The file may contain it, but no program reads it. List every path in the card's `allowed_paths` |
| `default_branch` | text. Default `main` | The branch that work copies start from, that changes are compared with, and that they are merged into. See [Integration modes](#integration-modes) |
| `integration` | `local` or `remote_branch`. Default `local` | Who merges. See [Integration modes](#integration-modes) |
| `remote` | text. Default `origin` | Git remote used by `remote_branch` |
| `forge` | text. Default `none` | Platform adapter for `remote_branch`. Only `none`, plain git, exists. Any other name also uses plain git |
| `interface_language` | `en`, `zh-TW`, `zh-CN`, `ja` | For the whole install, not for one project. See [Languages](language.md) |
| `owner_language` | the same values | Old name of `interface_language`. The new name wins when both are set |
| `work_language` | the same values. Default `en` | At the top of the file: the default for all projects. Inside a project: for this project |
| `size_budget` | object. Default: none, which means off | A limit for the length of source files. See [File size budget](#file-size-budget) |
| `size_budget.max_lines` | whole number, 1 or more | The most lines a source file may have |
| `size_budget.ceilings_file` | path. Default `size-budget-ceilings.json` | Where the exceptions are listed, relative to the repository |

## Test command

`test` runs through `bash -c` in the top folder of the repository, the same way everywhere: on the branch, after the merge, when a failure is checked again,
on the version it is compared with, and before a deploy.

If a test that the card did not touch fails after the merge, it runs again, and if it fails again, also on the version before the merge. `tests/run.sh` is then
asked for the failing tests only (`-k <test>`). Any other command runs whole each time, and Avalon looks for the same tests in its output. It can read failures
in the form of Python's `unittest` (`FAIL: test_x (module.Class)`). If the output names no test, a failure after the merge undoes the merge at once.

The exit code decides. Behind a pipe that is the one of the last command: start with `set -o pipefail;` if you use a pipe.

## Integration modes

### `local`

After the review, Avalon merges the branch `avalon/wt-…` in the folder you registered, runs `test` there again, and runs `deploy` if there is one. If the
tests fail and the failure belongs to the card, the merge is undone. Tests that failed before the merge too do not undo it.

`deploy` only starts for a version on which the whole `test` command passed. If tests failed after the merge and it was kept, or if `default_branch` has moved
since, for example by a commit of yours, `test` runs once more before `deploy`. If it fails, nothing is deployed.

Avalon never switches the branch of that folder and does not touch your own changes. So for every project but Avalon itself, in both modes, the folder must have
`default_branch` checked out, without uncommitted changes in files that Git tracks. New files that Git does not know are no obstacle. Otherwise the card waits:
in the queue before a model starts, again before the merge or the push, before a failed merge is undone, and before a deploy. This is also true for cards that only read.
The reason says what is in the way, for example `project shop waits: its folder is on branch try-out, not on trunk`. The card goes on by itself when that is
over, and holds no slot meanwhile. To keep working while cards run, use a clone of your own. Avalon does not push.

### `remote_branch`

For repositories where a person merges. Work copies start from `<remote>/<default_branch>` as your folder last fetched it, or from your local
`default_branch` if it never was. The folder must be free as described under [`local`](#local), before a model starts and again before the push.

After the review, Avalon pushes `avalon/wt-…` to `remote` and never merges or deploys. The card waits with
`waiting to land: pushed <commit> to <remote>/avalon/wt-…`. Every tick Avalon fetches the remote and looks:

| What it finds | What happens |
|---|---|
| The pushed commit is part of `<remote>/<default_branch>` | The card is done |
| The branch was deleted, and the default branch has moved since the push | The card is done. This is a guess that covers squash merges, which plain git cannot prove |
| The branch was deleted, and the default branch has not moved | The card is parked: the change was turned down |
| The branch has new commits | They are taken over, the scope check and the tests run again, and the result is pushed |
| The branch was rewritten | The card is parked |

You open the pull request yourself. `git push` must work without a question, for example with an SSH key.

## Test time limit

Each test run gets one limit. The first of these that exists is used:

1. The card's `contract.verify_timeout_s`, 60 to 3600, which needs a reason in `contract.verify_timeout_why`.
2. The project's `test_timeout_s`. With `"auto"`, the limit is three times the 90th percentile of this project's test runs of the last 7 days, rounded up to
   a minute, and at least 600 seconds. Without any run yet, step 3 applies.
3. 900 seconds.

Your test command finds the limit in the environment variable `AVALON_TEST_TIMEOUT_S`. When the time is up, the run is stopped. The board shows which limit was
used, for example `limit 900 s (fallback)`.

## Test sandbox

A model writes the tests as well as the code, and they run before anyone has reviewed them. So on Linux everything that runs them is in a sandbox (`bwrap`): the tests of a branch with
its `build`, the tests after the merge, the full run before a deploy or a restart of the site, the hourly check of the main folder, the overall check of a heavy card, and the scripts that a report check runs again.

| | Inside |
|---|---|
| Can be changed | The work copy, but not its Git data. An empty home folder and `/tmp`, thrown away after each command |
| Can be read | The system, tool folders such as `~/.local/bin`, and the project's Git data. Your registered folder is never writable |
| Hidden | The rest of your home folder with keys and sign-ins, Avalon's state, other work copies, `/run` with Docker and your user services |
| Network | Only `127.0.0.1` inside the run |
| Root | Never |

- Sign-ins, Avalon's own folders and `/run` cannot be opened with `read` or `write`. Such a setting stops every test run of the project.
- The first line of each test log says `[sandbox] isolated`, `partial` or `NOT RUN`, with the reason. When a failed run looks as if the sandbox refused something, the log ends with the setting that helps.
- `partial` means: `mode` is `off`, or `bwrap` cannot do everything here. The line says what is open. On a machine that forbids a closed network, only the network is.
  Without a working `bwrap` the tests still run, and they can reach the files and the network of your account.
- `mode` `off`, and a `bwrap` that can only do the basic part, open the hidden folders and the network, so sign-ins can be read. A test still cannot raise its rights, `/run` with your user services and Docker stays hidden, and your registered folder, Avalon's code
  and data, other work copies, sign-ins (also `~/.claude.json`), shell start files and tool folders such as `~/.local/bin` stay read-only. It can change your other files,
  create one of these that does not exist yet, and replace one that is a symbolic link. So switch it back on soon.
  This too needs a `bwrap` that starts. **Without one, only raising its own rights is blocked**: a test can change the registered folder and ask your user services to start something outside. The first log line then says so.
- When the deploy script runs the tests itself, its log and the card show the same line, also after a successful deploy. If all tests pass on committed code, the checks after the restart do not run them again.
- `NOT RUN` means: the work copy was tampered with, or a setting is unsafe. The card is parked with the reason. This costs no round, and a merge is not undone.
- Tests that need Docker cannot run here, because its socket gives root.
- **If the sandbox itself breaks**, set `"test_sandbox": {"mode": "off"}` for the project in `<settings>/projects.json`. That file is outside the repository, so this needs no merge and no
  deploy, and it counts from the next test run. Remove it when the sandbox works again. A `projects.json` in a branch has no effect.

## Tests on a CI service

`"test_runners": ["auto", "ci"]` is meant to run the tests of a branch as a GitHub Actions workflow when this machine is busy. **It works only for Avalon's own
repository today.** Leave the default, `["local"]`, for your projects:

- `ci_token` names an item in Avalon's vault, a program that keeps secrets. The vault is not part of the public repository, so the token cannot be read.
- With `ci_tree` `public`, Avalon checks each changed file against a list of public files, `orchestration/file-owners.json`, in the same repository. A repository without that list is
  never pushed.
- With `ci_tree` `full`, Avalon looks for secrets in the branch, merges `main` into it, and pushes the result as `avalon-ci-<card>` to a repository that GitHub says is private. If GitHub says anything else, or does not answer, nothing is pushed. The
  temporary branch is deleted when the run ends. `ci_remote` must be an address on `github.com` itself, not an SSH alias.

A runner that cannot be used is skipped, and the next one in the list runs the tests. With `["ci"]` alone, the card waits with `waiting for a test runner`.

| Place | It takes the run when |
|---|---|
| `local` | Always. The card waits for the [test slot](../test-slot.md) |
| `ci` | The `ci_…` fields are set, the push is allowed, and GitHub is not paused |
| `ci-public` | `ci_public_remote` and `ci_public_workflow` are set, the card may be shown to everybody, and GitHub is not paused for this runner |
| `auto` | The test slot is free now, or only selected tests of at most 60 seconds are needed. Otherwise the next place is asked. If none takes the run, it waits here |

- A branch that changes something under `.github/` is never pushed. It is tested on this machine.
- **When GitHub does not start a run**, for example because the free minutes are used up, this is not a failed test. The project's cards are tested on this machine for one day, and then one card tries GitHub again. To try sooner, delete `<state>/ci-paused.json`. A list without `local` or `auto` has no such pause.
- The run after the merge happens on this machine, unless all tests have already passed on exactly the same files. A run of `ci` counts for that only with `ci_tree` `full` and a workflow that runs all of Avalon's tests. For `ci-public` see the next section.

### Tests in the public repository

GitHub's test machines cost nothing for a public repository. With `ci-public` in `test_runners`, for example `["auto", "ci-public", "ci"]`, the public part of a card is tested there. Nobody has this on by default, and like `ci` it works only for Avalon's own repository.

> **Everybody can read what is pushed, also after the branch is gone.** That is all public files as the card changed them, before a review and before a release, with the id of the card and the time. The branch is deleted after the run, but GitHub keeps the commit under its number, and the run with its log. Others can have copied it. Deleting the branch takes nothing back.

- **A card that also changes files that are not public is pushed too.** The pushed commit contains the public files and the public classification rules from `orchestration/file-owners.json`. The rules and notes for this host stay here with the files they describe. Avalon searches the pushed files for secrets, private words, and paths of this machine first.
- These cards are not pushed. They are tested only on this machine, and the card says why. They do not go to `ci` either, wherever it stands in the list and also while `ci-public` is paused:
  - The search found something, or could not be done.
  - The public files contain a path of a changed private file, and the card adds that file or no public file of the main branch contains the path yet.
  - The card changes no public file. Then all tests run here, not a selection.
  - It has `private_tests`, or holds such a repair (see below), or changes something under `.github/`.
  - It changes a file that has other content in the public repository, such as `orchestration/policy.json`.
  - It makes a file public that was not, or moves or copies content of a changed file that is not public into a public one. Git must see that the two files are alike.
  - A file it changes has no class in the list of public files, or two, or the list cannot be read.
  - It has changes without a commit.
- When only the push fails, or the remote has no address, the next place in the list takes the card.
- **For the repair of a security fault**, set `"private_tests": true` in the card's `contract`, or `--private-tests` with `requests.py submit`. The card, and every card that grows out of it, is never pushed there. After the merge, every branch that holds this repair also stays away from there until a release with it is in the public repository. The HTTP API does not know this field.
- The branch `avalon-ci-<card>` is one commit without history. Avalon can push and delete only names that start with `avalon-ci-` there, never `main` or a tag. The export of releases is not involved. To push, `git push` to `ci_public_remote` must work without a question, for example with an SSH key.
- The whole public test suite runs there, on three machines at the same time. Each installs a browser (Playwright with Chromium), Bubblewrap and strace, and runs about a third of the test files; every file is in exactly one part. The public part has passed only when all three have. A failed installation fails the run. Names of failed tests are read from every machine that failed.
- Two kinds of test files run on this machine: those that are not public, and public ones in which GitHub skipped a test, for example because a private file is missing there. A file that loads the tests of other files (`load_tests`) runs here too. If there are none, the public part alone is enough.
  - The log of the run on GitHub names every test file and every skipped test. The part here starts before that log exists, so it takes the public files that were skipped in the last run (`<state>/ci-skipped.json`). When this run skipped tests in more files, those run here afterwards, in a second run, before the step passes.
  - Without a list that can be trusted, every public file with a skip mark such as `skipUnless` counts as skipped. That is so when there is no list, when it is cut off or does not fit the number of skipped tests, and when the log cannot be read, as without `ci_public_token`.
- **Both parts run at the same time.** After the push the card waits for the test slot here, and starts its part as soon as the slot is free. The board says which part is waiting, running or has passed. If the files cannot be listed, all tests run here, and only after the public part has passed.
- The step passes only when both parts have passed on the same files. The list of unstable tests excuses nothing; when only such tests fail here, this part runs once more. A time-out here also repeats only this part. If the work copy has changes without a commit when both parts have passed, or had some when the part here started, the step does not pass: the tests start again, and while such changes are there, all of them run on this machine.
- **If one part fails, the other one is dropped** and the card goes back to the builder. A run here is stopped. A run on GitHub that has started may go on, but its result is ignored. When the card's files change, or a new round begins, both parts start again.
- **When GitHub gives no result** (the run was cancelled, did not start, was not finished after an hour, or failed for the first time without naming a test), the part here goes on, or keeps its pass, as long as the card's files are the same. Avalon pushes once more, also when GitHub did not start the run and is paused for the other cards. If that gives no result either, the next place in the list takes over:
  - This machine runs only the test files that the part here did not run, after that part has passed. Both runs together are all tests, and count as a full test.
  - `ci` runs all tests, and the part here must pass too.
  - No place is left: once the part here has ended, the card waits 15 minutes and tries the list again. A pass here still counts then.
  - The part here has failed, ran over its time limit, or its process is gone: the card goes back to the builder, and no other place is tried.
  - The part here had not started yet, or waits for a second try after a time-out: nothing is kept, and the next place starts from the beginning. If that is this machine, it runs all tests in one run, also for a change that needs only a few.
- **When both parts have passed on the same files, that counts as a full test**, and the tests after the merge are skipped if `main` has not moved since. They still run on this machine when `main` has moved, when a part failed (also if only unstable tests failed), when the work copy has other files than those GitHub tested or changes without a commit, or when the part here did not run. The hourly check still runs all tests on this machine.
- The branch is deleted after a pass, a failure, a time-out, and when the card is stopped. If GitHub does not answer then, Avalon tries again every five minutes. Once a day, branches older than a day are removed too.
- **Without `ci_public_token`** the result can still be read, because the repository is public. GitHub allows 60 such requests an hour, so Avalon asks once in 150 seconds for all cards together. It cannot read which tests were skipped (see above), nor which failed: the first failure counts as no result (see above), and the second one on the same files goes back to the builder with only the name of the failed step.

## File size budget

Off unless you set `size_budget`. It limits `.py`, `.html`, `.js`, `.css` and `.sh` files that are in git to `max_lines` lines. Files that are already longer go into the ceilings file with
their present size and a reason, and may not grow:

```json
{"src/old_module.py": {"lines": 2100, "reason": "split planned"}}
```

Every card is checked. The builder is told which of its files have fewer than 150 lines left. If a file that the card changed is over its limit, the card goes back to the builder before any test runs. Other files that are too long do not stop
a card.

You can also run the check yourself. The commands work on the project you name:

```sh
cd ~/.local/share/avalon/core
python3 orchestration/size_budget.py check --project shop      # lists files that are too long; exit code 1 if there are any
python3 orchestration/size_budget.py ratchet --project shop    # lowers the ceilings of files that became shorter
```

`ratchet` never raises a ceiling. To raise one, edit the file and give a new reason in one line.

## Limits of this file

- `default_allowed` and, outside Avalon's own repository, `ci` and `ci-public` do nothing.
- `build` runs only when a card changes a file matching `hub-web/*.src.html`, which exists only in Avalon's own code. Put the build steps of your project in its test
  script.
- `test` runs in the [test sandbox](#test-sandbox), as your user. `deploy` and the actions after a merge run as your user without a sandbox.
- There is no command and no page to add a project. You edit the file.

## For developers: platform adapters

`orchestration/forge/` defines what an adapter offers: `open_review_request`, `ci_status`, `review_comments` and `landed_state`. An adapter returns `None` for something it
cannot do, and Avalon falls back to plain git.
