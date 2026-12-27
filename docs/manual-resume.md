# Resume a parked card

Status: **experimental**

A parked card has stopped and gave its slot free. Its branch and its work copy are kept. First find out why it stopped, remove the cause, then start it again.

```sh
avalon describe quest ID                                     # why it stopped
avalon logs ID --fail                                        # which tests failed
avalon resume ID STEP --cause CODE --why "what you changed"
```

A few causes repair themselves: see [Automatic rescue](rescue.md).

## Which step

| Step | Use it when |
|---|---|
| `build` | The code must change. The builder goes on in the same work copy and gets your `--why` as an instruction |
| `scope` | The code is fine, and the cause was outside, for example a broken test database. Runs the checks, the tests and the review again, without a build. If they fail, the next round builds, and also gets your `--why` |
| `review`, `merge`, `verify` | Only when you know that everything before is still right. Avalon goes back to `scope` by itself if the branch does not change exactly the files that the last scope check saw |

`test` is refused. Use `scope`.

A card that was merged and then undone needs nothing special. On `build` or `scope`, Avalon puts its change back on the branch. If that conflicts, the builder gets the conflict to solve.

A card that is merged and only [did not finish its deploy](rescue.md#a-merged-card-whose-deploy-did-not-finish) goes on at `deploy`, also if you say `build` or `scope`.

## Which cause

The code is recorded and counted. It does not change what happens, with one exception.

| Code | Use it when |
|---|---|
| `flaky_check` | A test failed by chance |
| `quota_window` | It stopped for quota, and the window has been reset |
| `main_moved` | The main branch has the repair, or caused a conflict. **`main` is first merged into the card's branch.** If that conflicts, the card stays parked |
| `wrong_contract` | The contract was wrong and you corrected it |
| `owner_request` | You want it to go on |
| `sandbox_artifact` | A file that only exists inside the sandbox got the card rejected |
| `stale_pause_after_merge` | It was still paused although the card before it is merged |
| `other` | Anything else. Needs `--why` |

## Options

| Option | What it does |
|---|---|
| `--why "…"` | What you found and what should be done. On `build` and `scope` the builder reads it, once, in full |
| `--fresh` | Starts to count rounds again from 1, and allows the ladder to be climbed again |

If all slots are taken, the command is refused with `live slots full`. Wait, or use the script behind the command, which has two more options:

```sh
cd ~/.local/share/avalon/core
python3 orchestration/rescue.py resume ID STEP --cause CODE --why "…" --force     # ignores the slot limit
python3 orchestration/rescue.py resume ID STEP --cause CODE --actor NAME          # says who did it
```

## When it is refused

| Message | Meaning |
|---|---|
| `is still running` | A job of this card is alive. Wait |
| `waits for the owner` | It wants an answer, not a resume: [Card actions](quest-actions.md) |
| `is closed; reopen it before resuming` | The card is finished or cancelled. Open it again first |
| `the branch … has no changes against main` | There is nothing to review or merge. Use `build` or `scope` |
| `scheduler lock busy` | A tick took more than two minutes. Try again |
| `no quest state for` | The card has never started. It is waiting in the queue: `avalon get blocked` |

## Builds that run out of time

The first time a build runs into its [time limit](settings/scheduler.md#rounds-sizes-and-time-limits), it is started again in the same round and the same work copy, with half as much time again. After that, running out of time counts as a failed round.

## The weekly report

Once a week Avalon writes how often cards were resumed by hand and why, into `docs/reports/interventions-<week>.md` in the code folder. To see it now:

```sh
python3 ~/.local/share/avalon/core/orchestration/rescue.py interventions
```

When the same cause at the same step was repaired by hand twice within 14 days, Avalon notes it as a candidate for a new [rule](settings/rules.md#who-approves-a-rule-change). Nothing changes by itself.
