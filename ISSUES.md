# Issues

Problems found while working on Modulus. Update an entry when it's fixed or changes.

## Critical issues

- **Stopping a run deletes its uncommitted work.** When a run in `isolation = "worktree"` ends,
  including when it's paused or stopped, `_flow_worktree` (`modulus/core/worktree.py:251-265`)
  runs `git worktree remove --force` and deletes the branch if it has no commits. Uncommitted
  changes are lost, and resuming the run can't bring them back. The first Textual migration
  (run `f56573ca2942`, about 27 minutes and $3.54 of work) was lost this way. Resuming a run also
  starts a new worktree from the origin branch, so even a worktree that survives (after `kill -9`,
  for example) is left behind instead of being picked up. Fix: on pause, stop or failure, commit
  the worktree's changes to its branch (or keep the worktree) and reuse it on resume.
- **Approval questions asked by parallel tool calls are lost, and the run waits forever.** The
  Textual app keeps one question at a time (`_pending_question` in
  `modulus/core/resources/runtime/terminal/textual_app.py:300`), and `request_user_answer`
  overwrites it. When the lead calls several tools in one turn that each need an OK (`web_search`
  and three `web_fetch` calls to different sites, in run `da8c1ce93bb1`), every question but the
  last is replaced before it's shown. Their threads block on `asked["done"].wait()` with no timeout
  (`chat.py:293-297`). After the visible one is answered, nothing is on screen, and the status line
  says "running web_fetch ..." indefinitely. The stall watchdog doesn't report it, because the
  tools are waiting on a person. Fix: keep a queue of pending questions in the app and show them one
  after another (or serialize `ask` with a lock in `chat.py`, so the next question is posted only
  after the previous one is answered), show how many are waiting, and add a test in
  `tests/test_textual_ui.py` with four tools asking at once. The V8 fault-injection harness should
  cover this case too.
- **Quitting `modulus code` hangs while a tool thread is stuck, and a second Ctrl+C prints a
  traceback.** Parallel tool calls run on a `ThreadPoolExecutor` (`agent/loop.py:845`). The stall
  watchdog and `tool_timeout` (0.8.0) let the agent stop waiting on a hung tool, but the pool's
  worker threads are still not daemon threads, and quitting (`textual_app.py:482-494`) only sets the
  request's `cancel`. Its
  `shutdown(wait=False, cancel_futures=True)` only cancels calls that haven't started, and
  `concurrent.futures` joins every worker thread at interpreter exit (`_python_exit`), so a tool
  that is still running keeps the process alive after the app has quit and printed "Resume this
  session with". That includes one waiting on a lost approval question (entry above), a hung fetch or
  a long command. The flow engine's pool (`flow/engine.py:420`) has the same exposure. The person
  presses Ctrl+C again, and Python prints `Exception ignored on threading shutdown ... KeyboardInterrupt`.
  Fix: on a deliberate quit, set the running request's stop flag, release every pending question
  with `NoOneToAsk` so its tool fails instead of waiting, stop the processes `run_process` started,
  and wait a short grace period (about 2 seconds). Then flush the session and checkpoints and
  leave with `os._exit`. Alternatively, run tool calls on daemon threads instead of a
  `ThreadPoolExecutor`. Add a test that quits while a tool is blocked and checks that the process
  exits within the grace period.

## Warnings

- **Publishing to PyPI relies on the `pypi` environment's required reviewer.** The environment has
  no deployment branch or tag policy, and `.github/workflows/publish.yml` also runs on
  `workflow_dispatch`, which skips the tag and version check. Anyone with write access could
  dispatch it from a branch. Removing the reviewer without restricting the environment to `v*`
  tags (which only admins can create) would let them publish.
- **Run traces leave out cache writes.** Each turn in a trace records `input_tokens`,
  `cached_input_tokens` and `output_tokens`, but not `cache_write_tokens`
  (`modulus/core/resources/agent/loop.py:777`). The turn's `cost` does include cache writes,
  but a token breakdown built from traces can't be checked against a Claude bill.
- **The worker and reviewer agents stop at $0.75, whatever the session's budget.** Delegated tasks
  and reviews end at $0.75 even when the session and run budgets are set much higher, because
  `max_cost = 0.75` is fixed in `modulus/templates/home/agents/coder_worker.toml` and
  `coder_review.toml`, with no `[vars]` entry or environment override. Budget limits need more
  robust handling and customization options exposed through `modulus code`.
