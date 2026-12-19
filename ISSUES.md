# Issues

Problems found while working on Modulus. Update an entry when it's fixed or changes.

## Critical issues

(None currently.)

## Warnings

- **`examples/supply-chain` dangerous goods labels are only verified against FedEx's sandbox.** The request in
  `dg_detail` (`examples/supply-chain/functions/shipping.py`) was found by probing the sandbox's validation, because
  FedEx's public docs don't give the fields for a standalone UN3480 (see its README). The sandbox accepts it and returns
  a label and a dangerous goods declaration, but production hasn't been tried, Ground needs the Hazardous Materials entries from Ship Manager. The pickup request
  (`schedule_pickup`) follows FedEx's docs but was never accepted by the sandbox, whose Pickup API answered 403 for the
  project's credentials, so its fields are untested against FedEx.
- **`tests/test_skills.py::test_code_add_skill_asks_approval_and_becomes_immediately_loadable` and
  `tests/test_crash.py::test_code_now_and_read_crash_log` fail when their file runs alone** (`No module named 'code_tools'`), also at the committed code: it relies on a `sys.path` entry an earlier test
  in the full suite adds. Import what it needs itself.
- **`test_pick_session_reprompts_on_invalid_input` is flaky in the full suite.** It failed once in a full
  `scripts/check.sh` run during cost iteration 5 and passed when rerun, alone and in the full suite. Find the
  shared state or timing it depends on.

- **After the lead stops at `max_cost`, `flows/code.toml` still runs two more `lead` and `check` rounds that can do nothing.** When `lead` hits the flow's `max_cost` in round 1, `check` fails and routes back to `lead` until `max_rounds = 3` is exhausted, even though the budget is already spent and `lead` immediately stops on each extra round.

- **`scripts/check.sh` doesn't find the main checkout's `.venv` in a flow worktree.** Worktrees
  don't copy the ignored `.venv`, and the script only looks for `.venv/bin/python` in the current
  folder, so it falls back to `python` on `PATH` and fails (exit 127) unless `PATH` and
  `VIRTUAL_ENV` point at the origin checkout's `.venv`. The coder's own `run_tests` and static
  checks already look there (`code_tools/git_flow.py`); the script should too, for example through
  `git rev-parse --git-common-dir`.

- **The lead calls `merge_to_origin` inside its own step, making flow review advisory only.** In
  the `code` flow, the lead merges its branch into `main` before the `check` and `review` steps
  run, so those steps inspect a change that is already on `main` rather than gating the merge.
  It broke `main` twice on 2026-12-11. The first time, two clean merges each added `hooks = true`
  to `code_worker.toml`, leaving a duplicate TOML key. The second time, a `ruff --fix` after the
  last test run removed re-exports that `shell.py` imports. Both times the full suite failed on
  `main` before any check step ran, and in the second case the `v0.20.0` tag had already been
  placed on the broken commit. `merge_to_origin` now checks the merged tree when `main` has moved
  (`52d3c65`, `8cad078`), which caught neither case.

- **`--profile` doesn't apply to a session restored with `--continue`.** After
  `modulus --continue --profile claude`, `/profile` reports "Active profile: claude", but requests
  in the restored session still call the `[vars]` models (seen on 2026-12-11: a request used
  `gemini-4-neon` and failed on an expired gcloud login). Running `/profile claude` inside the
  session fixes it, so the startup path sets the active name without rebuilding the agents.

