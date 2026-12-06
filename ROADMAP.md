# Roadmap

What to build next, in rough priority order, with enough context to pick any item up cold. Each
item says why it matters, a design sketch, the files it touches, and what "done" looks like.
Sketches are proposals, not decisions: check them against the code before building.
[AGENTS.md](AGENTS.md) covers how the code is organized, how to test it and the conventions to follow,
and [`docs/`](docs) describes every feature as users see it.

## Where things stand

A project is a folder of TOML files (see [docs/projects.md](docs/projects.md)): agents with their own
providers, models, tools and memories; flows of agent, node and flow steps with conditions, routes,
loops, retries and error routes; deployments that serve flows over HTTP, a chat page and a terminal
chat. Around them:

- **Models:** Anthropic, OpenAI, Gemini, Vertex AI and Ollama, with streaming (all but OpenAI),
  thinking, prompt caching (Anthropic), fallbacks between models, images in tool results, and prices
  with budgets at every level.
- **Tools:** Python functions (schemas from type hints), MCP servers (stdio and streamable HTTP, a
  hand-written client), other agents (in parallel when read-only), vector memory tools, skills
  (`SKILL.md` folders loaded on demand), and asking the person running the request.
- **Running:** parallel steps, concurrent conversations, checkpoints and resume, run history and
  replay, live reload (Apply), one-request mode for any deployment (`-p`, `--continue`), project-
  declared first-run setup (`[setup]`), evals.
- **Editing:** a node-graph editor that patches TOML without losing comments, with a Test pane that
  runs an agent or flow in the running deployment.
- **Applications:** the coder (`modulus code`) and the flow builder, in the home template, built only
  from the features above. A test checks that nothing outside `modulus/templates/` names the coder.

Measured in December 2026 on this repository's eval (`evals/coder.toml`, Gemini 4 on Vertex AI): the
coder passed 12 of 12 runs of the four tasks for $0.55 in all, about 1 minute per small fix and 2 to
3 minutes for a new option with a test. Claude Code passed the same four tasks in 4m 15s for $1.37.

---

## Next up

### Deployment nodes that pull and push data

**Why.** Deployments only start work from a request, a chat message or a text node read once. Many
useful applications run on their own: every 15 minutes, when a page changes, when a message arrives.

| Node | Kind | What it does |
| --- | --- | --- |
| `schedule` | source | Fires on an interval or cron (`every = "15m"` or `cron = "0 * * * *"`), with fixed `text`. |
| `fetch` | source | Polls a URL; emits when the content changes, or every time. |
| `webhook` | sink | POSTs what arrives to a URL (Slack, Discord, an internal service), templated. |
| `mqtt` / `grpc` | source and sink | Subscribe to telemetry or events, publish commands. Optional extras, not core dependencies. |

Deployment nodes could use the node manifest format with `[node] kind = "source" | "sink"` and a
`start(config, emit)` / `receive(text, config)` entry point, so the repository below can carry both.

**Touches:** `deployment.py` (a scheduler thread, new nodes), `models/deployment.py`, `verify.py`,
`kinds.js`, `docs/deployments.md`.

**Done when:** a deployment can run `fetch weather → analyst → post to Slack` every 15 minutes with
no chat or API involved.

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

**Why.** Tools can ask the person running a request (`ask_user`) in the terminal chat only. In the
chat page and the API, they get "no one to ask".

- **Chat page:** a `question` progress event the page shows with its choices; the request waits for
  `POST /_modulus/deployments/<name>/answer/<run id>`.
- **Approval step:** `type = "approval"` pauses the flow until a person approves, rejects or edits
  the text; routes `approved` / `rejected`. With run checkpoints, a request can wait for hours.

**Touches:** `human.py`, `fastapi_runtime.py`, `chat.js`, a built-in node.

### A repository of nodes and flows

**Why.** People will write the same nodes (Slack, Notion, a database query) and flows (research loops,
triage). Sharing them should be a download, not a copy-paste. A node type is already a self-contained
folder with a versioned manifest listing its pip `requires`, and flows and agents are single files
that refer to each other by name.

