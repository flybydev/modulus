---
name: modulus-contributor
description: Make a change to the Modulus codebase the way the project expects - code, tests, docs and checks. Use when adding or changing a Modulus feature, provider, node type, CLI command, config key, editor field, or the coder or flow templates.
---

You're changing Modulus itself. AGENTS.md is the full guide; this is the working checklist. Read the AGENTS.md section for the kind of change you're making ("Recipes") before you start, and the "Where things live" table to find the files.

## Before changing anything

1. Find the area in AGENTS.md's "Where things live" table, and read the code you'll change and its test file (`tests/test_<area>.py`: one per area, listed in AGENTS.md).
2. If the change is user-visible, find the page in `docs/` that describes it (or the README's "Modulus code" section for the coder). You'll update it.

## Making the change

- Match the surrounding code: names, comment density (comments say why, not what), and how sibling classes are shaped. Config dataclasses keep known keys as fields and the rest in `params`.
- New source files start with the three-line MPL 2.0 header; copy it from any file.
- New config keys or blocks: dataclass in `core/models/`, parsing in `core/parser.py`, checks in `cli/commands/verify.py` (one sentence naming the file, the block and the fix), use in `core/build.py`, a field in `editor/static/kinds.js`, and the docs page.
- The coder and Flow are applications in `modulus/templates/home/`, not part of the engine. Nothing outside `modulus/templates/` may name the coder (a test checks it). If the coder needs something new, add a general feature anyone could use, then use it from the template.
- No new dependencies unless it's a provider's own SDK or clearly unavoidable. The editor and chat page are plain JavaScript with no build step.
- Never print, log or commit a key. Settings record where a key is (`@env:`, `@file:`), not the key.
- No emojis anywhere: code, comments, docs, UI text, commit messages.

## Tests

- Add or update tests in the area's test file. Tests never call a real model or network service: use the fakes (`ScriptedLLM` and `tool_call` in `tests/test_memory.py`, the fake clients in `tests/test_gemini.py` and `tests/test_anthropic.py`, a temporary git repository for the coder in `tests/test_coder.py`).
- Run the whole suite: `.venv/bin/python -m pytest -q` (about a minute, offline). It must pass.
- After changing JavaScript in `modulus/editor/static/` or the chat page, run `node --check` on the file, and say plainly that the UI hasn't been seen in a browser.
- Any change to prompts, routing, or tool descriptions in `modulus/templates/home/` (or to a provider adapter) can't be judged by unit tests alone: it must be measured with `modulus eval evals/coder.toml --runs 3` before and after, and must not regress pass rate or cost. Because live evals cost money, do not run them unasked — state plainly in the summary that the owner needs to run `modulus eval evals/coder.toml --runs 3`.

## Docs

- Update the `docs/` page (or README section) that describes the behavior you changed, in plain, direct sentences written for users. New command: `docs/cli.md` and its topic page. New provider: "Providers" in `docs/agents.md`.
- If the change finishes or changes a ROADMAP.md item, update the item.
- Check that links still resolve if you renamed or moved a heading.

## Before you report

1. The full test suite passes.
2. `modulus verify` passes in `examples/memory` if you touched parsing or checks.
3. Docs are updated, and nothing secret or personal is in the diff.
4. Commit only when asked: one subject line in the imperative ("Add Gemini and Vertex AI providers"), then a short body of what changed and why.
