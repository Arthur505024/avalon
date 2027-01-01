# Confirm before deploy

Status: **experimental**

A card can stop after its merge and wait for you before it is deployed. You look at the result and then let it go live, or undo it. This is meant for changes to how something looks, which tests do not judge.

It only matters for a project that has a [`deploy`](settings/projects.md) command. On this page `main` means the project's `default_branch`, whatever its name is.

> You answer on the site. On a local install, [`avalon open`](install.md#good-to-know) signs your browser in. There is no command for the answer, and until you give it the card holds back every other deploy of the project.

## Switch it on

In the contract of the card:

```json
"confirm_before_deploy": true
```

| Value | What happens |
|---|---|
| `true` | The card waits after the tests on `main` have passed |
| `false` | It never waits |
| left out | It waits only if the change touches pages or styles of Avalon's own site: `.html` or `.css` files under `hub-web/`. The merged files decide, not only `allowed_paths` |

For your own projects "left out" therefore means "does not wait".

## What happens

1. The change is merged, and the tests on `main` pass.
2. The card stops at the step `confirm`. It does not run out of time. It shows links that it found in its note and in `done_when`.
3. You answer:
   - **Confirm**: it is deployed.
   - **Reject**: the merge is undone with `git revert`, and the card is parked with your reason. If later changes on `main` conflict with that, the undo is stopped: the reason says `REVERT FAILED` with the files, and **the change stays on `main`**.

An answer counts for one merge. If the card is undone and merged again, it waits for a new answer.

While a card waits here, its change is already on `main`. Another deploy would publish it too. So other cards of the same project are built, tested and merged as usual, but wait before their deploy with `an unconfirmed visual change is on main`. They hold no slot meanwhile ([Blocked cards](blocked-queue.md)).

They wait in the same way while a rejected change could not be undone. That ends when a commit undoes the merge (with git's line `This reverts commit <merge>`), when the card is merged again, when you confirm that merge after all, or when the card is closed.

## For developers of Avalon

Merging a page change does not change the running site. It becomes visible when deployment
restarts the web server, because any restart loads the pages from the code folder.

### Restart after a change of the engine

The site also keeps engine files in memory. When `main` has another version of one, the scheduler restarts the site once (`orchestration/site_restart.py`). It waits until no card is between merge and deploy, no change waits for your answer, the main checkout has no uncommitted changes (`backlog/tasks.json` and untracked files do not count), and the site runs no job. It uses the deploy script and a
test slot, and in the meantime no card merges or deploys. If the site does not come back, the merges since the last good deploy are undone. The result is a line `site-restart` or `site-restart-failed` in `<state>/scheduler-actions.jsonl`. `scheduler.off` stops this too.

### The answer over HTTP

`POST /api/quest-confirm` takes `quest`, `answer` (`confirm` or `reject`) and optionally `reason`, up to 500 characters. It needs a signed-in session, the site's own origin and the header `X-Avalon: 1`.

| Status | Meaning |
|---|---|
| 202 | Recorded. The scheduler acts at its next tick |
| 400 | The request is not complete |
| 403 | Not signed in, or another origin |
| 409 | The card does not wait for this answer, or the scheduler is just changing it |
