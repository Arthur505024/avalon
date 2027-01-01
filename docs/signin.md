# AI account sign-in

Status: **experimental**

Avalon uses the command-line tools of the AI vendors, signed in with your own account. This page says how the sign-in works and what Avalon knows about it. Signing in to the Avalon site itself is something else.

## The rule

- **You sign in yourself**, with your own account, in the vendor's own tool.
- Avalon does not copy, print, store or send your credentials. It asks each tool: are you signed in, and until when? For Codex and Grok it opens the tool's own sign-in file, looks whether a token is in it, and keeps only the answer and the date.
- Use each tool within the terms of its vendor. A personal subscription is for its owner's own work ([Use with a team](team-use.md)).

## Sign in

In a terminal, as the user that runs Avalon:

| Tool | Command | How Avalon asks |
|---|---|---|
| Claude Code | `claude auth login` | `claude auth status` |
| Codex | `codex login --device-auth` | `codex login status` |
| Grok | `grok login --device-auth` | `grok models` |
| Gemini, through Antigravity | `agy` | There is no command for it. Avalon assumes you are signed in |

Then run `avalon setup` or `avalon doctor` to see the result.

## Sign in on the site

The site can start the same commands and remind you before a sign-in expires. This needs the home page, which is [not in the public copy](public-edition.md#what-is-missing). **On a local install, sign in in the terminal**, as above: the board that [`avalon open`](install.md#good-to-know) shows has no button for it. Where the home page exists, it works like this:

1. "Sign in" runs the vendor's command in a terminal on the machine (with `tmux`), or shows you the command and the page to open.
2. You finish the sign-in in the vendor's own window.
3. Avalon asks the tool every 20 seconds, for up to 15 minutes, until it says that you are signed in.

The maintainer's server has a private plugin that does more of this by itself. It is not in the public repository. Without it the site offers only the way described here, and the plugin's actions are unknown.

Otherwise the state is read again every 15 minutes. From the answer of a tool, Avalon keeps two things: signed in or not, and the date of expiry. Everything else, such as your e-mail address, is thrown away.

## For developers: the plugin file

The sign-ins are declared in [`plugins/signin-guided/plugin.json`](../plugins/signin-guided/plugin.json). A plugin with `"mode": "guided"`, the default, can add others in the list `signins`:

| Key | Required | What it is |
|---|---|---|
| `id` | yes | Short name, used once |
| `label` | yes | Name for people |
| `command` | yes | The vendor's own sign-in command |
| `open_in` | yes | `host-screen`: run it on the machine. `own-device`: show it, and the person runs it on their own device |
| `status_command` | yes | The vendor's own status command. It must not read credential files |
| `status_format` | no, `exit` | `exit`: exit code 0 means signed in. `json`: read two fields of the output |
| `signed_out_text` | no | With `exit`: output that contains this text means signed out |
| `signed_in_field` | no, `loggedIn` | With `json`: the field that says signed in |
| `expires_field` | no | With `json`: the field with the date of expiry |
| `url` | no | The vendor's page |
| `remind_days` | no, 7 | Remind this many days before the expiry |

`GET /api/me` lists the sign-ins as `guided_signins`, and says in `signin_auto` whether the private plugin is there (`false` in the public edition). The actions `signin.guided.start` and `signin.guided.check` start one, or ask again. The test `tests/test_signin_plugin.py` fails when this code reads, copies or sends a file.
