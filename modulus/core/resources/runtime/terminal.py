# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The terminal chat: what `modulus run` shows for a deployment with a terminal node.

Each message goes in through the terminal node, like a chat page's. What the flows do is printed as
it happens: each step (⏺), the tools its agent calls and what they returned (⎿), its thinking
("✻ Thought for 4s"), and where its answer went. Below that, a status line says what's running now.
The reply is shown as Markdown. Ctrl+C stops a reply; /trace shows every step of the last one.

Before each message the deployment is reloaded if its files changed, so edits take effect without
restarting.
"""
import codecs
import json
import math
import os
import queue
import re
import secrets
import signal
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from rich.console import Console, Group
from rich.live import Live
from rich.markdown import Markdown
from rich.padding import Padding
from rich.panel import Panel
from rich.rule import Rule
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from modulus.core.resources.flow import ROUTE_LINE
from modulus.core.resources.human import asking, pick, steering
from modulus.core.resources.llm.prices import money
from modulus.core.resources.runtime.terminal_protocols import TerminalReports, restart_command

# Colors, chosen to read on dark and light terminals alike: agents in the accent, steps without a model in
# blue, tools in green; added and removed lines with their own background (and foreground, so the text stays
# readable whatever the terminal's own colors are)
ACCENT = "#d97757"
NODE = "#5f9ed7"
TOOL = "#5faf5f"
DONE = "#5faf5f"
ADDED = "#e3f7e3 on #1e4d2b"
REMOVED = "#fbe3e3 on #5c2328"
# Lines of a change shown in the chat (the rest is summarized), and of a new file
DIFF_LINES = 40
NEW_FILE_LINES = 12


def _handle_live_resize(live: Any, console: Console, *, screen: bool = False) -> None:
    """Reset Rich Live cursor/screen state on terminal resize so reflowed lines don't leave ghosts."""
    live_render = getattr(live, "_live_render", None)
    shape = getattr(live_render, "_shape", None) if live_render is not None else None
    if screen:
        if getattr(console, "is_terminal", False):
            sys.stdout.write("\x1b[2J\x1b[H")
            sys.stdout.flush()
        if live_render is not None and hasattr(live_render, "_shape"):
            live_render._shape = None
    elif shape is not None and getattr(console, "is_terminal", False):
        old_w, old_h = shape
        new_w = max(getattr(console, "width", 0), 1)
        new_h = max(getattr(console, "height", 1), 1)
        extra = 2 * (math.ceil(old_w / new_w) - 1) if old_w > new_w else 0
        rows_up = min(max(old_h - 1 + extra, 0), max(new_h - 1, 0))
        sys.stdout.write("\r\x1b[2K" + ("\x1b[1A\x1b[2K" * rows_up) + "\x1b[J")
        sys.stdout.flush()
        if hasattr(live_render, "_shape"):
            live_render._shape = None
HELP = [
    ("/new", "start a new conversation (agents with conversation memory forget this one)"),
    ("/compact", "shorten older turns in conversation memory so later turns use fewer tokens"),
    ("/sessions", "list recent conversations in this folder, switch to one (/sessions <number or id>), or /sessions delete <number, id or all>"),
    ("/rename", "name this conversation (/rename <name>), or another one (/sessions rename <number or id> <name>)"),
    ("!command", "run a shell command directly in this folder without a model turn"),
    ("/trace", "every step of the last reply: inputs, tool calls, outputs and routes"),
    ("/runs", "runs that were paused (Ctrl+C), failed, or cut off when modulus stopped (/runs delete <number, id or all> forgets them)"),
    ("/resume", "carry on with the latest of those runs from the step it was on (/resume <id or number> for another)"),
    ("/parallel", "run or manage background tasks: /parallel <prompt>, /parallel #id, /parallel stop #id, /parallel clear (↓ selects below input)"),
    ("/dashboard", "open the fullscreen TUI dashboard (machine stats, models/costs, and navigable tasks/agents)"),
    ("/btw", "ask a quick side question in the background without interrupting or adding to this conversation"),
    ("/thinking", "show the models' thinking in full, or just how long they thought"),
    ("/budget", "what a reply may cost: /budget 5 (dollars per reply), /budget session 20 (for this chat), /budget off"),
    ("/cost", "what this chat has cost so far, by agent"),
    ("/profile", "list or switch [profile.<name>] from modulus.toml (/profile <name>, or /profile default)"),
    ("/undo", "take back the last request: the agents forget it, and files it changed are put back (when the deployment can)"),
    ("/help", "this list"),
    ("/quit", "leave (or Ctrl+D)"),
]
LIVE_LINES = 4      # lines of what the model is writing shown above the status line


def duration(seconds: float) -> str:
    """0s, 59s, 1m 5s, 1h 2m: how long something took, to the second."""
    total = int(round(max(0.0, seconds)))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m {total % 60}s"
    return f"{total // 3600}h {total % 3600 // 60}m"


def clip(text: str, width: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= width else text[:width - 1] + "…"


_LIVE_INLINE_RE = re.compile(r"\*\*([^\n*]+?)\*\*|`([^\n`]+?)`")


def _format_live_line(line: str, base_style: str) -> Text:
    """Format inline **bold** (removing markers, without dim) and `code` spans in a live line."""
    out = Text()
    pos = 0
    for m in _LIVE_INLINE_RE.finditer(line):
        if m.start() > pos:
            out.append(line[pos:m.start()], style=base_style)
        if m.group(1) is not None:
            out.append(m.group(1), style="bold")
        else:
            out.append(m.group(2), style="bold cyan")
        pos = m.end()
    if pos < len(line):
        out.append(line[pos:], style=base_style)
    return out


def _match_slash_commands(prefix: str) -> List[Tuple[str, str, int, int]]:
    """Return (cmd, desc, match_start, match_end) for HELP commands starting with '/'."""
    if not prefix.startswith("/") or " " in prefix:
        return []
    pref_matches: List[Tuple[str, str, int, int]] = []
    sub_matches: List[Tuple[str, str, int, int]] = []
    q = prefix.lower()
    for cmd, desc in HELP:
        if not cmd.startswith("/"):
            continue
        low = cmd.lower()
        if low.startswith(q):
            pref_matches.append((cmd, desc, 0, len(prefix)))
        elif len(q) > 1:
            idx = low.find(q[1:], 1)
            if idx != -1:
                sub_matches.append((cmd, desc, idx, idx + len(q) - 1))
    return pref_matches + sub_matches


PROGRESS_LINE = re.compile(r"^([.sFxEX·•█▓▒░=#-]+)\s+(\[\s*(\d{1,3})%\s*\]|(\d{1,3})%)$")


def append_log(line: Text, log: str, width: int) -> None:
    """Append a command's latest output line; fill progress bars in green proportionally."""
    text = " ".join(str(log).split())
    m = PROGRESS_LINE.match(text)
    if m:
        bar, label = m.group(1), m.group(2)
        pct = min(100, int(m.group(3) or m.group(4)))
        max_bar = max(1, width - len(label) - 1)
        if len(bar) > max_bar:
            bar = bar[:max_bar]
        filled = round(len(bar) * pct / 100)
        line.append("\n  ")
        if filled:
            line.append(bar[:filled], style=DONE)
        if filled < len(bar):
            line.append(bar[filled:], style="dim")
        line.append(f" {label}", style="dim")
        return
    line.append(f"\n  {clip(text, width)}", style="dim italic")


# Arguments that say what a call is about, shown alone like Claude Code's Write(path)
PRIMARY_ARGS = ("path", "file", "filename", "url", "command", "query", "name", "city")
JSON_STRING_FIELD = re.compile(r'"(\w+)"\s*:\s*"((?:[^"\\]|\\.)*)"')


def short_args(arguments: Any, width: int = 90) -> str:
    """A tool call's arguments in one line: its path (or the like) alone, a lone value, or key=value pairs."""
    try:
        value = json.loads(arguments) if isinstance(arguments, str) else arguments
    except ValueError:
        # Cut short on the way here (long file contents): find its fields in the text that arrived
        fields = dict(JSON_STRING_FIELD.findall(str(arguments)))
        value = fields or None
        if value is None:
            return clip(arguments, width)
    if isinstance(value, dict):
        primary = next((value[k] for k in PRIMARY_ARGS if isinstance(value.get(k), str)), None)
        if primary is not None:
            return clip(primary, width) + (", …" if len(value) > 1 else "")
        if len(value) == 1 and isinstance(next(iter(value.values())), (str, int, float)):
            return clip(next(iter(value.values())), width)
        return clip(", ".join(f"{k}={v if isinstance(v, str) else json.dumps(v)}" for k, v in value.items()), width)
    return clip(json.dumps(value), width)


def tokens(n: Optional[int]) -> str:
    n = n or 0
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def shorten_home(path) -> str:
    text, home = str(path), str(Path.home())
    return "~" + text[len(home):] if text == home or text.startswith(home + "/") else text


def without_route(text: str) -> str:
    return ROUTE_LINE.sub("", text or "").strip()


HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def diff_lines(diff: str, width: int, limit: int = DIFF_LINES) -> Tuple[List[Text], int, int]:
    """
    A unified diff as lines to print: each with its line number (the old file's for a removed line, the
    new file's otherwise), a + or -, and a background for changes. Returns the lines (cut at `limit`, with a
    note of the rest), and how many lines were added and removed.
    """
    rows: List[Text] = []
    added = removed = 0
    old = new = 0
    body = [l for l in diff.splitlines() if not l.startswith(("--- ", "+++ "))]
    changes = [l for l in body if not HUNK.match(l)]
    # A new file is all additions: its first lines are enough to see what it is
    created = bool(changes) and all(l.startswith("+") for l in changes)
    cap = NEW_FILE_LINES if created else limit
    shown = 0
    for line in body:
        match = HUNK.match(line)
        if match:
            old, new = int(match.group(1)), int(match.group(2))
            if rows and shown < cap:
                rows.append(Text("     ⋮", style="dim"))
            continue
        sign, rest = line[:1], line[1:]
        if sign == "+":
            added += 1
            number, style, new = new, ADDED, new + 1
        elif sign == "-":
            removed += 1
            number, style, old = old, REMOVED, old + 1
        else:
            number, style, old, new = new, "dim", old + 1, new + 1
        if shown >= cap:
            continue
        shown += 1
        room = max(10, width - 6)
        # Cut, not squeezed: a diff's indentation is part of what it shows
        content = f"{sign if sign in '+-' else ' '} {rest}".expandtabs(4)
        content = content if len(content) <= room else content[:room - 1] + "…"
        row = Text(f"{number:>4} ", style="dim")
        # Changed lines get their background across the width, so a change stands out at a glance
        row.append(content.ljust(room) if style != "dim" else content, style=style)
        rows.append(row)
    if shown < len(changes):
        rows.append(Text(f"     … {len(changes) - shown} more lines", style="dim"))
    return rows, added, removed


@dataclass
class Running:
    """A step that's running, and what it's doing now."""
    flow: str
    step: str
    name: str
    is_agent: bool
    depth: int
    started: float
    tool: Optional[str] = None
    tool_args: str = ""
    tool_started: Optional[float] = None
    log: Optional[str] = None
    thinking: str = ""
    think_started: Optional[float] = None
    think_secs: Optional[float] = None
    text: str = ""
    turn: int = 0
    max_turns: int = 0
    context_used: int = 0
    output_tokens: int = 0
    # Dollars its own model calls cost (agents it hands tasks to count under their own steps)
    cost: float = 0.0


def _flush_partial(info: Dict[str, Any]) -> None:
    """Move a parallel task's streamed text into its history as lines."""
    text = info.get("partial", "")
    info["partial"] = ""
    info["history"].extend(ln for ln in text.splitlines() if ln.strip())


def _full_history(info: Dict[str, Any]) -> List[str]:
    """Every line a parallel task has produced so far, including text still streaming."""
    return list(info.get("history") or []) + [ln for ln in (info.get("partial") or "").splitlines() if ln.strip()]


def _segments_to_text(line) -> Text:
    """Rebuild a Rich Text line from rendered Segments, preserving styles."""
    t = Text()
    for seg in line:
        if not seg.control:
            t.append(seg.text, style=seg.style or "")
    return t


def _parallel_outcome_parts(viewed_task: Dict[str, Any], p_activity: Optional["Activity"]) -> List[Any]:
    """Render a finished/stopped/errored parallel task's reply and footer identically to print_reply."""
    parts: List[Any] = []
    p_status = viewed_task.get("status", "running")
    p_elapsed = duration(float(viewed_task.get("elapsed", 0.0)))
    if p_status == "done":
        p_res = (viewed_task.get("result") or "").strip()
        parts.append(Text(""))
        grid = Table.grid(padding=(0, 1))
        grid.add_column(width=1, no_wrap=True)
        grid.add_column()
        grid.add_row(Text("⏺", style=f"bold {ACCENT}"), Markdown(p_res or "*(empty answer)*"))
        parts.append(grid)
    elif p_status == "stopped":
        p_err = (viewed_task.get("error") or "Stopped").strip()
        parts.append(Text.assemble(("⏺ ", "yellow"), (p_err, "bold yellow")))
    else:
        p_err = (viewed_task.get("error") or p_status).strip()
        parts.append(Text.assemble(("⏺ ", "red"), (p_err, "red")))
    footer = [p_elapsed]
    if isinstance(p_activity, Activity):
        footer.append(f"{p_activity.steps} step{'s' if p_activity.steps != 1 else ''}")
        in_tok, out_tok, cost = p_activity.input_tokens, p_activity.output_tokens, p_activity.cost
    else:
        in_tok = int(viewed_task.get("input_tokens") or 0)
        out_tok = int(viewed_task.get("output_tokens") or 0)
        cost = float(viewed_task.get("cost") or 0.0)
    if in_tok:
        footer.append(f"{tokens(in_tok)} tokens sent")
    if out_tok:
        footer.append(f"{tokens(out_tok)} written")
    if cost:
        footer.append(money(cost))
    parts.append(Text("  " + " · ".join(footer), style="dim"))
    return parts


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
        if self._is_viewing_parallel():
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
        with self.lock:
            handler = getattr(self, "_on_" + str(e.get("event")), None)
            if handler is not None:
                handler(e)
            if self.reports is not None and e.get("event") in ("step", "tool", "tool_done", "step_done"):
                state = self.running[-1] if self.running else None
                if state is not None:
                    doing = f"{state.name} is calling {state.tool}" if state.tool else f"{state.name} is working"
                    self.reports.status("working", doing)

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
        if e.get("text"):
            # What the model wrote next to its tool calls: its reasoning, for models that don't think out loud
            self._emit(Padding(Text(e["text"].strip()), (0, 0, 0, state.depth * 2 + 2)))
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
            if status == "running":
                title = f"[btw] {q_title} (running)"
                body_text = "Thinking…"
            else:
                elapsed_s = duration(float(btw.get("elapsed", 0.0)))
                title = f"[btw] {q_title} ({elapsed_s})"
                raw_ans = (btw.get("answer") or "").strip() or ("(no output)" if status == "done" else "failed")
                w_body = max(self.console.width - 8, 10)
                body_lines = [clip(ln, w_body) for ln in raw_ans.splitlines()[:6]]
                body_text = "\n".join(body_lines)
            parts.append(Panel(
                Text(body_text, style="dim" if status == "running" else ""),
                title=title,
                subtitle="esc to dismiss",
                border_style=border,
                padding=(0, 1),
            ))
        return parts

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
            bottom_parts = pinned_parts + chrome_parts
            opts = self.console.options.update(width=self.console.width)
            bottom_lines = len(self.console.render_lines(Group(*bottom_parts), opts, pad=False)) if bottom_parts else 0
            avail = max(self.console.height - bottom_lines, 1)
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
        parts = self._render_main_content()
        if box is not None:
            parts.extend(self._render_input_chrome(box, viewed_task))
        return Group(*parts)


_COMPLETER_SKIP = {".git", ".venv", "venv", "node_modules", "__pycache__", ".modulus"}


def _workspace_files(root: str) -> List[str]:
    """List workspace files for @file completion, preferring git ls-files (respects .gitignore)."""
    import subprocess
    try:
        res = subprocess.run(
            ["git", "-C", root, "ls-files", "--cached", "--others", "--exclude-standard"],
            capture_output=True, text=True, timeout=2.0,
        )
        if res.returncode == 0:
            return [line.replace(os.sep, "/") for line in res.stdout.splitlines() if line]
    except Exception:
        pass
    files: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _COMPLETER_SKIP and not d.startswith("."))
        for name in sorted(filenames):
            files.append(os.path.relpath(os.path.join(dirpath, name), root).replace(os.sep, "/"))
    return files


