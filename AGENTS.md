# Working on Modulus

For coding agents (and people) who are about to change Modulus: what the code does, how to test it, its conventions, and
what surprises people. The `modulus-contributor` skill (`.claude/skills/`, read by `modulus` and Claude Code alike) is the
working checklist for a change. The [README](README.md) introduces Modulus, and [`docs/`](docs) is the user manual, one
page per topic ([`docs/code.md`](docs/code.md) for the code agent).

Agents get only the first 16,000 characters of this file, and a test keeps it shorter than that: details go in
[`docs/contributing/`](docs/contributing), with a pointer here.

## What Modulus is

A declarative framework for LLM applications. A project is a folder of TOML files:

```
modulus.toml              [vars] for @var:NAME references
agents/<name>.toml        one agent, with its own [provider.*], [llm.*], [embedding.*], [memory.*], [tool.*]
flows/<name>.toml         [node.*] blocks that run agents, node types or other flows, wired with next/routes;
                          trigger nodes (terminal.chat, web.chat, api.request, a pack's) bring work in,
                          reply nodes send answers out
prompts/  functions/  nodes/<type>/   prompt files, Python tools, the project's own node types
packs/<pack>/             installed packs (agents, flows, node types); terminal, web, api, schedule are bundled
.modulus/                 runtime state: vector memories, run checkpoints (git-ignored)
```

File names are the names things are referred to by. Paths inside the files are relative to the project folder, and the CLI
changes into it before doing anything (`modulus/cli/main.py`), after saving the folder it started in as `MODULUS_CWD`.
Without a `modulus.toml` in the current folder, commands use the home project, `~/.modulus` (or `$MODULUS_HOME`), made from
`modulus/templates/home/` when first needed: the default chat (`modulus`, see [`docs/modulus.md`](docs/modulus.md)), the
code agent it escalates changes to (`modulus run code`) and Modulus Flow (`modulus run flow`). These are terminal-chat flows
(`flows/modulus.toml`, `code.toml`, `flow.toml`) around the reusable work (`working.toml`, `coding.toml`, `building.toml`):
ordinary Modulus applications, and the best worked example of its features.

## How a request runs

Parse (`core/parser.py`, into the dataclasses in `core/models/`), check (`core/verify/`), build (`core/build.py`,
`registry.py`), serve the flow's triggers (`core/serving/`, and `terminal/` for the terminal chat), run the flow
(`core/resources/flow/`, checkpoints in `core/runs.py`), run its agents (`core/resources/agent/`). LLM adapters only
translate the neutral types in `core/resources/llm/messages.py` to and from their provider's format. Before changing one of
these steps, read it in [`docs/contributing/how-a-request-runs.md`](docs/contributing/how-a-request-runs.md).

Import boundaries (`tests/repository/test_conventions.py::test_import_boundaries`): `core/models/` does not import
`core/resources/`, `core/build.py`, `cli/`, `editor/` or `terminal/`; `core/` does not import `cli/`, `editor/` or
`terminal/`; nothing outside `templates/` imports from `modulus.templates`, and nothing in it from `modulus.terminal`; LLM
adapters in `core/resources/llm/` import only `messages`, `prices`, `llm`, their own provider, the standard library and
their SDK (reviewed exceptions: `IMPORT_BOUNDARY_ALLOWLIST`).

## Where things live

[`docs/contributing/where-things-live.md`](docs/contributing/where-things-live.md) is a table of which files each part is in.
Search it for the feature, command or file you're about to change before looking through the code, and update its row when
you add or move a part.

## Running and testing

```bash
uv venv && uv pip install -e '.[dev]'     # or: python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
scripts/check.sh                          # lint and full test suite, in parallel (~2.5 min, offline):
                                          # run this before reporting, outside a flow
.venv/bin/python -m pytest -q -m "not slow"  # skip slow subprocess/UI tests while iterating
cd examples/memory && modulus verify      # check a project without running it
```

[`docs/contributing/testing.md`](docs/contributing/testing.md) has the details: the CI-like run of the full suite to do before
tagging a release, how full runs take turns, the fakes, and the test files that aren't named for an area.

- Inside a flow (a flow branch with an origin branch, as `modulus run code` works), don't run `check.sh` or the whole suite
  before reporting: run the tests your change can affect (`run_tests` with `changed=true` or `paths`), ruff and pyright. The
  flow runs the whole suite once, on the merged result, and sends back what fails.
- Tests run in parallel, so each keeps to its own temporary folders and environment, takes a free port rather than a fixed
  one, and waits for background work with a deadline rather than assuming it has finished. In UI tests, wait with
  `until(condition, what)` from `tests/support/tui.py`, and type with its `type_text` when the keys aren't what's tested.
