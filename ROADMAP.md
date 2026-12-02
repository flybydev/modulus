# Roadmap

What to build next, in rough priority order, with enough context to pick any item up cold. Each
item says why it matters, a design sketch, the files it touches, and what "done" looks like.
Sketches are proposals, not decisions. Check them against the code before building.

## Where things stand

A project is a directory (see the README):

- `agents/<name>.toml` holds one agent with its own provider, LLM, tools and memory.
- `flows/<name>.toml` holds steps that run agents, wired with `next` and `routes`; loops are capped by `max_rounds`.
- `deployments/<name>.toml` holds api, chat, text, console and file nodes wired to flows.
- `modulus.toml` holds `[vars]` only.

`modulus config` only edits. `modulus run [deployment]` checks, pulls models and serves.

| Area | Files |
| --- | --- |
| Config models and parsing | `modulus/core/models/`, `modulus/core/parser.py`, `modulus/core/project.py` |
| Building runtime objects | `modulus/core/build.py` |
| Agent: tool loop, memory recall and save, progress events | `modulus/core/resources/agent.py` |
| Flow engine: scheduler, joins, routes, loops, progress events | `modulus/core/resources/flow.py` |
| Deployment graph and HTTP server | `modulus/core/resources/deployment.py`, `modulus/core/resources/runtime/fastapi_runtime.py` |
| Chat page | `modulus/core/resources/runtime/static/chat.{html,js,css}` |
| CLI | `modulus/cli/commands/*.py` (`verify.py` holds every config check) |
| Editor server (file API, line-level TOML patching) | `modulus/editor/server.py`, `modulus/editor/document.py` |
| Editor UI | `modulus/editor/static/kinds.js` (schemas per file kind), `app.js` (canvas), `library.js` (sidebar, navigation, file cache) |
| Tests | `tests/test_flow.py`, `tests/test_editor.py`, `tests/test_memory.py` |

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

### Reliability in flows

**Why.** Three things make flows fragile and slow today:

- One failed LLM call (a timeout, a rate limit, Ollama restarting) fails the whole request.
- Parallel branches run one after another.
- A deployment handles one request at a time, because of the global lock in `Deployment.push`.

**Sketch.**

- **Per-step settings:** `timeout`, `retries` (with backoff) and `on_error = "<step>" | "@exit"`.
  A step that still fails after its retries follows `on_error`, and the error text becomes its output.
- **Per-LLM settings:** `timeout` and `retries` in the `[llm.x]` block, for transient API errors.
- **Concurrency:** agents keep per-request state (`last_tool_calls`, `last_memory_events`,
  `last_answered`, `on_event`). Move that into a per-call result object so one agent can serve
  several requests at once, then drop the global lock (or make it per agent, to protect local
  models).
- **Parallel branches:** the scheduler in `Flow.run` picks one ready step at a time. Instead, run
  all ready steps in a thread pool per wave. Conversation and vector memory need locks for writes
  (`LocalMemory` saves to disk).

**Touches:** `agent.py`, `flow.py`, `deployment.py`, `build.py`, `verify.py` (validate the new keys),
`kinds.js` (fields), README.

**Done when:**

- A fan-out of two API-model agents takes the time of one, not two.
- Killing Ollama mid-request ends in `on_error`, not an HTTP 500.

### Run history

**Why.** Traces live only in the chat page's localStorage or in an API response. There's no way to
answer "why did the verifier loop three times at 2am?", no cost visibility, and no way to replay a
run after changing a prompt.

**Sketch.**

- **Saving runs:** after each event (`Deployment.push`), write
  `.modulus/runs/<date>/<id>.json` with the deployment, the node it came in on, the input, the
  session_id, the trace (already rich: steps, routes, tool calls, memory events, timings), the
  output and any error.
- **Token counts:** add input/output tokens per LLM call. The providers return usage; `LLMResponse`
  needs a `usage` field, and the agent sums it per step.
- **Cost:** an optional `price_per_mtok_in/out` on `[llm.x]`.
- **Viewing:** `modulus runs [--deployment] [--failed]` lists runs; `modulus runs show <id>` prints
  one. Optionally a "Runs" page served by `modulus run` at `/_modulus/runs`, reusing the trace view.
- **Replay:** `modulus replay <id> [--flow other]` reruns the stored input against the current files
  and shows a side-by-side diff of the outputs.
- **Retention:** `keep_runs = 1000` under `[deployment]`.

**Touches:** `llm/*.py` (usage), `agent.py`, `flow.py`, `deployment.py`, new
`modulus/cli/commands/runs.py`, `fastapi_runtime.py`.

---

## Soon after

### More node types: pull and push data outside Modulus

**Why.** Today every flow step is an agent, and a deployment's only outside connections are
incoming HTTP requests and chat. Real flows need to fetch data (an API, a web page, a database, a
sensor) and send results somewhere (a webhook, Slack, a file, another service) as steps of their
own. Pulling data in as an agent *tool* costs an LLM call and depends on the model choosing to
call it.

