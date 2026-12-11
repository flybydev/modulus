# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Textual view of a live chat session (``modulus attach``).

It shows the session's task list and the selected task's transcript, updated live from the
session bus attach stream. It reuses the chat's transcript widget, and (unless read-only) the
chat's input box, hint line and question panel: those methods are the chat app's own functions,
assigned below, not copies. Typing goes through a local chat that only holds the draft; Enter
sends it to the session. Detaching only closes this client's socket; the session never notices.
"""
from __future__ import annotations

import io
import threading
from collections import deque
from typing import Any

from rich.console import Console, Group
from rich.panel import Panel
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Static

from modulus.core.resources.runtime.terminal.activity import Activity
from modulus.core.resources.runtime.terminal.chat import TerminalChat
from modulus.core.resources.runtime.terminal.textual_app import (
    _KEY_TO_SEQ,
    ModulusTerminalApp,
    _SelectableRichLog,
)
from modulus.core.session_bus import AttachConnection

MAX_LINES = 2000


class AttachApp(App[None]):
    CSS = """
    Screen { layout: vertical; }
    #tasks { height: auto; max-height: 8; }
    #transcript { height: 1fr; scrollbar-size: 0 0; }
    #status { height: 1; }
    #live-area { height: auto; max-height: 85%; }
    """
    BINDINGS = [
        Binding("ctrl+c", "detach", "Detach", priority=True),
        Binding("ctrl+d", "detach", "Detach", priority=True),
        Binding("tab", "next_task", "Next task", priority=True),
        Binding("shift+tab", "previous_task", "Previous task", priority=True),
        Binding("right", "next_task", show=False),
        Binding("left", "previous_task", show=False),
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
        self.lines: dict[int, list[str]] = {int(k): list(v) for k, v in (snap.get("transcripts") or {}).items()}
        if not self.lines and snap.get("transcript"):
            self.lines[self.focus_task] = list(snap["transcript"])
        self.closed_message = ""
        self._detached = False

    def compose(self) -> ComposeResult:
        yield Static("", id="tasks")
        yield _SelectableRichLog(id="transcript", wrap=True, markup=False, highlight=False, max_lines=MAX_LINES)
        yield Static("", id="status")
        yield Static("", id="live-area")

    def on_mount(self) -> None:
        self._refresh_tasks()
        self._redraw()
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
        elif kind == "line":
            task = int(msg.get("task") or 0)
            store = self.lines.setdefault(task, [])
            store.append(str(msg.get("ansi", "")))
            del store[:-MAX_LINES]
            if task == self.focus_task:
                self._write(str(msg.get("ansi", "")))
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
        for ansi in self.lines.get(self.focus_task, []):
            log.write(Text.from_ansi(ansi))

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
