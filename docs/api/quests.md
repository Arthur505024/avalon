# API: cards

Status: **stable**

Open a card, follow it, list the board, and see what waits for the owner. The API calls a card a *quest*. Switches, tokens and errors: [HTTP API](README.md).

## Open a card

`POST /api/v1/quests` · scope `quests:create`

```json
{
  "request_id": "shop-discount-once",
  "project": "shop",
  "title": "Apply the discount once",
  "priority": "P1",
  "grade": "simple",
  "note": "total([100], 0.1) returns 81.0. It must return 90.0.",
  "brief": {
    "what": "Fix the cart total so a discount is applied once.",
    "why": "Customers with a discount are charged too little.",
    "steps": ["Fix the calculation.", "Add a test for a discount.", "Run the tests."],
    "scope": "Only the cart calculation and its test.",
    "see": ["A 10 percent discount on 100 gives 90."]
  },
  "contract": {
    "done_when": "total([100], 0.1) returns 90.0 and a test covers it",
    "allowed_paths": ["shop/cart.py", "tests/test_cart.py"],
    "verify": "python3 -m unittest"
  }
}
```

The fields mean the same as in a [card file](../cli.md#every-field-of-a-card). What differs here:

| Field | Required | Rules here |
|---|---|---|
| `request_id` | yes | Chosen by you, 1 to 64 letters, digits, `_` or `-`. Use the same one when you send again |
| `title` | yes | One line |
| `priority` | no, `P1` | `P0` to `P3`. `P2` and `P3` do not start with the shipped settings |
| `grade` | no, `dev` | `simple` or `dev`. `heavy` is refused |
| `project` | no, but see right | A name from [`projects.json`](../settings/projects.md). **Without it the card is for Avalon's own code** |
| `note` | no | |
| `goal`, `milestone` | no | |
| `brief` | yes | All five parts, in the [interface language](../settings/language.md) of the install |
| `contract` | yes | |
| `done_when` | yes | |
| `allowed_paths` | yes | Must lie under the paths of the token |
| `verify` | yes | **Exactly the `test` command of the project.** In a card file this is free text |
| `max_diff_lines` | no | |
| `wide_scope_why`, `verify_timeout_s`, `verify_timeout_why` | no | |
| `crew`, `crew_by` | no | Inside `contract` here |
| `post_merge`, `live_checks`, `removes_tests`, `confirm_before_deploy` | | Refused. Only the owner can set them |
| `test_requires` | | Planned: what the tests need from a machine |

An unknown field is refused, and the hint lists the known ones.

### Answers

| Status | Meaning |
|---|---|
| 201 | Opened: `{"id": "…", "request_id": "…", "status": "queued", "links": {"self": "/api/v1/quests/…"}}` |
| 200 | This `request_id` was already used with the same content. You get that card |
| 409 | It was used with other content, or by another token. If the card names no `project`, `projects` is there too |
| 403 | The project or a path is not allowed for this token, or for no token at all. `projects` lists the projects this token may open cards for |
| 422 | A rule is broken. `errors` names each field; for `contract.verify`, `values` lists the accepted commands. If the card names no `project`, `projects` is there too |
| 429 | The token has opened its 20 cards today. If the card names no `project`, `projects` is there too |

### Try it without opening

`POST /api/v1/quests?dry_run=1` runs all checks and changes nothing. If everything is right, it answers `200` with `{"dry_run": true, "would_create": {"title": "…", "status": "queued"}}`.
If the card names no `project` and the token has several, the answer has `projects` too: without a name the card would be for Avalon's own code.

## Read a card

`GET /api/v1/quests/{id}` · scope `quests:read` for cards this token opened, `board:read` for all

```json
{
  "id": "b4c13b9543c21a3d",
  "title": "Apply the discount once",
  "status": "running",
  "step": "review",
  "round": 1,
  "last_cause": null,
  "parked_reason": null,
  "merged_at": null,
  "waiting": null,
  "events": [{"at": 1796639053, "step": "test", "cause": "Tests failed"}],
  "links": {"self": "/api/v1/quests/b4c13b9543c21a3d", "board": "/quests"}
}
```

| Field | What it is |
|---|---|
| `status` | `queued`, `running`, `parked`, `done`, or `closed` (closed without being done) |
| `step` | Where it is: see [the steps](../quest-kinds.md#the-change-pipeline) |
| `round` | Which round |
| `last_cause` | The kind of the last failure, for example `test_fail`, `review_reject`, `quota` or `merge_conflict` |
| `parked_reason` | Why it stopped |
| `waiting` | One sentence: why it does not move at the moment |
| `events` | The last five events, oldest first |
| `merged_at` | When it was merged |

A card that this token may not see answers `404`.

## List the board

`GET /api/v1/quests?state=&page=&per_page=` · scope `board:read`

The board as the scheduler wrote it at its last tick. Before the first tick it is empty, even if a card is open. `state` keeps one group: `queued`, `running`, `review`, `deploy`, `live`, `parked` or `dropped`. A page has 20 cards, at most 100 with `per_page`.

```json
{
  "quests": [{"id": "b4c13b9543c21a3d", "title": "…", "state": "parked", "step": "test", "waiting": "tests failed"}],
  "counts": {"queued": 3, "running": 1, "review": 0, "deploy": 0, "live": 12, "parked": 1, "dropped": 2},
  "page": 1, "per_page": 20, "total": 19
}
```

## Decisions that wait for the owner

`GET /api/v1/owner-decisions` · scope `board:read`

Everything that waits for an answer: a [confirmation before a deploy](../confirm-before-deploy.md), a [second rejection](../review.md#when-you-are-asked), a card you paused, or one that needs your approval. Cards that Avalon will move by itself are not in the list.

You can only read here. The answer is given on the site.

```json
{
  "decisions": [{
    "id": "b4c13b9543c21a3d", "title": "…",
    "question": "This change is merged and tested. Should it go live?",
    "options": [{"id": "confirm:deploy", "code": "confirm", "consequence": "deploys"},
                {"id": "reject:deploy", "code": "reject", "consequence": "reverts_merge"}],
    "recommended": "confirm:deploy", "links": {"self": "/api/v1/quests/b4c13b9543c21a3d"}
  }],
  "total": 1
}
```

`recommended` is the `id` of the default option. The options are described in [Card actions](../quest-actions.md#options).

## For AI agents

1. Write a contract that you could check yourself: exact files, and a `done_when` that a reviewer can test.
2. Try it with `dry_run=1`. On `422`, correct each field as its hint says. Keep the `request_id`.
3. Read the state at most once a minute. `parked` means that Avalon has stopped: read `parked_reason` and tell the person.
