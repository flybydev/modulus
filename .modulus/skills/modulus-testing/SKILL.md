---
name: modulus-testing
description: Write and run offline tests and agent evals for Modulus using its scripted-LLM fakes and test conventions. Use when adding tests, fixing bugs, or evaluating agent behavior in this repository.
---

# Modulus Testing Conventions

All unit and integration tests in Modulus run offline. Never call a real LLM API or external network service from `pytest`.

## Running Tests

- While iterating: `.venv/bin/python -m pytest -q tests/<folder>/test_<module>.py`, or `-k "<pattern>"`
- Without the slow subprocess and UI tests: `.venv/bin/python -m pytest -q -m "not slow"`
- Before finishing: `scripts/check.sh` (ruff, pyright and the full suite). Inside a flow, run only the related tests, ruff and pyright: the flow runs the full suite on the merged result.
- Project config check (no model calls): `cd examples/memory && modulus verify`

## Fakes to Use (Never Call Real Models)

- **Scripted LLM, tool calls and bag-of-words embedder**: `tests/support/fakes.py`
- **Injected failures and bounded execution**: `tests/support/faults.py`
- **Provider clients**: `tests/core/llm/test_gemini.py` and `tests/core/llm/test_anthropic.py` (includes a local stand-in for the Anthropic API)
- **Code agent in a temporary git repository**: `code_flow` in `tests/support/coding_flow.py`
- **Terminal UI**: `tests/support/tui.py`

## Where Tests Go

`tests/` mirrors the source: a module's tests are in the same folder there, in `test_<module>.py` or a file named for the behavior (`tests/code_agent/` for the code agent's tools). Add to the file that covers the code you changed. Concurrency, cancellation, checkpoints and resume need a fault or property test (`test_faults.py`, `test_flow_properties.py`, `test_resume_properties.py`), because example tests rarely catch those bugs.

## Agent Behavior Evals (Live Models)

Live model runs cost money — run them only when explicitly asked, and against a copy of a repository (never the working tree):

- Benchmark suite: `modulus eval evals/code.toml` (runs tasks in fresh clones and compares against the last run).
- Single trace inspection: `modulus --print "..." --output-format json` with `MODULUS_HOME` pointing at a scratch home project to inspect answer, turns, context sizes, tool calls, and cost.

## Editor / Chat UI JavaScript

There are no browser tests for `modulus/editor/static/*.js`. After editing JS, run `node --check <file>` and note plainly in your summary that the UI change has not been verified in a browser.
