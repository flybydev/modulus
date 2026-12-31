# The modulus chat

`modulus`, in a repository, opens a chat about it. A message goes first to a small, fast agent that answers or does small things at once, and hands larger work to someone better placed: the coder for a change, or a coordinator for a big job. While a coordinator's job is open, your messages go straight to the coordinator.

```bash
cd ~/code/my-project
modulus                               # chat about this repository
modulus -m "fix the flaky auth test"  # open the chat and start it with this message (--message)
modulus --continue                    # carry on the last conversation in this folder (-c)
modulus --resume <session_id>         # resume a specific conversation by ID (-r)
modulus -p "where is the retry logic?"  # one request, then print the answer and exit
```

## What happens with a request

| The request | Who takes it | Where |
| --- | --- | --- |
| A question, a look at something, a small and clearly specified change | The first agent, which the chat calls `modulus`, on the quick tier | Your checkout: no branch, no worktree |
| A larger change (several files, a design decision, a bug whose cause isn't clear) | The coder: the coding flow that `modulus run code` runs too | A git worktree, with the tests, the review and the merge. See [the coding agent](code.md) |
| A big job (several changes, several agents at once) | The coordinator, on the strong tier, which opens other sessions for the parts, follows them and reports | Your checkout, and the workers' sessions. See [Coordinating workers](code.md#coordinating-workers) |

When a request is escalated, the chat says so in one line:

```
→ The coder takes this over: Add retries to the HTTP client in net/client.py. To keep it here, stop it and start your next message with @here.
```

While one of them works, the status line starts with who it is: `coder is thinking  12s`, or `coordinator is thinking  12s`. Whoever takes over has the conversation so far, your message as you wrote it, and what the first agent found.

**It's one conversation, whoever answers.** Each of them knows what you were told by the others, so "do all 3" works right after a change of role. In a long chat your last two exchanges stay (up to 8,000 characters of each answer), older ones are shortened, and what tools returned goes first; anything that was cut says so. What was said in a request you stopped, or that failed, counts too. See [conversation memory](memory.md#conversation-memory).

**To keep a request with the first agent,** stop the run and start your next message with `@here`. It then does the work itself as well as its tools allow, and says what it left out. This holds for that message only: a later one can be escalated again. Words such as `just do it` no longer do this: a message with them goes where any other would, so after a stopped request the coder or the coordinator carries on.

**Your next message** goes to whoever has the job:

- **The coordinator, while its job is open:** as long as workers report to this chat, or a report of theirs is still waiting to be read. The job closes when its workers are closed and nothing is waiting. A worker that was just opened counts for up to two minutes while it starts.
- **The coder, after a request it didn't finish:** you stopped it, it gave up, its work is still on its own branch (the merge failed, or you kept it there), or it ended with a question. It carries on in the same worktree and branch, and is told what it was working on. This holds for one message, and comes before an open coordinator's job. A coordinator's request that was stopped or ended with a question gets your next message too.
- **The first agent** otherwise, also after a coder's request that finished.

The chat says so once when your messages start going straight to the coordinator or the coder, and when it's `modulus` again. The names in these lines, the steps and the status line are the `title` of the [agent](agents.md) or of its [node](flows.md) in `~/.modulus`: `modulus`, `coder` and `coordinator`, whatever files are at work.

The line under the prompt says who that is: `coordinator`, `coder`, or nothing extra for the first agent. While a request runs it names only a coordinator whose job is open. It's checked every two seconds, so it can be a moment behind when a worker closes.

**To reach the first agent whatever is open,** start your message with `@modulus`. It may still escalate that one. `@here` goes to the first agent too, which then does the work itself. After an unfinished request, a message sent there is the one message: the next doesn't go to the coder.

**What wakes the chat by itself** goes to whoever is waiting for it. A worker's question or report and a wake-up the agent scheduled reach the coordinator once the conversation has escalated to one, also after `--resume`, and otherwise the coder. When the conversation has had both, the coordinator gets everything except the coder's own tasks and background helpers, so a command the coder left running wakes the coordinator too.

## Commands and settings

The chat has the coding chat's [commands](code.md#using-it) and [settings](code.md#settings). `/undo` takes back a request's changes, both the first agent's own edits and an escalation's, and `/diff` and `/review` show them together. `/review <lines>` and `/tests` decide how the coder's changes are checked; the first agent's own small edits are in your checkout straight away, so look at them with `/diff`.

One request may spend $10 across every agent in it (`max_cost` in `flows/working.toml`), of which the coder $5. `/budget` changes it for a chat.

## The coordinator

The coordinator plans a big job, hands out its parts, follows them and checks the results. It chooses who does each part:

- **A worker session**, with its own review and merge, for a part that is large and independent of the others.
- **A subagent** for work inside one change and for anything read-only. Parts that touch the same files go to one worker, which uses helpers of its own, so there is one merge instead of several.

It never changes code itself. It reads a worker's change with `show_change`, by branch, session or commit: the list of files first, then one file at a time in whole parts, also after the change has merged, and what a redone branch changed compared with the one it reviewed before (`compare_with`, which needs git 2.40). Its file tools write in its session folder, where it keeps briefs and notes, and what its own `delegate` helper changes comes back to it as a patch that isn't applied. A command it runs could still change files, and asks you like any other.

**Minor edits** to the repository it makes without a worker, and says so in its report:

- **Documentation** (`docs`): Markdown files, text files in a `docs` folder, and changelogs. Not files that instruct agents: `AGENTS.md`, `CLAUDE.md`, `SKILL.md`, and anything in a skills or prompts folder, or outside `docs` in an agents or commands folder.
- **The project's version** (`version`): the version in `pyproject.toml`, `package.json` or `Cargo.toml`. An edit that changes anything else in the file is refused. No tests run for it, because it changes no code.
- **Notes git ignores** (`notes`): Markdown files in the workspace, such as a roadmap you keep out of the repository. They're edited in place, and the file as it was is kept in `~/.modulus/.modulus/backups/`.

Source, tests, configuration, hidden files and folders, files that may hold secrets, and anything outside the workspace are never among them, also not through a link. `COORDINATOR_EDITS` in `modulus.toml` sets which kinds it may make: `"notes"` allows only notes, and `""` none.

Its workers' merges land in the checkout it works in, where an uncommitted change would get in their way. So an edit to a file in git changes at most 20 lines and is committed at once, on the branch you're on: that file alone, with the co-author trailer. What you have staged or changed elsewhere stays as it is. If the commit fails, for example in a commit hook, or a hook adds other files to it, the file is put back. The edit is refused, with nothing changed, while a merge into the repository is queued or running, when the file has uncommitted changes, and in the middle of a merge or rebase. `/undo` puts the file back as an uncommitted change, and leaves the commit in the history. Tags and pushes still need your go-ahead.

**The job stays in its view**, however many reports come in: your request in your own words, the task as it was handed over, its plan, and the decisions it recorded. The plan's items and the decisions are numbered, so it can change one without writing the rest again, and a decision that's replaced or dropped is gone from its view. They're kept for each conversation in `.modulus/jobs/` in the home project, so they're still there after a restart or `--continue`. Very long ones are shortened in what it's sent. A request escalated before every part of the plan is done is added to the job, and one after that starts a new job. A message that goes straight to the coordinator is always added. When you change to another job midway, the coordinator drops the old one.

The coordinator needs a terminal with panes (Rex) to open its workers. Elsewhere it asks how you want the parts run. With `-p` nothing can wake it once it has answered, so give a big job to a chat.

## Only the coding agent

`modulus run code` opens the coding agent's own chat, which was the default before Modulus 0.56: every request goes through its triage, tests, review and merge. A coordinator's workers run it, and so do `modulus start` and `modulus pr --fix`. Its conversations are listed apart, so carry one on with `modulus run code --continue`. `modulus --resume <id>` finds a conversation from either, and `modulus --continue` carries on the coding chat's last one in a folder where the `modulus` chat hasn't been used yet.

## Making it yours

It's made of files in your home project (`~/.modulus`), like [the coding agent](code.md#making-it-yours):

- `flows/modulus.toml`: the terminal chat, which runs `flows/working.toml`.
- `flows/working.toml`: who works on a request, as edges between the first agent, the coder and the coordinator. Only a successful call to the `escalate` tool escalates, never what an agent writes.
- `agents/modulus.toml` and `prompts/modulus.prompt`: the first agent, and when it should escalate.
- `agents/coordinator.toml` and `prompts/coordinator.prompt`: the coordinator. `functions/code_tools/coordination/job.py` keeps its job in view.
- `functions/code_tools/coordination/escalate.py`: the `escalate` tool, the step that writes the task for whoever takes over (`hand_off`), and who gets a message, yours or one that wakes the chat (`waiting_for`, which the status line asks too).

`modulus config modulus` opens it as node graphs. A home project made by an older Modulus gets these files the next time `modulus` starts, or with `modulus update`. Your edits to other files stay. While another Modulus session uses the home project its files can't be updated, and `modulus` runs the coding chat until they are. It does so too when your own version of `functions/code.py` was kept: copy what's new in `functions/code.py.new` into it, then delete the `.new`. A version of yours that can't load with the new one is replaced instead, and your copy is kept ([more](projects.md#when-an-update-meets-your-edits)).