- **`AgentTool._run_in_worktree()` silently falls back to the main workspace (`modulus/core/resources/agent/subagent.py:118-119`).** If `git rev-parse --show-toplevel` fails, it runs the sub-agent in the main workspace instead of raising an error, bypassing `isolation = "worktree"`.
- **Partial batch loss when a parallel flow step fails (`modulus/core/resources/flow/engine.py:424-427`).** When `finish(done)` raises `FlowError` for one step in a parallel batch, remaining completed steps in that batch are not appended to `trace` or `final`, and their memories are not saved.
- **Unbounded caches and concurrent file writes in deployment and flow (`modulus/core/resources/deployment.py:71-76, 252-265`; `modulus/core/resources/flow/graph.py:14-23`).** `SessionLocks._locks` and `_functions` never evict old entries (`_functions` is also unsynchronized), and `Deployment._receive()` writes to `file` nodes without a lock so concurrent requests can interleave or overwrite each other.
- **Fixed `.tmp` path in `RunRecord.save()` (`modulus/core/runs.py:63`).** Using `self.path.with_suffix(".tmp")` instead of a unique temp file can collide under concurrent saves to the same run record.
- **Ollama client socket leaks (`modulus/core/resources/provider/ollama_provider.py:45`; `modulus/core/resources/llm/ollama_llm.py:91`).** `list_models()` allocates a new `ollama.Client` without closing it, and `OllamaLLM.chat()` leaks a newly allocated client when `timeout` is set without `cancel`.
- **`OpenAIProvider` passes empty string `api_key` (`modulus/core/resources/provider/openai_provider.py:20`).** Unlike `AnthropicProvider` (`self.api_key or None`), `OpenAIProvider` passes `""` directly to `OpenAI(...)` when an env var is empty.
- **`embed_batch([])` sends empty requests (`modulus/core/resources/embedding/openai_embedding.py:24-29`, `gemini_embedding.py:20-25`, `ollama_embedding.py:20-25`).** Empty text lists are not short-circuited and are sent to providers, which reject them with 400 errors.
- **Unbounded `threading.Timer` spawning in `TerminalReports.status()` (`modulus/core/resources/runtime/terminal_protocols.py:125-127`).** Repeated status updates within `MIN_INTERVAL` spawn a new timer thread on every call without cancelling the previous timer.
- **Unhandled malformed JSON/input in runtime and editor routes (`modulus/core/resources/runtime/fastapi_runtime.py:387`; `modulus/editor/server.py:314-317, 371`; `modulus/editor/document.py:184-185`).** `add_to_memory` raises 500 on invalid or non-object JSON; `Project.rename()` does not check if the source exists; `Project.create(..., copy=...)` does not validate `copy` or check existence; `to_item()` does not catch `tomlkit` `ParseError` on invalid `$toml` values.
- **Shared memory scoping (`modulus/core/build.py:29, 177, 196`).** `_shared_conversations` is a process-global dict not scoped by project root.
- **Document reading edge cases (`modulus/core/documents.py:52, 77-80`).** `read_pages()` reads files with `path.read_bytes()` without a size limit, and `_pdf_pages()` on macOS does not convert `TimeoutExpired` or `JSONDecodeError` into `DocumentError`.
- **Tool validation and schema edge cases (`modulus/core/resources/tool.py:132-136, 263-268`).** `_validate()` does not retry `"3.14"` as `float` when `allowed` is `["integer", "number"]`, and `type_to_schema` for `tuple[T1, T2]` only inspects `args[0]`.
- **`/btw <question>` response is hard to read and unclear how to clear.** The response shows up at the bottom of the screen with only two lines, making it impossible to see the full response, and it's not clear how to dismiss/clear it once asked.
- **There is no type checker, although the code is fully annotated.** `scripts/check.sh` runs ruff
  and the tests only. Fix: V5 under "Verification-first development" below.
- **Concurrency and cancellation bugs are found by reading the code, not by tests.** Several of the
  Warnings above (partial batch loss, the shared `.tmp` path, unbounded timers) and the critical
  entries on lost questions and quitting are this kind of bug, and all were found by review or in
  use. `tests/test_watchdog.py` now covers hung tools, hung LLM calls and cancelling a node during
  its timeout, but no test cancels a request at a random moment or saves a run record from several
  threads. Fix: V7, V8 and V9.
- **Flow worktrees and branches pile up.** Every run with `isolation = "worktree"` creates a
  `modulus/<flow>-<hex>` branch and a worktree in the system temp folder, and only the `finally`
  block in `_flow_worktree` (`modulus/core/worktree.py:250-265`) removes them. A run that is killed,
  crashes, or leaves through `os._exit` or a hung quit (see the critical entry on quitting) never
  reaches it, and nothing cleans up later. On 2026-12-08 this repository had 6 such branches, all
  merged into main, and 5 worktrees, 3 of them holding uncommitted work. One of those (`oukwfugv`,
  transcript reflow on resize) is not on main. Merged branches also survive because `merge_flow_branch` (`worktree.py:211-214`)
  deletes with `git branch -d` and ignores the result. That fails while another worktree still has the
  branch checked out, and the person isn't told. Fix: when a flow starts, sweep up after earlier runs.
  Remove worktrees whose run is no longer alive and that have no uncommitted changes (`git worktree
  prune` for missing folders), and delete `modulus/*` branches with no commits beyond the origin
  branch. Never remove a worktree with uncommitted changes. Commit them to its branch, or report it.
  Report a failed `branch -d` in `merge_to_origin`'s result. Add a `modulus runs clean` command
  (or `/runs clean`) that lists leftover branches and worktrees and removes them after
  confirmation. Record the run ID and PID in each worktree, so a sweep can tell a live run from a
  dead one and doesn't delete the worktree of a session that is still running.
