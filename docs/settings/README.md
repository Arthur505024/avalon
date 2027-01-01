# Settings

Status: **experimental**, except where a page says `stable`.

A new install works without any change here. This page tells you which file holds what, how to change it safely, and what happens
when a file is wrong.

## The three places

| Place | What is in it | Survives an update |
|---|---|---|
| Settings repository, `~/.config/avalon/private/settings/` | Your decisions: projects, languages, plans, model choices, quiet hours, automations | Yes |
| Code folder, `~/.local/share/avalon/core/orchestration/scheduler.json` | How many cards run, time limits, quota floors ([Scheduler](scheduler.md)) | It blocks `avalon update` while it is changed |
| `~/.config/avalon/*.json` | Where folders are, and a few answers for single commands | Yes |

The settings repository is a local git repository without a remote. When Avalon changes a file there, it makes a commit that says who and why. When you
edit a file by hand, commit it yourself. Avalon never sends the repository anywhere.

The location comes from the key `PRIVATE` in `~/.config/avalon/paths.json`. In these pages `<settings>` stands for the folder
`~/.config/avalon/private/settings`, and `<state>` for the state folder, `~/.local/share/avalon/state`.

## The files

### In the settings repository

| File | What it decides | Written by | Page | Status |
|---|---|---|---|---|
| `projects.json` | Your repositories, their test commands, and the two languages | You, `avalon setup` | [Projects](projects.md), [Languages](language.md) | stable; the languages are experimental |
| `plans.json` | The subscription you pay for at each vendor. Used for estimates only | You | [Plans](plans.md) | stable |
| `environments.json` | A daily window without new work; other system accounts that run cards | You | [Environments](environments.md) | experimental |
| `model-matrix.mine.json` | Which model does which grade of work | You, the Models page | [Model matrix](model-matrix.md) | stable |
| `model-matrix.auto.json` | Whether Avalon may tune the model choice, and toward what | You, the Models page | [Model matrix](model-matrix.md#auto) | stable |
| `model-matrix.tuned.json` | The choices Avalon tuned | Avalon | [Model matrix](model-matrix.md#tuned) | stable |
| `model-tuning.json` | What Avalon learned about models from its own results | Avalon | [Model tuning](model-tuning.md) | experimental |
| `spend-origins.json` | Which automations may call a model, and how often | You | [Spend origins](../spend-origins.md) | experimental |
| `api.json` | Which HTTP endpoints are switched on | `api_tokens.py switch` | [API](../api/README.md#on-and-off) | stable |
| `rule-settings.json` | Who approves a proposed rule change | The Rules page | [Rules](rules.md#who-approves-a-rule-change) | experimental |
| `rule-proposals.json`, `rules-engine.json` | Proposed and applied rule changes | Avalon | [Rules](rules.md) | experimental |
| `../goals/<id>/` | One folder for each goal | `goals.py`, the API, the site | [Goals](goals.md) | experimental |

### In `~/.config/avalon/`

| File | What it holds | Default |
|---|---|---|
| `paths.json` | Folder locations and the edition. Every key is described in [Install](../install.md#pathsjson) | Written by `install.sh` |
| `doctor.json` | `{"front_login": true}` says that a sign-in protects the site ([Doctor](../doctor.md#declare-a-sign-in-in-front-of-the-site)) | No file |
| `update.json` | `{"auto_patch": true}` allows automatic patch updates ([Update](../update.md#automatic-patch-updates)) | No file, which means off |
| `api-token` | The token of the [client kit](../client-kit.md) | No file |

### Switches in the state folder

An empty file with one of these names switches a part off. Remove the file to switch it on again.

| File | Effect |
|---|---|
| `scheduler.off` | The scheduler does nothing. A build or test that already runs goes on to its end, and nothing follows it |
| `rescue.off` | Parked cards are not put back to work automatically |
| `model-matrix.off` | The [model matrix](model-matrix.md) is ignored. Cards use `crew_default` from `scheduler.json` |
| `claude-sandbox.off` | Builds by Claude run **without a sandbox**. Other tools keep theirs. Do not use it |

## How a value is found

1. Avalon reads the file in the settings repository.
2. For `plans.json`, `projects.json` and `environments.json`, a key that is missing in your copy is filled in from the version that came with the
   code. Your own values always win, including lists and `null`. The file on disk is not changed, and each filled key is
   written to the log once.
3. If your file is not valid (a typo in the JSON, an unknown field), Avalon goes on with the last valid version that was committed, and logs one warning
   per file and day that names the file and the place. **The scheduler does not stop, but your last edit is not in force.** Without a valid
   commit it uses the version that came with the code.

`avalon setup` does not save while `projects.json` is not valid: it says what to correct and leaves the file as it is. When anything else saves over an invalid
file, your text is kept next to it as `<name>.invalid`; one kept earlier is renamed to `<name>.invalid.1` and so on.
On an old system or file system that can neither exchange two files in one step nor make hard links, a save by your editor in the same few milliseconds may be lost.

If a project is missing from `projects.json`, its running cards wait, and new ones are parked as `unknown project`. Both go on by themselves once the
project is there again, also in quiet hours; parked cards not while `rescue.off` exists.

The three files of step 2 are copied into the settings repository the first time one of them is read.

## Change a file by hand

The folder exists after `avalon setup`. If you skipped the setup, the first command that changes a setting creates it.

```sh
cd ~/.config/avalon/private
nano settings/projects.json
python3 ~/.local/share/avalon/core/orchestration/schema_check.py      # every line must start with ok
git commit -am "Say what you changed and why"
```

The next tick uses the new values. No restart is needed.

`schema_check.py` checks the files that have a schema: projects, plans, environments, the three matrix files and model tuning. Each error names the field,
what is wrong, and what to write instead. Keys that start with `_`, such as `_note`, are comments, and programs ignore them.

Do not put secrets in these files. A file that Avalon writes itself is scanned for secrets first; a file you edit by hand is not.

## Who may change what

| | Who |
|---|---|
| The core rules: the sandbox, forbidden content, the scope check and the review floor | Nobody, through settings. They are part of the code |
| Values that came with the code | A new release |
| Your values | You, by editing the file or on the site |
| Tuned values | Avalon, from its own results. Each change is a commit you can revert. On a new install nothing runs the tuning by itself ([Model matrix](model-matrix.md#auto)) |

## For developers

- Each JSON file has a schema in [`orchestration/schemas/`](../../orchestration/schemas/), a subset of JSON Schema draft 2020-12. The schema is the authority
  for types. A test keeps the field tables on these pages equal to the schemas.
- Read and write through `orchestration/config_store.py`. It checks the schema, scans for secrets, writes the file in one step and commits it. If the
  commit fails, the file goes back to what it was.
- Tracing and metrics are configured in `orchestration/observability.json`. Both are off. See [Tracing](../tracing.md).
