# Roadmap

What to build next, in rough priority order, with enough context to pick any item up cold. Each
item says why it matters, a design sketch, the files it touches, and what "done" looks like.
Sketches are proposals, not decisions. Check them against the code before building.
[AGENTS.md](AGENTS.md) covers how the code is organized, how to test it and the conventions to follow.

## Where things stand

A project is a directory (see the README):

- `agents/<name>.toml` holds one agent with its own provider, LLM, tools and memory.
- `flows/<name>.toml` holds steps that run agents or nodes (`type = "http"`, ...), wired with `next` (with optional conditions) and `routes`; loops are capped by `max_rounds`. Steps take `retries`, `retry_delay`, `timeout` and `on_error`.
- `nodes/<name>/` (optional) holds a project's own node types: `node.toml` (manifest) and `node.py`.
- `deployments/<name>.toml` holds api, chat, text, console and file nodes wired to flows.
- `modulus.toml` holds `[vars]` (also usable for a provider's `type` and an LLM's `model`) and `[prices]`.
- Agents can hand tasks to other agents (`[tool.x] type = "agent"`), have budgets (`max_cost`), compact long requests (`compact_at`) and get per-request context (`context`).
- The home template (`modulus/templates/home/`) holds the coder (`modulus run coder`) and the flow builder.

`modulus config` only edits. `modulus run [deployment]` checks, pulls models and serves.

| Area | Files |
| --- | --- |
| Config models and parsing | `modulus/core/models/`, `modulus/core/parser.py`, `modulus/core/project.py` |
| Building runtime objects | `modulus/core/build.py` |
| Agent: tool loop, memory recall and save, agent tools, budgets, compaction, progress events | `modulus/core/resources/agent.py` |
| Prices and costs; asking the person running a request | `modulus/core/resources/llm/prices.py`, `modulus/core/resources/human.py` |
| The coder and the flow builder | `modulus/templates/home/` (`functions/code.py`, `functions/builder.py`, their agents, flows and prompts) |
| Flow engine: scheduler, joins, conditions, routes, loops, retries and errors, progress events | `modulus/core/resources/flow.py` |
| Node types: manifest loading, NodeContext, templates; built-ins | `modulus/core/nodes/__init__.py`, `modulus/core/nodes/text.py`, `modulus/core/nodes/builtin/<type>/` |
| Deployment graph and HTTP server | `modulus/core/resources/deployment.py`, `modulus/core/resources/runtime/fastapi_runtime.py` |
| Chat page | `modulus/core/resources/runtime/static/chat.{html,js,css}` |
| CLI | `modulus/cli/commands/*.py` (`verify.py` holds every config check) |
| Editor server (file API, line-level TOML patching) | `modulus/editor/server.py`, `modulus/editor/document.py` |
| Editor UI | `modulus/editor/static/kinds.js` (schemas per file kind), `app.js` (canvas), `library.js` (sidebar, navigation, file cache) |
| Providers, LLMs, embeddings (OpenAI, Anthropic, Ollama, Gemini and Vertex AI) | `modulus/core/resources/{provider,llm,embedding}/`, `modulus/core/resources/registry.py` |
| Tests | `tests/test_*.py`, one file per area (see AGENTS.md) |

