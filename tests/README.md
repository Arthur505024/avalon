# Tests

Avalon's tests use Python's `unittest` and the standard library.

```sh
tests/run.sh                              # everything
tests/run.sh -k doctor                    # tests with "doctor" in their name
tests/run.sh tests/test_doctor.py         # one file, or several
tests/run.sh -v                           # one line for each test
```

You need Linux: `run.sh` uses a Linux system call to clean up after itself. Some tests are left out when something is missing, for example Node.js 20 with Playwright, `strace`, `cryptography`, or a kernel with Landlock. `-v` shows which, and why.

A run takes a [test slot](../docs/test-slot.md). In a git worktree it runs only the tests that fit your change.

## The one rule: a test never touches real data

- `run.sh` replaces `HOME` and `TMPDIR` with a folder that is deleted at the end. The first line of every test file is `import _util`, which does the same when you start the file directly, and refuses to run with the real `HOME`.
- No network, no AI tool, no quota. For a child process use `_util.safe_env(home)`: a temporary `HOME`, and a `PATH` without `claude`, `agy` or `codex`.
- Settings come from `_util.fixture_config()`, not from the real files in `orchestration/`.
- Modules that work out a path when they are loaded need that constant replaced in `setUp`, with `mock.patch.object`.

`tests/test_test_isolation.py` checks this: it reads all test files, and a guard stops every access to the real state folder with an error.

## Write a test

1. The file is `tests/test_<subject>.py` and begins with `import _util`. Load a script without `.py` with `_util.load('name', path)`.
2. Make folders with `tempfile` and delete them with `addCleanup`. Never use a fixed path in `/tmp`, and do not put them into the checkout.
3. Keep it short: a few seconds for a file. Give the code a fixed time instead of waiting.
4. If your test finds a fault in the program, repair the program. Do not weaken the test.
5. Put invented secrets together at run time, for example `'AKIA' + 'B' * 16`. Written in one piece, the secret scan stops them.
6. The same holds for words that the check for forbidden content stops, such as the names of commands that give root rights.

If the test belongs to a file that is only loaded by name, check with `python3 orchestration/test_select.py map <file>` that the [selection](../docs/test-selection.md) finds it.

## What is tested where

The first lines of each file say what it tests. Files are named after the module: `tests/test_quota_view.py` tests `orchestration/quota_view.py`. Longer runs through several parts:

| File | What it goes through |
|---|---|
| `test_install_script.py` | `install.sh` for Linux and macOS, with a false `uname` |
| `test_first_quest.py` | Install, setup and the first card up to its merge, with an invented `claude` |
| `test_demo_mode.py` | The site in demo mode, and that it opens no real file |
| `test_public_boot.py` | The public files alone start and answer |
| `test_macos_paths.py` | The parts that differ on macOS |