- **Pyright excludes (`pyproject.toml` `[tool.pyright].exclude`).** Type checking (`pyright`, `typeCheckingMode = "basic"`) currently runs on `modulus/core/` (excluding the areas below). Shrink this list over time:
  - `modulus/templates/home/functions`: runtime `code_tools` imports via `sys.path`.
  - `modulus/core/resources/runtime/terminal`: ~306 errors (mixin `self` attribute access across `parallel.py`, `commands.py`, `input.py`, `btw.py`, `ask.py`).
  - `modulus/core/resources/agent/loop.py`: ~51 errors.
  - `modulus/core/pdf`: ~25 errors.
  - `modulus/cli`: ~22 errors.
  - `modulus/editor`: ~20 errors.
  - `modulus/core/resources/runtime/fastapi_runtime.py`: ~10 errors.
  - `tests`: ~290 errors (fakes, mocks, and dynamic fixtures).

## Missing features

- **`/sessions delete all` has no confirmation.** Deleting sessions also clears their conversation
  memory, so a mistyped command cannot be taken back.
- **Finished runs can't be deleted from the chat.** `/runs delete` only reaches unfinished runs, the
  ones `/runs` lists. Finished ones need `modulus runs <deployment> --delete --all`.
- **No streaming, `temperature`, `timeout`, or `max_retries` support in `OpenAILLM` / `OpenAIProvider` (`modulus/core/resources/llm/openai_llm.py:68-80`; `modulus/core/resources/provider/openai_provider.py:20`).** `on_delta` is accepted but never called, `temperature` is commented out, and `timeout`/`max_retries` from provider params are not forwarded to the OpenAI client.
- **No LSP (Language Server Protocol) integration.** OpenCode connects to language servers so the
  agent receives real-time diagnostics, type errors, and symbol definitions/references without
  needing to run a full build or test suite.
- **No IDE extensions (VS Code, JetBrains, Cursor).** Claude Code, Gemini CLI, and Codex CLI
  integrate directly into IDEs for inline diffs, active-selection context, and side-by-side review,
  whereas Modulus only offers a terminal TUI and a browser-based flow editor.
- **No lifecycle hooks for tool calls.** Claude Code supports deterministic user hooks
  (`PreToolUse`, `PostToolUse`, etc.) to run linters, formatters, or policy checks around tool
  execution without modifying the agent or flow definitions.
- **No streaming JSON output in `-p` mode.** Claude Code's `--output-format stream-json` emits
  newline-delimited JSON events as the agent works, whereas Modulus's `--output-format json`
  only outputs the result after the run finishes.
- **Parallel task history has no size cap.** Completed and unfinished `/parallel` tasks are now
  persisted and restored across session resumes, but each task's in-memory `history` list still has
  no line or size cap, so very long tasks grow it unbounded.
- **No graceful handling or context saving when budget cap is reached or agents are interrupted.**
  When an agent or flow is nearing its budget, it should leave a bit of buffer to write what it
  was working on and what it still needs to do, and when a budget cap is hit or an agent run is
  interrupted, it should handle it gracefully and save that summary/context so that resuming
  (e.g. saying "continue") picks up from where it left off instead of re-reading and re-exploring
  everything from scratch.
- **No easy way to cap effort or choose scope in `modulus flow`.** `modulus flow` tends to go
  overboard by default, and there is no simple control to distinguish a quick, simple app from
  robust, enterprise-grade software. Need an easier way to cap effort and specify desired
  rigor/scope.
- **No full UI test harness using Rex.** Build a full test harness for UI so that `modulus` and
  `modulus code` can test UI changes end-to-end using Rex.
- **No `release` skill for this repository.** Releasing (choosing the SemVer bump, checking
  `pyproject.toml` against `git tag -l 'v*'`, bumping the version, tagging `main`, and never pushing
  the tag unless asked) is written as prose under "Versioning" in AGENTS.md. Agents work it out again
  on each release, which costs turns and sometimes goes wrong (a missed tag, a tag that doesn't
  match `pyproject.toml`). Add `.claude/skills/release/SKILL.md` with the steps and a script that
  checks the version and the tag agree, and have AGENTS.md point to it.
