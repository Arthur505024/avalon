# Avalon documentation

Find your question, open the page. Most pages say at the top whether their part is `stable`, `experimental` or `planned`. A word you do not know is in the [Glossary](glossary.md).

## I want to decide whether to use it

| I want to … | Page |
|---|---|
| know in one minute what it is | [Project README](../README.md) |
| ask the hard questions | [Questions and answers](questions.md) |
| see it without installing anything (needs Git and Python) | [Demo mode](demo-mode.md) |
| know what does not work | [Limits](limits.md) |
| know what an agent can read and change on my machine | [Security model](security-model.md) |
| know which data goes to which vendor | [Security model](security-model.md#which-data-goes-to-which-vendor) |
| know what it costs | [Costs and quota](costs-and-quota.md) |

## I want to start

| I want to … | Page |
|---|---|
| install it, or remove it | [Install](install.md) |
| check my AI tools and run a first card | [First run](setup.md) |
| check that this machine is ready | [Doctor](doctor.md) |
| run it on my own repository | [Your project](your-project.md) |
| let Claude write code on a Mac | [Sandbox on macOS](macos.md) |
| fix a problem | [Troubleshooting](troubleshooting.md) |
| update to a newer version | [Update](update.md) |

## I want to understand it

| I want to … | Page |
|---|---|
| follow a card from start to merge | [How it works](how-it-works.md) |
| see every step and every way back | [Kinds of cards and their steps](quest-kinds.md) |
| know why a card is refused when I open it | [Contract admission](contract-admission.md) |
| know how the review decides | [Review](review.md) |
| know why my card waits | [Blocked cards](blocked-queue.md) |
| … for tests | [Test slot](test-slot.md) |
| … for quota | [Quota gate](quota-gate.md) |
| … for another card | [Cards in a chain](chain-unpause.md) |
| know why a model was called | [Spend origins](spend-origins.md) |

## I want to work with it every day

| I want to … | Page |
|---|---|
| list, open, change or close cards | [Command line](cli.md) |
| start a parked card again | [Resume a parked card](manual-resume.md) |
| know which parked cards start again by themselves | [Automatic rescue](rescue.md) |
| see how much quota is left and when it is full again | [Quota view](quota-view.md) |
| approve a change before it is deployed | [Confirm before deploy](confirm-before-deploy.md) |
| cancel a card, or answer one that waits for me | [Card actions](quest-actions.md) |

## I want to change a setting

| I want to … | Page |
|---|---|
| know where settings are and who may change them | [Settings](settings/README.md) |
| add a project, or work with pull requests | [Projects](settings/projects.md) |
| run more cards at once, or change time limits | [Scheduler](settings/scheduler.md) |
| choose which model does which work | [Model matrix](settings/model-matrix.md), [Model tuning](settings/model-tuning.md) |
| open the board in my browser | [`avalon open`](install.md#good-to-know) |
| choose the languages | [Languages](settings/language.md) |
| tell Avalon which plans I pay for | [Plans](settings/plans.md) |
| set hours without new work | [Environments and quiet hours](settings/environments.md) |
| set a goal with a weekly budget | [Goals](settings/goals.md) |
| see my goals and decide what they propose | [Goals page](goals-page.md) |
| see the rules for starting work | [Rules](settings/rules.md) |

## I want to connect something

| I want to … | Page |
|---|---|
| open cards from a script | [HTTP API](api/README.md) |
| use it from Claude Code, Codex or Gemini CLI | [Client kit](client-kit.md) |
| see traces in Tempo or another tool | [Tracing](tracing.md) |
| use it with a team | [Use with a team](team-use.md) |
| know how the sign-in at the vendors works | [AI account sign-in](signin.md) |

## I develop Avalon itself

| I want to … | Page |
|---|---|
| contribute | [Contributing](../CONTRIBUTING.md) |
| run and write tests | [Tests](../tests/README.md), [Test selection](test-selection.md) |
| know what the public edition leaves out | [Public edition](public-edition.md) |
| read what the measuring job writes | [Measurements](measurements.md) |
| compare scheduling rules offline | [Rule simulator](rule-simulator.md) |
| check the bookkeeping | [Conservation checks](conservation.md) |
| start an AI tool without a card, or connect a new one | [dispatch](../skills/dispatch/README.md), [Vendors](../skills/dispatch/vendors.md) |
| record the terminal demo | [Terminal recordings](demo/recording.md) |
| build or change one of the redesigned pages | [New pages](new-pages.md) |
| add a language to a page | [Interface languages](i18n.md) |
| write a report that can be checked | [Report format](report-format.md) |

## Rules for these pages

1. **Docs move with code.** A change to a command, an address or a settings file is done when its page says the same.
2. **Every field is documented**: type, allowed values, default, and one line on what it does.
3. **Status is explicit.** Only `stable` parts promise compatibility.
4. **Plain English for people, exact names for programs.** One name for each thing: the [Glossary](glossary.md) decides.
5. **No private data.** Examples use neutral names.
