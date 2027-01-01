# Doctor

Status: **experimental**

`avalon doctor` answers two questions: is this install safe, and can it work? It runs ten checks and prints a next step for each. It changes nothing.

```sh
avalon doctor                 # the checks
avalon doctor --json          # the same for programs: a list of {check, level, detail, next}
avalon doctor --port 8791     # look at another port than the installed one
avalon doctor --sandbox       # macOS only: five minutes, tries what a job can reach
```

The exit code is 1 when a check says `FAIL`. Warnings do not count.

## The checks

| Check | It complains when | What to do |
|---|---|---|
| `root` | **FAIL**: Avalon runs as root | Use a normal user account |
| `passwordless-root` | **WARN**: the account can become root without a password. Doctor only lists the rules (`sudo -n -l`); it runs nothing as root | Use an account without that right, or require a password |
| `site-bind` | **FAIL**: the site can be reached from other machines and no sign-in is declared | Let it listen on `127.0.0.1`, or put a sign-in in front of it and [declare it](#declare-a-sign-in-in-front-of-the-site) |
| `sandbox` | **FAIL**: the sandbox for builds cannot start. On macOS also when the token file for jobs is missing. When it works, the line says what a build by Claude can change, and how builds by the other tools run; the network stays open | On macOS: [Sandbox on macOS](macos.md#when-a-job-is-refused). Else: [Troubleshooting](troubleshooting.md#3-doctor-says-fail-sandbox-or-a-card-parks-with-bwrap-or-build-exited-1) |
| `test-sandbox` | **WARN**: the sandbox for test runs does not start, or only partly works; the line gives the reason. Without it, tests written by an AI run with this account's access. Also names each project whose `test_sandbox.mode` is `off` | [Test sandbox](settings/projects.md#test-sandbox) |
| `metadata` | **WARN**: the address `169.254.169.254` answers. On a cloud machine it can hand out credentials. Also when the test could not run | Block the address for this account with a firewall rule |
| `permission-mode` | **WARN**: an old `permissions.json` names a mode that nothing enforces | Delete the file |
| `site-answers` | **FAIL**: nothing answers on the site's port, the site answers with an error, or another program uses the port. The answer `401` is fine | Start the site with the printed command |
| `ai-tools` | **FAIL**: no AI tool can take a card now. Either the last reading is older than 15 minutes, or no tool is installed, signed in, verified and above its [quota floor](quota-gate.md) | Follow the printed step: refresh the reading, sign in, or wait for the reset |
| `scheduler` | **FAIL**: the last round of the scheduler is older than 5 minutes, or none has ever run. **WARN**: it is paused, a value in [`scheduler.json`](settings/scheduler.md) cannot be used, or Avalon was installed less than 5 minutes ago and the first round is still to come | Run one round with the printed command and read what it says |

`--sandbox` runs another program instead of the ten checks: the [self-check of the macOS sandbox](macos.md#check-it-on-your-mac). It does make things, a test folder and a fake
keychain item for example, and removes them at the end. It asks before it starts. `--files` leaves out the keychain, apps, the clipboard and background jobs; `--yes` does not ask.
On Linux it only says that this is not a Mac.

Doctor sends no token and starts no model.

A tool that is signed in with only an API key never shows a quota. `ai-tools` passes then, and the line says that it takes one card at a time ([Limits](limits.md#subscriptions-plans-and-api-keys)).

## Declare a sign-in in front of the site

If you reach the site from other machines through a sign-in that you set up yourself, such as a reverse proxy with a login, say so in `~/.config/avalon/doctor.json`:

```json
{"front_login": true}
```

The environment variable `AVALON_FRONT_LOGIN=1` does the same. **Avalon cannot check that the sign-in is real.** It believes you.

## How it finds out

- The port: `--port`, else `HUB_WEB_PORT`, else the port in the installed service, else 8790.
- Doctor measures the scheduler's first five minutes from the modification time of `~/.config/avalon/paths.json`. The installer keeps that file when services are enabled later.
- The addresses: `/proc/net/tcp` and `/proc/net/tcp6`. Without them, on macOS, the check warns that it cannot tell.
- The metadata address: one connection attempt from inside the sandbox, with a limit of one second.

The code is `orchestration/doctor.py`.
