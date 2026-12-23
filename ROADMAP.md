# Roadmap

Everything that's planned, in one place: what has to happen before the 1.0 release, then open work in
rough priority order, with enough context to pick any item up cold. Sketches are proposals, not
decisions: check them against the code before building. [AGENTS.md](AGENTS.md) covers how the code is
organized, how to test it and the conventions to follow, and [`docs/`](docs) describes every feature
as users see it.

## Where things stand

A project is a folder of TOML files (see [docs/projects.md](docs/projects.md)): agents with their own
providers, models, tools and memories; flows of agent, node and flow steps with conditions, routes,
loops, retries and error routes; and triggers and replies in flows that serve them over HTTP, a chat
page, a terminal chat and Discord. Around them:

- **Models:** Anthropic, OpenAI, Gemini, Vertex AI and Ollama, with streaming (all but OpenAI),
  thinking, prompt caching (Anthropic), fallbacks between models, images in tool results, and prices
  with budgets at every level.
- **Tools:** Python functions (schemas from type hints), MCP servers (stdio and streamable HTTP, a
  hand-written client), other agents (in parallel when read-only), vector memory tools, skills
  (`SKILL.md` folders loaded on demand), and asking the person running the request.
- **Running:** parallel steps, concurrent conversations, checkpoints and resume, run history and
  replay, live reload (Apply), one-request mode for any flow (`-p`, `--continue`), project-
  declared first-run setup (`[setup]`), evals.
- **Editing:** a node-graph editor that patches TOML without losing comments, with a Test pane that
  runs an agent or flow in the running flow's process.
- **Applications:** the code agent (`modulus`) and Modulus Flow (`modulus flow`), in the home template, built only
  from the features above. A test checks that nothing outside `modulus/templates/` names the code agent.

Measured in December 2026 on this repository's eval (`evals/code.toml`, Gemini 4 on Vertex AI): the
code agent passed 12 of 12 runs of the four tasks for $0.55 in all, about 1 minute per small fix and 2 to
3 minutes for a new option with a test. Claude Code passed the same four tasks in 4m 15s for $1.37.

---

## Before 1.0

Releasing Modulus to PyPI as `flyby-modulus`, with `modulus` as a peer to Claude Code.

### Packaging

- [x] `pyproject.toml`: description, classifiers, keywords, project URLs; the duplicate `google-genai`
  and the unused `langchain` removed; `rich` declared (the terminal chat imports it).
- [x] Distribution name `flyby-modulus` (the `modulus` package and command stay).
- [x] README install instructions point at PyPI and the real repository.
- [x] `pip install` from the repository into a clean virtualenv: `modulus init` and `modulus verify`
  work, the home template (agents, prompts, skills) is installed.
- [ ] Set `version = "1.0.0"` when ready for 1.0 (`flyby-modulus` is published on PyPI, currently `0.4.1`).
- [ ] Build the wheel and sdist (`python -m build`) and check they carry every non-Python file:
  `modulus/templates/home/**` (including `skills/*/SKILL.md`), `modulus/editor/static/**`,
  `modulus/core/resources/runtime/static/**`, `modulus/core/nodes/builtin/**`. Install the wheel in a
  clean virtualenv outside the repository.
- [ ] Consider optional extras (`flyby-modulus[anthropic]`, `[gemini]`, `[ollama]`, `[pdf]`) so the base
  install stays lean.
- [x] Mark `modulus plan` as experimental (it diffs against `.modulus.state.toml`, which nothing
  writes yet, so everything shows as new).
- [ ] Finish, hide or mark as experimental `modulus destroy` (currently a stub).

### Validation

