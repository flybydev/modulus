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
flows/<name>.toml         [step.*] blocks that run agents, nodes or other flows, wired with next/routes
deployments/<name>.toml   flows wired to api, web (chat page), terminal, text, console and file nodes
prompts/  functions/  nodes/<type>/   prompt files, Python tools, the project's own node types
.modulus/                 runtime state: vector memories, run checkpoints (git-ignored)
```

File names are the names things are referred to by. Paths inside the files are relative to the
project folder, and the CLI changes into that folder before doing anything (`modulus/cli/main.py`),
after saving the folder it started in as `MODULUS_CWD`. Without a `modulus.toml` in the current
folder, commands use the home project, `~/.modulus` (or `$MODULUS_HOME`), which the first command that needs it
creates from `modulus/templates/home/`: the code agent (`modulus run code`, a coding agent for the
repository it's started in) and Modulus Flow (`modulus run flow`). Both are ordinary Modulus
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
4. **Serve.** `core/live.py` keeps a deployment running and reloads it in place (`modulus apply`, the
   editor's Apply). `core/resources/deployment.py` passes values between deployment nodes.
   `runtime/fastapi_runtime.py` serves api and web nodes, and `runtime/terminal/` the terminal chat.
5. **Run a flow.** `core/resources/flow/` schedules steps: joins, conditions, routes, loops capped
   by `max_rounds`, retries, `on_error`, and subflows. `core/runs.py` checkpoints after every step so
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

The file-by-file table (CLI, config, build, providers, agent loop, flow engine, runtime, editor, home template, evals, container) is in `.claude/skills/modulus-contributor/reference.md`; use `repo_map` or `search` for the rest.

## Running and testing

```bash
uv venv && uv pip install -e '.[dev]'     # or: python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
scripts/check.sh                          # lint and full test suite (~87s, offline): run this before reporting
.venv/bin/python -m pytest -q -m "not slow"  # skip slow subprocess/UI tests while iterating
cd examples/memory && modulus verify      # check a project without running it
```

Before tagging a release, also run the full suite in a CI-like environment without Rex on `PATH` or in the environment, to catch machine-dependent tests:

```bash
env -u REX_BLOCK -u REX_SERVER CI=1 PATH="<PATH without the folder containing rex>" .venv/bin/python -m pytest -q
```

- Tests never call a real model or network service (enforced by `tests/conftest.py::no_network`). They use fakes: a scripted LLM and a
  bag-of-words embedder in `tests/fakes.py`, fault-injecting fakes and bounded-execution helpers in
  `tests/faults.py`, fake Gemini and Anthropic clients (and a local
  stand-in for the Anthropic API) in `tests/test_gemini.py` and `tests/test_anthropic.py`, a
  temporary git repository for the code agent in `tests/test_code.py`, and a temporary folder for run
  checkpoints (`tests/conftest.py`). Follow that pattern. Live model runs cost money: do them only
  when asked, against a copy of a repository, not the working tree.
- One test file per area (`tests/test_<area>.py`); the list is in `.claude/skills/modulus-contributor/reference.md`.
- UI and command-surface contract goldens live in `tests/golden/ui/` (tested by `tests/test_ui_contract.py`). Run `MODULUS_UPDATE_GOLDENS=1 .venv/bin/python -m pytest tests/test_ui_contract.py` to rewrite them after an intentional UI, command, keybinding, route, or tool-schema change. Any golden diff must be deliberate and explained in the commit message.
- The editor and chat page have no browser tests. After changing their JavaScript, at least run
  `node --check` on the file, and say plainly when a UI change hasn't been seen in a browser.
- The `modulus` command on a developer's machine may be installed into a different Python than
  `.venv`. A new dependency in `pyproject.toml` has to be installed into whichever Python runs it.

## How Modulus checks itself

- **Static:** `ruff`, `pyright`, and `tests/test_conventions.py` (import boundaries, license headers, no secrets logged, TOML writes through `editor/document.py`, no emojis, and the replay-leak guard).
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
  tag automatically on qualifying changes using SemVer. Patch: fixes, small UX, prompt/template
  tweaks. Minor: new user-facing features, CLI commands or flags, providers or node types, breaking
  changes while in `0.x`. Major: only when asked. No bump: docs, tests, internal refactors,
  `AGENTS.md`/`ISSUES.md`/`ROADMAP.md`. Check `git tag -l 'v*' --sort=-v:refname`, update `version`,
  and tag `main` as `vX.Y.Z` (in a flow worktree after `merge_to_origin`: `git -C <origin> tag vX.Y.Z main`). Never push tags unless asked.
- **Track issues in `ISSUES.md`.** Always record issues you encounter while working on Modulus in
  `ISSUES.md`, and keep it up to date as issues are discovered or resolved. Group entries into three
  sections: **Critical issues**, **Warnings**, and **Missing features** (features you think are
  missing).

## Recipes

Each recipe is a section of `.claude/skills/modulus-contributor/recipes.md` (load the `modulus-contributor` skill, then read it):

- **Add a provider backend**: provider, LLM and embedding classes, registry, editor options, prices, docs, test.
- **Change the code agent or Flow**: template files, tools, routing, prompts, evals, and what the code agent relies on.
- **Add a config key or block type**: model, parser, verify, build, editor field, docs.
- **Add a built-in node type**: `core/nodes/builtin/<type>/` with `node.toml` and `node.py`.
- **Change the editor**: `kinds.js` fields, `inspector.js`, `interaction.js` shortcuts.
- **Add a CLI command**: `cli/commands/<name>.py`, `cli/main.py`, `docs/cli.md`.

## Skills a change needs

Python 3.11+ (threads run flows and agents; FastAPI is the only async code), `tomlkit`, the provider
LLM APIs (read their current docs: they change often), JSON Schema, graph scheduling, numpy
embeddings, plain DOM JavaScript, Docker and Ollama. The detailed list, with the provider gotchas, is
in `.claude/skills/modulus-contributor/reference.md` ("Skills a change needs").

## Things that surprise people

- Agents carry their own providers and LLMs: there's no project-wide provider file. Values like
  `@env:NAME` and `@var:NAME` keep secrets and shared settings out of agent files.
- `modulus run` contacts every Ollama server its agents use before serving, to pull missing models.
  An unreachable server fails that check after a timeout.
- Function files are loaded once per file (again only when the file changes), so tools from the same
  file share module state. The coder's edit check relies on that.
- Agents are built once per deployment, but every flow step and agent tool runs a copy
  (`Agent.fork()`) with its own per-request state (`last_*`, `budget`, events), so steps run in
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