- **Commands:** `modulus add node <name>[@version]` downloads a folder into `nodes/<name>/` and offers
  to install its `requires`; `modulus add flow <name>` downloads a flow with the agents, prompts and
  node types it uses, refusing to overwrite files that differ; `modulus search <text>`.
- **Index:** a static JSON index (a Git repository or a bucket) of `{name, kind, version, description,
  url, sha256}`; packages are tarballs. `modulus.lock` records what was added, from where, with hashes.
- **Trust:** nodes are code. Show the source and `requires` before installing.
- **Editor:** a "Browse" tab in the library, with Add buttons.

**Touches:** new `cli/commands/add.py`, `core/nodes/__init__.py` (engine version checks), `library.js`.

---

## The coder

The coder is an ordinary application in the home template; new needs become general features first.

- **Run it on Claude.** Every live measurement so far used Gemini 4 on Vertex AI. Run the eval with
  the Anthropic tiers and compare cost per finished task. The Anthropic and OpenAI adapters' image
  passing has only been tested against stand-ins.
- **Prompt caching on Gemini.** On Vertex AI's global endpoint, gemini-4-neon reported implicit cache
  hits in a coder run, but gemini-4-hydrogen and gemini-4-carbon (the default lead and reviewer) reported
  none in testing (4K to 15K token prefixes, sent again seconds apart). Explicit context caching
  (`client.caches.create` for a stable system prompt and tools, refreshed on change) could cut the
  input cost of long tool loops substantially.
- **Server-side context editing for Claude** instead of client-side compaction: keeps thinking blocks
  valid without rebuilding turns, and the prompt cache warm.
- **The review step.** The reviewer on the strong tier is the slowest part of a large change (30 to
  100 seconds a turn on Carbon). Measure a reviewer on the mid tier at higher effort against the eval.
- **Untested paths:** the Linux sandbox (`bwrap`) and third-party MCP servers from npm have only been
  exercised by unit tests and a stand-in server.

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
so OpenAI requests can't be stopped mid-reply.

### Concurrency

Per-LLM `retries` for transient API errors inside one step (so a step's retries don't redo its tool
calls; fallbacks cover part of this), and a per-model lock for local models that can only serve one
request at a time.

### Security

API and chat nodes have no authentication, and `modulus config --host 0.0.0.0` lets anyone on the
network edit files.

- `[deployment] api_key = "@env:MODULUS_API_KEY"`: requests need `Authorization: Bearer`; the chat
  page asks for the key once.
- `--password` (or `MODULUS_EDITOR_PASSWORD`) for the editor, as basic auth or a token cookie.

### Live reload

Re-running text nodes on reload as an option, changing the port without a restart, and an automatic
reload on save (`modulus run --watch`).

### Docker

`docker/entrypoint.sh` always runs `modulus run`. Add `DEPLOYMENT=<name>` and pass it on
(`modulus run --no-open "${DEPLOYMENT:-}"`), and update the Dockerfile comments.

### Pasting api and chat nodes

A pasted api or web node keeps its `path`, so pasting into the same deployment creates a duplicate
path that verify flags. On paste, give it a free path (`/chat` → `/chat_2`): `insertBlocks()` in
`app.js`.

### Browser check of the UI

The editor and chat page have only been driven in jsdom (including the Test pane and the MCP and
fallback fields). Check them in real browsers (Chrome, Safari, Firefox; light and dark; phone width),
especially port positions on route rows, the routes editor at the inspector's width, long names in
the sidebar, the full-size prompt and code editor, the Test pane, and the chat page's sidebar on
phones. Consider Playwright smoke tests (`tests/ui/`) that start `modulus config` and `modulus run` on
a scaffolded project.

### Loose ends

- **`modulus plan` / `apply` state:** `plan` diffs against `.modulus.state.toml`, which nothing
  writes yet, so everything shows as new.
- **`destroy`:** `modulus destroy` is a stub.
