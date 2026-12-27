# Rules

Status: **experimental**

Before a card starts, the scheduler goes through a list of checks, the **start gates**. The first one that says no decides, and its reason is what `avalon get blocked` and the board show.

This page lists the gates, says how to change them, and explains the rule engine that is meant to replace them. **Read the next section first: most rule settings do not change
what starts today.**

## What decides today

Two programs do the same check side by side:

| | What it does | Its settings |
|---|---|---|
| The scheduler's own gates | **Decide** | [`scheduler.json`](scheduler.md) |
| The rule engine | Calculates the same answer and records where it differs (`<state>/rule-dualrun.jsonl`) | The rule layers below |

So a rule that you switch off in a layer is still checked by the scheduler. These settings in a layer do have an effect:

| Rule | Where | Effect |
|---|---|---|
| `trading_window` | `rules` in [`environments.json`](environments.md#quiet-hours) | Quiet hours |
| `review_pick`, value `raise_levels` | Any layer | [How the reviewer is chosen](#how-the-reviewer-is-chosen) |

## The start gates

In the order in which the rule engine checks them. "Core" gates can never be switched off.

| Rule | A card waits when | Setting |
|---|---|---|
| `quota_data` (core) | No quota reading, or it is older than 15 minutes | |
| `trading_window` | It is quiet hours | [`environments.json`](environments.md#quiet-hours) |
| `chain` | Another card of its chain is running | |
| `drain` | It is `P2` or `P3`, and too many finished branches are not merged yet | `drain_at` |
| `slots` | All slots are taken | `wip`, `p0_extra_slots` |
| `after` | A card it waits for is not merged | `after` on the card |
| `excl` | A card that must not run at the same time is running | |
| `overlap` | A running card changes the same files | `overlap_ignore`, `soft_overlap` |
| `quota_ok` | No AI tool can take work | |
| `pressure_unknown`, `cpu`, `memory` | The machine is too busy, or that cannot be measured | `psi_cpu_max`, `psi_mem_max`, `load_per_cpu_max` |
| `p3` | It is `P3`, and no vendor has quota that would be wasted | |
| `dispatch_running` (core) | A job for this card is already running | |
| `goal_off` (core) | Its goal, or all goals together, are switched off | [Goals](goals.md#switches-and-weekly-budget) |
| `children` | It was already split into child cards | |
| `live_grade`, `live_priority` | Its grade or priority is not switched on | `live_grades`, `live_priorities` |
| `contract` (core) | `done_when`, `allowed_paths` or `verify` is missing | |
| `post_merge` (core) | Its actions after the merge are not valid | |
| `brief` | It has no brief | `brief_required_from` |
| `live_wip` | All slots for running cards are taken | `wip_live`, `p0_extra_slots` |
| `quota_gate`, `model_quota` | The vendor, or the model, has too little quota left | `gate`, see [Quota gate](../quota-gate.md) |

## Layers

A layer switches rules on or off, sets their values and changes their order. Later layers win:

| Layer | Where | Changed by |
|---|---|---|
| core | In the code | Nobody |
| default | `orchestration/rules/default.json` | A release |
| edition | `orchestration/rules/editions/<name>.json`, chosen by `rules.edition` in `scheduler.json` | A release |
| tuned | `<state>/rules-tuned.json` | Nothing writes it yet |
| engine | `<settings>/rules-engine.json` | An approved rule proposal |
| environment | `rules` in `<settings>/environments.json` | You |

Every layer has the same shape. Schema: [`rule-layer.json`](../../orchestration/schemas/rule-layer.json)

```json
{"rules": [{"id": "review_pick", "params": {"raise_levels": 1}}], "order": ["quota_data", "slots"]}
```

| Field | Type | What it means |
|---|---|---|
| `rules[].id` | text | The rule. An id that no layer has yet is added at the end |
| `rules[].enabled` | true or false | Switches the rule on or off. For a core rule, `false` is ignored and recorded |
| `rules[].params` | object | Values for the rule. They are added to those of the earlier layers |
| `order` | list of ids | These rules come first, in this order. The others keep their places. The start gates always run in the order of the table above |

A layer that is not valid counts as empty. The scheduler writes a note and goes on.

## How the reviewer is chosen

The rule `review_pick` goes through the vendors in `review_vendors` (`scheduler.json`), beginning with those that did not build the card. From a vendor's models it takes the **weakest one that is at least as strong as the
builder's**. `agclaude` counts as the same vendor as `claude`.

| Value | Default | Allowed | What it does |
|---|---|---|---|
| `raise_levels` | 0 | 0 or 1 | 1 asks for a model one level stronger than the builder's, if there is one with quota |

A vendor without quota, or without a model that is strong enough, is passed over. If no other vendor can review, the builder's vendor reviews in a new session, with a model one level higher if there is one.
`avalon -o json describe quest ID` shows who was passed over and why.

**A reviewer that gives no answer is left out for a while.** Two reviews without a verdict within an hour, on any cards, mean that new reviews skip this vendor for an hour. A verdict from that vendor ends the pause early. A vendor whose last 10 full reviews ended at least 5 times without a verdict is asked after the others; this does not apply to a second review. The numbers are in
`review_cooldown` in [`scheduler.json`](scheduler.md#review).

## Who approves a rule change

Avalon can propose changes to its rules. A proposal is first tried in a simulation, then runs for three or seven days beside the real rules, and only then can go live. Because the rule engine does not decide yet, a
proposal that is live changes only the engine's side of the comparison.

`<settings>/rule-settings.json` holds who may approve:

| Value of `approval_mode` | Who approves |
|---|---|
| `guarded` (default) | Changes that hold back more work go live by themselves. You decide the others |
| `manual` | You decide every change |
| `model` | A model from another vendor decides |
| `auto` | Every change that passes the simulation and the trial goes live |

This value also decides about cards of the kind [`plan`](../quest-kinds.md#the-plan-pipeline). You change it on the Rules page of the site, which needs a sign-in, or in the file.

At most three new proposals are accepted in a day. One that you turned down cannot come back for 30 days.

## Which rules were in force

Every action in `<state>/scheduler-actions.jsonl` carries `policy_hash`, a short fingerprint of the rules at that moment. Two actions with the same value were decided under the same rules.

To try a change without touching anything, use the [rule simulator](../rule-simulator.md).
