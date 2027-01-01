# Security policy

## Reporting a vulnerability

Please **do not open a public issue or discussion** for a security problem.

Use GitHub's private reporting instead: on this repository open **Security → Report a vulnerability**. Only the
maintainer can read the report. Include the version (`git -C <install folder>/core describe --tags --always`), your
operating system, and the shortest steps that show the problem. Remove tokens, keys and private logs first.

Avalon is maintained by one person. You will get an answer when the report has been read, but there is no guaranteed
response time and no bug bounty. If you would like to be credited in the changelog, say so in the report.

## Supported versions

Avalon is pre-1.0. Only the newest release (or, before the first release, the newest commit on `main`) gets fixes.

| Version | Fixes |
|---|---|
| newest release / `main` | yes |
| anything older | no: update first (`avalon update`) |

## What Avalon does and does not protect

Avalon runs AI coding agents that execute commands on your computer. Read this before you install it.

- **Run it from a normal account**, never as root, and preferably one without passwordless `sudo`.
- **The site listens on `127.0.0.1` only.** Direct local calls need a token stored in a file only your account can read.
  Do not open the port to a network without a sign-in in front of it.
- **Builds by Claude on Linux** run in a `bwrap` sandbox that limits which files they can change and hides your
  home folder. The network stays open inside it, and Claude's own sign-in file stays readable.
- **Your project's tests** run code a model has just written. On Linux, by default and with a fully working `bwrap`, they run in a
  sandbox without your home folder and without the network. With `test_sandbox.mode` `off`, or a `bwrap` that can only do the basic part, your home folder
  and sign-ins **stay readable**. Where `bwrap` does not work at all, they run **without a sandbox**, as your account.
- **Builds by the other tools** run in the same kind of sandbox. Each tool sees its own settings folder and no sign-in of another tool.
- **Jobs that only read**, such as reviews: Codex and Grok use the sandbox built into those tools. **Gemini has no sandbox, and Claude has none on Linux**:
  they can read whatever your account can read.
- **On macOS** only jobs of Claude run in a [sandbox](docs/macos.md), also those that only read. It is experimental: its self-check blocked all it tried on GitHub's macOS 15 and 26
  machines, but no real Claude job has run in it on a Mac yet. The other tools get no jobs that write there, and your tests run **without a sandbox**.
- Code, web pages and issue text that an agent reads can try to give it instructions. Contracts, scope checks and
  review reduce the damage. They do not make such input safe. The lines that a card adds are searched for secrets of a known form before the tests run.

`avalon doctor` checks several of these on your machine ([Doctor](docs/doctor.md)). The whole picture: [Security model](docs/security-model.md).

## In scope

Examples: reaching the site or the API without the token or a sign-in, a card from the API that changes files outside its token's
paths, a job that gets out of the sandbox where one is promised, a sign-in or token of yours written to a log, a card or a commit by Avalon itself, or `install.sh` / `avalon update` running code from the wrong
place. Problems in the vendors' own command-line tools belong to those vendors.

Not a vulnerability, because it is [designed and documented](docs/how-it-works.md#the-scope-check-is-not-a-wall): a card that you opened yourself changes files outside its
`allowed_paths` and goes on.
