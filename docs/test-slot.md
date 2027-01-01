# Test slot

Status: **experimental**

Test suites use a lot of CPU. If two of them run at once on a small machine, both become slow and may run out of time. So a test run has to take a **test slot** first. The slots are shared by the whole machine.

The number of slots is the number of CPU cores minus one, at least one. On a machine with two cores, one suite runs at a time. To change it, set `cpu_slots` in [`scheduler.json`](settings/scheduler.md#how-much-runs-at-once).

Do not mix it up with the slot of a card (`wip_live`), which limits how many cards are worked on.

## My card waits for the test slot

This is normal while another suite runs. The message says who has it and where you are in the queue:

```text
waiting for a CPU slot (1/1 in use); held by wt-cf0ff500; queue position 2
```

See what is running now:

```sh
cd ~/.local/share/avalon/core
python3 orchestration/test_select.py status        # {"limit": 1, "used": 1, "runs": {"wt-cf0ff500": 1}}
```

A slot is free again as soon as the test process and everything it started have ended. A crash does not leave it taken.

## When the tests start

In the same tick in which the scope check passes:

1. The scheduler chooses where the tests run (`test_runners` in [Projects](settings/projects.md#tests-on-a-ci-service)) and pushes to GitHub if they run there.
2. If something is to run on this machine and the slot is free with nobody ahead, it starts at once. Otherwise the card joins the line now, and keeps its place while GitHub works.

The push comes before the slot is taken, so a slow push never holds the slot, and the time limit of the tests starts after it. If the push fails, the next place in the list takes the card. With `auto`, the slot that was found free is the one the tests run with: it is not given back in between. If no place is left, the card waits without a slot, and every tick tries the list again.
The tests start some ticks later when a page has to be built before the push, and when a branch that was tested before is brought up to date with `main`.

## Who is first

1. Tests on `main` after a merge, and the tests before a deploy
2. Tests of a branch that was brought up to date with `main`
3. The final check of a mothership
4. Tests of a branch
5. Tests that somebody starts by hand

Inside each group `P0` goes first, then whoever has waited longest.

After 30 minutes (`cpu_starve_min`) a run of the groups 3 to 5 goes before all other runs of these groups. It never goes before the groups 1 and 2: a merge is not overtaken by tests that waited long. In the groups 1 and 2, a run that waited that long goes first of its own group. If several runs waited that long, `P0` goes first among them too, then whoever has waited longest.

## Your own project

Nothing to do. Your `test` command runs with a slot. If it starts many processes itself, consider fewer of them.

A test run started with a slot finds `AVALON_TEST_SLOT=held` in its environment, and its time limit in `AVALON_TEST_TIMEOUT_S`.

## When a suite runs out of time

If a test run is stopped by its time limit and no test has failed, Avalon supposes that the machine was too busy. It waits until the machine is calmer, at most 10 minutes, and runs the tests once more. This does not count as a round. If it happens again, the card is parked with
`test suite hit the time cap twice`. Then give the project [more time](settings/projects.md#test-time-limit), or make the tests faster.

## For developers of Avalon

The rest of this page is about working on Avalon itself. The code is in `orchestration/test_select.py`, `orchestration/test_loops.py` and `orchestration/cpu_queue.py`.

### `tests/run.sh`

It takes a slot by itself, but not everywhere:

| Where you start it | What it does |
|---|---|
| In the main checkout | Waits for a slot, as long as it takes, and runs everything, or the files you name |
| In a git worktree, as a builder does | Takes no slot. Runs a quick test and the tests that fit the change, at most 40 files or about 90 seconds. Browser tests are left out |
| In a worktree with `AVALON_TEST_LOOP=outer` | Waits for a slot for up to 300 seconds (`AVALON_TEST_SLOT_WAIT`), and then runs everything |
| Below a process that has a slot | Runs at once |

On GitHub it runs with two more variables. `AVALON_TEST_PART=2/3` runs the second of three parts. `AVALON_TEST_LIST_SKIPS=1` writes a line for each test file and for each skipped test, before the number of tests. The test step reads them: a public file in which GitHub skipped a test runs on this machine too ([Projects](settings/projects.md#tests-in-the-public-repository)).

The two limits for worktrees are `test_loops.inner_max_files` and `test_loops.inner_max_s` in `scheduler.json`. The scheduler's own test step runs the rest.

If you name no files, a worktree runs them in this order until a limit is reached: the files in `test_loops.first_files`, test files that you changed, the files that failed most often in the last 14 days
(`often-failed.json`, at most 15), the quick test, and the selection. A file with browser tests in a class of their own still runs its other classes.

A test never starts a second suite beside another one. The hourly check of the maintainer's server runs the tests only when the same files have not passed yet, the slot is free and no card waits for it. Otherwise it reports `no result`.

### No suite twice on the same code

- A card that changes the scheduler, the runner, the rules, the steps or the test tools gets the full suite in its test step. The list is `test_loops.full_suite_paths`.
- If that run passed and the merge results in exactly the same files, the run on `main` is left out: `verified pre-merge on the same tree`. A full run on GitHub can count too ([Projects](settings/projects.md#tests-on-a-ci-service)).
- The deploy script of Avalon's site leaves its suite out when the same files have already passed on `main`. `<state>/last-full-pass.json` holds the last such run.

### Files

| Path | What it is |
|---|---|
| `~/.cache/avalon-cpu-slots/slot-<n>.lock` | The slots. A locked file is a slot in use |
| `~/.cache/avalon-cpu-slots/slot-<n>.holder` | Who took it last |
| `~/.cache/avalon-cpu-slots/queue/`, `claims/` | Who is waiting |
| `~/.cache/avalon-cpu-slots/runs/` | One file for each running `run.sh` |
| `~/.cache/avalon-cpu-slots/often-failed.json` | Test files that failed most often. The scheduler writes it after each test step |

The folder is writable inside the sandbox of a builder, so that a builder's test runs are seen too. So Avalon trusts no name in it. It opens the folder and its subfolders as real folders, never follows a link, writes only to new files, and cleans up only regular files with names of its own form. An entry of another kind, or a file with a second name (a hard link, which can lead outside), is skipped or replaced (a folder with content is renamed to `.odd-…`), a claim with a time in the future is skipped too, and the scheduler's log says so once: `test slot folder: 'queue' is a link: not used`. A folder or file of Avalon that lost its owner's rights gets them back and stays in use, so a taken slot stays taken. `<state>/slot-folder-odd.json` holds what was said already, at most 500 entries.

Whether a slot is in use is read from `/proc/locks`. Without that file, for example on macOS, the answer can be `unknown`.

### Tests in the sandbox

`python3 orchestration/test_sandbox.py run <work copy> <main checkout> -- tests/run.sh` runs the tests without network, sign-ins, state or `/run`. In a worktree this is the quick run, without the files that failed often: that list is hidden inside. In a test run the lock files cannot be changed: they are hidden, and read-only with `test_sandbox.mode` `off` (without a working `bwrap`, nothing protects them). The runner, not the tests, writes the record of the tested tree, outside the sandbox. So start a whole run only from a process that has a slot already, with `AVALON_TEST_SLOT=held`.

`/tmp` lives in memory there. A whole run needed at most 29 MiB of it, inside and outside alike: watch that when you add a test that writes large files.

Some tests are skipped where a program, a right or a folder is missing, for example Node.js, a browser or a home folder that can be written. No test is switched off because of the sandbox. If you add a test that can be skipped, decide first what happens to it inside: it should run there too, or be skipped inside and outside alike.

### Temporary files

Each `run.sh` makes one folder `avalon-tests-…` for its `HOME` and `TMPDIR` and removes it at the end, also when it is killed. In tests, create temporary files with `tempfile`, never with a fixed path under `/tmp`.
