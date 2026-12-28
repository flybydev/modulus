# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
import os
import re
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol

from rich.cells import cell_len
from rich.console import Console, Group
from rich.markdown import Markdown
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
    NODE,
    TOOL,
    _format_live_line,
    _match_slash_commands,
    _segments_to_text,
    append_log,
    clip,
    clip_cells,
    diff_lines,
    duration,
    first_rows,
    inline_markdown,
    short_args,
    tokens,
    without_route,
)
from modulus.core.resources.runtime.terminal.rounds import Round, ask_flow
from modulus.core.resources.runtime.terminal.state import Running, chain_name
from modulus.core.resources.runtime.terminal.views import AgentView

if TYPE_CHECKING:
    from modulus.core.resources.runtime.terminal.task import _TaskConsole
    from modulus.core.resources.runtime.terminal.textual_app import _TextualConsoleProxy

# Words in a result's last line that say how it went
VERDICT_BAD = re.compile(r"\b(failed|failures?|errors?|error:|exit code [1-9]|FAIL)\b", re.IGNORECASE)
VERDICT_GOOD = re.compile(r"\b(passed|ok|success(ful)?|done)\b", re.IGNORECASE)
# How much of an answer that was sent back the transcript shows, in lines on the screen
EARLIER_LINES = 12


def _is_json(text: str) -> bool:
    """Whether an agent's answer is data for the next step rather than words for a person."""
    try:
        return isinstance(json.loads(text), (dict, list))
    except ValueError:
        return False


class StatusReports(Protocol):
    """What Activity needs of its reports: TerminalReports, or the chat's per-task proxy in front of it."""

    def status(self, state: str, msg: str = "", /) -> None: ...


# Supplies the input box drawn under a running reply: (draft, queued), optionally followed by the selected
# queued message and a dict of the rest of the chrome's state (cursor, tasks, /btw ...)
InputBox = Callable[[], "tuple[str, list[str], *tuple[Any, ...]]"]


def hint_line(hint: str, mode: str | None) -> Text:
    """The line under the input box: the chat's mode, when its flow declares one, then the keys that apply."""
    return Text.assemble((mode, "bold"), (f" · {hint.strip()}", "dim")) if mode else Text(hint, style="dim")


def background_text(shells: int | None, monitors: int | None) -> str:
    """What runs in the background, for the bar: `· 1 shell · 2 monitors`, and nothing when nothing does."""
    counted = ((shells or 0, "shell"), (monitors or 0, "monitor"))
    return " ".join(f"· {n} {noun}{'' if n == 1 else 's'}" for n, noun in counted if n)


def background_bar(counts: dict[str, int], chosen: str = "") -> Text | None:
    """The counts, then the shell or monitor that's shown: `· 1 shell · 2 monitors  [shell p1]`. None without either."""
    text = background_text(counts.get("shell_count"), counts.get("monitor_count"))
    if not text and not chosen:
        return None
    bar = Text.assemble((f"  {text}" if text else "", "dim"))
    if chosen:
        bar.append("  ")
        bar.append(f"[{chosen}]", style=f"bold {ACCENT}")
    return bar


def agents_bar(labels: list[str], shown: int | None, finished: str = "") -> Text:
    """
    The entries as `[coding › code]  2: explore`, the one that's `shown` in brackets; `finished` is the agent that
    is shown but has ended, so isn't an entry any more.
    """
    # The text's own style would apply to every part added after it
    bar = Text.assemble(("  agents (↓ switch): ", "dim"))
    parts = [(f"{idx + 1}: {label}" if idx else label, idx == shown) for idx, label in enumerate(labels)]
    if finished:
        parts.append((f"{finished} · finished", True))
    for idx, (label, chosen) in enumerate(parts):
        bar.append("  " if idx else "")
        bar.append(f"[{label}]" if chosen else label, style=f"bold {ACCENT}" if chosen else "dim")
    return bar


