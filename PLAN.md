# Modulus Improvement Plan

This plan prioritizes terminal UI robustness and architecture (decoupling UI state from execution/data, fixing terminal resize glitches, and improving `/btw` and view switching), followed by end-to-end UI testing and runtime reliability fixes tracked in `ISSUES.md`.

---

## Phase 1: Terminal Resize Robustness (No Text Duplication)

**Problem:** Shrinking and re-expanding the terminal during a live session leaves duplicated ghost text and broken layout. Inline `Rich.Live(screen=False)` relies on relative cursor-up math (`_handle_live_resize`) that desynchronizes when wrapped lines reflow or when the live region exceeds the terminal height.

**Changes:**
1. **Height-bounded live rendering (`terminal/activity.py`, `terminal/chat.py`):**
   - Bound the inline `Live` region to the current terminal height (`console.height`) so Rich never renders more lines than fit on screen (which breaks cursor-up erasure on resize).
   - Use `vertical_overflow="crop"` on inline `Live` views where appropriate so overflow never pushes lines into scrollback mid-turn.
2. **Reflow-safe resize handling (`terminal/formatting.py`, `terminal/chat.py`, `terminal/parallel.py`, `dashboard/loop.py`):**
   - Improve `_handle_live_resize` to clear conservatively and reset Rich's `_live_render._shape` cleanly on every `SIGWINCH` or `(width, height)` change, handling both shrink and shrink-then-expand transitions without leaving ghost lines.
   - Ensure every width- and height-dependent calculation reads `console.size` dynamically on each render pass.
3. **Tests (`tests/test_terminal_input.py` / `tests/test_terminal_resize.py`):**
   - Add deterministic unit tests for shrink, expand, and shrink-then-expand sequences verifying cursor-clear sequences, shape resets, and bounded render heights.

---

## Phase 2: Decouple UI View State from Data & Execution

**Problem:** `TerminalChat` mixes execution state (`_parallel_runs`, `_btw_seq`, worker threads) with UI view state (`_btw_panel`, `_viewing_parallel`, `_selected_parallel`, `_selected_queued`, `_in_watch`). This causes view-switching glitches between main agent and `/parallel` task views, and leaves `/btw` cramped in a hardcoded 6-line panel with fragile `Esc` dismissal.

**Changes:**
1. **Dedicated `TerminalViewState` (`terminal/view_state.py`):**
   - Extract UI-only state (active view, selected/viewed parallel task ID, `/btw` panel state & scroll/expansion, selected queued message, `in_watch` flag) into a thread-safe `TerminalViewState` model.
   - Keep execution/data (task records, background workers, session history) separate from view selection so switching views never mutates or drops underlying task data.
2. **Improved `/btw` UI (`terminal/btw.py`, `terminal/activity.py`, `terminal/input.py`):**
   - Replace the hardcoded 6-line truncation cap with height-adaptive rendering based on `console.height`, with clean wrapping and a clear dismissal hint (`Esc`).
   - Make `Esc` dismissal predictable and unambiguous (dismissing `/btw` cleanly without getting blocked by stale selection state).
3. **Clean agent/task view switching (`terminal/parallel.py`, `terminal/chat.py`, `terminal/activity.py`):**
   - Route all view transitions (`main` <-> `parallel` task view, `/btw` overlay) through `TerminalViewState` methods.
   - Guarantee clean teardown/reset of transient view flags when a live watch loop exits.
4. **Tests (`tests/test_terminal_btw.py`, `tests/test_terminal_parallel.py`, `tests/test_terminal_input.py`):**
   - Cover `TerminalViewState` transitions, height-adaptive `/btw` rendering, `Esc` dismissal priority, and switching between main and parallel views without losing data.

---

## Phase 3: End-to-End UI Test Harness (Rex PTY)

**Problem:** Unit tests cannot catch real terminal emulator reflow, ANSI cursor drift, or keybinding timing bugs.

**Changes:**
- Build a PTY-based UI test harness (leveraging Rex panes / PTY driver) to test live resize (shrink -> expand), `/btw` rendering and dismissal, and `/parallel` view switching against a real terminal grid.

---

## Phase 4: Runtime Reliability & Backlog (`ISSUES.md`)

1. **Fix flaky parallel worktree test (`tests/test_agent_tools.py`):**
   - Make `test_worktree_isolation_runs_in_parallel_and_returns_patches` deterministic under concurrent execution (avoid racing on a shared sequential `ScriptedLLM` queue).
2. **Cancellation & timeout propagation:**
   - Poll `cancel` in `Flow._run_node()` (`flow/engine.py`) instead of blocking on `worker.join(step.timeout)`.
   - Pass `cancel` and `deadline` into `Agent._compact()` and `_summarize()` (`agent/loop.py`).
3. **Budget & session safety:**
   - Replace hardcoded per-tool-call `$0.75` cap with configurable budget controls.
   - Save conversation context when interrupted or hitting budget limits.
4. **Resource hygiene:**
   - Cap `/parallel` task history (`_parallel_runs`) and clean up `TerminalReports.status()` timers.
