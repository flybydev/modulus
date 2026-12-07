# Issues

Problems found while working on Modulus. Update an entry when it's fixed or changes.

## Critical issues

- **Terminal chat can hang and ignore Ctrl+C.** Observed in a `modulus code` session (run
  `0397976c1a0e`, stuck at `step=baseline` with an empty trace) where Ctrl+C did not interrupt the
  session and the terminal window had to be closed. Needs investigation into raw-mode input /
  `event.cancel` handling in `modulus/core/resources/runtime/terminal.py`.
- **Modulus Code (coder) runs run_tests too much, and should not do so when editing documentation
  only for example. Modulus Code should have a richer understanding of when to run run_tests, so
  the user doesn't wait after every change.


## Warnings

- **Gemini 4 costs are overstated.** The `[prices]` entries for `gemini-4-hydrogen`, `gemini-4-neon`
  and `gemini-4-carbon` in `modulus/templates/home/modulus.toml` have no `cached_input` price, so
  tokens read from Gemini's implicit cache are charged at the full input price. In the coder's runs
  about 83% of input tokens were cache hits, and Modulus reported about $51 for usage Google billed
  at about $32. `max_cost` budgets stop runs early for the same reason. Fix: add the published
  cached input prices once they're confirmed (Vertex billing shows cached input as its own SKU).
- **Publishing to PyPI relies on the `pypi` environment's required reviewer.** The environment has
  no deployment branch or tag policy, and `.github/workflows/publish.yml` also runs on
  `workflow_dispatch`, which skips the tag and version check. Anyone with write access could
  dispatch it from a branch. Removing the reviewer without restricting the environment to `v*`
  tags (which only admins can create) would let them publish.
- **Run traces leave out cache writes.** Each turn in a trace records `input_tokens`,
  `cached_input_tokens` and `output_tokens`, but not `cache_write_tokens`
  (`modulus/core/resources/agent.py`, around line 615). The turn's `cost` does include cache writes,
  but a token breakdown built from traces can't be checked against a Claude bill.

## Missing features

- **`/sessions delete all` has no confirmation.** Deleting sessions also clears their conversation
  memory, so a mistyped command cannot be taken back.
- **Finished runs can't be deleted from the chat.** `/runs delete` only reaches unfinished runs, the
  ones `/runs` lists. Finished ones need `modulus runs <deployment> --delete --all`.
- **No OS-level sandboxing for shell commands.** Claude Code, Gemini CLI, and Codex CLI isolate
  command execution using OS-level sandboxes (Seatbelt on macOS, bubblewrap/Landlock or Docker on
  Linux) to restrict filesystem writes and network access. Modulus relies on interactive approval
  prompts and Ctrl+C process-tree termination.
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
- Parallel task history is kept in memory without a cap and is lost when the chat exits; very long tasks grow it unbounded.