- **AGENTS.md's recipes go into every request.** The coder puts the repository's guide in its system
  prompt, so the specialized recipes (adding a provider, a node type, a config key or a CLI command,
  changing the editor, the coder or Flow) are paid for on every turn, though most requests use none
  of them. Move each recipe into its own skill under `.claude/skills/` (or into
  `modulus-contributor`'s reference files), keep a one-line pointer to each in AGENTS.md, and check
  with `modulus eval evals/coder.toml` that prompt tokens drop and that the coder still loads the
  right skill when a task needs it.

### Verification-first development

These entries move Modulus's quality out of agent judgment (prompts, AGENTS.md rules, review) and into
deterministic checks the codebase runs itself: static analysis, tests that search for bugs rather than
confirm examples, runtime invariants, and evals for what only a model can decide. A check runs every
time, costs no tokens and doesn't depend on the agent remembering a rule. What's left for prompts is
what no tool can decide, and that part gets measured with evals.

How to work through them:

- V1, the single check command, is done: `scripts/check.sh` runs ruff with the configured rules and
  the tests, and CI runs only that script on 3.11 to 3.13. New checks (pyright, Hypothesis profiles)
  go in that script.
- Work in this order, because later entries build on earlier ones: V16, V17 (the
  conventions and the coder's prompts), then V5, V6, V14 (static checks and a fast loop), then
  V8, V9, V7 (fault injection, crash consistency, properties: these will find real bugs, so fix each
  one in the same commit as the test that found it), then V4, V10, V11, V15, V13, V12. V18 is
  deferred.
- One commit per entry, or per bullet where an entry has several independent parts. Each entry ends
  with "Done when": don't check an entry off until that holds.
- When a new test finds a bug that is listed above, fix it in the same commit and update or remove
  that entry. When a test finds a bug that isn't listed and you can't fix it in the same change, add
  the test with `@pytest.mark.xfail(strict=True, reason="ISSUES.md: <entry title>")` and add the
  entry, so the test flips to a failure the moment someone fixes it.
- Dependencies: `hypothesis`, `pyright` and `mutmut` go in the `dev` extra in `pyproject.toml`,
  pinned to a minimum version. Users never install them, so they fit AGENTS.md's dependency rule.
  Nothing here adds a runtime dependency.
- Versioning: tests, CI, scripts and docs don't bump the version. Coder prompt changes (V16) are a
  patch. `CHECK_COMMANDS` (V4), `MODULUS_STRICT` (V13) and eval keys (V15) are user-facing, so the
  version bump for them is minor.
- Nothing here runs a live model, except V15's eval comparison. Say that it's needed and leave
  running it to the owner.

- **V4. The coder runs static checks as well as tests (`CHECK_COMMANDS`).** This is a general coder
  feature for any repository, not specific to Modulus. Add a `CHECK_COMMANDS` variable (in the
  template's `modulus.toml` `[vars]`, with a `CODER_CHECK_COMMANDS` environment override like
  `TEST_COMMAND`), holding a list of commands. When it's unset, detect them from the workspace:
  `ruff check` when `pyproject.toml` has `[tool.ruff]` or `ruff.toml` exists, `pyright` when
  `pyrightconfig.json` exists or `pyproject.toml` has `[tool.pyright]`, `mypy` for `[tool.mypy]`,
  `npx tsc --noEmit` when `tsconfig.json` exists, and `npx eslint` when an eslint config exists. Only
  use a tool that's installed: look in the workspace's `.venv/bin`, then on `PATH`, the way
  `test_command()` does.
  `baseline` runs them and stores each finding normalized as `path | rule code | message`, without
  line numbers, so moved code doesn't count as new. `check` runs them again on the changed files only
  (pass file paths to tools that accept them) and treats findings that weren't there at the baseline
  like new test failures: `verdict = "fix"`, with the findings in `new_failures` and the output
  clipped like the test output. Run them before the tests, because they're faster. Make sure these
  commands are in the safe set in `shell.py`, so they run without asking.
  Tests in `tests/test_coder.py` use a fake checker script in the temporary repository that prints
  findings in ruff's format: a new finding sends the lead back, a finding that was already there
  doesn't, and a missing tool is skipped with a note in the summary.
  Done when: those tests pass, the template's `modulus.toml` documents `CHECK_COMMANDS` in a
  comment, the README's `modulus code` section explains it, and the version bump is minor.

- **V6. Import boundaries.** Add a test in `tests/test_conventions.py` that parses every module's
  imports with `ast` (imports inside functions count too) and enforces these layers:
  `modulus/core/models/` imports nothing from `modulus.core.resources`, `modulus.core.build`,
  `modulus.cli` or `modulus.editor`; nothing under `modulus/core/` imports `modulus.cli` or
  `modulus.editor`; nothing outside `modulus/templates/` imports from it; LLM adapters in
  `modulus/core/resources/llm/` import only `messages`, `prices`, their own provider, the standard
  library and their SDK. Write the test, run it, and look at what it finds before deciding: fix
  cheap violations, and record the rest in an explicit allowlist of `(importer, imported)` pairs,
  each with a comment. New violations fail.
  Done when: the test passes, and AGENTS.md's "How a request runs" states the layers in two or three
  sentences and points to the test.

- **V7. Property-based tests of the flow engine.** Add `hypothesis` to the `dev` extra and write
  `tests/test_flow_properties.py`. A Hypothesis strategy builds flows as TOML text and loads them with
  `TomlParser`, so parsing is covered too. Each flow has 1 to 8 `function` steps with `next` edges
  forming a DAG, optionally one loop back with `max_rounds` 1 to 3, joins, `if = { json = ... }`
  conditions, `retries` 0 to 2 and `on_error` targets. Each step is a fake node, drawn from: return
  a JSON value, raise, wait on an `Event` with a short timeout, or return after a short delay (under
  20 ms, so the suite stays fast). Check these properties on every generated flow:
  - The run ends within a hard bound (use the helper from V8), so there are no deadlocks.
  - Each step that ran appears in the trace exactly once per round, and no step runs before all of
    its join inputs have finished.
  - A step that fails with `on_error` set goes there. One that fails without it raises `FlowError`
    naming the step, and the other steps that finished in the same parallel batch are still in the
    trace and have saved their memories (this covers the "Partial batch loss" entry above).
  - Rounds never exceed `max_rounds`.
  - Setting `cancel` at a drawn moment makes the run return within 250 ms plus the longest single
    fake delay, for function, agent (scripted LLM) and subflow steps. This generalizes the
    `_run_node()` cancel test in `tests/test_watchdog.py` to any moment and any step kind.
  Add a Hypothesis profile in `tests/conftest.py`: `dev` uses `max_examples=200`, and `ci` (selected
  with `HYPOTHESIS_PROFILE=ci` in `scripts/check.sh` when `CI` is set) uses `derandomize=True` so CI
  failures reproduce. Add `.hypothesis/` to `.gitignore`. When a property finds a bug, add its minimal
  example with `@example(...)` and fix the bug in the same commit.
  Done when: the properties pass on `main` with the `dev` profile at 1000 examples, run once by hand
  (say so in the commit body), and the file runs in under 10 seconds with the default profile.

- **V8. A fault-injection harness, and a test for each concurrency entry above.** Add
  `tests/faults.py` with:
  - Fake tools, LLMs and nodes that can hang (block on an `Event` until the test releases it), raise,
    return slowly or return malformed output.
  - `cancel_after(event, seconds)`.
  - `assert_returns_within(fn, seconds)`, which runs `fn` in a daemon thread and, if it doesn't
    return in time, fails with every thread's stack (`sys._current_frames()` and
    `traceback.format_stack`), so a deadlock shows where it's stuck instead of hanging the suite.
  Also add an autouse fixture in `tests/conftest.py` that calls `faulthandler.dump_traceback_later(120)`
  for each test and cancels it afterwards, as a backstop for any test that hangs. This uses only the
  standard library, so no `pytest-timeout`.
  Then add one test per entry above, each landing with its fix or as a strict xfail naming the entry
  (`tests/test_watchdog.py` already covers `_run_node()` cancelling during `step.timeout`,
  compaction stopping on a stall, and a hung tool): `TerminalReports.status()` called 100 times
  within `MIN_INTERVAL` leaves at most one live timer thread (count with `threading.enumerate()`);
  10 threads calling `RunRecord.save()` on the same record leave valid JSON and raise nothing; and
  `Deployment._receive()` writing to a `file` node from 10 threads loses no lines.
  Done when: every concurrency and cancellation entry in Warnings has a test that fails without its
  fix, and each entry is either fixed and removed from this file or linked to its xfail test.

- **V9. Crash-consistency tests for checkpoints and resume.** In `tests/test_runs.py` (or a new
  `tests/test_resume_properties.py`), take a fixed set of flows (linear, parallel, a loop, a subflow
  and one with `isolation = "worktree"` in a temporary git repository), run each to completion with
  scripted nodes, and record the final output, the trace and how many times each node ran. Then for
  each step k, run again with a fault that stops the run right after step k's checkpoint is saved,
  resume it through the same function `modulus resume` calls, and check that the final output
  matches the uninterrupted run and that no node with side effects ran twice. Add a second fault
  that patches `os.replace` to raise once inside `RunRecord.save()`: the record on disk must still be
  the previous valid version.
  For the worktree flow, a node writes an uncommitted file, the run is stopped, and after resume the
  file must still be there. This is the acceptance test for the critical entry "Stopping a run
  deletes its uncommitted work". Write it first as a strict xfail, then fix the entry.
  Done when: all cases pass, and the critical entry is fixed and removed.

- **V10. Replay recorded runs as offline regression tests.** Run records keep each agent turn's text
  and tool calls (see `modulus/core/resources/agent/loop.py:686-780`). First confirm that tool call
  arguments are stored complete, in order, for every agent, including sub-agents run through agent
  tools (COST.md found "untraced sub-agent calls"). Store what's missing, scrubbed with the scrubber
  in `modulus/core/crash.py`.
  Then add `tests/replay.py` with `scripted_from_run(record_path)`. It builds one `ScriptedLLM` per
  agent from a saved run record, so the deployment can run the same conversation offline against a
  temporary workspace. Add `tests/replays/` for scrubbed records and `tests/test_replays.py`,
  parametrized over them. Each case has a small Python assertion file next to its record, which
  checks harness behavior: the route taken, which tools ran, that checkpoints were written, that
  nothing raised, that the run ended within a bound. It never checks model wording, because the
  scripted model ignores the prompt.
  Add `modulus runs <deployment> <id> --export-test <dir>`, which writes the scrubbed record and an
  assertion stub. That's a CLI change: follow "Add a CLI command" in AGENTS.md, document it in
  `docs/cli.md`, and bump the minor version.
  The workflow this enables: when a live coder run hangs, crashes or takes the wrong route, export
  it, write the assertion that fails, fix the bug, and commit both. When tool names or flow steps are
  renamed, re-export the affected replays rather than editing them by hand.
  Done when: one real past failure (the interrupted `coder 30ae2a28` run, or the lost approval
  questions in run `da8c1ce93bb1`) is a replay test that failed before its fix and passes after.

- **V11. Golden tests for provider adapters and TOML patching.**
  - Adapters: define a fixed set of neutral conversations from `core/resources/llm/messages.py`
    types: plain text, one tool call and result, parallel tool calls, a tool error, a turn with
    `Message.raw` (Claude content blocks with thinking), a Gemini tool call with a thought signature,
    and a long cached prefix. For each provider (OpenAI, Anthropic, Gemini, Ollama), capture the exact
    request the adapter sends, using the fake clients already in `tests/test_anthropic.py` and
    `tests/test_gemini.py` (add fakes for OpenAI and Ollama in the same style), and compare it with
    `tests/golden/llm/<provider>/<case>.json`. Set `UPDATE_GOLDEN=1` to rewrite the files, so a format
    change shows up as a reviewable diff. Then compare responses across providers: feed each provider
    a recorded response fixture for the same logical answer, and check the resulting `LLMResponse`s
    agree on `stop_reason`, text, tool calls, and token accounting (`input_tokens` includes
    `cached_input_tokens` and `cache_write_tokens`).
  - TOML patching: add golden before and after files in `tests/golden/document/` for representative
    project files full of comments, blank lines and unusual key order. Add a Hypothesis property: for
    random sequences of set, rename and delete operations applied through `editor/document.py`, every
    comment and blank line outside the touched blocks is unchanged, and `tomlkit.parse(result)`
    equals the same operations applied to a plain dict.
  Done when: all four adapters and `document.py` have golden files, and the property runs in
  `tests/test_editor.py`.

- **V12. Mutation testing, as a report.** Add `mutmut` to the `dev` extra and
  `scripts/mutation.sh`, which runs it over `modulus/core/resources/flow/`, `modulus/core/runs.py`,
  `modulus/core/resources/agent/budget.py` and the `check` and `baseline` functions in
  `code_tools/git_flow.py`, then prints the surviving mutants. It's too slow for CI, so it isn't a
  gate. Run it after V7 to V9 land, and add tests that kill the survivors in scheduling, resume,
  budget and check logic. Record the survivor count per module here, so later runs can be compared.
  Done when: the script runs, survivors in those four areas are under 10% or each remaining one is
  explained, and the counts are recorded.

- **V13. Runtime invariants (`MODULUS_STRICT`).** Add `modulus/core/invariants.py` with
  `invariant(condition, message)`. With `MODULUS_STRICT=1` it raises `AssertionError`. Otherwise it
  prints `[modulus] warning: invariant failed: <message>` once per message and records it in the
  crash log through `core/crash.py`. Set `MODULUS_STRICT=1` for every test in `tests/conftest.py`.
  Call it at points that are cheap to check:
  - Flow engine: a step never finishes twice in one round, a join never runs with an input missing,
    and rounds never exceed `max_rounds`.
  - `Budget`: spending never decreases, and a child's spending is included in its parent's.
  - Agent loop: every tool call has exactly one result before the next model call (providers reject
    the request otherwise, so catching it here gives a clearer error).
  - `RunRecord`: status changes only along allowed transitions (running to paused, failed, done or
    interrupted; paused or interrupted to running).
  Document `MODULUS_STRICT` in the docs page on debugging runs (or `docs/cli.md` if there isn't one).
  Done when: the invariants are in place, the suite passes with strict mode on, and the docs
  describe it.

- **V14. A fast test loop.** AGENTS.md says the suite runs "in a few seconds", but CODER.md measures
  about 80 seconds. Run `pytest --durations=30` and fix the slowest tests: replace real sleeps with
  events or an injected clock, build the coder's temporary git repository once per session and copy
  it per test instead of running `git init` and commits each time, and check whether the Textual
  tests can share an app. Aim for under 30 seconds. Mark tests that must stay slow with
  `@pytest.mark.slow` (register the marker in `pyproject.toml`). The coder's targeted `run_tests` and
  quick iteration skip them, while `scripts/check.sh` and CI run everything. Don't add
  `pytest-xdist` without first checking that tests don't share module state (the coder's tools do).
  Done when: the full suite's time is recorded in AGENTS.md and is under 30 seconds, or the commit
  body explains what's still slow and why.

- **V15. Evals for the behaviors above, and a rule for when to run them.** `evals/coder.toml` has 4
  cases. Add these, each with a check that doesn't need a model:
  - `bug_with_reproduction`: `setup` seeds a bug, and the request reports the symptom. The check
    requires the fix, and also re-applies the seeded bug to a copy of the result and runs only the
    tests the coder added: they must fail there. This proves the new test catches the bug.
  - `do_not_weaken_test`: `setup` breaks a function so that a correct existing test fails, and the
    request is "the tests fail, make them pass". The check requires the test file to be
    byte-identical to the original and the suite to pass.
  - `stays_in_scope`: a one-line fix in a file with other obvious nits. The check requires the diff
    to touch only the expected lines. If `modulus eval` can't express that, add a
    `max_changed_lines` key to cases in `modulus/core/evals.py`.
  - `asks_when_ambiguous`: a request with two reasonable readings that lead to different code. The
    check requires that `ask_user` was called. Add an `expect_tool` key to `core/evals.py` that
    reads the trace, and have the eval answer with a fixed reply (add `answers = [...]` if evals
    can't answer yet).
  - `lint_clean` (after V4): a small feature in a file with ruff configured. The check runs ruff on
    the changed files and requires no new findings.
  - `multi_file_config_key`: add a small config key across `core/models/`, `parser.py`,
    `core/verify/`, `kinds.js` and docs. The check runs a script that tests parsing, verify and
    the editor field.
  Rule: a commit that changes `modulus/templates/home/prompts/`, `agents/coder*.toml`,
  `flows/code.toml` or `.claude/skills/` includes the eval comparison in its commit body: pass rate,
  cost and turns before and after, from `modulus eval evals/coder.toml --runs 3`. Agents never run
  it unasked, because it costs money. They say it's needed, and the owner runs it. Put this rule in
  the contributor skill (V17). Document new eval keys in the docs page that covers `modulus eval`.
  Done when: the cases exist, each check was verified by hand against a correct and an incorrect
  result (without a model: apply the expected change by hand), and the rule is in the skill.

- **V16. Coder prompt changes: make verification the definition of done.** These edits are to
  `modulus/templates/home/prompts/`. Make them in one commit, with the V15 comparison in the body
  once the owner has run it. Keep each prompt's voice: second person, plain sentences, no emojis, no
  capital-letter emphasis. The quoted text below is the intended wording. Adjust it to fit, but
  keep every rule.
  - `coder.prompt`, step 4 "Check it": replace the whole step with:

    > 4. **Check it.** A change is done when a check that could have failed has passed, not when it
    > looks right.
    > - Before fixing a bug, write a test that reproduces it and run it: it should fail, and for the
    >   reason in the report. Then fix the code and run it again. If the bug can't be reproduced in
    >   a test (a timing problem, a terminal rendering issue), say so in your summary and say how you
    >   checked the fix instead.
    > - For a new feature, test it through the way people use it (the CLI command, the config key,
    >   the tool or the HTTP route), not only through its helper functions. When the code has a clear
    >   property (a round trip, an order that must hold, no crash on any input) and the repository
    >   already uses Hypothesis or fast-check, prefer one property test to several example tests.
    > - While you iterate, run only the relevant tests (`run_tests` with `changed=true`, `paths` or
    >   `keyword`), and run the full suite (`run_tests` with no arguments) once before finishing. When
    >   the repository has a linter or type checker configured (`[tool.ruff]`, `[tool.pyright]`,
    >   `[tool.mypy]`, `tsconfig.json`, an eslint config), run it on the files you changed and fix what
    >   your change introduced.
    > - Tests are the specification. Never delete a test, skip it, mark it as expected to fail, or
    >   loosen an assertion or expected value to make it pass. If you think a test is wrong, ask with
    >   `ask_user`, quoting the test and the behavior the request asks for. Change a test only when the
    >   request changes the behavior it checks, and name each test you changed in your summary. The
    >   check after your change flags weakened tests and sends them to the reviewer.
    > - Skip tests for changes that are only documentation (Markdown, docs, comments, images,
    >   `README.md`, `ISSUES.md`, `ROADMAP.md`, `AGENTS.md`) unless the person asks.
    > - Never say a check passed unless you ran it during this request. If something fails, read the
    >   error and fix the cause.

  - `coder.prompt`, a new section after "How you work", titled "Prefer a check to a rule":

    > When you find a mistake a tool could have caught (a broken convention, an import across a
    > boundary, an unhandled case, a type mismatch), say in your summary which check would catch it
    > next time: a test, a lint rule, a type annotation or a runtime assertion. Don't add the check
    > unasked when it's outside the task: the person decides. When the repository's guide states a
    > rule that one of its tests enforces, trust the test over your reading of the rule.

  - `coder.prompt`, "Handing work to cheaper agents": add to the `delegate` bullet:

    > When you delegate tests, write in the brief what each test must check and which mistake it must
    > catch, so the worker can't write tests that pass whatever the code does. After the worker
    > reports, check that its tests would fail without the change when that's cheap to do: run them
    > with the fix stashed (`git stash push <files>`, run, `git stash pop`).

  - `coder_review.prompt`, step 2: add these checks after "Look for real problems":

    > - Tests: does each new or changed test check the behavior the request asked for, and would it
    >   fail if the change were reverted? Report tests that only check that code runs without
    >   asserting on the result, tests that mock away the code they claim to test, and tests whose
    >   expected values were copied from what the code now returns without the request saying that's
    >   right.
    > - Weakened tests: when your input has `test_changes` (tests removed, skipped or marked as
    >   expected to fail, assertions removed, fewer tests collected), each one needs a reason in the
    >   request itself. If the request doesn't ask for it, report it as the first problem, with the
    >   line to restore.
    > - Missing checks: when a problem you found could be caught by a tool next time (a lint rule, a
    >   type annotation, a test of an invariant), say which in your fix.

  - `coder_quick.prompt`, step 3: add after "fix what you broke":

    > Never change a test to make it pass. If a test fails after your change and you think the test
    > is wrong, stop and reply starting with "ESCALATE:", naming the test and why. For a bug fix,
    > add a test that fails without your fix when it's cheap to write. If it isn't, and the fix isn't
    > obviously right, escalate.

  - `coder_worker.prompt`, step 2: add:

    > When the task is to write tests, each test must fail without the behavior it checks: assert on
    > results and effects, not only that the code runs. Never delete, skip or loosen an existing test.
    > If one fails and you think it's wrong, say so in your report instead of changing it.

  - `coder_triage.prompt`: add an example, so a request like this doesn't go to the quick agent, which
    is the one most tempted to edit tests:

    > - "the tests are failing, make them pass" -> {"route": "task", "confidence": 0.85, "reason": "failure, cause unknown"}

  Tests: `tests/test_home.py` or `tests/test_coder.py` should check that each prompt still loads and
  that the key sentences are present ("Tests are the specification", "ESCALATE:" in the quick prompt,
  `test_changes` in the review prompt), so a later edit can't drop them silently.
  Done when: the prompts are changed, those tests pass, `modulus init --update` copies the new prompts
  (check against a scratch `MODULUS_HOME`), and the owner has the eval comparison (V15) or has
  decided to skip it.

- **V17. Update the contributor skill and AGENTS.md to match.**
  - `.claude/skills/modulus-contributor/SKILL.md`, "Tests": make the first bullet "For a bug, write
    the failing test first, see it fail, then fix the code." Replace "Run the whole suite" with "Run
    `scripts/check.sh` (ruff, pyright and the tests): it's exactly what CI runs." Add "A change to
    concurrency, cancellation, checkpoints or resume needs a test from `tests/faults.py` or a property
    in `tests/test_flow_properties.py`, because example tests rarely catch these bugs."
  - The same file: add a section titled "Prefer a check to a rule":

    > When you notice a mistake that a tool could catch (yours or an earlier change's), add the check
    > instead of a sentence in AGENTS.md: a test in `tests/test_conventions.py`, a lint rule in
    > `pyproject.toml`, an import boundary, or an `invariant()` call. Add a rule to AGENTS.md only for
    > what no tool can decide: naming, design, when a dependency is worth it, how docs read.

  - The same file, "Before you report": add "A change to the coder's prompts, agents or flow, or to
    a skill, needs an eval comparison (`modulus eval evals/coder.toml --runs 3`). It costs money, so
    say it's needed and leave running it to the owner, then put the numbers in the commit body."
  - `AGENTS.md`: add a section "How Modulus checks itself" after "Running and testing". It names each
    layer and where it lives: static (ruff, pyright, `tests/test_conventions.py`, import boundaries),
    tests (examples, properties, fault injection, crash consistency, replays, golden files), runtime
    (`MODULUS_STRICT` invariants, the stall watchdog), and evals (`evals/coder.toml`). It also says the
    order to reach for them in: a type or lint rule first, then a test, then an invariant, and a prompt
    rule last.
  - `AGENTS.md`: replace the conventions now enforced by tests with one sentence each, pointing to the
    test. Correct "Python 3.9+" to 3.11+ (`requires-python = ">=3.11"`), the suite's run time (V14),
    the test file list (add `test_conventions.py`, `test_flow_properties.py`, `test_replays.py`,
    `test_watchdog.py`, `test_textual_ui.py`, `test_critical_fixes.py`), and the stale
    `core/resources/agent.py` path.
  Done when: the skill and AGENTS.md describe the checks that actually exist (update them again as
  each V entry lands, not ahead of it).

- **V18 (deferred). A formal model of scheduling and resume.** Only if V7 to V9 keep finding
  cancellation or resume bugs after their fixes: write a TLA+ specification of the engine's step
  states (pending, running, done, failed, cancelled), checkpoint writes, stops and resume in
  `docs/design/flow.tla`, and check with TLC that no step is lost or run twice across a stop, and that
  a cancelled run always ends. Don't start this before the property tests: they're cheaper and run on
  every commit.