- [ ] **Live runs on Anthropic and OpenAI.** Every live measurement so far used Gemini 4 on Vertex AI.
  Run `evals/coder.toml` with Claude and OpenAI tiers, and check image passing and tool loops against
  the real APIs (both adapters' image formats have only been tested against stand-ins).
- [ ] **The Linux sandbox** (`SANDBOX = "on"` with `bwrap`) and **a real third-party MCP server** from
  npm: so far exercised only by unit tests and a stand-in server.
- [ ] **A real-browser pass** (Chrome, Safari, Firefox; light and dark; phone width) on the editor and
  the chat page, which have only been driven in jsdom. Most likely to have layout bugs: port positions
  on route rows, the routes editor at the inspector's width, long names in the sidebar, the full-size
  prompt and code editor, the Test pane, and the chat page's sidebar on phones. Consider Playwright
  smoke tests (`tests/ui/`) that start `modulus config` and `modulus run` on a scaffolded project.
- [ ] **Authentication for servers on the network.** API and chat nodes have none, and
  `modulus config --host 0.0.0.0` lets anyone who can reach it edit the project:
  `api_key = "@env:MODULUS_API_KEY"` on HTTP triggers (requests need `Authorization: Bearer`; the chat page
  asks for the key once), and `--password` (or `MODULUS_EDITOR_PASSWORD`) for the editor.

### The code agent, compared with Claude Code

High-impact features that make `modulus` complete in daily use. Each should be a general feature
first (the code agent is an application of Modulus, not part of it), then used from the home template.

- [x] **Terminal ergonomics** (`modulus/core/resources/runtime/terminal.py`): `@file` completion to name
  files in the prompt; `!command` to run a shell command from the prompt without a model turn;
  a session picker (`--resume`, `/sessions`) beyond `--continue`'s most recent one; `/compact` to shorten
  the conversation on demand; Shift+Enter multiline input.
- [x] **Clipboard image paste** in terminal chat: paste an image from the clipboard into the prompt.
- [x] **`web_search`:** a search tool, so the agent can look up documentation, error messages and
  changelogs without already having a URL.
- [ ] **MCP in the workspace:** discover a repository's `.mcp.json` (asking before the first start of a
  stdio server), and load the schemas of large MCP servers on demand instead of sending every one with
  every model call (a `tool_search` tool, or deferred tools).
- [x] **Repo map:** the `repo_map` tool and a short map in the code agent's first prompt, a ranked outline of the
  repository within a token cap, cached in `.modulus/repo_map.json`.
- [x] **Attach:** `modulus attach` joins a running terminal session from another pane, to watch it or, unless
  `--read-only`, to type and answer its questions.
- [x] **Supervising from a program (0.24):** `modulus events` prints a live session's events as JSON lines
  (progress, questions and approvals with ids, each request's end), and `modulus answer` answers a question by its id.
- [x] **Supervising a long session (0.25):** `modulus send` for messages and chat commands; questions that say which
  agent asks and whether the command is destructive; read-only commands over ssh approved per host; caps and round
  limits that ask instead of ending the task; and unmerged work carried on after a restart.
- [x] **Tuning by measurement (0.26):** `modulus insights` counts what agents did in saved sessions and the
  workarounds among it (`nohup`, `sleep`, `| tail`, `ssh` by hand); evals fail a case on how it was done
  (`forbid_command`, `expect_command`, `forbid_tool`, `max_seconds`), record behaviour per run, and take `--profile`;
  `evals/behaviour.toml` holds the cases. Tools' images work on every backend.
- [x] **Tuning the code agent (0.26.1, 0.27):** the coding worktree starts from the working tree as it is;
  `run_command` refuses `nohup`, `&`, long `sleep` and file-writing shell scripts and names the tool to use;
  background output is logged and long output saved whole; `list_processes`; worktree helpers say when nothing
  reached the workspace; model calls retry with backoff; the todo list survives restarts; new caches, binaries, large
  files, dotfiles and secrets stay out of commits.
- [x] **Sessions for programs (0.27):** `modulus start` and `modulus stop` (a chat with no terminal),
  `modulus -m` (a first message), `modulus mcp` (the session commands as MCP tools), per-agent cost in `task_done`,
  one-line question summaries, and the session picked from the current folder.
- [x] **Reading the chat, and trust (0.28):** approvals laid out as a command to read (where it runs, the command
  as highlighted code), Markdown notes, a flow's plumbing left out, results' verdicts, narrow-screen layout and
  resize tests; checkpoints the agent can undo to; a note when background jobs start on a busy machine; sandboxed
  commands that run without asking, with an optional network cut; experimental tools to message Claude Code sessions.
- [ ] **Tuning the code agent, the rest:** a before-and-after eval on a free local model, per-model prompts,
  routing by measured results, an undo tool for the agent, hosts and resource checks for remote work, batched
  approvals, and the rest of IDEAS.md.
- [ ] **Unattended supervision, the rest:** a permission policy for unattended runs (allow read-only commands, deny
  writes except named output files, fail fast instead of waiting), `modulus -p` with that policy, per-run state in
  `modulus runs --json` (running, waiting for approval, finished, failed), notification hooks on approval needed and
  finished, and a fixed working folder (`--workspace PATH`) so outputs land where the supervisor expects.
- [x] **Lifecycle hooks** (`session_start`, `user_prompt`, `pre_tool`, `post_tool`, `stop`): run a project's formatter, linter or
  type checker after edits and put the diagnostics in the edit's result, without an extra model turn.
- [x] **Checkpoints inside a step:** `Agent._answer` saves its messages and spending after each round of
  tool calls, so a long lead step that's stopped or crashes at turn 35 resumes at turn 35, not turn 0
  (today checkpoints are between flow steps).
- [x] **Parallel `delegate` workers in git worktrees:** `isolation = "worktree"` on an agent tool, so
  several workers edit at the same time and their changes are applied back automatically.
- [ ] **Coder state that survives a reload:** what the coder's tools remember (`_read`, `_baseline`,
  `_approved` in `functions/code.py`) is module state, lost when the file is reloaded mid-session. Keep
  it in a per-workspace object outside the reloaded module, and save `_read` and `_baseline` with the
  run's checkpoint.
