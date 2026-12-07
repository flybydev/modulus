# Issues

Problems found while working on Modulus. Update an entry when it's fixed or changes.

## Critical issues

*(None currently.)*

## Warnings

- **Publishing to PyPI relies on the `pypi` environment's required reviewer.** The environment has
  no deployment branch or tag policy, and `.github/workflows/publish.yml` also runs on
  `workflow_dispatch`, which skips the tag and version check. Anyone with write access could
  dispatch it from a branch. Removing the reviewer without restricting the environment to `v*`
  tags (which only admins can create) would let them publish.
- **Run traces leave out cache writes.** Each turn in a trace records `input_tokens`,
  `cached_input_tokens` and `output_tokens`, but not `cache_write_tokens`
  (`modulus/core/resources/agent.py`, around line 615). The turn's `cost` does include cache writes,
  but a token breakdown built from traces can't be checked against a Claude bill.
- **Hardcoded per-tool-call budget cap ($0.75) and limited budget customization.** Some tool calls
  max out at $0.75 even when the session and run budgets are set much higher. Budget limits need
  more robust handling and customization options exposed through Modulus code rather than relying on
  hardcoded per-call caps.

## Missing features

- **`/sessions delete all` has no confirmation.** Deleting sessions also clears their conversation
  memory, so a mistyped command cannot be taken back.
- **Finished runs can't be deleted from the chat.** `/runs delete` only reaches unfinished runs, the
  ones `/runs` lists. Finished ones need `modulus runs <deployment> --delete --all`.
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
