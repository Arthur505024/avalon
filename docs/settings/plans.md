# Plans

`<settings>/plans.json` · status: **stable** · schema: [`plans.json`](../../orchestration/schemas/plans.json)

The subscription you have at each vendor and its monthly price. Avalon uses the price **for estimates only**, for example what a card was worth. It is not a bill, it limits nothing, and nothing
breaks when you leave the file as it is.

A new install lists every vendor with `null`, which is shown as "plan not set". Fill in the ones you pay for. The names and prices below are invented:

```json
{
  "claude":   {"plan": "Example plan A", "monthly_usd": 12, "detected_aliases": ["example_tier_a"]},
  "codex":    {"plan": "Example plan B", "monthly_usd": 34},
  "gemini":   {"plan": "Example plan C", "monthly_usd": 5.5},
  "agclaude": {"plan": "Same subscription as gemini", "monthly_usd": 0}
}
```

The first part of each entry is the vendor id. `agclaude` is Claude used through Antigravity, with the same Google subscription as `gemini`.

| Field | Type | What it means |
|---|---|---|
| `<vendor>.plan` | text or `null`, required | The name of your plan, in your own words. With `null` the price is ignored |
| `<vendor>.monthly_usd` | number, 0 or more, or `null` | The price for one month in US dollars. Use the monthly list price, not a yearly or special offer. Use `0` when the same subscription is already counted under another vendor |
| `<vendor>.detected_aliases` | list of texts | What the vendor itself calls this plan. With it, Avalon can compare what you wrote with what the vendor reports |
| `<vendor>.declared_by`, `detected_hint`, `monthly_usd_basis` | text | Notes for yourself: who wrote it, what was read, why this price |

To see what each vendor reports, and whether it matches:

```sh
python3 ~/.local/share/avalon/core/orchestration/plans.py
```

`"match": false` means that the two differ. Avalon does not correct the file. `"match": null` means that one of the two is unknown.
