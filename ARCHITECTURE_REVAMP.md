# Modulus Architecture Revamp Plan

This document tracks the structural architecture revamp of Modulus.

**Guiding constraint:** Strictly structural refactoring. Do **not** change user-facing functionality, CLI flags, TOML syntax, or UI behavior. Every phase preserves public import paths via `__init__.py` re-exports and leaves the full test suite (`pytest -q -p no:cacheprovider`) green.

## Goals

1. **Modern Python (`>=3.11,<4.0`)**: Target Python 3.11+ for wide adoption while unlocking `tomllib`, `StrEnum`, `Self`, `ExceptionGroup`, `Protocol` boundaries, and `@dataclass(slots=True)` for hot state objects. Add `ruff` for fast linting/formatting.
2. **Low-cost agent development**: Break every god file (>500 lines) into focused 150-350 line modules with clear seams so an agent reading or editing one feature never loads 2,000-3,000+ lines of unrelated code into context.
3. **Robust, modular testing**: Separate pure state, rendering, and I/O (especially in the TUI), consolidate shared test fakes into `tests/fakes.py`, mirror the module structure in `tests/`, and support modular/targeted test execution (`run_tests` targeting specific test modules or changed-file subsets) so agents iterate quickly on small changes instead of running the full suite every time.

---

## Current Hotspots (Baseline)

| Hotspot | Lines | Bundled Responsibilities |
| --- | --- | --- |
| `modulus/core/resources/runtime/terminal.py` | 3,369 | Rich rendering (`Activity`), prompt_toolkit/raw-key input, 20+ slash commands, `/parallel`, `/btw`, session management, OSC protocols |
| `modulus/templates/home/functions/code.py` | 2,723 | File tools, shell sandbox + permission rules, Rex terminal tools, web tools, git/baseline/undo, test runner, crash logs, skill installation |
| `modulus/editor/static/app.js` | 2,618 | Graph model, undo/redo, layout/viewport/SVG, inspector panels, TOML preview, server API |
| `modulus/core/resources/runtime/dashboard.py` | 1,082 | OS telemetry, `TerminalChat` internal attribute scraping, Rich panel rendering, raw `termios` event loop |
| `modulus/core/resources/flow.py` | 1,067 | Graph analysis, LLM routing, git worktree/merge-lock, flow execution engine |
| `modulus/core/resources/agent.py` | 975 | Budget chain, agent tool loop, compaction, memory recall/save, `AgentTool` delegation + git worktree |
| `modulus/core/skills.py` | 941 | YAML/frontmatter parsing, `SkillSet` tool injection, security auditing, remote git/marketplace package management |
| `modulus/core/pdf.py` | 879 | Low-level PDF writer/primitives, layout/typography, charts, report composition |
| `modulus/cli/commands/verify.py` & `run.py` | 710 / 477 | Domain validation engine and session CRUD + server lifecycle living in `cli/commands/` instead of `core/` |

Secondary structural debt:
- Duplicated git worktree helpers (`agent.py` and `flow.py`) and process liveness `_alive(pid)` (`live.py` and `runs.py`).
- Shared test fakes (`ScriptedLLM`, `FakeEmbedder`, `BrokenEmbedder`, `tool_call`) defined inside `tests/test_memory.py` and imported by 14 other test files.
- `tests/test_terminal_ergonomics.py` is 2,267 lines in a single file.

---

## Phased Roadmap

### Phase 0: Plan & Tracking Document
- [x] Record the full revamp plan in `ARCHITECTURE_REVAMP.md`.

### Phase 1: Test Foundation & Tooling
- [x] Bump `requires-python` to `>=3.11,<4.0` and update Python classifiers in `pyproject.toml`.
- [x] Add `ruff` to `[project.optional-dependencies].dev` and add a check-only `[tool.ruff]` baseline in `pyproject.toml`.
- [x] Extract `FakeEmbedder`, `BrokenEmbedder`, `ScriptedLLM`, and `tool_call` from `tests/test_memory.py` into `tests/fakes.py` and update all 14 importing test files.

### Phase 2: Core Shared Utilities & `skills/` Split
- [x] Extract `modulus/core/worktree.py` (shared git worktree + merge-lock utility, deduplicating `agent.py` and `flow.py`).
- [x] Extract `modulus/core/process.py` (shared `_alive(pid)` and process helpers, deduplicating `live.py` and `runs.py`).
- [x] Split `modulus/core/skills.py` into `modulus/core/skills/`:
  - `__init__.py` (public API re-exports)
  - `loader.py` (frontmatter/YAML parsing, `read_skill`, `scan`, `SkillSet`, `load_skill_tool`)
  - `audit.py` (`SecurityFinding`, `SkillAudit`, `audit_skill`)
  - `registry.py` (`parse_source`, `fetch_skills`, `install_skill`, `update_skill`, `remove_skill`)