Run the tests with `pytest`, from a venv with `pip install -e '.[dev]'`. The editor and chat page
have only been driven in jsdom, never checked in a real browser (see [Browser check](#browser-check-of-the-ui)).

---

## Next up

### Test pane in the editor

**Why.** Changing a prompt means save, restart `modulus run`, then open the chat. This is the
slowest part of building agents, and it slows every other change down.

**Sketch.**

- **Where:** a "Test" drawer in the editor, for the open agent or flow. You type an input and see
  the reply with the same trace view as the chat page, including live agent activity.
- **Keeping the editor edit-only:** the editor never starts processes. It sends the test to a
  running `modulus run`, which gets a dev-only route:
  - `POST /_modulus/test {"kind": "flow"|"agent", "name", "message", "stream"}`
  - The route builds that flow or agent from the files on disk at request time, so a save is
    enough and no restart is needed. It reuses `build_flows()` / `build_agent()`, and the chat
    page's NDJSON streaming.
- **Reloading:** Apply already reloads a running deployment (`modulus/core/live.py`); the test route can reuse its builder.
- **When nothing is running:** the pane says "start `modulus run` to test".
- **Turning it on:** `modulus run --dev`, so production deployments don't expose arbitrary agents.

**Touches:**

- `fastapi_runtime.py`: the new route.
- `run.py`: the `--dev` flag.
- Editor `index.html`, `app.js` and `library.js`: the drawer. The chat page's trace and activity
  rendering could move to a shared script.

**Done when:** you edit a prompt in the editor, press Test, and see the new behavior without
restarting anything.

### Reliability in flows (partly done)

**Done:** per-step `retries` (doubling `retry_delay`), `timeout` and `on_error = "<step>" | "@exit"`;
failed requests answer with `{error, flow, step}` instead of a bare 500; errors that retrying can't
fix (`NodeError(retry=False)`, e.g. an HTTP 404) skip the retries. Agent timeouts are cooperative:
the deadline is passed to each LLM request as its HTTP timeout and checked between tool rounds and
while streaming. A node step with a `timeout` runs in a thread that's abandoned when it runs over.

**Still slow:**

- One request at a time per deployment, because of the global lock in `Deployment.push`.
- Parallel branches run one after another.

**Sketch.**

- **Concurrency:** agents keep per-request state (`last_tool_calls`, `last_memory_events`,
  `last_answered`, `on_event`, `_deadline`). Move that into a per-call result object so one agent can serve
  several requests at once, then drop the global lock (or make it per agent, to protect local
  models).
- **Parallel branches:** the scheduler in `Flow.run` picks one ready step at a time. Instead, run
  all ready steps in a thread pool per wave. Conversation and vector memory need locks for writes
  (`LocalMemory` saves to disk).
- **Per-LLM retries:** `retries` on `[llm.x]` for transient API errors inside one step, so a step's
  retries don't redo its tool calls.

**Touches:** `agent.py`, `flow.py`, `deployment.py`, `build.py`.

**Done when:** a fan-out of two API-model agents takes the time of one, not two.

### Run history

**Why.** Traces live only in the chat page's localStorage or in an API response. There's no way to
answer "why did the verifier loop three times at 2am?", no cost visibility, and no way to replay a
run after changing a prompt.

**Sketch.**

- **Saving runs:** after each event (`Deployment.push`), write
  `.modulus/runs/<date>/<id>.json` with the deployment, the node it came in on, the input, the
  session_id, the trace (already rich: steps, routes, tool calls, memory events, timings), the
  output and any error.
- **Token counts and cost:** done. Each agent step's trace entry has `tokens` and `cost` (see
  `modulus/core/resources/llm/prices.py`); runs only need to be kept.
- **Viewing:** `modulus runs [--deployment] [--failed]` lists runs; `modulus runs show <id>` prints
  one. Optionally a "Runs" page served by `modulus run` at `/_modulus/runs`, reusing the trace view.
- **Replay:** `modulus replay <id> [--flow other]` reruns the stored input against the current files
  and shows a side-by-side diff of the outputs.
- **Retention:** `keep_runs = 1000` under `[deployment]`.

**Touches:** `llm/*.py` (usage), `agent.py`, `flow.py`, `deployment.py`, new
`modulus/cli/commands/runs.py`, `fastapi_runtime.py`.

---

## Soon after

### More node types: pull and push data outside Modulus (flow steps done)

**Done:** flow steps take a `type`. Node types are folders with a `node.toml` manifest (fields,
version, `requires`) and a `node.py` (`run(input, config, ctx)`, optional `check(config)`). The
built-ins (`http`, `function`, `template`, `read_file`, `write_file`) live in
`modulus/core/nodes/builtin/` in that format, and a project adds its own in `nodes/<name>/`. The editor
builds forms from the manifests (`library.node_types`, `stepFields()` in `kinds.js`), and `verify`
checks settings against them. Templates (`{input}`, `{from.step}`, `{input.json.path}`, `{vars.X}`,
`{env.X}`, `|url`, `|json`) are in `modulus/core/nodes/text.py`.

**Still to do: deployment nodes.**

| Node | Kind | What it does |
| --- | --- | --- |
| `schedule` | source | Fires on an interval or cron (`every = "15m"` or `cron = "0 * * * *"`), with fixed `text`. |
| `fetch` | source | Polls a URL; emits when the content changes, or every time. |
| `webhook` | sink | POSTs what arrives to a URL (Slack, Discord, an internal service), templated. |
| `mqtt` / `grpc` | source and sink | For the drone: subscribe to telemetry or events, publish commands. Probably optional extras, not core dependencies. |

Deployment nodes could use the same manifest format with a `[node] kind = "source" | "sink"` and a
`start(config, emit)` / `receive(text, config)` entry point, so the repository below can carry both.

**Touches:** `deployment.py` (scheduler thread, new nodes), `models/deployment.py`, `verify.py`, `kinds.js`, README.

**Done when:** a deployment can run `http (fetch weather) → analyst → http (post to Slack)` every 15
minutes with no chat or API involved.

### A repository of nodes and flows

**Why.** People will write the same nodes (Slack, Notion, a database query) and the same flows
(research-verify loops, triage). Sharing them should be a download, not a copy-paste.

**What's in place for it:** a node type is already a self-contained folder with a versioned
manifest that lists its pip `requires`, and the engine, editor and `verify` only learn about nodes
through `load_node_types()` (`modulus/core/nodes/__init__.py`), which merges built-ins and
`nodes/<name>/`. Flows and agents are single files that refer to each other by name.

**Sketch.**

- **Commands:** `modulus add node <name>[@version]` downloads a folder into `nodes/<name>/` and
  offers to `pip install` its `requires`; `modulus add flow <name>` downloads `flows/<name>.toml`
  plus the agents (`agents/`, `prompts/`) and node types it uses, refusing to overwrite files that
  differ. `modulus search <text>` lists matches.
- **Index:** a static JSON index (a Git repo or a bucket) of `{name, kind, version, description,
  url, sha256}`; packages are tarballs of the folder. No server code needed to start.
- **Lock file:** `modulus.lock` records what was added, from where, at what version and hash, so
  `modulus add` is reproducible and `modulus outdated` can compare.
- **Manifest additions:** `modulus = ">=0.3"` (compatible engine versions), `license`, `homepage`,
  `examples` (a flow snippet the editor can paste).
- **Trust:** nodes are code. Show the source and `requires` before installing; never run a
  downloaded `node.py` until it's added. A flow alone is just TOML, but it can reference functions.
- **Editor:** a "Browse" tab in the library listing the index, with Add buttons.

**Touches:** new `modulus/cli/commands/add.py`, `modulus/core/nodes/__init__.py` (version checks), `library.js`.

### Control over what each step sees

**Why.** Each step gets the request, every input wired into it and, in loops, its own previous
answer. In long loops that grows fast, and there's no way to hide the request from a step or keep
only the latest input. Routing also depends on the model writing a `ROUTE:` line.

**Sketch.**

- **Step options:** `include_request = true|false`, `include_previous = true|false`,
  `max_input_chars` (cut long inputs, or summarize them with a named cheap agent),
  `inputs = "all"|"latest"`.
- **Structured outputs:** a step can declare `output_schema = { verdict = "approved|revise", notes = "string" }`.
  - The agent is asked for JSON. Use the provider's JSON or structured mode where there is one;
    otherwise validate and retry once.
  - Edges and routes can already test fields (`if = { json = "verdict", value = "approved" }`); a
    schema makes that reliable instead of depending on the model happening to write JSON.
  - The flow output can be one field (`output = "notes"`).
- **Labels:** inputs are currently labeled `## From <step>`. Optionally include the agent's name when
  it differs from the step's name (`## From second_opinion (analyst)`), a one-line change in
  `Flow._compose`.

**Touches:** `flow.py` (`_compose`), `models/flow.py`, `parser.py`, `verify.py`, `kinds.js`.

### Flows as steps (subflows)

**Why.** Reusing a whole loop (for example `research`) inside a bigger flow currently means copying
and pasting steps, and the copies drift apart.

**Sketch.**

- **Config:** `[step.research] flow = "research"` (instead of `agent`) runs another flow as one step,
  with its input and output as text.
- **Traces:** the subflow's trace nests inside the step's trace entry.
- **Editor:** the step shows as a flow-colored node, and double-click opens the subflow (the
  breadcrumbs already support this).
- **Verify:** reject cycles of flows (A uses B, B uses A).

**Touches:** `flow.py` (step runner), `build.py` (build referenced flows recursively), `verify.py`,
`kinds.js`, `library.js` (open target), chat trace rendering.

### Evals

**Why.** Prompt changes across a researcher → analyst → verifier stack are hard to judge by feel.

**Sketch.**

- **Test cases:** `tests/<flow>.toml` holds cases like
  `[[case]] input = "...", expect_contains = [...], expect_regex = "...", judge = "<agent>", judge_prompt = "..."`.
- **Running:** `modulus test [flow] [--runs 3]` runs every case, prints a pass/fail table with
  timings and costs, and saves results with the run history.
- **Comparing:** `--compare <git-ref>` or `--baseline <results file>` shows regressions.

**Touches:** new `modulus/cli/commands/test.py`, reuses `build_flows()`. Would pair well with the
editor's test pane ("Run evals" button).

### Token streaming in chat (all but OpenAI done)

**Done for Ollama, Gemini and Anthropic:** their adapters' `chat(on_delta=...)` stream thinking and text when a chat is watching. The chat page shows the thinking live, folds it into "Thought for Xs" when the step is done, and streams the reply. **Still open:** the OpenAI adapter accepts `on_delta` but doesn't stream yet, and doesn't request reasoning summaries. The Anthropic adapter hasn't been run against the live API yet, only against a stand-in: check it with a real key.

**Why.** Agent activity shows who's working, but the final answer still arrives all at once.

**Sketch.**

- **Providers:** stream in the OpenAI adapter the way the others do.
- **Agent:** emits `{"event": "token", "text"}` through `on_event` for the step whose output becomes
  the flow output. That's only knowable for the last step, so stream every step's tokens and let
  the page show them under that step in the activity list, then the final answer.
- **Tool calls:** streaming with tool calls needs care, since providers stream tool-call arguments too.

**Touches:** `llm/*.py`, `agent.py`, `chat.js`.

---

## Smaller items

### Security

API and chat nodes have no authentication, and `modulus config --host 0.0.0.0` (the Docker editor
mode) lets anyone on the network edit files.

- Add `[deployment] api_key = "@env:MODULUS_API_KEY"`. Requests need `Authorization: Bearer`; the
  chat page asks for the key once and keeps it in localStorage.
- Add an optional `--password` (or `MODULUS_EDITOR_PASSWORD`) for the editor, as basic auth or a
  token cookie.
- The editor's `/api/file` route is already limited to the project folder, and not the graph files.

### Choosing the deployment in Docker

`docker/entrypoint.sh` always runs `modulus run`, so it picks `default` or the only deployment.
`modulus run` now starts every deployment, so this is only needed to run *one* of several. Add `DEPLOYMENT=<name>` and pass it on: `modulus run --no-open "${DEPLOYMENT:-}"`. Update the
Dockerfile comments and `docker/flyby-service/modulus.toml`.

### ~~Live reload in `modulus run`~~ (done)

Apply in the editor, and `modulus apply`, reload a running deployment in place
(`modulus/core/live.py`). Still open:

- Re-running text nodes on reload, as an option.
- Changing the port without a restart.
- An optional automatic reload on save (`modulus run --watch`).

### Human approval step

Tools can already ask the person running a request and wait (`modulus.core.resources.human.ask_user`),
in the terminal chat. Still open: the same in the chat page (a question event the page answers, with
the request waiting), and a step `type = "approval"` that pauses the flow until a person approves,
rejects or edits the text. Routes: `approved` / `rejected`.

### The coder: what's next

**Done:** stoppable commands (process groups, Ctrl+C kills them), parallel read-only tool calls,
approvals scoped to the program and its subcommand, the lead keeping its conversation across loop
rounds (`keep_context`), the reviewer getting the diff in its input, summaries by the cheap tier
(`compact_llm`), `multi_edit`, persisted sessions (`modulus code --continue`) and headless runs
(`modulus code -p`). Measured on this repository (December 2026, Gemini 4): a codebase question
answered in 3 turns for $0.04, a small fix with a test in 47s for $0.07.

**Still open:**

- **Faster checks:** the check step runs the whole test suite (32s of the 47s above). Run the tests
  for the changed modules first (`tests/test_<module>.py`), and the full suite only when they pass.
- Run it against Claude (the tiers in `modulus.toml`) and compare cost per finished task with Gemini.
- Server-side context editing for Claude instead of client-side compaction (keeps thinking blocks valid
  without rebuilding turns, and the prompt cache warm).
- An automated measurement: a set of tasks run with `modulus code -p --output-format json`, scoring
  pass rate, time and cost, to compare prompts, tiers and providers on evidence.
- Background processes (a dev server the coder starts, reads the output of, and stops), persistent
  approval rules per workspace, and MCP tools.

### Pasting api and chat nodes

A pasted api or chat node keeps its `path`, so pasting into the same deployment creates a
duplicate path that verify flags. On paste, give it a free path (`/chat` → `/chat_2`). The code is
`insertBlocks()` in `app.js`.

### Browser check of the UI

The editor and chat page were only driven in jsdom (scripts in the session's scratchpad, not
committed). Check them in real browsers (Chrome, Safari, Firefox; light and dark; phone width).
Areas most likely to have layout bugs:

- Port positions on route rows.
- The routes editor at the inspector's width.
- The library sidebar with long names.
- The full-size prompt and code editor (`openFileEditor` in `app.js`).
- The chat page's sidebar overlay on phones.

Consider adding Playwright smoke tests (`tests/ui/`) that start `modulus config` and `modulus run`
on a scaffolded project.

### Loose ends

- **Answer when `max_rounds` stops a loop:** the flow returns the last output of the step that
  wanted to loop again. In researcher → analyst → verifier that's the verifier's critique, not the
  last draft. Consider a flow setting: `on_max_rounds = "last" | "<step>"`.
- **`modulus plan` / `apply` state:** `plan` diffs against `.modulus.state.toml`, which nothing
  writes yet, so everything shows as new.
- **`destroy`:** `modulus destroy` is a stub.
