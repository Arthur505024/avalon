# Security model

Status: **experimental**. This page says what the code enforces today, not what is planned. There are no permission modes: every card may do the same.

## In short

- Avalon lets AI tools change code and run commands as **your user account**. Treat it like a program that runs code from a stranger.
- On Linux, a **build** by any AI tool runs in a sandbox that limits where it can write. The network stays open. Your home folder is hidden; files
  outside it stay readable.
- On Linux your project's tests run in a [sandbox of their own](#the-test-sandbox-linux). Without a working `bwrap` they run **without any sandbox**. With `test_sandbox.mode`
  `off`, or a `bwrap` that can only do the basic part, your home folder and sign-ins stay readable. The log and `avalon doctor` say so.
- On Linux, reviews by Claude and Gemini run without a sandbox.
- On macOS only jobs of Claude run in a [sandbox](macos.md), builds and reviews. Other tools cannot write code there, and your tests run without a sandbox.
- The best protection today is a separate machine, VM or user account that holds nothing you would mind losing or leaking.

## Who can do what

| Part of the pipeline | Linux | macOS |
|---|---|---|
| Build by Claude | `bwrap` sandbox, see below | [macOS sandbox](macos.md), tried before every job |
| Build by Gemini, or by Claude through Antigravity | The same kind of sandbox, [with other folders](#builds-by-the-other-tools) | **Refused** |
| Build by Codex or Grok | The tool's own sandbox (`--sandbox workspace-write`; Landlock for Grok), inside the same kind of sandbox | **Refused** |
| Claude review (reads the diff) | No sandbox. Claude's `plan` permission mode, which is meant not to change files | The same mode, inside the [macOS sandbox](macos.md). The work folder is read-only |
| Codex review | Codex's own sandbox (`--sandbox read-only`). Avalon does not hide credential folders | Not usable: Avalon's check for Codex asks for `bwrap` |
| Grok review | Grok's own sandbox, based on Landlock. Avalon does not hide credential folders. If it reports that the sandbox was not applied, the result is thrown away and Grok is paused for 24 hours | Not usable: Landlock is a Linux feature |
| Gemini review | **No sandbox** | Same |
| Your `test` and `build` commands | [Test sandbox](#the-test-sandbox-linux) | **No sandbox.** A warning says so |
| Your `deploy` command | **No sandbox.** It runs with the scheduler's environment | Same |
| Git hooks of your registered folder, at a merge | [**No sandbox**](#git-hooks-of-your-project) | Same |
| The scheduler and the site | Your account | Your account |

If the sandbox of a build cannot start, the job is refused, and that tool gets no more builds for 24 hours. The macOS sandbox is tried again before every job, without this pause.

The macOS column was checked against an imitated Mac and by reading the code. On real Macs only the self-check of the sandbox was run: it blocked all it tried on GitHub's macOS 15 and 26 machines. No real Claude job has run in it on a Mac yet.

On Linux, jobs of every vendor are also started with `setpriv --no-new-privs` when `setpriv` is installed. `sudo` and other setuid programs
then do not work inside the job. Your `test` command is started the same way.

## The sandbox for builds by Claude (Linux)

| | Inside the sandbox |
|---|---|
| Can write | The card's work copy, but not its `.git`; the conversation folder that Claude keeps for this work copy, in `~/.claude/projects`, except its `memory` folder; the test-slot folder `~/.cache/avalon-cpu-slots`; a private `/tmp`; and Claude's sign-in file `~/.claude/.credentials.json`, because Claude renews the sign-in there. With a sign-in from the environment (`CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`) that file is hidden |
| Cannot write | Everything else, including your original repository. Claude's settings, hooks, plugins, skills and commands are read-only |
| Hidden | **Your whole home folder**, except Claude's own program, Node.js and Claude's settings, which are read-only. Also Avalon's state, settings, goal files and inbox, and the settings folders of the other AI tools, wherever they are, and `/run` with Docker, the system services and your user services. From `/run` only the file behind `/etc/resolv.conf` comes back, read-only, for name lookup; `/run/user/<uid>` is an empty folder of the job |
| **Still readable** | Files outside your home folder that your account can read, and Claude's sign-in file |
| **Still reachable** | Sockets of services elsewhere outside your home folder, for example in `/var/lib` or `/srv`, and sockets without a file (abstract sockets), if your account may use them |
| Network | **Open.** Includes services on `127.0.0.1` and, on a cloud machine, the metadata address `169.254.169.254` |
| Environment variables | The same as the scheduler's. Do not start the scheduler from a shell that holds secrets |

A project in `/run`, for example on a disk in `/run/media`, must be a git checkout; another folder there is refused. Other programs in `/run`
are not visible; if the AI tool itself is missing inside, the job is refused. If the system replaces the resolver file in `/run` during a
build, the build keeps the old one.

`avalon setup` looks from inside the sandbox and lists which credential folders are hidden and which are readable on your machine.
`avalon doctor` warns when the metadata address answers.

Avalon also uses the test-slot folder outside the sandbox. It follows no link there and changes nothing outside that folder ([Test slot](test-slot.md#files)). A build can still delete or rewrite entries in the folder: that can disturb the order of the queue or let two test suites run at once, but nothing more.

The code is `skills/dispatch/claude_sandbox.py`. The lists are short and can be read in a minute.

If you use Claude outside Avalon while a build runs, Claude may renew your sign-in there. The build can then fail to sign in. Run it again.

A file `claude-sandbox.off` in the state folder switches the sandbox off, for Claude on Linux only. Do not create it. On macOS it does nothing.

### Builds by the other tools

The sandbox is the same, with these differences:

- Instead of Claude's files, a tool sees its own program and its own settings folder: `~/.gemini`, `~/.codex` or `~/.grok`. It can write there, because it renews its sign-in and keeps its conversations there.
- If the program is a link, the link and the real program are visible. If the real program is in your home folder, the files beside it whose names start with its name and a hyphen (its helpers) are visible too, read-only; links among them are not. For a program that is not a link, this applies only to Codex.
- The settings, instructions, hooks and programs that Avalon knows in that folder are read-only (`CONTROL` in the code). **A file that is not on this list, or does not exist yet, can still be added.**
- Claude's sign-in and those of the other tools are hidden, also when they are in environment variables.
- Before a build by Codex, Avalon tries whether Codex's own sandbox starts inside. This uses no quota.
- Local models only answer questions. A build with one is refused.

## The test sandbox (Linux)

It covers these runs, on your machine, of code that nobody may have reviewed yet: the test and build commands of a branch, the tests after a merge, the full run before a deploy, the test suite of the hourly check, the overall check of a heavy card, and the scripts that a report check runs again.

| | Inside, by default, with a fully working `bwrap` |
|---|---|
| Can be read | The system, tool folders such as `~/.local/bin`, and the project's Git data, including its `config` |
| Can be written | The work copy, but not its Git data. An empty home folder and `/tmp`, thrown away after each command. Your registered folder is read-only |
| Hidden | The rest of your home folder with its keys and sign-ins, Avalon's state and settings, other work copies, `/run` with Docker and your user services |
| Network | Only `127.0.0.1` inside the run |
| Environment variables | A short list of names, such as `PATH` and `LANG` |

- **Settings.** `test_sandbox` in the [project's settings](settings/projects.md#test-sandbox) can add folders and variables, give the tests the network (`network`), run a download step with the network first (`fetch`), or switch off the hiding (`mode`).
- **Without a working `bwrap`** (macOS, many containers) the tests still run, as your account, with its files and network. Only the short list of variables is left and, where `setpriv` is installed, no new rights.
- **With only part of it.** Where `bwrap` cannot close the network, the network is open and the rest holds. Where it can only do the basic part, or with `mode` `off`, your
  home folder with its sign-ins **stays readable**, and tests can change files outside the work copy that are not [protected](settings/projects.md#test-sandbox). The first line of the test log says `partial`, with the reason.

**What it does not cover:**

- Tests sent to GitHub Actions (`test_runners` with `ci`, today only for Avalon's own code) run on GitHub's machines, without this sandbox.
- Files outside your home folder that your account can read stay readable, for example in `/etc`, `/opt` or `/srv`.
- A test can still fill the disk and the memory. There is no limit on either.
- Your `deploy` command and the actions after a merge run outside, on the merged code.
- On Avalon's own code, the hourly checks of merged code run outside. Only the test suite that they start runs inside.

## Git hooks of your project

Avalon merges with `git merge` in your registered folder, and Git then starts the hooks of that folder, such as `pre-merge-commit`, `commit-msg` and `post-merge`. **They run outside the sandbox**, as your account, with its files, its sign-ins and the network. With
`integration: remote_branch` this holds for `pre-push`. In a work copy Avalon runs Git without hooks.

If the hooks are files of the repository (`core.hooksPath`, `.husky/`, `.githooks/`, lefthook, pre-commit), a merge can start the version that it has just merged. So a card can change such a file only if its
`allowed_paths` have the exact name of the file ([The scope check](how-it-works.md#the-scope-check-is-not-a-wall)); read that change yourself. **A program elsewhere in the repository that a hook starts is not locked**, for example a script that `package.json` names, or the target of a link in `.git/hooks`.

## Which data goes to which vendor

Avalon calls the vendors' own command-line tools, signed in with your own account. It has no server of its own.

| Sent | To | When |
|---|---|---|
| Card title, note, contract, and the text of the last failure | The vendor that builds | Every round |
| Card title, `done_when`, and the diff (up to 60,000 characters) | The vendor that reviews. **This is another vendor if you connected one** | Every review |
| Whatever files the tool decides to read | The vendor whose tool runs | During the job. Avalon does not filter this |
| Quota questions (`/usage` and similar) | The connected vendors | Regularly, while the usage service runs. Contains no project data |

If a project may only be shown to one vendor, connect only that vendor on this machine. There is no setting for a project yet.

Avalon itself opens these connections:

| Connection | When |
|---|---|
| `api.github.com` | Only when you run `avalon update`, or use the GitHub test runner |
| Your Git remote | Only for projects with `integration: remote_branch`, or the `ci` test runner |
| `models.dev` | The public list of models and prices. The first time only when you run `avalon setup` or the [refresh command](settings/model-matrix.md#first-get-the-list-of-models); after that the usage service asks once a day, after a failure at most once an hour. The request says nothing about you or your projects |
| A server of the sign-in service Cloudflare Access | Only if you set [your own address and application](public-edition.md#sign-in-through-cloudflare-access) for it in `paths.json`. A new install has none, and refuses such a sign-in without asking anybody |

There is no telemetry.

## What stays on your machine

- Your sign-ins at the vendors. The commands and the scheduler ask each AI tool "are you signed in?". For Codex and Grok they look whether a token is in the tool's sign-in file. They do not copy, print or send credentials: see
  [AI account sign-in](signin.md).
- The state folder: card history, prompts, logs, quota readings. Logs contain model output and test output, so they can contain whatever your
  tests print.
- The token of the local site (`state/local-token`, readable only by you).
- Your settings repository (`~/.config/avalon/private`). It is a local git repository without a remote.

## Secrets in your code

Before the tests run, Avalon looks at the lines that a card adds. If one looks like a key or token of a known form, a private key, or a value of 20 characters or more after a word such as `password` or `api_key`, the card is parked. So is a card that adds a file such as
`.env` or `*.pem`. The reason names the file and the kind, never the value. **It knows only these patterns.** A short password passes, and so does a secret that a later commit of the same branch removed again. Keep your own pre-commit hook or your Git host's secret scanning as well. You can check
files by hand:

```sh
python3 ~/.local/share/avalon/core/orchestration/secretscan.py --file path/to/file
```

What the pipeline does refuse, outside a card's scope, is a list of file names that usually hold secrets, such as `.env`, `*.pem`, `*.key` and names
containing `credential` or `secret`.

## The site

- It listens on `127.0.0.1` only. A direct call needs the header `X-Avalon-Local` with the local token, and can only read. Avalon's own programs send this token only when the program that listens on the port belongs to your account.
- **`avalon open` signs a browser in as the owner**, who can read every page and use every button. It prints a link with a code that works once, for two minutes. The site swaps it for a cookie
  (`HttpOnly`, `SameSite=Strict`) and sends the browser on to the board. The local token is never in the link, a page or a log. Avalon stores only keyed hashes of codes and cookies, so they fit no other install.
  A session ends when the browser forgets the cookie, after 30 days, or with `avalon open --revoke`.
- Such a session counts only on this machine, under the name `127.0.0.1` or `localhost`, and not through a proxy. Every change must also come from a page of the site itself (`Origin`).
- Browsers send a cookie to every port of a host. If you open a port of **another account on this machine**, that account gets the cookie, and it can see a link on the command line of the browser. On Linux the
  site therefore accepts neither from a program of another account. macOS does not tell the site who is asking: do not use `avalon open` on a Mac you share with people you do not trust.
- With `ORIGIN`, `ACCESS_TEAM` or `ACCESS_AUD` set to your own sign-in, `avalon open` is off.
- The HTTP API is off on a new install. You switch it on and create tokens that are limited to projects and paths ([API](api/README.md)).
- To reach the site from another machine you have to put your own sign-in in front of it, and that program has to add the header with the local token. The site then stays read-only, unless the sign-in is Cloudflare Access and you entered your own address and application for it. `avalon doctor` fails when the site listens on
  another address and no such sign-in is declared. Avalon cannot check that the sign-in is real.

## Text from strangers

A card can contain text you did not write: an issue, a log, an error message. A model may follow instructions hidden in it. Cards opened through the API
are marked as outside data in the prompt, and the token limits [which files they may change](api/README.md#what-a-token-can-never-do). A card you paste together yourself has no such marking. Read outside
text before you put it in a card.

## Recommended setup

1. Use a separate Linux user, virtual machine or container host for Avalon, without passwordless `sudo`. `avalon doctor` warns about it.
2. Register a separate clone of your repository, not the folder you work in.
3. Keep production credentials off that account. Builds and fully sandboxed tests do not see `~/.aws`, `~/.kube` and `~/.docker`, but most reviews do.
4. Use test credentials and a test database for the `test` command.
5. For shared repositories use `integration: remote_branch` and protect the target branch on your Git host. A person then merges.
6. Leave `deploy` empty until you trust the results.
