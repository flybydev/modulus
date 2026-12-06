# Plan

The next round of work on Modulus, from RECOMMENDATIONS.md, the ROADMAP and the benchmark against
Claude Code (December 2026). Each phase ends with the test suite passing and the README, AGENTS.md
and ROADMAP updated for what changed. Live model runs are left out unless asked for: everything is
tested with the fakes in `tests/`.

## Phase 1: `modulus eval`

The benchmark that made the coder competitive lived in a scratchpad. Make it a command that works
for any deployment.

- **Eval files**, TOML: `deployment = "coder"` and `[[case]]` tables with `name`, `input`, and checks:
  `expect_contains` (a list, each item a string or a list of alternatives), `expect_regex`, and
  `check` (a shell command run in the case's workspace; exit 0 passes). Optional `setup`: a list of
  `{ file, old, new }` replacements (planting a bug) or shell commands, run before the input.
- **Workspaces:** `workspace = "clone"` runs each case in a fresh `git clone` of a repository
  (`repo`, default the repository the eval file is in), with `MODULUS_CWD` / `CODER_WORKSPACE`
  pointing at it, so the coder works on the copy and the working tree is never touched.
- **Running:** `modulus eval <file> [--case NAME] [--runs N] [--max-cost D]` runs each case in process
  through the deployment, like `modulus code -p`, and prints a table: pass, seconds, cost, turns.
- **Results** saved to `.modulus/evals/<eval name>/<timestamp>.json`; `--compare` shows each case
  against the last saved result (or `--baseline <file>`), with pass changes, time and cost deltas.
- **The coder's tasks** as `evals/coder.toml` in this repository (the four benchmark tasks).

Files: `modulus/core/evals.py` (new), `modulus/cli/commands/eval.py` (new), `cli/main.py`,
`evals/coder.toml`, `tests/test_evals.py`, README, AGENTS.md.

## Phase 2: keep the coder's system prompt the same across requests

`environment()` puts git status, recent commits and the todo list into the system prompt, so a
follow-up in a chat changes the prompt's start and loses the provider's cache of the whole
conversation.

- Split the agent's `context` in two: `context` (joins the system prompt: the workspace, the test
  command, the repository's guide, all of which rarely change) and `turn_context` (a function whose
  text is added to the new user message of each request: branch, uncommitted changes, recent commits,
  the todo list).
- The coder's todo list is cleared when a new request starts (it lingered from earlier tasks).
- Static parts of the environment are computed once per workspace (git is spawned less).

Files: `core/resources/agent.py`, `core/models/agent.py`, `core/parser.py`, `core/build.py`,
`verify.py`, `kinds.js`, `templates/home/functions/code.py`, `agents/coder*.toml`, tests.

## Phase 3: run history

Keep every run, not only the unfinished ones, so failures and costs can be looked at later and runs
replayed after a change.

- A finished run keeps its file in `.modulus/runs/<deployment>/` with status `done` or `failed`,
  its output, error, cost and the full trace. `keep_runs` under `[deployment]` (default 200) caps how
  many are kept; unfinished ones are kept as before.
- `modulus runs [deployment] [--all] [--failed]` lists runs (unfinished by default, as now);
  `modulus runs show <id>` prints one: input, each step with its time, cost, tool calls and output.
- `modulus replay <id>` runs a stored input again against the current files and shows the old and
  new answers, times and costs side by side.
- Evals record the run ids of their cases.

Files: `core/runs.py`, `core/resources/deployment.py`, `core/models/deployment.py`, `parser.py`,
`verify.py`, `cli/commands/runs.py`, `cli/main.py`, `tests/test_runs.py`.

## Phase 4: agents that run several requests at once, and parallel work

- **Forked agents:** `Agent.fork()` returns a copy that shares the model, tools, memories and settings
  but has its own per-request state (`last_*`, budget, events, cancel). Flow steps and agent tools run
  a fork, so the same agent can serve two callers at the same time.
- **Loop protection** moves from `busy` to the chain of agents a task came through: an agent can't be
  handed a task by an agent it is itself working for.
