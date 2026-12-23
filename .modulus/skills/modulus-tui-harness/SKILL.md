---
name: modulus-tui-harness
description: Test and verify the Modulus terminal UI (terminal/, dashboard/, terminal_protocols.py) using fast in-process layers and live Rex terminal panes. Use when building, refactoring, or debugging TUI features, keybindings, resize behavior, or visual output.
---

# Modulus TUI Test Harness

Use a four-layer testing pyramid for Modulus's terminal UI (`terminal/`, `dashboard/` and `terminal_protocols.py` in `modulus/core/resources/runtime/`). Keep most checks in fast, offline pytest layers and reserve live Rex panes for real-terminal verification.

## Test Layers

1. **Plain state tests (fastest, default)**
   - Test state transitions directly without a terminal: paste collapsing, queued message editing/reordering, `/btw`, `/parallel`, `/dashboard` state, `/` autocomplete, cursor/history, subagent view switching.
   - Add tests to the matching file: `tests/test_terminal_*.py`, `test_textual_ui.py` or `test_dashboard.py`, with the helpers in `tests/tui_helpers.py`.
2. **Render snapshot tests**
   - Render components to a fixed-width Rich `Console(width=80, force_terminal=True, record=True)` (or `no_color=True` for plain text assertions).
   - Pin or normalize flaky inputs: timestamps, elapsed durations, spinner frames, and terminal width.
3. **Virtual-terminal / PTY tests**
   - Use `pyte` or a PTY when testing raw ANSI sequences, cursor movement, alternate screen switching, or OSC 7501 / OSC 7577 protocols.
4. **Live Rex pane tests (end-to-end visual & interactive)**
   - Use when verifying real terminal rendering, dynamic resize, interactive keystrokes, or `/dashboard` layout inside Rex.

## Running a Live Rex Pane Check

When running inside Rex, use the built-in Rex tools (or `rex` CLI equivalents):

1. **Launch**: `open_terminal(command="...", direction="right", label="tui-test", keep_open=True)` (CLI: `rex split`).
2. **Drive input**: `send_terminal(block="tui-test", text="...", enter=True)` or `send_terminal(block="tui-test", key="ctrl-c")` (CLI: `rex send` / `rex send-key`).
3. **Wait / settle**: `wait_terminal(block="tui-test", timeout=30)` for commands that exit, or poll `read_terminal(block="tui-test")` until expected text appears (CLI: `rex wait` / `rex capture`).
4. **Capture & inspect**: `read_terminal(block="tui-test")` to inspect the visible screen and scrollback for layout glitches, overlapping logs, or broken borders.
5. **Clean up**: Always call `close_terminal(block="tui-test")` when finished so stray panes aren't left open.

## Python Helper

A small helper module lives at `{skill_dir}/rex_harness.py`:

- `render_plain(renderable, width=80, color=False)` — deterministic in-process Rich snapshot rendering at a fixed width.
- `diff_frames(before, after)` — unified diff between two captured frames.
- `RexPane` — thin CLI wrapper (`launch`, `send`, `send_key`, `capture`, `wait_for_text`, `close`) for scripted Rex pane checks.

## Checklist Before Finishing a TUI Change

- [ ] State logic is covered by offline unit tests in the matching `tests/test_terminal_*.py`, `test_textual_ui.py` or `test_dashboard.py`.
- [ ] Terminal size is treated as an input (tested at narrow e.g. 60 cols and wide e.g. 120 cols).
- [ ] Terminal setup and teardown (raw mode, alternate screen, cursor visibility, OSC status) restore cleanly on exit and on exception.
- [ ] Background logs and warnings do not corrupt the active screen.
- [ ] Run `.venv/bin/python -m pytest -q tests/test_terminal_*.py tests/test_textual_ui.py tests/test_dashboard.py tests/test_ui_contract.py`.
