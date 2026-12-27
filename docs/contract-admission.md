# Contract admission

Status: **experimental**

When you open a card, Avalon checks its contract. A mistake in the list of files costs a build and a review if it is found late. Here it costs nothing.

The same checks run for `avalon plan` and `avalon apply`, for the [API](api/README.md), and for the older script `requests.py`.

## What is refused

| Problem | What the message says | What to do |
|---|---|---|
| **A large folder.** `allowed_paths` names a folder with more than 10 files in git, or a Python package with more than 20 | `… is a whole directory with N tracked files`, and five files you probably mean | List the files. If the card really needs the folder, add `wide_scope_why` with one line |
| **A path that cannot exist.** It is not in git, and the folder it should be in does not exist | `not a tracked file and …/ does not exist` | Correct the path. A new file in an existing folder is fine. For a new folder, name the folder itself |
| **A path that is not plain** | `must be a non-empty list of plain relative paths` | No `..`, `./`, `//`, `*`, `?` or `[ ]`, not absolute, not the whole repository |
| **A brief that breaks a rule** | The field, and the rule | [Every field of a card](cli.md#every-field-of-a-card) |
| **A model without a reason** | `crew needs crew_by` | Say who asked for this model, or leave out both |
| An unknown project, goal or milestone, a time limit without a reason, an action after the merge that is not allowed | The field | |

If the project's folder is not a readable git repository, the first two checks are left out.

## What is only told

| | Meaning |
|---|---|
| `related_tests` | Test files that import a module in `allowed_paths`, or that name another file listed there, such as a settings file or a page. Avalon finds them for Python code in its own repository layout |
| `would_wait_for` | Other cards that touch the same files. Yours will wait until they are done |
| `warnings` | Checks that could not run |

`avalon plan` does not show these. They are in the output of `requests.py submit`.

## Tests that belong to the change

A change to a module often needs a small change in a test that you did not list. So a card may also **edit** its `related_tests`, although they are not in `allowed_paths`. It may not delete them or mark tests as skipped. Then it goes back to
the builder.

If `allowed_paths` changes later, Avalon works the list out again. Cards from the API never have it.

## Which cards are not checked

Cards that Avalon writes itself: the child cards of a mothership, and cards from its own repair and improvement jobs. Their contracts are checked by the program that writes them.

## Later: the scope check

Admission looks at what you allow. After each build, the [scope check](how-it-works.md#the-scope-check-is-not-a-wall) looks at what was really changed. Read there how far that protects you: a card that leaves its scope for the first
time is not stopped. It also looks for [secrets](security-model.md#secrets-in-your-code) in the lines the card adds. One hit parks the card.