- **Parallel agent tools:** agent tools marked `read_only = true` (the coder's `explore`) run at the
  same time when the model asks for several in one turn, like read-only function tools do now.
- **Parallel flow steps:** every step that's ready at the same time runs in a thread pool; outputs are
  delivered in the same order as before, so routing and traces stay deterministic.
- **Deployments** take a lock per session instead of one for everything, so two people (or two
  chats) don't wait on each other. Conversation memory writes are locked.

Files: `core/resources/agent.py`, `core/resources/flow.py`, `core/resources/deployment.py`,
`core/resources/memory/`, `core/build.py`, `templates/home/agents/coder.toml`, tests in
`test_agent_tools.py`, `test_flow.py`.

## Phase 5: closer to Claude Code

- **`web_fetch`** tool for the coder: fetches a URL (http and https only, no private addresses),
  turns HTML into text, and clips it. Asks before fetching a host it hasn't fetched from before.
- **Background processes:** `run_command(..., background=true)` starts a long-running command (a dev
  server) and returns an id at once; `read_process(id)` shows its new output, `stop_process(id)` stops
  its process group. All are stopped when modulus exits.
- **Approval rules that persist:** `allow` and `deny` lists of command patterns in
  `.modulus/permissions.toml` in the workspace and in the home project. "Don't ask again" can save the
  rule for the workspace. Deny always wins.
- **`/undo`** in the terminal chat: puts the files back as they were before the last request (from the
  baseline snapshot) and forgets that exchange.
- **Fallback LLMs:** `fallback = "<llm>"` on an `[llm.x]` block. When a call fails with an error worth
  retrying (overloaded, rate limited, a stall, a 5xx) after the provider's own retries, the agent uses
  the fallback for that turn, rebuilding turns when the provider changes.
- **MCP tools:** `[tool.x] type = "mcp"` with `command`/`args`/`env` (stdio) or `url`/`headers`
  (streamable HTTP), using the official `mcp` SDK as an optional dependency. Every tool the server
  lists becomes a tool of the agent, prefixed with the block's name; `tools = [...]` picks some.

## Phase 6: test pane in the editor

- A running deployment takes `POST /_modulus/test` (with its token, as Apply does, in place of a
  `--dev` flag): builds the named agent or flow from the files on disk and streams its events (the
  chat page's NDJSON format). The editor server passes tests on, so the page never sees the token.
- The editor gets a Test drawer for the open agent or flow: type a message, see the reply and the
  steps, tool calls and costs as they happen. Without a running `--dev` deployment it says how to
  start one.

## Phase 7: smaller improvements

- **Targeted tests first:** the coder's check runs the test files for the changed modules first and
  the full suite only when they pass.
- **Test failures from other runners:** Go, Rust (cargo), Jest/Vitest failure lines, so new failures
  are told apart from old ones outside Python too.
- **`@plan`:** the lead explores without changing anything, writes a plan, asks the person to approve
  it (`ask_user`), then carries it out in the same conversation.
- **Images and PDFs:** `read_file` reads PDFs as text (`core/documents.py`), and images as image
  parts the models can see (Anthropic, Gemini, OpenAI and Ollama adapters).
- **Sandbox (optional):** `SANDBOX = "on"` runs the coder's commands under `sandbox-exec` on macOS
  and `bwrap` on Linux, with writes allowed only in the workspace and the temp folder.

## Phase 8: the coder as an ordinary deployment

The coder's behavior is all in the home template (agents, flow, prompts, functions), but a few of its
conveniences are hard-coded in the CLI, so no other deployment can have them. Move them into
features any deployment gets, so a coder (or anything like it) can be built without changing Modulus:

- `modulus run <deployment>` takes `-p "..."` (one request, answer on stdout, piped input added),
  `--output-format json`, `--max-cost` and `--continue` (the last conversation in this folder).
  `modulus code` becomes a short alias: create or update the home project, then run its `coder`
  deployment with the same options.
- First-run setup questions come from the project: a `[setup]` table in modulus.toml says which
  questions to ask (providers, keys, model tiers, effort), and `modulus run` asks them the first time.
  The coder's setup becomes that table in the home template.
- Evals set only `MODULUS_CWD` for a case's workspace (the coder reads it), and `modulus eval` needs no
  special case for the coder's deployment.
- AGENTS.md says the rule: nothing outside `modulus/templates/` knows about the coder.

## Status

- [x] Phase 1: `modulus eval`
- [x] Phase 2: stable system prompt
- [x] Phase 3: run history
- [x] Phase 4: forked agents and parallel work
- [x] Phase 5: web_fetch, background processes, permissions, /undo, fallback LLMs, MCP
- [x] Phase 6: test pane
- [x] Phase 7: smaller improvements
- [x] Phase 8: the coder as an ordinary deployment
