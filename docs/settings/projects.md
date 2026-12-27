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
    "test": "sh avalon-test.sh",
    "default_branch": "main"
  }
}
```

`repo` and `test` are all a project needs. How to edit and check the file: [Settings](README.md#change-a-file-by-hand).

## Every field

| Field | Type and default | What it does |
|---|---|---|
| key | text | The project's name. Cards use it in `project` |
| `repo` | path or `null` | The repository folder. `null` means the install's own code. Use a clone that nobody else works in |
| `test` | command | Runs on every card before the review, and again after the merge. Must exit with 0 when all is well. **No shell syntax** (`&&`, pipes, `cd`): put that in a script |
| `test_timeout_s` | 60 to 3600, or `"auto"`. Default: none | Time limit of one test run, in seconds. See [Test time limit](#test-time-limit) |
| `test_runners` | list of `local`, `ci` and `auto`, each at most once. Default `["local"]` | Where the tests of a branch may run, in order of preference. See [Tests on a CI service](#tests-on-a-ci-service) |
| `ci_remote` | text. Default: none | For `ci`: the Git remote to which the test branch is pushed |
| `ci_tree` | `public` or `full`. Default `public` | For `ci`: whether only files on the public list are pushed, or the whole branch |
| `ci_workflow` | text. Default: none | For `ci`: the workflow to wait for |
| `ci_token` | text. Default: none | For `ci`: the name of the vault item with the credential, never the credential itself |
| `build` | command. Default: none | Rebuilds generated files before the tests. **Only works for Avalon's own site**, see [Limits of this file](#limits-of-this-file) |
| `build_outputs` | list of files. Default: none | Files that `build` writes. They do not count toward a card's scope or size |
| `deploy` | command. Default: none | Runs after a merge that passed its tests. Without it a merged card is finished |
| `default_allowed` | list of paths. Default: none | **Has no effect.** The file may contain it, but no program reads it. List every path in the card's `allowed_paths` |
| `default_branch` | text. Default `main` | The branch that changes are compared with |
| `integration` | `local` or `remote_branch`. Default `local` | Who merges. See [Integration modes](#integration-modes) |
| `remote` | text. Default `origin` | Git remote used by `remote_branch` |
| `forge` | text. Default `none` | Platform adapter for `remote_branch`. Only `none`, plain git, exists. Any other name also uses plain git |
| `interface_language` | `en`, `zh-TW`, `zh-CN`, `ja` | For the whole install, not for one project. See [Languages](language.md) |
| `owner_language` | the same values | Old name of `interface_language`. The new name wins when both are set |
| `work_language` | the same values. Default `en` | At the top of the file: the default for all projects. Inside a project: for this project |
| `size_budget` | object. Default: none, which means off | A limit for the length of source files. See [File size budget](#file-size-budget) |
| `size_budget.max_lines` | whole number, 1 or more | The most lines a source file may have |
| `size_budget.ceilings_file` | path. Default `size-budget-ceilings.json` | Where the exceptions are listed, relative to the repository |

## Integration modes

### `local`

After the review, Avalon merges the branch `avalon/wt-…` in the folder you registered, runs `test` there again, and runs `deploy` if there is one. If the
tests fail and the failure belongs to the card, the merge is undone.

**The merge goes into the branch that is checked out in that folder**, which may be another one than `default_branch`. Keep the folder on the
default branch and without uncommitted changes. Avalon does not push.

### `remote_branch`

For repositories where a person merges. After the review, Avalon pushes `avalon/wt-…` to `remote` and never merges or deploys. The card waits with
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
| `auto` | The test slot is free now, or only selected tests of at most 60 seconds are needed. Otherwise the next place is asked. If none takes the run, it waits here |

- A branch that changes something under `.github/` is never pushed. It is tested on this machine.
- **When GitHub does not start a run**, for example because the free minutes are used up, this is not a failed test. The project's cards are tested on this machine for one day, and then one card tries GitHub again. To try sooner, delete `<state>/ci-paused.json`. A list without `local` or `auto` has no such pause.
- The run after the merge happens on this machine, unless all tests have already passed on exactly the same files. A run on GitHub counts for that only with `ci_tree` `full` and a workflow that runs all of Avalon's tests.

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

- `default_allowed` and, outside Avalon's own repository, `ci` do nothing.
- `build` runs only when a card changes a file matching `hub-web/*.src.html`, which exists only in Avalon's own code. Put the build steps of your project in its test
  script.
- `test` and `deploy` run as your user, without a sandbox. See [Security model](../security-model.md).
- There is no command and no page to add a project. You edit the file.

## For developers: platform adapters

`orchestration/forge/` defines what an adapter offers: `open_review_request`, `ci_status`, `review_comments` and `landed_state`. An adapter returns `None` for something it
cannot do, and Avalon falls back to plain git.
