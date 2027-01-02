# Using Modulus from an agent

This guide comes from the installed Modulus (`modulus guide` prints it), so it matches that version.
Check the version with `pip show flyby-modulus`, and read `modulus COMMAND --help`
for every option.

## What Modulus is

Modulus is a framework for LLM applications declared in TOML. A project is a folder with a
`modulus.toml`:

```
modulus.toml          [vars], [profile.<name>], [budget], [prices]
agents/<name>.toml    one agent: its [provider.*], [llm.*], [tool.*], [memory.*]
flows/<name>.toml     [node.*] blocks: agents, node types, other flows, wired with next/routes;
                      trigger nodes (terminal.chat, web.chat, api.request, discord...) bring work in,
                      reply nodes send answers out
prompts/ functions/ nodes/ packs/   prompt files, Python tools, node types, installed packs
.modulus/             runtime state (memories, run checkpoints); never edit by hand
```

Without a `modulus.toml` in the current folder, commands use the home project (`~/.modulus`, or
`$MODULUS_HOME`). It holds the chat that `modulus` with no command opens (its first agent does small
things in the checkout, and escalates larger work to the coder or a coordinator), the coding agent alone
(`modulus run code`), and Modulus Flow (`modulus flow`), which builds Modulus applications.

Since 0.23 there are no deployments: a flow holds its triggers and replies. A project made for 0.22
or earlier fails to load with an error saying so. Modulus 0.32 converts it (`modulus migrate`, in
`pip install 'flyby-modulus<0.33'`); then fix what `modulus verify` still reports.

## Running work without a terminal

Prefer one-shot runs when you only need an answer:

```bash
modulus -p "review the diff on this branch" --output-format json --max-cost 2   # the default chat's agents, in the current repo
modulus run code -p "fix the flaky test" --output-format json --max-cost 2      # the coding agent: worktree, tests, review, merge
modulus run <flow> -p "..." --output-format json --max-cost 1                   # a flow in the project
echo "context" | modulus run <flow> -p "summarize"                              # piped text is added
```

`--output-format json` prints the answer with `error`, `cost`, `run_id`, `session` and the trace;
a non-empty `error` means it failed. `--max-cost` caps the spend in dollars. `--profile <name>` picks
a `[profile.<name>]` from modulus.toml (other models or providers). In `-p` runs no one can answer
questions, so a question or an approval fails at once instead of waiting.

Before running a project you changed, run `modulus verify`: it reports every config problem as a
sentence naming the file, block and fix.

## Supervising a live chat session

An interactive chat (`modulus`, `modulus run <flow>` with a terminal chat) listens on a local socket.
Never screen-scrape its terminal or type into it. If you are a Modulus chat yourself, start your workers with
`--reports-to` and let them report (see "Workers that report to a Modulus session" below) instead of following their
events. Otherwise use these (same machine only):

```bash
modulus start "the task" --profile <name>   # start the coding chat with no terminal: prints its session_id as JSON
modulus run code -m "the task" --profile <name>   # or start it in a terminal pane you can see, with its first message
modulus run code --reports-to <session>     # start it as a worker of a live Modulus session (kept through /new and --resume; `reports_to` in events --list)
modulus stop <session>                      # end it (running requests are paused; --resume carries them on)
modulus mcp                                 # the same as MCP tools over stdio (claude mcp add modulus -- modulus mcp)
modulus events --list                       # live sessions as JSON lines: session_id, deployment (flow), folder, pid, tasks (each with its claude_address)
modulus events <session> -o events.jsonl    # stream its events as JSON lines until it ends (run in the background)
modulus answer <session>                    # the pending questions, as JSON lines
modulus answer <session> <question-id> 1    # answer one by id: a choice's number, a choice, or your own words
modulus send <session> "text"               # a message as the person's own; it never answers an open question
modulus send <session> "text" --priority next   # before others that wait, after the person's; idle: once nothing else waits
modulus send <session> --withdraw <id>     # take back a message that still waits
modulus send <session> "/budget off"        # a chat command, at once even while a request runs
```

A Claude Code session can also talk to a Modulus task directly: each task of a live chat listens on a
`claude_address` (`uds:...sock`, in `modulus events --list`). Send a message to that address with your own
cross-session messaging, and the task wakes and can reply to you the same way (experimental; `CLAUDE_LISTEN =
"off"` turns it off).

The session can be an id prefix, or left out of `modulus events` when only one is live or only one was started in this folder. Event lines
have a `type`:

