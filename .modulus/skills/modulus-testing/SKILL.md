---
name: modulus-testing
description: Write and run offline tests and agent evals for Modulus using its scripted-LLM fakes and test conventions. Use when adding tests, fixing bugs, or evaluating agent behavior in this repository.
---

# Modulus Testing Conventions

All unit and integration tests in Modulus run offline in a few seconds. Never call a real LLM API or external network service from `pytest`.

## Running Tests

- Single file while iterating: `pytest -q -p no:cacheprovider tests/test_<area>.py`
- Filter by name: `pytest -q -p no:cacheprovider -k "<pattern>"`
- Full suite before finishing: `pytest -q -p no:cacheprovider`
- Project config check (no model calls): `cd examples/memory && modulus verify`

## Fakes to Use (Never Call Real Models)

- **Scripted LLM and bag-of-words embedder**: `tests/test_memory.py` — reuse this pattern for agent, flow, and memory tests.
- **Provider client fakes**: `tests/test_gemini.py` and `tests/test_anthropic.py` (includes a local stand-in for the Anthropic API).
- **Coder / git workspace tests**: `tests/test_coder.py` — uses a temporary git repository.
- **Run checkpoints**: `tests/conftest.py` — isolates run checkpoints in a temporary folder.

## Test File Map

Put new tests in the matching area file rather than creating scattered files:

- Flow engine & subflows: `tests/test_flow.py`, `tests/test_subflows.py`
- Nodes & live reload & runs: `tests/test_nodes.py`, `tests/test_live.py`, `tests/test_runs.py`
- Agents, tools, budgets, compaction, human-in-the-loop: `tests/test_agent_tools.py`, `tests/test_cost.py`, `tests/test_context.py`, `tests/test_human.py`
- Terminal UI & protocols: `tests/test_terminal_ergonomics.py`, `tests/test_terminal_protocols.py`
- Coder & home project: `tests/test_coder.py`, `tests/test_home.py`
- Config, vars, setup, skills, MCP, crash: `tests/test_vars.py`, `tests/test_setup.py`, `tests/test_skills.py`, `tests/test_mcp.py`, `tests/test_crash.py`
- Editor & documents/PDF: `tests/test_editor.py`, `tests/test_documents.py`, `tests/test_pdf.py`
- Evals & speed: `tests/test_evals.py`, `tests/test_speed.py`

## Agent Behavior Evals (Live Models)

Live model runs cost money — run them only when explicitly asked, and against a copy of a repository (never the working tree):

- Benchmark suite: `modulus eval evals/coder.toml` (runs tasks in fresh clones and compares against the last run).
- Single trace inspection: `modulus code -p "..." --output-format json` with `MODULUS_HOME` pointing at a scratch home project to inspect answer, turns, context sizes, tool calls, and cost.

## Editor / Chat UI JavaScript

There are no browser tests for `modulus/editor/static/*.js`. After editing JS, run `node --check <file>` and note plainly in your summary that the UI change has not been verified in a browser.
