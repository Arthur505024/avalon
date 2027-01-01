# Test selection

Status: **experimental**. For developers of Avalon. **Your own projects are not affected:** their test command always runs as you wrote it.

Avalon's own test suite is large. So the branch of a card runs only the tests that its change can affect. After the merge, `main` runs everything. A test that was left out wrongly still fails there.

## What is selected

`orchestration/test_select.py` reads the source of all Python files under `orchestration/`, `hub-web/`, `skills/` and `tests/`, without running them, and builds a map: which test reaches which file through imports. Then it looks at each changed file:

| Changed file | Tests |
|---|---|
| A test file | That test |
| Any changed program file (`.py`) or English string table | Also `tests/test_english_install.py`: it reads every public program file, which no import shows (`WHOLE_TREE`) |
| A Python file in the map | All tests that reach it, also through other modules, and tests that name the file in a string |
| `orchestration/*.json`, a schema, a page or script of the site | All tests that reach a file which names it |
| Under `docs/` or `design/`, or `.md`, `.txt`, images, `.pdf` | None |
| `tests/run.sh`, or a test helper that no test imports | **All** |
| A deleted or renamed file | **All** |
| Anything the map does not know: a new folder, a shell script, a file with a syntax error | **All** |

One file that needs all tests is enough for all tests. If only documentation changed, one quick test runs. If the selection itself fails, everything runs. There is no upper limit for the length of the list.

Some files need the full suite in the card's test step for another reason: [No suite twice](test-slot.md#no-suite-twice-on-the-same-code).

## Try it

```sh
python3 orchestration/test_select.py select                       # for this branch, compared with main
python3 orchestration/test_select.py map orchestration/jsonio.py  # tests that reach one file
git diff --name-status main...HEAD | python3 orchestration/test_select.py select --stdin
```

`select` prints JSON:

| Key | What it is |
|---|---|
| `selected` | A list of test files, or `"ALL"` |
| `total`, `share` | How many test files there are, and the selected share |
| `reason` | The rule, and the file that led to it |

`map` prints `none` for a file that no test reaches, and `unknown` for one it did not read.

## What was selected for a card

Next to each test log there is `<card>.<step>.r<round>.<time>.select.json` in `<state>/quest-runs/logs/`, with `selected`, `total`, `mode` (`list` or `all`), `reason` and `estimate_s`, the expected seconds.

```sh
python3 orchestration/test_duration.py show        # median and 90th percentile of the last day and week
python3 orchestration/test_duration.py slowest     # runs everything once and lists the 10 slowest files
```

## What the map cannot see

- A file that is loaded or started by a name which is put together from variables
- A folder that is added to `sys.path` in the same way

The full run on `main` finds these.

## Change the rules

There is no settings file. The rules are constants at the top of `orchestration/test_select.py`:

| Constant | What it lists |
|---|---|
| `RUN_ALL` | Files that always need all tests |
| `BY_REFERENCE`, `REF_EXT` | Data and pages that are found by their name, and the kinds of files that are searched |
| `NON_CODE_DIRS`, `NON_CODE_EXT` | Files that need no tests |
| `SCAN`, `TEST_DIRS`, `DEFAULT_ROOTS` | Folders that are read |

Change `tests/test_test_select.py` and this page in the same commit. Then check the new rules against real cards:

```sh
python3 orchestration/test_select.py replay --days 30
```

For each merged card of these days, this asks: would the selection have found the tests that failed on `main` afterwards? It ends with exit code 1 if one was missed. It needs the records in the state folder of an Avalon that has run cards. Its report goes to
`design/proposals/scheduler-slots/`, a folder that the public repository does not have; create it first.