- `snapshot` (first line): `session_id`, `folder`, `tasks`, `focused`, `questions` (pending ones), and what runs in
  the background: `shell_count`, `monitor_count` (live ones, numbers) and `shells`, `monitors` (lists, also per task).
  `finished` holds each task's last `task_done` in this conversation (its `result` cut at 2000 characters): read it for
  a request that ended before you attached.
- `event`: `task` and `event`, the progress the chat shows: `turn`, `tool` (`name`, `arguments`, and
  `purpose`: why the call was made, when the model said so), `turn_done` (tokens, `context`, `cost`),
  `current_step` (`text`: the agent's todo item in progress), `plan` (`items`: its whole list, each with `text` and
  `status`, `todo`, `doing` or `done`; `text`: a written plan), `step`, `warning`, `notice` (`text`: a line for the
  person, such as "The coder takes this over: ..."), `error`.
- `question`: `id`, `task_id`, `question` (in full), `summary` (one line, for listing; read the full question before approving), `choices`, `kind` (`approval` for yes/no permission
  questions such as running a command, else `question`). A model call that failed is also asked as a
  question. `task_title`, `agent`, `role` (and `helper_task`, `caller` for a helper) say who asks. A command
  that deletes, kills or overwrites something has `destructive` (true) and `danger` (why): read those twice.
- `question_answered`: `id`; the question was answered (by anyone) or withdrawn (`withdrawn` true, with `reason`: its
  session no longer needs it, or its request was stopped). Don't answer it any more.