**Sketch: non-agent steps in flows.** A step gets a `type`: `agent` (the default) or one of the
types below. Every step has the same interface: text in, text out. So they wire, join, route
and loop like agents, and show in traces and live activity.

| Step type | What it does | Config sketch |
| --- | --- | --- |
| `http` | Calls a URL. Its output is the response body (optionally a JSON path into it). | `method`, `url` (with `{input}` and `{vars.X}` templating), `headers`, `body`, `json_path`, `timeout` |
| `function` | Runs a Python function directly, with the input text as its argument. | `function = "functions/fetch.weather"` (same loader as tools) |
| `template` | Reshapes text with no model call: combines inputs, wraps them in instructions, extracts a field. | `template = "Summarize for a pilot:\n{from.researcher}"`, or `json_path` |
| `webhook` | Pushes its input to an outside URL, then passes the input on unchanged (or the response). | `url`, `method`, `headers`, `pass = "input"\|"response"` |
| `read` / `write` | Reads a file into the flow, or writes the flow's text to one. | `path`, `append` |

Routes on non-agent steps can only use `contains` / `regex`, since there's no agent to choose.

**Sketch: deployment nodes.**

| Node | Kind | What it does |
| --- | --- | --- |
| `schedule` | source | Fires on an interval or cron (`every = "15m"` or `cron = "0 * * * *"`), with fixed `text` or the output of a `fetch`. |
| `fetch` | source | Polls a URL; emits when the content changes, or every time. |
| `webhook` | sink | POSTs what arrives to a URL (Slack, Discord, an internal service), templated. |
| `mqtt` / `grpc` | source and sink | For the drone: subscribe to telemetry or events, publish commands. Probably optional extras, not core dependencies. |

**Design points:**

- **Secrets in headers:** use `@env:` / `@var:` (`resolve_value` in `build.py`).
- **Templating:** use one small, safe templating syntax everywhere (`{input}`, `{from.<step>}`,
  `{vars.X}`, `{session_id}`). Not Jinja, not eval.
- **Timeouts and retries:** shared with the reliability item.
- **Editor:** each type is a section/fields entry in `kinds.js`. A flow step's `type` field
  switches which fields show, as `memory.type` does. Steps that aren't agents get a different
  color and no "Open agent".

**Touches:** `models/flow.py` (step type and params), `parser.py`, `flow.py` (a `StepRunner`
interface; agents become one implementation), new `modulus/core/resources/steps/`,
`deployment.py` (scheduler thread, new nodes), `verify.py`, `kinds.js`, README.

**Done when:** a flow can run `http (fetch weather) → analyst → webhook (post to Slack)`, and a
deployment can run it every 15 minutes with no chat or API involved.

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
  - Routes can match fields: `{ label = "approved", to = "@exit", where = { verdict = "approved" } }`.
  - The flow output can be one field (`output = "notes"`).
- **Labels:** inputs are currently labeled `## From <step>`. Optionally include the agent's name when
  it differs from the step's name (`## From second_opinion (analyst)`), a one-line change in
  `Flow._compose`.

**Touches:** `flow.py` (`_compose`, `pick_route`), `models/flow.py`, `parser.py`, `verify.py`,
`kinds.js` (routes editor: a `where` field).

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

### Token streaming in chat (Ollama done)

**Done for Ollama:** `OllamaLLM.chat(on_delta=...)` streams thinking and text when a chat is watching. The chat page shows the thinking live, folds it into "Thought for Xs" when the step is done, and streams the reply. **Still open:** the OpenAI and Anthropic adapters accept `on_delta` but don't stream yet, and don't request thinking either (Anthropic's extended thinking, OpenAI reasoning summaries).

**Why.** Agent activity shows who's working, but the final answer still arrives all at once.

**Sketch.**

- **Providers:** add `LLM.stream()` (OpenAI, Anthropic and Ollama all support streaming).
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

A step `type = "approval"` that pauses the flow until a person approves, rejects or edits the text,
in the chat page or through `POST /_modulus/approvals/<id>`. Routes: `approved` / `rejected`.
Useful on the F-11 before moving the gimbal or recording. Needs flows to suspend and resume, so
it's easier once runs are stored (see [Run history](#run-history)).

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
- The full-size prompt editor.
- The chat page's sidebar overlay on phones.

Consider adding Playwright smoke tests (`tests/ui/`) that start `modulus config` and `modulus run`
on a scaffolded project.

### Loose ends

- **Answer when `max_rounds` stops a loop:** the flow returns the last output of the step that
  wanted to loop again. In researcher → analyst → verifier that's the verifier's critique, not the
  last draft. Consider a flow setting: `on_max_rounds = "last" | "<step>"`.
- **`modulus plan` / `apply` state:** `plan` diffs against `.modulus.state.toml`, which nothing
  writes yet, so everything shows as new.
- **Unused prompts:** `examples/ieee/prompts/camera.prompt` and `gimbal.prompt` aren't used by any
  agent.
- **`destroy`:** `modulus destroy` is a stub.
