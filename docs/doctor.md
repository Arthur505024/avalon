# Doctor

Status: **experimental**

`avalon doctor` answers two questions: is this install safe, and can it work? It runs eight checks and prints a next step for each. It changes nothing.

```sh
avalon doctor                 # the checks
avalon doctor --json          # the same for programs: a list of {check, level, detail, next}
avalon doctor --port 8791     # look at another port than the installed one
```

The exit code is 1 when a check says `FAIL`. Warnings do not count.

## The checks

| Check | It complains when | What to do |
|---|---|---|
| `root` | **FAIL**: Avalon runs as root | Use a normal user account |
| `passwordless-root` | **WARN**: the account can become root without a password. Doctor only lists the rules (`sudo -n -l`); it runs nothing as root | Use an account without that right, or require a password |
| `site-bind` | **FAIL**: the site can be reached from other machines and no sign-in is declared | Let it listen on `127.0.0.1`, or put a sign-in in front of it and [declare it](#declare-a-sign-in-in-front-of-the-site) |
| `sandbox` | **FAIL**: the sandbox for builds cannot start. Always the case on macOS. When it works, the line says what a build by Claude can change, and how builds by the other tools run | [Troubleshooting](troubleshooting.md#3-doctor-says-fail-sandbox-or-a-card-parks-with-bwrap-or-build-exited-1) |
| `metadata` | **WARN**: the address `169.254.169.254` answers. On a cloud machine it can hand out credentials. Also when the test could not run | Block the address for this account with a firewall rule |
| `permission-mode` | **WARN**: an old `permissions.json` names a mode that nothing enforces | Delete the file |
| `site-answers` | **FAIL**: nothing answers on the site's port, the site answers with an error, or another program uses the port. The answer `401` is fine | Start the site with the printed command |
| `ai-tools` | **FAIL**: no AI tool can take a card now. Either the last reading is older than 15 minutes, or no tool is installed, signed in, verified and above its [quota floor](quota-gate.md) | Follow the printed step: refresh the reading, sign in, or wait for the reset |

Doctor sends no token and starts no model.

`ai-tools` also fails when a tool is signed in with only an API key, although cards do start then ([Limits](limits.md#subscriptions-plans-and-api-keys)).

## Declare a sign-in in front of the site

If you reach the site from other machines through a sign-in that you set up yourself, such as a reverse proxy with a login, say so in `~/.config/avalon/doctor.json`:

```json
{"front_login": true}
```

The environment variable `AVALON_FRONT_LOGIN=1` does the same. **Avalon cannot check that the sign-in is real.** It believes you.

## How it finds out

- The port: `--port`, else `HUB_WEB_PORT`, else the port in the installed service, else 8790.
- The addresses: `/proc/net/tcp` and `/proc/net/tcp6`. Without them, on macOS, the check warns that it cannot tell.
- The metadata address: one connection attempt from inside the sandbox, with a limit of one second.

The code is `orchestration/doctor.py`.
