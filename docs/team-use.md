# Use with a team

Status: **planned**. Avalon is made for one person on one machine today. There are no accounts for several people, and no roles. [`avalon open`](install.md#good-to-know) signs in one owner on the same machine.

This page says what is meant to be allowed, and what Avalon already refuses.

## Whose account may do whose work

| Setup | Allowed |
|---|---|
| **API keys.** The team pays a vendor by use | Yes |
| **Team or enterprise plan.** Each person has a seat | Yes, in the way the vendor's terms allow |
| **Everyone uses their own subscription** | Not with one Avalon today. Avalon does not pick an account by person: it uses the first account declared for the vendor, for everyone's work. Each person needs an own install |
| One personal subscription for several people | **No.** By the vendors' terms, a personal plan is for its owner's own work |

Avalon refuses the last case when it knows about it. If an account is declared as `personal` and the work belongs to someone else, the call is not sent, and the message says `for team use see docs/team-use.md`.

## Declare an account

In [`spend-origins.json`](spend-origins.md#settings):

```json
"accounts": [{"vendor": "claude", "id": "team-plan", "plan": "team"}]
```

`plan` is `personal`, `team` or `api`. An account that is not declared counts as the owner's personal one. The `id` is any name you like, never a secret.

> There is no spending limit for API keys in Avalon. Set one at the vendor ([Costs and quota](costs-and-quota.md)).

## Ask

If your team works in another way, open a discussion on the project's GitHub page and describe it.