- `task_done`: `task`, `status` (`done`, `error`, `stopped`), `result` or `error`, `cost`, `cost_by_agent` (dollars per agent), `elapsed` (seconds), `questions` (how many questions and approvals it put to the person), `shell_count` and `monitor_count` (what it left going: a task with monitors wakes itself again), for a coding request `merged` (true or false) with `queued` (true when a worker's merge goes on after the request, and its coordinator is told how it ended), `commit`, `branch` and `worktree` (where the work is) and `why_not_merged` (each only when there is one: read these rather than the answer's words), `at` (when, in seconds since 1970; the same in the snapshot's `finished`, so use it to skip one you already handled).
- `notification`: `text`, `urgency` (`normal` or `high`): what the agent told the person with `notify_person` (a result they wait on, or something that needs them).
- `tasks`, `line` (ANSI transcript text), and `closed` at the end.

`modulus answer` prints `{"id", "answer", "accepted"}` and exits 1 when the question is no longer
pending (for one that was withdrawn, `error` says why), so you never answer a different question by mistake. An answer counts as the person's own:
approve only what the person you work for would approve. Reading `question` before answering is the
whole point; don't approve blindly.

A question with `person_only` (a dangerous command, or reading what may hold secrets) is for the person to approve:
don't say yes to it unless they told you to. An approval's fields are in `approval` (`command`, `where`, `needs`, and
`purpose`: what the agent says it's for, which nothing checked), and for a worker also `scripts`: the text of scripts the command runs from outside its workspace.

### Workers that report to a Modulus session

`modulus run code --reports-to <session>` starts the coding chat as a worker of a live Modulus session, its coordinator, which is woken
when the worker needs it: no event stream to read, no polling. It takes a session's id or prefix, so it's for a
coordinator that is a Modulus chat; from any other program, use the commands above.

- Start workers with `modulus run code`, not plain `modulus`, whose first agent edits the checkout directly. Where the
  folder has a `modulus.toml` of its own, it's `modulus --project ~/.modulus run code`.
- The agents' `open_terminal` adds `--reports-to` by itself. The link stays through the worker's `/new` and
  `--resume`, and through the coordinator's own. A session's `session_id` is its address and stays the same; its
  `conversation` changes with `/new`. `--name worker-b` gives it a name that works wherever the id does.
- Give it work with `send_to_session` (`fresh=true` for a new task).
- Each question arrives whole. Read all of it, then answer with `answer_session`, or pass it up (`pass_up=true`): to
  the session the coordinator reports to itself, or to the person when it reports to none. It stays open in the worker
  too, and the first answer wins. Until it's answered or withdrawn it's kept on disk, so a coordinator that was closed
  gets it when it's resumed, unless it went on to the next one up. A worker takes back a question it no longer needs
  (`withdraw_question`); `answer_session` then refuses an answer and says why it was withdrawn.
- `answer_session` refuses a yes to a `person_only` question, and so does `modulus answer` when the agent of a session
  above the worker runs it. Passed up, such a question goes straight to the person.
- One message says how each request ended: the result, and whether the work was merged (the commit, or why not and
  where the work is), or that it failed or was stopped; and whether the worker is idle now or has queued messages left.
  It's kept on disk too, until a turn of the coordinator that was given it has ended.
- `watch_session` is only for sessions that don't report to yours.

### Things that surprise supervisors

- The coding flow (`modulus run code`, and the coder that `modulus` escalates to) works in a temporary git worktree on its own branch
  (`modulus/coding-<id>`), not in the folder it was started in; the agent merges the branch back when
  it's done. A file it writes mid-task is in the worktree, not the repository's folder, until then.
  Questions (`@ask`) are answered in the folder itself, read-only.
  The worktree starts from the last commit: a `warning` names uncommitted files it doesn't have. Unmerged
  work stays on its branch, and the conversation's next request carries on from it.
- At a budget cap, or when the tests still fail after the last round of fixing, it asks how to go on
  (a `question`) rather than ending. Answer it, or the task waits.
- Long requests are shortened at an agent's `compact_at` (tokens; 0 for never); the chat says so with a `warning`.
  With `claude_code`, Claude Code does it: at 200000 or a higher `compact_at`, and when it likes with 0.
- Commands the code agent may run without asking are in the `allow` list of `~/.modulus/permissions.toml`. What its
  `ask` list names is asked about each time, with `yes` and `no`, whatever else would allow it; only the person can
  say yes. For the rest, `CODE_APPROVALS` decides: `auto` (the default) has a cheap model allow what was asked for and
  asks the person otherwise, `ask` always asks, `allow` runs ordinary commands in the workspace and
  does as `auto` with those that write outside it, or may. An approval's choices are `yes`, `yes, for this session`, `yes, always in this workspace`, `no` and `yes, always in every project` (only
  `yes` and `no` for a dangerous command, and no `always` for a destructive one); the longer ones say what they
  cover, and those words are enough as an answer. Files outside the workspace and messages to another session
  offer them too. An answer for the session holds through `/new`, retries and `/restart`, until the chat closes
  (`--continue` and `--resume` start without it); send `/permissions session` to list what's allowed, and
  `/permissions forget <n>` or `all` to drop it. Approvals that wait
  together are one question, with each one's text in `batch`: `yes to all`, `yes to all, for this session`,
  `choose one by one` or `no to all`.
  Files outside the workspace go through the same steps, except that `allow` doesn't cover them. A change
  there applies at once, outside the branch, and the answer names the file and its backup. `/add-dir <path>`
  allows a folder for a chat, and the environment variable `CODE_ADDED_DIRS` does for one run.
- A request can name what its job may do without a question: `@scope read:<folder> claude:<session> @task ...` lets it
  read (not change) a folder outside the workspace and message a Claude Code session (its name, pid, `uds:` address or
  folder), through its automatic turns, until the next request. It works in `modulus send`, `modulus start` and `-p`.
  Files that may hold secrets still ask. It's the person's to give: use it for what they asked you to hand over. A
  session refuses it from a Modulus agent, and a worker (`--reports-to`) from anyone but the person at its terminal.
- With `-p`, what would ask is declined. In an automatic turn of a chat, `auto` has the model decide first there too
  (`UNATTENDED_APPROVAL_POLICY = "deny"` turns that off); what it doesn't allow waits for the
  person and the agent goes on with other work (dangerous commands are refused); send `/watchers` to
  list what waits, and `/watchers ask` to have it asked, so `modulus answer` can answer it
  (see docs/running.md).

`modulus attach [session]` is the same connection as a full-screen view, for people.

## Other commands worth knowing

| Command | What it does |
| --- | --- |
| `modulus show` | The project's agents and flows. |
| `modulus run <flow>` | Serve a flow's triggers (HTTP on their ports, the terminal chat); `--all` for every flow with triggers. |
| `modulus apply` | Reload running flows from the files on disk without restarting them. |
| `modulus runs [--all]`, `modulus runs <id> --output-format json` | Kept runs: unfinished ones to resume, or one run's steps, cost and answer. |
| `modulus resume <flow> [id]`, `modulus replay <id>` | Carry on a stopped run; rerun a kept run's request against the current files. |
| `modulus eval <file> --runs 3` | Run an eval's cases and compare with the last run. |
| `modulus budget` | This month's spend and cap. |
| `modulus install <pack>`, `modulus remove <pack>` | Packs of agents, flows and node types. |
| `modulus config <flow>` | The browser node editor (for people). |

Live model runs cost money. Prefer `--max-cost`, and ask before starting long or expensive runs.

## Changing Modulus itself

To change the Modulus codebase (not a project built with it), work in its repository and follow its
AGENTS.md and the `modulus-contributor` skill there.
