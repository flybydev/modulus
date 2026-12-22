# Architecture

A one-page map of Modulus. [AGENTS.md](AGENTS.md) has the full reference and conventions.

## What it is

A declarative framework for LLM applications. A project is a folder of TOML files: `modulus.toml`
(`[vars]`), `agents/` and `flows/`, plus `prompts/`, `functions/`, `nodes/` and `packs/`. A flow's
`[node.*]` blocks run agents, node types and other flows; its trigger nodes bring work in (terminal
chat, chat page, API, Discord) and its reply nodes send answers out. Runtime state lives in
`.modulus/`.

## How a request runs

1. **Parse** (`core/project.py`, `core/parser.py`, `core/models/`): files become dataclasses. A file
   that can't be parsed is recorded in `project.errors`.
2. **Check** (`core/verify/`): every config check. `modulus verify`, `modulus run` and the editor use it.
3. **Build** (`core/build.py`, `core/resources/registry.py`): configs become runtime objects.
4. **Serve** (`core/project.py` `flow_service`, `core/live.py`, `core/resources/deployment.py`,
   `core/resources/runtime/`): a flow's triggers, on their ports or in the terminal, reloaded in place.
5. **Run a flow** (`core/resources/flow/`, `core/runs.py`): schedules nodes, checkpoints each one.
6. **Run an agent** (`core/resources/agent/`): recall memory, call the LLM, run tools, charge cost
   to a budget, emit events. LLM adapters in `core/resources/llm/` only translate neutral message types.

## Layout

| Area | Where |
| --- | --- |
| CLI | `modulus/cli/` (commands are thin wrappers over `core/`) |
| Engine | `modulus/core/` (`build`, `live`, `runs`, `verify/`, `skills/`, `pdf/`, `worktree.py`, `process.py`) |
| Providers, LLMs, embeddings, tools, memory | `modulus/core/resources/` |
| Terminal chat and dashboard | `modulus/core/resources/runtime/terminal/`, `.../dashboard/` |
| Node editor | server `modulus/editor/server.py`, `document.py`; UI `modulus/editor/static/` (plain scripts loaded in order: `kinds`, `state`, `graph`, `api`, `canvas`, `inspector`, `interaction`, `library`) |
| Bundled packs (terminal, web, api triggers and replies) | `modulus/packs/` |
| Home project (the coder and Flow) | `modulus/templates/home/` |
| Tests | `tests/`, one file per area, mirroring the module layout; shared fakes in `tests/fakes.py` |

## Rules of the structure

- `core/` never imports from `cli/`.
- Files stay focused (about 150 to 350 lines) so a change loads little unrelated code. The coder's
  `functions/code.py` is the known exception (see `ISSUES.md`).
- Run only the tests of what you changed while iterating (`run_tests` with `changed=true`, `paths`
  or `keyword`), and the whole suite once before finishing.
