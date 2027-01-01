# First run

Status: **experimental**

`avalon setup` checks your AI tools, asks for two languages, shows what is protected on this machine, and offers a first card. Run it once after [installing](install.md). Pressing Enter at every question gives a
working install.

```sh
avalon setup                  # asks
avalon setup --yes --demo     # asks nothing and opens the first card
```

In a script or anywhere else without a keyboard use `--yes`. Without it setup stops with a Python error at the first question.

If `avalon` is not found, use the full path that the installer printed, by default `~/.local/share/avalon/core/bin/avalon`.

**Setup sends nothing to a model.** The first card does.

## What it does

### 1. AI tools

It looks for Claude Code (`claude`), Codex (`codex`), Gemini through Antigravity (`agy`), Grok (`grok`) and a local model (`ollama`). For each missing tool it prints how to install it, and a sentence you can paste
to a coding agent you already use.

| It says | Meaning |
|---|---|
| `ready` | Installed and signed in |
| `installed; sign-in not confirmed` | Avalon cannot tell. Start the tool once and sign in if it asks |
| `installed, not signed in` | Sign in with the command it prints |
| `not installed` | |

One tool is enough. With none, setup stops here.

> `ready` does not mean that a tool gets work. **On a new install only Claude Code and Gemini take cards.** Codex and Grok need a check that does not work there yet ([Limits](limits.md#vendors)).

### 2. Languages

The language you read, and the language the models write: `en`, `zh-TW`, `zh-CN` or `ja`. Both start as `en`. You can change them later ([Languages](settings/language.md)).

### 3. What protects this machine

There is nothing to choose. Setup looks from inside the sandbox and tells you what is true here:

| Jobs | Protection today |
|---|---|
| Claude, writing code | The `bwrap` sandbox. It can change only the folder it was started in (not its `.git`), the conversation folder that Claude keeps for it in `~/.claude/projects` (its `memory` folder is read-only), the test-slot folder `~/.cache/avalon-cpu-slots`, temporary files, and Claude's sign-in file `~/.claude/.credentials.json`. The rest of your home folder is hidden, except Claude's program and settings. Files outside your home folder stay readable, and **the network is open** |
| Gemini, and Claude through Antigravity, writing code | The same kind of sandbox. They see their own program and `~/.gemini`. They can change that folder, except the settings, instructions and hooks that Avalon knows there. Sign-ins of other tools are hidden, also those in environment variables |
| Claude on macOS, writing code or only reading | The [macOS sandbox](macos.md). It sees the programs of the system, the folder it was started in and a private home folder. The rest of your home folder, other disks and the keychain are closed. **The network is open** |
| Codex and Grok, writing code | The sandbox of the tool itself, inside the same kind of sandbox: they see only `~/.codex` or `~/.grok`, with the same rule |
| Your project's `test` and `build` commands | The `bwrap` [test sandbox](security-model.md#the-test-sandbox-linux). By default, with a fully working `bwrap`, sign-ins and Avalon's state in your home folder are hidden. With `test_sandbox.mode` `off`, or only the basic part of `bwrap`, they stay readable |
| Codex and Grok, when they only read | The sandbox of the tool itself. Avalon hides no credential folders from it |
| Gemini, and Claude on Linux, when they only read | No sandbox. They can read what you can read |
| A local model | Answers questions only. Jobs that write are refused |
| On macOS, every tool but Claude, writing code | Refused |

For a card, "the folder it was started in" is a separate work copy. If you start a job yourself with `dispatch`, that is so only with `--worktree` or `--use-worktree`. Otherwise it is **the project folder itself**.

If the sandbox does not work, jobs that write code are refused, for every tool, and that tool gets no such job for 24 hours (on macOS without this pause). Your tests still run, without a sandbox. More: [Security model](security-model.md).

### 4. Check

Setup reads the state and the quota of your tools, which can take a few minutes. Then it says so and fetches the public list of models and prices from models.dev: one request that says nothing about
you. Roles in the [model matrix](settings/model-matrix.md) need that list. Without a network setup says that it could not read it, and goes on. After that the usage service fetches the list once a day.

Last, it runs [`avalon doctor`](doctor.md). When a check fails, it prints what to do next and goes on.

### 5. First card

The demo card adds one line to the `README.md` of a small sample project. Setup makes that project in the state folder and registers it as `avalon-sample`. Your own files are not touched.

Answer `y`, or run `avalon setup --demo` later.

## What happens to the first card

Once a minute the scheduler looks at the cards. When the quota reading is fresh and the machine is not too busy, it starts the card:

1. **Build.** The tool works in its own work copy on a branch `avalon/wt-…`. This is the first model call.
2. **Checks.** Avalon looks at which files changed, and runs the sample project's test.
3. **Review.** A new session reads the change. This is the second model call.
4. **Merge** into the sample project, and the test runs once more.

Watch it:

```sh
avalon get quests                  # all cards
avalon get blocked                 # why a card is waiting
avalon get events --since 1h       # what the scheduler did
```

Until the scheduler has run once, the first two are refused with `quest-board.json not published yet`. The demo card takes at least eight minutes: one step a minute. If it does not move, read [Troubleshooting](troubleshooting.md). When it is done, go on with [your own project](your-project.md).

## One tool is enough

The settings name Claude as the default builder. When Claude is not installed or not signed in, another connected AI tool is its **stand-in**.

- **Review.** With one tool, the same tool reviews in a new session, with a model one level higher if there is one. The closing summary says `same-vendor review`.
- **Used-up quota is something else than "not connected".** The default tool keeps its card and the [quota gate](quota-gate.md) decides.
- **No tool at all.** Cards wait, and the reason lists what each tool is missing.

## Without the background services

The scheduler starts nothing when the last look at your tools is older than 15 minutes. After an install with `--no-services`, start the [programs by hand](install.md#start-by-hand). Setup and doctor then say `FAIL site-answers` until the site runs. Cards do not need the site. To refresh the reading once:

```sh
AVALON_AUTOMATION=usage ~/.local/share/avalon/core/skills/dispatch/dispatch who --due
```

## Options

| Option | Default | What it does |
|---|---|---|
| `--yes`, `-y` | off | Takes the default for every question that no other option answers |
| `--interface-language LANG` | `en` | What you read |
| `--work-language LANG` | `en` | What the models write |
| `--demo` / `--no-demo` | asks; with `--yes`, no card | Opens the first card, or skips the question |
| `--permission-mode auto` | | Accepted for old scripts, does nothing. Other values are refused: there are no permission modes yet |

You can run setup again. It keeps an existing sample project. It ends with exit code 1 when there is no usable tool or your home folder cannot be written, and with 2 for a permission mode.

## How sign-in is checked

Avalon asks each tool. It does not print, copy or send a token.

| Tool | How | If it cannot tell |
|---|---|---|
| Claude Code | `claude auth status` | Counts as usable |
| Gemini | No free way to ask | Counts as usable |
| Codex, Grok | Whether there is a token in the tool's sign-in file | Counts as not signed in |
