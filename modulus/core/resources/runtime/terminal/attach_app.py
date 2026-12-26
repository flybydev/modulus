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

import io
import threading
from collections import deque
from dataclasses import replace
from typing import Any

from rich.console import Console, Group
from rich.panel import Panel
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Static

from modulus.core.resources.runtime.terminal.activity import Activity, agents_bar
from modulus.core.resources.runtime.terminal.chat import TerminalChat
from modulus.core.resources.runtime.terminal.textual_app import (
    _KEY_TO_SEQ,
    ModulusTerminalApp,
    _SelectableRichLog,
)
from modulus.core.resources.runtime.terminal.views import AgentLine, AgentView, trim, whole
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
        elif kind in ("line", "agent_line"):
            task = int(msg.get("task") or 0)
            store = self.lines.setdefault(task, [])
            line = AgentLine(str(msg.get("ansi", "")), tuple(msg.get("agents") or ()), quiet=kind == "agent_line")
            store.append(line)
            self.cut.setdefault(task, set()).update(trim(store, MAX_LINES))
            view = self.views.get(task)
            if task == self.focus_task and (view.shows(line) if view is not None else not line.quiet):
                self._write(line.renderable)
        elif kind == "agents":
            self.agents[int(msg.get("task") or 0)] = list(msg.get("agents") or [])
            self._refresh_agents()
        elif kind == "question":
            if msg.get("id"):
                self.questions[str(msg["id"])] = {k: v for k, v in msg.items() if k != "type"}
                self._question_buf = ""
            self._refresh_bottom()
        elif kind == "question_answered":
            self.questions.pop(str(msg.get("id")), None)
            self._question_buf = ""
            self._refresh_bottom()
        elif kind == "closed":
            self.closed_message = str(msg.get("message", "closed"))
            self.query_one("#status", Static).update(Text(f"Detached: {self.closed_message}. Press ctrl+c to exit."))

    def _write(self, ansi: str) -> None:
        self.query_one("#transcript", _SelectableRichLog).write(Text.from_ansi(ansi))

    def _redraw(self) -> None:
        log = self.query_one("#transcript", _SelectableRichLog)
        log.clear()
        lines, view = self.lines.get(self.focus_task, []), self.views.get(self.focus_task)
        for ansi in view.lines(lines) if view is not None else whole(lines):
            log.write(Text.from_ansi(ansi))

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action != "next_agent":
            return super().check_action(action, parameters)
        if not self.read_only and (self._pending_question is not None or self.chat._draft):
            return False
        return self.focus_task in self.views or len(self.agents.get(self.focus_task, [])) > 1

    def action_next_agent(self) -> None:
        """↓, as in the chat (Activity.cycle_agent)."""
        entries, shown = self.agents.get(self.focus_task, []), self.views.get(self.focus_task)
        ids = [e["id"] for e in entries]
        chosen = 1
        if shown is not None:
            # After one that has finished, or that is the lead by now, comes the whole request
            at = ids.index(shown.id) if shown.id in ids else 0
            chosen = (at + 1) % len(ids) if at else 0
        if chosen:
            entry = entries[chosen]
            self.views[self.focus_task] = AgentView(entry["id"], entry["name"], entry.get("helper"))
        else:
            self.views.pop(self.focus_task, None)
        self._redraw()
        self._refresh_agents()

    def _refresh_agents(self) -> None:
        """The focused task's agents bar, and whose transcript is on screen."""
        entries, view = self.agents.get(self.focus_task, []), self.views.get(self.focus_task)
        ids = [e["id"] for e in entries]
        shown = 0 if view is None else ids.index(view.id) if view.id in ids else None
        if view is not None:
            view = replace(view, finished=shown is None, last=not shown or shown == len(ids) - 1)
        heading, bar = self.query_one("#view-line", Static), self.query_one("#agents", Static)
        heading.display = view is not None
        bar.display = len(entries) > 1 or view is not None
        if view is not None:
            heading.update(view.heading(self.cut.get(self.focus_task, set())))
        if bar.display:
            text = agents_bar([e["name"] for e in entries], shown, view.name if view is not None and shown is None else "")
            if shown:
                text.append(f"\n  {entries[shown]['name']}: {entries[shown].get('status', '')}", style="dim")
            bar.update(text)

    def _refresh_tasks(self) -> None:
        text = Text()
        for t in self.tasks:
            mark = ">" if t.get("id") == self.focus_task else " "
            text.append(f"{mark} {t.get('id')} [{t.get('status', '')}] {t.get('title', '')}\n")
        self.query_one("#tasks", Static).update(text)
        self.query_one("#status", Static).update(
            Text(f"attached{' (read-only)' if self.read_only else ''} {self.session_id}  {self.folder}  "
                 "tab: switch task  ctrl+c: detach"))

    def _focused_questions(self) -> list[dict[str, Any]]:
        return [q for q in self.questions.values() if q.get("task_id") in (None, self.focus_task)]

    @property
    def _pending_question(self) -> dict[str, Any] | None:
        found = self._focused_questions()
        return found[0] if found else None

    @property
    def _question_queue(self) -> deque[dict[str, Any]]:
        return deque(self._focused_questions()[1:])

    def _refresh_bottom(self) -> None:
        try:
            live = self.query_one("#live-area", Static)
        except Exception:
            return
        asked = self._pending_question
        if self.read_only:
            if asked is None:
                live.update("")
            else:
                lines = [Text(str(asked.get("question", "")))]
                lines += [Text(f"  {i}. {ch}") for i, ch in enumerate(asked.get("choices") or [], 1)]
                lines.append(Text("waiting for an answer in the session (read-only)", style="dim"))
                live.update(Panel(Group(*lines), title="Question", padding=(0, 1)))
            return
        live.update(self._render_question_panel(asked) if asked is not None else self._render_idle_bottom())

    def _answer(self, asked: dict[str, Any], text: str) -> None:
        self.conn.answer(str(asked["id"]), text)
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
        asked = self._pending_question
        if asked is not None:
            event.stop()
            self._question_key(event, asked)
            return
        if event.key in ("left", "right") and not self.chat._draft:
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
                if self.views.pop(self.focus_task, None) is not None:       # the answer goes to the whole request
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
        asked = self._pending_question
        if asked is not None:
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
