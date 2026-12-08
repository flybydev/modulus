# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import threading
import time
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Tuple

from rich.console import Console, Group
from rich.padding import Padding
from rich.panel import Panel
from rich.rule import Rule
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from modulus.core.resources.llm.prices import money
from modulus.core.resources.runtime.terminal.formatting import (
    ACCENT,
    DONE,
    LIVE_LINES,
    NEW_FILE_LINES,
    NODE,
    TOOL,
    _format_live_line,
    _match_slash_commands,
    _segments_to_text,
    append_log,
    clip,
    diff_lines,
    duration,
    short_args,
    shorten_home,
    tokens,
    without_route,
)
from modulus.core.resources.runtime.terminal.state import (
    Running,
    _flush_partial,
    _parallel_outcome_parts,
)
from modulus.core.resources.runtime.terminal_protocols import TerminalReports

class Activity:
    """
    Prints a request's progress events (see Flow.run) as they arrive, and renders the status line
    below them (it's the renderable of a rich Live). Events come from the thread running the request.
    """

    def __init__(self, console: Console, show_thinking: bool = True, reports: Optional[TerminalReports] = None,
                 input_box: Optional[Callable[[], Tuple[str, List[str]]]] = None, capture: bool = False):
        self.console = console
        self.show_thinking = show_thinking
        # The terminal's tab status (OSC 7501), kept up to date with what's running
        self.reports = reports
        # Optional (draft, queued) supplier so the input box stays visible while a reply is running
        self.input_box = input_box
        # When True, _emit captures Rich renderables in self.printed instead of printing to console
        self.capture = capture
        self.printed: List[Any] = []
        # Not on screen (a log file): each step gets the time it started, to follow a long run
        self.timestamps = not console.is_terminal
        self.running: List[Running] = []
        # The request's top-level steps so far, for the line of steps above the status: [name, "running" |
        # "done" | "error"]
        self.trail: List[List[str]] = []
        self.started = time.monotonic()
        self.steps = 0
        self.output_tokens = 0
        # Prompt tokens of every model call: each call sends the conversation so far, so this is most of the cost
        self.input_tokens = 0
        # Dollars by agent, for /cost
        self.cost_by_agent: Dict[str, float] = {}
        # Dollars the request's model calls cost so far, for models with known prices
        self.cost = 0.0
        self.stopping = False
        self.view_index: Optional[int] = None
        self.lock = threading.RLock()
        # One spinner for the whole request: it animates by how long ago it was first drawn
        self.spinner = Spinner("dots", style=ACCENT)
        # The status as last drawn, shown when it can't be drawn afresh (see __rich__)
        self._frame = Text("")
        # Main-agent prints buffered while a parallel task view is active
        self._buffered_prints: List[Any] = []
        # Prints collected during on_event while holding self.lock, flushed after releasing it
        self._pending_emits: Optional[List[Tuple[Any, ...]]] = None

    def _is_viewing_parallel(self) -> bool:
        if self.input_box is None:
            return False
        box = self.input_box()
        meta = box[3] if len(box) > 3 and isinstance(box[3], dict) else {}
        vp = meta.get("viewing_parallel")
        if vp is None:
            return False
        return any(p.get("id") == vp for p in (meta.get("parallel") or ()))

    def _emit(self, *args) -> None:
        if self.capture:
            if not args:
                self.printed.append(Text(""))
            elif len(args) == 1:
                self.printed.append(args[0])
            else:
                self.printed.append(Group(*args))
            return
        if self._pending_emits is not None:
            self._pending_emits.append(args)
            return
        if self._is_viewing_parallel():
            with self.lock:
                self._buffered_prints.append(args)
            return
        self.console.print(*args)

    def flush_buffered(self) -> None:
        """Print any main-agent output buffered while viewing a parallel task."""
        with self.lock:
            if not self._buffered_prints:
                return
            pending = self._buffered_prints
            self._buffered_prints = []
        for args in pending:
            self.console.print(*args)

    def cycle_agent(self, delta: int = 1) -> bool:
        """Switch which running subagent is shown in the live view."""
        with self.lock:
            if len(self.running) <= 1:
                self.view_index = None
                return False
            cur = self.view_index if (self.view_index is not None and 0 <= self.view_index < len(self.running)) else len(self.running) - 1
            self.view_index = (cur + delta) % len(self.running)
            return True

    # ---------- printing ----------

    def _print(self, depth: int, *parts, style: Optional[str] = None) -> None:
        text = Text.assemble(*parts, style=style or "")
        self._emit(Padding(text, (0, 0, 0, depth * 2)))

    def _find(self, e: Dict[str, Any]) -> Optional[Running]:
        for state in reversed(self.running):
            if state.step == e.get("step") and state.flow == e.get("flow"):
                return state
        return None

    def _thoughts(self, state: Running) -> None:
        """Print what the model thought since the last time: in full, or how long it took."""
        if not state.thinking.strip():
            state.thinking, state.think_started = "", None
            return
        secs = state.think_secs if state.think_secs is not None else time.monotonic() - (state.think_started or time.monotonic())
        label = f"✻ Thought for {duration(secs)}" if secs >= 1 else "✻ Thought briefly"
        if self.show_thinking:
            self._print(state.depth + 1, (label, f"{ACCENT} italic"))
            self._emit(Padding(Text(state.thinking.strip(), style="dim italic"), (0, 0, 0, state.depth * 2 + 4)))
        else:
            self._print(state.depth + 1, (label, "dim italic"), (" (/thinking to see it)", "dim"))
        state.thinking, state.think_started, state.think_secs = "", None, None

    def on_event(self, e: Dict[str, Any]) -> None:
        pending: List[Tuple[Any, ...]] = []
        status_doing: Optional[str] = None
        with self.lock:
            prev_pending = self._pending_emits
            self._pending_emits = pending
            try:
                handler = getattr(self, "_on_" + str(e.get("event")), None)
                if handler is not None:
                    handler(e)
                if self.reports is not None and e.get("event") in ("step", "tool", "tool_done", "step_done"):
                    state = self.running[-1] if self.running else None
                    if state is not None:
                        status_doing = f"{state.name} is calling {state.tool}" if state.tool else f"{state.name} is working"
            finally:
                self._pending_emits = prev_pending
        if pending:
            if self._is_viewing_parallel():
                with self.lock:
                    self._buffered_prints.extend(pending)
            else:
                for args in pending:
                    self.console.print(*args)
        if status_doing is not None and self.reports is not None:
            self.reports.status("working", status_doing)

    def _on_interject(self, e):
        text = str(e.get("text") or "").strip()
        if text:
            self._print(0, ("❯ ", f"bold {ACCENT}"), (clip(text.replace("\n", " "), max(self.console.width - 6, 10)), "bold"))

    def _on_step(self, e):
        depth = e.get("depth", 0)
        is_agent = bool(e.get("agent"))
        name = e.get("agent") or e.get("step")
        state = Running(e.get("flow"), e.get("step"), name, is_agent, depth, time.monotonic())
        self.running.append(state)
        self.steps += 1
        details = []
        if is_agent and e.get("step") != e.get("agent"):
            details.append(f"as {e['step']}")
        if e.get("subflow"):
            details.append(f"runs flow {e['subflow']}")
        elif not is_agent:
            details.append(str(e.get("type")))
        if (e.get("round") or 1) > 1:
            details.append(f"round {e['round']}")
        if depth == 0:
            # A little air between the request's steps
            if self.trail:
                self._emit()
            self.trail.append([e.get("step") or name, "running"])
        when = time.strftime("%H:%M:%S ") if self.timestamps else ""
        color = ACCENT if is_agent else NODE
        self._print(depth, (when, "dim"), ("⏺ ", color), (name, f"bold {color}" if is_agent else "bold"),
                    ("  " + " · ".join(details) if details else "", "dim"))

    def _on_resumed(self, e):
        waiting = ", ".join(e.get("pending") or []) or "the end"
        self._print(e.get("depth", 0), ("↻ ", ACCENT), (f"{e.get('flow')}", "bold"),
                    (f"  carrying on: {e.get('done', 0)} step{'' if e.get('done') == 1 else 's'} done before, next {waiting}", "dim"))

    def _on_delta(self, e):
        state = self._find(e)
        if state is None:
            return
        if e.get("kind") == "thinking":
            if state.think_started is None:
                state.think_started = time.monotonic()
            state.thinking += e.get("text", "")
        else:
            if state.think_started is not None and state.think_secs is None:
                state.think_secs = time.monotonic() - state.think_started
            state.text += e.get("text", "")

    def _on_turn(self, e):
        state = self._find(e)
        if state is not None:
            state.turn, state.max_turns, state.text = e.get("turn", 0), e.get("max", 0), ""

    def _on_turn_done(self, e):
        # Every call counts toward the totals, also one whose step isn't on screen
        self.output_tokens += e.get("output_tokens") or 0
        self.input_tokens += e.get("input_tokens") or 0
        self.cost += e.get("cost") or 0
        if e.get("cost"):
            who = str(e.get("agent") or e.get("step") or "?")
            self.cost_by_agent[who] = self.cost_by_agent.get(who, 0.0) + e["cost"]
        state = self._find(e)
        if state is None:
            return
        state.context_used = e.get("input_tokens") or state.context_used
        state.output_tokens += e.get("output_tokens") or 0
        state.cost += e.get("cost") or 0
        self._thoughts(state)
        text = str(e.get("text") or "").strip()
        if text:
            # What the model wrote next to its tool calls: its reasoning, for models that don't think out loud
            self._emit()
            self._print(state.depth + 1, ("• ", "dim"), (text, ""))
            self._emit()
            state.text = ""

    def _on_tool(self, e):
        state = self._find(e)
        depth = state.depth if state else e.get("depth", 0)
        args = short_args(e.get("arguments", ""), max(20, self.console.width - (depth + 1) * 2 - len(str(e.get("name"))) - 6))
        if state is not None:
            self._thoughts(state)
            state.tool, state.tool_args, state.tool_started, state.log = e.get("name"), args, time.monotonic(), None
        self._print(depth + 1, ("⏺ ", TOOL), (str(e.get("name")), "bold"), ("(", "dim"), (args, ""), (")", "dim"))

    def _on_tool_done(self, e):
        state = self._find(e)
        depth = state.depth if state else e.get("depth", 0)
        if state is not None:
            state.tool, state.tool_args, state.tool_started, state.log = None, "", None, None
        result = str(e.get("result") or "").strip()
        lines = result.splitlines()
        if e.get("diff") and not e.get("is_error"):
            self._print_diff(depth, lines[0] if lines else "Changed", e["diff"])
            return
        more = f"  … +{len(lines) - 1} lines" if len(lines) > 1 else ""
        room = max(20, self.console.width - (depth + 2) * 2 - 3 - len(more))
        first = clip(lines[0], room) if lines else "(nothing)"
        style = "red" if e.get("is_error") else "dim"
        self._print(depth + 2, ("⎿  ", "dim"), (first, style), (more, "dim"))

    def _print_diff(self, depth: int, said: str, diff: str) -> None:
        """A change a tool made: what it said, how many lines it added and removed, and the lines themselves."""
        width = max(20, self.console.width - (depth + 2) * 2)
        rows, added, removed = diff_lines(diff, width)
        parts = [("⎿  ", "dim"), (clip(said.rstrip(":"), width - 16), "")]
        counts = ([(f"+{added}", DONE)] if added else []) + ([(f"-{removed}", "red")] if removed else [])
        for n, (text, style) in enumerate(counts):
            parts += [("  " if n == 0 else " ", ""), (text, f"bold {style}")]
        self._print(depth + 2, *parts)
        for row in rows:
            self._emit(Padding(row, (0, 0, 0, (depth + 2) * 2 + 1)))

    def _on_warning(self, e):
        self._print(e.get("depth", 0) + 1, ("⚠ " + str(e.get("text")), "yellow"))

    def _on_retry(self, e):
        self._print(e.get("depth", 0) + 1, (f"↻ {clip(e.get('error', ''), 100)}: trying again "
                                            f"(attempt {e.get('attempt')}, in {e.get('delay', 0):g}s)", "yellow"))

    def _on_log(self, e):
        state = self._find(e)
        if state is not None:
            state.log = e.get("text")

    def _on_step_done(self, e):
        state = self._find(e)
        depth = state.depth if state else e.get("depth", 0)
        if state is not None:
            self._thoughts(state)
            self.running.remove(state)
        if depth == 0:
            for item in reversed(self.trail):
                if item[0] == e.get("step") and item[1] == "running":
                    item[1] = "error" if e.get("error") else "done"
                    break
        route = e.get("route")
        targets = e.get("next") or []
        if e.get("error"):
            where = " → ended the flow" if e.get("exit") else (f" → {', '.join(targets)}" if targets else "")
            summary = [("✕ " + clip(e["error"], 120) + where, "red")]
        elif route:
            to = "done" if route.get("to") == "@exit" else route.get("to")
            label = route.get("label", "")
            summary = [("→ ", "dim"), (label, f"bold {ACCENT}")] if label == to else \
                [(label, f"bold {ACCENT}"), (" → ", "dim"), (to, "bold")]
        elif e.get("exit"):
            summary = [("done", DONE)]
        elif targets:
            summary = [("→ ", "dim"), (", ".join(targets), "bold")]
        else:
            summary = [("answered", DONE)]
        extra = [duration(e.get("elapsed", 0))]
        if state is not None and state.output_tokens:
            extra.append(f"{tokens(state.output_tokens)} tokens")
        # With what agents it handed tasks to cost (the step_done of an agent tool says), else its own calls
        if e.get("cost") or (state is not None and state.cost):
            extra.append(money(e.get("cost") or state.cost))
        if e.get("dropped"):
            extra.append("max_rounds reached")
        self._print(depth + 1, ("⎿  ", "dim"), *summary, ("  " + " · ".join(extra), "dim"))
        # What a node step produced, in a line: "kept 15 facts", "GATE: PASS"
        if state is not None and not state.is_agent and not e.get("error") and e.get("preview"):
            first = next((l.strip() for l in str(e["preview"]).splitlines() if l.strip()), "")
            if first:
                self._print(depth + 2, (clip(first, 110), "dim"))
        # A step whose answer goes on to another step: the start of that answer, for following along
        passed_on = targets or (route and route.get("to") != "@exit")
        if state is not None and state.is_agent and passed_on and without_route(state.text):
            preview = without_route(state.text).splitlines()[0]
            self._print(depth + 2, (clip(preview, 110), "dim italic"))

    # ---------- the status line ----------

    def _trail(self) -> Optional[Text]:
        """The request's steps so far, done and running: `rules ✓ › triage ✓ › lead ●`."""
        if len(self.trail) < 2:
            return None
        shown = self.trail[-7:]
        line = Text("  … › " if len(self.trail) > 7 else "  ", style="dim")
        for n, (name, status) in enumerate(shown):
            if n:
                line.append(" › ", style="dim")
            mark, style = {"done": (" ✓", DONE), "error": (" ✕", "red")}.get(status, (" ●", ACCENT))
            line.append(name, style="bold" if status == "running" else "dim")
            line.append(mark, style=style)
        return line

    def _doing(self, state: Optional[Running]) -> Text:
        """What's happening now, in words, with how long it's been going on."""
        now = time.monotonic()
        if self.stopping:
            return Text("Stopping", style=f"bold {ACCENT}")
        if state is None:
            return Text("Working", style=f"bold {ACCENT}")
        # Each part with its own style: a Text made with a style passes it on to everything added after
        line = Text()
        line.append(state.name, style=f"bold {ACCENT if state.is_agent else NODE}")
        if state.tool:
            line.append(" is running ", style=ACCENT)
            line.append(state.tool, style=f"bold {TOOL}")
            if state.tool_args:
                line.append(f" {clip(state.tool_args, 40)}")
            line.append(f"  {duration(now - (state.tool_started or now))}", style="dim")
        elif not state.is_agent:
            line.append(" is running", style=ACCENT)
            line.append(f"  {duration(now - state.started)}", style="dim")
        elif state.text and not state.thinking[-1:]:
            line.append(" is writing its answer", style=ACCENT)
        elif state.think_started is not None:
            line.append(" is thinking", style=ACCENT)
            line.append(f"  {duration(now - state.think_started)}", style="dim")
        else:
            line.append(" is waiting for its model", style=ACCENT)
            line.append(f"  {duration(now - state.started)}", style="dim")
        if state.log:
            # The latest output of a long command or test run, so it's clear it's getting somewhere
            append_log(line, state.log, max(self.console.width - 6, 10))
        return line

    def __rich__(self):
        # Never wait for the lock here. A thread printing an event holds it, and its print waits for the screen,
        # which is busy drawing this: waiting would deadlock the chat. That frame shows the last status instead,
        # and the next refresh, a tenth of a second later, draws a fresh one
        if not self.lock.acquire(blocking=False):
            return self._frame
        try:
            self._frame = self._render()
            return self._frame
        finally:
            self.lock.release()

    def _render_main_content(self) -> List[Any]:
        """Render the main agent (or selected subagent) content pane."""
        if self.running:
            active_idx = self.view_index if (self.view_index is not None and 0 <= self.view_index < len(self.running)) else len(self.running) - 1
            state = self.running[active_idx]
        else:
            active_idx = 0
            state = None
        parts: List[Any] = []
        if len(self.running) > 1:
            bar = Text("  agents (↓ switch): ", style="dim")
            for idx, r in enumerate(self.running):
                if idx > 0:
                    bar.append("  ", style="dim")
                label = f"{idx + 1}: {r.name}"
                if idx == active_idx:
                    bar.append(f"[{label}]", style=f"bold {ACCENT}")
                else:
                    bar.append(label, style="dim")
            parts.append(bar)
        if state is not None:
            live_text = without_route(state.text) or (state.thinking if self.show_thinking or not state.text else "")
            tail = [line for line in live_text.strip().splitlines() if line.strip()][-LIVE_LINES:]
            if tail:
                style = "dim italic" if not state.text else "dim"
                w = max(self.console.width - 8, 10)
                formatted = Text()
                for idx, t in enumerate(tail):
                    if idx > 0:
                        formatted.append("\n")
                    formatted.append_text(_format_live_line(clip(t, w), style))
                parts.append(Padding(formatted, (0, 0, 0, state.depth * 2 + 2)))
        trail = self._trail()
        if trail is not None:
            parts.append(Text(""))
            parts.append(trail)
        details = [duration(time.monotonic() - self.started)]
        if state is not None and state.turn > 1:
            details.append(f"turn {state.turn}/{state.max_turns}")
        # The running agent's context (its last prompt), then what every call so far sent and wrote:
        # each call sends the whole conversation again, so what's sent adds up much faster than the context
        if state is not None and state.context_used:
            details.append(f"context {tokens(state.context_used)}")
        if self.input_tokens:
            details.append(f"↑ {tokens(self.input_tokens)} sent")
        if self.output_tokens:
            details.append(f"↓ {tokens(self.output_tokens)}")
        if self.cost:
            details.append(money(self.cost))
        details.append("ctrl+c to stop")
        doing = self._doing(state)
        doing.append(f"\n  {' · '.join(details)}", style="dim")
        self.spinner.update(text=doing)
        parts.append(self.spinner)
        return parts

    def _render_parallel_parts(self, viewed_task: Dict[str, Any]) -> Tuple[List[Any], List[Any]]:
        """Split a parallel task's view into scrollable body parts and pinned bottom parts."""
        body: List[Any] = []
        pinned: List[Any] = []
        p_prompt = (viewed_task.get("prompt") or "").strip()
        if p_prompt:
            body.append(Text.assemble(("> ", "bold"), (p_prompt, "")))
            body.append(Text(""))
        p_status = viewed_task.get("status", "running")
        p_elapsed = duration(float(viewed_task.get("elapsed", 0.0)))
        p_activity = viewed_task.get("activity")
        if isinstance(p_activity, Activity):
            with p_activity.lock:
                printed = list(p_activity.printed)
                live_parts = p_activity._render_main_content() if p_status == "running" else []
            body.extend(printed)
            if p_status == "running":
                pinned.extend(live_parts)
            else:
                body.extend(_parallel_outcome_parts(viewed_task, p_activity))
            return body, pinned
        p_history = viewed_task.get("history") or []
        if p_status == "done" and (viewed_task.get("result") or "").strip():
            body.extend(_parallel_outcome_parts(viewed_task, None))
            return body, pinned
        for ln in p_history:
            if ln.startswith("> "):
                body.append(Text(ln, style="dim"))
            else:
                body.append(Text(ln))
        if p_status == "running":
            p_doing = viewed_task.get("doing") or "running"
            p_details = [p_elapsed]
            if viewed_task.get("input_tokens"):
                p_details.append(f"↑ {tokens(int(viewed_task['input_tokens']))} sent")
            if viewed_task.get("output_tokens"):
                p_details.append(f"↓ {tokens(int(viewed_task['output_tokens']))}")
            if viewed_task.get("cost"):
                p_details.append(money(float(viewed_task["cost"])))
            pinned.append(Text(""))
            pinned.append(Text.assemble(
                ("● ", "cyan"),
                (p_doing, ""),
                (f"  · {' · '.join(p_details)}", "dim"),
            ))
        else:
            body.extend(_parallel_outcome_parts(viewed_task, None))
        return body, pinned

    def _render_parallel_content(self, viewed_task: Dict[str, Any]) -> List[Any]:
        """Render a parallel task's content pane (same UI chrome sits below it)."""
        body, pinned = self._render_parallel_parts(viewed_task)
        return body + pinned

    def _render_input_chrome(self, box, viewed_task: Optional[Dict[str, Any]]) -> List[Any]:
        """Render the shared input box, queued messages, hints, parallel tasks list, and btw panel."""
        parts: List[Any] = []
        draft, queued = box[0], box[1]
        selected = box[2] if len(box) > 2 else None
        meta = box[3] if len(box) > 3 and isinstance(box[3], dict) else {}
        cursor = max(0, min(int(meta.get("cursor", len(draft))), len(draft)))
        slash_idx = int(meta.get("slash_idx", 0))
        slash_dismissed = bool(meta.get("slash_dismissed", False))
        history_pos = meta.get("history_pos")
        btw = meta.get("btw")
        parallel = meta.get("parallel") or []
        selected_parallel = meta.get("selected_parallel")
        viewing_parallel = meta.get("viewing_parallel")
        if selected is not None and not (0 <= selected < len(queued)):
            selected = None
        start = 0 if selected is None or len(queued) <= 3 else max(0, min(selected - 1, len(queued) - 3))
        end = min(len(queued), start + 3)
        if start > 0:
            parts.append(Text(f"  … {start} earlier queued", style="dim"))
        for idx in range(start, end):
            msg = queued[idx]
            clipped = clip(msg.replace("\n", " "), max(self.console.width - 12, 10))
            if idx == selected:
                parts.append(Text.assemble(("▸ queued: ", f"bold {ACCENT}"), (clipped, "")))
            else:
                parts.append(Text.assemble(("  queued: ", "dim bold"), (clipped, "dim")))
        if end < len(queued):
            parts.append(Text(f"  … and {len(queued) - end} more queued", style="dim"))
        if history_pos is not None:
            parts.append(Rule(title=f"History {history_pos[0]}/{history_pos[1]}", style="dim"))
        else:
            parts.append(Rule(style="dim"))
        prompt_label = (f"edit [{selected + 1}/{len(queued)}]> ", f"bold {ACCENT}") if selected is not None else ("> ", "bold")
        if cursor < len(draft):
            parts.append(Text.assemble(prompt_label, (draft[:cursor], ""), (draft[cursor], "reverse"), (draft[cursor + 1:], "")))
        else:
            parts.append(Text.assemble(prompt_label, (draft, ""), ("█", "dim")))
        parts.append(Rule(style="dim"))
        if selected is None and not slash_dismissed and draft.startswith("/") and " " not in draft:
            matches = _match_slash_commands(draft)
            if matches:
                sel_m = slash_idx % len(matches)
                w_desc = max(self.console.width - 28, 10)
                for m_idx, (cmd, desc, ms, me) in enumerate(matches[:6]):
                    row = Text()
                    if m_idx == sel_m:
                        row.append("  ▸ ", style=f"bold {ACCENT}")
                    else:
                        row.append("    ", style="dim")
                    if ms > 0:
                        row.append(cmd[:ms], style="")
                    if me > ms:
                        row.append(cmd[ms:me], style="bold")
                    if me < len(cmd):
                        row.append(cmd[me:], style="")
                    if desc:
                        row.append("  " + clip(desc, w_desc), style="dim")
                    parts.append(row)
        if selected is not None:
            hint = "  enter saves · ↑/↓ select · ctrl/alt+↑/↓ reorder · esc cancel"
        elif selected_parallel is not None:
            hint = "  ↑/↓ select task · enter view · x stop · d dismiss · esc back"
        elif viewed_task is not None:
            hint = "  viewing parallel task · ←/→ switch · ↓ select tasks · esc return to main"
        elif queued:
            hint = "  enter queues message · ↑/↓ edit queued · ctrl+o sends now · ctrl+c stops"
        elif parallel:
            hint = "  enter queues message · ↓ parallel tasks · ctrl+o sends now · ctrl+c stops"
        else:
            hint = "  enter queues message · ctrl+o sends now · ctrl+c stops reply"
        parts.append(Text(clip(hint, max(self.console.width, 10)), style="dim"))
        if parallel:
            parts.append(Text("  parallel tasks:", style="dim"))
            sel_pos = next((i for i, t in enumerate(parallel) if t.get("id") == selected_parallel), None)
            p_start = 0 if sel_pos is None or len(parallel) <= 5 else max(0, min(sel_pos - 2, len(parallel) - 5))
            p_end = min(len(parallel), p_start + 5)
            if p_start > 0:
                parts.append(Text(f"    … {p_start} earlier", style="dim"))
            w_p = max(self.console.width - 36, 10)
            for t in parallel[p_start:p_end]:
                tid = t.get("id")
                t_status = t.get("status", "running")
                t_elapsed = duration(float(t.get("elapsed", 0.0)))
                glyph = "●" if t_status == "running" else ("✓" if t_status == "done" else "✕")
                g_style = "cyan" if t_status == "running" else ("green" if t_status == "done" else "red")
                is_sel = tid == selected_parallel
                is_view = tid == viewing_parallel
                row = Text()
                row.append("  ▸ " if is_sel else "    ", style=f"bold {ACCENT}" if is_sel else "dim")
                row.append(f"{glyph} ", style=g_style)
                row.append(f"#{tid} ", style=f"bold {ACCENT}" if is_sel else "bold")
                t_doing = f" · {t['doing']}" if t_status == "running" and t.get("doing") else ""
                row.append(f"[{t_status} {t_elapsed}{t_doing}] ", style=g_style)
                row.append(clip(t.get("prompt", "").replace("\n", " "), w_p), style="" if is_sel else "dim")
                if is_view:
                    row.append(" [viewing]", style=f"bold {ACCENT}")
                parts.append(row)
            if p_end < len(parallel):
                parts.append(Text(f"    … and {len(parallel) - p_end} more", style="dim"))
        if btw:
            status = btw.get("status", "running")
            border = "cyan" if status == "running" else ("green" if status == "done" else "red")
            q_title = clip(btw.get("question", ""), max(self.console.width - 24, 10))
            opts_full = self.console.options.update(width=self.console.width)
            fixed_chrome_rows = len(self.console.render_lines(Group(*parts), opts_full, pad=False)) if parts else 0
            min_body_rows = 3
            max_lines = max(2, min(20, self.console.height - fixed_chrome_rows - min_body_rows - 2))
            if status == "running":
                title = f"[btw] {q_title} (running)"
                panel_body: Any = Text("Thinking…", style="dim")
            else:
                elapsed_s = duration(float(btw.get("elapsed", 0.0)))
                title = f"[btw] {q_title} ({elapsed_s})"
                raw_ans = (btw.get("answer") or "").strip() or ("(no output)" if status == "done" else "failed")
                w_body = max(self.console.width - 6, 20)
                wrapped_lines = self.console.render_lines(
                    Text(raw_ans),
                    self.console.options.update(width=w_body),
                    pad=False,
                )
                if len(wrapped_lines) > max_lines:
                    omitted = len(wrapped_lines) - (max_lines - 1)
                    body_renderables: List[Any] = [_segments_to_text(ln) for ln in wrapped_lines[:max_lines - 1]]
                    body_renderables.append(Text(f"… ({omitted} more lines)", style="dim"))
                else:
                    body_renderables = [_segments_to_text(ln) for ln in wrapped_lines]
                panel_body = Group(*body_renderables) if body_renderables else Text("")
            parts.append(Panel(
                panel_body,
                title=title,
                subtitle="esc to dismiss",
                border_style=border,
                padding=(0, 1),
            ))
        return parts

    def _fit_to_height(self, body_parts: List[Any], bottom_parts: List[Any]) -> Group:
        """Render body_parts above bottom_parts, hard-capped to console.height lines."""
        opts = self.console.options.update(width=self.console.width)
        max_h = max(self.console.height, 1)
        bottom_lines = self.console.render_lines(Group(*bottom_parts), opts, pad=False) if bottom_parts else []
        if len(bottom_lines) >= max_h:
            # Hard-cap to console.height even if chrome alone reaches or exceeds terminal height
            return Group(*(_segments_to_text(ln) for ln in bottom_lines[-max_h:]))
        avail = max_h - len(bottom_lines)
        body_lines = self.console.render_lines(Group(*body_parts), opts, pad=False) if body_parts else []
        if len(body_lines) > avail:
            if avail > 1:
                omitted = len(body_lines) - (avail - 1)
                clipped: List[Any] = [Text(f"  … {omitted} earlier lines", style="dim")]
                clipped.extend(_segments_to_text(ln) for ln in body_lines[-(avail - 1):])
            else:
                clipped = [_segments_to_text(body_lines[-1])]
            return Group(*(clipped + bottom_parts))
        return Group(*(body_parts + bottom_parts))

    def _render(self):
        """Render the active view's content pane above the shared input chrome."""
        box = self.input_box() if self.input_box is not None else None
        viewed_task = None
        if box is not None:
            meta = box[3] if len(box) > 3 and isinstance(box[3], dict) else {}
            parallel = meta.get("parallel") or []
            viewing_parallel = meta.get("viewing_parallel")
            if viewing_parallel is not None:
                viewed_task = next((t for t in parallel if t.get("id") == viewing_parallel), None)
        if viewed_task is not None:
            body_parts, pinned_parts = self._render_parallel_parts(viewed_task)
            chrome_parts = self._render_input_chrome(box, viewed_task) if box is not None else []
            return self._fit_to_height(body_parts, pinned_parts + chrome_parts)
        body_parts = self._render_main_content()
        chrome_parts = self._render_input_chrome(box, viewed_task) if box is not None else []
        if not chrome_parts:
            return Group(*body_parts)
        return self._fit_to_height(body_parts, chrome_parts)
