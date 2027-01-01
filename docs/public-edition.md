# Public edition

Status: **experimental**. For developers.

Avalon is developed on the maintainer's own server, in a private repository. The public repository is made from it and leaves out what belongs only to that server. This page explains what is different, so that you are not surprised by code that looks for files you do not have.

## The setting

`EDITION` in [`paths.json`](install.md#pathsjson), or `AVALON_EDITION` in the environment:

| Value | What the site shows |
|---|---|
| `public` | Only pages and data whose files are public. The installer writes this value |
| `private` | Everything. The value when the setting is missing. It expects files that you do not have |

Which files are public is decided in one place, `orchestration/file-owners.json`. Each file has a class. `core`, `docs-public` and `plugin:<name>` are public, `private` is not. A new file under `docs/`, `tests/`, `orchestration/` or `hub-web/` gets a public class by itself, unless the list says otherwise. A new file anywhere else is private.

## What is missing

| Missing | What happens |
|---|---|
| The home page, `hub-web/index.html` | `/` leads to the board |
| The vault for secrets | `/vault` answers 404. [Tests on a CI service](settings/projects.md#tests-on-a-ci-service) cannot be used |
| The remote screen, and design pages | Answer 404 |
| Programs that improve Avalon by themselves, and that restart the server | Their parts are missing in `/api/state`, and their actions are unknown |
| Notifications to a phone | Not sent |
| Google AI Studio | Listed as not ready |
| The sign-in that the maintainer's server does by itself | Its actions are unknown. The [guided sign-in](signin.md) stays |

A public file must not need a private one. If you import such a module, do it in a way that allows it to be missing (`present()` in `hub-web/avalon/edition.py`).

## The board of an installed site

`avalon open` signs your browser in ([how](security-model.md#the-site)). A program that sends the token from `<state>/local-token` in the header `X-Avalon-Local` may only read `/api/quest-board` and `/api/quest/<id>`:

```sh
curl -s -H "X-Avalon-Local: $(cat ~/.local/share/avalon/state/local-token)" http://127.0.0.1:8790/api/quest-board
```

If there are cards but the scheduler has not run yet, the answer is `503`.

An installed site does its background work, such as trimming its log files and closing goal talks that were left idle, on any port. Demo mode does not.

## Sign-in through Cloudflare Access

If you put the site behind Cloudflare Access, the site checks each sign-in once more. It needs two values in [`paths.json`](install.md#pathsjson). Restart the site after the change:

| Key | Value |
|---|---|
| `ACCESS_TEAM` | Your team address, `<team>.cloudflareaccess.com` |
| `ACCESS_AUD` | The "Application Audience (AUD) tag" of the application in front of the site |

The addresses that may sign in are in `<state>/owner.json`: `{"emails": ["you@example.com"]}`.

While one of the two values is empty, a request with such a sign-in gets `403` and the text `sign-in is not set up`, and Avalon asks nobody outside. A missing value never opens the site. The code is `hub-web/access.py`.

## The list of scheduled jobs

`hub-web/avalon/schedules.py` lists the jobs that the installer creates. A plugin can add its own in `schedules` in its `plugin.json`. A machine with more jobs can have its own list in `orchestration/schedules_host.json`, which is private and **replaces** the public list. If that file is missing, or one row in it is wrong, the public list is used.

## Neutral settings in the public repository

Three settings files are neutral in the public repository, instead of the maintainer's own: `orchestration/plans.json` (no plans), `orchestration/environments.json` (no environments, no quiet hours) and `orchestration/policy.json` (neutral notes, no system accounts, and without the optional text classifier).

## Failing tests that no card caused

After a merge a test can fail although the card did not break it: it already failed before, or it passes when it is repeated. The maintainer's edition then opens a card for the repair. **The public edition opens no card and calls no model.** The card is finished, and its summary
names the tests and a command:

```sh
~/.local/share/avalon/core/bin/avalon apply -f ~/.local/share/avalon/state/fix-quests/<card id>.json
```

That file is a complete card. Its scope is the whole project, because the cause is not known. Read it, make `allowed_paths` smaller if you can, and run the command if you want the repair. Nothing happens before that.

A test that failed once and passed when repeated is put on a list, `<state>/test-quarantine.json`. It still runs, but no longer stops a merge, except for a card that changes the file of this test. Remove its entry when it is repaired.

This works for tests in the format of Python's `unittest`. With other test tools Avalon cannot tell who caused a failure, and undoes the merge ([Limits](limits.md#your-own-project)).

## Tests

`tests/test_public_edition.py` starts the site in this edition and asks for every address. `tests/test_public_boot.py` starts it from the public files alone, with an empty home folder, and fails when something looks for a private file.
