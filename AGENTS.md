# Working on Modulus

This file is for coding agents (and people) who are about to change Modulus. It covers what the
code does, where each part lives, how to run and test it, the conventions the code follows, and
the knowledge each kind of change needs. The [README](README.md) is the user manual. The
[ROADMAP](ROADMAP.md) has the open work, with design sketches.

## What Modulus is

A declarative framework for LLM applications. A project is a folder of TOML files:

```
modulus.toml              [vars] for @var:NAME references
agents/<name>.toml        one agent, with its own [provider.*], [llm.*], [embedding.*], [memory.*], [tool.*]
flows/<name>.toml         [step.*] blocks that run agents, nodes or other flows, wired with next/routes
deployments/<name>.toml   flows wired to api, web (chat page), terminal, text, console and file nodes
prompts/  functions/  nodes/<type>/   prompt files, Python tools, the project's own node types
.modulus/                 runtime state: vector memories, run checkpoints (git-ignored)
```

File names are the names things are referred to by. Paths inside the files are relative to the
project folder, and the CLI changes into that folder before doing anything (`modulus/cli/main.py`).
Without a `modulus.toml` in the current folder, commands use the home project, `~/.modulus` (or
`$MODULUS_HOME`), which `modulus init` creates from `modulus/templates/home/`.

## How a request runs

1. **Parse.** `core/project.py` (`load_project`) reads every file with `core/parser.py`
   (`TomlParser`) into the dataclasses in `core/models/`. A file that can't be parsed is recorded
   in `project.errors` rather than stopping the load.
2. **Check.** `cli/commands/verify.py` holds every config check. `modulus verify`, `modulus run`,
   the editor's issues badge and the flow builder all use it.
3. **Build.** `core/build.py` turns configs into runtime objects. `registry.py` maps a provider
   `type` to its Provider, LLM and EmbeddingModel classes.
