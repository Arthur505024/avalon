# Sandbox on macOS

Status: **experimental**. The self-check blocked all it tried on GitHub's macOS 15 and 26 machines. **No real Claude job has run in it on a Mac yet.** Run the [self-check](#check-it-on-your-mac) on each Mac before you give it work.

What that check showed on 2026-12-30, on macOS 15.8.3 and 26.7.3 (Apple silicon), the same on both: 43 of 46 tries were ok, and nothing was open that must be closed. Two proved nothing: `ps` did not work outside either, and the clipboard was empty.
One tool does not work inside: the C compiler. Not tried yet: a Mac that a company manages, and macOS 27. The rules are also tested on Linux, with a model of the macOS sandbox.

On a Mac every job of Claude, also one that only reads, runs inside Seatbelt, the sandbox that is built into macOS (`/usr/bin/sandbox-exec`). The whole Claude program is inside. There is nothing to
install and no administrator right is needed. Apple calls the command deprecated, but Codex, Claude Code and other tools use the same sandbox. **Before every job Avalon tries the sandbox.
If one thing that must be closed is open, the job does not start.** If the rules change between that try and the start, Avalon tries the new ones first.
There is no switch to turn the sandbox off: the file `claude-sandbox.off` works only on Linux.

## What a job can reach

| | Read | Change |
|---|---|---|
| The work folder | yes | yes; a job that only reads: no |
| A private home and temporary folder, one per work folder, in `<state>/mac-sandbox` | yes | yes |
| The test-slot folder `~/.cache/avalon-cpu-slots`, if it exists | yes | yes |
| Programs of the system, Homebrew and Xcode; known tool folders in your home folder (`~/.nvm`, `~/.pyenv`, `~/.rustup`, `~/.local/bin` and so on) | yes | no |
| The `.git` of the main repository, and the `AGENTS.md` that the task names | yes | no |
| In the work folder: `.git`, `.mcp.json`, `.claude/settings.json`, `.claude/settings.local.json`, `.claude/hooks`, `.codex`, `.grok`, `.gemini` | yes | no. Programs outside the sandbox obey them later |
| The rest of your home folder, other disks, `/tmp`, data of other apps | **no** | **no** |
| Keychain, clipboard, SSH agent, Docker; opening or steering apps; new background jobs | **no** | **no** |

## What is not protected

- **The network is open.** A job can send out what it can read. It reaches the internet, programs on this Mac (a database, `kubectl proxy`) and any private network you are connected to, for example through a VPN.
- Somebody can guess a path and learn whether it exists and how big it is. Names and contents stay closed.
- A process that a job leaves behind lives on, still inside the sandbox.
- A program written for it could wake a background job that is **already installed**.
- An error in macOS itself. The job shares the system with you.
- Your project's `test` and `build` commands run **without** a sandbox on a Mac.
- Other AI tools. Codex, Grok and Gemini get no jobs that write on a Mac. Codex and Grok have a sandbox of their own for reading, which hides no sign-ins; Gemini has none. Do not sign in to Gemini on a Mac with files that a model must not read.

What works differently inside:

- Only the variables for language, time zone, proxy and certificates go in, and those of Avalon that hold no secret.
- `$TMPDIR` works, `/tmp` does not. `ps` and other programs that run as root do not start.
- The C compiler (`cc`) did not work in the check above. Expect that Claude cannot build C code or packages with C parts. Your `test` and `build` commands run outside and are not affected.
- macOS allows no sandbox inside a sandbox. Switch it off for Chrome, SwiftPM and other tools that bring one. If a policy on this Mac switches on Claude's own sandbox, Avalon starts no Claude job.

## Start on a Mac

