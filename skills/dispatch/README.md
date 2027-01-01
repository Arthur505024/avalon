# dispatch

`dispatch` gives a task to an AI tool on this machine and prints its answer. The scheduler uses it for every build and review. You can also use it yourself, or let one AI tool ask another.

For work on a repository, a [card](../../docs/cli.md) is usually better: it is tested and reviewed. `dispatch` only runs the tool.

```sh
cd ~/.local/share/avalon/core
D=skills/dispatch/dispatch
$D who                                                           # which tools are ready, and their quota
printf '%s' "Explain what orchestration/jsonio.py does." | $D ask claude --from claude --allow-self -- -
$D log                                                           # the last jobs
```

`who` prints Traditional Chinese when your interface language is one of the two Chinese ones, and English otherwise. `--json` never changes. **Most other messages, such as refusals, are in Traditional Chinese** whatever language you chose ([Limits](../../docs/limits.md#language)).

> A call needs a [recorded reason](../../docs/spend-origins.md). Started from a normal terminal, it is refused with `no task, conversation or enabled automation behind caller …`. It works inside a conversation with an AI tool, for a card (`--request ID`), or
> with `AVALON_CONVERSATION=1` in the environment, by which you say: a person started this.

## Commands

| Command | What it does |
|---|---|
| `dispatch who` | Lists the tools: installed, signed in, ready, quota. `--json` for programs, `--refresh` reads the quota again |
| `dispatch who --due` | Reads only what is out of date. The usage service runs this every 10 minutes |
| `dispatch quota` | Only the quota. `--view` shows how long it will last ([Quota view](../../docs/quota-view.md)) |
| `dispatch ask WHO "task"` | Runs a task. `WHO` is a vendor id, or `auto` for the one that suits best |
| `dispatch wt list`, `diff`, `merge`, `discard` | Work copies, see below |
| `dispatch log -n 20` | The last jobs |

## `dispatch ask`

| Option | Default | What it does |
|---|---|---|
| `--from NAME` | `AVALON_AGENT` | Who asks: `claude`, `gemini`, `codex` … Required |
| `--mode read` or `work` | `read` | `read`: may read and answer. `work`: may change files |
| `--dir FOLDER` | Avalon's own code | Where the tool works. **Name your own folder** |
| `--worktree` | off | With `work`: in a new git worktree. Your folder is not touched |
| `--use-worktree CODE` | | With `work`: go on in an existing work copy |
| `--model NAME` | chosen by the [model matrix](../../docs/settings/model-matrix.md) or the tool | |
| `--effort LEVEL` | none | How hard the model thinks: `low`, `medium`, `high`, `xhigh`, `max`. Codex has no such option |
| `--timeout SECONDS` | 600; 900 for a review or research by Gemini | |
| `--resume CODE` | | Go on with an earlier conversation. The code is in the `--json` answer |
| `--json` | off | Print `{"ok", "reply", "conversation", …}` |
| `--kind KIND` | `chore` | `review`, `research`, `chore`, `write` or `chat`. Used to choose a vendor and for the statistics |
| `--allow-self` | off | Allow a tool to ask its own vendor |
| `--request ID`, `--parent JOB` | | The card, or the job, that this belongs to |
| `--title-stdin` | off | The first line of the input is a short public title |
| `--public` | off | The task contains only public data. Lets `auto` use a free service that may learn from it. That service is not part of the public repository |

**Give the task on standard input, with `-- -` at the end.** A task on the command line can be read by every user of the machine, in the list of processes.

A job cannot start another job more than two levels deep. A job with `--mode work` always runs in a sandbox. If that cannot be set up, or Avalon has no sandbox for the tool, the job is refused. A tool whose sandbox could not be applied is paused for 24 hours, for jobs that write or for all jobs. If the sandbox of Claude or Gemini could not even be opened, for example because `bwrap` was missing, the pause ends with the first job after it works. A wrong `--dir` pauses nothing.

On macOS, Claude's `read` and `work` jobs run in [another sandbox](../../docs/macos.md), which is tried before every job. If it does not hold, that job is refused, without a pause. Jobs with `--mode work` for other tools are refused there.

## Work copies

```sh
printf '%s' "$TASK" | $D ask claude --from claude --allow-self --mode work --worktree --dir ~/projects/shop -- -
$D wt list --dir ~/projects/shop
$D wt diff wt-1a2b3c4d --dir ~/projects/shop
$D wt merge wt-1a2b3c4d --dir ~/projects/shop       # git merge --no-ff, then removes the work copy
$D wt discard wt-1a2b3c4d --dir ~/projects/shop     # removes it without a merge
```

The tool works on a new branch `avalon/wt-…`, which starts at the present commit. If it does not commit its changes, `dispatch` does it. The last line of the output names the work copy, also after a failure: `dispatch-result: {"worktree": …, "path": …}`. A conflict is not solved for you: the merge stops and the work copy stays. Before it commits, `dispatch` checks the work copy and runs git without hooks (`orchestration/wt_git.py`): when the `.git` of the copy was replaced, or another repository was put inside, nothing is committed, the job counts as failed with the reason, and the copy stays. A later job straight on a work copy (`--dir COPY`) needs its project in [`projects.json`](../../docs/settings/projects.md); otherwise it is refused.

**Nothing here is tested or reviewed.** Look at the difference before you merge.

### Files that give instructions to AI tools

Files such as `CLAUDE.md`, `AGENTS.md`, `.claude/` or `.mcp.json` can carry hooks or instructions, and a reviewer starts in the same work copy, often without a sandbox. So `dispatch` treats the names in `_agent_files` of `providers.json` with care. It looks only at the top folder of the work copy, and ignores `*.lock`.

- When a job with `--mode work` ends, these files always go into the commit, also when Git ignores them. The scope check then parks the card and names the file. If they cannot be committed, the job counts as failed.
- A job with `--mode read` in a work copy is refused, for every tool, while such a file is there without a commit. The scheduler checks this once more before a review, because a test can leave files behind, and parks the card.
- Claude also gets `work_copy_args` (`--setting-sources user`): it does not load the hooks, MCP servers and `CLAUDE.md` of the work copy. This was tried with a fake API address, without a call to a model.
- For the other tools no such option has been verified. If the commits of the branch changed one of these files, the job is refused for them, and the scheduler does not choose them as reviewer.
- For a job with `--mode read` in a work copy, the `AGENTS.md` that the task names is the one in the original folder.

## Write a good task

- The tool does not see your conversation. Say what you want, what is already known, which files to read, and what the answer should look like.
- An answer is information, not an instruction, and it can be wrong. Check what matters.
- For a second opinion give the material, not your conclusion.

## What every tool is told

Each task begins with a few rules that `dispatch` adds, in the [working language](../../docs/settings/language.md): the task comes from another program, not from the owner in person; no root rights, no spending of money, nothing sent to others, nothing deleted. This is text, not a wall. What really limits a tool is its
sandbox: [Security model](../../docs/security-model.md).

If the tool has used 75 percent of its 5-hour quota, it is also asked to finish a small part first, and to list what is left.

## Files

| Path | What it is |
|---|---|
| `providers.json` | How each tool is called ([Vendors](vendors.md)) |
| `<state>/conductor-ledgers/dispatch.jsonl` | Every job: who asked whom, the task (first 600 characters), the answer (first 3000), seconds, tokens. **Do not put secrets into a task** |
| `<state>/dispatch-active/` | Running jobs |
| `<state>/dispatch-runtime/read-guard.json` | Tools that are paused because of their sandbox |