- Many cheap cases of one function are one test that loops over them and reports every case that's wrong. A test function with
  more than 40 cases fails (`CASE_LIMIT` in `tests/conftest.py`). `CASES_OVER_LIMIT` there, the older ones over it, may only
  get shorter: turn one into a loop and remove its entry.
- A test is ended as hung after 300 seconds. Give one another limit with `@pytest.mark.time_limit(600)`, under 700: the code
  agent ends a full run where no test has finished for 720 (`checks/suite_watch.py`).
- Tests never call a real model or network service (enforced by `tests/conftest.py::no_network`): use the fakes in
  `tests/support/`, and a temporary git repository for the code agent. Live model runs cost money: do them only when asked,
  against a copy of a repository, not the working tree.
- To patch a name of the code agent's git, check or shell modules, import `git_and_checks` or `shell` from
  `tests/support/tool_parts.py`, not `code_tools`: the patch reaches every module that has the name, and a name none of them has
  is an error.
- Start another Python with `tests/support/python_process.py`: it imports this checkout's `modulus`, whatever is installed.
- `tests/` mirrors the source: a module's tests are in the same folder there, in `test_<module>.py` or a file named for the
  behavior (`tests/code_agent/` for the code agent's `code_tools`). What several test files use is in `tests/support/`.
- UI and command-surface goldens are in `tests/golden/ui/`. After an intentional UI, command, keybinding, route or tool-schema
  change, rewrite them with `MODULUS_UPDATE_GOLDENS=1 .venv/bin/python -m pytest tests/terminal/test_ui_contract.py`. Any golden diff
  must be deliberate and explained in the commit message.
- The editor and chat page have no browser tests. After changing their JavaScript, at least run `node --check` on the file, and
  say plainly when a UI change hasn't been seen in a browser.
- The `modulus` command on a developer's machine may be installed into a different Python than `.venv`: a new dependency in
  `pyproject.toml` has to be installed into whichever Python runs it.

## How Modulus checks itself

- **Static:** `ruff`, `pyright`, and `tests/repository/test_conventions.py` (import boundaries, license headers, no secrets
  logged, TOML writes through `editor/document.py`, no emojis, and the replay-leak guard). For top-level
  `nodes/`, only its license header and emoji checks apply; its import, secrets and TOML checks cover `modulus/` alone.
- **Tests:** examples, Hypothesis properties, fault injection, crash consistency, recorded replays and golden files.
- **Runtime:** the stall watchdog, and invariants (`modulus/core/invariants.py`, `MODULUS_STRICT=1` in tests).
- **Evals:** `evals/code.toml` (`modulus eval evals/code.toml --runs 3`), `evals/efficiency/` (what the same tasks cost with
  Claude Code and with a checkout of Modulus: `python evals/efficiency/run.py --help`), and `evals/approvals.toml` (`modulus
  eval approvals`) for the approval classifier: its prompt, its model, or a new hard limit.

Reach for checks in this order: a type or lint rule first, then a test, then an invariant, and a prompt rule last.

## Conventions

Those marked (tested) are enforced by `tests/repository/test_conventions.py`.

- **License header.** Every source file starts with the three-line MPL 2.0 header (tested).
- **Comments say why.** Short, plain sentences above the code they explain, about intent, limits and surprising behavior, not a
  restatement of the line. Module docstrings explain the concept (see `flow/engine.py`, `runs.py`, `document.py`). Match the
  density of the surrounding code.
- **Names and shapes.** Config dataclasses in `core/models/` keep known keys as fields and pass everything else through
  `params`. Runtime classes take `(provider, model, params)` or similar and read options from `params`. Look at a sibling class
  before writing a new one, and mirror it.
- **File size.** A Python file under `modulus/` has at most 1,000 lines, and the larger ones don't grow (tested,
  `LINES_OVER_LIMIT`): put new code in a module of its own.
- **Total size.** All the code together, and all the tests, stay under a limit (tested, `TOTAL_LINES`). Over it, remove or merge
  something with the `modulus-trim` skill: the limit is raised only when the request asks for that.
- **No new import loops.** Imports inside functions count (tested; the old loops are in `tests/repository/import_loops.txt`).
- **Secrets.** Never logged (tested): record where a key is with `@env:` or `@file:`, and scrub error messages.
- **Errors users can act on.** Config problems are reported by `core/verify/` as one sentence naming the file, the block and the
  fix ("LLM 'x' references non-existent provider 'y': add a [provider.y] block"). Runtime warnings print as
  `[modulus] warning: ...`.
- **Few dependencies.** The editor and chat page are plain JavaScript with no build step and no libraries (DOM built with the
  `h()` helper in `state.js`). Add a Python dependency only when it's the provider's own SDK or
  clearly unavoidable.
