---
name: modulus-trim
description: Make the Modulus codebase or its test suite smaller and better separated without losing behavior or protection. Use when asked to trim, simplify, merge or remove tests or code in this repository, to group files by area, or when the total size or import loop check fails.
---

You're making one area of Modulus smaller. The result has fewer lines, does the same, and its tests still catch what they caught before. "Nothing here is worth removing" is a good answer: say it rather than forcing a change.

## The job

One area per job: one test file, or one group of modules with their tests. Don't add features, fix unrelated bugs, or restyle code on the way: note them in the report.

If you coordinate workers, write in each job: the area's files, "this job is asked to remove and merge tests" (the checks and the reviewer send back removed tests that the request didn't ask for), and that the report needs the table at the end of this page. Don't give two workers files that overlap, and don't move or rename files while other sessions have unmerged work in them.

If a check failed because a feature went over a limit, trim in the area the feature is in, not somewhere unrelated.

## Tests

1. Measure: `.venv/bin/python .claude/skills/modulus-trim/overlap.py tests/<folder>/test_<module>.py`. It lists the tests that run no line another doesn't. It's where to look, not what to delete: two tests can run the same lines and check different things.
2. Read each listed test beside the one it overlaps with, and write down the behavior it protects in one sentence.
   - Another test protects the same behavior: remove it.
   - The same steps with other inputs: merge them into one test that loops over the cases and reports every wrong one.
   - The same expensive setup with another assertion: move the assertion into the test that has the setup.
   - It checks how the code does something (a private helper's calls, a mock's arguments) and not what comes out: replace it with a check of the result where callers see it, or remove it when a test of the result exists.
   - It protects something of its own: keep it.
3. Keep, unless you can name the remaining test that fails for the same reason: tests of lost work (merges, checkpoints, resume, worktrees), approvals and shell safety, secrets, concurrency, and anything a comment or commit ties to a real bug (`git log -S'<test name>' -- tests/`).
4. Prove it. For every behavior whose test you removed or merged, break the code that provides it (invert the condition, drop the call, return early), run the area's remaining tests, and see one fail. Then undo the break. If none fails, put the test back. Break one thing at a time, and check with `git diff` that no break is left.
5. Remove the helpers and fixtures nothing uses now.

Never loosen an assertion, skip a test or raise a limit to get the numbers down.

## Code

Take the first of these that works:

1. Remove it: nothing calls it, or nobody uses it. Search by name in the whole repository first, TOML, prompts, templates and docs included, because tools, node types and callbacks are found by name. Removing something a person could be using (a command, setting, tool or key) is the owner's decision: propose it with the evidence, and don't do it unasked.
2. Use what's there: a helper in this repository, the standard library, or a dependency Modulus already has.
3. Merge the special cases: several branches added one bug at a time are often one rule. Find the rule, write it once, and keep every case's test.
4. Remove a layer that only passes things on.

A shorter file that's harder to read isn't an improvement: don't pack lines, drop comments that say why, or drop error messages.

## Separation

- Group files by what they're for, so a change to one thing stays in one folder. A module should hide more than it shows: a few functions that others call, with the details behind them.
- Break an import loop by moving what both sides need into a module that imports neither, or by passing it in. An import inside a function hides a loop, and `test_no_new_import_loops` still counts it.
- Moves are a change of their own, with no edits to what the code does. Update `docs/contributing/where-things-live.md`, and test the home project: files in `modulus/templates/home/functions/` are imported by bare names.

## Before you report

- Lower the folder's limit in `TOTAL_LINES` (`tests/repository/test_conventions.py`) by what you removed, and remove lines from `LINES_OVER_LIMIT`, `CASES_OVER_LIMIT` and `tests/repository/import_loops.txt` that no longer apply.
- Run the area's tests, `tests/repository/test_conventions.py`, ruff and pyright.
- Report the lines before and after (`git diff --stat`), and one row for each behavior whose test went: the behavior, what protects it now, and the break that proved it. Then list what you kept on purpose and what you'd ask the owner about.
