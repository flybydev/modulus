# Modulus

Modulus is a declarative framework for building applications out of AI agents. You describe agents and the flows that connect them, including how people reach each flow (a terminal chat, a chat page, an HTTP API, Discord), in plain TOML files, one file per agent and flow. Modulus runs them, serves them, shows you what they're doing, and keeps what they cost under control.

It comes with a serious application built entirely from those files: **`modulus`**, a coding agent for your repositories in the terminal, in the style of Claude Code. It's the best demonstration of what the framework can do, and a starting point for your own.

```bash
pip install flyby-modulus
cd ~/code/my-project
modulus                       # a coding agent for this repository; the first run asks which models to use
```

Inspired by infrastructure-as-code tools like Terraform, Modulus brings the same declarative control to systems of language models: everything is a file you can read, review, version and change.

**Contents**

- [Agent orchestration in Modulus](#agent-orchestration-in-modulus): the idea, and what you can build
- [Installation](#installation) and [Quickstart](#quickstart)
- [Modulus code](#modulus-code): the coding agent, feature by feature
- [Modulus Flow](#modulus-flow): an application that builds applications
- [Documentation](#documentation): the full reference, by topic
- [Design principles](#design-principles), [Roadmap](#roadmap), [License](#license), [Contributing](#contributing)

## Agent orchestration in Modulus

One model answering one prompt goes a long way, but real work usually needs more: a cheap model to sort requests and a strong one for the hard ones, a draft and a critic, several searches at once, a test suite that decides whether a change is done, a person who approves the risky step. Orchestration is how you put those pieces together. Modulus gives you two building blocks for it, and keeps each one in its own file.

| Building block | What it is | File |
| --- | --- | --- |
| **Agent** | A model with a prompt, tools, memory and a budget. Everything it needs is in its file, including its provider and model. | `agents/<name>.toml` |
| **Flow** | Nodes and how work moves between them: agents, nodes that run without a model (HTTP calls, Python functions, templates, files), and other flows. Branches, joins, loops, routes and error handling. Triggers bring work in from a terminal chat, a chat page, an HTTP API or Discord, and replies send the answers back. | `flows/<name>.toml` |

A small but complete example: a researcher drafts, an analyst checks the reasoning, and a verifier sends it back until it's right.

```toml
# flows/research.toml
[flow]
start = "researcher"
max_rounds = 3                 # the loop runs at most three times
max_cost = 2.00                # the most one request may spend, across every agent

[node.researcher]
agent = "researcher"
next = ["analyst"]

[node.analyst]
agent = "analyst"
next = ["verifier"]

[node.verifier]
agent = "verifier"
routes = [
    { label = "approved", to = "@exit", when = "The answer is correct and supported by the evidence" },
    { label = "revise", to = "researcher", when = "Something is missing, wrong or unsupported" },
]
```

### What you can build

These are the patterns Modulus is built for. Each is a few lines of TOML, and they combine freely; [the orchestration guide](docs/orchestration.md) walks through each with a complete example.

- **Pipelines.** Nodes in a line, each building on the last: extract, then summarize, then format. Nodes that need no model (a template, an HTTP call, a Python function) sit between agents for free.
- **Fan-out and join.** One node hands its answer to several, which run at the same time, and a later node waits for all of them and gets every answer. Two agents on API models take the time of one.
- **Critic loops.** A node's answer goes to a reviewer that either approves it or sends it back with what's wrong, until it passes or `max_rounds` runs out. With `keep_context`, the author carries on its own conversation instead of starting over.
- **Routers.** A cheap agent reads each request and picks the flow that handles it, so simple questions never reach the expensive model. Routes can also be decided without a model, by text or JSON conditions.
- **A lead and its helpers.** An agent can hand tasks to other agents as tools: a lead on a strong model passes searches and mechanical work to agents on cheaper ones, and keeps its own context for the decisions. Several read-only helpers run in parallel.
- **Checks without a model.** Python function nodes decide what models shouldn't: whether the tests pass, whether the output parses, whether a number is in range. Their answer routes the flow.
- **People in the loop.** A tool can stop and ask the person running the request, and wait for the answer: to approve a command, pick an option, or settle something only they know.
- **Skills.** Instructions an agent loads only when a task needs them, in `SKILL.md` folders: procedures, checklists and scripts that would otherwise bloat every prompt.
- **Tools from anywhere.** Python functions become tools with a JSON Schema made from their type hints; an MCP server's tools join an agent with one block; HTTP nodes call any API.
- **Memory.** Conversation memory for follow-ups (kept on disk if you like), and vector memory that recalls notes and documents by meaning.
- **Triggers and replies.** The same work can be reached from the terminal, a chat page, an HTTP API or Discord, each a trigger node in a small flow, and conditions decide which reply nodes an answer goes to.

### What comes with every application

Whatever you build gets the same machinery:

- **Cost control.** Every model call is priced and charged to a chain of budgets (the agent, the flow, the request, the chat), and any of them can stop the work under it. Model tiers in `[vars]` (`MODEL_CHEAP`, `MODEL_MID`, `MODEL_STRONG`) let one line move every agent to other models.
- **Reliability.** Retries with backoff, timeouts, error routes, fallback models when a provider is overloaded, loops capped by `max_rounds`, and warnings when an agent goes round in circles.
- **Visibility.** The terminal chat and the chat page show each node, model turn, tool call and route as it happens, with time, tokens and cost. Every run is kept with its full trace, and can be replayed after a change.
- **Pausing and resuming.** Runs are checkpointed after every node, so a stopped, failed or interrupted run carries on from where it was.
- **Fast iteration.** Edit a file and press Apply (or run `modulus apply`): the running flow reloads in place. The editor's Test pane tries an agent or flow on a message without even that.
- **Evals.** A file of requests with checks, run through a flow (in fresh git clones when they change files), scored and compared with the last run, so a prompt change is judged on evidence.
- **Concurrency.** Nodes that don't wait on each other run in parallel, and requests in different conversations don't wait for each other.
- **A visual editor.** Every file can be edited as a node graph in the browser, without losing comments or formatting.
- **Scripting.** Any flow can take one request from the command line (`modulus run <flow> -p "..."`), print the answer or JSON, and exit, for scripts and CI.

## Installation

Modulus is a Python package (Python 3.9 or later):

```bash
pip install flyby-modulus     # or: uv pip install flyby-modulus
```

Or from a clone of the repository:

```bash
git clone https://github.com/flybydev/modulus.git
cd modulus
pip install -e .              # or: uv pip install -e .
```

Providers: Anthropic (Claude), OpenAI, Google Gemini (with an AI Studio key, or Vertex AI with your Google Cloud sign-in) and Ollama for local models. You only need the ones you use.

## Quickstart

**Code with it.** From inside a repository, `modulus` opens the coding agent. The first time, it creates your home project (`~/.modulus`) and asks which providers to use, where each key is, and which model each tier runs. A model on your own machine works too, free and with nothing leaving it: Ollama (found on its usual address) or any OpenAI-compatible server such as vLLM, LM Studio or llama.cpp, whose models the setup lists for you to pick. See [Modulus code](#modulus-code).

**Build with it.** `modulus flow` opens a chat with Modulus Flow. Describe an application ("a science trivia quiz I can chat with") and it writes the agents and flows into `~/.modulus`, tries them, and fixes what's wrong. Then `modulus run` runs what it made, and `modulus config` opens it as node graphs.

**Start from an example.** `modulus example research` creates a project in `research/` with the researcher, analyst and verifier loop above (`flows/research.toml`), and a flow that serves it over HTTP and a chat page (`flows/app.toml`):

```bash
cd research
export OPENAI_API_KEY=...     # or point the agents at another provider
modulus run app               # serves port 8080 and opens the chat page
curl -X POST http://localhost:8080/research -H "Content-Type: application/json" \
     -d '{"question": "Why is the sky blue?"}'
```

The repository's [`examples/`](examples) folder has a complete project that runs on a local Ollama server: a field assistant with conversation memory, a field guide it searches, and notes it keeps.

**Build by hand.** `modulus new <name>` creates an empty flow, and `modulus config <name>` opens it in the editor. `modulus verify` checks a project without running anything.

## Modulus code

`modulus` is a coding agent for the repository you start it in. It reads and searches the code, plans, edits files, runs commands and tests, checks its own work, and reports what it did, in a terminal chat with a live view of every step. It's built to be fast and cheap without cutting corners: several agents share the work, each on the cheapest model that does its part well, and the test suite, not the model's opinion, decides when a change is done.

It's also an ordinary Modulus application. `modulus` is `modulus run code` in your home project; its agents, flow, prompts and tools are files in `~/.modulus` you can read and change; and a test in this repository checks that nothing outside the home template knows it exists. Everything below is built from the features in the rest of this document, so a coding agent of your own, or a very different agent, can be built the same way.

### Using it

```bash
cd ~/code/my-project
modulus                               # chat with the code agent about this repository
modulus -m "fix the flaky auth test"  # open the chat and start it with this message (--message)
modulus start "fix the flaky auth test"  # the same chat in the background, without a terminal (modulus stop ends it)
modulus --continue                    # carry on the last conversation in this folder (-c)
modulus --resume <session_id>         # resume a specific conversation by ID (-r)
modulus -p "fix the flaky auth test"                            # one request, then print the answer and exit
git diff | modulus -p "review this change"                      # text piped in is added to the request
modulus -p "..." --output-format json --max-cost 1              # the answer with its cost, run id and trace
modulus --setup                       # ask the setup questions again
```

Type a request at the `>` prompt. As it works you see each step, each tool call with the start of what came back, and every edit as a diff with line numbers (added lines on green, removed on red). The status line shows the steps so far (`rules ✓ › triage ✓ › lead ●`), what's happening in words (`code is running run_tests  42s`, `code is thinking  12s`) with the latest line of a long command's output, and the time, tokens and cost so far. Ctrl+C stops it at once, including any command it's running and everything that command started.

A request can start with a word that decides who handles it:

| Prefix | What happens |
| --- | --- |
| *(none)* | A cheap triage agent picks the route, and says how sure it is. Anything it's unsure of goes to the lead agent. |
| `@ask` | A question about the code: answered by an agent that reads but never changes anything. |
| `@quick` | A small, fully specified change: made by a fast agent, handed to the lead if its change breaks tests or the job turns out not to be small. |
| `@task` (or `@deep`) | Straight to the lead agent. |
| `@plan` | The lead explores without changing anything, writes a plan, and asks you to approve it. No file can change until you do. Asked for changes, it revises the plan and asks again. |

In the chat:

| Command | |
| --- | --- |
| `/rewind` | Go back to an earlier request of the focused task: pick it, then take back the conversation, the files, or both. |
| `/undo` | Take back the last request: the files it changed are put back as they were before it, files it created are deleted, and the agents forget the exchange. |
| `/budget 5` | What each reply may cost, in dollars (`/budget session 20` caps the whole chat, `/budget off` removes both caps, the flow's own `max_cost` included, and `/budget default` brings back the flow's). |
| `/cost` | What this chat has cost so far, by agent, with tokens in and out. |
| `/trace` | Every step of the last reply: inputs, tool calls and results, warnings, routes. |
| `/runs`, `/resume` | Requests that were stopped or failed part way, and carrying one on from where it stopped. |
| `/task` | Work on several identical tasks in one chat, each with its own conversation, transcript, approvals, and follow-ups. Start one with `/task new [title]` or `/parallel <prompt>`, and switch with `Alt+Left`/`Alt+Right`, `Down` then `Enter`, or `/task <n>`. |
| `/parallel` | List all tasks (`/parallel`), start a new task immediately (`/parallel <prompt>`), focus one (`/parallel #id`), stop one (`/parallel stop #id`), or dismiss finished ones (`/parallel clear`). |
| `/hooks` | List lifecycle hooks (`hooks.toml`, `.modulus/hooks.toml`), their source and whether they are approved; see [docs/agents.md](docs/agents.md#lifecycle-hooks). |
| `/watchers` | List background notify watchers, scheduled wake-ups, and agent-started monitor tasks (`/watchers stop <id>` or `/watchers stop all`). |
| `/btw` | Ask a quick side question without disturbing the main conversation. |
| `/image` | Attach the clipboard image to your next message, or `/image <path>` to attach a file. Ctrl+V does the same in the prompt; `@image.png` or a pasted image path also attach. |
| `/dashboard` | Open a fullscreen TUI dashboard showing machine telemetry, models/costs, and active tasks. |
| `/sessions` | List, switch, rename, or delete saved sessions. |
| `/compact` | Shorten the conversation history on demand. |
| `/thinking` | Toggle showing the models' thinking in full (default) or only how long they thought. |
| `/new` | Start a new conversation for the focused task. |

To follow or drive a running chat from a second terminal on the same machine, run `modulus attach` (pick a session, or pass its id or prefix). You can send requests and answer questions and approvals; ctrl+c detaches and the session keeps going. `modulus attach --read-only` only watches. A program can do the same without a terminal: `modulus events` prints the session's events as JSON lines, and `modulus answer <session> <question id> <answer>` answers a question by its id. For coding agents, `modulus guide` prints how to use all of this, and `modulus guide --install-claude` installs a Claude Code skill that reads it.

The conversation, its tasks, and pending watchers or timers are kept on disk for a week, so `--continue` and `--resume` bring them back, even after a restart. With `-p`, nobody is there to approve commands, so commands that would ask aren't run, and a `@plan` request answers with its plan.

### First run

The first time, `modulus` asks a few questions, and writes the answers to `~/.modulus/modulus.toml`, where you can change them later:

- **Providers**: one or several of Anthropic, Gemini on Vertex AI (your Google Cloud sign-in, no key), the Gemini API and OpenAI. Each tier can use a different one: the lead on Claude and the searching on Gemini, say.
- **Keys**: where each key is, never the key itself. Point it at an environment variable or a file you already have (a key file, or one variable in a `.env` file), or type the key once, hidden, and it's saved to `~/.modulus/.secrets/`, readable only by you. Each key is checked by listing the provider's models, which costs nothing, and is sent only to its provider.
- **Models**: one for each tier, with a suggestion for each provider.
- **Speed and care**: how hard each tier thinks before it acts.

### How it works

Each request goes through the coder's flow (`flows/code.toml` in your home project):

```
request ─▶ rules ─▶ triage ─▶ route ─┬─▶ ask ─────────────────────────────────────▶ answer
           (prefix)  (cheap)         │
                                     └─▶ baseline ─┬─▶ quick ─▶ check ─┬─▶ answer
                                         (snapshot) │                  └─▶ lead (tests broke)
                                                    └─▶ lead ◀──────────────┐
                                                         │                  │ new test failures,
                                                         ▼                  │ review findings,
                                                       check ──▶ review ────┤ or merge failure
                                                         │         │        │
                                                         └──▶ merge ────────┘
                                                               │
                                                               ▼
                                                             answer
```

1. **Routing.** A prefix settles the route without a model. Otherwise the triage agent, on the cheap tier, answers with a route and a confidence; an unclear or unsure answer goes to the lead. A routing mistake costs a little money rather than a wrong answer.
2. **Baseline.** Before a change, the state of the files is recorded with a git snapshot, without touching anything. The tests aren't run yet.
3. **The work.** The lead agent (or the quick agent for small changes) reads before it changes anything, keeps a todo list for longer work, and hands work to helpers:
   - `explore`, on the cheap tier: searches and surveys across many files, reported back with file and line references. Several run at the same time when the lead asks for them in one turn.
   - `delegate`: a well-specified change, made by a cheaper agent that can edit and run commands.
   - `review`: a second opinion on the change so far.
4. **The check.** After a change, the changed modules' own tests run first (`tests/test_<module>.py`, for pytest), so a change that breaks them goes back in seconds (for a small change on the quick route, their passing settles it, and the answer says the whole suite wasn't run); then the whole suite. Only failures the change caused count: when something fails, the same tests run on the snapshot from before the change, in a temporary git worktree, to tell new failures from old ones. Failures are read from pytest, go test, cargo test, Jest and Vitest output. New failures send the lead back, up to three times. A change to documentation only (Markdown, text, images, LICENSE and the like) skips the tests and the review: nothing there can break them.
5. **The review.** A change of 60 lines or more, test files and documentation not counted, is read by a reviewer agent on the strong tier, which gets the diff with its task (so it doesn't spend turns finding it) and either approves it or sends it back with what's wrong. Any change that weakens tests (removing assertions or tests, adding skip/xfail markers, or collecting fewer tests than at the baseline) is also sent to the reviewer regardless of size. That happens once per request; after a revision, the tests decide.
6. **The merge.** Once the check and review pass, the flow's `merge` step commits uncommitted work on the flow branch and merges it into the origin branch (re-checking first if anything changed since `check`, and verifying the merged tree if the origin branch moved). If the merge is refused, it sends the reason back to the lead to fix. The answer ends with what can be shown rather than said: `Checked:` with the test command and its result, and `Changed:` with each file and its added and removed lines, from git. When you started with uncommitted files, the agents worked on them as they were; a change that needs them is left in your working tree, uncommitted, instead of being committed without them. New files that usually aren't committed are left out of the commit: caches (`__pycache__`, `node_modules`, ...) are dropped, and binaries, images, files of 1 MB or more, dotfiles and files that may hold secrets are copied to your working tree uncommitted, for you to decide. When you're watching, it asks first whether to commit them too. With `MERGE_APPROVAL = "ask"`, you approve each change before it merges: keep it on its branch instead, or say what to change and the lead carries on.
7. **Sent back, it carries on.** The lead keeps its whole conversation across rounds, with everything it already read, so a fix after a failed check doesn't start from scratch, and the provider's prompt cache still covers what came before. When the tests still fail after three rounds it asks you: keep fixing, leave those failures as known issues and carry on, or stop. Unmerged work stays on its branch, and your next message carries on from it, also after a restart with `modulus -c`.

The repository's `AGENTS.md` (or `CLAUDE.md`) is in the lead agent's system prompt; lighter agents (`code_ask`, `code_quick`, `code_explore`, `code_worker`) get a pointer to it and read it only when needed. The state of the files (branch, uncommitted changes, recent commits, the todo list) comes after each request instead, so the system prompt stays the same from one request to the next and providers that cache prompts can reuse it.

### Its tools

| Tool | What it does |
| --- | --- |
| `read_file` | Reads a file with line numbers, 400 lines at a time unless asked for more. PDFs and Word files are read as text, and images (screenshots, mockups, diagrams) are shown to the model. |
| `outline` | A file's classes, functions and methods (or headings) with line numbers, without reading it all. |
| `repo_map` | A ranked outline of the repository's important files and their top-level symbols within a token cap, optionally focused on paths or symbols. A short map is also in the prompt on the first request. Cached in `.modulus/repo_map.json`. |
| `search` | ripgrep across the workspace: matching lines, or only the files that match, or counts. |
| `list_files` | Files by glob pattern, skipping what git ignores. |
| `edit_file`, `multi_edit` | Exact text replacement, one change or several to one file (all or none). A file must be read before it's changed, and read again if something else changed it. |
| `write_file` | Creates a file, or replaces one it has read. |
| `run_command` | A shell command in the workspace, stoppable with Ctrl+C. With `background = true`, it starts something that keeps running, like a dev server, and returns at once, logging its whole output to a file. Long output is cut in the middle for the model and saved whole to a file it can read or search. It refuses `nohup`, a trailing `&` (unless the command ends with `wait`) and a `sleep` of 10 seconds or more, and says to use `background = true` instead; and it refuses to write workspace files through a `cat` or `tee` here-document or a Python program on stdin, and says to use the edit tools. |
| `checkpoint`, `undo_to_checkpoint` | Marks a point in the request, then puts back every file changed since it (the agent's own edits and its commands' changes), for abandoning an attempt; with no name, back to the start of the request. The person's `/undo` still covers the whole request. |
| `read_process`, `list_processes`, `stop_process`, `schedule_wakeup`, `start_task`, `notify_person` | What a background command printed since the last look; the background commands running, with their log files; stopping one and everything it started; scheduling an automatic `[automatic]` wake-up after a delay (with optional `every` for recurring timers; `run_command` also accepts `background=true, notify=true` for exit wake-ups and `notify_on="<regex>"` with `notify_cooldown` for live output matches); opening a separate background task without stealing focus (`start_task`); or sending a desktop/terminal notification (`notify_person`). Automatic turns are capped (`AUTO_MAX_TURNS_PER_HOUR`, `AUTO_MAX_COST`, `MAX_AGENT_TASKS`) and governed by `UNATTENDED_APPROVAL_POLICY` (`"deny"` or `"classifier"`). Use `/watchers` to inspect or cancel them; see [Running: background watching](docs/running.md#background-watching-and-automatic-wake-ups). |
| `list_sessions`, `send_to_session` | Lists live local Modulus sessions and sends a message to another session over a local Unix socket (asking approval the first time per target session). |
| `list_claude_sessions`, `send_to_claude`, `listen_for_claude`, `stop_listening_for_claude` | Experimental: lists live Claude Code sessions on this machine, sends one a message (asking approval the first time per session), and listens for their messages, which wake the task marked as coming from a Claude session. Uses Claude Code's undocumented local protocol; see [Running: messaging Claude Code sessions](docs/running.md#messaging-claude-code-sessions-experimental). |
| `helper_result`, `message_helper`, `stop_helper` | Collects the result of, steers, or stops a background `explore`, `delegate`, or `review` helper started with `background=true`. |
| `list_terminals`, `open_terminal`, `send_terminal`, `wait_terminal`, `watch_terminal`, `read_terminal`, `close_terminal` | When running inside Rex terminal, lists panes in the session (no approval needed), opens a visible pane beside the session (asking permission first) to run a command, sends text or keys to it, waits for it to finish, watches until its screen matches a regex or goes idle, reads its screen, and closes it. |
| `run_tests` | The repository's tests, compared with before the change. |
| `read_crash_log` | Lists and reads crash logs saved by previous Modulus runs. |
| `todo_write` | The task's todo list, shown with each request. |
| `ask_user` | A question for you, with choices when there are clear options. |
| `web_search` | Search the public web (documentation, error messages, changelogs) and return titles, URLs and snippets. |
| `web_fetch` | A page on the public web (documentation, a changelog, an issue) as text, under its title. |
| `load_skill` | A skill's instructions, when a request matches one: see below. |

**Skills.** Repeatable procedures (how this repository cuts a release, writes a migration, deploys) can live as skills: a folder with a `SKILL.md` of instructions, in the repository's `.modulus/skills/` (or `.claude/skills/`, so Claude Code skills work as they are) or in `~/.modulus/skills/` for every repository. The coder sees only each skill's name and description, and loads the instructions when a request needs them, so a skill costs nothing on the requests that don't. Ask it to write one ("make a skill for how we release"): the home project comes with a `new-skill` skill that tells it how. See [Agents: skills](docs/agents.md#skills).

**Commits.** When you ask it to commit, it loads the home project's `commit` skill: it reads the diff and the repository's recent messages, stages only the files it changed (never your unrelated work), and writes an imperative subject of at most 72 characters with a wrapped body that says why. Modulus adds a `Co-authored-by: Modulus <modulus@flybyrobotics.com>` trailer. You stay the author and the committer, and Modulus shows as a co-author (`COMMIT_COAUTHOR` in `modulus.toml` changes it; `""` turns it off).

**Memory.** `modulus` keeps persistent per-repository notes (shared across sessions and flow worktrees) so facts, preferences, and project context carry over between conversations. Use `/memory` in the terminal chat to list saved notes or `/memory forget <name>` to remove one.

### Safety and permissions

The coder can read anything in the workspace and change files freely when the workspace is a git repository, because git is the undo (outside one, it asks before the first change). Beyond that:

- **Secrets stay put.** Files that hold secrets (keys, `.env` files, SSH and cloud credentials) would be sent to the model's provider if read, so reading one asks you first, whether by `read_file` or a command.
- **Commands ask.** Reading, searching, read-only git, tests, linters and type checkers run straight away. Anything else asks you, and so does anything with redirects, command substitution, or a setting in front of the program that could change what it runs (`GIT_EXTERNAL_DIFF=...`; harmless ones like `PYTHONPATH` are fine). Every part of a chain (`&&`, `||`, `;`, `|`, a line break) is checked, and the question names each part that needs approval. You can stop being asked for those for the session or always in this workspace; that covers the program and its subcommand, so approving `npm install` doesn't approve `npm publish`.
- **Other machines.** A command run with `ssh host '...'` is checked like one here. The first read-only one (`ls`, `tail`, `ps`) on a host asks, and you can allow all read-only commands on that host at once; anything else there asks by program and host.
- **Destructive commands stand out.** Commands that delete, kill or overwrite (`rm -rf`, `pkill`, `git restore`) are labelled as such in the question, with the reason, and so are known traps, such as `ssh host 'pkill -f "name"'`, which also kills the remote shell running it.
- **Rules that last.** `permissions.toml` in the home project, or `.modulus/permissions.toml` in a repository for a team to share:

  ```toml
  allow = ["npm install", "make *"]         # run without asking
  deny = ["git push --force*", "rm -rf *"]  # never run, even when asked

  [workspace."/Users/me/code/app"]          # only in this repository ("always allow" adds rules here)
  allow = ["docker compose up"]
  ```

  A pattern without `*` covers the command and the command with more arguments. A deny rule wins over everything, including the commands that would run without asking.
- **Dangerous commands always ask.** Built-in checks catch destructive commands (`rm -rf /`, deleting `.git` or the workspace, `git push --force`, `git reset --hard`, `git clean -f`, `git checkout .`, `find . -delete`, `dd` to `/dev/`, `mkfs`, `curl ... | sh`, fork bombs, and similar). These always force a one-time `yes`/`no` confirmation with a warning, even when the command is allowed in `permissions.toml` or for the session.
- **The web, carefully.** `web_search` and `web_fetch` ask before reaching out (`web_fetch` once per site), and `web_fetch` never reads addresses on your machine or private network, even through a redirect. `WEB_FETCH = "allow"` stops asking, `"off"` turns it off.
- **A sandbox, if you want one.** With `SANDBOX = "on"`, commands run inside the operating system's sandbox (`sandbox-exec` on macOS, `bwrap` on Linux), able to write only in the workspace and temporary folders, and they run without asking: the sandbox contains them. Commands it can't contain still ask: dangerous or destructive ones, and ones that act on another machine (`ssh`, `scp`, `rsync`, `git push`, `docker`, `gh`, cloud CLIs, and network tools like `curl`). `SANDBOX_NETWORK = "off"` also cuts sandboxed commands off from other machines (localhost still works), and then network tools run without asking too.
- **Review, undo and rewind.** `/diff` shows what the last request changed, file by file, whether it was merged or not; `/undo` puts it back; `/rewind` goes several requests back (the last 50 are kept) and asks before overwriting a file you changed yourself since.

These are guardrails against mistakes, not a security boundary: tests run whatever code the workspace holds. Work on code you trust, or turn the sandbox on, or run Modulus in a container.

### Speed and cost

The price of a coding request is mostly its prompt (everything read so far, resent with every model call) times its number of turns. The coder is built around that:

- **The right model for each part.** Routing, searching, answers, small changes, commits, and delegated worker edits on the cheap tier; the lead agent on the mid tier; the reviewer on the strong tier, where careful judgment matters most.
- **Find before reading.** `search` can list only the matching files, `outline` shows a file's structure, and `read_file` reads part of a file; broad surveys go to `explore`, which reports back a summary rather than filling the lead's context.
- **Fewer turns.** Read-only tool calls asked for in one turn run at the same time, independent edits go in one turn, and the tests run once after a change (and on the old snapshot only when something fails).
- **Lighter questions.** The agents that answer questions and search get a pointer to the repository's guide rather than the guide itself, and read it only when a question needs it: a simple question costs about a third of what a change does per model call. The chat history each request replays is capped (`max_history_chars`), so a long chat doesn't make every request dearer.
- **Shorter prompts.** Older tool results are cleared once a request's prompt reaches its limit (`compact_at`), and the work is summarized by the cheap tier if that's not enough.
- **Budgets.** Each request may spend $5 (`max_cost` in `flows/code.toml`); `/budget` changes it for a chat. A helper agent's spending counts toward the lead's. At a limit it asks whether to raise it.

Measured on this repository in December 2026 (Gemini 4 on Vertex AI, the default tiers), against Claude Code on the same four tasks, each in a fresh clone and graded by hidden checks: a planted bug, a new command-line option with a test, a formatting fix with tests, and a question about the code.

| | Passed | Time | Cost |
| --- | --- | --- | --- |
| `modulus` | 4/4 | 3m 27s | $0.19 |
| Claude Code | 4/4 | 4m 15s | $1.37 |

The tasks are in [`evals/code.toml`](evals/code.toml), so you can measure it yourself, on your models, after any change: `modulus eval evals/code.toml`.

### Settings

All in `~/.modulus/modulus.toml`, under `[vars]`:

| Setting | |
| --- | --- |
| `PROVIDER_STRONG`, `PROVIDER_MID`, `PROVIDER_CHEAP` | The provider for each tier (`anthropic`, `vertex`, `gemini`, `openai`). `PROVIDER` is the default for all three. |
| `MODEL_STRONG`, `MODEL_MID`, `MODEL_CHEAP` | The model for each tier. |
| `EFFORT_STRONG`, `EFFORT_MID`, `EFFORT_CHEAP` | How hard each tier thinks: `low`, `medium` or `high` (empty: the model's default). `EFFORT_MID` is the main speed control, since most of the time goes to the lead. |
| `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY` | Where each key is: `@env:NAME`, `@file:path` or `@file:path#NAME`. Empty: the provider's usual environment variable. |
| `GCP_PROJECT`, `GCP_LOCATION` | For Vertex AI. |
| `TEST_COMMAND` | How to run the repository's tests (empty: found from its files). |
| `CHECK_COMMANDS` | Static-check commands run before tests on changed files (empty: detected from project configs such as `ruff`, `pyright`, `mypy`, `tsc`, `eslint`; `CODE_CHECK_COMMANDS` overrides it). |
| `REVIEW_LINES`, `REVIEW_ROUNDS` | When the reviewer reads a change (60 lines, tests and docs not counted; `0` never), and how many times per request (1). |
| `WEB_FETCH` | `ask` (once per site), `allow` or `off`. |
| `SANDBOX` | `on` to run commands in the operating system's sandbox, without asking about the ones it contains. |
| `CLAUDE_LISTEN` | `off` to stop chats listening for messages from Claude Code sessions on this machine (default `on`; experimental). |
| `MERGE_APPROVAL` | `ask` to see each change (its files and line counts) and approve it before it merges into your branch: `merge`, `keep it on its branch`, or say what to change. With no one to ask, the change stays on its branch. Default `off`. |
| `SANDBOX_NETWORK` | `off` to keep sandboxed commands from reaching other machines (default `on`). |
| `COMMIT_COAUTHOR` | The co-author added to its commits (default `Modulus <modulus@flybyrobotics.com>`; `""` for none). |

`CODE_WORKSPACE` in the environment points it at a folder other than the one you're in.

### Making it yours

The code agent is files in `~/.modulus`: `agents/code*.toml`, `flows/coding.toml` (the work), `flows/code.toml` (a terminal chat that runs `coding` and answers), `functions/code.py` (its tools and the flow nodes that run without a model) and `prompts/code*.prompt`. Change a prompt, swap a model, add a tool or an MCP server, add a node to the flow; `modulus config code` opens it all as node graphs. A newer Modulus updates these files itself when `modulus` starts: a file you haven't changed is replaced, one you changed gets the new version's changes merged in, and when the two collide yours is kept and the new one saved beside it as `<file>.new`. Nothing changes while another session uses the home project. `modulus update` replaces them all with this version's, keeping your `modulus.toml`.

To judge a change, run the eval before and after: `modulus eval evals/code.toml --runs 3` prints pass rate, time and cost per task, compared with the last run.

## Modulus Flow

`modulus flow` chats with Modulus Flow, an application that designs, builds and optimizes Modulus applications to run reliably and cheaply. Describe what you want, and it plans, writes the agents, flows and any Python tools into your home project, and checks its work:

1. It notes the problems the project already has, then writes the application. `create_agent` and `create_flow` write whole files from a few arguments (`create_flow` adds a terminal chat, a chat page or an HTTP endpoint, or none for a flow other flows run), so the model never types boilerplate; agents get a model tier (`cheap`, `mid`, `strong`, or `local` for Ollama), helpers they can hand work to, and a budget.
2. Each file is checked as it's written. Python tools are loaded the way a running agent would load them, so a missing import is caught at once. `try_tool` runs a tool on example arguments, and `try_flow` runs a flow on an example message with real models (at most $0.50 a run).
3. The project is checked like `modulus verify`, and every tool must have been tried since its last change.
4. A reviewer reads the application against your request, tries it, and approves it or sends Flow back, up to three rounds.

Follow-ups build on what it made ("now give it a chat page too"), and everything it writes is ordinary files, to edit in `modulus config` like any other. Flow's prompt covers choosing tiers, splitting work between agents, routing reliably and checking work without a model, and it can build a coding agent on the coder's design, beside the coder.

## Documentation

| Guide | |
| --- | --- |
| [Agent orchestration](docs/orchestration.md) | The patterns, each with a complete example: pipelines, fan-out and join, critic loops, routers, leads and helpers, checks without a model, people in the loop, and how to choose. |
| [Projects](docs/projects.md) | Project layout, the home project, `[vars]` and where values come from, keys and secrets, model tiers, first-run setup questions. |
| [Agents](docs/agents.md) | Agents, providers, LLMs and fallbacks, costs and budgets, tools (Python functions, MCP servers, other agents), context, compaction. |
| [Flows](docs/flows.md) | Nodes, edges and conditions, routes, loops, parallel nodes, failures and retries, flows inside flows, node types and your own. |
| [Triggers and replies](docs/triggers.md) | How people reach a flow: the terminal chat, chat page and API, ports, requests, concurrency, writing your own triggers and replies. |
| [Packs](docs/packs.md) | Installing, using and writing packs of node types, agents and flows. |
| [Running](docs/running.md) | `modulus run`, one-request mode, the terminal chat and the chat page, watching and stopping requests, pausing and resuming, run history and replay, live updates, evals. |
| [Memory](docs/memory.md) | Conversation memory and vector memory. |
| [The editor](docs/editor.md) | Editing projects as node graphs, the Test pane, shortcuts. |
| [Command line](docs/cli.md) | Every command and option. |

Upgrading a project from Modulus 0.22 or earlier? [MIGRATION.md](MIGRATION.md) explains what changed and how to move it. Working on Modulus itself? [AGENTS.md](AGENTS.md) explains how the code is organized, how to test it and the conventions it follows, for people and coding agents alike. [ROADMAP.md](ROADMAP.md) has the open work, with design sketches.

## Design principles

- **Declarative.** Describe what the system is: which agents, how work moves between them, where requests come from. Modulus does the running.
- **Everything is a file.** Agents and flows are TOML you can read, diff, review and version. The editor writes the same files, keeping your comments.
- **Composable.** Any agent can be used in any flow, and any flow without triggers in another flow, behind as many triggers as you like.
- **Transparent.** Every step, model call, tool call, route and dollar is visible as it happens and kept afterwards.
- **Measured.** Costs are tracked and capped, and evals turn "it seems better" into numbers.
- **Few dependencies.** Plain Python and plain JavaScript: no build step, no framework for the UI, and protocols like MCP spoken directly.

## Roadmap

- [x] Agents and flows (branches, joins, loops) as separate files, with triggers and replies in flows
- [x] Providers: Anthropic, OpenAI, Gemini, Vertex AI, Ollama, with fallbacks between them
- [x] Tools from Python functions, MCP servers and other agents
- [x] Vector and conversation memory
- [x] HTTP API, chat page and terminal chat, with streaming and live progress
- [x] Visual editor, with a Test pane
- [x] Conditional edges, retries, timeouts and error routes; nodes and your own node types
- [x] Costs per step and request, and budgets that stop runaway requests
- [x] Parallel steps and concurrent conversations
- [x] Pausing and resuming, run history and replay
- [x] Evals
- [x] `modulus` and `modulus flow`, built from all of the above
- [ ] A repository of nodes and flows to download
- [ ] More triggers and replies that pull and push data outside Modulus (schedules, webhooks, MQTT)

See [ROADMAP.md](ROADMAP.md) for each open item, with design sketches and where to start in the code.

## License

Modulus is licensed under the **Mozilla Public License 2.0 (MPL 2.0)**. You're free to use, modify and redistribute it under the terms of the MPL; changes to existing MPL-licensed files must be shared under the same license, and new files you create, kept separate from them, can be licensed as you choose. See [LICENSE](./LICENSE) for the full text.

## Contributing

Modulus is in active development, and contributions are welcome: fork the repository, make your change on a branch, and open a pull request explaining what it does and why. Documentation, examples and tests are as valuable as code. Start with [AGENTS.md](AGENTS.md).

Modulus is inspired by Terraform (declarative infrastructure) and LangChain (tool and agent orchestration). If you're building systems of agents and want more control over how they're defined and run, we'd love to hear how it goes: open an issue with ideas, questions or feature requests.