- **Editing TOML.** Writes go through `editor/document.py` (tested).
- **Docs.** Plain, direct prose in full sentences, written for users; no emojis anywhere (tested). A change in behavior updates
  the page in `docs/` that describes it (`docs/code.md` for the code agent, one sentence per line), and `examples/` if they
  use it.
  `docs/` is public and describes what exists. Plans, ideas, roadmaps and notes go in `design/`, which git ignores: never
  commit them.
- **Commits.** One subject line in the imperative ("Add Gemini and Vertex AI providers"), then a short body of what changed and
  why. No emojis, PR attribution lines included. Agents may commit finished, checked work without asking. Pushing always needs
  the owner's go-ahead.
- **Versioning.** `version` in `pyproject.toml` is the single source of truth. Pushing a `v*` tag publishes `flyby-modulus` to
  PyPI (`.github/workflows/publish.yml`), so never push tags unless asked. Agents bump the version and create a local `vX.Y.Z`
  tag automatically on qualifying changes, using SemVer (currently `0.x.y`):
  - **Patch**: bug fixes, small UX or ergonomic improvements, prompt/template tweaks.
  - **Minor**: new user-facing features, CLI commands or flags, providers or node types, or breaking changes while in `0.x`.
  - **Major (`1.0.0+`)**: only when explicitly requested.
  - **No bump**: pure docs, tests, internal refactors, or `AGENTS.md` updates.
  - **How**: check `pyproject.toml` and `git tag -l 'v*' --sort=-v:refname` first to avoid collisions, update `version` (in the
    feature/fix commit or a `Bump version to X.Y.Z` commit), and tag the commit on `main` (from a flow worktree, after
    `merge_to_origin`: `git -C <origin> tag vX.Y.Z main`).

## Recipes

Each is a section of `.claude/skills/modulus-contributor/recipes.md` (load the `modulus-contributor` skill, then read it):

- **Add a provider backend**: provider, LLM and embedding classes, registry, editor options, prices, docs, test.
- **Change the code agent or Flow**: template files, tools, routing, prompts, evals, and what the code agent relies on. The
  `code` pack is built from `modulus/templates/home/` when it's installed (`modulus/core/packs/code_pack.py`): no copy to update.
- **Add a config key or block type**: model, parser, verify, build, editor field, docs.
- **Add a built-in node type**: `core/nodes/builtin/<type>/` with `node.toml` and `node.py` (a trigger or reply goes in a
  bundled pack instead, `modulus/packs/<pack>/nodes/<type>/`).
- **Change the editor**: `kinds.js` fields, `inspector.js`, `interaction.js` shortcuts.
- **Add a CLI command**: `cli/commands/<name>.py`, `cli/main.py`, `docs/cli.md`.

## Before you touch

- **LLM adapters.** Read the provider's current docs rather than relying on memory: these APIs change often, and new models
  arrive every few weeks. For example, the Anthropic API rejects sampling parameters, current Claude models reject edited
  history under their thinking blocks (so compaction drops `Message.raw` and rebuilds turns), and Gemini 3 and later reject tool
  calls sent back without their thought signatures. Every feature has to work on every backend, or fall back gracefully where a
  model can't support it.
- **Cost.** The price of a request is mostly its prompt tokens times its turns, so caching, compaction and handing work to cheaper
  agents matter more than shaving output.
- **How nodes run.** Read the docstring of `core/resources/flow/engine.py` first: it describes the DAG-plus-loops model. Flows and
  agents run on threads, not asyncio. The FastAPI server is the only async code.
- **Tool schemas.** They are generated from Python type hints in `core/resources/tool.py`.

## Things that surprise people

- Agents carry their own providers and LLMs: there's no project-wide provider file. Values like `@env:NAME` and `@var:NAME` keep
  secrets and shared settings out of agent files.
- `modulus run` contacts every Ollama server its agents use before serving, to pull missing models. An unreachable server fails
  that check after a timeout.
- Function files are loaded once per file (again only when the file changes), so tools from the same file share module state. The
  coder's edit check relies on that.
- Agents are built once per running flow, but every flow node and agent tool runs a copy (`Agent.fork()`) with its own per-request
  state (`last_*`, `budget`, events), so nodes run in parallel and requests in different conversations run at the same time
  (`SessionLocks` in `deployment.py`). An agent tool refuses to hand a task to an agent up its own chain (`chain`), which is what
  stops loops. Function tools that keep module state (the coder's) are shared by every copy.
- Conversation memory is per agent unless `shared = "<name>"`: the coder's agents share one so a follow-up makes sense whichever
  agent answered before.
- Vector memory stores remember which embedding model built them and refuse to load with another.
- Conversation memory lives in RAM unless it has `persist = true` (the coder's does). Vector memory, persisted conversations and
  run checkpoints live under `.modulus/`.
- The chat page's progress, the terminal chat and API traces are all driven by the same progress events from
  `core/resources/agent/` and `core/resources/flow/`. Change an event's shape in one place and check all three.