def _safe_profile_value(key: str, value: str) -> str:
    """Mask raw secret-like values in /profile output while leaving @env:/@file: references readable."""
    upper = key.upper()
    if value and not value.startswith(("@env:", "@file:", "@var:")) and upper.endswith(
            ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")):
        return "***"
    return value


_PASTE_PLACEHOLDER_RE = re.compile(r"\[Pasted text #(\d+)[^\]]*\]")
PASTE_MIN_CHARS = 150


class _PasteStore:
    """
    Holds large or multiline pasted blocks behind compact placeholders so pasting code does not
    flood the terminal input box, then expands the placeholders back before sending the prompt.
    """

    def __init__(self) -> None:
        self._items: Dict[int, str] = {}
        self._next_id: int = 1

    def store(self, text: str) -> str:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if "\n" not in normalized and len(normalized) < PASTE_MIN_CHARS:
            return normalized
        pid = self._next_id
        self._next_id += 1
        self._items[pid] = normalized
        if "\n" in normalized:
            lines = normalized.count("\n") + 1
            return f"[Pasted text #{pid} +{lines} lines]"
        return f"[Pasted text #{pid} ({len(normalized)} chars)]"

    def expand(self, text: str) -> str:
        if not self._items or "[Pasted text #" not in text:
            return text
        return _PASTE_PLACEHOLDER_RE.sub(
            lambda m: self._items.get(int(m.group(1)), m.group(0)),
            text,
        )


class TerminalChat:
    """
    Chat with a deployment through its terminal node. `source` is a LiveDeployment (reloaded before
    each message when its files changed) or anything with a `deployment` attribute.
    """

    def __init__(self, source, node: str, console: Optional[Console] = None,
                 read: Optional[Callable[[], Optional[str]]] = None, session_id: Optional[str] = None):
        self.source = source
        self.node = node
        self.console = console or Console(highlight=False)
        self.read = read or self._read
        # A given session carries on an earlier conversation (with persisted conversation memory)
        self.session_id = session_id or secrets.token_hex(6)
        self.show_thinking = True
        self.last = None            # the last request's Event, for /trace
        self.interactive = sys.stdin.isatty() and self.console.is_terminal
        # Tab status and restart for terminals that support them (Rex), written only to a real terminal
        self.reports = TerminalReports(self.console.file)
        # Spending limits set with /budget (None: the flows' own max_cost; no limit for the session),
        # and what this chat has spent, for /cost
        self.request_limit: Optional[float] = None
        self.session_limit: Optional[float] = None
        self.spent = {"cost": 0.0, "requests": 0, "input": 0, "output": 0, "agents": {}}
        # Messages typed while a reply is running, and any unsubmitted draft carried into the next prompt
        self._input_lock = threading.Lock()
        self._queued: deque[str] = deque()
        self._draft: str = ""
        self._selected_queued: Optional[int] = None
        self._saved_draft: str = ""
        self._steer_now = threading.Event()
        self._pastes = _PasteStore()
        self._in_paste = False
        self._paste_buf = ""
        self._parallel_runs: Dict[int, Dict[str, Any]] = {}
        self._parallel_seq: int = 0
        self._selected_parallel: Optional[int] = None
        self._viewing_parallel: Optional[int] = None
        self._immediate_commands: deque[str] = deque()
        self._btw_seq: int = 0
        self._btw_panel: Optional[Dict[str, Any]] = None
        self._in_watch: bool = False
        self._active_activity: Optional[Activity] = None
        self._cursor: int = 0
        self._history: List[str] = []
        self._history_idx: Optional[int] = None
        self._history_saved: str = ""
        self._slash_idx: int = 0
        self._slash_dismissed: bool = False
        self._last_esc_at: float = 0.0

    @property
    def deployment(self):
        return self.source.deployment

    # ---------- the welcome box and input ----------

    def banner(self) -> None:
        deployment = self.deployment
        node = deployment.config.nodes.get(self.node)
        title = str(node.params.get("title") or self.node) if node else self.node
        info = next((n for n in deployment.info()["nodes"] if n["name"] == self.node), {})
        models = []
        for flow in deployment.flows.values():
            for name in flow.agent_names():
                agent = flow.agents.get(name)
                if agent is not None:
                    models.append(f"{name} · {agent.llm.get_model()}")
        body = Text.assemble(("✻ ", ACCENT), (title, "bold"), "\n\n",
                             ("deployment ", "dim"), deployment.name,
                             ("  flows ", "dim"), " → ".join(info.get("flows") or []) or "—", "\n",
                             ("agents ", "dim"), ", ".join(dict.fromkeys(models)) or "—", "\n",
                             ("project ", "dim"), shorten_home(deployment.root.resolve()))
        self.console.print(Panel(body, border_style=ACCENT, padding=(0, 1), expand=False))
        self.console.print(Text("  /help for commands · ctrl+c pauses a reply · ctrl+d quits", style="dim"))
        unfinished = self._resumable()
        if unfinished:
            self.console.print(Text(f"  {len(unfinished)} unfinished run{'s' if len(unfinished) > 1 else ''}: /runs to "
                                    f"see {'them' if len(unfinished) > 1 else 'it'}, /resume to carry on", style="yellow"))
        self.console.print()

    def _read(self) -> Optional[str]:
        """
        One message. In a terminal it's typed under a rule, then shown as `> message`. With
        prompt_toolkit installed, a second rule and the hint sit below the input and move down as it
        wraps onto more lines; without it, nothing is drawn below the input, so wrapping can't
        overwrite anything.
        """
        if not self.interactive:
            line = sys.stdin.readline()
            return line.rstrip("\n") if line else None
        session = self._prompt_session()
        if session is not None:
            # Enable xterm modifyOtherKeys mode 1 so Shift+Enter sends \x1b[27;2;13~ instead of \r,
            # leaving normal keys and Ctrl+C/D untouched. Always reset on exit.
            sys.stdout.write("\x1b[>4;1m")
            sys.stdout.flush()
            try:
                # Top rule is part of the prompt message so it updates live (e.g. History X/Y)
                # and is erased automatically when erase_when_done=True.
                with self._input_lock:
                    default, self._draft = self._draft, ""
                text = session.prompt(
                    lambda: self._box_top(),
                    default=default,
                    bottom_toolbar=lambda: self._box_bottom(),
                )
            finally:
                sys.stdout.write("\x1b[>4;0m")
                sys.stdout.flush()
            rows = -1
        else:
            self.console.print(Rule(style="dim"))
            with self._input_lock:
                default, self._draft = self._draft, ""
            if default:
                try:
                    import readline
                    readline.set_startup_hook(lambda: readline.insert_text(default))
                    try:
                        text = input("> ")
                    finally:
                        readline.set_startup_hook(None)
                except Exception:
                    text = default + input(f"> {default}")
            else:
                text = input("> ")
            rows = max(1, math.ceil((2 + len(text)) / max(self.console.width, 1)))
        # Replace the box with the message, as it will stay in the transcript
        if rows >= 0:
            sys.stdout.write(f"\x1b[{rows + 1}A\r\x1b[J")
        else:
            sys.stdout.write("\r\x1b[J")
        sys.stdout.flush()
        if text == "\x00__view_parallel__":
            return text
        if text.strip():
            lines = text.splitlines() or [text]
            self.console.print(Text("> " + "\n  ".join(lines), style="bold"))
        return self._pastes.expand(text)

    def _prompt_session(self):
        """A prompt_toolkit session (it keeps the history between messages), or None if it isn't installed."""
        if getattr(self, "_session", None) is None:
            try:
                from prompt_toolkit import PromptSession
                from prompt_toolkit.completion import Completer, Completion
                from prompt_toolkit.history import FileHistory, InMemoryHistory
                from prompt_toolkit.key_binding import KeyBindings
                from prompt_toolkit.keys import Keys
                from prompt_toolkit.styles import Style
            except ImportError:
                try:
                    import readline  # noqa: F401  (line editing and history for input())
                except ImportError:
                    pass
                self._session = False
            else:
                # Map Kitty CSI u and xterm modifyOtherKeys Shift/Alt/Ctrl+Enter sequences to newline.
                # Overwrite prompt_toolkit's defaults (which map \x1b[27;2;13~ and \x1b[27;5;13~ to ControlM).
                # Uses a private vt100_parser cache checked against prompt_toolkit 3.0.x; if a future
                # version renames it, carry on without Shift+Enter (trailing-backslash newline still works).
                try:
                    from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
                    from prompt_toolkit.input.vt100_parser import _IS_PREFIX_OF_LONGER_MATCH_CACHE
                    for seq in (
                        "\x1b[13;2u", "\x1b[13;3u", "\x1b[13;5u", "\x1b[13;6u",
                        "\x1b[27;2;13~", "\x1b[27;3;13~", "\x1b[27;5;13~", "\x1b[27;6;13~",
                    ):
                        ANSI_SEQUENCES[seq] = Keys.ControlJ
                    _IS_PREFIX_OF_LONGER_MATCH_CACHE.clear()
                except Exception:
                    pass

                class _Completer(Completer):
                    def __init__(self):
                        self._cache_root: Optional[str] = None
                        self._cache_at: float = 0.0
                        self._cache_files: List[str] = []

                    def _files(self, root: str) -> List[str]:
                        now = time.monotonic()
                        if self._cache_root != root or (now - self._cache_at) > 5.0:
                            self._cache_files = _workspace_files(root)
                            self._cache_root = root
                            self._cache_at = now
                        return self._cache_files

                    def get_completions(self, document, complete_event):
                        before = document.text_before_cursor
                        if before.startswith("/") and " " not in before:
                            for cmd, desc, ms, me in _match_slash_commands(before):
                                disp = []
                                if ms > 0:
                                    disp.append(("", cmd[:ms]))
                                if me > ms:
                                    disp.append(("bold", cmd[ms:me]))
                                if me < len(cmd):
                                    disp.append(("", cmd[me:]))
                                yield Completion(cmd, start_position=-len(before), display=disp or cmd, display_meta=desc)
                            return
                        word = document.get_word_before_cursor(WORD=True)
                        if word.startswith("@"):
                            prefix = word[1:]
                            root = os.environ.get("MODULUS_CWD") or os.getcwd()
                            found = 0
                            for rel in self._files(root):
                                if rel.startswith(prefix):
                                    yield Completion("@" + rel, start_position=-len(word))
                                    found += 1
                                    if found >= 40:
                                        return

                try:
                    from prompt_toolkit.filters import Condition
                except ImportError:
                    Condition = None
                kb = KeyBindings()
                parallel_selected = Condition(lambda: self._selected_parallel is not None) if Condition is not None else None

                @kb.add("tab")
                def _tab_complete(event):
                    self._last_esc_at = 0.0
                    buf = event.current_buffer
                    if buf.complete_state:
                        comp = buf.complete_state.current_completion or (
                            buf.complete_state.completions[0] if buf.complete_state.completions else None
                        )
                        if comp is not None:
                            buf.apply_completion(comp)
                    else:
                        buf.start_completion(select_first=True)

                @kb.add("enter")
                def _submit(event):
                    self._last_esc_at = 0.0
                    with self._input_lock:
                        if self._selected_parallel is not None and self._selected_parallel in self._parallel_runs:
                            self._viewing_parallel = self._selected_parallel
                            self._selected_parallel = None
                            event.app.exit(result="\x00__view_parallel__")
                            return
                    buf = event.current_buffer
                    if buf.complete_state and buf.complete_state.current_completion:
                        buf.apply_completion(buf.complete_state.current_completion)
                        return
                    # Trailing backslash + Enter inserts a newline in terminals without Shift+Enter
                    if buf.document.text_before_cursor.endswith("\\"):
                        buf.delete_before_cursor(1)
                        buf.insert_text("\n")
                        return
                    buf.validate_and_handle()

                @kb.add("down")
                def _down(event):
                    self._last_esc_at = 0.0
                    buf = event.current_buffer
                    with self._input_lock:
                        if self._selected_parallel is not None:
                            self._select_parallel(1)
                            event.app.invalidate()
                            return
                    if buf.complete_state:
                        buf.complete_next()
                        return
                    lines = getattr(buf, "_working_lines", None)
                    if lines is None:
                        lines = getattr(buf, "working_lines", None)
                    in_history = lines is not None and buf.working_index < len(lines) - 1
                    if in_history:
                        buf.auto_down()
                        return
                    with self._input_lock:
                        if self._parallel_runs and buf.document.on_last_line:
                            self._select_parallel(1)
                            event.app.invalidate()
                            return
                    buf.auto_down()

                @kb.add("up")
                def _up(event):
                    self._last_esc_at = 0.0
                    buf = event.current_buffer
                    with self._input_lock:
                        if self._selected_parallel is not None:
                            self._select_parallel(-1)
                            event.app.invalidate()
                            return
                    if buf.complete_state:
                        buf.complete_previous()
                    else:
                        buf.auto_up()

                @kb.add("escape")
                def _escape(event):
                    buf = event.current_buffer
                    now = time.monotonic()
                    double_esc = (now - self._last_esc_at) <= 1.0
                    dismissed = False
                    with self._input_lock:
                        if self._viewing_parallel is not None:
                            self._viewing_parallel = None
                            dismissed = True
                        elif self._selected_parallel is not None:
                            self._selected_parallel = None
                            dismissed = True
                    if not dismissed and buf.complete_state:
                        buf.cancel_completion()
                        dismissed = True
                    if double_esc and not dismissed:
                        buf.reset()
                        self._last_esc_at = 0.0
                    else:
                        self._last_esc_at = now
                    event.app.invalidate()

                if parallel_selected is not None:
                    @kb.add("x", filter=parallel_selected)
                    def _stop_parallel(event):
                        with self._input_lock:
                            self._stop_selected_parallel()
                        event.app.invalidate()

                    @kb.add("d", filter=parallel_selected)
                    def _dismiss_parallel(event):
                        with self._input_lock:
                            self._dismiss_selected_parallel()
                        event.app.invalidate()

                @kb.add("escape", "enter")
                @kb.add("c-j")
                def _newline(event):
                    self._last_esc_at = 0.0
                    event.current_buffer.insert_text("\n")

                if hasattr(Keys, "BracketedPaste"):
                    @kb.add(Keys.BracketedPaste)
                    def _paste(event):
                        self._last_esc_at = 0.0
                        event.current_buffer.insert_text(self._pastes.store(event.data))

                @kb.add("c-c")
                def _clear_or_abort(event):
                    self._last_esc_at = 0.0
                    buf = event.current_buffer
                    if buf.text:
                        buf.reset()
                    else:
                        event.app.exit(exception=KeyboardInterrupt, style="class:aborting")

                try:
                    home = Path(os.environ.get("MODULUS_HOME") or (Path.home() / ".modulus"))
                    hist_dir = home / "history"
                    hist_dir.mkdir(parents=True, exist_ok=True)
                    history = FileHistory(str(hist_dir / f"{self.deployment.name}.txt"))
                except OSError:
                    history = InMemoryHistory()

                self._session = PromptSession(
                    erase_when_done=True,
                    multiline=True,
                    prompt_continuation=lambda width, line_number, is_soft_wrap: "  ",
                    key_bindings=kb,
                    history=history,
                    completer=_Completer(),
                    complete_while_typing=True,
                    refresh_interval=0.5,
                    style=Style.from_dict({"bottom-toolbar": "noreverse"}),
                )
                if hasattr(self._session, "default_buffer"):
                    self._session.default_buffer.on_text_changed += lambda _: setattr(self, "_last_esc_at", 0.0)
        return self._session or None

    def _box_top(self, buf=None):
        from prompt_toolkit.formatted_text import ANSI
        width = max(10, self.console.width)
        label = ""
        if buf is None:
            session = getattr(self, "_session", None)
            buf = getattr(session, "default_buffer", None) if session is not None else None
        if buf is not None:
            lines = getattr(buf, "_working_lines", None)
            if lines is None:
                lines = getattr(buf, "working_lines", None)
            idx = getattr(buf, "working_index", None)
            if lines is not None and idx is not None and len(lines) > 1 and 0 <= idx < len(lines) - 1:
                label = f" History {idx + 1}/{len(lines) - 1} "
        if label and len(label) < width:
            rem = width - len(label)
            left = rem // 2
            right = rem - left
            rule = f"{'─' * left}{label}{'─' * right}"
        elif label:
            rule = label.strip()
        else:
            rule = "─" * width
        return ANSI(f"\x1b[2m{rule}\x1b[0m\n> ")

    def _box_bottom(self):
        from prompt_toolkit.formatted_text import ANSI
        with self._input_lock:
            tasks = self._parallel_snapshot()
            selected_parallel = self._selected_parallel
        if selected_parallel is not None and tasks:
            hint = "  ↑/↓ select task · enter view · x stop · d dismiss · esc back"
        elif tasks:
            hint = "  shift+enter newline · ↓ parallel tasks · /help · ctrl+c clears/stops · ctrl+d quits"
        else:
            hint = "  shift+enter newline · /help · ctrl+c clears/stops · ctrl+d quits"
        width = max(10, self.console.width)
        lines = [
            f"\x1b[2m{'─' * width}",
            f"{clip(hint, width)}\x1b[0m",
        ]
        if tasks:
            lines.append("\x1b[2m  parallel tasks:\x1b[0m")
            sel_pos = next((i for i, t in enumerate(tasks) if t["id"] == selected_parallel), None)
            p_start = 0 if sel_pos is None or len(tasks) <= 5 else max(0, min(sel_pos - 2, len(tasks) - 5))
            p_end = min(len(tasks), p_start + 5)
            if p_start > 0:
                lines.append(f"\x1b[2m    … {p_start} earlier\x1b[0m")
            w_p = max(self.console.width - 36, 10)
            for t in tasks[p_start:p_end]:
                status = t["status"]
                glyph = "●" if status == "running" else ("✓" if status == "done" else "✕")
                color = "\x1b[36m" if status == "running" else ("\x1b[32m" if status == "done" else "\x1b[31m")
                doing = f" · {t['doing']}" if status == "running" and t.get("doing") else ""
                prompt_s = clip(t["prompt"].replace("\n", " "), w_p)
                is_sel = t["id"] == selected_parallel
                prefix = "  \x1b[1;36m▸\x1b[0m " if is_sel else "    "
                p_style = "" if is_sel else "\x1b[2m"
                lines.append(
                    f"{prefix}{color}{glyph}\x1b[0m \x1b[1m#{t['id']}\x1b[0m "
                    f"{color}[{status} {duration(t['elapsed'])}{doing}]\x1b[0m {p_style}{prompt_s}\x1b[0m"
                )
            if p_end < len(tasks):
                lines.append(f"\x1b[2m    … and {len(tasks) - p_end} more\x1b[0m")
        return ANSI("\n".join(lines))

    def run(self) -> None:
        self.console.clear()
        self.banner()
        self._restore_parallel_runs()
        deployment = self.deployment
        node = deployment.config.nodes.get(self.node)
        self.reports.title = str(node.params.get("title") or self.node) if node else self.node
        # So a terminal that restarts can open this chat again, in the folder it was started in
        self.reports.resume(restart_command(str(deployment.root), deployment.name), os.environ.get("MODULUS_CWD"))
        self.reports.status("idle")
        try:
            if self._loop():
                # Left on purpose (not the terminal closing): nothing to start again
                self.reports.clear_resume()
                default_hint = f"modulus run {deployment.name} --resume {{session}}"
                hint_tpl = str(node.params.get("resume_command") or default_hint) if node else default_hint
                self.console.print(Text("Resume this session with:", style="dim"))
                self.console.print(hint_tpl.format(session=self.session_id))
        finally:
            self.reports.clear_status()

    def _loop(self) -> bool:
        """Read and handle messages until the user leaves. True when they chose to."""
        interrupted = 0.0
        while True:
            with self._input_lock:
                if self._selected_queued is not None:
                    self._commit_selected_queued(delete_if_empty=False)
                    self._selected_queued = None
                    self._draft, self._saved_draft = self._saved_draft, ""
                imm_cmd = self._immediate_commands.popleft() if self._immediate_commands else None
                queued_text = self._queued.popleft() if (imm_cmd is None and self._queued) else None
                if queued_text is not None:
                    self._viewing_parallel = None
            if imm_cmd is not None:
                if not self.handle(self._pastes.expand(imm_cmd).strip()):
                    return True
                continue
            if queued_text is not None:
                text = queued_text
                if text.strip():
                    lines = text.splitlines() or [text]
                    self.console.print(Text("> " + "\n  ".join(lines), style="bold"))
                if not self.handle(self._pastes.expand(text).strip()):
                    return True
                continue
            try:
                text = self.read()
            except KeyboardInterrupt:
                if time.monotonic() - interrupted < 2:
                    self.console.print()
                    return True
                interrupted = time.monotonic()
                self.console.print(Text("\n  Press Ctrl+C again to quit", style="dim"))
                continue
            except EOFError:
                text = None
            if text is None:
                self.console.print()
                return True
            if text == "\x00__view_parallel__":
                self._watch_parallel_view()
                continue
            self._record_history(text.strip())
            if not self.handle(text.strip()):
                return True

    def _watch_parallel_view(self) -> None:
        """Show a live interactive view of the selected parallel task while idle until Esc."""
        with self._input_lock:
            pid = self._viewing_parallel
        if pid is None:
            return
        if not sys.stdin.isatty():
            self._print_parallel_detail(pid)
            with self._input_lock:
                self._viewing_parallel = None
            return

        def _snapshot():
            with self._input_lock:
                return (
                    self._draft,
                    list(self._queued),
                    self._selected_queued,
                    {
                        "cursor": self._cursor,
                        "slash_idx": self._slash_idx,
                        "slash_dismissed": self._slash_dismissed,
                        "history_pos": (self._history_idx + 1, len(self._history)) if self._history_idx is not None else None,
                        "btw": dict(self._btw_panel) if self._btw_panel else None,
                        "parallel": self._parallel_snapshot(),
                        "selected_parallel": self._selected_parallel,
                        "viewing_parallel": self._viewing_parallel,
                    },
                )

        activity = Activity(self.console, show_thinking=self.show_thinking, input_box=_snapshot)
        import select
        import termios
        import tty

        fd = sys.stdin.fileno()
        old_term = termios.tcgetattr(fd)
        import codecs
        import signal
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        resized = [False]
        prev_winch = None
        if hasattr(signal, "SIGWINCH"):
            def _on_winch(_signum, _frame):
                resized[0] = True
            try:
                prev_winch = signal.signal(signal.SIGWINCH, _on_winch)
            except ValueError:
                prev_winch = None
        try:
            tty.setcbreak(fd)
            sys.stdout.write("\x1b[?2004h")
            sys.stdout.flush()
            with self._input_lock:
                self._in_watch = True
            with Live(activity, console=self.console, refresh_per_second=12, screen=True,
                      redirect_stdout=False, redirect_stderr=False) as live:
                last_size = (self.console.width, self.console.height)
                while True:
                    with self._input_lock:
                        if self._queued or self._immediate_commands:
                            self._viewing_parallel = None
                            break
                        if self._viewing_parallel is None:
                            break
                    cur_size = (self.console.width, self.console.height)
                    if resized[0] or cur_size != last_size:
                        resized[0] = False
                        last_size = cur_size
                        _handle_live_resize(live, self.console, screen=True)
                        live.refresh()
                    ready, _, _ = select.select([fd], [], [], 0.08)
                    if ready:
                        data = os.read(fd, 4096)
                        if not data:
                            with self._input_lock:
                                self._viewing_parallel = None
                            break
                        text = decoder.decode(data, final=False)
                        if "\x03" in text:
                            with self._input_lock:
                                self._viewing_parallel = None
                            break
                        if text:
                            self._feed_key(text)
                    live.update(activity)
        finally:
            if prev_winch is not None and hasattr(signal, "SIGWINCH"):
                try:
                    signal.signal(signal.SIGWINCH, prev_winch)
                except ValueError:
                    pass
            with self._input_lock:
                self._in_watch = False
            sys.stdout.write("\x1b[?2004l")
            sys.stdout.flush()
            termios.tcsetattr(fd, termios.TCSADRAIN, old_term)

    # ---------- messages and commands ----------

    def handle(self, text: str) -> bool:
        """Run a message or a /command. Returns False to quit."""
        if not text:
            return True
        if text.startswith("!"):
            self.run_shell(text[1:].strip())
            self.console.print()
            return True
        if text.startswith("/"):
            command = text.split()[0].lower()
            if command in ("/quit", "/exit", "/q"):
                return False
            if command == "/help":
                for name, what in HELP:
                    self.console.print(Text.assemble(("  " + name.ljust(11), "bold"), (what, "dim")))
            elif command == "/new":
                from modulus.cli.commands.run import record_session
                self.session_id = secrets.token_hex(6)
                ws = os.environ.get("MODULUS_CWD") or os.getcwd()
                record_session(self.deployment.name, ws, self.session_id)
                self.console.print(Text("  New conversation", style="dim"))
            elif command == "/compact":
                self.compact()
            elif command == "/sessions":
                self.sessions_command(text.split()[1:])
            elif command == "/thinking":
                self.show_thinking = not self.show_thinking
                self.console.print(Text(f"  Thinking is {'shown in full' if self.show_thinking else 'summarised'}", style="dim"))
            elif command == "/trace":
                self.print_trace()
            elif command == "/budget":
                self.budget_command(text.split()[1:])
            elif command == "/cost":
                self.print_cost()
            elif command == "/profile":
                self.profile_command(text.split()[1:])
            elif command == "/rename":
                self.rename_command(text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else "")
            elif command == "/runs":
                if text.split()[1:2] == ["delete"]:
                    self.delete_runs(text.split()[2:])
                else:
                    self.print_runs()
            elif command == "/undo":
                self.undo()
            elif command == "/resume":
                self.resume(text.split()[1] if len(text.split()) > 1 else None)
                return True
            elif command == "/parallel":
                arg = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
                self.parallel_command(arg)
            elif command == "/dashboard":
                self.dashboard_command()
            elif command == "/btw":
                arg = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
                self.btw_command(arg)
            else:
                self.console.print(Text(f"  Unknown command {command}: /help lists them", style="yellow"))
            self.console.print()
            return True
        self.send(text)
        return True

    def dashboard_command(self) -> None:
        """Open the fullscreen TUI dashboard showing machine stats, models/costs, and tasks/agents."""
        from modulus.core.resources.runtime.dashboard import run_dashboard
        run_dashboard(self)

    def _parallel_snapshot(self) -> List[Dict[str, Any]]:
        """Return a thread-safe snapshot of parallel tasks for rendering (caller holds _input_lock)."""
        now = time.monotonic()
        out: List[Dict[str, Any]] = []
        for pid, info in self._parallel_runs.items():
            elapsed = info.get("elapsed")
            if elapsed is None:
                elapsed = max(0.0, now - info["started"])
            out.append({
                "id": pid,
                "prompt": info["prompt"],
                "status": info["status"],
                "elapsed": elapsed,
                "doing": info.get("doing", ""),
                "live_text": info.get("live_text", ""),
                "events": list(info.get("events") or []),
                "history": _full_history(info),
                "result": info.get("result"),
                "error": info.get("error"),
                "input_tokens": info.get("input_tokens", 0),
                "output_tokens": info.get("output_tokens", 0),
                "cost": info.get("cost", 0.0),
                "activity": info.get("activity"),
            })
        return out

    def _swap_parallel_view(self, delta: int) -> bool:
        """Switch the viewed parallel task to the next or previous one (caller holds _input_lock)."""
        pids = list(self._parallel_runs.keys())
        if self._viewing_parallel not in pids or len(pids) < 2:
            return False
        self._viewing_parallel = pids[(pids.index(self._viewing_parallel) + delta) % len(pids)]
        if self._selected_parallel is not None:
            self._selected_parallel = self._viewing_parallel
        return True

    def _select_parallel(self, delta: int) -> bool:
        """Move selection through parallel tasks below the input (caller holds _input_lock)."""
        pids = list(self._parallel_runs.keys())
        if not pids:
            self._selected_parallel = None
            return False
        if self._selected_parallel is None:
            if delta > 0:
                self._selected_parallel = pids[0]
                return True
            return False
        if self._selected_parallel not in pids:
            self._selected_parallel = pids[0]
            return True
        idx = pids.index(self._selected_parallel)
        nxt = idx + delta
        if nxt < 0:
            self._selected_parallel = None
            return True
        if nxt >= len(pids):
            self._selected_parallel = pids[-1]
            return True
        self._selected_parallel = pids[nxt]
        return True

    def _stop_selected_parallel(self) -> bool:
        """Cancel the currently selected running parallel task (caller holds _input_lock)."""
        pid = self._selected_parallel
        if pid is None or pid not in self._parallel_runs:
            return False
        info = self._parallel_runs[pid]
        if info["status"] != "running":
            return False
        cancel = info.get("cancel")
        if cancel is not None:
            cancel.set()
        info["status"] = "stopped"
        info["elapsed"] = time.monotonic() - info["started"]
        info["doing"] = "stopped"
        return True

    def _dismiss_selected_parallel(self) -> bool:
        """Remove a finished parallel task from the list (caller holds _input_lock)."""
        pid = self._selected_parallel
        if pid is None or pid not in self._parallel_runs:
            return False
        info = self._parallel_runs[pid]
        if info["status"] == "running":
            return False
        pids = list(self._parallel_runs.keys())
        idx = pids.index(pid)
        del self._parallel_runs[pid]
        if self._viewing_parallel == pid:
            self._viewing_parallel = None
        rem = list(self._parallel_runs.keys())
        if not rem:
            self._selected_parallel = None
        else:
            self._selected_parallel = rem[min(idx, len(rem) - 1)]
        return True

    def _print_parallel_detail(self, pid: int) -> None:
        """Print a detailed view of one parallel task."""
        with self._input_lock:
            info = self._parallel_runs.get(pid)
            if info is None:
                self.console.print(Text(f"  No parallel task #{pid}.", style="yellow"))
                return
            snap = next((t for t in self._parallel_snapshot() if t["id"] == pid), None)
        if snap is None:
            return
        status = snap["status"]
        style = "green" if status == "done" else ("yellow" if status == "stopped" else ("red" if status == "error" else "cyan"))
        self.console.print(Text.assemble(
            (f"  parallel #{pid} ", "bold"),
            (f"[{status} {duration(snap['elapsed'])}] ", style),
            (snap["prompt"], ""),
        ))
        p_activity = snap.get("activity")
        if isinstance(p_activity, Activity):
            with p_activity.lock:
                printed = list(p_activity.printed)
                live_parts = p_activity._render_main_content() if status == "running" else []
            for item in printed:
                self.console.print(item)
            if status == "running":
                for item in live_parts:
                    self.console.print(item)
            else:
                for item in _parallel_outcome_parts(snap, p_activity):
                    self.console.print(item)
            return
        for ev_line in snap["events"][-10:]:
            self.console.print(Text(f"    {ev_line}", style="dim"))
        if status != "running":
            for item in _parallel_outcome_parts(snap, None):
                self.console.print(item)
        elif snap["live_text"].strip():
            for ln in snap["live_text"].strip().splitlines()[-6:]:
                self.console.print(Text(f"    {ln}", style="dim"))

    def parallel_command(self, prompt: str) -> None:
        """Start a prompt in a background thread so multiple tasks can run in parallel, or manage runs."""
        prompt = prompt.strip()
        if not prompt:
            with self._input_lock:
                tasks = self._parallel_snapshot()
            if not tasks:
                self.console.print(Text("  No parallel runs yet. Use /parallel <prompt> to start one.", style="dim"))
                return
            for t in tasks:
                status = t["status"]
                style = "green" if status == "done" else ("red" if status in ("error", "stopped") else "cyan")
                doing = f" · {t['doing']}" if status == "running" and t.get("doing") else ""
                self.console.print(Text.assemble(
                    (f"  #{t['id']} ", "bold"),
                    (f"[{status} {duration(t['elapsed'])}{doing}] ", style),
                    (clip(t["prompt"], 80), "dim"),
                ))
            return

        if prompt == "clear":
            with self._input_lock:
                finished = [pid for pid, info in self._parallel_runs.items() if info["status"] != "running"]
                for pid in finished:
                    del self._parallel_runs[pid]
                    if self._selected_parallel == pid:
                        self._selected_parallel = None
                    if self._viewing_parallel == pid:
                        self._viewing_parallel = None
            self.console.print(Text(f"  Cleared {len(finished)} finished parallel task{'s' if len(finished) != 1 else ''}.", style="dim"))
            return

        if prompt.startswith("#") and prompt[1:].isdigit():
            self._print_parallel_detail(int(prompt[1:]))
            return

        parts = prompt.split(None, 1)
        if len(parts) == 2 and parts[0] == "view" and parts[1].lstrip("#").isdigit():
            self._print_parallel_detail(int(parts[1].lstrip("#")))
            return

        if len(parts) == 2 and parts[0] == "stop" and parts[1].lstrip("#").isdigit():
            pid = int(parts[1].lstrip("#"))
            with self._input_lock:
                info = self._parallel_runs.get(pid)
                if info is None:
                    self.console.print(Text(f"  No parallel task #{pid}.", style="yellow"))
                    return
                if info["status"] != "running":
                    self.console.print(Text(f"  Parallel task #{pid} is already {info['status']}.", style="dim"))
                    return
                cancel = info.get("cancel")
                if cancel is not None:
                    cancel.set()
                info["status"] = "stopped"
                info["elapsed"] = time.monotonic() - info["started"]
                info["doing"] = "stopped"
            self.console.print(Text(f"  ✕ [parallel #{pid}] stopped", style="red"))
            return

        expanded = self._pastes.expand(prompt)
        reload = getattr(self.source, "reload_if_changed", None)
        if reload is not None:
            reload()
        deployment = self.deployment
        if hasattr(deployment, "new_event"):
            event = deployment.new_event(self.node)
        else:
            from modulus.core.resources.deployment import Event
            event = Event(origin=self.node, cancel=threading.Event())
        if not self._limit(event):
            return

        p_activity = Activity(self.console, show_thinking=self.show_thinking, capture=True)
        with self._input_lock:
            self._parallel_seq += 1
            pid = self._parallel_seq
            info: Dict[str, Any] = {
                "prompt": expanded,
                "status": "running",
                "started": time.monotonic(),
                "elapsed": None,
                "result": None,
                "error": None,
                "thread": None,
                "cancel": event.cancel,
                "doing": "starting",
                "live_text": "",
                "events": [],
                "history": [],
                "partial": "",
                "input_tokens": 0,
                "output_tokens": 0,
                "cost": 0.0,
                "activity": p_activity,
            }
            self._parallel_runs[pid] = info

        run_session = f"{self.session_id}-p{pid}"

        def _on_parallel_event(e: Dict[str, Any]) -> None:
            self._handle_parallel_event(info, e)

        def _worker():
            try:
                with asking(None):
                    deployment.push(self.node, expanded, run_session, _on_parallel_event, event)
            except Exception as e:
                elapsed = time.monotonic() - info["started"]
                with self._input_lock:
                    if info["status"] == "running":
                        info["status"] = "stopped" if event.cancel.is_set() else "error"
                        info["elapsed"] = elapsed
                        info["error"] = "stopped" if event.cancel.is_set() else str(e)
                        info["doing"] = info["status"]
                if not event.cancel.is_set():
                    self.console.print(Text(f"\n✕ [parallel #{pid}] failed ({duration(elapsed)}): {clip(str(e), 120)}", style="red"))
                return
            elapsed = time.monotonic() - info["started"]
            if event.cancel.is_set():
                with self._input_lock:
                    info["status"] = "stopped"
                    info["elapsed"] = elapsed
                    info["error"] = "stopped"
                    info["doing"] = "stopped"
                return
            if event.error:
                msg = event.error.get("message", "failed")
                with self._input_lock:
                    info["status"] = "error"
                    info["elapsed"] = elapsed
                    info["error"] = msg
                    info["doing"] = "error"
                self.console.print(Text(f"\n✕ [parallel #{pid}] failed ({duration(elapsed)}): {clip(msg, 120)}", style="red"))
            else:
                reply = (event.response or "").strip()
                with self._input_lock:
                    info["status"] = "done"
                    info["elapsed"] = elapsed
                    info["result"] = reply
                    info["doing"] = "done"
                summary = clip(reply.splitlines()[0] if reply else "done", 120)
                self.console.print(Text(f"\n⏺ [parallel #{pid}] done ({duration(elapsed)}): {summary}", style="green"))

        thread = threading.Thread(target=_worker, name=f"modulus-parallel-{pid}", daemon=True)
        with self._input_lock:
            info["thread"] = thread
        thread.start()
        self.console.print(Text(f"  ⏺ [parallel #{pid}] started: {clip(prompt, 100)}", style="cyan"))

    def _handle_parallel_event(self, info: Dict[str, Any], e: Dict[str, Any]) -> None:
        """Forward a parallel task's event to its Activity and update summary fields."""
        with self._input_lock:
            if info["status"] != "running":
                return
            p_activity = info.get("activity")
        if isinstance(p_activity, Activity):
            p_activity.on_event(e)
        ev = e.get("event") or ""
        with self._input_lock:
            if info["status"] != "running":
                return
            if ev in ("tool", "step", "turn_done"):
                _flush_partial(info)
            if ev == "delta":
                if e.get("kind") == "thinking":
                    info["doing"] = "thinking"
                    if not info["live_text"]:
                        info["live_text"] = (info["live_text"] + (e.get("text") or ""))[-2000:]
                else:
                    info["doing"] = "writing"
                    info["live_text"] = (info["live_text"] + (e.get("text") or ""))[-2000:]
                    info["partial"] += e.get("text") or ""
            elif ev == "tool":
                name = e.get("name") or "tool"
                info["doing"] = f"running {name}"
                info["history"].append(f"> tool {name}")
                info["events"].append(f"tool {name}")
                if len(info["events"]) > 30:
                    info["events"] = info["events"][-30:]
            elif ev == "tool_done":
                info["doing"] = "thinking"
            elif ev == "turn":
                info["doing"] = "thinking"
            elif ev == "step":
                step = e.get("step") or e.get("agent") or "step"
                info["doing"] = f"step {step}"
                info["history"].append(f"> step {step}")
                info["events"].append(f"step {step}")
                if len(info["events"]) > 30:
                    info["events"] = info["events"][-30:]
            elif ev == "turn_done":
                info["input_tokens"] += int(e.get("input_tokens") or 0)
                info["output_tokens"] += int(e.get("output_tokens") or 0)
                info["cost"] += float(e.get("cost") or 0.0)

    def _restore_parallel_runs(self) -> None:
        """Restore completed parallel tasks and resume unfinished ones belonging to this session."""
        deployment = self.deployment
        run_store = getattr(deployment, "run_store", None)
        if run_store is None:
            return
        prefix = f"{self.session_id}-p"
        by_pid: Dict[int, Any] = {}
        for record in run_store.list():
            sid = str(record.data.get("session_id") or "")
            if not sid.startswith(prefix):
                continue
            suffix = sid[len(prefix):]
            if not suffix.isdigit():
                continue
            pid = int(suffix)
            if pid not in by_pid:
                by_pid[pid] = record
        if not by_pid:
            return
        resumed = 0
        for pid in sorted(by_pid):
            record = by_pid[pid]
            with self._input_lock:
                self._parallel_seq = max(self._parallel_seq, pid)
                if pid in self._parallel_runs:
                    continue
            desc = record.describe()
            prompt_text = desc.get("text") or ""
            status = record.status
            if status == "done":
                out = str(record.data.get("output") or "")
                with self._input_lock:
                    self._parallel_runs[pid] = {
                        "id": pid,
                        "prompt": prompt_text,
                        "status": "done",
                        "started": time.monotonic(),
                        "elapsed": 0.0,
                        "result": out,
                        "error": None,
                        "thread": None,
                        "cancel": threading.Event(),
                        "doing": "done",
                        "live_text": out[-2000:],
                        "events": [],
                        "history": out.splitlines(),
                        "partial": "",
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "cost": float(record.data.get("cost") or 0.0),
                    }
                continue
            if status not in ("interrupted", "paused", "failed"):
                continue
            event = deployment.new_event(record.data.get("node") or self.node)
            if not self._limit(event):
                continue
            p_activity = Activity(self.console, show_thinking=self.show_thinking, capture=True)
            info: Dict[str, Any] = {
                "id": pid,
                "prompt": prompt_text,
                "status": "running",
                "started": time.monotonic(),
                "elapsed": None,
                "result": None,
                "error": None,
                "thread": None,
                "cancel": event.cancel,
                "doing": "resuming",
                "live_text": "",
                "events": [],
                "history": [],
                "partial": "",
                "input_tokens": 0,
                "output_tokens": 0,
                "cost": float(record.data.get("cost") or 0.0),
                "activity": p_activity,
            }
            with self._input_lock:
                self._parallel_runs[pid] = info

            def _make_worker(rec_id: str, p_id: int, p_info: Dict[str, Any], p_event: Any):
                def _on_ev(e: Dict[str, Any]) -> None:
                    self._handle_parallel_event(p_info, e)

                def _run() -> None:
                    try:
                        with asking(None):
                            deployment.resume(rec_id, _on_ev, p_event)
                    except Exception as e:
                        elapsed = time.monotonic() - p_info["started"]
                        with self._input_lock:
                            if p_info["status"] == "running":
                                p_info["status"] = "stopped" if p_event.cancel.is_set() else "error"
                                p_info["elapsed"] = elapsed
                                p_info["error"] = "stopped" if p_event.cancel.is_set() else str(e)
                                p_info["doing"] = p_info["status"]
                        return
                    elapsed = time.monotonic() - p_info["started"]
                    with self._input_lock:
                        _flush_partial(p_info)
                        if p_info["status"] == "running":
                            p_info["status"] = "stopped" if p_event.cancel.is_set() else "done"
                            p_info["elapsed"] = elapsed
                            p_info["result"] = str(p_event.response or "")
                            p_info["doing"] = p_info["status"]
                return _run

            t = threading.Thread(target=_make_worker(record.id, pid, info, event), name=f"modulus-parallel-{pid}", daemon=True)
            with self._input_lock:
                info["thread"] = t
            t.start()
            resumed += 1
            self.console.print(Text(f"  ⏺ [parallel #{pid}] resumed: {clip(prompt_text, 100)}", style="cyan"))
        if resumed:
            self.console.print(Text("  Type /parallel to check status, or keep chatting normally.", style="dim"))

    def btw_command(self, question: str) -> None:
        """Ask a side question in a background thread without interrupting or polluting this conversation."""
        question = question.strip()
        if not question:
            self.console.print(Text("  Usage: /btw <question> (ask a side question without interrupting this conversation)", style="dim"))
            return

        expanded = self._pastes.expand(question)
        deployment = self.deployment
        if hasattr(deployment, "new_event"):
            event = deployment.new_event(self.node)
        else:
            from modulus.core.resources.deployment import Event
            event = Event(origin=self.node, cancel=threading.Event())
        if not self._limit(event):
            return

        with self._input_lock:
            self._btw_seq += 1
            bid = self._btw_seq
            in_watch = self._in_watch
            self._btw_panel = {
                "id": bid,
                "question": question,
                "status": "running",
                "answer": "",
                "elapsed": 0.0,
            }

        btw_session = f"{self.session_id}-btw-{bid}"
        started = time.monotonic()

        def _worker():
            try:
                with asking(None):
                    deployment.push(self.node, expanded, btw_session, None, event)
            except Exception as e:
                elapsed = time.monotonic() - started
                with self._input_lock:
                    if self._btw_panel and self._btw_panel.get("id") == bid:
                        self._btw_panel["status"] = "error"
                        self._btw_panel["answer"] = str(e)
                        self._btw_panel["elapsed"] = elapsed
                    watching = self._in_watch
                if not watching:
                    self.console.print(Text(f"\n✕ [btw] failed ({duration(elapsed)}): {clip(str(e), 120)}", style="red"))
                return
            elapsed = time.monotonic() - started
            if event.error:
                msg = event.error.get("message", "failed")
                with self._input_lock:
                    if self._btw_panel and self._btw_panel.get("id") == bid:
                        self._btw_panel["status"] = "error"
                        self._btw_panel["answer"] = msg
                        self._btw_panel["elapsed"] = elapsed
                    watching = self._in_watch
                if not watching:
                    self.console.print(Text(f"\n✕ [btw] failed ({duration(elapsed)}): {clip(msg, 120)}", style="red"))
            else:
                reply = (event.response or "").strip()
                with self._input_lock:
                    if self._btw_panel and self._btw_panel.get("id") == bid:
                        self._btw_panel["status"] = "done"
                        self._btw_panel["answer"] = reply
                        self._btw_panel["elapsed"] = elapsed
                    watching = self._in_watch
                if not watching:
                    self.console.print(Text(f"\n⏺ [btw] {clip(question, 80)} ({duration(elapsed)})", style="green"))
                    if reply:
                        self.console.print(Markdown(reply))

        thread = threading.Thread(target=_worker, name=f"modulus-btw-{bid}", daemon=True)
        thread.start()
        if not in_watch:
            self.console.print(Text(f"  ⏺ [btw] {clip(question, 100)}", style="cyan"))

    def profile_command(self, args: List[str]) -> None:
        """List [profile.<name>] tables from modulus.toml, or switch to one mid-session."""
        set_profile = getattr(self.source, "set_profile", None)
        if set_profile is None:
            self.console.print(Text("  This deployment can't switch profiles while running", style="dim"))
            return
        if not args:
            active = getattr(self.source, "profile", None)
            try:
                profiles = self.source.profiles() if hasattr(self.source, "profiles") else {}
            except ValueError as e:
                self.console.print(Text(f"  {e}", style="yellow"))
                return
            if not profiles:
                self.console.print(Text("  No [profile.<name>] tables are defined in modulus.toml", style="dim"))
                return
            label = active if active is not None else "default"
            self.console.print(Text(f"  Active profile: {label}", style="dim"))
            if not self.interactive or self._in_watch:
                for name in sorted(profiles):
                    marker = "* " if name == active else "  "
                    summary = ", ".join(f"{k}={_safe_profile_value(k, v)}" for k, v in profiles[name].items())
                    self.console.print(Text.assemble(("  " + marker + name, "bold" if name == active else ""),
                                                     ("  " + summary, "dim")))
                return
            options: List[Tuple[Optional[str], str]] = [
                (None, "default ([vars] in modulus.toml)" + (" (active)" if active is None else "")),
            ]
            for name in sorted(profiles):
                summary = ", ".join(f"{k}={_safe_profile_value(k, v)}" for k, v in profiles[name].items())
                tag = " (active)" if name == active else ""
                options.append((name, f"{name}{tag}" + (f"  {summary}" if summary else "")))
            labels = [opt[1] for opt in options]
            try:
                picked = self._choose(labels, allow_other=False)
            except KeyboardInterrupt:
                return
            if picked is None or picked not in labels:
                return
            target = options[labels.index(picked)][0]
        else:
            target = None if args[0].lower() in ("default", "none", "off", "reset") else args[0]
        result = set_profile(target)
        if result.get("ok"):
            if target is None:
                self.console.print(Text("  Switched to default profile ([vars] in modulus.toml)", style="dim"))
            else:
                self.console.print(Text(f"  Switched to profile '{target}'", style="dim"))
            return
        for problem in result.get("problems", ["couldn't switch profile"]):
            self.console.print(Text(f"  {problem}", style="yellow"))

    def undo(self) -> None:
        """
        Take back the last request: its turns leave the conversation memories, and the terminal node's
        `undo` function (a deployment's own, like the coder's, which puts changed files back) runs.
        """
        if self.last is None:
            self.console.print(Text("  Nothing to undo yet", style="dim"))
            return
        deployment = self.deployment
        since = self.last.started
        node = deployment.config.nodes.get(self.node)
        hook = node.params.get("undo") if node is not None else None
        if hook:
            from modulus.core.build import load_function
            try:
                said = load_function(str(hook))(since)
                if said:
                    self.console.print(Text("  " + str(said).replace("\n", "\n  ")))
            except Exception as e:
                self.console.print(Text(f"  Files weren't put back: {e}", style="yellow"))
        forgotten = 0
        seen = set()
        for memories in deployment.memories.values():
            for memory in memories.values():
                if id(memory) not in seen and hasattr(memory, "forget_since"):
                    seen.add(id(memory))
                    forgotten += memory.forget_since(self.session_id, since)
        self.console.print(Text(f"  Forgot the last request ({forgotten} saved turn{'s' if forgotten != 1 else ''})", style="dim"))
        self.last = None

    def run_shell(self, command: str, timeout: float = 120.0) -> None:
        """Run a shell command directly in the workspace without a model turn (!command)."""
        import signal
        import subprocess
        if not command:
            self.console.print(Text("  Usage: !command (runs a shell command directly in this folder)", style="dim"))
            return
        cwd = os.environ.get("MODULUS_CWD") or os.getcwd()
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        timed_out = threading.Event()

        def _kill_group():
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                return
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        def _on_timeout():
            timed_out.set()
            _kill_group()

        timer = threading.Timer(timeout, _on_timeout)
        timer.daemon = True
        timer.start()
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                self.console.print(Text("  " + raw.rstrip("\r\n")))
            proc.wait()
        except KeyboardInterrupt:
            _kill_group()
            self.console.print(Text("  Stopped", style="yellow"))
            return
        finally:
            timer.cancel()
            if proc.stdout is not None:
                proc.stdout.close()
        if timed_out.is_set():
            self.console.print(Text(f"  Timed out after {int(timeout)}s", style="yellow"))
        elif proc.returncode != 0:
            self.console.print(Text(f"  exit {proc.returncode}", style="yellow"))

    def compact(self) -> None:
        """Collapse older turns in every conversation memory for this session."""
        compacted = 0
        seen = set()
        for memories in self.deployment.memories.values():
            for memory in memories.values():
                if id(memory) not in seen and hasattr(memory, "compact"):
                    seen.add(id(memory))
                    compacted += memory.compact(self.session_id)
        if compacted:
            self.console.print(Text(f"  Compacted {compacted} older turn{'s' if compacted != 1 else ''}", style="dim"))
        else:
            self.console.print(Text("  Nothing to compact yet", style="dim"))

    def sessions_command(self, args: list) -> None:
        """List recent sessions for this folder, or switch to one by number or id."""
        from modulus.cli.commands.run import find_session, list_sessions, session_label
        ws = os.environ.get("MODULUS_CWD") or os.getcwd()
        entries = list_sessions(self.deployment.name, ws)
        if not entries:
            self.console.print(Text("  No saved sessions for this folder yet", style="dim"))
            return
        if args and args[0] in ("delete", "rename"):
            self._manage_sessions(args, entries, ws)
            return
        if args:
            pick = args[0]
            found = find_session(entries, pick)
            chosen = found["id"] if found else None
            if chosen is None:
                self.console.print(Text(f"  No session matching {pick!r}", style="yellow"))
                return
            from modulus.cli.commands.run import record_session
            self.session_id = chosen
            self._restore_parallel_runs()
            record_session(self.deployment.name, ws, chosen)
            self.console.print(Text(f"  Switched to session {chosen}", style="dim"))
            return
        for i, e in enumerate(entries[:10], 1):
            mark = " (current)" if e["id"] == self.session_id else ""
            when = f"  {e['updated']}" if e.get("updated") else ""
            snip = f"  {session_label(e)}" if session_label(e) else ""
            self.console.print(Text(f"  {i}. {e['id']}{when}{snip}{mark}", style="bold" if mark else "dim"))

    def _manage_sessions(self, args: list, entries: list, ws: str) -> None:
        """/sessions delete <number, id or all> and /sessions rename <number or id> <name>."""
        from modulus.cli.commands.run import delete_session, find_session, rename_session
        name = self.deployment.name
        if args[0] == "rename":
            found = find_session(entries, args[1]) if len(args) > 1 else None
            if found is None or len(args) < 3:
                self.console.print(Text("  Use /sessions rename <number or id> <name>", style="yellow"))
                return
            rename_session(name, ws, found["id"], " ".join(args[2:]))
            self.console.print(Text(f"  Renamed session {found['id']}", style="dim"))
            return
        if len(args) < 2:
            self.console.print(Text("  Use /sessions delete <number, id or all>", style="yellow"))
            return
        if args[1] == "all":
            doomed = list(entries)
        else:
            found = find_session(entries, args[1])
            if found is None:
                self.console.print(Text(f"  No session matching {args[1]!r}", style="yellow"))
                return
            doomed = [found]
        for entry in doomed:
            delete_session(name, ws, entry["id"])
            self._clear_memories(entry["id"])
        self.console.print(Text(f"  Deleted {len(doomed)} session{'s' if len(doomed) != 1 else ''}", style="dim"))
        if any(e["id"] == self.session_id for e in doomed):
            from modulus.cli.commands.run import record_session
            self.session_id = secrets.token_hex(6)
            record_session(name, ws, self.session_id)
            self.console.print(Text("  That was this conversation: started a new one", style="dim"))

    def _clear_memories(self, session_id: str) -> None:
        """Drop a session's turns from every conversation memory."""
        seen = set()
        for memories in self.deployment.memories.values():
            for memory in memories.values():
                if id(memory) not in seen and hasattr(memory, "clear"):
                    seen.add(id(memory))
                    memory.clear(session_id)

    def rename_command(self, name: str) -> None:
        """/rename <name>: name this conversation, so /sessions shows it instead of the first message."""
        from modulus.cli.commands.run import record_session, rename_session
        ws = os.environ.get("MODULUS_CWD") or os.getcwd()
        if not name.strip():
            self.console.print(Text("  Use /rename <name>", style="yellow"))
            return
        record_session(self.deployment.name, ws, self.session_id)
        rename_session(self.deployment.name, ws, self.session_id, name)
        self.console.print(Text(f"  Renamed this conversation to {' '.join(name.split())[:60]!r}", style="dim"))

    def delete_runs(self, args: list) -> None:
        """/runs delete <number, id or all>: forget unfinished runs (the numbers /runs shows)."""
        runs = self._resumable()
        if not args:
            self.console.print(Text("  Use /runs delete <number, id or all>", style="yellow"))
            return
        if args[0] == "all":
            doomed = runs
        else:
            wanted = args[0]
            if wanted.isdigit() and 1 <= int(wanted) <= len(runs) and len(wanted) < 4:
                doomed = [runs[int(wanted) - 1]]
            else:
                doomed = [r for r in runs if r.id.startswith(wanted)][:1]
        if not doomed:
            self.console.print(Text("  No matching unfinished run: /runs lists them", style="yellow"))
            return
        for record in doomed:
            record.remove()
        self.console.print(Text(f"  Deleted {len(doomed)} run{'s' if len(doomed) != 1 else ''}", style="dim"))

    def send(self, text: str):
        """Send a message through the terminal node, showing what runs, then the reply."""
        from modulus.cli.commands.run import record_session
        ws = os.environ.get("MODULUS_CWD") or os.getcwd()
        record_session(self.deployment.name, ws, self.session_id, snippet=text)
        reload = getattr(self.source, "reload", None)
        if reload is not None:
            result = reload()
            if not result.get("ok"):
                self.console.print(Text("  The files have problems, so this runs the previous version:", style="yellow"))
                for problem in result.get("problems", []):
                    self.console.print(Text("    " + problem, style="yellow"))
            elif result.get("changed"):
                self.console.print(Text(f"  Reloaded: {', '.join(result['changed'])}", style="dim"))
        deployment = self.deployment
        event = deployment.new_event(self.node)
        if not self._limit(event):
            return event
        return self._watch(event, lambda activity: deployment.push(self.node, text, self.session_id, activity.on_event, event))

    # ---------- spending ----------

    def _limit(self, event) -> bool:
        """Put this chat's limits on a request. False (and why) when the session's budget is used up."""
        from modulus.core.resources.agent import Budget

        if self.session_limit is not None:
            left = self.session_limit - self.spent["cost"]
            if left <= 0:
                self.console.print(Text(f"  This chat's budget of {money(self.session_limit)} is used up "
                                        f"({money(self.spent['cost'])} spent). /budget session <dollars> to raise it, "
                                        f"or /budget session off", style="yellow"))
                self.console.print()
                return False
            event.budget = Budget(left)
        event.max_cost = self.request_limit
        return True

    def budget_command(self, args: List[str]) -> None:
        def amount(word: str) -> Optional[float]:
            if word.lower() in ("off", "none", "0"):
                return None
            value = float(word.lstrip("$"))
            if value <= 0:
                raise ValueError
            return value
        try:
            if args and args[0].lower() == "session":
                if len(args) > 1:
                    self.session_limit = amount(args[1])
            elif args:
                self.request_limit = amount(args[0])
        except ValueError:
            self.console.print(Text("  Use /budget 5, /budget session 20, or /budget off", style="yellow"))
            return
        per = money(self.request_limit) if self.request_limit is not None else "the flow's own max_cost"
        session = (f"{money(self.session_limit)}, {money(self.spent['cost'])} spent so far"
                   if self.session_limit is not None else f"no limit ({money(self.spent['cost'])} spent so far)")
        self.console.print(Text.assemble(("  Each reply may cost ", "dim"), (per, "bold"), (" · this chat: ", "dim"),
                                         (session, "bold")))

    def print_cost(self) -> None:
        s = self.spent
        if not s["requests"]:
            self.console.print(Text("  Nothing spent yet", style="dim"))
            return
        self.console.print(Text.assemble(("  This chat: ", "dim"), (money(s["cost"]), "bold"),
                                         (f" over {s['requests']} repl{'y' if s['requests'] == 1 else 'ies'} · "
                                          f"{tokens(s['input'])} tokens sent, {tokens(s['output'])} written", "dim")))
        for agent, dollars in sorted(s["agents"].items(), key=lambda x: -x[1]):
            share = dollars * 100 / s["cost"] if s["cost"] else 0
            self.console.print(Text(f"    {agent:<16} {money(dollars):>8}  {share:3.0f}%", style="dim"))

    def _count(self, activity: "Activity") -> None:
        s = self.spent
        s["cost"] += activity.cost
        s["requests"] += 1
        s["input"] += activity.input_tokens
        s["output"] += activity.output_tokens
        for agent, dollars in activity.cost_by_agent.items():
            s["agents"][agent] = s["agents"].get(agent, 0.0) + dollars

    def _resumable(self):
        try:
            return self.deployment.run_store.resumable()
        except Exception:
            return []

    def print_runs(self) -> None:
        runs = self._resumable()
        if not runs:
            self.console.print(Text("  No unfinished runs", style="dim"))
            return
        for n, record in enumerate(runs, 1):
            info = record.describe()
            when = time.strftime("%b %d %H:%M", time.localtime(info["started"] or 0))
            self.console.print(Text.assemble((f"  {n}. ", "bold"), (info["id"][:8], ACCENT), (f"  {info['status']}", "yellow"),
                                             (f"  {when}", "dim"), (f"  at {info['step']}" if info.get("step") else "", "dim")))
            self.console.print(Text("     " + clip(info["text"], max(self.console.width - 8, 10)), style="dim"))
        self.console.print(Text("  /resume to carry on with the first, /resume <number or id> for another", style="dim"))

    def resume(self, which: Optional[str] = None):
        """Carry on with a paused, failed or cut-off run, from the step it was on."""
        record = self.deployment.run_store.find(which)
        if record is None:
            self.console.print(Text(f"  No unfinished run {which!r}: /runs lists them" if which else "  No unfinished runs",
                                    style="yellow"))
            self.console.print()
            return None
        info = record.describe()
        self.console.print(Text.assemble(("  Resuming ", "dim"), (record.id[:8], ACCENT),
                                         (f" from {info['step']}" if info.get("step") else "", "dim"), (": ", "dim"),
                                         (clip(info["text"], max(self.console.width - 40, 10)), "")))
        if record.data.get("session_id"):
            self.session_id = record.data["session_id"]
        deployment = self.deployment
        event = deployment.new_event(record.data["node"])
        if not self._limit(event):
            return None
        return self._watch(event, lambda activity: deployment.resume(record.id, activity.on_event, event))

    def _commit_selected_queued(self, delete_if_empty: bool = False) -> None:
        """Save the current draft back into the selected queued slot (caller holds _input_lock)."""
        idx = self._selected_queued
        if idx is None or not (0 <= idx < len(self._queued)):
            return
        msg = self._draft.strip()
        if msg:
            self._queued[idx] = msg
        elif delete_if_empty:
            del self._queued[idx]

    def _select_queued(self, delta: int) -> None:
        """Move the queued-message selection up (-1) or down (+1) (caller holds _input_lock)."""
        if not self._queued:
            self._selected_queued = None
            return
        if self._selected_queued is None:
            if delta < 0:
                self._saved_draft = self._draft
                self._selected_queued = len(self._queued) - 1
                self._draft = self._queued[self._selected_queued]
            return
        self._commit_selected_queued(delete_if_empty=False)
        nxt = self._selected_queued + delta
        if nxt < 0:
            nxt = 0
        if nxt >= len(self._queued):
            self._selected_queued = None
            self._draft = self._saved_draft
            self._saved_draft = ""
        else:
            self._selected_queued = nxt
            self._draft = self._queued[nxt]

    def _move_selected_queued(self, delta: int) -> None:
        """Reorder the selected queued message up (-1) or down (+1) (caller holds _input_lock)."""
        idx = self._selected_queued
        if idx is None or not (0 <= idx < len(self._queued)):
            return
        self._commit_selected_queued(delete_if_empty=False)
        nxt = idx + delta
        if 0 <= nxt < len(self._queued):
            self._queued[idx], self._queued[nxt] = self._queued[nxt], self._queued[idx]
            self._selected_queued = nxt

    @staticmethod
    def _can_run_while_busy(msg: str) -> bool:
        """True for commands that don't interfere with an in-flight reply and can run immediately."""
        if msg.startswith("!"):
            return True
        if not msg.startswith("/"):
            return False
        parts = msg.split()
        cmd = parts[0].lower()
        if cmd in ("/new", "/compact", "/undo", "/resume", "/quit", "/exit", "/q"):
            return False
        if cmd == "/sessions":
            return len(parts) == 1
        return True

    def _drain_immediate_commands(self, activity: Optional[Activity] = None) -> None:
        """Run any non-interfering commands entered while a reply is in flight."""
        with self._input_lock:
            if not self._immediate_commands:
                return
            pending = list(self._immediate_commands)
            self._immediate_commands.clear()
        for cmd in pending:
            if cmd.startswith("!"):
                shell_cmd = cmd[1:].strip()
                threading.Thread(
                    target=self.run_shell,
                    args=(shell_cmd,),
                    name="modulus-shell",
                    daemon=True,
                ).start()
            else:
                self.handle(self._pastes.expand(cmd).strip())
                if activity is not None:
                    activity.show_thinking = self.show_thinking

    def _record_history(self, msg: str) -> None:
        if msg and (not self._history or self._history[-1] != msg):
            self._history.append(msg)
        self._history_idx = None
        self._history_saved = ""

    def _browse_history(self, delta: int) -> None:
        """Move through input history (caller holds _input_lock)."""
        if not self._history:
            return
        if delta < 0:
            if self._history_idx is None:
                self._history_saved = self._draft
                self._history_idx = len(self._history) - 1
            elif self._history_idx > 0:
                self._history_idx -= 1
            self._draft = self._history[self._history_idx]
        else:
            if self._history_idx is None:
                return
            if self._history_idx + 1 < len(self._history):
                self._history_idx += 1
                self._draft = self._history[self._history_idx]
            else:
                self._history_idx = None
                self._draft = self._history_saved
                self._history_saved = ""
        self._cursor = len(self._draft)

    def _reset_input(self) -> None:
        """Clear the live input draft and reset history/menu/parallel selection (caller holds _input_lock)."""
        self._draft = ""
        self._cursor = 0
        self._slash_idx = 0
        self._slash_dismissed = False
        self._history_idx = None
        self._history_saved = ""
        self._selected_parallel = None
        self._last_esc_at = 0.0

    def _feed_key(self, data: str) -> None:
        """Update the live input draft or queue a message from raw keystrokes while a reply runs."""
        with self._input_lock:
            self._cursor = max(0, min(self._cursor, len(self._draft)))
            i = 0
            while i < len(data):
                if self._in_paste:
                    self._paste_buf += data[i:]
                    end = self._paste_buf.find("\x1b[201~")
                    if end == -1:
                        break
                    pasted = self._pastes.store(self._paste_buf[:end])
                    remainder = self._paste_buf[end + len("\x1b[201~"):]
                    self._draft = self._draft[:self._cursor] + pasted + self._draft[self._cursor:]
                    self._cursor += len(pasted)
                    self._paste_buf = ""
                    self._in_paste = False
                    self._last_esc_at = 0.0
                    data = remainder
                    i = 0
                    continue
                if data.startswith("\x1b[200~", i):
                    self._in_paste = True
                    self._paste_buf = ""
                    i += len("\x1b[200~")
                    continue
                ch = data[i]
                if ch != "\x1b":
                    self._last_esc_at = 0.0
                if ch in ("\r", "\n"):
                    if self._selected_queued is not None:
                        self._commit_selected_queued(delete_if_empty=True)
                        self._selected_queued = None
                        self._draft = self._saved_draft
                        self._saved_draft = ""
                        self._cursor = len(self._draft)
                    elif self._selected_parallel is not None:
                        if self._selected_parallel in self._parallel_runs:
                            self._viewing_parallel = self._selected_parallel
                            self._selected_parallel = None
                    else:
                        msg = self._draft.strip()
                        self._draft = ""
                        self._cursor = 0
                        self._slash_idx = 0
                        self._slash_dismissed = False
                        if msg:
                            self._record_history(msg)
                            if self._can_run_while_busy(msg):
                                self._immediate_commands.append(msg)
                            else:
                                self._queued.append(msg)
                    i += 1
                elif ch == "\t":
                    if self._selected_queued is None:
                        matches = _match_slash_commands(self._draft)
                        if matches:
                            cmd = matches[self._slash_idx % len(matches)][0]
                            self._draft = cmd
                            self._cursor = len(self._draft)
                            self._slash_idx = 0
                            self._slash_dismissed = False
                    i += 1
                elif ch in ("\x7f", "\x08"):
                    if self._selected_parallel is not None:
                        self._selected_parallel = None
                    elif self._cursor > 0:
                        self._draft = self._draft[:self._cursor - 1] + self._draft[self._cursor:]
                        self._cursor -= 1
                        self._slash_idx = 0
                        self._slash_dismissed = False
                    i += 1
                elif ch == "\x0f":
                    # Ctrl-O: flush any draft and immediately interject queued messages into the running agent
                    if self._selected_queued is not None:
                        self._commit_selected_queued(delete_if_empty=True)
                        self._selected_queued = None
                        self._draft = self._saved_draft
                        self._saved_draft = ""
                    msg = self._draft.strip()
                    self._draft = ""
                    self._cursor = 0
                    self._slash_idx = 0
                    self._slash_dismissed = False
                    if msg:
                        self._record_history(msg)
                        self._queued.append(msg)
                    if any(not m.startswith(("/", "!")) for m in self._queued):
                        self._steer_now.set()
                    i += 1
                elif ch == "\x15":
                    self._draft = ""
                    self._cursor = 0
                    self._slash_idx = 0
                    self._slash_dismissed = False
                    i += 1
                elif ch == "\x01":
                    self._cursor = 0
                    i += 1
                elif ch == "\x05":
                    self._cursor = len(self._draft)
                    i += 1
                elif ch == "\x1b":
                    if data[i + 1:i + 2] == "\x1b" and i + 3 < len(data) and data[i + 2] in ("[", "O") and data[i + 3] in ("A", "B"):
                        self._last_esc_at = 0.0
                        self._move_selected_queued(-1 if data[i + 3] == "A" else 1)
                        i += 4
                    elif i + 1 >= len(data) or data[i + 1] == "\x1b":
                        now = time.monotonic()
                        double_esc = (now - self._last_esc_at) <= 1.0
                        dismissed = False
                        if self._selected_queued is not None:
                            self._selected_queued = None
                            self._draft = self._saved_draft
                            self._saved_draft = ""
                            self._cursor = len(self._draft)
                            dismissed = True
                        elif self._viewing_parallel is not None:
                            self._viewing_parallel = None
                            dismissed = True
                        elif self._selected_parallel is not None:
                            self._selected_parallel = None
                            dismissed = True
                        elif self._btw_panel is not None:
                            self._btw_panel = None
                            dismissed = True
                        elif (
                            not self._slash_dismissed
                            and self._draft.startswith("/")
                            and " " not in self._draft
                            and _match_slash_commands(self._draft)
                        ):
                            self._slash_dismissed = True
                            dismissed = True
                        if double_esc and not dismissed:
                            self._reset_input()
                        else:
                            self._last_esc_at = now
                        i += 1
                    elif data[i + 1] in ("[", "O"):
                        self._last_esc_at = 0.0
                        start = i
                        i += 2
                        while i < len(data) and not ("@" <= data[i] <= "~"):
                            i += 1
                        if i < len(data):
                            i += 1
                        seq = data[start:i]
                        if self._viewing_parallel is not None and not self._draft and self._selected_queued is None and self._selected_parallel is None and seq in ("\x1b[C", "\x1bOC", "\x1b[D", "\x1bOD"):
                            self._swap_parallel_view(1 if seq[-1] == "C" else -1)
                        elif seq in ("\x1b[A", "\x1bOA"):
                            if self._selected_parallel is not None:
                                self._select_parallel(-1)
                            elif self._selected_queued is None and not self._slash_dismissed and _match_slash_commands(self._draft):
                                self._slash_idx -= 1
                            elif self._selected_queued is not None or (self._queued and self._history_idx is None):
                                self._select_queued(-1)
                                self._cursor = len(self._draft)
                            else:
                                self._browse_history(-1)
                        elif seq in ("\x1b[B", "\x1bOB"):
                            if self._selected_queued is None and not self._slash_dismissed and _match_slash_commands(self._draft):
                                self._slash_idx += 1
                            elif self._selected_queued is not None:
                                self._select_queued(1)
                                self._cursor = len(self._draft)
                            elif self._history_idx is not None:
                                self._browse_history(1)
                            elif self._selected_parallel is not None:
                                self._select_parallel(1)
                            elif self._parallel_runs:
                                self._select_parallel(1)
                            elif self._active_activity is not None and self._active_activity.cycle_agent(1):
                                pass
                            else:
                                self._select_queued(1)
                                self._cursor = len(self._draft)
                        elif seq in ("\x1b[D", "\x1bOD"):
                            self._cursor = max(0, self._cursor - 1)
                        elif seq in ("\x1b[C", "\x1bOC"):
                            self._cursor = min(len(self._draft), self._cursor + 1)
                        elif seq in ("\x1b[H", "\x1bOH"):
                            self._cursor = 0
                        elif seq in ("\x1b[F", "\x1bOF"):
                            self._cursor = len(self._draft)
                        elif seq == "\x1b[3~":
                            if self._cursor < len(self._draft):
                                self._draft = self._draft[:self._cursor] + self._draft[self._cursor + 1:]
                                self._slash_idx = 0
                                self._slash_dismissed = False
                        elif seq in ("\x1b[1;5A", "\x1b[5A", "\x1b[1;3A"):
                            self._move_selected_queued(-1)
                        elif seq in ("\x1b[1;5B", "\x1b[5B", "\x1b[1;3B"):
                            self._move_selected_queued(1)
                    else:
                        i += 1
                elif ch >= " ":
                    if self._selected_parallel is not None and ch == "x":
                        self._stop_selected_parallel()
                    elif self._selected_parallel is not None and ch == "d":
                        self._dismiss_selected_parallel()
                    else:
                        if self._selected_parallel is not None:
                            self._selected_parallel = None
                        self._draft = self._draft[:self._cursor] + ch + self._draft[self._cursor:]
                        self._cursor += 1
                        self._slash_idx = 0
                        self._slash_dismissed = False
                    i += 1
                else:
                    i += 1

    def _drain_interjections(self) -> List[str]:
        """Pop non-command queued messages to interject into the running agent."""
        with self._input_lock:
            self._steer_now.clear()
            if not self._queued or self._selected_queued is not None:
                return []
            keep: deque[str] = deque()
            out: List[str] = []
            while self._queued:
                msg = self._queued.popleft()
                if msg.startswith(("/", "!")):
                    keep.append(msg)
                else:
                    out.append(self._pastes.expand(msg))
            self._queued = keep
            return out

    def _watch(self, event, start):
        """Run start(activity) in the background, showing its progress, then the reply."""
        def _snapshot_input() -> Tuple[str, List[str], Optional[int], Dict[str, Any]]:
            with self._input_lock:
                return (
                    self._draft,
                    list(self._queued),
                    self._selected_queued,
                    {
                        "cursor": self._cursor,
                        "slash_idx": self._slash_idx,
                        "slash_dismissed": self._slash_dismissed,
                        "history_pos": (self._history_idx + 1, len(self._history)) if self._history_idx is not None else None,
                        "btw": dict(self._btw_panel) if self._btw_panel else None,
                        "parallel": self._parallel_snapshot(),
                        "selected_parallel": self._selected_parallel,
                        "viewing_parallel": self._viewing_parallel,
                    },
                )

        input_box = _snapshot_input if self.console.is_terminal else None
        activity = Activity(self.console, self.show_thinking, self.reports, input_box=input_box)
        self._active_activity = activity
        with self._input_lock:
            self._in_watch = True
        self.reports.status("working", "Working", force=True)
        questions: "queue.Queue[Dict[str, Any]]" = queue.Queue()

        def ask(question: str, choices: Optional[List[str]]) -> str:
            # From the request's thread: the main thread asks (it owns the screen and the keyboard)
            asked = {"question": question, "choices": choices, "answer": None, "done": threading.Event()}
            questions.put(asked)
            asked["done"].wait()
            return asked["answer"]

        self._steer_now.clear()

        def work(activity):
            with asking(ask), steering(self._drain_interjections, self._steer_now):
                start(activity)

        worker = threading.Thread(target=work, args=(activity,), daemon=True)
        worker.start()

        fd = None
        old_term = None
        if self.interactive:
            try:
                import select
                import termios
                import tty
                fd = sys.stdin.fileno()
                old_term = termios.tcgetattr(fd)
                tty.setcbreak(fd)
                sys.stdout.write("\x1b[?2004h")
                sys.stdout.flush()
            except Exception:
                fd, old_term = None, None

        decoder = codecs.getincrementaldecoder("utf-8")("replace")

        def drain_questions(live):
            while not questions.empty():
                if fd is not None and old_term is not None:
                    sys.stdout.write("\x1b[?2004l")
                    sys.stdout.flush()
                    termios.tcsetattr(fd, termios.TCSADRAIN, old_term)
                try:
                    self._answer(questions.get(), live, activity, event)
                finally:
                    if fd is not None and old_term is not None:
                        tty.setcbreak(fd)
                        sys.stdout.write("\x1b[?2004h")
                        sys.stdout.flush()

        resized = threading.Event()
        prev_sigwinch = None
        if self.console.is_terminal and hasattr(signal, "SIGWINCH") and threading.current_thread() is threading.main_thread():
            def _on_winch(_signum, _frame):
                resized.set()
            prev_sigwinch = signal.signal(signal.SIGWINCH, _on_winch)

        def _handle_interrupt() -> bool:
            """First Ctrl+C requests cooperative stop; a second Ctrl+C detaches from a stuck worker."""
            if event.cancel.is_set():
                if not event.error:
                    event.error = {"stopped": True, "message": "Stopped by user"}
                return True
            event.cancel.set()
            activity.stopping = True
            return False

        def wait(live=None):
            last_size = (self.console.width, self.console.height)
            while worker.is_alive():
                try:
                    cur_size = (self.console.width, self.console.height)
                    if resized.is_set() or cur_size != last_size:
                        resized.clear()
                        last_size = cur_size
                        if live is not None:
                            _handle_live_resize(live, self.console, screen=False)
                            live.refresh()
                    drain_questions(live)
                    if fd is not None:
                        ready, _, _ = select.select([fd], [], [], 0.05)
                        if ready and questions.empty():
                            raw = os.read(fd, 4096)
                            if raw:
                                text = decoder.decode(raw)
                                if "\x03" in text:
                                    if _handle_interrupt():
                                        break
                                    text = text.replace("\x03", "")
                                if text:
                                    self._feed_key(text)
                                    self._drain_immediate_commands(activity)
                    else:
                        worker.join(0.1)
                    self._drain_immediate_commands(activity)
                    if self._viewing_parallel is None:
                        activity.flush_buffered()
                    drain_questions(live)
                except KeyboardInterrupt:
                    if _handle_interrupt():
                        break

        try:
            if self.console.is_terminal:
                with Live(activity, console=self.console, refresh_per_second=10, transient=True,
                          redirect_stdout=False, redirect_stderr=False) as live:
                    wait(live)
                    live.update(Text(""))
            else:
                # Into a file or a pipe: no status line, which would write a frame ten times a second
                wait()
        finally:
            if prev_sigwinch is not None:
                signal.signal(signal.SIGWINCH, prev_sigwinch)
            self._active_activity = None
            with self._input_lock:
                self._in_watch = False
                self._viewing_parallel = None
                if self._selected_queued is not None:
                    self._commit_selected_queued(delete_if_empty=False)
                    self._selected_queued = None
                    self._draft, self._saved_draft = self._saved_draft, ""
            if fd is not None and old_term is not None:
                sys.stdout.write("\x1b[?2004l")
                sys.stdout.flush()
                termios.tcsetattr(fd, termios.TCSADRAIN, old_term)
        activity.flush_buffered()
        self.last = event
        self._count(activity)
        self.print_reply(event, activity)
        return event

    def _answer(self, asked: Dict[str, Any], live, activity: Activity, event) -> None:
        """Ask the person a question a tool asked (human.ask_user), with the status line paused."""
        if live is not None:
            live.stop()
        choices = asked["choices"]
        # Waiting for the person: an approval when it's yes or no, else a question
        approval = bool(choices) and any(c.lower().startswith("yes") for c in choices)
        first = next((l.strip() for l in str(asked["question"]).splitlines() if l.strip()), "A question")
        command = next((l.strip() for l in str(asked["question"]).splitlines() if l.strip().startswith("$ ")), "")
        self.reports.status("blocked", f"{first} {command}".strip(), kind="permission" if approval else "question",
                            force=True)
        self.console.print(Text.assemble(("⏺ ", "yellow"), ("Question", "bold yellow")))
        for line in str(asked["question"]).strip().splitlines():
            self.console.print(Text("  " + line))
        try:
            if not self.interactive:
                if choices:
                    listed = "  ".join(f"{n}. {c}" for n, c in enumerate(choices, 1))
                    self.console.print(Text(f"  {listed}   (or type what to do instead)", style="dim"))
                line = sys.stdin.readline()
                if not line:
                    raise EOFError
                answer = pick(line.rstrip("\n"), choices) or "(no answer)"
            elif choices and self.console.is_terminal:
                picked = self._choose(choices)
                if picked is None:
                    # Explicitly chose "Other": read without main chat history and don't prefix-match choices
                    answer = input("  › ").strip() or "(no answer)"
                else:
                    answer = picked
            else:
                if choices:
                    listed = "  ".join(f"{n}. {c}" for n, c in enumerate(choices, 1))
                    self.console.print(Text(f"  {listed}   (or type what to do instead)", style="dim"))
                answer = pick(input("  › "), choices) or "(no answer)"
        except (KeyboardInterrupt, EOFError):
            # Ctrl+C here stops the request, as it does anywhere else while it runs
            event.cancel.set()
            activity.stopping = True
            answer = "(the person stopped the request instead of answering)"
        self.console.print(Text.assemble(("  ⎿  ", "dim"), (answer, "bold")))
        asked["answer"] = answer
        asked["done"].set()
        self.reports.status("working", "Working", force=True)
        if live is not None:
            live.start()

    def _choose(self, choices: List[str], read_key=None, write=None, allow_other: bool = True) -> Optional[str]:
        """
        Interactive arrow-key menu for `choices`, optionally with a final numbered option to type a custom answer.
        Returns the chosen string, or None when the user picks "Other (type what to do instead)".
        Raises KeyboardInterrupt on Esc / Ctrl+C / Ctrl+D.
        """
        items = list(choices) + (["Other (type what to do instead)"] if allow_other else [])
        if read_key is not None:
            return self._choose_loop(choices, items, read_key, write or (lambda _s: None))

        try:
            import select
            import termios
            import tty
        except ImportError:
            listed = "  ".join(f"{n}. {c}" for n, c in enumerate(choices, 1))
            self.console.print(Text(f"  {listed}   (or type what to do instead)", style="dim"))
            return pick(input("  › "), choices) or "(no answer)"

        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)

        def _read_tty_key() -> str:
            ch = os.read(fd, 1)
            if not ch or ch == b"\x04":
                return "c-d"
            if ch == b"\x03":
                return "c-c"
            if ch in (b"\r", b"\n"):
                return "enter"
            if ch == b"\t":
                return "tab"
            if ch == b"\x1b":
                if not select.select([fd], [], [], 0.05)[0]:
                    return "escape"
                b1 = os.read(fd, 1)
                if b1 == b"[":
                    b2 = os.read(fd, 1) if select.select([fd], [], [], 0.05)[0] else b""
                    if b2 == b"A":
                        return "up"
                    if b2 == b"B":
                        return "down"
                    if b2 == b"Z":
                        return "s-tab"
                elif b1 == b"O":
                    b2 = os.read(fd, 1) if select.select([fd], [], [], 0.05)[0] else b""
                    if b2 == b"A":
                        return "up"
                    if b2 == b"B":
                        return "down"
                return ""
            return ch.decode("utf-8", errors="ignore")

        def _write(s: str) -> None:
            sys.stdout.write(s)
            sys.stdout.flush()

        tty.setraw(fd)
        try:
            return self._choose_loop(choices, items, _read_tty_key, _write)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)

    @staticmethod
    def _choose_loop(choices: List[str], items: List[str], read_key, write) -> Optional[str]:
        index = 0
        total_lines = len(items) + 1
        max_num = min(len(items), 9)
        drawn = False

        def render() -> None:
            nonlocal drawn
            buf = [f"\r\x1b[{total_lines - 1}A"] if drawn else []
            for i, label in enumerate(items):
                num = f"{i + 1}. "
                if i == index:
                    buf.append(f"\x1b[2K\x1b[1;36m  ❯ {num}{label}\x1b[0m\r\n")
                else:
                    buf.append(f"\x1b[2K    {num}{label}\r\n")
            buf.append(f"\x1b[2K\x1b[2m  ↑/↓ choose · enter confirm · 1-{max_num} quick pick · esc cancel\x1b[0m")
            write("".join(buf))
            drawn = True

        def erase() -> None:
            if drawn:
                write(f"\r\x1b[{total_lines - 1}A\x1b[J")

        try:
            render()
            while True:
                key = read_key()
                if key in ("up", "k", "s-tab"):
                    index = (index - 1) % len(items)
                    render()
                elif key in ("down", "j", "tab"):
                    index = (index + 1) % len(items)
                    render()
                elif key == "enter":
                    return None if index == len(choices) else choices[index]
                elif key in ("c-c", "c-d", "escape"):
                    raise KeyboardInterrupt()
                elif len(key) == 1 and "1" <= key <= str(max_num):
                    idx = int(key) - 1
                    return None if idx == len(choices) else choices[idx]
        finally:
            erase()

    def print_reply(self, event, activity: Activity) -> None:
        elapsed = time.monotonic() - activity.started
        if event.error and event.error.get("stopped"):
            self.reports.status("idle", "Paused", force=True)
        elif event.error:
            self.reports.status("error", str(event.error.get("message", "Failed")), force=True)
        else:
            reply = next((l.strip(" #*") for l in str(event.response or "").splitlines() if l.strip()), "Done")
            self.reports.status("done", reply, force=True)
        if event.error and event.error.get("stopped"):
            self.console.print(Text.assemble(("⏺ ", "yellow"), ("Paused", "bold yellow"),
                                              (f" during {event.error['step']}" if event.error.get("step") else "", "dim"),
                                              ("  /resume carries on from there", "dim")))
        elif event.error:
            where = f"  (flow {event.error['flow']}, step {event.error['step']})" if event.error.get("step") else ""
            self.console.print(Text.assemble(("⏺ ", "red"), (event.error["message"], "red"), (where, "dim")))
            self.console.print(Text("  Fix the cause, then /resume runs it again from that step", style="dim"))
        elif not event.responded:
            self.console.print(Text.assemble(("⏺ ", "yellow"), ("No reply: nothing in the deployment leads back to "
                                                              f"the terminal node {self.node}", "yellow")))
        else:
            self.console.print()
            grid = Table.grid(padding=(0, 1))
            grid.add_column(width=1, no_wrap=True)
            grid.add_column()
            grid.add_row(Text("⏺", style=f"bold {ACCENT}"), Markdown(event.response or "*(empty answer)*"))
            self.console.print(grid)
        footer = [duration(elapsed), f"{activity.steps} step{'s' if activity.steps != 1 else ''}"]
        if activity.input_tokens:
            footer.append(f"{tokens(activity.input_tokens)} tokens sent")
        if activity.output_tokens:
            footer.append(f"{tokens(activity.output_tokens)} written")
        if activity.cost:
            footer.append(money(activity.cost))
        footer.append("/trace for every step")
        self.console.print(Text("  " + " · ".join(footer), style="dim"))
        self.console.print()

    # ---------- /trace ----------

    def print_trace(self) -> None:
        if self.last is None or not self.last.trace:
            self.console.print(Text("  Nothing to show yet: send a message first", style="dim"))
            return
        for flow in self.last.trace:
            self.console.print(Rule(Text(f"flow {flow['flow']}", style="bold"), style="dim", align="left"))
            for entry in flow.get("steps") or []:
                self._trace_step(entry, 0)

    def _trace_step(self, st: Dict[str, Any], depth: int) -> None:
        pad = lambda r, extra=0: Padding(r, (0, 0, 0, depth * 2 + extra))
        if st.get("step") is None:
            self.console.print(pad(Text(str(st.get("error")), style="red")))
            return
        name = st.get("agent") or st["step"]
        details = [d for d in [
            f"as {st['step']}" if st.get("agent") and st["step"] != st.get("agent") else None,
            st.get("model") or (st.get("type") if not st.get("agent") else None),
            f"round {st['round']}" if (st.get("round") or 1) > 1 else None,
            duration(st.get("elapsed", 0)),
            f"context {tokens(st['tokens']['context_used'])}/{tokens(st['tokens']['context'])}"
            if st.get("tokens") and st["tokens"].get("context") else None,
        ] if d]
        self.console.print(pad(Text.assemble(("⏺ ", ACCENT), (name, "bold"), ("  " + " · ".join(details), "dim"))))
        if st.get("thinking"):
            self.console.print(pad(Text("✻ " + clip(st["thinking"], 300), style="dim italic"), 2))
        for call in st.get("tool_calls") or []:
            self.console.print(pad(Text.assemble(("⏺ ", "red" if call.get("is_error") else "green"), (call["name"], "bold"),
                                                 f"({short_args(call.get('arguments'))})"), 2))
            result = str(call.get("result") or "").strip().splitlines()
            shown = "\n".join(result[:6]) + (f"\n… +{len(result) - 6} lines" if len(result) > 6 else "")
            self.console.print(pad(Text("⎿  " + (shown or "(nothing)"), style="dim"), 4))
        for warning in st.get("warnings") or []:
            self.console.print(pad(Text("⚠ " + warning, style="yellow"), 2))
        if st.get("error"):
            self.console.print(pad(Text("✕ " + st["error"], style="red"), 2))
        for inner in st.get("trace") or []:
            self._trace_step(inner, depth + 1)
        output = str(st.get("output") or "").strip()
        if output:
            lines = output.splitlines()
            shown = "\n".join(lines[:20]) + (f"\n… +{len(lines) - 20} lines" if len(lines) > 20 else "")
            self.console.print(pad(Text(shown), 2))
        if st.get("route"):
            to = "done" if st["route"]["to"] == "@exit" else st["route"]["to"]
            self.console.print(pad(Text.assemble(("⎿  ", "dim"), (st["route"]["label"], f"bold {ACCENT}"), f" → {to}",
                                                 (f"  ({st['route']['how']})", "dim")), 2))
        elif st.get("next"):
            self.console.print(pad(Text("⎿  → " + ", ".join(st["next"]), style="dim"), 2))