1. You need Python 3.11 or newer (`python3 --version`). The one that comes with macOS is older; Homebrew and python.org have a newer one.
2. Get the code with `git clone` and run the [self-check](#check-it-on-your-mac) from that folder: `bin/avalon doctor --sandbox`. This installs nothing.
3. Make the [sign-in for jobs](#the-sign-in-for-jobs).
4. [Install](install.md). macOS says that background items were added. Their names start with `dev.avalon`.
5. Run `avalon setup`, then `avalon doctor`. `sandbox` must be `OK`. `site-bind` and `test-sandbox` warn on a Mac; that is known.
6. Run `avalon doctor` again after 15 minutes. If `ai-tools` says that the reading is old, the background service cannot use your normal Claude sign-in, and no card starts.
7. `avalon setup --demo` runs a first card in a sample project. Keep your own projects in a folder such as `~/code`: macOS guards Documents, Desktop and Downloads separately.

To undo it, [remove Avalon](install.md), delete `~/.config/avalon`, and revoke the token in your Claude account.

## The sign-in for jobs

Your own Claude sign-in is in the macOS keychain. Every program of your account can read it there, so jobs do not get the keychain. They use a token that **you** make. Avalon never makes this file.

```sh
claude setup-token                       # opens the browser and prints a token that is valid for one year; copy it
mkdir -p ~/.config/avalon
(umask 077; pbpaste > ~/.config/avalon/claude-worker-token)
chmod 600 ~/.config/avalon/claude-worker-token
pbcopy < /dev/null                       # empties the clipboard
```

A job cannot read the file. The Claude program gets the token as a variable, and the rules keep its commands from reading it there. Still, think of it as something a job could get at. When you stop using Avalon on this Mac, delete the file and revoke the token in your
Claude account.

## Check it on your Mac

```sh
avalon doctor --sandbox            # about five minutes; it asks before it starts
avalon doctor --sandbox --files    # leaves out the keychain, apps, the clipboard and background jobs
```

It tries each thing outside and then inside the sandbox, and prints a table. It reads only fake secrets that it made itself, removes everything it made, and calls no model. The table is also saved in `~/avalon-mac-check.txt`,
without names or contents. Run it again after each update of macOS.

| Last line | What to do |
|---|---|
| `the sandbox holds` | Go on |
| `do not give this Mac write jobs yet` | Stop. Something was not blocked. Report it [privately](../SECURITY.md) with the table |
| `the check itself did not work` | Some tries gave no answer, so they prove nothing. Give this Mac no write jobs, and open an issue with the table |
| `some tools need work` | All was blocked, but a tool does not work inside. Look for `PROBLEM` and `UNCLEAR`. The C compiler is a known one |

The everyday check is `avalon doctor`. Its line `sandbox` does the same short try as before a job.

## When a job is refused

`avalon doctor` shows the same reason. After you repaired it you can start the job again at once; there is no pause.

| Reason | What to do |
|---|---|
| `no Claude sign-in for workers`, `can be read by others`, `does not hold one token` | Make the token file as above, mode 600 |
| `sandbox-exec not found`, `sandbox-exec did not run`, `the sandbox did not hold` | Run the self-check and open an issue with the table. Do not work around it |
| `policy switches on Claude's own sandbox` | Use a [Linux VM](#the-stricter-way-a-linux-vm) |
| `claude is not on PATH` | Run `install.sh` again after you installed Claude Code |
| `mac-sandbox.json …` | Correct the file, or delete it |
| `the work folder …` | Keep projects in an ordinary folder such as `~/code` |

## Settings: `~/.config/avalon/mac-sandbox.json`

You need this file only when tools are in unusual places. Jobs cannot read it. A mistake in it stops Claude's jobs with a message.

| Field | Type | Default | What it does |
|---|---|---|---|
| `read` | list of full paths, `~/` allowed | `[]` | More folders that jobs may read, for example `~/tools/sdk` |
| `write` | list of full paths, `~/` allowed | `[]` | More folders that jobs may change. The work folder of a job that only reads, and the `.git` of the main repository, stay closed for changes |

Your home folder itself, and folders with sign-ins or data of apps (`~/.aws`, `~/.config`, `~/Library/Keychains` and so on), are refused.

## The stricter way: a Linux VM

Use this when a policy on this Mac switches on Claude's own sandbox, or when a job must not share this Mac's system and account at all. Run all of Avalon in a Linux VM made with [Lima](https://lima-vm.io), **without mounting a folder of the Mac**
(`--mount-none`), and follow the Linux steps in [Install](install.md).

The code is `skills/dispatch/mac_sandbox.py`, with the rules in `mac_sandbox.sb`.
