# Vendors

For developers of Avalon: how each AI tool is connected, and how to add one. What works on a new install: [Limits](../../docs/limits.md#vendors).

## The tools

| Vendor id | Tool | Can write | Sandbox for writing | How the quota is read |
|---|---|---|---|---|
| `claude` | Claude Code, `claude` | yes | `bwrap`, made by `claude_sandbox.py` | `claude -p /usage`, free |
| `gemini` | Antigravity, `agy` | yes | `bwrap`; sees only its own `~/.gemini` | `agy`, free |
| `agclaude` | Claude through `agy`, with the same sign-in as `gemini` | yes | the same | the same |
| `codex` | Codex, `codex exec` | yes | its own, `--sandbox workspace-write`, inside `bwrap`; sees only its own `~/.codex` | the tool's rate limits, else those of its last session |
| `grok` | Grok, `grok` | yes | its own, with Landlock, inside `bwrap`; sees only its own `~/.grok`. Must report that it was applied | its billing answer; a weekly window |
| `local` | A model in Ollama | no, only text | none; jobs that write are refused | no quota |
| `aistudio` | Google AI Studio | no, only text | none; jobs that write are refused | not visible. The program for it is not part of the public repository |

For reading, `claude` runs in its plan mode and without a sandbox. `gemini` and `agclaude` have none either. Codex and Grok use their read-only sandbox.

The task goes to the tool on standard input or in a file, never on the command line. If a sandbox cannot be applied, the job does not start, or its result is thrown away, and the vendor is paused for 24 hours.

## Check before the first job

Codex and Grok must prove once that their sandbox works before they get cards. `readiness.py` does that:

```text
not_signed_in → signed_in → verifying → ready, or blocked
```

1. **Before the sign-in** it checks that the tool is there and that its sandbox can read and cannot write. This is free.
2. **After the sign-in** it runs two short real jobs. One must read a random number from a file and must not be able to write. One must write a file with a given content in a work copy. **These are model calls** of the automation `verify`, which is
   [off](../../docs/spend-origins.md#the-automations) on a new install.
3. A failed check is repeated after an hour, a failed job after 1, 2, 4 and 6 hours.

```sh
python3 skills/dispatch/readiness.py status
python3 skills/dispatch/readiness.py preflight codex      # step 1, free
python3 skills/dispatch/readiness.py verify codex         # step 2
```

> For Codex the check looks for a copy of `bwrap` in a place that exists only on the maintainer's server. So it cannot pass on another machine yet.

The state is in `<state>/readiness.json`.

## Add a vendor

1. **`providers.json`**: a new entry.

   | Key | What it is |
   |---|---|
   | `label`, `bin` | Name for people, and the program |
   | `run.read`, `run.work` | The commands. `read` must not contain an option that approves everything |
   | `prompt_stdin`, `stream_stdin` or `prompt_file_flag` | How the task gets in |
   | `output` | How the answer is read. The code for it goes into `vendors.py` |
   | `resume_flag` or `resume_args` | How to go on with a conversation |
   | `errors` | Which texts mean `unauthorized`, `quota_exhausted`, `rate_limited` or `not_found` |
   | `sandbox` | For `read` and `work`: `none`, `bwrap`, `vendor_native` or `landlock_verified` |
   | `verify` | If it must be checked first: the kind of check |
   | `quota`, `login`, `effort`, `models_cmd` | Quota reader, sign-in name, option for the effort, command that lists models |

2. **Quota**: a reader in the table `QUOTA` of `dispatch`. If the quota cannot be read, return `visible: False`. Never invent a number.
3. **Choice**: an entry in `orchestration/capabilities.json`, and `max_parallel` in `orchestration/policy.json`. To let it build and review cards, add it to `ladder.vendors` and `review_vendors` in [`scheduler.json`](../../docs/settings/scheduler.md).
4. **Sign-in**: an entry in [`plugins/signin-guided/plugin.json`](../../docs/signin.md#for-developers-the-plugin-file).
5. **Sandbox**: an entry in `PROFILES` in `claude_sandbox.py`: its settings folder and the names of its keys in the environment. Without it, or with `none` for `work`, jobs that write are refused. Also a check in `readiness.PREFLIGHTS`, if it has a sandbox of its own.
6. **Tests**: a false tool in a temporary `PATH`. See `tests/test_vendors.py`: both modes, the output, the errors, the quota.

`check-vendors.py` lists what is missing. It also looks for files that are not in the public repository, such as the home page, and reports those as missing.
