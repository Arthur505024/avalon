# Install

Status: **experimental**

This page installs Avalon on Linux or macOS, explains what the script does, and shows how to remove everything again.

The script `install.sh` writes only inside your home folder and never asks for administrator rights. You can read it first, and you can run it again at any time.

## Before you start

You need:

- Linux, WSL2 or macOS. **On macOS no AI tool can write code yet** ([below](#what-works-on-macos)). WSL2 is not tested.
- Git, and Python 3.11 or newer.
- On Linux: [Bubblewrap](https://github.com/containers/bubblewrap), the program `bwrap`. The script does not check for it. Without it no AI tool can build. If you are not sure that it works, see
  [Troubleshooting](troubleshooting.md#3-doctor-says-fail-sandbox-or-a-card-parks-with-bwrap-or-build-exited-1).
- One AI tool, installed and signed in. Claude Code is the one that has been tested. The script never installs an AI tool.

Read [Limits](limits.md) and the [Security model](security-model.md) before you use Avalon for a real project.

## Install

```sh
git clone https://github.com/Arthur505024/avalon.git avalon && cd avalon
sh install.sh --dry-run        # prints every action, changes nothing
sh install.sh                  # installs, and starts four background services
```

The address is under the green **Code** button of the repository. You can delete the folder `avalon` afterwards; the installed copy is somewhere else.

At the end the script prints the next steps. If it prints `avalon`, the command works in your terminal. If it prints a longer path, use that path instead, because `~/.local/bin` is not on your `PATH`.

Next: [First run](setup.md).

## Options

| Option | Environment variable | Default | What it does |
|---|---|---|---|
| `--dry-run` | | off | Prints each action and changes nothing. `+` means "would do", `=` means "already done" |
| `--dir DIR` | `AVALON_DIR` | `~/.local/share/avalon` | The install folder, called `<dir>` on this page |
| `--port N` | `AVALON_PORT` | `8790` | Port of the local site. [Read this](#another-port) before you choose another one |
| `--no-services` | | off | Does not install or start the background services. You [start them by hand](#start-by-hand) |
| `--edge` | | off | Takes the newest `main` instead of the newest release |
| `--repo URL` | `AVALON_REPO` | the repository the script came from | Where to get the code. Needed when you run the script without a clone |
| | `AVALON_STATE` | `<dir>/state` | The state folder |

## What the script does

1. **Checks** Git and Python, and lists which of `claude`, `codex` and `agy` (Gemini) it finds.
2. **Gets the code** into `<dir>/core`: the newest release, or `main` as long as there is no release.
3. **Creates a Python environment** in `<dir>/venv`. Nothing is downloaded; Avalon uses only the standard library.
4. **Writes `~/.config/avalon/paths.json`** with the folder locations. An existing file is kept.
5. **Creates a token** in `<dir>/state/local-token` that only you can read. The site listens on `127.0.0.1` and asks for it. Everything else that the script writes, such as the code, `paths.json` and the list of cards, is readable only by you as well. The settings folder and the state folder get these rights even if they were there before.
6. **Links the command** `avalon` into `~/.local/bin`, if that folder is on your `PATH` and has no other `avalon`.
7. **Installs and starts four services** for your user:

   | Service | What it does | How often |
   |---|---|---|
   | `avalon-scheduler` | Starts cards and moves them on | Every minute |
   | `avalon-usage` | Reads the state and the quota of your AI tools. It does not call a model | Every 10 minutes |
   | `avalon-quest-events` | The measuring job: records when a card changes its state, from files that Avalon already writes. It calls no model and does not use the network | Every 2 minutes |
   | `avalon-site` | The local site and the API | All the time |

   On Linux they are systemd user services, on macOS LaunchAgents (`dev.avalon.scheduler`, `dev.avalon.quest-events` and so on). Without a systemd user session, which is common in containers and in WSL, the script skips them, says so,
   and prints how to start them by hand.

## Good to know

- **The site shows `401 unauthorized` in a browser.** There is no browser sign-in for a local install yet. Use the `avalon` command. [Demo mode](demo-mode.md) shows what the board looks like.
- **Linux: the scheduler looks for AI tools only in `~/.local/bin`, `~/.local/node/bin` and the system folders.** If `claude` is somewhere else, for example under `nvm`, give the service your `PATH`:
  [Troubleshooting](troubleshooting.md#5-waiting-for-claude-quota-until--although-there-is-quota-left).
- **You installed an AI tool later?** Run the script [again](#install-again-or-update). The usage service remembers the folders where it found your tools.
- With another port, check it with `avalon doctor`, which reads the port from the service.

## Start by hand

Use this after `--no-services`, or where user services do not exist. Run each line in its own terminal. `<dir>` is `~/.local/share/avalon` unless you chose another folder:

```sh
HUB_WEB_PORT=8790 <dir>/venv/bin/python3 <dir>/core/hub-web/server.py
while :; do AVALON_AUTOMATION=usage <dir>/venv/bin/python3 <dir>/core/skills/dispatch/dispatch who --due; sleep 600; done
while :; do HUB_WEB_PORT=8790 <dir>/venv/bin/python3 <dir>/core/orchestration/scheduler.py tick; sleep 60; done
while :; do <dir>/venv/bin/python3 <dir>/core/orchestration/quest_events.py sync; sleep 120; done
```

They are the site, the quota refresh, the scheduler and the measuring job. Cards need the second and the third. If you use another port, change both numbers and run `avalon doctor --port N`.

## Another port

**On any other port than 8790 the site does not do its background work.** The pages work, but nothing trims the log files of the site, removes old uploads, closes goal talks that were left idle, or
repeats the hourly check of your sign-ins. The scheduler is not affected. Keep 8790 if it is free.

## Install again, or update

```sh
sh ~/.local/share/avalon/core/install.sh
```

This moves to the newest release and changes only what is out of date. **If you used `--dir` or `--port` the first time, give them again.** Otherwise the services go back to the default port.
[`avalon update`](update.md) also moves to the newest release, with a health check and a way back.

### When the update stops

An update only moves the code forward. If `<dir>/core` has commits of its own and the public version has new ones, the script says how many, changes nothing and ends with an error. This happens
after a card worked on Avalon itself. Choose one of these, then run the script again:

```sh
git -C <dir>/core merge origin/main                      # keep your commits and add the update
git -C <dir>/core branch my-changes && git -C <dir>/core reset --keep origin/main   # public version; your commits stay on my-changes
```

The script prints both lines with the right version in them.

## What works on macOS

This was checked on an imitated Mac, not on a real one. `avalon` needs macOS 12.3 or newer.

| Part | State |
|---|---|
| Install, update, services, demo page | Works |
| `avalon setup`, quota readings | Works |
| Cards of the kind [`report`](quest-kinds.md#the-report-pipeline), which only read | Work |
| Cards in which an AI tool writes code | **Refused**, for every tool. There is no sandbox for macOS. The log says `bwrap not found`, no model is called, and the card is parked. `avalon doctor` fails its `sandbox` check |
| `avalon doctor` | Works, but it cannot see on which addresses the site listens. Check that by hand |

macOS does not tell how long work waits for the CPU. Avalon uses the 1-minute load for each CPU core instead, and starts no card at 1.0 or more. The limit is `load_per_cpu_max` in [`scheduler.json`](settings/scheduler.md).

## Where things go

| Path | What it is |
|---|---|
| `<dir>/core` | The code, a git checkout. Your cards are in `backlog/tasks.json` in it |
| `<dir>/venv` | Python environment |
| `<dir>/state` | Run records, logs, quota readings, the local token |
| `<dir>/worktrees` | Work copies of running cards |
| `~/.config/avalon` | `paths.json`, and your settings in `private/` ([Settings](settings/README.md)) |
| `~/.local/share/avalon/goal-files` | Files you uploaded to a goal |
| `~/.local/bin/avalon` | Link to the command |
| `~/.config/systemd/user/avalon-*` | Services on Linux |
| `~/Library/LaunchAgents/dev.avalon.*.plist`, `~/Library/Logs/avalon` | Services and their logs on macOS |
| `~/.cache/avalon-cpu-slots`, `~/.cache/avalon-verify` | Caches |
| `~/.claude/projects/<work copy>` | One conversation folder for each work copy, made before its first Claude build |

### paths.json

`~/.config/avalon/paths.json` tells every part of Avalon where things are. Restart the services after a change. Each key can also be given as an environment variable, `AVALON_<KEY>`, which wins.

| Key | Written by the installer | What it is |
|---|---|---|
| `ROOT` | `<dir>` | The main folder |
| `CORE` | `<dir>/core` | The code |
| `STATE` | `<dir>/state` | The state folder |
| `WORKTREES` | `<dir>/worktrees` | Work copies |
| `EDITION` | `public` | What the site shows ([Public edition](public-edition.md)). Keep it: without it the site runs as the maintainer's private edition, and `avalon uninstall` refuses to run |
| `PRIVATE` | not written; `~/.config/avalon/private` | The settings repository |
| `GOAL_DATA` | not written; `~/.local/share/avalon/goal-files` | Uploaded goal files |
| `STATUS` | not written; `<ROOT>/status` | Sign-in records, if you have a program that writes them |
| `PLUGINS` | not written; `<CORE>/plugins` | Plugins |
| `ORIGIN` | not written; `http://127.0.0.1:<port>` | Address of the site, when it is behind your own sign-in |
| `ACCESS_TEAM`, `ACCESS_AUD` | not written; empty | For a [sign-in through Cloudflare Access](public-edition.md#sign-in-through-cloudflare-access). While one of them is empty, such a sign-in is refused |
| `OWNER_HOME` | not written; your home folder | Where Avalon looks for tools in `.local/bin` |
| `QUEUE`, `ENGINE`, `NODE_CONFIG` | not written | For [environments](settings/environments.md#environments), which do not work on a new install |
| `LOCAL_MODEL` | not written; empty | Name of the model in Ollama. Empty means the one in `providers.json` |
| `TRADING_BOT` | not written; empty | Name of a program on the machine that cards must not touch |

## Uninstall

```sh
avalon uninstall              # asks first; removes services, code, command and caches; keeps settings and state
avalon uninstall --purge      # also removes settings and state, and with them your cards' history
```

`--yes` answers the question. The command lists what it removed and what it kept. It refuses, also with `--yes` or `--purge`, when `EDITION` is `private` or missing in `paths.json`: that means the maintainer's own server.

> **Your list of cards is removed in both cases.** It is in the code folder. Copy `<dir>/core/backlog/tasks.json` first if you want to keep it.

To do it by hand:

```sh
# Linux
systemctl --user disable --now avalon-scheduler.timer avalon-usage.timer avalon-quest-events.timer avalon-site.service; systemctl --user stop avalon-usage.service avalon-quest-events.service
rm ~/.config/systemd/user/avalon-scheduler.* ~/.config/systemd/user/avalon-usage.* ~/.config/systemd/user/avalon-quest-events.* ~/.config/systemd/user/avalon-site.service
systemctl --user daemon-reload
# macOS
for s in scheduler site usage quest-events; do launchctl bootout gui/$(id -u)/dev.avalon.$s; done
rm ~/Library/LaunchAgents/dev.avalon.*.plist; rm -r ~/Library/Logs/avalon
# both: code, settings and state
rm -r ~/.local/share/avalon ~/.config/avalon
rm ~/.local/bin/avalon; rm -rf ~/.cache/avalon-cpu-slots ~/.cache/avalon-verify
```

The conversation folders in `~/.claude/projects`, and branches named `avalon/wt-…` in your own repositories, stay. Delete them if you do not need them.
