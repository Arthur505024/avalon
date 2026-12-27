# Limits

Status: **experimental**, before version 1.0. This page lists what does not work, what is untested, and when you should not use Avalon.

## Do not use it if

- The machine or account holds credentials that a model, or code a model wrote, must not reach. Tests run without a sandbox
  ([Security model](security-model.md)).
- You need a guarantee that certain files are never changed. The scope check is not a wall ([How it works](how-it-works.md#the-scope-check-is-not-a-wall)).
- Your code may not be sent to an AI vendor.
- Your project has no automated tests, or tests you do not trust. A green test run is what lets a change through.
- You want a stable tool for a team now. Settings, commands and file formats still change, and there is no support.
- You want a quick answer or a one-line fix. Your AI tool is faster on its own.

## What has been tested on a new install

One combination: **Linux, Claude Code, one AI tool**. An automated test (`tests/test_first_quest.py`) goes from the install script to the first merge, with a fake
Claude that answers like the real one. No clean machine has done it with a paid model yet. The scheduler, the pipeline and the rescue also run every day on the maintainer's own server, with several
vendors. That server has a setup that a new install does not have.

## Platforms

| | State |
|---|---|
| Linux with systemd | Install, services, commands and cards work |
| Linux without a systemd user session (containers, some WSL) | Works. You start four programs [by hand](install.md#start-by-hand) |
| WSL2 | Expected to behave like Linux, with [less protection](#what-you-may-meet). Not tested |
| macOS | Install, `avalon setup` and read-only cards. **No AI tool can write code there**: there is no sandbox for macOS, and Avalon refuses. Checked on an imitated Mac only |
| Windows | Not supported. Use WSL2 |

## Vendors

| Tool | On a new install |
|---|---|
| Claude Code | Works |
| Gemini, through Antigravity (`agy`) | Counts as ready as soon as it is installed. Not tested from start to end. It builds in Avalon's sandbox; jobs that only read have none |
| Codex | **Does not get any work yet.** `avalon setup` may show it as `ready`, but Avalon then wants a check to pass that depends on a special copy of `bwrap` on the maintainer's server, and on a model call that is switched off on a new install |
| Grok | **Does not get any work yet.** It needs the same model call, and a kernel with Landlock |
| Local models (Ollama) | Text only. They cannot read files or write code |

So Codex alone is not enough today.

## What you may meet

These faults are known and not repaired yet:

- **Chinese text on an English install.** Some messages, logs and prompts are in Traditional Chinese ([Language](#language)).
- **Less protection on WSL2 and on a Mac.** On WSL2 the sandbox does not close the ways to Windows: a job may read your Windows disks and start Windows programs. On a Mac there is no sandbox, so jobs that write code are refused.
- **Stop does not reach everything.** `scheduler.off` starts nothing new, but a build or test that already runs goes on to its end, and the services for the quota, the measurements and the site go on. There is no command that ends the running jobs.
- **One fixed time zone.** Times of day, quiet hours and daily limits use UTC+8, wherever you are.
- **A main branch with another name than `main`** is not seen by the automatic rescue.

## Subscriptions, plans and API keys

- The [quota gate](quota-gate.md) works with subscription windows. A tool that is signed in with only an **API key** has no such window. Avalon then runs
  **one card at a time with no quota check**, and `avalon doctor` reports `ai-tools` as failed although cards start. With an API key every call costs real
  money, and nothing in Avalon caps it.
- There is no limit in money or tokens per day for ordinary cards ([Costs and quota](costs-and-quota.md)).
- Personal subscriptions are for their owner's own work. Read your vendor's terms before you automate anything ([what we read, and when](questions.md#is-this-allowed-by-the-vendors)).

## The board

The website runs on `http://127.0.0.1:8790`, but a local install has **no browser sign-in**, so a browser gets `401`. Use the `avalon` command.
[Demo mode](demo-mode.md) shows the board with sample data. What you would answer on the board, such as a question after a second rejection, cannot be answered on a local install.

On another port than 8790 the site does [not do its background work](install.md#another-port).

## Your own project

- You register it by editing a JSON file. There is no command and no page.
- `P2` and `P3` cards do not start with the shipped settings.
- **Start with the grade `dev`, not `heavy`.** The child cards of a `heavy` card work on your project since December 2026; nobody outside has tried it yet.
- A [goal](settings/goals.md) works on Avalon's own code until you set its `project`.
- A change that fails the tests after its merge is undone, and the automatic rescue [tries the same change again](rescue.md#a-change-that-was-undone) when `main` has another new commit, at most twice.
- **Name your main branch `main`.** The automatic rescue looks only at a branch with this name, and in a project whose main branch has another name it does not put cards back that were parked for failed tests or conflicts.
- The project setting `build` has no effect outside Avalon's own repository. Put build steps in your test script.
- The `test` command must not contain shell syntax such as `&&`. Use a script.
- Work copies contain only files that are in git. Dependencies have to be installed by the test script.
- The commits that Avalon makes in your repository only name the files, for example `Edit cart.py (+1 -0)`. The card is not mentioned.
- The prompt tells the builder to run `tests/run.sh`, which is Avalon's own test script, and gives it two contradicting rules about committing. The card still works, because Avalon commits what is left and runs your test command itself.
- Avalon understands the output of Python's `unittest`. With other test tools it only sees the exit code. It then cannot tell a flaky test, or one that
  was already broken, from a failure that the card caused, and undoes the merge in all three cases.
- The protection against deleted tests reads `tests/*.py`. For other languages it only sees whole files deleted under `tests/`.
- Two checks made for Avalon's own code also apply to yours. Adding a path such as `/home/<name>/…` to a `.py` or `.sh` file sends
  the card back to the builder, and parks it if the path stays. Changes to files such as `AGENTS.md`, `CLAUDE.md` or anything under `.claude/` outside the contract
  are refused.
- Only secrets of a known form are found in a change. A short password passes ([Security model](security-model.md#secrets-in-your-code)).
- GitHub, GitLab and other platforms: Avalon can push a branch and notice when it is merged. It does not open pull requests.
- The [client kit](client-kit.md) (opening cards from Claude Code, Codex or Gemini) always uses the project `core`, which is Avalon's own code. Use
  `avalon apply` for your projects.

## Language

You choose the interface language and the working language. The switch is not complete:

- Prompts follow the [working language](settings/language.md). For `zh-CN` and `ja` only the build instructions are translated; the rest of the prompt is in Traditional Chinese and in English. One fixed marker,
  `白話原因`, stands in every review prompt. The prompt that splits a `heavy` card, and the texts of some cards that Avalon writes itself, are in Traditional Chinese whatever you choose.
- Some messages of the command line, on the board and in the logs are in Traditional Chinese, for example refusals by `dispatch`, the output of `rescue.py status`, and the finding that a card
  [added a fixed path](troubleshooting.md#also-worth-knowing).
- Many times are shown in Taipei time (UTC+8), and quiet hours and daily limits use it.

## Settings and updates

- Scheduler settings are in `orchestration/scheduler.json`, inside the installed code. Changing the file blocks `avalon update` until you
  restore it.
- `avalon update` needs published releases. There are none yet.
- `avalon uninstall` keeps your settings and state, but **removes the list of cards**, because it lies in the code folder.
- Before 1.0, settings and formats can change between versions.

## What is experimental

Everything marked `experimental` at the top of its page. That is most of it: install, setup, doctor, the pipeline, goals, the rule simulator, the client kit,
and the confirm step before a deploy.

Not built yet: permission modes, browser sign-in for local installs, a macOS sandbox, a Homebrew package, pull request adapters, and sign-in and roles for
teams.
