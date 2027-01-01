# Questions and answers

Status: **experimental**. The answers describe what the code does today, not what is planned. "We saw" means: on a fresh Linux install, with a fake model instead of a paid one.
If the code and this page disagree, the code is right and the page is a bug: please report it.

## Safety

### Can I run this on my work laptop?

Better not yet. Code that an AI has just written runs in a sandbox, for the build and for your tests, but the sandbox leaves many files readable, and builds can reach your network.
Use a virtual machine, a spare computer or a separate account that holds no production credentials. The [security model](security-model.md) lists what is protected and what is not.

### You say "sandbox". What is in it?

Two things, on Linux: the **build** step, whichever AI tool does it, and your project's tests. Both use `bwrap`. A build by Claude can write only its work copy, its own conversation folder, Claude's sign-in file and temporary files. Other tools can write their own settings folder instead. The rest of your home folder is hidden.
The network is open to builds. [Tests](security-model.md#the-test-sandbox-linux) get no network by default. Files outside your home folder can still be read. Reviews by Claude or Gemini have no sandbox. Reviews by Codex and Grok use the sandbox of the tool.
On macOS only jobs of Claude run in a sandbox, [another one](macos.md), also those that only read. Other tools cannot write code there, and your tests run without a sandbox.
If the sandbox cannot start, the build is refused, but tests still run, without one. With `test_sandbox.mode` `off`, or a `bwrap` that can only do the basic part, tests can read your home folder. The code is in `skills/dispatch/claude_sandbox.py` (builds) and `orchestration/test_sandbox.py` (tests).

### Does it change anything outside its own folder?

Yes, a little. It makes a command link in `~/.local/bin`, settings in `~/.config/avalon`, a cache in `~/.cache`, and four user services.
In `~/.claude/projects` it makes one conversation folder for each work copy. `avalon uninstall` does not remove those.

### What about instructions hidden in an issue or in the code?

Assume that a model can be talked into things. For cards opened through the API, the prompt says that their text is data from outside, and the API is off until you switch it on. A card that you paste together yourself has no such mark.
What helps is what the process cannot reach. That is why the first answer on this page is "not yet".

## Does it work?

### What stops the AI from deleting the tests that fail?

For Python tests in `tests/`: a check that compares the test names before and after. A lost test sends the card back, unless the card allows it by name. We saw it stop a fake builder that removed one.
**For other languages it does not work.** We saw a deleted `cart_test.go` get merged. Only whole files deleted under `tests/` are noticed there. Emptying a test, or marking it as skipped, is not caught reliably in any language.

### A review by another AI guarantees nothing.

Correct. It lowers the risk, and that is all we claim. The order matters more: your tests run before the review and again after the merge, and those are your tests, not an opinion.
With one vendor connected, the reviewer is the same vendor in a new session, one model higher if there is one, and the card's summary says `same-vendor review`.

### What does `allowed_paths` do if the card can still change other files?

Less than the name says. The first time a card touches a file outside the list, Avalon raises the card one grade, adds the file to the list and goes on to test and review. We saw an unrequested change to a README get merged that way.
A few names are refused unless the card lists them, for example `.env`, key files, `CLAUDE.md` and `.claude/`. If a file must never change, protect it on your Git host and use the mode that only pushes a branch.

### Is it really unattended?

No. On the maintainer's server, 443 cards were merged between 4 and 24 December 2026, and parked cards were resumed by hand at least 139 times. In the last weekly report, 5 of 36 parked cards were put back to work by Avalon itself.
What you get is a queue that goes on while you are away, and that stops with a reason instead of guessing.

### Those numbers are from your own project.

Yes. All but one of those cards changed Avalon itself, the project it knows best. There are no numbers from other people's projects, and no comparison with doing the same work by hand. Treat the numbers as a log, not as a benchmark.

### Does it work for Go, TypeScript or Java?

It runs any test command and looks at the exit code. It understands the output of Python's `unittest` only. With other tools it cannot tell a flaky test from a real failure, and it undoes the merge in both cases.
Dependencies that are not in Git have to be installed by your test command. No project in another language has been run end to end.

### Can it break my main branch?

For a short time, yes. Avalon merges into your local branch and then runs the tests again. If they fail because of the card, the merge is undone. When another commit reaches the branch later, it may try the **same** change again, at most twice, so the branch can go bad three times before the card stays parked.
For a shared repository use `integration: remote_branch`: Avalon then pushes a branch and never merges.

## Money and vendors

### What does one card cost?

At least two model calls: one build and one review. A failed check adds calls. With tests that could never pass, we counted four builds before the card was parked. A `heavy` card adds a planning call and its own child cards. For the first cards of your own project use `dev`.
We do not publish a price per card, because we have not measured it on other people's code.

### Can it burn through my quota overnight?

It can use a lot of it. It starts a new card only while some of your 5-hour and weekly window is left, and it runs two cards at once by default. It keeps a floor, the part that cards never use, but the floor shrinks to zero towards each reset, so do not count on having quota left.
With an **API key** there is no window to read, so there is no check and **no spending cap**. Set a limit at the vendor. `touch ~/.local/share/avalon/state/scheduler.off` stops everything that has not started.

### Does it call a model when I am not using it?

On a new install, no. Each call has to name a card, a person or an automation, and every automation starts switched off. `state/spend-origins.jsonl` has one line per call, refused ones included.
One weakness: if that check itself crashes, the call goes through with a warning (`cmd_ask` in `skills/dispatch/dispatch`).

### Is this allowed by the vendors?

Read their terms, and do not take our word for it. This is what we read on **24 December 2026**, and it has changed before:

- **Anthropic:** advertised subscription limits "assume ordinary, individual usage". Other developers may not offer Claude sign-in or route requests through subscription plans for their users. An end user signing in to the unmodified Claude Code with their own subscription is explicitly not restricted ([source](https://code.claude.com/docs/en/legal-and-compliance)).
- **Google Antigravity:** headless use, and use as a tool of another program, are listed as permitted. Using its credentials in other software is not ([source](https://antigravity.google/terms?hl=en)).
- **OpenAI:** API keys are "the right default for automation". Sign-in with a ChatGPT account in automated runs is described as an advanced path, and not for public repositories ([source](https://learn.chatgpt.com/docs/non-interactive-mode)).

Avalon starts the vendor's own program, signed in by you. Running it all night may not be "ordinary use". That judgement, and the risk to your account, are yours.
One person's subscription is for that person's work: do not use it for a team.

### What is sent to whom?

The card and the files the tool decides to read go to the vendor that builds. The change, up to 60,000 characters, goes to the vendor that reviews, which is a **different** company if you connected one. Avalon has no server and sends no usage reports.

## The project

### Why not use my coding tool directly, or a few terminals and `git worktree`?

For one task, do that. It is faster. Avalon only starts to help when you have a queue: it waits for quota, keeps two cards from editing the same file, tests again after the merge and keeps a record. If you like to watch the agent work, this is the wrong tool.

### Why such a rigid pipeline?

The checks at the end are fixed. How the agent does its work is not: it gets the card and a work copy, and it can go about it as it likes.

### Was this written by AI?

Yes, nearly all of it: about 52,000 lines of Python and 57,000 lines of tests. One maintainer decides what is built, and the changes go through the pipeline described here. We do not claim that a person has read every line.
That is a good reason to look at the code before you trust it. Start with `orchestration/pipelines.py`, `orchestration/steps/` and `skills/dispatch/claude_sandbox.py`.

### Why is some of the text in Chinese?

The project began on a private server where Traditional Chinese was the working language. The user documentation is in English. The prompts are in English when you choose English. The comments in the code were translated in December 2026. Some messages and the prompt that plans a `heavy` card are not translated yet.

### What if I want to leave?

`avalon uninstall`. Your code is in your own Git repository, as normal commits. Cards, logs and settings are plain JSON files. Uninstall keeps logs and settings, but **deletes the list of cards**, `core/backlog/tasks.json`: copy it first if you want it. The commit messages are poor, for example `Edit cart.py (+1 -0)`, so squash or rewrite them if you care about history.

### What if the maintainer stops?

It is one person's project, without a company, funding or a support promise. The licence is Apache 2.0, so you can keep and change it. Do not build something on it that needs a guarantee.

### Why are pull requests closed?

The inside still changes every day, and one person cannot review outside changes with care. Bug reports and ideas help more right now.

### What do the words mean?

| Word | Meaning |
|---|---|
| card | one unit of work. Commands and file names call it a *quest* |
| contract | the part of a card that a program checks: files, size, when it is done |
| brief | the part of a card written for people |
| round | one build and the checks after it |
| parked | stopped, because no automatic step is left. The branch is kept |
| rescue | the scheduler puts a parked card back to work by itself, at most twice for each card |
| resume | a person does it |
| mothership | a `heavy` card that a model splits into child cards |
| AI tool | a vendor's command-line program, for example Claude Code |

All of them: [Glossary](glossary.md).
