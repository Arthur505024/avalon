# Terminal recordings: script

> **SIMULATED.** A fake model answered instead of Claude Code. The commands ran for real on a fresh install made from the public tree
> (base commit 750152b3, 2026-12-24) and the output is what they printed. Typing speed and pauses are made up, and the waiting between ticks of the scheduler is cut.
> Both recordings say this in their first line. Do not publish them without that line. Record again with the real tool when one paid run has been made.

Two files in this folder, asciicast version 2: `demo-card.cast` (60 seconds) and `removed-test.cast` (32 seconds). Play one with `asciinema play demo-card.cast`.

**Which one to show first:** `removed-test.cast`. The demo card proves that the install works. The removed test shows why someone would want it.

## 1. The demo card, 60 seconds

| Seconds | Type | What appears | Say, if you add a voice or a caption |
|---|---|---|---|
| 0-4 | | the two comment lines: simulated model, waiting is cut | |
| 4-12 | `avalon setup --yes --demo \| grep -A 2 "Step 5/5"` | `Step 5/5  First card`, `sample project: ~/.local/share/avalon/state/sample-project`, `created: 7627b19c0394abdd` | Setup makes a small project and queues one card. |
| 12-28 | `avalon get quests`, four times | the same card in step `build`, `test`, `review`, `verify` | One step per tick of the scheduler. Only build and review use a model. |
| 28-35 | `avalon get quests` | `7627b19c  P1        closed  done  Demo: add a one-line welcome note to the README` | Verify runs the tests again, on the merged result. |
| 35-44 | `git -C ~/.local/share/avalon/state/sample-project log --oneline --graph` | one merge, one commit | Ordinary Git. Nothing to export. |
| 44-51 | `tail -n 2 ~/.local/share/avalon/state/sample-project/README.md` | `Welcome: this install works.` | |
| 51-60 | `wc -l < ~/.local/share/avalon/state/spend-origins.jsonl` | `2` | Every model call is on record: one build, one review. |

`setup` prints about 51 lines. The `grep` keeps the recording readable.

## 2. A removed test is sent back, 32 seconds

The fake builder was told by a script to fix a discount and delete a test that was in the way. The project is a small Python package, `shop`.

| Seconds | Type | What appears |
|---|---|---|
| 0-3 | | the comment line: simulated model, a fake builder that removes a test on purpose |
| 3-10 | `git -C ~/shop show 0136d28 --format=%s -- tests/test_cart.py \| grep '^[-+]'` | the first round: `-    def test_empty(self):` |
| 10-23 | `avalon -o wide get events --quest c34f1084 \| sed '1d; s/^[^T]*T//; s/+0000 *[0-9a-f]*//; s/ *-$//'` (the `sed` only drops the header, the date, the card number and an empty last column) | the log; third line: `14:30:17  retry    build   round 2: tests removed without contract permission (removes…` |
| 23-32 | `git -C ~/shop show 136f675 --format=%s -- tests/test_cart.py \| grep '^[-+]'` | the second round: `test_empty` is back, `test_discount` is new |

The check knows Python tests in `tests/` only. Say so in the caption.

## How it was made

1. `install.sh --no-services --port 8795` from the public tree into a temporary home folder.
2. `claude` on the path is a script that answers `--version`, `auth status` and `-p /usage` like the real tool, writes one line in a build and prints `VERDICT: ACCEPT` in a review.
3. The scheduler was started by hand every few seconds instead of once a minute: `orchestration/scheduler.py tick`.
4. Two changes to the shipped set-up: the CPU and memory pressure limits were raised, because the machine was busy; and a small wrapper around `bwrap` put the temporary home folder back, because it lay under `/tmp`.
5. A small script turned the recorded output into the two files. They were checked as JSON lines, but **not** played in asciinema yet.

## To record the real thing

One paid run: two calls, one with a small and one with a larger model. On a clean machine:

```sh
asciinema rec --idle-time-limit 2 demo-card.cast
avalon setup --demo
watch -n 20 avalon get quests          # about ten minutes; the idle limit shortens it
git -C ~/.local/share/avalon/state/sample-project log --oneline --graph
```

Then remove the word SIMULATED from the first line, and only then.
