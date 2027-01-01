# Automatic rescue

Status: **experimental**

When a card is parked for a reason that can pass by itself, the scheduler puts it back to work. It decides by fixed rules and calls no model to decide. The retry itself runs builds or reviews, which use quota.

## What is rescued

| The card was parked because | It goes on when |
|---|---|
| Tests failed, on the branch or after the merge | `main` has new commits that the card's branch does not have |
| A merge conflicted | The same |
| Something ran out of time, or a reviewer gave no answer twice | 15 minutes have passed |
| The merge is fine, but its deploy did not finish ([below](#a-merged-card-whose-deploy-did-not-finish)) | 15 minutes have passed |
| No vendor had quota | The vendors it needs have quota again, in a reading made after it was parked |

On this page `main` means the project's [`default_branch`](settings/projects.md), whatever its name is. With the integration mode `remote_branch` it is that branch of the remote, as last fetched. While the project is missing from the settings, that branch is not known: nothing is merged, and a resume by hand is refused.

`main` is merged into the branch first. The card then goes on from `scope`: checks, tests, review. After an unfinished deploy it goes on from `deploy`.

## What is never rescued

- A card that left its scope for the second time, or touched a locked file
- A second rejection by the reviewer
- A crash
- A deploy that failed with exit code 1, or whose tests before the deploy really failed
- A change that was undone after its deploy failed
- A card that a person paused, that is closed, or that waits for your answer

These wait for you: [Resume a parked card](manual-resume.md).

## A change that was undone

When the tests fail after a merge, Avalon undoes the merge and parks the card. The undo is itself a new commit on `main`, but it does not count. The card waits until `main` has **another** new commit. Then the change is put
back on the branch, checked, tested and reviewed, and merged once more. **If the new commit did not repair the cause, it fails again.** Your branch can break and recover up to three times before the card stays parked.

To stop this for one card, close it with `avalon delete quest ID --reason "…"`. To stop it for all, use `rescue.off`.

## A merged card whose deploy did not finish

The branch and the work copy are gone after a merge, so such a card cannot be built or checked again. Rescue starts it again at `deploy` when the merge is still on `main` and one of these happened:

- the deploy ran out of time, its process disappeared, or it stopped before it restarted anything (exit code 3);
- the tests before the deploy ran out of time, or their process disappeared.

## Limits

| Limit | Value |
|---|---|
| Rescues of one card | 2 |
| Rescues in a day, all cards together | 6. The day changes at midnight in Taipei (UTC+8) |
| The first 120 characters of the reason are the same as before the last rescue | Not rescued again, except for quota. The message about an undone merge often names a commit, so it differs each time |
| Three rescued cards parked again within an hour | Rescue stops for 6 hours |
| All slots taken | The card waits for a free slot |
| [Quiet hours](settings/environments.md#quiet-hours) | No rescue |

These numbers are in the code (`orchestration/rescue.py`), not in a settings file.

If one card cannot be read, or git does not answer in time, only that card is left out in this tick (`rescue-wait`).

## See and switch it off

```sh
avalon get events --action rescue,rescue-skip,rescue-wait --since 1d
python3 ~/.local/share/avalon/core/orchestration/rescue.py status        # each parked card, and what rescue thinks of it
touch ~/.local/share/avalon/state/rescue.off                             # switch it off; delete the file to switch it on
```

The first line of `rescue.py status` says how many of today's rescues are used, for example `2/6`.

## What the builder is told

After a resume or a rescue that leads to a new build, the prompt contains:

- the reason you gave with `--why`, in full, under the heading "instructions from the rescuer";
- the points of the **latest** review that are still open. Points that a later review no longer lists count as solved and are left out;
- the text of the last failure.

They are used for one build. If that build stops for quota or runs out of time for the first time, they are kept for its repetition. The next resume replaces your reason. A resume to a step that does not build carries none of this.
