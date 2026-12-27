# Contributing to Avalon

Avalon is young. Its insides still change from day to day, and it is written by coding agents that run through Avalon itself. That is why pull requests are **not accepted yet**. They are closed without a review.

This will change after the first usable release, which is planned for January 2027.

## What helps now

Open an **issue** when something does not do what the documentation says, or when a page is wrong. Read [Troubleshooting](docs/troubleshooting.md) first. Then tell us your system, the AI tool and its version, the output of `avalon doctor`, and the lines of `avalon -o wide get events --quest ID`.

Open a **GitHub Discussion** for everything else:

- You have a question that the pages do not answer.
- You run AI coding agents in another way, and something is missing here.
- You have an idea for a Git platform, a test runner or another AI tool.

**Do not post secrets.** Logs can contain parts of your code and what your tests print. Read them before you paste them, and leave out tokens and private paths.

For a security problem, open neither. Use **Security → Report a vulnerability** on the repository page.

## If you want to read the code

Start with [How it works](docs/how-it-works.md) and [Kinds of cards and their steps](docs/quest-kinds.md). The [documentation index](docs/README.md) has a part for developers.

To run one test file: `tests/run.sh tests/test_doctor.py`. You need Linux ([Tests](tests/README.md)).
