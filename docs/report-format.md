# Report format

Status: **experimental**

A card of the kind [`report`](quest-kinds.md#the-report-pipeline) writes a text instead of changing code. So that nobody has to believe it, every quotation and every number in it carries a mark, and a program checks them.

## The marks

| Mark | Example | What is checked |
|---|---|---|
| `{cite:<text>}` | `{cite:Section 4.1}` | The text must be in a file under `references/` of the project (`.txt`, `.md`, `.tex` or `.rst`), as whole words. Capitals and spaces do not matter |
| `{num:<value>\|<script>#<key>}` | `{num:0.42\|scripts/fit.py#rmse}` | The script is run again. Its output must contain the key with that value, rounded to the digits you wrote |

A script prints its values as one JSON object, `{"rmse": 0.4213}`, or as lines `key=value` or `key: value`. `.py` files run with Python, everything else as a program. Each script runs once, in the project's folder.

**A number without a mark is an error.** These do not count: numbers inside the marks and inside `code`, and the numbering of headings and lists at the start of a line.

## An example

```text
## 2. Result

The error falls to {num:0.42|scripts/fit.py#rmse}, as expected from {cite:Equation (3.2)}.
```

## What it reports

| Message | Meaning |
|---|---|
| `citation not found in references/: …` | The quoted text is in none of the files |
| `number 17 has no script marker` | A bare number |
| `number … names no script and output key` | The mark is not complete |
| `number …: script … not in the repo` | Wrong path |
| `number …: re-running … failed (…)` | The script ended with an error, or no [test slot](test-slot.md) was free |
| `number …: … printed no <key>` | The key is not in the output |
| `number …: re-running … gives …` | The value is another one |

With an error the report goes back to the writer, with the list.

In the pipeline, the checker and the scripts run in the [test sandbox](security-model.md#the-test-sandbox-linux): the project folder is read-only, so scripts write below `$TMPDIR`.
Without a working `bwrap` they run as your user, without a sandbox. The checker itself only reads files and does not use the network.

The code is `check_report(report_text, project_repo)` in `orchestration/steps/report_check.py`. It returns the list of errors; an empty list means that the report passes.