class Activity:
    """
    Prints a request's progress events (see Flow.run) as they arrive, and renders the status line
    below them (it's the renderable of a rich Live). Events come from the thread running the request.
    """

    # The console may be a stand-in that forwards to a rich Console: a task's (it keeps the task's transcript) or
    # the Textual app's
    def __init__(self, console: "Console | _TaskConsole | _TextualConsoleProxy", show_thinking: bool = True,
                 reports: StatusReports | None = None, input_box: InputBox | None = None):
        self.console = console
        self.show_thinking = show_thinking
        # The terminal's tab status (OSC 7501), kept up to date with what's running
        self.reports = reports
        # Optional (draft, queued) supplier so the input box stays visible while a reply is running
        self.input_box = input_box
        self.btw_layout: dict[str, int] | None = None
        # The task's live shells and monitors (Background.counts), for the bar
        self.background_counts: Callable[[], dict[str, int]] | None = None
        # The one of them that's shown in place of the transcript (Entry.label), if one is
        self.background_chosen = ""
        # Not on screen (a log file): each step gets the time it started, to follow a long run
        self.timestamps = not console.is_terminal
        self.running: list[Running] = []
        # The step of its plan each flow step's agent last reported, for when the flow comes back to it
        self._current_steps: dict[tuple[Any, Any], str] = {}
        # The request's top-level steps so far, for the line of steps above the status: [name, "running" |
        # "done" | "error", its title, whether it's plumbing]
        self.trail: list[list[Any]] = []
        # What people see the step that started last called: None when it has no title, "" when it isn't shown itself
        self.at_work: str | None = None
        # Steps that aren't agents (a flow's functions, templates and replies) are plumbing: people follow the
        # agents, and the answer comes at the end. /trace shows every step; MODULUS_SHOW_STEPS=1 prints them here
        self.show_steps = os.environ.get("MODULUS_SHOW_STEPS") == "1"
        # The start of an answer that went on to another step, printed only if an agent picks it up next (an
        # answer that goes on to plumbing comes back whole at the end)
        self._held_preview: tuple[int, str] | None = None
        # What the flow steps answered so far, by (depth, flow), as the chat's `rounds` function reads a trace, and how
        # many of its rounds the transcript has
        self._answered: dict[tuple[int, Any], list[dict[str, Any]]] = {}
        self._rounds_shown: dict[tuple[int, Any], int] = {}
        # The `rounds` function failed, or took too long: it isn't asked again
        self._rounds_failed = False
        self.started = time.monotonic()
        self.steps = 0
        self.output_tokens = 0
        # Prompt tokens of every model call: each call sends the conversation so far, so this is most of the cost
        self.input_tokens = 0
        # Dollars by agent, for /cost
        self.cost_by_agent: dict[str, float] = {}
        # Questions and approvals this request put to the person
        self.questions = 0
        # Dollars the request's model calls cost so far, for models with known prices
        self.cost = 0.0
        # (sent, written, dollars) a resumed run had spent before this request (usage_carried)
        self.carried: tuple[int, int, float] = (0, 0, 0.0)
        self.stopping = False
        # The agent beside the lead that's shown, chosen with ↓ or in the dashboard; None for the lead's chain. It
        # stays shown once it has finished, until the person moves
        self._selected: Running | None = None
        self.lock = threading.RLock()
        # One spinner for the whole request: it animates by how long ago it was first drawn
        self.spinner = Spinner("dots", style=ACCENT)
        # The status as last drawn, shown when it can't be drawn afresh (see __rich__)
        self._frame = Text("")
        # Prints collected during on_event while holding self.lock, flushed after releasing it
        self._pending_emits: list[tuple[tuple[int, ...], bool, tuple[Any, ...]]] | None = None
        # Whose event is being handled, and whether only that agent's own view shows what it prints
        self._printing: Running | None = None
        self._quiet = False

    def _emit(self, *args) -> None:
        line = (self._printing.path if self._printing is not None else (), self._quiet, args)
        if self._pending_emits is not None:
            self._pending_emits.append(line)
            return
        self._put(*line)

    def _put(self, agents: tuple[int, ...], quiet: bool, args: tuple[Any, ...]) -> None:
        # Only a task's console keeps whose line it is; anywhere else there's just the whole request
        print_from = getattr(type(self.console), "print_from", None)
        if print_from is not None:
            print_from(self.console, agents, *args, quiet=quiet)
        elif not quiet:
            self.console.print(*args)

    # ---------- what's running, and which of it is shown ----------

    def entries(self) -> list[list[Running]]:
        """
        What's running, as the chains of work it makes up: the lead's first (a flow, the flow or agent in its
        current step, and so on down), then one for each agent running beside it, in the order they started.
        """
        chains: list[list[Running]] = []
        with self.lock:
            # Plumbing last: it's part of a chain when nothing else is, and never an entry beside the lead
            for state in sorted(self.running, key=lambda s: s.hidden):
                parent = None if state.helper else next(
                    (c for c in chains if not c[-1].is_agent and c[-1].depth == state.depth - 1
                     and c[-1].subflow in (None, state.flow)), None)
                if parent is not None:
                    parent.append(state)
                elif not state.hidden or not chains:
                    chains.append([state])
        return chains

    @property
    def view_index(self) -> int:
        """Which of entries() is shown: the lead's chain (0), also once the selected agent has finished."""
        return next((n for n, chain in enumerate(self.entries()) if any(s is self._selected for s in chain)), 0)

    def select(self, state: Running | None) -> None:
        """Show the entry `state` is part of; None for the lead's chain."""
        with self.lock:
            chain = next((c for c in self.entries()[1:] if any(s is state for s in c)), None)
            self._selected = chain[0] if chain else None

    def cycle_agent(self, delta: int = 1) -> bool:
        """
        Show the next of entries(), or the whole request again after an agent that has finished. False when nothing
        runs beside the lead, so there's nothing to switch to.
        """
        with self.lock:
            entries = self.entries()
            shown = self.view_index
            if self._selected is not None and shown == 0:
                # It finished, or the lead did and it's the first entry now
                self._selected = None
                return True
            if len(entries) < 2:
                return False
            self.select(entries[(shown + delta) % len(entries)][0])
            return True

    def on_last_agent(self) -> bool:
        """Whether ↓ has been through every agent at work: what comes after them is next."""
        with self.lock:
            shown = self.view_index
            # After a chosen agent that has finished comes the whole request
            return shown >= len(self.entries()) - 1 and (shown > 0 or self._selected is None)

    def view(self) -> AgentView | None:
        """The chosen agent's own transcript; None for the whole request."""
        with self.lock:
            head = self._selected
            if head is None:
                return None
            shown = self.view_index
            return AgentView(head.id, head.label or head.name, head.helper, finished=head.ended is not None,
                             last=shown == 0 or shown == len(self.entries()) - 1)

    def agents(self) -> list[dict[str, Any]]:
        """The entries, the lead's chain first, for an attached viewer, which draws its own bar."""
        with self.lock:
            entries = self.entries()
            # With only the lead there's no bar, so what it's doing would be sent for nothing
            return [{"id": chain[0].id, "name": " › ".join(s.name for s in chain), "helper": chain[0].helper,
                     **({"title": chain_name(chain) or "request"} if any(s.title is not None for s in chain) else {}),
                     "status": self._status(chain[-1]) if len(entries) > 1 else ""} for chain in entries]

    @staticmethod
    def _status(state: Running) -> str:
        """What an agent is doing, without the times, so it changes only when that does."""
        doing = state.tool or ("writing" if state.text else "thinking" if state.think_started is not None else "waiting")
        return " · ".join(part for part in (
            state.current_step or state.purpose, doing,
            f"turn {state.turn}/{state.max_turns}" if state.turn > 1 else "",
            f"context {tokens(state.context_used)}" if state.context_used else "") if part)

    # ---------- printing ----------

    def _print(self, depth: int, *parts, style: str | None = None) -> None:
        # A line with a marker (the "⏺" of a step or tool call) wraps under the text after it rather than at the
        # left edge, so on a narrow screen (a phone) each call still reads as one block
        marker = next((i for i, part in enumerate(parts) if isinstance(part, tuple) and part[0] == "⏺ "), None)
        if marker is None:
            self._emit(Padding(Text.assemble(*parts, style=style or ""), (0, 0, 0, depth * 2)))
            return
        grid = Table.grid(padding=0)
        grid.add_column(no_wrap=True)
        grid.add_column(overflow="fold")
        grid.add_row(Text.assemble(*parts[:marker + 1], style=style or ""),
                     Text.assemble(*parts[marker + 1:], style=style or ""))
        self._emit(Padding(grid, (0, 0, 0, depth * 2)))

    def _find(self, e: dict[str, Any]) -> Running | None:
        for state in reversed(self.running):
            if state.step == e.get("step") and state.flow == e.get("flow") and state.helper == e.get("helper"):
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

    def _parent(self, e: dict[str, Any]) -> Running | None:
        """The running step that the one starting with `e` works for: a helper's caller, or the flow step around it."""
        helper, within = e.get("helper"), e.get("within") or []
        above = [s for s in reversed(self.running) if s.depth == e.get("depth", 0) - 1]
        if helper is None:
            return next((s for s in above if s.helper is None and not s.is_agent
                         and s.subflow in (None, e.get("flow"))), None)
        # A step of a flow that a helper runs has that helper's id
        inside = next((s for s in above if s.helper == helper), None)
        if inside is not None or within:
            return inside or next((s for s in above if s.helper == within[-1]), None)
        return next((s for s in above if s.helper is None and s.is_agent and s.flow == e.get("flow")
                     and s.name in (e.get("from") or [])), None)

    def on_event(self, e: dict[str, Any]) -> None:
        pending: list[tuple[tuple[int, ...], bool, tuple[Any, ...]]] = []
        status_doing: str | None = None
        # Before the lock, which drawing the screen needs too: the flow's function may take its time
        sent_back = self._sent_back(e)
        with self.lock:
            prev_pending = self._pending_emits
            self._pending_emits = pending
            self._printing, self._quiet = self._find(e), bool(e.get("in_background"))
            try:
                if sent_back:
                    self._print_rounds(e.get("depth", 0), sent_back)
                handler = getattr(self, "_on_" + str(e.get("event")), None)
                if handler is not None:
                    handler(e)
                if self.reports is not None and not self._quiet \
                        and e.get("event") in ("step", "tool", "tool_done", "step_done"):
                    state = next((s for s in reversed(self.running) if not s.background), None)
                    if state is not None:
                        who = state.shown_name
                        status_doing = ("Working" if not who else
                                        f"{who}: {state.purpose}" if state.tool and state.purpose else
                                        f"{who} is calling {state.tool}" if state.tool else
                                        f"{who} is working")
            finally:
                self._pending_emits = prev_pending
                self._printing, self._quiet = None, False
        for line in pending:
            self._put(*line)
        if status_doing is not None and self.reports is not None:
            self.reports.status("working", status_doing)

    # ---------- the answers of earlier rounds ----------

    def _ask_rounds(self, answered: list[dict[str, Any]]) -> list[Round] | None:
        """The rounds the chat's `rounds` function finds in these steps, none when it fails; None without a function."""
        hook = getattr(type(self.console), "hook", None)
        if hook is None or self._rounds_failed:
            return None if hook is None else []
        without: list[bool] = []

        def find() -> Any:
            function = hook(self.console, "rounds")
            without.append(function is None)
            return function
        rounds, problem = ask_flow(find, answered)
        self._rounds_failed = bool(problem)
        return None if without == [True] else rounds

    def _sent_back(self, e: dict[str, Any]) -> list[Round]:
        """
        The answers that this event shows to be an earlier round's, and that aren't in the transcript yet: an agent
        starts because the last one was sent back, or a newer answer than it has come.
        """
        kind = e.get("event")
        if kind not in ("step", "step_done") or e.get("helper") is not None or e.get("in_background"):
            return []
        key = (e.get("depth", 0), e.get("flow"))
        if kind == "step" and e.get("subflow"):
            # Run again, that flow has rounds of its own
            inner = (key[0] + 1, e["subflow"])
            self._answered.pop(inner, None)
            self._rounds_shown.pop(inner, None)
        answered = self._answered.setdefault(key, [])
        if kind == "step_done":
            answered.append({"step": e.get("step"), "agent": e.get("agent"), "round": e.get("round") or 1,
                             "output": str(e.get("answer") or e.get("preview") or "").strip()})
        if not e.get("agent") or sum(bool(s["agent"] and s["output"]) for s in answered) < (1 if kind == "step" else 2):
            return []
        rounds = self._ask_rounds(answered)
        if rounds is None:
            return []
        shown = self._rounds_shown.get(key, 0)
        # What the agent that starts said the last time
        before = next((s for s in reversed(answered) if s["step"] == e.get("step")), None) if kind == "step" else None
        if rounds:
            again = before is not None and before["output"] == rounds[-1].answer
            if kind == "step_done" or not (again or self._just_sent_back(rounds, answered)):
                rounds = rounds[:-1]
            found = [one for one in rounds if one.round > shown]
        elif before is not None and before["output"] and not _is_json(before["output"]):
            # The function can't say (it failed, or a resumed run's first steps aren't here): only that it's back
            found = [Round(max(before["round"], shown + 1), before["output"])]
        else:
            found = []
        if found:
            self._rounds_shown[key] = found[-1].round
        return found

    def _just_sent_back(self, rounds: list[Round], answered: list[dict[str, Any]]) -> bool:
        """
        Whether the step before this one sent the last answer back. A reason from longer ago doesn't count: the person may
        have accepted what failed since, and the work goes on to its commit.
        """
        if not rounds[-1].why:
            return False
        earlier = self._ask_rounds(answered[:-1]) or []
        return len(earlier) == len(rounds) and not earlier[-1].why

    def _print_rounds(self, depth: int, rounds: list[Round]) -> None:
        """Answers that were sent back, above what follows them: quiet, and only the start of a long one."""
        # The start of the same answer, which has it whole now
        self._held_preview = None
        for one in rounds:
            self._emit()
            self._print(depth + 1, (f"Round {one.round}{f', then {one.why}' if one.why else ''}:", "dim"))
            indent = (depth + 2) * 2
            shown, more = first_rows(one.answer, max(self.console.width - indent, 20), EARLIER_LINES)
            self._emit(Padding(Text(shown, style="dim italic"), (0, 0, 0, indent)))
            if more:
                self._print(depth + 2, (f"… {more} more line{'' if more == 1 else 's'}: /trace shows all of it", "dim"))

    def _on_interject(self, e):
        text = str(e.get("text") or "").strip()
        if text:
            self._print(0, ("❯ ", f"bold {ACCENT}"), (clip(text.replace("\n", " "), max(self.console.width - 6, 10)), "bold"))

    def _on_step(self, e):
        depth = e.get("depth", 0)
        is_agent = bool(e.get("agent"))
        name = e.get("agent") or e.get("step")
        hidden = not is_agent and not e.get("subflow") and not self.show_steps
        state = Running(e.get("flow"), e.get("step"), name, is_agent, depth, time.monotonic(), hidden=hidden,
                        subflow=e.get("subflow"), helper=e.get("helper"),
                        background=bool(e.get("background") or e.get("in_background")), parent=self._parent(e),
                        # Only for a later round: another helper of the same tool starts on a task of its own
                        current_step=self._current_steps.get((e.get("flow"), e.get("step")), "")
                        if (e.get("round") or 1) > 1 else "", title=e.get("title"))
        self.running.append(state)
        self._printing = state
        self.steps += 1
        if not state.helper:
            self.at_work = state.title or (self.at_work or "" if not state.label else None)
        if hidden or state.title == "":
            if depth == 0:
                self.trail.append([e.get("step") or name, "running", state.title, hidden])
            return
        if not self._quiet:
            if self._held_preview is not None and is_agent:
                held_depth, held = self._held_preview
                self._print(held_depth, (clip(held, 110), "dim italic"))
            self._held_preview = None
        details = []
        if state.title is not None:
            pass        # what it's called in the project's files is in /trace
        elif is_agent and e.get("step") != e.get("agent"):
            details.append(f"as {e['step']}")
        elif e.get("subflow"):
            details.append(f"runs flow {e['subflow']}")
        elif not is_agent:
            details.append(str(e.get("type")))
        if (e.get("round") or 1) > 1:
            details.append(f"round {e['round']}")
        if e.get("background"):
            details.append("in the background")
        if depth == 0:
            # A little air between the request's steps
            if self.trail:
                self._emit()
            self.trail.append([e.get("step") or name, "running", state.title, hidden])
        if state.repeats and not details:
            return
        when = time.strftime("%H:%M:%S ") if self.timestamps else ""
        color = ACCENT if is_agent else NODE
        self._print(depth, (when, "dim"), ("⏺ ", color), (state.label, f"bold {color}" if is_agent else "bold"),
                    ("  " + " · ".join(details) if details else "", "dim"))

    def _on_resumed(self, e):
        waiting = ", ".join(e.get("pending") or []) or "the end"
        around = next((s for s in reversed(self.running) if s.subflow is not None and s.subflow == e.get("flow")), None)
        # The steps to come are named only where their own lines are
        name, then = (str(e.get("flow")), f", next {waiting}") if around is None or around.title is None else (around.title, "")
        self._print(e.get("depth", 0), ("↻ ", ACCENT), (f"{name}  " if name else "", "bold"),
                    (f"carrying on: {e.get('done', 0)} step{'' if e.get('done') == 1 else 's'} done before{then}", "dim"))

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
            state.model_started = time.monotonic()

    def _on_current_step(self, e):
        state = self._find(e)
        if state is not None:
            state.current_step = self._current_steps[(state.flow, state.step)] = str(e.get("text") or "")

    def _on_usage_carried(self, e):
        # A resumed run's totals from before, shown on the line so it says what the whole run has cost; kept apart
        # from this request's own, which are what the chat adds to the session's spending (counted already)
        self.carried = (int(e.get("input_tokens") or 0), int(e.get("output_tokens") or 0), float(e.get("cost") or 0))

    def _reply(self, depth: int, text: str) -> None:
        self._emit()
        grid = Table.grid(padding=0)
        grid.add_column(no_wrap=True)
        grid.add_column()
        grid.add_row(Text("• ", style="dim"), Markdown(text, code_theme="ansi_dark"))
        self._emit(Padding(grid, (0, 0, 0, (depth + 1) * 2)))
        self._emit()

    def _own_answer(self, state: Running, e: dict[str, Any]) -> None:
        """The answer an agent beside the lead ended with, for its own view: the whole request says only that it did."""
        text = str(e.get("answer") or without_route(state.text)).strip()
        if not text or not state.is_agent or any(state is s for s in self.entries()[0]):
            return
        quiet, self._quiet = self._quiet, True
        self._reply(state.depth, text)
        self._quiet = quiet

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
            self._reply(state.depth, text)
            state.text = ""

    def _on_tool(self, e):
        state = self._find(e)
        depth = state.depth if state else e.get("depth", 0)
        # Waiting for a background helper comes as a tool and a summary of its own (agent/helpers.py)
        name = str(e.get("name") or e.get("tool"))
        purpose = str(e.get("purpose") or e.get("summary") or "")
        room = self.console.width - (depth + 1) * 2 - len(name)
        args = short_args(e.get("arguments", ""), max(20, room - 6))
        if state is not None:
            self._thoughts(state)
            state.tool, state.tool_args, state.tool_started, state.log = name, args, time.monotonic(), None
            state.purpose = purpose
        if not purpose:
            self._print(depth + 1, ("⏺ ", TOOL), (name, "bold"), ("(", "dim"), (args, ""), (")", "dim"))
            return
        # One line, with the call itself after the purpose, dim: a long purpose gives way to the tool's name, and the
        # arguments get only what's left
        line = self.console.width - (depth + 1) * 2 - 2
        name = clip_cells(name, max(line // 2 - 2, 1))
        purpose = clip_cells(purpose, max(line - cell_len(name) - 2, 1))
        room = line - cell_len(purpose) - cell_len(name) - 4
        # short_args may add ", …" to the width it's given
        args = clip_cells(short_args(e.get("arguments", ""), room - 3), room) if room >= 15 else ""
        self._print(depth + 1, ("⏺ ", TOOL), (purpose, ""), (f"  {name}" + (f"({args})" if args else ""), "dim"))

    def _on_tool_done(self, e):
        state = self._find(e)
        depth = state.depth if state else e.get("depth", 0)
        if state is not None:
            state.tool, state.tool_args, state.tool_started, state.log = None, "", None, None
            state.model_started = time.monotonic()
        result = str(e.get("result") or "").strip()
        lines = result.splitlines()
        if e.get("diff") and not e.get("is_error"):
            self._print_diff(depth, lines[0] if lines else "Changed", e["diff"])
            return
        # The first line, and the last: test runners, builds and most commands end with their verdict
        # ("1 failed, 2 passed"), which the first line alone would hide
        meaningful = [line for line in lines if line.strip()]
        last = meaningful[-1].strip() if len(meaningful) > 1 else ""
        folded = len(meaningful) - 1 - (1 if last else 0)
        more = f"  … +{folded} lines" if folded > 0 else ""
        room = max(20, self.console.width - (depth + 2) * 2 - 3 - len(more))
        first = clip(lines[0], room) if lines else "(nothing)"
        style = "red" if e.get("is_error") else "dim"
        self._print(depth + 2, ("⎿  ", "dim"), (first, style), (more, "dim"))
        if last:
            verdict = "red" if VERDICT_BAD.search(last) else DONE if VERDICT_GOOD.search(last) else "dim"
            self._print(depth + 2, ("   ", ""), (clip(last, room), verdict))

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

    def _on_notice(self, e):
        self._print(e.get("depth", 0), ("→ ", ACCENT), (str(e.get("text")), ""))

    def _on_hook(self, e):
        line = f"hook {e.get('hook')}: {clip(str(e.get('command', '')), 60)} ({e.get('text')})"
        self._print(e.get("depth", 0) + 1, line, style="yellow" if e.get("warning") else "dim")

    def _on_retry(self, e):
        self._print(e.get("depth", 0) + 1, (f"↻ {clip(e.get('error', ''), 100)}: trying again "
                                            f"(attempt {e.get('attempt')}, in {e.get('delay', 0):g}s)", "yellow"))

    def _on_log(self, e):
        state = self._find(e)
        if state is not None:
            state.log = e.get("text")

    def _hidden_step_done(self, state: Running, e: dict[str, Any]) -> None:
        """A plumbing step ended: say so only when it failed, or when it reports checks (tests, linters)."""
        if e.get("error"):
            self._print(state.depth, ("⏺ ", NODE), (state.name, "bold"),
                        (f"  {e.get('type') or 'step'}", "dim"))
            self._print(state.depth + 1, ("⎿  ", "dim"), ("✕ " + clip(str(e["error"]), 120), "red"))
            return
        try:
            data = json.loads(str(e.get("preview") or ""))
        except ValueError:
            return
        if isinstance(data, dict) and isinstance(data.get("passed"), bool) and data.get("summary"):
            mark, style = ("✓", DONE) if data["passed"] else ("✕", "red")
            self._print(state.depth + 1, ("⎿  ", "dim"), (f"{mark} checks: {clip(str(data['summary']), 100)}", style))

    def _on_step_done(self, e):
        state = self._find(e)
        depth = state.depth if state else e.get("depth", 0)
        if state is not None:
            self._thoughts(state)
            self._own_answer(state, e)
            self.running.remove(state)
            state.ended = time.monotonic()
        if depth == 0:
            for item in reversed(self.trail):
                if item[0] == e.get("step") and item[1] == "running":
                    item[1] = "error" if e.get("error") else "done"
                    break
        route = e.get("route")
        passed_on = e.get("next") or []
        # Steps without lines of their own aren't named, unless all steps are shown
        targets = passed_on if self.show_steps or e.get("next_shown") is None else e["next_shown"]
        if state is not None and (state.hidden or state.title == ""):
            self._hidden_step_done(state, e)
            return
        if e.get("error"):
            where = " → ended the flow" if e.get("exit") else (f" → {', '.join(targets)}" if targets else "")
            summary = [("✕ " + clip(e["error"], 120) + where, "red")]
        elif route:
            to = "done" if route.get("to") == "@exit" else route.get("to") if targets is passed_on else ", ".join(targets)
            label = route.get("label", "")
            summary = [("→ ", "dim"), (label, f"bold {ACCENT}")] if label == to or not to else \
                [(label, f"bold {ACCENT}"), (" → ", "dim"), (to, "bold")]
        elif e.get("still_running"):
            summary = [("left running", "dim")]
        elif e.get("exit"):
            summary = [("done", DONE)]
        elif targets:
            summary = [("→ ", "dim"), (", ".join(targets), "bold")]
        elif passed_on:
            summary = [("done", DONE)]
        else:
            summary = [("answered", DONE)]
        if state is not None and state.background and not self._quiet:
            # It comes between the lines of whatever the lead does by then, far from the one that says it started
            summary.insert(0, (f"{state.label} ({state.helper}) " if state.helper else f"{state.label} ", ""))
        extra = [duration(e.get("elapsed", 0))]
        if state is not None and state.output_tokens:
            extra.append(f"{tokens(state.output_tokens)} tokens")
        # With what agents it handed tasks to cost (the step_done of an agent tool says), else its own calls
        cost = e.get("cost") or (state.cost if state is not None else 0)
        if cost:
            extra.append(money(cost))
        if e.get("dropped"):
            extra.append("max_rounds reached")
        self._print(depth + 1, ("⎿  ", "dim"), *summary, ("  " + " · ".join(extra), "dim"))
        # What a node step produced, in a line: "kept 15 facts", "GATE: PASS"
        if state is not None and not state.is_agent and not e.get("error") and e.get("preview"):
            first = next((line.strip() for line in str(e["preview"]).splitlines() if line.strip()), "")
            if first:
                self._print(depth + 2, (clip(first, 110), "dim"))
        # A step whose answer goes on to another step: the start of that answer, for following along
        goes_on = passed_on or (route and route.get("to") != "@exit")
        if state is not None and state.is_agent and goes_on and without_route(state.text):
            preview = without_route(state.text).splitlines()[0]
            self._held_preview = (depth + 2, inline_markdown(preview).plain)

    # ---------- the status line ----------

    def _trail(self) -> Text | None:
        """The request's steps so far, done and running: `rules ✓ › triage ✓ › lead ●`."""
        # With names for people, only what has a line of its own: plumbing has just the name in the project's files
        titled = any(title is not None for _, _, title, _ in self.trail)
        named = [(name if title is None else title, status) for name, status, title, hidden in self.trail
                 if title != "" and not (titled and hidden)]
        if len(named) < 2:
            return None
        shown = named[-7:]
        line = Text("  … › " if len(named) > 7 else "  ", style="dim")
        for n, (name, status) in enumerate(shown):
            if n:
                line.append(" › ", style="dim")
            mark, style = {"done": (" ✓", DONE), "error": (" ✕", "red")}.get(status, (" ●", ACCENT))
            line.append(name, style="bold" if status == "running" else "dim")
            line.append(mark, style=style)
        return line

    def _doing(self, state: Running | None) -> Text:
        """
        What's happening now, in words, with how long it's been going on: `code is thinking  12s`, or with what it's
        about when the agent said so, `code · Check the merge result · waiting for its model  14s`.
        """
        now = time.monotonic()
        if self.stopping:
            return Text("Stopping", style=f"bold {ACCENT}")
        if state is None:
            return Text("Working", style=f"bold {ACCENT}")
        # Each part with its own style: a Text made with a style passes it on to everything added after
        line = Text()
        who = state.shown_name
        name = clip_cells(who or "Working", max(self.console.width // 3 - 3, 4))
        line.append(name, style=f"bold {ACCENT if state.is_agent else NODE}")
        if state.ended is not None:
            line.append(" finished", style=ACCENT)
            line.append(f"  {duration(state.ended - state.started)}", style="dim")
            return line
        about = [state.current_step or state.purpose]
        doing, since = "", None
        if state.tool:
            since = state.tool_started or now
            about = [state.current_step, state.purpose]
            doing = "" if state.purpose else "running"
        elif not state.is_agent:
            doing, since = "running" if who else "", state.started
        elif state.text and not state.thinking[-1:]:
            doing = "writing its answer"
        elif state.think_started is not None:
            doing, since = "thinking", state.model_started or state.think_started
        else:
            doing, since = "waiting for its model", state.model_started or state.started
        timer = "" if since is None else f"  {duration(now - since)}"
        # One line of the screen, after the spinner: what it's about gives way before what it's doing and the time
        room = self.console.width - 2 - cell_len(name) - len(timer) - (len(doing) + 4 if doing else 0)
        if " " in doing and room < (15 if any(about) else 0):
            # "waiting", "writing": little room, and what it's about says more than the rest of the words
            short = doing.split()[0]
            room += len(doing) - len(short)
            doing = short
        call = args = ""
        if state.tool and doing:
            call = f" {clip_cells(state.tool, max(room - 1, 1))}"
            room -= cell_len(call)
            args = clip_cells(state.tool_args, min(40, room - 1)) if room > 4 else ""
            room -= cell_len(args) + 1 if args else 0
        shown: list[str] = []
        # The purpose (last) says most about right now, so it gets the room first
        for text in reversed([a for a in about if a]):
            if room - 3 < 4:
                break
            shown.insert(0, clip_cells(text, room - 3))
            room -= cell_len(shown[0]) + 3
        for text in shown:
            line.append(" · ", style="dim")
            line.append(text)
        if (doing or not shown) and who:
            line.append(" · " if shown else " is ", style="dim" if shown else ACCENT)
            line.append(doing or "working", style=ACCENT)
        line.append(call, style=f"bold {TOOL}")
        if args:
            line.append(f" {args}")
        line.append(timer, style="dim")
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

    def _agents_bar(self) -> Text | None:
        """The lead's chain and the agents beside it: `[coding › code]  2: explore`. None with only the lead."""
        entries = self.entries()
        finished = self._finished()
        if len(entries) < 2 and finished is None:
            return None
        return agents_bar([chain_name(chain) or "request" for chain in entries],
                          self.view_index if finished is None and not self.background_chosen else None,
                          (finished.label or finished.name) if finished else "")

    def _finished(self) -> Running | None:
        """The agent that's shown, when it has finished."""
        return self._selected if self._selected is not None and self._selected.ended is not None else None

    def _add_background(self, parts: list[Any]) -> None:
        """Put the shells and monitors at the end of the agents bar, or on a line of their own without one."""
        bar = background_bar(self.background_counts() if self.background_counts is not None else {},
                             self.background_chosen)
        if bar is not None and parts:
            parts[-1].append_text(bar)
        elif bar is not None:
            parts.append(bar)

    def _render_main_content(self) -> list[Any]:
        """Render the main agent (or selected subagent) content pane."""
        entries = self.entries()
        state = self._finished() or (entries[self.view_index][-1] if entries else None)
        parts: list[Any] = []
        bar = self._agents_bar()
        if bar is not None:
            parts.append(bar)
        self._add_background(parts)
        # Under a shell or monitor that's shown, the lead's text would read as its output
        if state is not None and state.ended is None and not self.background_chosen:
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
        # each call sends the whole conversation again, so what's sent adds up much faster than the context.
        # A narrow screen (a phone) keeps the line to what matters most: time, turn, cost, how to stop
        # Tokens and cost always show, zero included, so a missing number is never a question; a narrow screen
        # (a phone) gets them in short form, without the context size
        narrow = self.console.width < 60
        if state is not None and state.context_used and not narrow:
            details.append(f"context {tokens(state.context_used)}")
        sent, written, cost = (self.input_tokens + self.carried[0], self.output_tokens + self.carried[1],
                               self.cost + self.carried[2])
        if narrow:
            details.append(f"↑{tokens(sent)} ↓{tokens(written)}")
        else:
            details.append(f"↑ {tokens(sent)}")
            details.append(f"↓ {tokens(written)}")
        details.append(money(cost))
        details.append("^C stops" if narrow else "ctrl+c to stop")
        doing = self._doing(state)
        doing.append(f"\n  {' · '.join(details)}", style="dim")
        self.spinner.update(text=doing)
        parts.append(self.spinner)
        return parts

    def _render_input_chrome(self, box) -> list[Any]:
        """Render the shared input box, queued messages, hints, task list, and btw panel."""
        parts: list[Any] = []
        draft, queued = box[0], box[1]
        selected = box[2] if len(box) > 2 else None
        meta = box[3] if len(box) > 3 and isinstance(box[3], dict) else {}
        cursor = max(0, min(int(meta.get("cursor", len(draft))), len(draft)))
        slash_idx = int(meta.get("slash_idx", 0))
        slash_dismissed = bool(meta.get("slash_dismissed", False))
        history_pos = meta.get("history_pos")
        btw = meta.get("btw")
        # Where the box sits and how much of it scrolls, for the app's wheel and key handling.
        self.btw_layout = None
        tasks = meta.get("tasks") or []
        selected_task = meta.get("selected_task")
        focused_task = meta.get("focused_task")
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
        span = meta.get("selection")
        if span:
            # Shift-selected text shows highlighted; the cursor is at one end of it
            start, end = max(0, span[0]), min(len(draft), span[1])
            parts.append(Text.assemble(prompt_label, (draft[:start], ""), (draft[start:end], "reverse"),
                                       (draft[end:], "")))
        elif cursor < len(draft):
            parts.append(Text.assemble(prompt_label, (draft[:cursor], ""), (draft[cursor], "reverse"), (draft[cursor + 1:], "")))
        else:
            parts.append(Text.assemble(prompt_label, (draft, ""), ("█", "dim")))
        parts.append(Rule(style="dim"))
        if history_pos is None and selected is None and not slash_dismissed and draft.startswith("/") and " " not in draft:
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
        elif selected_task is not None:
            hint = "  ↑/↓ select task · enter focus · x stop · d dismiss · esc back"
        elif queued:
            hint = "  enter queues message · ↑/↓ edit queued · ctrl+o sends now · ctrl+c stops"
        elif tasks:
            hint = "  enter queues message · alt+←/→ switch task · ↓ tasks · ctrl+o sends now · ctrl+c stops"
        else:
            hint = "  enter queues message · ctrl+o sends now · ctrl+c stops reply"
        mode = meta.get("mode")
        room = max(self.console.width - (len(mode) + 3 if mode else 0), 10)
        parts.append(hint_line(clip(hint, room), mode))
        if tasks:
            parts.append(Text("  tasks:", style="dim"))
            sel_pos = next((i for i, t in enumerate(tasks) if t.get("id") == selected_task), None)
            p_start = 0 if sel_pos is None or len(tasks) <= 5 else max(0, min(sel_pos - 2, len(tasks) - 5))
            p_end = min(len(tasks), p_start + 5)
            if p_start > 0:
                parts.append(Text(f"    … {p_start} earlier", style="dim"))
            w_p = max(self.console.width - 36, 10)
            for t in tasks[p_start:p_end]:
                tid = t.get("id")
                t_status = t.get("status", "idle")
                raw_elapsed = t.get("elapsed")
                t_elapsed = duration(float(raw_elapsed)) if raw_elapsed is not None else ""
                if t_status == "running":
                    glyph, g_style = "●", "cyan"
                elif t_status == "waiting":
                    glyph, g_style = "?", "yellow"
                elif t_status == "done":
                    glyph, g_style = "✓", "green"
                elif t_status == "idle":
                    glyph, g_style = "○", "dim"
                else:
                    glyph, g_style = "✕", "red"
                is_sel = tid == selected_task
                is_focused = bool(t.get("focused")) or tid == focused_task
                row = Text()
                row.append("  ▸ " if is_sel else "    ", style=f"bold {ACCENT}" if is_sel else "dim")
                row.append(f"{glyph} ", style=g_style)
                row.append(f"#{tid} ", style=f"bold {ACCENT}" if is_sel else "bold")
                t_doing = f" · {t['doing']}" if t_status == "running" and t.get("doing") else ""
                if t_status == "idle":
                    row.append("[idle] ", style=g_style)
                elif t_status == "waiting":
                    row.append("[needs approval] ", style=g_style)
                else:
                    time_part = f" {t_elapsed}" if t_elapsed else ""
                    # What a finished task cost stays in its row, since its answer's footer scrolls away
                    cost_part = f" · {money(float(t['cost']))}" if t_status != "running" and t.get("cost") else ""
                    row.append(f"[{t_status}{time_part}{t_doing}{cost_part}] ", style=g_style)
                label = (t.get("title") or t.get("prompt") or "").replace("\n", " ")
                if label:
                    row.append(clip(label, w_p), style="" if is_sel else "dim")
                if is_focused:
                    row.append(" [focused]", style=f"bold {ACCENT}")
                parts.append(row)
            if p_end < len(tasks):
                parts.append(Text(f"    … and {len(tasks) - p_end} more", style="dim"))
        if btw:
            status = btw.get("status", "running")
            border = "cyan" if status == "running" else ("green" if status == "done" else "red")
            q_title = clip(btw.get("question", ""), max(self.console.width - 24, 10))
            opts_full = self.console.options.update(width=self.console.width)
            fixed_chrome_rows = len(self.console.render_lines(Group(*parts), opts_full, pad=False)) if parts else 0
            min_body_rows = 3
            # The dock is capped at 85% of the screen (#bottom-dock), so the box must fit in that
            # or its bottom border and subtitle are clipped.
            dock_rows = min(self.console.height - min_body_rows, int(self.console.height * 0.85))
            max_lines = max(2, min(20, dock_rows - fixed_chrome_rows - 2))
            subtitle = "esc to dismiss"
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
                total = len(wrapped_lines)
                if total > max_lines:
                    top = max(0, min(int(btw.get("scroll", 0)), total - max_lines))
                    shown = wrapped_lines[top:top + max_lines]
                    subtitle = f"lines {top + 1}-{top + len(shown)} of {total} · wheel or shift+↑/↓ to scroll · esc to dismiss"
                    self.btw_layout = {"total": total, "window": max_lines, "rows": max_lines + 2}
                else:
                    shown = wrapped_lines
                body_renderables: list[Any] = [_segments_to_text(ln) for ln in shown]
                panel_body = Group(*body_renderables) if body_renderables else Text("")
            parts.append(Panel(
                panel_body,
                title=title,
                subtitle=subtitle,
                border_style=border,
                padding=(0, 1),
            ))
        return parts

    def _fit_to_height(self, body_parts: list[Any], bottom_parts: list[Any]) -> Group:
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
                clipped: list[Any] = [Text(f"  … {omitted} earlier lines", style="dim")]
                clipped.extend(_segments_to_text(ln) for ln in body_lines[-(avail - 1):])
            else:
                clipped = [_segments_to_text(body_lines[-1])]
            return Group(*(clipped + bottom_parts))
        return Group(*(body_parts + bottom_parts))

    def _render(self):
        """Render the active view's content pane above the shared input chrome."""
        box = self.input_box() if self.input_box is not None else None
        body_parts = self._render_main_content()
        chrome_parts = self._render_input_chrome(box) if box is not None else []
        if not chrome_parts:
            return Group(*body_parts)
        return self._fit_to_height(body_parts, chrome_parts)