- [ ] **Routing questions without a model:** teach `route_rules` to send unambiguous read-only questions
  straight to `ask`, skipping the triage call.
- [ ] **Huge command output to a file:** spill output beyond a limit to a temporary file, with the head
  and tail in the result, rather than cutting it in the middle.

---

## Next up

### Triggers and replies that pull and push data

**Done (0.23):** deployments are gone. A flow holds its own `[node.<name>]` blocks, including
triggers (`kind = "trigger"`: HTTP routes under `/hooks/<node><path>` on the node's `port`, or a
terminal takeover with `run()`; the trigger holds the conversation with `ask`, `progress`, `failed`,
`notify`) and replies (`kind = "reply"`, `send`), reached by `next` and routes like any node. The
terminal chat, chat page and JSON API are bundled packs (`modulus/packs/`), the discord pack (0.2.0)
and code pack (0.2.0) follow the same model, and `modulus migrate` plus `MIGRATION.md` move 0.22
projects over.

**Still missing:**
- Built-in `schedule` and `fetch` triggers (polling/cron) and a built-in `webhook` reply.
- Optional `mqtt` / `grpc` triggers and replies.
- Editor: the redesign around one graph per flow (every node kind, subflows collapsed with
  drill-in, one library of agents, flows, node types and packs).

### Structured outputs and control over what each step sees

**Why.** Routing on a model's answer depends on it writing a `ROUTE:` line or JSON by itself, and each
step gets the request, every input and (in loops) its previous answer, which grows fast.

- **Structured outputs:** `output_schema = { verdict = "approved|revise", notes = "string" }` on a
  step. The agent is asked for JSON, through the provider's structured mode where there is one,
  otherwise validated with one retry. Conditions (`if = { json = "verdict", ... }`) become reliable,
  and `output = "notes"` makes one field the step's output.
- **Step inputs:** `include_request`, `include_previous`, `inputs = "all" | "latest"`, and
  `max_input_chars` (cut long inputs, or summarize them with a named cheap agent).

**Touches:** `flow.py` (`_compose`), `models/flow.py`, `parser.py`, `verify.py`, `kinds.js`,
`llm/*.py` (structured modes).

### Asking the person, everywhere

**Why.** Tools can ask the person running a request (`ask_user`) in the terminal chat, and through
triggers that define `ask()` (the Discord pack). In the chat page and the API, they get "no one to
ask".

- **Chat page:** a `question` progress event the page shows with its choices; the request waits for
  `POST /_modulus/deployments/<flow>/answer/<run id>`.
- **Approval step:** `type = "approval"` pauses the flow until a person approves, rejects or edits
  the text; routes `approved` / `rejected`. With run checkpoints, a request can wait for hours.
- **Reminders and expiry for waiting runs:** unanswered durable `ask_user` waits stay in status
  `"waiting"` indefinitely today; reminders and expiry need the scheduled sweep that comes with the
  serverless runtime.

**Touches:** `human.py`, `fastapi_runtime.py`, `chat.js`, a built-in node.

### Packs and registry

