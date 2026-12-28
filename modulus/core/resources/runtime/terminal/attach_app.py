# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Textual view of a live chat session (``modulus attach``).

It shows the session's task list and the selected task's transcript, updated live from the
session bus attach stream, or that of one agent working beside the lead (↓, as in the chat; what a
viewer looks at is its own, so the session doesn't notice). It reuses the chat's transcript
widget, and (unless read-only) the chat's input box, hint line and question panel: those methods
are the chat app's own functions, assigned below, not copies. Typing goes through a local chat that
only holds the draft; Enter sends it to the session. Detaching only closes this client's socket; the session never notices.
"""
from __future__ import annotations

import contextlib
import io
import threading
import time
from collections import deque
from dataclasses import replace
from typing import Any

from rich.console import Console, Group
from rich.panel import Panel
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.widgets import Static

from modulus.core.resources.runtime.terminal.activity import Activity, agents_bar, background_bar
from modulus.core.resources.runtime.terminal.background_pane import (
    STOP_KEY,
    BackgroundPane,
    BackgroundView,
    Entry,
    PolledOutput,
)
from modulus.core.resources.runtime.terminal.chat import TerminalChat
from modulus.core.resources.runtime.terminal.textual_app import (
    _KEY_TO_SEQ,
    EXPECTED_SECONDS,
    ModulusTerminalApp,
    _SelectableRichLog,
)
from modulus.core.resources.runtime.terminal.views import AgentLine, AgentView, View, trim, whole
from modulus.core.session_bus import AttachConnection

MAX_LINES = 2000


class AttachApp(App[None]):
    CSS = """
    Screen { layout: vertical; }
    #tasks { height: auto; max-height: 8; }
    #transcript { height: 1fr; scrollbar-size: 0 0; }
    #status { height: 1; }
    #view-line, #agents { display: none; height: auto; }
    #live-area { height: auto; max-height: 85%; }
    """
    BINDINGS = [
        Binding("ctrl+c", "detach", "Detach", priority=True),
        Binding("ctrl+d", "detach", "Detach", priority=True),
        Binding("tab", "next_task", "Next task", priority=True),
        Binding("shift+tab", "previous_task", "Previous task", priority=True),
        Binding("right", "next_task", show=False),
        Binding("left", "previous_task", show=False),
        # Before the transcript, which scrolls with it when there's no agent to switch to (check_action)
        Binding("down", "next_agent", show=False, priority=True),
    ]

    # The chat's own input rendering, reused as is (they read self.chat, self._idle_activity and
    # the question fields below)
    _snapshot_input = ModulusTerminalApp._snapshot_input
    _wrapped_height = ModulusTerminalApp._wrapped_height
    _fit_question = ModulusTerminalApp._fit_question
    _render_question_panel = ModulusTerminalApp._render_question_panel
    _render_idle_bottom = ModulusTerminalApp._render_idle_bottom
    _sync_question = ModulusTerminalApp._sync_question
    _too_early = ModulusTerminalApp._too_early
    _shown_question: dict[str, Any] | None = None
    # Until when a kept question that shows is one the person expects: after an answer, or a switch to its task
    _expects_until = 0.0
    # Attach accepts only some commands and ctrl+d detaches, so the chat's hint would mislead
    _idle_hint = "enter sends · shift+enter newline · tab switch task · ctrl+c detaches"

    def __init__(self, conn: AttachConnection, read_only: bool = False) -> None:
        super().__init__()
        self.conn = conn
        self.read_only = read_only
        self.questions: dict[str, dict[str, Any]] = {}
        for q in conn.snapshot.get("questions") or []:
            if q.get("id"):
                self.questions[str(q["id"])] = dict(q)
        self._question_buf = ""
        self._question_lock = threading.RLock()
        # When the question shown last left each task without an answer from here (_question_gone)
        self._gone_at: dict[int, float] = {}
        if not read_only:
            # Holds only the draft and cursor; nothing here runs a request
            self.chat = TerminalChat(None, "attach", Console(file=io.StringIO()))
            self._idle_activity = Activity(Console(file=io.StringIO()), True, self.chat.reports)
        snap = conn.snapshot
        self.session_id = str(snap.get("session_id", ""))
        self.folder = str(snap.get("folder", ""))
        self.tasks: list[dict[str, Any]] = list(snap.get("tasks") or [])
        self.focus_task: int = int(snap.get("focused") or (self.tasks[0]["id"] if self.tasks else 1))
        # Each task's lines (ANSI) with whose they are, its agents bar, the agents whose earliest lines this viewer
        # doesn't have, and the entry of the bar it looks at
        self.lines: dict[int, list[AgentLine]] = {int(k): self._snapshot_lines(snap, k) for k in snap.get("transcripts") or {}}
        if not self.lines and snap.get("transcript"):
            self.lines[self.focus_task] = [AgentLine(ansi, ()) for ansi in snap["transcript"]]
        self.agents: dict[int, list[dict[str, Any]]] = {int(k): v for k, v in (snap.get("agents") or {}).items()}
        self.cut: dict[int, set[int]] = {int(k): set(v) for k, v in (snap.get("cut") or {}).items()}
        self.views: dict[int, AgentView] = {}
        # Each task's shells and monitors, the one this viewer looks at instead, and that one as last drawn
        self.panes: dict[int, BackgroundPane] = {}
        self.picked: dict[int, Entry] = {}
        self._drawn: BackgroundView | None = None
        self.closed_message = ""
        self._detached = False

    @staticmethod
    def _snapshot_lines(snap: dict[str, Any], task: str) -> list[AgentLine]:
        """A task's lines in order: the transcript's, and between them those only an agent's own view shows."""
        shown = snap["transcripts"][task]
        owners = (snap.get("line_agents") or {}).get(task) or [[] for _ in shown]
        quiet = deque((snap.get("agent_lines") or {}).get(task) or [])
        lines: list[AgentLine] = []
        for n in range(len(shown) + 1):
            while quiet and quiet[0]["after"] <= n:
                line = quiet.popleft()
                lines.append(AgentLine(line["ansi"], tuple(line["agents"]), quiet=True))
            if n < len(shown):
                lines.append(AgentLine(shown[n], tuple(owners[n])))
        return lines

    def compose(self) -> ComposeResult:
        yield Static("", id="tasks")
        yield Static("", id="view-line")
        yield _SelectableRichLog(id="transcript", wrap=True, markup=False, highlight=False, max_lines=MAX_LINES)
        yield Static("", id="agents")
        yield Static("", id="status")
        yield Static("", id="live-area")

    def on_mount(self) -> None:
        self._refresh_tasks()
        self._redraw()
        self._refresh_agents()
        self._refresh_bottom()
        self.set_interval(0.25, self._refresh_picked)
        threading.Thread(target=self._reader, name="attach-reader", daemon=True).start()

    def _reader(self) -> None:
        for msg in self.conn.messages():
            if not self._detached:
                self.call_from_thread(self.handle_message, msg)
        if not self._detached:
            self.call_from_thread(self.handle_message, {"type": "closed", "message": "the connection was lost"})

    def handle_message(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind == "tasks":
            self.tasks = list(msg.get("tasks") or [])
            self._refresh_tasks()
            self._refresh_picked()
            self._refresh_bottom()
        elif kind == "stop_result":
            entry = Entry(str(msg.get("kind")), str(msg.get("id")))
            self._pane(int(msg.get("task") or 0)).stopped(entry, str(msg.get("result") or ""))
            self._refresh_picked()
        elif kind in ("line", "agent_line"):
            task = int(msg.get("task") or 0)
            store = self.lines.setdefault(task, [])
            line = AgentLine(str(msg.get("ansi", "")), tuple(msg.get("agents") or ()), quiet=kind == "agent_line")
            store.append(line)
            self.cut.setdefault(task, set()).update(trim(store, MAX_LINES))
            view = self._view(task)
            if task == self.focus_task and (view.shows(line) if view is not None else not line.quiet):
                self._write(line.renderable)
        elif kind == "agents":
            self.agents[int(msg.get("task") or 0)] = list(msg.get("agents") or [])
            self._refresh_agents()
        elif kind == "question":
            if msg.get("id"):
                asked = {k: v for k, v in msg.items() if k != "type"}
                # Just after another one went, the rest of that pause holds for this one
                asked["put_at"] = self._gone_at.get(asked.get("task_id") or self.focus_task, float("-inf"))
                self.questions[str(msg["id"])] = asked
            self._refresh_bottom()
        elif kind == "question_answered":
            self._question_gone(str(msg.get("id")), bool(msg.get("withdrawn")))
            self._refresh_bottom()
        elif kind == "error":
            self._give_up_stopping(str(msg.get("error") or "the session refused"))
        elif kind == "closed":
            self.closed_message = str(msg.get("message", "closed"))
            self._give_up_stopping(self.closed_message)
            self.query_one("#status", Static).update(Text(f"Detached: {self.closed_message}. Press ctrl+c to exit."))

    def _question_gone(self, question_id: str, withdrawn: bool) -> None:
        """
        Take a question away. When it was on screen, a key meant for it mustn't answer what takes its place, now or in
        a moment. Not after an answer from here: that key went with this question's id, also if another answer won.
        """
        gone = self.questions.pop(question_id, None)
        if gone is None or gone is not self._shown_question or (gone.get("sent") and not withdrawn):
            return
        now = self._gone_at[self.focus_task] = time.monotonic()
        for asked in self._focused_questions():
            asked["put_at"] = now

    def _write(self, ansi: str) -> None:
        self.query_one("#transcript", _SelectableRichLog).write(Text.from_ansi(ansi))

    def _redraw(self) -> None:
        log = self.query_one("#transcript", _SelectableRichLog)
        lines, view = self.lines.get(self.focus_task, []), self._view(self.focus_task)
        before, self._drawn = self._drawn, view if isinstance(view, BackgroundView) else None
        # More output of the shell that's shown: someone who scrolled back in it stays there
        same = before is not None and self._drawn is not None and before.entry == self._drawn.entry
        at = log.scroll_y if same and not log.is_vertical_scroll_end else None
        log.clear()
        for line in view.lines(lines) if view is not None else whole(lines):
            log.write(line if isinstance(line, Text) else Text.from_ansi(line))
        if at is not None:
            log.scroll_to(y=at, animate=False)

    def _view(self, task: int) -> View | None:
        """What this viewer looks at in a task; None for the whole request."""
        picked = self.picked.get(task)
        return self._pane(task).view(picked) if picked is not None else self.views.get(task)

    def _pane(self, task: int) -> BackgroundPane:
        if task not in self.panes:
            def stop(entry: Entry) -> None:
                self.conn.stop_background(task, *entry)     # how it went comes as a stop_result

            self.panes[task] = BackgroundPane(
                lambda: next((t for t in self.tasks if t.get("id") == task), {}),
                PolledOutput(lambda shell, lines: self.conn.shell_output(task, shell, lines)),
                None if self.read_only else stop)
        return self.panes[task]

    def _give_up_stopping(self, reason: str) -> None:
        for pane in self.panes.values():
            pane.give_up(reason)
        self._refresh_picked()

    def _refresh_picked(self) -> None:
        """Keep the shell or monitor that's shown up to date; back to the whole request once it's cleared."""
        picked = self.picked.get(self.focus_task)
        if picked is None:
            return
        view = self._pane(self.focus_task).view(picked)
        if view is None:
            del self.picked[self.focus_task]
            self._refresh_bottom()
        with contextlib.suppress(NoMatches):        # the viewer is closing: its widgets go one by one
            if view is None or self._drawn is None or view.key != self._drawn.key:
                self._redraw()
            self._refresh_agents()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action != "next_agent":
            return super().check_action(action, parameters)
        if not self.read_only and (self._pending_question is not None or self.chat._draft):
            return False
        return (self.focus_task in self.views or self.focus_task in self.picked
                or len(self.agents.get(self.focus_task, [])) > 1 or bool(self._pane(self.focus_task).entries()))

    def action_next_agent(self) -> None:
        """↓, as in the chat (Task.next_view)."""
        entries, shown = self.agents.get(self.focus_task, []), self.views.get(self.focus_task)
        ids = [e["id"] for e in entries]
        chosen = 1 if len(ids) > 1 else 0
        if shown is not None:
            # After one that has finished, or that is the lead by now, comes the whole request
            at = ids.index(shown.id) if shown.id in ids else 0
            chosen = (at + 1) % len(ids) if at else 0
            on_last = at > 0 and not chosen
        else:
            on_last = not chosen
        picked, pane = self.picked.pop(self.focus_task, None), self._pane(self.focus_task)
        following = pane.after(picked) if picked is not None or on_last else None
        if following is not None:
            self.picked[self.focus_task] = following
        if following is not None or picked is not None:
            self.views.pop(self.focus_task, None)
        elif chosen:
            entry = entries[chosen]
            self.views[self.focus_task] = AgentView(entry["id"], entry.get("title") or entry["name"], entry.get("helper"))
        else:
            self.views.pop(self.focus_task, None)
        self._redraw()
        self._refresh_agents()
        self._refresh_bottom()

    def _refresh_agents(self) -> None:
        """The focused task's agents bar, and whose transcript is on screen."""
        entries, view = self.agents.get(self.focus_task, []), self.views.get(self.focus_task)
        ids = [e["id"] for e in entries]
        shown = 0 if view is None else ids.index(view.id) if view.id in ids else None
        if view is not None:
            view = replace(view, finished=shown is None, last=not shown or shown == len(ids) - 1,
                           background=bool(self._pane(self.focus_task).entries()))
        picked = self.picked.get(self.focus_task)
        on_screen = view if picked is None else self._pane(self.focus_task).view(picked)
        heading, bar = self.query_one("#view-line", Static), self.query_one("#agents", Static)
        heading.display = on_screen is not None
        bar.display = len(entries) > 1 or view is not None
        if on_screen is not None:
            heading.update(on_screen.heading(self.cut.get(self.focus_task, set())))
        if bar.display:
            text = agents_bar([e.get("title") or e["name"] for e in entries], shown if picked is None else None,
                              view.name if view is not None and shown is None else "")
            if shown:
                text.append(f"\n  {entries[shown].get('title') or entries[shown]['name']}: {entries[shown].get('status', '')}", style="dim")
            bar.update(text)

    def _refresh_tasks(self) -> None:
        text = Text()
        for t in self.tasks:
            mark = ">" if t.get("id") == self.focus_task else " "
            text.append(f"{mark} {t.get('id')} [{t.get('status', '')}] {t.get('title', '')}\n")
        self.query_one("#tasks", Static).update(text)
        listening = next((t.get("listening") for t in self.tasks if t.get("id") == self.focus_task), None)
        self.query_one("#status", Static).update(
            Text((f"{listening} · " if listening else "")
                 + f"attached{' (read-only)' if self.read_only else ''} {self.session_id}  {self.folder}  "
                 "tab: switch task  ctrl+c: detach"))

    def _focused_questions(self) -> list[dict[str, Any]]:
        return [q for q in self.questions.values() if q.get("task_id") in (None, self.focus_task)]

    @property
    def _pending_question(self) -> dict[str, Any] | None:
        return next((q for q in self._focused_questions() if not q.get("kept") or self._kept_shows()), None)

    def _kept_shows(self) -> bool:
        """As in the chat: a question kept from an automatic turn isn't shown while a turn runs or over a draft."""
        status = next((t.get("status") for t in self.tasks if t.get("id") == self.focus_task), "")
        return status not in ("running", "waiting") and (self.read_only or not self.chat._draft)

    @property
    def _answering(self) -> bool:
        return time.monotonic() < self._expects_until

    @property
    def _question_queue(self) -> deque[dict[str, Any]]:
        return deque(self._focused_questions()[1:])

    def _background_counts(self) -> dict[str, int]:
        """The shown task's live shells and monitors, as the session last said (in the chat: its own)."""
        shown = next((t for t in self.tasks if t.get("id") == self.focus_task), {})
        return {name: int(shown.get(name) or 0) for name in ("shell_count", "monitor_count")}

    def _background_chosen(self) -> str:
        picked = self.picked.get(self.focus_task)
        return picked.label if picked is not None else ""

    def _refresh_bottom(self) -> None:
        try:
            live = self.query_one("#live-area", Static)
        except Exception:
            return
        asked = self._sync_question()
        if self.read_only:
            if asked is None:
                live.update(background_bar(self._background_counts(), self._background_chosen()) or "")
            else:
                lines = [Text(str(asked.get("question", "")))]
                lines += [Text(f"  {i}. {ch}") for i, ch in enumerate(asked.get("choices") or [], 1)]
                lines.append(Text("waiting for an answer in the session (read-only)", style="dim"))
                live.update(Panel(Group(*lines), title="Question", padding=(0, 1)))
            return
        live.update(self._render_question_panel(asked) if asked is not None else self._render_idle_bottom())

    def _answer(self, asked: dict[str, Any], text: str) -> None:
        asked["sent"] = True
        self.conn.answer(str(asked["id"]), text)
        self._expects_until = time.monotonic() + EXPECTED_SECONDS
        self._question_buf = ""
        self._refresh_bottom()

    def _question_key(self, event: events.Key, asked: dict[str, Any]) -> None:
        choices = asked.get("choices") or []
        char = event.character
        if choices and len(choices) <= 9 and not self._question_buf and char and char.isdigit():
            idx = int(char) - 1
            if 0 <= idx < len(choices):
                self._answer(asked, choices[idx])
                return
        if event.key == "enter":
            ans = self._question_buf.strip()
            if choices and ans.isdigit() and 0 <= int(ans) - 1 < len(choices):
                ans = choices[int(ans) - 1]
            self._answer(asked, ans)
            return
        if event.key == "backspace":
            self._question_buf = self._question_buf[:-1]
        elif event.key == "escape":
            self._answer(asked, "")
            return
        elif char and event.is_printable:
            self._question_buf += char
        self._refresh_bottom()

    def on_key(self, event: events.Key) -> None:
        if self.read_only or event.key in ("ctrl+c", "ctrl+d", "tab", "shift+tab"):
            return
        asked = self._sync_question()
        if asked is not None:
            event.stop()
            if not self._too_early(asked):
                self._question_key(event, asked)
            return
        if event.key in ("left", "right") and not self.chat._draft:
            return
        if event.key == STOP_KEY:
            event.stop()
            if self.focus_task in self.picked:
                self._pane(self.focus_task).stop(self.picked[self.focus_task])
                self._refresh_picked()
            return
        seq = _KEY_TO_SEQ.get(event.key)
        if seq is None and event.character and event.is_printable:
            seq = event.character
        if seq is None:
            return
        event.stop()
        if seq == "\r":
            with self.chat._input_lock:
                text = self.chat._draft.strip()
                self.chat._draft = ""
                self.chat._cursor = 0
            if text:
                # The answer goes to the whole request
                if (self.views.pop(self.focus_task, None), self.picked.pop(self.focus_task, None)) != (None, None):
                    self._redraw()
                    self._refresh_agents()
                self.conn.send_input(self.focus_task, text)
        else:
            self.chat._feed_key(seq)
        self._refresh_bottom()

    def on_paste(self, event: events.Paste) -> None:
        if self.read_only or not event.text:
            return
        event.stop()
        asked = self._sync_question()
        if asked is not None:
            if self._too_early(asked):
                return
            self._question_buf += event.text
        else:
            self.chat._feed_key("\x1b[200~" + event.text + "\x1b[201~")
        self._refresh_bottom()

    def _switch(self, step: int) -> None:
        ids = [int(t["id"]) for t in self.tasks]
        if not ids:
            return
        index = ids.index(self.focus_task) if self.focus_task in ids else 0
        self.focus_task = ids[(index + step) % len(ids)]
        self._expects_until = time.monotonic() + EXPECTED_SECONDS
        self._refresh_tasks()
        self._redraw()
        self._refresh_agents()

    def action_next_task(self) -> None:
        self._switch(1)
        self._refresh_bottom()

    def action_previous_task(self) -> None:
        self._switch(-1)
        self._refresh_bottom()

    def action_detach(self) -> None:
        self._detached = True
        self.conn.close()
        self.exit()
