# Spend origins

Status: **experimental**

**Rule: no model is called without a recorded reason.** If you install Avalon, open no card and switch nothing on, no model is called.

Before each call, Avalon asks: which card, which person or which automation wants this? The answer is written to a log. A call without a valid answer is refused.

## What counts as a reason

| Reason (`why.kind`) | When |
|---|---|
| `quest` | The call belongs to a card, or to another recorded request |
| `job` | Another job made the call. It has that job's reason |
| `console` | A person pressed a button on the site |
| `conversation` | An AI tool that a person is talking to right now asked for help |
| `automation` | A background job that you switched on, below its weekly limit |
| `local` | A model on this machine. Free, but recorded |

Anything else is `none`, and the call is refused. So is a call that would use one person's personal subscription for someone else ([Use with a team](team-use.md)).

Reading your quota is not a model call. Avalon runs `claude -p /usage`, which is built into Claude Code. If that fails, there is a second way that costs a few tokens. It belongs to the automation `usage`, which is off.

## See what was called

```sh
tail -n 3 ~/.local/share/avalon/state/spend-origins.jsonl
```

One line for each call, sent or refused:

| Key | What it is |
|---|---|
| `ts`, `caller`, `to` | When, which program asked, and which vendor |
| `why` | The reason: `kind`, and the card, the automation or the tool |
| `who` | Person and role |
| `account` | Vendor, account name and plan. Never a credential |
| `data` | The project |
| `valid`, `reason` | Whether the reason counts, and if not, why |
| `mode`, `allowed` | The mode, and whether the call was sent |
| `unit`, `job_id` | The system service, and the job |

For the calls that did not come from a card, by week and with their price at API rates:

```sh
python3 ~/.local/share/avalon/core/orchestration/spend_origin.py report --days 28
```

## Settings

`<settings>/spend-origins.json`. The file does not exist on a new install, which means: every automation is off, and calls without a reason are refused. Create it only to change that. It needs at least `mode` and
`automations`:

```json
{
  "mode": "enforce",
  "accounts": [{"vendor": "claude", "id": "my-plan", "plan": "personal", "person": "owner"}],
  "automations": [{"id": "usage", "on": true, "weekly_calls": 50}]
}
```

| Key | Default | What it does |
|---|---|---|
| `mode` | `enforce` | `enforce` refuses a call without a reason. `record` sends it and only writes it down. Do not use `record` unless you know why |
| `owner` | `owner` | Name of the owner in the log |
| `automations[].id` | | Which automation, see below |
| `automations[].on` | `false` | Whether it may call a model |
| `automations[].weekly_calls` | | The most calls in 7 days |
| `automations[].by` | the owner | Who switched it on |
| `automations[].units`, `automations[].callers` | | System services, and names of programs, that belong to this automation. Needed only if it is started without `AVALON_AUTOMATION=<id>` |
| `accounts[].vendor`, `accounts[].id` | | The vendor, and any name for the account |
| `accounts[].plan` | `personal` | `personal`, `team` or `api` |
| `accounts[].person` | the owner | For a personal plan: whose it is |

A file that is there but broken (not valid JSON, or a value or field that is not allowed) is never rewritten. Until you fix it, every automation is off and calls without a reason are refused; cards and conversations go on. Each refusal names the file and what is wrong, and a warning is logged once a day, also as a line with `warning` in `spend-origins.jsonl`, so it is kept when a program hides error messages. `schema_check.py`, run by hand, does not check this file.

## The automations

On a new install only `usage` has a program and a service that could use it. The other names belong to services of the maintainer's own server: `improve`, `jev-review`, `drive`, `heal`, `catalogue`, `verify`, `exam`,
`night`, `reboot`, `tidy` and `scheduler`.

`verify` is the exception that you may notice: the check that Codex and Grok must pass before they get work is a model call of this automation. It is off, so these tools stay without work ([Limits](limits.md#vendors)).

There is no weekly limit for cards. A [goal](settings/goals.md) has one.