### Phase 3: Decouple CLI from Core (`verify/`, `sessions.py`, `setup_detect.py`)
- [x] Move validation engine from `modulus/cli/commands/verify.py` to `modulus/core/verify/` (`__init__.py`, `resources.py`, `agents.py`, `flows.py`); keep `cli/commands/verify.py` as a thin Typer wrapper + re-export shim.
- [x] Move session CRUD from `modulus/cli/commands/run.py` to `modulus/core/sessions.py`; keep `cli/commands/run.py` as a thin adapter.
- [x] Separate pure provider/credential detection from interactive prompts in `modulus/cli/setup.py`.

### Phase 4: Core Engine Splits (`flow/`, `agent/`, `pdf/`)
- [x] Split `modulus/core/resources/flow.py` into `modulus/core/resources/flow/`:
  - `__init__.py` (re-exports)
  - `graph.py` (`starts_of`, `back_edges`, `forward_reach`, `take_edges`, `condition_holds`)
  - `routing.py` (`route_prompt`, `pick_route`)
  - `engine.py` (`Flow` execution engine & checkpointing)
- [x] Split `modulus/core/resources/agent.py` into `modulus/core/resources/agent/`:
  - `__init__.py` (re-exports)
  - `budget.py` (`Budget` chain & cost tracking)
  - `loop.py` (`Agent` tool loop, compaction, retry, memory recall/save)
  - `subagent.py` (`AgentTool` delegation using `core/worktree.py`)
- [x] Split `modulus/core/pdf.py` into `modulus/core/pdf/` (`__init__.py`, `writer.py`, `layout.py`, `charts.py`).

### Phase 5: TUI Decomposition (`terminal/` & `dashboard/`)
- [x] Split `modulus/core/resources/runtime/dashboard.py` into `dashboard/`:
  - `__init__.py`, `telemetry.py`, `inspector.py` (narrow `Protocol` boundary instead of private `TerminalChat._*` scraping), `view.py`, `loop.py`.
- [x] Split `modulus/core/resources/runtime/terminal.py` incrementally into `terminal/`:
  - `__init__.py` (re-exports `TerminalChat`, `Activity`, `Running`)
  - `state.py` (`Running`, `ParallelRun`, `BtwPanel`, `InputState`, `ChatState`)
  - `paste.py` (`_PasteStore`)
  - `formatting.py` (pure formatters: `duration`, `clip`, `tokens`, `short_args`, `diff_lines`, `_format_live_line`)
  - `activity.py` (`Activity` Rich renderable & event handler)
  - `input.py` (`prompt_toolkit` session, completion, raw `_feed_key`, history, queued messages)
  - `commands.py` (slash-command registry & handlers)
  - `parallel.py` (`/parallel` lifecycle, view switching, restoration)
  - `btw.py` (`/btw` side-channel)
  - `ask.py` (`ask_user` / `_choose` / `_answer`)
  - `chat.py` (thin `TerminalChat` coordinator)
- [x] Split `tests/test_terminal_ergonomics.py` to mirror `terminal/` (`test_terminal_input.py`, `test_terminal_parallel.py`, `test_terminal_btw.py`, `test_terminal_commands.py`, `test_dashboard.py`) and add `tests/tui_helpers.py`.

### Phase 6: Home Coder Template (`functions/code_tools/`)
- [x] Split `modulus/templates/home/functions/code.py` into `modulus/templates/home/functions/code_tools/`:
  - `state.py`, `files.py`, `shell.py`, `rex.py`, `git_flow.py`, `web.py`, `meta.py`
- [x] Keep `modulus/templates/home/functions/code.py` as a re-export facade so all existing TOML `module = "functions.code"` references continue to work unchanged.
- [x] Add modular test execution support to `run_tests` (`paths`, `keyword` for `-k`, and `changed=true` mapping changed files to mirrored test modules, including `tests/test_<package>_<module>.py`) and update the coder prompts so small changes run targeted tests while iterating and the full suite once before finishing. Covered by `test_run_tests_can_run_part_of_the_suite` in `tests/test_coder.py`.

### Phase 7: Editor JS Split & `ARCHITECTURE.md`
- [x] Split `modulus/editor/static/app.js` into classic scripts loaded in order by `index.html` (`state.js`, `graph.js`, `api.js`, `canvas.js`, `inspector.js`, `interaction.js`), verified with `node --check` and `tests/test_editor.py`.
- [x] Write a concise 1-page `ARCHITECTURE.md` and update the file-map table in `AGENTS.md`.
