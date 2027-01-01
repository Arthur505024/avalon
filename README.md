> English · [繁體中文](docs/public/README.zh-TW.md) · [简体中文](docs/public/README.zh-CN.md) (Beta) · [日本語](docs/public/README.ja.md) (Beta)

# Avalon

Avalon works through a queue of small code changes with Claude Code, and merges a change only after your tests and a second AI session have passed it.

![A card goes through build, scope check, your tests, review by a second AI session, merge, and your tests again. If the last run fails, the merge is undone.](docs/images/card-path.svg)

**Early and experimental. Made for Linux; on macOS only parts of it work.** The path from install to merge is tested with a fake model, not yet with a paid one on a clean machine. Builds and your tests run in a sandbox that **leaves some of your files readable** (where Bubblewrap does not work, builds are refused and tests run without one), so use a
machine or an account that holds nothing you cannot lose. [What it does not protect](docs/security-model.md) · [All limits](docs/limits.md)

```sh
git clone https://github.com/Arthur505024/avalon.git avalon && cd avalon
sh install.sh             # home folder only, no sudo; starts four user services. Add --dry-run to see every step first
avalon setup --demo       # checks your AI tools, asks for two languages, then queues one small card in a sample project
```

If `avalon` is not found, use the full path that the installer prints.

The demo card makes two model calls. It takes at least eight minutes: the scheduler runs once a minute and moves a card one step each time.
`avalon uninstall` removes the program and the services. It keeps your settings and logs unless you add `--purge`, but it removes your list of cards.

## What happens when the AI gets it wrong

Tried on a fresh install, with a fake builder that misbehaves on purpose and a fake reviewer that accepts everything. So this is what the code catches by itself today, and what it does not:

| The builder … | Result |
|---|---|
| deletes a Python test in `tests/` | **Sent back** to the builder with the name of the test |
| breaks one of your tests | **Sent back**. After the last round the card is parked and not merged |
| passes on its own branch, but fails after the merge | **The merge is undone.** When `main` gets another new commit, Avalon tries the same change again, at most twice, so your branch can break and recover more than once |
| changes a file the card did not allow | **Merged**, if tests and review pass. The card's summary lists the file. The file list is a guide for small cards, not a wall |
| deletes a test in Go, TypeScript or another language | **Merged**, if your test command still passes |
| adds an API key, a token or a private key of a known form | **Parked before any test runs.** The message names the file and the kind, never the value. A short password, or a kind it does not know, passes |

A real reviewer may notice more. It is a second AI session, from another vendor if you have connected one. It lowers the risk and guarantees nothing.

## What you write

You write a card: a small JSON file with a plain description and a contract. The contract is the part that code checks:

```json
"contract": {
  "allowed_paths": ["shop/cart.py", "tests/test_cart.py"],
  "max_diff_lines": 30,
  "done_when": "total([100], 0.1) returns 90.0 and a test covers it",
  "verify": "python3 -m unittest passes and includes a discount test"
}
```

The paths, the size and lost tests are checked by code. `done_when` and `verify` are text for the builder, and `done_when` also for the reviewer. The command that runs is the test command of your project.
A card also needs a short description for people, so it is too much writing for a one-line fix. Complete, tested example: [card.json](docs/examples/card.json).
`avalon plan -f card.json` checks a card, `avalon apply -f card.json` queues it, and `avalon get quests` shows where it is.

## What it costs

Avalon has no price and no account. It uses your quota: at least two model calls per card, more when a check fails. It holds new cards back when your subscription window runs low.
**With an API key it cannot see a limit, and it has no spending cap: set one at the vendor.** A new install that you leave alone calls no model, because every automation starts switched off.
Avalon sends no usage reports.

More: [Costs and quota](docs/costs-and-quota.md) · [What the vendors' terms say about automation, with the date we read them](docs/questions.md#is-this-allowed-by-the-vendors)

## What you need

- Linux with systemd, Git, Python 3.11 or newer, and [Bubblewrap](https://github.com/containers/bubblewrap). There is nothing to install with `pip`. Recent Ubuntu versions block Bubblewrap until you allow it: see [Troubleshooting](docs/troubleshooting.md). On macOS (12.3 or newer) you need Git and Python, not systemd or Bubblewrap: read [Sandbox on macOS](docs/macos.md) first.
- Claude Code, signed in, with `claude` in `~/.local/bin` or a system folder. The background service does not see tools that only your shell can find, such as those from `nvm`.
- A Git repository with one command that runs its tests. **Python with `unittest` fits best.** For other languages Avalon sees only the exit code, and none has been tried from start to end.

WSL2 is untested. On macOS only Claude can write code, in [a sandbox](docs/macos.md), and your tests run without one. The sandbox's self-check blocked all it tried on GitHub's macOS 15 and 26 machines; no real Claude job has run in it on a Mac yet. Codex cannot take cards on a new install yet; Gemini and Grok are untested there. `avalon open` opens the board in a browser on the same machine.
A `heavy` card, which a model splits into child cards, is new for projects other than Avalon itself: start with `dev`. Some messages are still in Traditional Chinese, and some times are shown in UTC+8.

## Does it hold up?

On one server, the maintainer's own, with paid models from several vendors. From 4 to 24 December 2026 it merged 443 cards, all but one of them changes to Avalon itself.

| | |
|---|---|
| Merged without ever being parked | 303 of 443 |
| Sent back by the review at least once | 198 |
| Sent back for removing a test | 19 |
| Undone after the merge | 15 |
| Times a card was resumed by hand, by the maintainer or an agent acting for them | at least 139 |

So about one card in three was parked at least once, and it is not unattended. This is one code base and one operator. There are no numbers from anyone else yet.

## Use something else if

- you want to watch and steer an agent while it works: use your coding tool directly, or a session manager such as [Claude Squad](https://github.com/smtg-ai/claude-squad);
- you want agents on Kubernetes that open pull requests: [Optio](https://github.com/jonwiggins/optio) is built for that;
- your project has no tests you trust, or your code may not be sent to an AI vendor;
- you need isolation from hostile code. Avalon is not a security boundary.

## Read next

| I want to … | |
|---|---|
| ask the hard questions | [Questions and answers](docs/questions.md) |
| see how it is put together, with file names | [How it works](docs/how-it-works.md) |
| know what an agent can read on my machine | [Security model](docs/security-model.md) |
| run it on my own repository | [Your project](docs/your-project.md) |
| look at the board with sample data | [Demo mode](docs/demo-mode.md) |
| fix something | [Troubleshooting](docs/troubleshooting.md) |

## About

One maintainer decides what is built. AI agents write the code, through Avalon itself. Code contributions are not accepted yet; [bug reports and ideas](CONTRIBUTING.md) are welcome.
The first release for real use is planned for January 2027. To hear about it, choose **Watch → Custom → Releases** at the top of this repository on GitHub.

Follow each AI vendor's terms when you automate its tool. Avalon is not affiliated with any of them.

[Apache License 2.0](LICENSE)
