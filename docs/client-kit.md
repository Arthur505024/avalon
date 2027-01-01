# Client kit

Status: **experimental**

The client kit lets Claude Code, Codex or Gemini CLI on the same machine talk to Avalon: list the board, look at a card, open a card, and show what waits for you.

> It opens cards only for the projects that its [token](#2-create-a-token) allows. For any other project, write a card and use
> `avalon apply` ([Your project](your-project.md)).

It needs the local site to run, and connects to `127.0.0.1` only.

## 1. Switch on the API

The API is off on a new install. Run this as the user that runs Avalon:

```sh
cd ~/.local/share/avalon/core
for s in api quests.create quests.list quests.read owner_decisions.list; do
  python3 hub-web/avalon/api_tokens.py switch "$s" on
done
```

To allow only looking, leave out `quests.create` here and `--scope quests:create` in the next step.

## 2. Create a token

```sh
python3 hub-web/avalon/api_tokens.py create assistant \
  --scope quests:create --scope quests:read --scope board:read \
  --project shop=src/,docs/
```

`--project NAME=PATHS` says for which project the token may open cards, and which folders they may change there. `NAME` is the name in
[`projects.json`](settings/projects.md); `core` is Avalon's own code. Repeat `--project` for several projects. With one, `open_quest` uses it without asking. With
several, the assistant must name one, and the answer lists the names if it does not. The token is valid for 30 days unless you add `--days N`.

The command prints the token once. Copy the value of `token` and save it. These lines ask for it and keep it out of your shell history:

```sh
mkdir -p ~/.config/avalon
(umask 077; printf 'Token: '; read -r t; [ -n "$t" ] && printf '%s\n' "$t" > ~/.config/avalon/api-token)
chmod 600 ~/.config/avalon/api-token
```

## 3. Connect your tool

```sh
# Claude Code
claude mcp add --scope user avalon -- python3 "$HOME/.local/share/avalon/core/orchestration/avalon_mcp.py"
# Codex
codex mcp add avalon -- python3 "$HOME/.local/share/avalon/core/orchestration/avalon_mcp.py"
# Gemini CLI
gemini mcp add --scope user avalon python3 "$HOME/.local/share/avalon/core/orchestration/avalon_mcp.py"
```

For Claude Code, also add the instructions that tell it when to use Avalon:

```sh
mkdir -p ~/.claude/skills/avalon
cp ~/.local/share/avalon/core/docs/client-kit-skill.md ~/.claude/skills/avalon/SKILL.md
```

With Codex or Gemini CLI, put the same file where your version reads instructions from.

## 4. Try it

Ask your assistant to list the Avalon board.

| It answers | What to do |
|---|---|
| `missing_token` | Save the token as in step 2 |
| `api_disabled`, `endpoint_disabled` | Switch it on as in step 1 |
| `connection_failed` | Start the site ([Install](install.md#start-by-hand)) |
| `token_expired` | Create a new token |
| `bad_response` | Something else answers at that address, or the answer was broken. Check `AVALON_API_URL` |
| `answer_too_large` | The answer is over 4 MB. Ask for fewer cards per page |

## The tools

| Tool | What it does |
|---|---|
| `board` | Lists cards, by state, 20 at a time |
| `quest_status` | Shows one card: its step, why it waits, its last events |
| `open_quest` | Opens a card. Checks it first, and returns what to correct if a check fails. The same content sent twice does not open a second card |
| `wait_for_owner` | Lists the decisions that wait for you. You answer them on the site, not here |

## Settings

| Environment variable, or option | Default | What it is |
|---|---|---|
| `AVALON_API_URL`, `--url` | `http://127.0.0.1:8790` | Address of the site. Anything but `127.0.0.1` is refused |
| `AVALON_API_TOKEN` | | The token itself |
| `AVALON_API_TOKEN_FILE`, `--token-file` | `~/.config/avalon/api-token` | The file with the token |

## Remove it

```sh
python3 hub-web/avalon/api_tokens.py list            # shows the id
python3 hub-web/avalon/api_tokens.py revoke ID
```

Then remove the server with your tool's own command, for example `claude mcp remove avalon`.