**Done:** versioned packs (`pack.toml`, `nodes/<type>/`, `functions/`, `prompts/`, `skills/`), local
folder registry (`index.toml`, `MODULUS_REGISTRY` / `[pack_settings].registry`), `modulus install` /
`modulus remove`, vendoring into `packs/<name>/`, `modulus.lock` SHA-256 pinning, `<pack>.<type>`
node naming, and `modulus verify` checks (`modulus/core/packs.py`, `modulus/cli/commands/packs.py`).

**Still to come:**

- **Hosted registry:** git and HTTPS registry backends (the `Registry` interface in `packs.py` is
  already shaped for them) and a default hosted registry.
- **Publishing and discovery:** `modulus publish` and `modulus search <text>`.
- **Editor:** a "Browse" tab in the library, with Install buttons, and showing/editing pack agents and flows (the editor currently ignores pack agents and flows).

### Skills: what's left

Skills load on demand from `SKILL.md` folders (`modulus/core/skills.py`). Still open, from the Agent
Skills format and Claude Code's use of it:

- **The person invokes a skill:** `/<skill-name> [arguments]` in the terminal chat and the chat page,
  after the built-in commands, injecting the skill's instructions into the turn. `$ARGUMENTS` (and `$1`,
  `$2`, ...) in the body are replaced with what was typed.
- **Who may invoke it,** in the frontmatter: `disable-model-invocation: true` (only the person, by
  `/name`; left out of the model's list) and `user-invocable: false` (only the model).
- **Agents without file tools:** a `read_skill_file(name, path)` tool, kept inside the skill's folder,
  so an agent with no `read_file` can still use a skill's reference files.
- Later, if needed: `allowed-tools` in the frontmatter, and running a skill in a forked agent
  (`Agent.fork()` already exists).

---

## The coder: cost and quality

- **Prompt caching on Gemini.** On Vertex AI's global endpoint, gemini-4-neon reported implicit cache
  hits in a coder run, but gemini-4-hydrogen and gemini-4-carbon (the default lead and reviewer) reported
  none in testing (4K to 15K token prefixes, sent again seconds apart). Explicit context caching
  (`client.caches.create` for a stable system prompt and tools, refreshed on change) could cut the
  input cost of long tool loops substantially.
- **Server-side context editing for Claude** (`clear_tool_uses`) instead of client-side compaction:
  keeps thinking blocks valid without rebuilding turns, and the prompt cache warm.
- **OpenAI caching:** pass `prompt_cache_key` so requests of one conversation land on the same cache.
- **The review step.** The reviewer on the strong tier is the slowest part of a large change (30 to
  100 seconds a turn on Carbon). Measure a reviewer on the mid tier at higher effort against the eval.
- **Fewer git processes per request:** cache what doesn't change in a session (the test command, the
  branch), and collapse the status checks in `_tree_state` into one `git status --porcelain=v2 --branch`.

---

## Smaller items

### Evals

A `judge = "<agent>"` check (a model grades the answer against `judge_prompt`, for answers no string
test can judge), and a "Run evals" button in the editor's Test pane.

### Run history

A "Runs" page served by `modulus run`, reusing the chat page's trace view, and `modulus replay --flow
<other>` to replay a request against a different flow.

### Test pane

Keep a test's conversation going across messages (it sends a `session_id`, but the pane starts a new
one each time).

### Token streaming for OpenAI

The OpenAI adapter accepts `on_delta` but doesn't stream yet, and doesn't request reasoning summaries,
so OpenAI requests can't be stopped mid-reply and show no live output. Stream through
`client.responses.stream(...)` and map `effort` to `reasoning={"effort": ...}`.

### Concurrency

Per-LLM `retries` for transient API errors inside one step (so a step's retries don't redo its tool
calls; fallbacks cover part of this), and a per-model lock for local models that can only serve one
request at a time.

### Live reload

Changing a trigger's port without a restart, and an automatic
reload on save (`modulus run --watch`).

### Docker

The container always runs `modulus run`, and the `Dockerfile` comments still describe deployments.
Add `FLOW=<name>` and pass it on (`modulus run --no-open "${FLOW:-}"`), and update the comments for
flows with triggers.

### Pasting api and chat nodes

A pasted `api.request` or `web.chat` node keeps its `path`, so pasting into the same flow creates a duplicate
path that verify flags. On paste, give it a free path (`/chat` → `/chat_2`): `insertBlocks()` in
`graph.js`.
