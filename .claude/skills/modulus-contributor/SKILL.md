---
name: modulus-contributor
description: Make a change to the Modulus codebase the way the project expects - code, tests, docs and checks. Use when adding or changing a Modulus feature, provider, node type, CLI command, config key, editor field, or the code agent or flow templates.
---

You're changing Modulus itself. AGENTS.md is the full guide; this is the working checklist. Read the section of `recipes.md` (next to this file) for the kind of change you're making before you start, and search the table in `docs/contributing/where-things-live.md` to find the files.

## Before changing anything

1. Find the area in `docs/contributing/where-things-live.md` (search it: it's long), and read the code you'll change and its tests (the same folder in `tests/`, which mirrors the source; `docs/contributing/testing.md` lists the less obvious files). When you add or move a part, update its row.
2. If the change is user-visible, find the page in `docs/` that describes it (`docs/code.md` for the code agent). You'll update it.

## Making the change

- Match the surrounding code: names, comment density (comments say why, not what), and how sibling classes are shaped. Config dataclasses keep known keys as fields and the rest in `params`.
- New source files start with the three-line MPL 2.0 header; copy it from any file.
- A Python file under `modulus/` has at most 1,000 lines, and the larger ones don't grow (a test checks it): put new code in a module of its own.
- All the code together, and all the tests, stay under a total (`TOTAL_LINES`), and no module joins an import loop (tests check both). Look for code to extend or remove before adding; over the total, load the `modulus-trim` skill.
- New config keys or blocks: dataclass in `core/models/`, parsing in `core/parser.py`, checks in `core/verify/` (one sentence naming the file, the block and the fix), use in `core/build.py`, a field in `editor/static/kinds.js`, and the docs page.
- The code agent and Flow are applications in `modulus/templates/home/`, not part of the engine. Nothing outside `modulus/templates/` may name the code agent (a test checks it). If the code agent needs something new, add a general feature anyone could use, then use it from the template.
- No new dependencies unless it's a provider's own SDK or clearly unavoidable. The editor and chat page are plain JavaScript with no build step.
- Never print, log or commit a key. Settings record where a key is (`@env:`, `@file:`), not the key.
- No emojis anywhere: code, comments, docs, UI text, commit messages.

## Tests

- For a bug, write the failing test first, see it fail, then fix the code.
- Test each behavior once, with the few cases that would fail for different reasons. Many cheap cases of one function are one test that loops over them and reports every case that's wrong, not a `@pytest.mark.parametrize` table: a test function with more than 40 cases fails (`CASE_LIMIT` in `tests/conftest.py`). Don't multiply lists of inputs together (stacked `parametrize`), and ask only for the fixtures the test uses. Before adding a helper or a pattern, look for one to extend or replace.
- Add or update tests in the area's test file. Tests never call a real model or network service: use the fakes (`ScriptedLLM` and `tool_call` in `tests/support/fakes.py`, the fake clients in `tests/core/llm/test_gemini.py` and `tests/core/llm/test_anthropic.py`, the `repo` fixture for the code agent: a temporary git repository). Look in `tests/support/` before writing a helper: [`docs/contributing/testing.md`](../../../docs/contributing/testing.md) lists what's there.
- A change to concurrency, cancellation, checkpoints or resume needs a test from `tests/support/faults.py`, a property in `tests/core/flow/test_flow_properties.py`, or a property in `tests/core/test_resume_properties.py`, because example tests rarely catch these bugs.
- Run `scripts/check.sh` (ruff, pyright and the tests): it's exactly what CI runs. Not inside a flow (you have an origin branch): run the related tests, and the flow runs the whole suite at the merge.
- After changing JavaScript in `modulus/editor/static/` or the chat page, run `node --check` on the file, and say plainly that the UI hasn't been seen in a browser.

## Prefer a check to a rule

When you notice a mistake that a tool could catch (yours or an earlier change's), add the check instead of a sentence in AGENTS.md: a test in `tests/repository/test_conventions.py`, a lint rule in `pyproject.toml`, an import boundary, or an `invariant()` call. Add a rule to AGENTS.md only for what no tool can decide: naming, design, when a dependency is worth it, how docs read. It has to stay under 16,000 characters (a test checks it), so explanations go in `docs/contributing/`.

## Docs

- Update the `docs/` page that describes the behavior you changed, in plain, direct sentences written for users. New command: `docs/cli.md` and its topic page. New provider: "Providers" in `docs/agents.md`.
- Check that links still resolve if you renamed or moved a heading.

## Before you report

1. The full test suite passes (inside a flow: the related tests do, and the flow runs the rest).
2. `modulus verify` passes in `examples/memory` if you touched parsing or checks.
3. Docs are updated, and nothing secret or personal is in the diff.
4. A change to how the code agent behaves (its files under `modulus/templates/home/`: `prompts/code*`, `agents/code*.toml`, `flows/code.toml`, `flows/coding.toml`) or to the instructions in `.claude/skills/` needs an eval comparison (`modulus eval evals/code.toml --runs 3`). It costs money, so say it's needed and leave running it to the owner, then put the numbers in the commit body.
5. Commit finished, checked work without asking, but never push without the owner's go-ahead: one subject line in the imperative ("Add Gemini and Vertex AI providers"), then a short body of what changed and why.