- **`max_changed_lines` in evals only counts uncommitted changes.** `_changed_lines` in
  `modulus/core/evals.py` diffs against `HEAD`. The code agent now commits and merges its own work,
  so after a run the count is 0 and the limit always passes. Count against the case's
  "eval setup" commit (or the clone's starting commit when there is no setup). Checks that diff
  against `HEAD` in an eval have the same problem.

- **The terminal chat's task list hides tasks waiting for approval.** The list shows five tasks
  and then "... and N more". When finished tasks fill those rows, a task that needs approval is
  out of view, and its question shows only when that task is focused. On 2026-12-11, five tasks
  sat waiting for about 40 minutes. Tasks that need approval should always be listed, ahead of
  finished ones.

- **Long requests can spend the whole turn budget reading.** Two phases on 2026-12-11
  (checkpoints and `/rewind`, interactive attach) used all 81 turns exploring the code and
  ended with a plan but no changes. A rerun given that plan finished the work. The lead could
  write its plan to the run (or hand off) once reading passes a share of its turns, so a
  follow-up starts from the plan instead of from nothing.

- **`/budget off` only falls back to the flow `max_cost`, so it cannot remove a flow budget.** In
  `modulus/core/resources/runtime/terminal/commands.py:353` (`budget_command`), `/budget off` sets
  `self.request_limit = None`, and `modulus/core/resources/runtime/terminal/chat.py:257-270`
  (`_limit`) sets `event.max_cost = self.request_limit`. When `event.max_cost` is `None`, the flow
  engine falls back to the flow's own `max_cost` setting instead of removing the limit. Fix:
  `/budget off` should pass an explicit no-limit value (for example `float("inf")`) that overrides
  the flow's `max_cost`.

- **PyPI publishing has no human approval; it relies on tag rules.** The `pypi` environment has no
  required reviewer and deploys only from `v*` tags, and the "Release tags" ruleset lets only admins
  create, move or delete `v*` tags. Keep both: dropping either lets anyone with write access publish
  (for example through `workflow_dispatch` in `.github/workflows/publish.yml`, which skips the tag
  and version check when run from a branch).
- **Run traces leave out cache writes.** Each turn in a trace records `input_tokens`,
  `cached_input_tokens` and `output_tokens`, but not `cache_write_tokens`
  (`modulus/core/resources/agent/loop.py:777`). The turn's `cost` does include cache writes,
  but a token breakdown built from traces can't be checked against a Claude bill.
- **The worker and reviewer agents stop at $0.75, whatever the session's budget.** Delegated tasks
  and reviews end at $0.75 even when the session and run budgets are set much higher, because
  `max_cost = 0.75` is fixed in `modulus/templates/home/agents/code_worker.toml` and
  `code_review.toml`, with no `[vars]` entry or environment override. Budget limits need more
  robust handling and customization options exposed through `modulus`.
- **`AgentTool._run_in_worktree()` silently falls back to the main workspace (`modulus/core/resources/agent/subagent.py:118-119`).** If `git rev-parse --show-toplevel` fails, it runs the sub-agent in the main workspace instead of raising an error, bypassing `isolation = "worktree"`.
- **`SessionLocks._locks` never evicts old entries (`modulus/core/resources/deployment.py`).** Every conversation id adds a lock that stays for the life of the deployment.
- **Ollama client socket leaks (`modulus/core/resources/provider/ollama_provider.py`; `modulus/core/resources/llm/ollama_llm.py`).** `list_models()` creates a new `ollama.Client` with a timeout on every call and never closes it, and `OllamaLLM.chat()` does the same when `timeout` is set without `cancel` (`get_client` makes a client of its own for any timeout, but `chat` only closes it when `cancel` is given).
- **`OpenAIProvider` passes empty string `api_key` (`modulus/core/resources/provider/openai_provider.py:20`).** Unlike `AnthropicProvider` (`self.api_key or None`), `OpenAIProvider` passes `""` directly to `OpenAI(...)` when an env var is empty.
- **`embed_batch([])` sends empty requests (`modulus/core/resources/embedding/openai_embedding.py:24-29`, `gemini_embedding.py:20-25`, `ollama_embedding.py:20-25`).** Empty text lists are not short-circuited and are sent to providers, which reject them with 400 errors.
- **Unhandled malformed JSON/input in runtime and editor routes (`modulus/core/resources/runtime/fastapi_runtime.py:387`; `modulus/editor/server.py:314-317, 371`; `modulus/editor/document.py:184-185`).** `add_to_memory` raises 500 on invalid or non-object JSON; `Project.rename()` does not check if the source exists; `Project.create(..., copy=...)` does not validate `copy` or check existence; `to_item()` does not catch `tomlkit` `ParseError` on invalid `$toml` values.
- **Shared memory scoping (`modulus/core/build.py:29, 177, 196`).** `_shared_conversations` is a process-global dict not scoped by project root.
- **Document reading edge cases (`modulus/core/documents.py:52, 77-80`).** `read_pages()` reads files with `path.read_bytes()` without a size limit, and `_pdf_pages()` on macOS does not convert `TimeoutExpired` or `JSONDecodeError` into `DocumentError`.
- **Tool validation and schema edge cases (`modulus/core/resources/tool.py:132-136, 263-268`).** `_validate()` does not retry `"3.14"` as `float` when `allowed` is `["integer", "number"]`, and `type_to_schema` for `tuple[T1, T2]` only inspects `args[0]`.
- **Flow worktrees and branches pile up.** Every run with `isolation = "worktree"` creates a
  `modulus/<flow>-<hex>` branch and a worktree in the system temp folder. Stopped and failed runs
  now keep theirs on purpose so resume can reuse them (`_flow_worktree` in
  `modulus/core/worktree.py`), and a run that is killed never cleans up, but nothing sweeps up later.
  Merged branches also survive because `merge_flow_branch` deletes with `git branch -d` and ignores
  the result. That fails while another worktree still has the branch checked out, and the person
  isn't told. Fix: when a flow
  starts, sweep up after earlier runs.
  Remove worktrees whose run is no longer alive and that have no uncommitted changes (`git worktree
  prune` for missing folders), and delete `modulus/*` branches with no commits beyond the origin
  branch. Never remove a worktree with uncommitted changes. Commit them to its branch, or report it.
  Report a failed `branch -d` in `merge_to_origin`'s result. Add a `modulus runs clean` command
  (or `/runs clean`) that lists leftover branches and worktrees and removes them after
  confirmation. Record the run ID and PID in each worktree, so a sweep can tell a live run from a
  dead one and doesn't delete the worktree of a session that is still running.
- **`/resume` in a task restored by `--continue` never ends its reply.** Seen on 0.16.2: after
  `modulus --continue`, `/resume 1` in task #1 resumed an `ask` run that finished about a minute
  later (its run record is `done` with the answer), but the answer was never printed and the task's
  spinner kept counting "Working" for over 15 minutes with frozen token counts, while the task list
  showed the task as done. Ctrl+C clears it. Likely the resume path in a restored task doesn't go
  through `run_request`'s task state and output handling.
- **Transcript text selection relies on Textual internals.** `_SelectableRichLog` in
  `modulus/core/resources/runtime/terminal/textual_app.py` overrides `RichLog._render_line` and uses
  `_line_cache`, `_start_line` and `Strip._segments`, which a Textual upgrade can change without
  notice. Pin Textual's version range or keep a test that drag-selects and copies.
- **Pyright excludes (`pyproject.toml` `[tool.pyright].exclude`).** Type checking (`pyright`, `typeCheckingMode = "basic"`) currently runs on `modulus/core/` (excluding the areas below). Shrink this list over time:
  - `modulus/templates/home/functions`: runtime `code_tools` imports via `sys.path`.
  - `modulus/core/resources/runtime/terminal`: ~306 errors (mixin `self` attribute access across `task_runner.py`, `commands.py`, `input.py`, `btw.py`, `ask.py`).
  - `modulus/core/resources/agent/loop.py`: ~51 errors.
  - `modulus/core/pdf`: ~25 errors.
  - `modulus/cli`: ~22 errors.
  - `modulus/editor`: ~20 errors.
  - `modulus/core/resources/runtime/fastapi_runtime.py`: ~10 errors.
  - `tests`: ~290 errors (fakes, mocks, and dynamic fixtures).

## Missing features

- **The token counter jumps instead of climbing.** The status line's "↑ sent" and "↓ written" totals
  update only when a model call finishes, because they come from the provider's usage report
  (`turn_done` in `modulus/core/resources/agent/loop.py`, read by
  `modulus/core/resources/runtime/terminal/activity.py`). Replies do stream (`on_delta`), but the
  counter ignores the stream, so it sits still and then jumps by 1k, 10k or more. "Sent" is a whole
  prompt sent at once, so it can only be shown earlier (the request's size is known when it goes
  out), not climb. "Written" could climb live from the streamed text, estimated at about four
  characters per token, then corrected to the provider's exact number when the call ends.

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
- **No streaming JSON output in `-p` mode.** Claude Code's `--output-format stream-json` emits
  newline-delimited JSON events as the agent works, whereas Modulus's `--output-format json`
  only outputs the result after the run finishes.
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
- **No full UI test harness using Rex.** Build a full test harness for UI so that `modulus`
  can test UI changes end-to-end using Rex.
- **No interactive `/budget` UI in `modulus` for budget settings.** `/budget` with no
  parameters should bring up a more robust, easier-to-use UI to view and control each individual
  agent, flow, and tool budget.
- **No `release` skill for this repository.** Releasing (choosing the SemVer bump, checking
  `pyproject.toml` against `git tag -l 'v*'`, bumping the version, tagging `main`, and never pushing
  the tag unless asked) is written as prose under "Versioning" in AGENTS.md. Agents work it out again
  on each release, which costs turns and sometimes goes wrong (a missed tag, a tag that doesn't
  match `pyproject.toml`). Add `.claude/skills/release/SKILL.md` with the steps and a script that
  checks the version and the tag agree, and have AGENTS.md point to it.

