# Troubleshooting

Status: **experimental**. The problems you are most likely to meet on the first day.

Start with these three. They change nothing:

```sh
avalon doctor                           # is this machine ready?
avalon get blocked                      # why is my card waiting?
avalon -o wide get events --since 1h     # what did the scheduler do, and why?
```

If `avalon` is not found, see [1](#1-avalon-command-not-found). Commands below that use `~/.local/share/avalon` assume the default install folder.

## 1. `avalon: command not found`

**Cause.** The installer links the command in `~/.local/bin`, and only if that folder is already on your `PATH`.

```sh
~/.local/share/avalon/core/bin/avalon doctor          # works right away
export PATH="$HOME/.local/bin:$PATH"                  # add this line to your shell profile, then:
ln -s ~/.local/share/avalon/core/bin/avalon ~/.local/bin/avalon
```

## 2. The browser says that it is not signed in

**Cause.** You opened the address yourself, or the sign-in has ended.

Run `avalon open` in a terminal on the same machine. It prints a link that works once, for two minutes ([Install](install.md#good-to-know)). To see the board with sample data, use [demo mode](demo-mode.md).

## 3. Doctor says `FAIL sandbox`, or a card parks with `bwrap` or `build exited 1`

**Cause.** On Linux, builds need Bubblewrap (`bwrap`), whichever AI tool does them. Without it Avalon refuses them and calls no model. On macOS the reasons are different: see [When a job is refused](macos.md#when-a-job-is-refused).

```sh
sudo apt-get install -y bubblewrap        # Debian, Ubuntu; use your system's package manager elsewhere
bwrap --ro-bind / / true && echo works
```

If the second command fails with `setting up uid map: Permission denied`, your system does not let normal programs create user namespaces. Ubuntu 24.04 does this by
default. An AppArmor profile that allows it for `bwrap` alone:

```sh
sudo tee /etc/apparmor.d/bwrap >/dev/null <<'EOF'
abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
}
EOF
sudo apparmor_parser -r /etc/apparmor.d/bwrap
```

This lets every user on the machine use `bwrap` to create user namespaces. Decide whether that is acceptable for you.

If Avalon tried a card while `bwrap` was missing, it **gives that AI tool no builds for 24 hours**, also after you have installed it. End the pause and start the card again:

```sh
rm ~/.local/share/avalon/state/dispatch-runtime/read-guard.json
avalon resume ID build --cause other --why "installed bubblewrap"
```

## 4. The card waits: the quota reading is old or unreadable

**What you see.** `quota data is …s old`, `quota reading is older than 30 min`, or doctor fails `ai-tools` with "the last reading of the AI tools is … minutes
old".

**Cause.** The scheduler starts nothing on an old reading. The usage service refreshes it every 10 minutes. It is not running if you installed with
`--no-services`.

```sh
AVALON_AUTOMATION=usage ~/.local/share/avalon/core/skills/dispatch/dispatch who --due
systemctl --user status avalon-usage.timer        # with services: is it active?
```

If the reading stays unreadable, run `claude` once, check that you are signed in, and run `claude -p /usage`. It must print percentages. With only an API
key it does not: read [Limits](limits.md#subscriptions-plans-and-api-keys) before you go on.

## 5. `waiting for claude quota until …`, although there is quota left

**Cause.** The scheduler cannot find `claude`. On Linux the scheduler service looks only in `~/.local/bin`, `~/.local/node/bin` and the system folders.
An installation through `nvm` or a custom npm folder is somewhere else. Avalon then reports a missing AI tool as used-up quota. This is a known
fault.

```sh
command -v claude                                                  # where is it?
ls -t ~/.local/share/avalon/state/quest-runs/logs/*.build.*.log | head -1 | xargs cat
```

If the log says `claude 現在不可調度:沒有安裝` ("not installed"), give the service your own `PATH`:

```sh
mkdir -p ~/.config/systemd/user/avalon-scheduler.service.d
printf '[Service]\nEnvironment="PATH=%s"\n' "$PATH" > ~/.config/systemd/user/avalon-scheduler.service.d/path.conf
systemctl --user daemon-reload
```

The card tries again after the next quota reading. That can take 10 minutes; the time in the message does not matter.

## 6. The card stays in the queue: `P2 is not live yet` or `brief missing`

**Cause.** Only `P0` and `P1` start with the shipped settings, and a card without a `brief` never starts. `avalon plan` reports neither as a problem.

```sh
avalon set priority ID P1 --why "start this now"
```

For the brief, put this in `brief.json` with your own text (no file names or function names, in your interface language) and apply it:

```json
{"brief": {
  "what": "Fix the cart total so a discount is applied once.",
  "why": "Customers with a discount are charged too little.",
  "steps": ["Fix the calculation.", "Add a test for a discount.", "Run the tests."],
  "see": ["A 10 percent discount on 100 gives 90."],
  "scope": "Only the cart calculation and its test."
}}
```

```sh
avalon apply -f brief.json --id ID --why "add the brief"
```

## 7. The card stays in the queue: `CPU pressure`

**Cause.** The machine is busy. New cards wait until the pressure is below the limit. That is normal while a test suite runs.

```sh
cat /proc/pressure/cpu        # the first number, avg10, must be below 20
```

On a small machine that is always busy, raise `psi_cpu_max` in `~/.local/share/avalon/core/orchestration/scheduler.json`. That file blocks `avalon
update` while it is changed ([Costs and quota](costs-and-quota.md#how-to-cap-it)).

## 8. `unknown project`

**Cause.** The name in the card is not in `projects.json`, for example because [the project was removed](your-project.md#remove-a-project), or the file is invalid, and Avalon goes on with an older version of it.

```sh
python3 ~/.local/share/avalon/core/orchestration/schema_check.py
```

Every line must start with `ok`. Then compare the name in the card with the file `~/.config/avalon/private/settings/projects.json`
([Your project](your-project.md#3-register-the-project)).

## 9. Tests pass in my folder and fail in Avalon

**Cause.** Avalon tests a new git worktree. Files that git ignores are missing there: `node_modules`, `.venv`, `.env`, generated files. On Linux the tests also have no network by default, so a test
command that downloads something, such as `npm ci`, fails.

```sh
avalon logs ID --fail                                              # the failed tests, for unittest output
ls -t ~/.local/share/avalon/state/quest-runs/logs/ | head          # all logs, newest first
```

Check the command in a clean worktree as shown in [Your project](your-project.md#2-check-the-test-command-the-way-avalon-runs-it), and download packages with `test_sandbox.fetch`.

## 10. `project shop waits: …`, or `merge failed`

**`project shop waits: …`.** The registered folder is on another branch than the project's `default_branch`, has uncommitted changes in files that Git tracks, or
has no branch with that name. Avalon starts no model and merges nothing until that is over, and leaves the folder as it is.

```sh
cd ~/avalon-projects/shop && git status --short --branch
```

Commit or stash your changes, check out the default branch, or correct `default_branch` in the [project settings](settings/projects.md#integration-modes). The card
then goes on by itself. To avoid the wait, register a clone nobody works in.

**`merge failed`.** Usually a conflict with a change that was merged in the meantime, or a new file in the folder that Git does not know and the card also adds. The
card's branch is kept. For a conflict, merge your default branch into the card's work copy (`git worktree list` shows its folder), solve it and commit. Move an
unknown file away. Then:

```sh
avalon resume ID scope --cause other --why "solved the conflict"
```

`resume ID scope` runs the tests and the review again, without a new build.

## Also worth knowing

| You see | Meaning |
|---|---|
| `No module named 'yaml'` | A YAML card needs PyYAML. Use a JSON file |
| `no AI tool is connected` | No usable tool. Run `avalon setup`. If Codex is your only tool, see [Limits](limits.md#vendors) |
| `unrecognized arguments: -o json` | The option goes before the verb: `avalon -o json get quests` |
| `escalate … files outside allowed_paths` | The scope was widened and the card went on. Check the change |
| `寫死數增加:` and a file name | The change adds a path such as `/home/<name>/…` to a `.py` or `.sh` file. Avalon's guard for its own code also stops this in your project. The builder gets the finding and tries again. If the path has to stay, put it in a settings file of another type |
| `file over its size limit` | Your project has a [size budget](settings/projects.md#file-size-budget), and the change makes a file longer than it allows |
| `-` in the column `vendor` of `avalon get quota` | A known fault: the name of the vendor is missing. `~/.local/share/avalon/core/skills/dispatch/dispatch quota` shows it |
| A commit that undoes a merge, then the same merge again | The [rescue](rescue.md#a-change-that-was-undone) tried the change again after another commit reached the project's `default_branch` |
| `git diff main...avalon/wt-… failed` | The project has no branch with the name in `default_branch` (`main` if you left it out). Add `"default_branch": "master"` (or its name) to the project |
| `not updated: … commit(s) that are not in the public version` | [When the update stops](install.md#when-the-update-stops) |
| `waiting_for: {"kind": "confirm", …}` at a finished card | It is finished. The board only offers to mark it as confirmed. You need not do anything |
| `quest-board.json not published yet` | The scheduler has not run yet. Wait a minute, or [start it](install.md#start-by-hand) |
| Chinese text in a message | Not fully translated yet ([Limits](limits.md#language)) |

## Stop everything

```sh
touch ~/.local/share/avalon/state/scheduler.off        # nothing new starts and nothing moves on
```

A job that is already running finishes by itself. Remove the file to continue.

## Report a problem

Open an issue on GitHub with the output of `avalon doctor` and the lines of `avalon -o wide get events --quest ID`. Read them first: logs can contain parts of your code. Leave out tokens
and private paths. For a security problem do not open an issue: use **Security → Report a vulnerability**.
