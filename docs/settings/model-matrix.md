# Model matrix

Status: **stable**

The matrix says which model builds which grade of card. It has one cell for each grade and vendor. A new install works without any change. The roles in it take effect
once `avalon setup` has fetched the [list of models](#first-get-the-list-of-models).

A cell can come from three layers. A later layer wins:

| Layer | File | Written by |
|---|---|---|
| shipped | `orchestration/model-matrix.json`, in the code | A release |
| tuned | `<settings>/model-matrix.tuned.json` | Avalon, while [Auto](#auto) is on |
| mine | `<settings>/model-matrix.mine.json` | You |

## How a card gets its model

1. A model that you named on the card itself wins (`crew` together with `crew_by`, see [Command line](../cli.md#every-field-of-a-card)).
2. Otherwise Avalon starts with the default vendor of the grade, `crew_default` in [`scheduler.json`](scheduler.md). As shipped that is Claude: Sonnet for
   `simple`, Opus for `dev` and `heavy`.
3. If you switched that vendor off for the grade, the next vendor with a value in the row is used, in the order of `ladder.vendors`.
4. If the vendor is not installed or not signed in, a connected tool takes over ([One tool is enough](../setup.md#one-tool-is-enough)).
5. If its quota is too low, another vendor may build instead, with the model of its cell in the same row. A vendor that is switched off for the grade is not used ([Quota gate](../quota-gate.md#another-vendor-builds-instead)).

The matrix decides who **builds**. The reviewer is chosen by its own rule ([Rules](rules.md#how-the-reviewer-is-chosen)). If you wrote cells for a vendor in the mine layer, a
review by that vendor uses only the models you wrote.

## First: get the list of models

The matrix needs two files in the state folder. You normally do nothing for them:

| File | What it holds | Who writes it |
|---|---|---|
| `model-roster.json` | The models your own tools offer. Needed to choose an exact model | The usage service, every 10 minutes. It asks no model |
| `model-catalogue.json` | The public list of models and prices from models.dev. A role such as `strongest` needs it | `avalon setup` fetches it once and says so. After that the usage service fetches it once a day, after a failure at most once an hour; the old list stays until then |

Nothing is fetched from models.dev before you ran setup or the first command below. By hand, for example when a vendor has just released a model or when you installed without the services:

```sh
cd ~/.local/share/avalon/core
python3 orchestration/model_catalogue.py refresh    # one request to models.dev, writes model-catalogue.json
python3 orchestration/model_roster.py tick          # looks at your own tools, writes model-roster.json
python3 orchestration/model_catalogue.py show       # the result, for each vendor
```

Without the public list, you can choose any model that your own tools list, here and on the Models page, but roles do not work yet: `set` saves a role and says that it is not used yet and why, and nothing changes until then: your
earlier choice for that cell stays in use (the file keeps it as `meanwhile`), also when it was `null`. Without an earlier choice the card is built with `crew_default` of
[`scheduler.json`](scheduler.md), or with the usual model of a connected tool when that vendor is not connected. Without the list of your own tools, `set` refuses an exact model and says that the list is missing.

A note such as `codex has no model for role strong` means that this vendor's models are not in the lists. That cell is not used.

## Show and change the matrix

```sh
cd ~/.local/share/avalon/core
python3 orchestration/model_matrix.py show                              # every cell, its layer and today's model
python3 orchestration/model_matrix.py set dev claude strongest          # a role
python3 orchestration/model_matrix.py set dev claude model:claude-opus-5-6     # one exact model
python3 orchestration/model_matrix.py set simple codex none             # never use Codex for simple cards
python3 orchestration/model_matrix.py clear dev claude                  # back to the layer below
python3 orchestration/model_matrix.py reset                             # remove all your cells
```

`set` also takes `--effort`. Every change is a commit in the settings repository. The Models page on the site does the same.

## Mine

`<settings>/model-matrix.mine.json` · schema: [`model-matrix-mine.json`](../../orchestration/schemas/model-matrix-mine.json)

```json
{
  "grades": {
    "dev": {
      "claude": {"role": "strongest", "effort": null},
      "codex": {"model": "example-model-1.0", "effort": "high"}
    },
    "simple": {"codex": null}
  }
}
```

| Field | Type | What it means |
|---|---|---|
| `grades` | object | One entry for each grade: `simple`, `dev` and `heavy` for cards; `long` and `design` for other jobs |
| `grades.<grade>.<vendor>` | object or `null` | `null` switches the vendor off for this grade. A vendor you leave out keeps the value of the layer below |
| `…<vendor>.role` | `strongest`, `strong`, `mid`, `fast` | A place in the vendor's list of models. It follows new releases. Write either `role` or `model` |
| `…<vendor>.model` | text | One model. A name with a version is a pin and does not follow new releases. A name without a version, such as `opus`, is an alias: the vendor's tool decides which version runs |
| `…<vendor>.effort` | text or `null` | How hard the model thinks, for example `low`, `medium`, `high`. It must be one that the vendor supports; without the public list only the usual names are checked. `null` leaves it to the tool. Codex has no such option and ignores it |

Vendor ids: `claude`, `agclaude` (Claude through Antigravity), `codex`, `gemini`, `grok`, `local`.

A name that the vendor does not list is refused, both on the command line and on the site.

## Auto

`<settings>/model-matrix.auto.json` · schema: [`model-matrix-auto.json`](../../orchestration/schemas/model-matrix-auto.json)

```json
{"auto": false, "goal": "balanced"}
```

| Field | Type | Default | What it means |
|---|---|---|---|
| `auto` | true or false | `false` | Avalon may fill cells that you did not set, from review results |
| `goal` | `quality`, `balanced`, `saver` | `balanced` | What it aims for: the best result, a balance, or the least quota |

**On a new install Auto has no effect by itself.** The program that calculates the cells is `orchestration/tune.py`. The installer does not schedule it. Run it by hand, or from your own timer.

When you switch Auto off, the cells it wrote no longer count.

## Tuned

`<settings>/model-matrix.tuned.json` · schema: [`model-matrix-tuned.json`](../../orchestration/schemas/model-matrix-tuned.json)

Written by Auto. Each run replaces the whole file. Do not edit it.

| Field | Type | What it means |
|---|---|---|
| `source` | `auto` | Who wrote it |
| `goal` | `quality`, `balanced`, `saver` | The goal at that time |
| `grades`, `…<vendor>.role`, `…<vendor>.model`, `…<vendor>.effort` | object | The same shape as in the mine layer |

## Switch the matrix off

Create an empty file `model-matrix.off` in the state folder. Every card then uses `crew_default`.

## For developers: versions on the Models page

`GET /api/quest-matrix` returns, for each vendor, two lists besides the cells:

| Key | What it holds |
|---|---|
| `aliases` | For each alias, the version, model and time of its last run that asked for that alias, or `null`. It comes from what the tool reported, never from the model catalogue |
| `versions` | Exact names that can be pinned, newest first, at most two versions of each family: `{"id", "alias", "version", "effort"}` |
