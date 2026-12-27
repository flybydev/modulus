# The modulus chat

`modulus`, in a repository, opens a chat about it. Every message goes first to a small, fast agent that answers or does small things at once, and hands larger work to someone better placed: the coder for a change, or a coordinator for a big job.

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
| A question, a look at something, a small and clearly specified change | The first agent, on the quick tier | Your checkout: no branch, no worktree |
| A larger change (several files, a design decision, a bug whose cause isn't clear) | The coder: the coding flow that `modulus run code` runs too | A git worktree, with the tests, the review and the merge. See [the coding agent](code.md) |
| A big job (several changes, several agents at once) | The coordinator, on the strong tier, which opens other sessions for the parts, follows them and reports | Your checkout, and the workers' sessions. See [Coordinating workers](code.md#coordinating-workers) |

When a request is escalated, the chat says so in one line:

```
→ Escalating to the coder: Add retries to the HTTP client in net/client.py (stop and say "no, just do it" to keep it here)
```

While one of them works, the status line starts with who it is: `coder › code is thinking  12s`, or `coordinator is thinking  12s`. Whoever takes over has the conversation so far, your message as you wrote it, and what the first agent found.

**To keep a request with the first agent,** stop the run and send a message that starts with `no, just do it` (or `just do it`, or `@here`). It then does the work itself as well as its tools allow, and says what it left out. This holds for that message only: a later one can be escalated again.

**Your next message** goes to the first agent again, whoever answered the last one. A question about work that's under way is escalated to the coordinator.

**What wakes the chat by itself** goes to whoever is waiting for it. A worker's question or report and a wake-up the agent scheduled reach the coordinator once the conversation has escalated to one, also after `--resume`, and otherwise the coder. When the conversation has had both, the coordinator gets everything except the coder's own tasks and background helpers, so a command the coder left running wakes the coordinator too.

## Commands and settings

The chat has the coding chat's [commands](code.md#using-it) and [settings](code.md#settings). `/undo` takes back a request's changes, both the first agent's own edits and an escalation's, and `/diff` and `/review` show them together. `/review <lines>` and `/tests` decide how the coder's changes are checked; the first agent's own small edits are in your checkout straight away, so look at them with `/diff`.

One request may spend $10 across every agent in it (`max_cost` in `flows/working.toml`), of which the coder $5. `/budget` changes it for a chat.

## The coordinator

The coordinator plans a big job, hands out its parts, follows them and checks the results. It chooses who does each part:

- **A worker session**, with its own review and merge, for a part that is large and independent of the others.
- **A subagent** for work inside one change and for anything read-only. Parts that touch the same files go to one worker, which uses helpers of its own, so there is one merge instead of several.

It doesn't change your repository itself, because its workers' merges land in the checkout it works in. Its file tools write only in its session folder, where it keeps briefs and notes, and what its own `delegate` helper changes comes back to it as a patch that isn't applied. A command it runs could still change files, and asks you like any other.

**The job stays in its view**, however many reports come in: your request in your own words, the task as it was handed over, its plan, and the decisions it recorded. They're kept for each conversation in `.modulus/jobs/` in the home project, so they're still there after a restart or `--continue`. Very long ones are shortened in what it's sent. A request escalated before every part of the plan is done is added to the job, and one after that starts a new job. When you change to another job midway, the coordinator drops the old one.

The coordinator needs a terminal with panes (Rex) to open its workers. Elsewhere it asks how you want the parts run. With `-p` nothing can wake it once it has answered, so give a big job to a chat.

## Only the coding agent

`modulus run code` opens the coding agent's own chat, which was the default before Modulus 0.56: every request goes through its triage, tests, review and merge. A coordinator's workers run it, and so do `modulus start` and `modulus pr --fix`. Its conversations are listed apart, so carry one on with `modulus run code --continue`. `modulus --resume <id>` finds a conversation from either, and `modulus --continue` carries on the coding chat's last one in a folder where the `modulus` chat hasn't been used yet.

## Making it yours

It's made of files in your home project (`~/.modulus`), like [the coding agent](code.md#making-it-yours):

- `flows/modulus.toml`: the terminal chat, which runs `flows/working.toml`.
- `flows/working.toml`: who works on a request, as edges between the first agent, the coder and the coordinator. Only a successful call to the `escalate` tool escalates, never what an agent writes.
- `agents/modulus.toml` and `prompts/modulus.prompt`: the first agent, and when it should escalate.
- `agents/coordinator.toml` and `prompts/coordinator.prompt`: the coordinator. `functions/code_tools/job.py` keeps its job in view.
- `functions/code_tools/escalate.py`: the `escalate` tool, the step that writes the task for whoever takes over (`hand_off`), and who gets a message that wakes the chat (`waiting_for`).

`modulus config modulus` opens it as node graphs. A home project made by an older Modulus gets these files the next time `modulus` starts, or with `modulus update`. Your edits to other files stay. While another Modulus session uses the home project its files can't be updated, and `modulus` runs the coding chat until they are. It does so too when your own version of `functions/code.py` was kept: copy what's new in `functions/code.py.new` into it, then delete the `.new` ([more](projects.md#when-an-update-meets-your-edits)).
