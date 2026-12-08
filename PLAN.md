# Modulus Improvement Plan

This plan tracks remaining end-to-end UI testing and runtime reliability fixes from `ISSUES.md`.

---

## Phase 1: End-to-End UI Test Harness (Rex PTY)

**Problem:** Unit tests cannot catch real terminal emulator reflow, ANSI cursor drift, or keybinding timing bugs.

**Changes:**
- Build a PTY-based UI test harness (leveraging Rex panes / PTY driver) to test live resize (shrink -> expand), `/btw` rendering and dismissal, and `/parallel` view switching against a real terminal grid.

---

## Phase 2: Runtime Reliability & Backlog (`ISSUES.md`)

1. **Cancellation & timeout propagation:**
   - Poll `cancel` in `Flow._run_node()` (`flow/engine.py`) instead of blocking on `worker.join(step.timeout)`.
   - Pass `cancel` and `deadline` into `Agent._compact()` and `_summarize()` (`agent/loop.py`).
2. **Budget & session safety:**
   - Replace hardcoded per-tool-call `$0.75` cap with configurable budget controls.
   - Save conversation context when interrupted or hitting budget limits.
3. **Resource hygiene:**
   - Cap `/parallel` task history (`_parallel_runs`) and clean up `TerminalReports.status()` timers.