4. **Serve.** `core/live.py` keeps a deployment running and reloads it in place (`modulus apply`, the
   editor's Apply). `core/resources/deployment.py` passes values between deployment nodes.
   `runtime/fastapi_runtime.py` serves api and web nodes, and `runtime/terminal.py` the terminal chat.
5. **Run a flow.** `core/resources/flow.py` schedules steps: joins, conditions, routes, loops capped
   by `max_rounds`, retries, `on_error`, and subflows. `core/runs.py` checkpoints after every step so
   a stopped run can resume.
6. **Run an agent.** `core/resources/agent.py` runs the tool loop: recall memories, call the LLM,
   run tools, save the exchange, emit progress events. LLM adapters only translate the neutral types
   in `core/resources/llm/messages.py` to and from their provider's format.

## Where things live

| Area | Files |
| --- | --- |
| CLI entry and commands | `modulus/cli/main.py`, `modulus/cli/commands/*.py`, `modulus/cli/pick.py` |
| Config dataclasses and parsing | `modulus/core/models/`, `modulus/core/parser.py`, `modulus/core/project.py` |
| Config checks | `modulus/cli/commands/verify.py` |
| Building runtime objects | `modulus/core/build.py`, `modulus/core/resources/registry.py` |
| Providers, LLMs, embeddings | `modulus/core/resources/{provider,llm,embedding}/` |
| Agent loop | `modulus/core/resources/agent.py` |
| Tools from Python functions (JSON Schema from type hints) | `modulus/core/resources/tool.py` |
| Memory (conversation, numpy vector store, memory tools) | `modulus/core/resources/memory/` |
| Flow engine | `modulus/core/resources/flow.py` |
| Node types (manifest loading, templates) and built-ins | `modulus/core/nodes/__init__.py`, `modulus/core/nodes/text.py`, `modulus/core/nodes/builtin/<type>/` |
| Deployment graph, HTTP server, chat page, terminal chat | `modulus/core/resources/deployment.py`, `modulus/core/resources/runtime/` |
| Live reload, pause and resume | `modulus/core/live.py`, `modulus/core/runs.py` |
| Document reading and PDF writing (no libraries for PDF output) | `modulus/core/documents.py`, `modulus/core/pdf.py` |
| Node editor server (file API, comment-preserving TOML patching) | `modulus/editor/server.py`, `modulus/editor/document.py` |
| Node editor UI | `modulus/editor/static/kinds.js` (field schemas per block), `app.js` (canvas, inspector, dialogs), `library.js` (sidebar, file cache, wiring of buttons) |
| Home project template and the flow builder | `modulus/templates/home/` |
| Example project | `examples/memory/` (see `examples/README.md`) |
| Container | `Dockerfile`, `docker/entrypoint.sh`, `docker/flyby-service/` |
| Running an example natively on a Mac | `scripts/run-local.sh` |

## Running and testing

```bash
uv venv && uv pip install -e '.[dev]'     # or: python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest -q             # the whole suite runs in a few seconds, offline
cd examples/memory && modulus verify      # check a project without running it
```

- Tests never call a real model or network service. They use fakes: a scripted LLM and a
  bag-of-words embedder in `tests/test_memory.py`, a fake Gemini client in `tests/test_gemini.py`,
  and a temporary folder for run checkpoints (`tests/conftest.py`). Follow that pattern.
- One test file per area: `test_flow.py`, `test_nodes.py`, `test_subflows.py`, `test_editor.py`,
  `test_memory.py`, `test_live.py`, `test_runs.py`, `test_home.py`, `test_documents.py`,
  `test_pdf.py`, `test_gemini.py`.
- The editor and chat page have no browser tests. After changing their JavaScript, at least run
  `node --check` on the file, and say plainly when a UI change hasn't been seen in a browser.
- The `modulus` command on a developer's machine may be installed into a different Python than
  `.venv`. A new dependency in `pyproject.toml` has to be installed into whichever Python runs it.

## Conventions

- **License header.** Every source file starts with the three-line MPL 2.0 header. Copy it from any
  existing file.
- **Comments say why.** Short, plain sentences above the code they explain, about intent, limits
  and surprising behavior, not a restatement of the line. Module docstrings explain the concept
  (see `flow.py`, `runs.py`, `document.py`). Match the density of the surrounding code.
- **Names and shapes.** Config dataclasses in `core/models/` keep known keys as fields and pass
  everything else through `params`. Runtime classes take `(provider, model, params)` or similar and
  read options from `params`. Look at a sibling class before writing a new one, and mirror it.
- **Errors users can act on.** Config problems are reported by `verify.py` as one sentence naming
  the file, the block and the fix ("LLM 'x' references non-existent provider 'y': add a
  [provider.y] block"). Runtime warnings print as `[modulus] warning: ...`.
- **Few dependencies.** The editor and chat page are plain JavaScript with no build step and no
  libraries (DOM built with the `h()` helper in `app.js`). PDF output is hand-written. Add a Python
  dependency only when it's the provider's own SDK or clearly unavoidable.
- **Editing TOML.** The editor never rewrites a file wholesale. `editor/document.py` patches only the
  blocks that changed, so comments, blank lines and key order survive. Code that writes project
  files should go through it.
- **Docs.** Plain, direct prose in full sentences, written for users. No emojis anywhere: in
  docs, code, comments, commit messages or UI text. A change in behavior updates the README section
  that describes it, `examples/` if they use it, and `ROADMAP.md` if it finishes or changes an item.
- **Commits.** One subject line in the imperative ("Add Gemini and Vertex AI providers"), then a
  short body of what changed and why.

## Recipes

### Add a provider backend

1. `core/resources/provider/<name>_provider.py`: a `Provider` subclass with `__init__(api_key, params)`,
   `connect()` and `get_client()`. Export it from the package `__init__.py`.
2. `core/resources/llm/<name>_llm.py`: an `LLM` subclass. `chat(messages, system, tools, on_delta,
   timeout)` translates `Message`/`ToolCall`/`ToolResult` to the provider's format and returns an
   `LLMResponse` with `stop_reason` normalized to `end_turn`, `tool_use` or `max_tokens`. Stream
   and call `on_delta(kind, text)` when it's given: the agent raises from it to stop a request.
   Opaque per-call state the provider needs back (Gemini's thought signatures) goes in
   `ToolCall.signature`.
3. Optionally `core/resources/embedding/<name>_embedding.py` with `embed` and `embed_batch`.
4. Register it in `core/resources/registry.py` (`requires_api_key=False` if it has another way to
   sign in), add the type to the provider `type` options in `editor/static/kinds.js`, add the SDK
   to `pyproject.toml`, document it under "Providers" in the README, and add a test with a fake client.

### Add a config key or block type

Dataclass in `core/models/`, parsing in `core/parser.py` (unknown sections print a warning, so add
it to the known ones), checks in `cli/commands/verify.py`, use in `core/build.py` or the resource,
a field in `editor/static/kinds.js` so the editor can edit it, and the README section for that file
kind.

### Add a built-in node type

A folder in `core/nodes/builtin/<type>/` with `node.toml` (`[node]` plus `[[field]]` tables) and
`node.py` (`run(input, config, ctx)` and optionally `check(config)`). The editor builds the step's
form from the fields, so no JavaScript is needed. Field kinds are listed in `FIELD_KINDS` in
`core/nodes/__init__.py`. Extra keys on a field reach the editor as-is: `function_path = true`, for
example, adds a link that opens the named Python file. Document it under "Nodes" in the README and
test it in `tests/test_nodes.py`.

### Change the editor

`kinds.js` declares each block's fields (`key`, `kind`, `options`, `show`, `hint`, `placeholder`,
plus flags like `dropdown` and `function_path`). `app.js` renders them in `fieldEditor` (the `case`
per kind), and holds the canvas, inspector and dialogs. The file dialog (`openFileEditor`) edits any
project text file through `/api/file` in `editor/server.py`, which refuses paths outside the project
and the files the editor edits as graphs. Keyboard shortcuts are in the `keydown` handler near the
end of `app.js`.

### Add a CLI command

A function in `cli/commands/<name>.py`, exported from `cli/commands/__init__.py`, and a Typer
command in `cli/main.py` that calls it. Document it in the README.

## Skills a change needs

- **Python 3.9+** with dataclasses, type hints and `typing`. Threads (not asyncio) run flows and
  agents. The FastAPI server is the only async code.
- **TOML** and how `tomlkit` keeps formatting: needed for the parser and anything in `editor/document.py`.
- **LLM APIs**: tool calling, streaming and stop reasons in the OpenAI Responses API, the Anthropic
  Messages API, Ollama's chat API and Google's `google-genai` SDK (Gemini API and Vertex AI). Read
  the provider's current docs rather than relying on memory: these APIs change often. For example,
  the Anthropic API now rejects sampling parameters, and Gemini 3 rejects tool calls sent back
  without their thought signatures.
- **JSON Schema**: tools describe their parameters with schemas generated from Python type hints
  in `core/resources/tool.py`.
- **Graph scheduling**: the flow engine's DAG-plus-loops model (described in `flow.py`'s docstring)
  before touching how steps run.
- **Embeddings and vector search** with numpy, for `core/resources/memory/local.py`.
- **Plain DOM JavaScript and CSS** for the editor and chat page, with no framework.
- **FastAPI and HTTP streaming** (newline-delimited JSON) for the deployment server and chat page.
- **Docker and Ollama** for the container, including NVIDIA Jetson GPUs (see the `Dockerfile` header).

## Things that surprise people

- Agents carry their own providers and LLMs: there's no project-wide provider file. Values like
  `@env:NAME` and `@var:NAME` keep secrets and shared settings out of agent files.
- `modulus run` contacts every Ollama server its agents use before serving, to pull missing models.
  An unreachable server fails that check after a timeout.
- Vector memory stores remember which embedding model built them and refuse to load with another.
- Conversation memory lives in RAM. Vector memory and run checkpoints live under `.modulus/`.
- The chat page's progress, the terminal chat and API traces are all driven by the same progress
  events from `agent.py` and `flow.py`. Change an event's shape in one place and check all three.
