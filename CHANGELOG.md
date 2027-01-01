# Changelog

Notable changes to Avalon. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions are `0.MINOR.PATCH` tags such as `v0.1.0`. Before 1.0 a minor release may change interfaces and settings; a patch
release only fixes things. `avalon update --auto-patch on` relies on that rule.

## [Unreleased]

## [0.2.0] - 2027-01-01

Still experimental. No real job has run on a Mac yet.

### Added
- On Linux, your project's tests run in a sandbox: with an empty home folder, and by default without the network. Where `bwrap` does not work, they still run without one.
- On macOS, Claude's jobs run in the sandbox of the system. Avalon tries it before every job and starts nothing when it does not hold. Run the [self-check](docs/macos.md) first.
- On macOS, the services find the programs of your terminal and take over its proxy and certificate settings. A card keeps the Mac awake; time asleep does not count for its time limits.
- `avalon open` signs in a browser on the same machine.
- Goals page: talks, memory, files, settings and editing of milestones. It needs the HTTP API to be switched on.
- Projects whose main branch is not called `main`. Cards wait while the project folder is on another branch or has uncommitted changes.
- Traces can carry the GenAI attributes of OpenTelemetry ([Tracing](docs/tracing.md)). Off by default.
- The offline rule simulator can replay whole weeks (`python3 -m sim weeks`).

### Changed
- Tests that need the network need `"network": "host"` in `test_sandbox` of the project. For downloads before the tests, `fetch` is enough.
- A model that your AI tool no longer offers is replaced by the one that now has its role.

### Fixed
- `install.sh` repairs a run that was cut off, and finds the folder and the port of the earlier install.
- `avalon update` checks the new version in a separate folder. If it is killed while it replaces the files, the next run puts the old ones back.
- Cards that grow out of a card of a goal stay in that goal, and count for its budget.
- A test run that was cut off is reported as "no result", not as failed tests.
- A broken settings file no longer stops the scheduler: the last valid version is used, and your text is kept.

### Security
- The build sandbox on Linux hides the service folders of the machine (`/run`), as the sandbox for tests does.
- The shared folder of the test line is read and written without following links.
- File names with accents, other letter case or line breaks get the same scope and lock checks as all others, also in a later review.
- Git hooks that a project keeps in its repository are locked: a card changes one only when its contract names the file. They run outside the sandbox at a merge.
- Connections without a sign-in can no longer fill the site and lock you out.

## [0.1.0] - 2026-12-27

First public release. Experimental: not ready for real work.

### Works today
- Read-only demo mode: the board with sample data.
- `install.sh`, `avalon setup` and `avalon doctor` on Linux.
- A first card on a new install, from setup to its merge into the sample project (tested with a fake Claude, not yet with a paid model).
- First part of the `avalon` command line, quest and goal endpoints under `/api/v1`, offline rule simulator.

### Known gaps

The full list is in [Limits](docs/limits.md).

- No browser sign-in for a local install, so only demo mode shows the board.
- No sandbox on macOS: builds are refused, whichever AI tool does them.
- Your project's tests run without a sandbox.
- Some messages are in Traditional Chinese.
