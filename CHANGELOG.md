# Changelog

Notable changes to Avalon. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versions are `0.MINOR.PATCH` tags such as `v0.1.0`. Before 1.0 a minor release may change interfaces and settings; a patch
release only fixes things. `avalon update --auto-patch on` relies on that rule.

## [Unreleased]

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
