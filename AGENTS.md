# Working on Modulus

This file is for coding agents (and people) who are about to change Modulus. The
`modulus-contributor` skill (`.claude/skills/`, read by `modulus` and Claude Code alike) is the
working checklist for a change; this file is the full reference. It covers what the
code does, where each part lives, how to run and test it, the conventions the code follows, and
the knowledge each kind of change needs. The [README](README.md) introduces Modulus and `modulus`, and
[`docs/`](docs) is the user manual, one page per topic. The
[ROADMAP](ROADMAP.md) has the open work, with design sketches.

## What Modulus is

A declarative framework for LLM applications. A project is a folder of TOML files:

```
modulus.toml              [vars] for @var:NAME references
agents/<name>.toml        one agent, with its own [provider.*], [llm.*], [embedding.*], [memory.*], [tool.*]
flows/<name>.toml         [node.*] blocks that run agents, node types or other flows, wired with next/routes;
                          trigger nodes (terminal.chat, web.chat, api.request, a pack's) bring work in,
                          reply nodes send answers out
prompts/  functions/  nodes/<type>/   prompt files, Python tools, the project's own node types
packs/<pack>/             installed packs (agents, flows, node types); terminal, web, api are bundled
.modulus/                 runtime state: vector memories, run checkpoints (git-ignored)
```

File names are the names things are referred to by. Paths inside the files are relative to the
project folder, and the CLI changes into that folder before doing anything (`modulus/cli/main.py`),
after saving the folder it started in as `MODULUS_CWD`. Without a `modulus.toml` in the current
folder, commands use the home project, `~/.modulus` (or `$MODULUS_HOME`), which the first command that needs it
creates from `modulus/templates/home/`: the code agent (`modulus run code`, a coding agent for the
repository it's started in) and Modulus Flow (`modulus run flow`): terminal-chat flows (`flows/code.toml`, `flows/flow.toml`)
around the reusable work (`flows/coding.toml`, `flows/building.toml`). Both are ordinary Modulus
applications built from the features below, and the best worked example of them.

## How a request runs

1. **Parse.** `core/project.py` (`load_project`) reads every file with `core/parser.py`
   (`TomlParser`) into the dataclasses in `core/models/`. A file that can't be parsed is recorded
   in `project.errors` rather than stopping the load. `@var:` and `@env:` in a provider's `type`
   and an LLM's or embedding's `model` are resolved here, so everything after sees real values.
2. **Check.** `core/verify/` holds every config check (with a thin CLI wrapper in
   `cli/commands/verify.py`). `modulus verify`, `modulus run`, the editor's issues badge and Modulus
   Flow all use it.
3. **Build.** `core/build.py` turns configs into runtime objects. `registry.py` maps a provider
   `type` to its Provider, LLM and EmbeddingModel classes.
4. **Serve.** A flow with triggers is served: `Project.flow_service` (`core/project.py`) turns its
   triggers into an internal service config (one copy of the flow per trigger, without the
   triggers), `core/live.py` keeps it running and reloads it in place (`modulus apply`, the editor's
   Apply), and `core/resources/deployment.py` (the internal runtime, kept from before 0.23) starts
   runs, records them, resumes them, and calls the trigger's conversation hooks.
   `runtime/fastapi_runtime.py` serves HTTP triggers on their ports, and `runtime/terminal/` the
   terminal chat. Reply nodes run inside the flow like any node (`core/reply.py`).
5. **Run a flow.** `core/resources/flow/` schedules nodes: joins, conditions, routes, loops capped
   by `max_rounds`, retries, `on_error`, and subflows. `core/runs.py` checkpoints after every node so
   a stopped run can resume.
6. **Run an agent.** `core/resources/agent/` runs the tool loop: recall memories, call the LLM,
   run tools, save the exchange, emit progress events. It charges each call's cost to a `Budget`
   chain (agent inside the flow, sub-agent inside its caller) and stops at `max_cost`, shortens long
   requests at `compact_at`, and runs agent tools (`AgentTool`: another agent as a tool, its events
   nested under the caller's). LLM adapters only translate the neutral types in
   `core/resources/llm/messages.py` to and from their provider's format.

Import boundaries between layers are enforced by `tests/test_conventions.py::test_import_boundaries`:
`core/models/` does not import `core/resources/`, `core/build.py`, `cli/`, or `editor/`; `core/`
does not import `cli/` or `editor/`; nothing outside `templates/` imports from `modulus.templates`;
and LLM adapters in `core/resources/llm/` import only `messages`, `prices`, `llm`, their own
provider, the standard library, and their SDK (plus reviewed exceptions in
`IMPORT_BOUNDARY_ALLOWLIST`).

## Where things live

| Area | Files |
| --- | --- |
| CLI entry and commands | `modulus/cli/main.py`, `modulus/cli/commands/*.py`, `modulus/cli/pick.py` |
| `modulus run` for one request (`-p`), `--continue`, `--resume`, a project's first-run setup (`[setup]`: providers, keys, models); `modulus` (default alias for `modulus run code`) | `modulus/cli/commands/run.py`, `modulus/core/sessions.py`, `modulus/cli/setup.py`, `modulus/core/setup_detect.py`, `modulus/cli/commands/code.py` |
| Config dataclasses and parsing | `modulus/core/models/`, `modulus/core/parser.py`, `modulus/core/project.py` |
| Config checks | `modulus/core/verify/` (`resources.py`, `agents.py`, `flows.py`), thin CLI wrapper `modulus/cli/commands/verify.py` |
| Building runtime objects | `modulus/core/build.py`, `modulus/core/resources/registry.py` |
| Shared worktree and process helpers | `modulus/core/worktree.py`, `modulus/core/process.py` |
| Providers, LLMs, embeddings | `modulus/core/resources/{provider,llm,embedding}/` |
| Agent loop, agent tools, budgets, compaction | `modulus/core/resources/agent/` (`budget.py`, `loop.py`, `subagent.py`) |
| Prices and cost | `modulus/core/resources/llm/prices.py` (built-in prices; `[prices]` in modulus.toml) |
| Asking the person running a request | `modulus/core/resources/human.py` (`ask_user`; the terminal chat answers) |
| Lifecycle hooks (`[[hook]]` shell commands around requests and tool calls, workspace approval) | `modulus/core/hooks.py` (`HookSet`), `Agent._run_hooks` in `modulus/core/resources/agent/loop.py` |
| Images (`/image`, clipboard paste, attachments to a message) | `modulus/core/resources/attachments.py` |
| Attaching to a running session (`modulus attach`, interactive or `--read-only`; `modulus events`, `modulus answer` and `modulus send` for programs) | `modulus/core/session_bus.py`, `modulus/core/resources/runtime/terminal/attach_app.py`, `modulus/cli/commands/attach.py` |
| Messaging Claude Code sessions over their undocumented local peer sockets (experimental; `list_claude_sessions`, `send_to_claude`, `listen_for_claude`) | `modulus/core/claude_peer.py`, `modulus/templates/home/functions/code_tools/claude.py` |
| The guide for agents that use Modulus (`modulus guide`, and the Claude Code skill `--install-claude` writes) | `modulus/cli/guide.md`, `modulus/cli/commands/guide.py` |
| Automatic wake-ups and agent-started tasks | `modulus/core/resources/inbox.py` (`TaskInbox`, `with_inbox`, `with_spawner`; interactive terminal chat) |
| Tools from Python functions (JSON Schema from type hints) | `modulus/core/resources/tool.py` |
| Tools from MCP servers (a small JSON-RPC client, stdio and streamable HTTP) | `modulus/core/resources/mcp.py` |
| Skills (SKILL.md folders, auditing, registry, `load_skill` tool) | `modulus/core/skills/` (`loader.py`, `audit.py`, `registry.py`) |
| Memory (conversation, numpy vector store, persistent notes, memory tools) | `modulus/core/resources/memory/` (`notes.py`) |
| Flow engine | `modulus/core/resources/flow/` (`graph.py`, `routing.py`, `engine.py`) |
| Node types (manifest loading, templates) and built-ins | `modulus/core/nodes/__init__.py`, `modulus/core/nodes/text.py`, `modulus/core/nodes/builtin/<type>/` |
| Packs (manifests, SemVer ranges, hashing, local registry, lockfile, `modulus install` / `remove`) | `modulus/core/packs.py`, `modulus/cli/commands/packs.py` |
| First-party packs (registry index and installable packs, e.g. `discord`, `code`) | `nodes/` (`nodes/index.toml`, `nodes/discord/`, `nodes/code/`) |
| Bundled packs (no install: `terminal`, `web`, `api` triggers and replies) | `modulus/packs/` |
| `modulus migrate` (0.22 projects to 0.23; see `MIGRATION.md`) | `modulus/cli/commands/migrate.py` |
| Serving a flow's triggers (internal runtime), HTTP server, chat page, terminal chat | `modulus/core/resources/deployment.py`, `modulus/core/resources/runtime/`, `modulus/core/resources/runtime/terminal/` (`chat.py`, `task.py`, `task_runner.py`, `textual_app.py`) |
| Fullscreen TUI dashboard (`/dashboard`: machine telemetry, models/costs, tasks) | `modulus/core/resources/runtime/dashboard/` (`telemetry.py`, `inspector.py`, `view.py`, `loop.py`) |
| Terminal status and restart (OSC 7501, OSC 7577) for terminals like Rex | `modulus/core/resources/runtime/terminal_protocols.py` |
| Crash log recording, secret scrubbing, and crash handlers | `modulus/core/crash.py` |
| Durable state behind one interface with compare-and-swap (`[state]` in modulus.toml: local, memory) and leases | `modulus/core/state.py`, `modulus/core/leases.py` |
| Monthly project budget ledger (`[budget]` in modulus.toml, `modulus budget`) | `modulus/core/budget.py`, `modulus/cli/commands/budget.py` |
| Live reload, pause and resume, run history (`modulus runs`, `replay`) | `modulus/core/live.py`, `modulus/core/runs.py`, `modulus/cli/commands/runs.py` |
| Reply address propagation for trigger/reply runs, and how reply nodes answer (`-p` holds them back) | `modulus/core/reply.py` |
| Document reading and PDF writing (no libraries for PDF output) | `modulus/core/documents.py`, `modulus/core/pdf/` (`writer.py`, `layout.py`, `charts.py`) |
| Node editor server (file API, comment-preserving TOML patching, Test pane proxy) | `modulus/editor/server.py`, `modulus/editor/document.py`, `modulus/core/testing.py` |
| Node editor UI | `modulus/editor/static/kinds.js` (field schemas per block), `state.js` (state, `h()` helper, schema helpers), `graph.js` (graph model, history, copy and paste), `api.js` (load and save), `canvas.js` (layout, viewport, rendering), `inspector.js` (inspector, prompt and file editors), `interaction.js` (menus, pointer, keyboard, boot), `library.js` (sidebar, file cache, wiring of buttons) |
| Home project template: the code agent and Modulus Flow | `modulus/templates/home/` (`functions/code.py`, `functions/code_tools/` (`repomap.py`: the `repo_map` tool and the prompt's map; `rewind.py`: `/undo` and `/rewind`; `git_flow.py`: flow branches and `merge_to_origin`), `functions/flow.py`, `agents/code*.toml`, `agents/flow*.toml`, `flows/code.toml`, `flows/coding.toml`, `flows/flow.toml`, `flows/building.toml`, `prompts/`) |
| Evals (`modulus eval`) and the code agent's benchmark tasks | `modulus/core/evals.py`, `modulus/cli/commands/eval.py`, `evals/code.toml` |
| What agents did in saved sessions, and the workarounds to tune away (`modulus insights`) | `modulus/core/insights.py`, `modulus/cli/commands/insights.py` |
| Example project | `examples/memory/` (see `examples/README.md`) |
| Container | `Dockerfile`, `docker/entrypoint.sh`, `docker/flyby-service/` |
| Running an example natively on a Mac | `scripts/run-local.sh` |

## Running and testing

```bash
uv venv && uv pip install -e '.[dev]'     # or: python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
scripts/check.sh                          # lint and full test suite (~87s, offline): run this before reporting
.venv/bin/python -m pytest -q -m "not slow"  # skip slow subprocess/UI tests while iterating
cd examples/memory && modulus verify      # check a project without running it
```

Before tagging a release, also run the full suite in a CI-like environment: without Rex on `PATH` or in the environment, and without your credentials (an empty home folder, outside `/tmp`, which the sandbox lets commands write to), to catch machine-dependent tests such as one that passes only because you're signed in with `ant auth login`:

```bash
ci_home=$(mktemp -d "$HOME/.cache/modulus-ci.XXXX")
env -u REX_BLOCK -u REX_SERVER -u ANTHROPIC_API_KEY CI=1 HOME="$ci_home" \
    PATH="<PATH without the folder containing rex>" .venv/bin/python -m pytest -q -p no:cacheprovider
rm -rf "$ci_home"
```

- Tests never call a real model or network service (enforced by `tests/conftest.py::no_network`). They use fakes: a scripted LLM and a
  bag-of-words embedder in `tests/fakes.py`, fault-injecting fakes and bounded-execution helpers in
  `tests/faults.py`, fake Gemini and Anthropic clients (and a local
  stand-in for the Anthropic API) in `tests/test_gemini.py` and `tests/test_anthropic.py`, a
  temporary git repository for the code agent in `tests/test_code.py`, and a temporary folder for run
  checkpoints (`tests/conftest.py`). Follow that pattern. Live model runs cost money: do them only
  when asked, against a copy of a repository, not the working tree.
- One test file per area: `test_flow.py`, `test_flow_properties.py`, `test_faults.py`, `test_resume_properties.py`, `test_replays.py` (with `tests/replay.py` and `tests/replays/`), `test_llm_golden.py` (with `tests/golden/`), `test_nodes.py`, `test_flow_connectors.py`, `test_flow_services.py`, `test_waiting.py`, `test_locks.py`, `test_budget.py`, `test_subflows.py`, `test_editor.py`,
  `test_memory.py`, `test_live.py`, `test_runs.py`, `test_home.py` (home project and Flow),
  `test_code.py`, `test_agent_tools.py`, `test_cost.py`, `test_context.py`, `test_human.py`, `test_wakeups.py`,
  `test_vars.py`, `test_setup.py`, `test_speed.py`, `test_terminal_protocols.py`,
  `test_terminal_input.py`, `test_terminal_commands.py`, `test_terminal_parallel.py`,
  `test_terminal_tasks.py`, `test_terminal_btw.py`, `test_dashboard.py` (with shared helpers in `tests/tui_helpers.py`),
  `test_textual_ui.py`, `test_ui_contract.py` (with `tests/golden/ui/`), `test_watchdog.py`, `test_critical_fixes.py`,
  `test_crash.py`, `test_documents.py`, `test_pdf.py`, `test_evals.py`, `test_mcp.py`,
  `test_skills.py`, `test_gemini.py`, `test_anthropic.py`, `test_anthropic_vertex.py`, `test_repo_map.py`, `test_hooks.py`, `test_rewind.py`,
  `test_step_checkpoints.py`, `test_state.py`, `test_images.py`, `test_attach_app.py`, `test_session_events.py`, `test_claude_peer.py`, `test_guide.py`, `test_insights.py`, `test_merge_origin.py`, `test_merge_gate.py`, `test_packs.py`, `test_pack_flows.py`, `test_pack_discord.py`, `test_pack_code.py`, `test_pack_setup.py`, `test_conventions.py`.
- UI and command-surface contract goldens live in `tests/golden/ui/` (tested by `tests/test_ui_contract.py`). Run `MODULUS_UPDATE_GOLDENS=1 .venv/bin/python -m pytest tests/test_ui_contract.py` to rewrite them after an intentional UI, command, keybinding, route, or tool-schema change. Any golden diff must be deliberate and explained in the commit message.
- The editor and chat page have no browser tests. After changing their JavaScript, at least run
  `node --check` on the file, and say plainly when a UI change hasn't been seen in a browser.
- The `modulus` command on a developer's machine may be installed into a different Python than
  `.venv`. A new dependency in `pyproject.toml` has to be installed into whichever Python runs it.

## How Modulus checks itself

- **Static:** `ruff`, `pyright`, and `tests/test_conventions.py` (import boundaries, license headers, no secrets logged, TOML writes through `editor/document.py`, no emojis, and the replay-leak guard; `tests/test_conventions.py` should also cover top-level `nodes/` once first-party pack code lands there).
- **Tests:** example tests, Hypothesis property tests (`tests/test_flow_properties.py`), fault injection (`tests/faults.py`, `tests/test_faults.py`), crash consistency (`tests/test_resume_properties.py`), recorded replays (`tests/replays/`, `tests/test_replays.py`), and golden files (`tests/golden/`, `tests/test_llm_golden.py`).
- **Runtime:** the stall watchdog (`tests/test_watchdog.py`) and runtime invariants (`modulus/core/invariants.py`, `MODULUS_STRICT=1` in tests, `tests/test_invariants.py`).
- **Evals:** `evals/code.toml` (`modulus eval evals/code.toml --runs 3`).

Reach for checks in this order: a type or lint rule first, then a test, then an invariant, and a prompt rule last.

## Conventions

- **License header.** Every source file starts with the three-line MPL 2.0 header (`tests/test_conventions.py::test_license_header`).
- **Comments say why.** Short, plain sentences above the code they explain, about intent, limits
  and surprising behavior, not a restatement of the line. Module docstrings explain the concept
  (see `flow.py`, `runs.py`, `document.py`). Match the density of the surrounding code.
- **Names and shapes.** Config dataclasses in `core/models/` keep known keys as fields and pass
  everything else through `params`. Runtime classes take `(provider, model, params)` or similar and
  read options from `params`. Look at a sibling class before writing a new one, and mirror it.
- **Secrets.** Enforced by `tests/test_conventions.py::test_no_secrets_logged` (record where a key is with `@env:` or `@file:`, and scrub error messages).
- **Errors users can act on.** Config problems are reported by `verify.py` as one sentence naming
  the file, the block and the fix ("LLM 'x' references non-existent provider 'y': add a
  [provider.y] block"). Runtime warnings print as `[modulus] warning: ...`.
- **Few dependencies.** The editor and chat page are plain JavaScript with no build step and no
  libraries (DOM built with the `h()` helper in `state.js`). PDF output is hand-written. Add a Python
  dependency only when it's the provider's own SDK or clearly unavoidable.
- **Editing TOML.** Enforced by `tests/test_conventions.py::test_toml_writes_go_through_document`.
- **Docs.** Plain, direct prose in full sentences, written for users; no emojis anywhere (`tests/test_conventions.py::test_no_emojis`). A change in behavior updates the page in `docs/`
  (or the README's `modulus` / Modulus code section) that describes it, `examples/` if they use it, and `ROADMAP.md` if it finishes or changes an item.
- **Commits.** One subject line in the imperative ("Add Gemini and Vertex AI providers"), then a
  short body of what changed and why.
- **Versioning.** `pyproject.toml` (`[project].version`) is the single source of truth, and pushing
  a `v*` tag triggers `.github/workflows/publish.yml` to publish `flyby-modulus` to PyPI (which
  asserts the tag matches `pyproject.toml`). Agents bump the version and create a local `vX.Y.Z`
  tag automatically on qualifying changes using SemVer (`MAJOR.MINOR.PATCH`, currently `0.x.y`):
  - **Patch (`0.x.Z`)**: bug fixes, small UX or ergonomic improvements, prompt/template tweaks.
  - **Minor (`0.X.0`)**: new user-facing features, new CLI commands or flags, new providers or node
    types, or breaking changes while in `0.x`.
  - **Major (`1.0.0+`)**: never bumped automatically; only when explicitly requested.
  - **No bump**: pure docs, tests, internal refactors, or `AGENTS.md`/`ISSUES.md`/`ROADMAP.md`
    updates.
  - **How to apply**: check `pyproject.toml` and `git tag -l 'v*' --sort=-v:refname` first to avoid
    collisions, update `version` in `pyproject.toml` (in the feature/fix commit or a `Bump version to
    X.Y.Z` commit), and tag the commit on `main` as `vX.Y.Z` (after `merge_to_origin` when working in
    a flow worktree: `git -C <origin> tag vX.Y.Z main`). Never push tags automatically unless asked,
    so the user controls when PyPI publishes.
- **Track issues in `ISSUES.md`.** Always record issues you encounter while working on Modulus in
  `ISSUES.md`, and keep it up to date as issues are discovered or resolved. Group entries into three
  sections: **Critical issues**, **Warnings**, and **Missing features** (features you think are
  missing).

## Recipes

Each recipe is a section of `.claude/skills/modulus-contributor/recipes.md` (load the `modulus-contributor` skill, then read it):

- **Add a provider backend**: provider, LLM and embedding classes, registry, editor options, prices, docs, test.
- **Change the code agent or Flow**: template files, tools, routing, prompts, evals, and what the code agent relies on. After editing the code agent in `modulus/templates/home/`, run `python scripts/sync_code_pack.py` to update `nodes/code` (`scripts/check.sh` runs `--check`).
- **Add a config key or block type**: model, parser, verify, build, editor field, docs.
- **Add a built-in node type**: `core/nodes/builtin/<type>/` with `node.toml` and `node.py` (a trigger or reply goes in a bundled pack instead, `modulus/packs/<pack>/nodes/<type>/`).
- **Change the editor**: `kinds.js` fields, `inspector.js`, `interaction.js` shortcuts.
- **Add a CLI command**: `cli/commands/<name>.py`, `cli/main.py`, `docs/cli.md`.

## Skills a change needs

- **Python 3.11+** with dataclasses, type hints and `typing`. Threads (not asyncio) run flows and
  agents. The FastAPI server is the only async code.
- **TOML** and how `tomlkit` keeps formatting: needed for the parser and anything in `editor/document.py`.
- **LLM APIs**: tool calling, streaming, prompt caching and stop reasons in the OpenAI Responses
  API, the Anthropic Messages API, Ollama's chat API and Google's `google-genai` SDK (Gemini API and
  Vertex AI). Read the provider's current docs rather than relying on memory: these APIs change
  often, and new models arrive every few weeks. For example, the Anthropic API rejects sampling
  parameters, current Claude models reject edited history under their thinking blocks (so
  compaction drops `Message.raw` and rebuilds turns), and Gemini 3 and later reject tool calls sent
  back without their thought signatures.
- **Cost and model choice**: the price of a request is mostly its prompt tokens times its turns, so
  caching, compaction and handing work to cheaper agents matter more than shaving output.
- **JSON Schema**: tools describe their parameters with schemas generated from Python type hints
  in `core/resources/tool.py`.
- **Graph scheduling**: the flow engine's DAG-plus-loops model (described in `flow.py`'s docstring)
  before touching how nodes run.
- **Embeddings and vector search** with numpy, for `core/resources/memory/local.py`.
- **Plain DOM JavaScript and CSS** for the editor and chat page, with no framework.
- **FastAPI and HTTP streaming** (newline-delimited JSON) for the HTTP triggers' server and chat page.
- **Docker and Ollama** for the container, including NVIDIA Jetson GPUs (see the `Dockerfile` header).

## Things that surprise people

- Agents carry their own providers and LLMs: there's no project-wide provider file. Values like
  `@env:NAME` and `@var:NAME` keep secrets and shared settings out of agent files.
- `modulus run` contacts every Ollama server its agents use before serving, to pull missing models.
  An unreachable server fails that check after a timeout.
- Function files are loaded once per file (again only when the file changes), so tools from the same
  file share module state. The coder's edit check relies on that.
- Agents are built once per running flow, but every flow node and agent tool runs a copy
  (`Agent.fork()`) with its own per-request state (`last_*`, `budget`, events), so nodes run in
  parallel and requests in different conversations run at the same time (`SessionLocks` in
  `deployment.py`). An agent tool refuses to hand a task to an agent up its own chain (`chain`),
  which is what stops loops. Function tools that keep module state (the coder's) are shared by
  every copy.
- Conversation memory is per agent unless `shared = "<name>"`: the coder's agents share one so a
  follow-up makes sense whichever agent answered before.
- Vector memory stores remember which embedding model built them and refuse to load with another.
- Conversation memory lives in RAM unless it has `persist = true` (the coder's does). Vector memory, persisted
  conversations and run checkpoints live under `.modulus/`.
- The chat page's progress, the terminal chat and API traces are all driven by the same progress
  events from `agent.py` and `flow.py`. Change an event's shape in one place and check all three.
