# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Read-only Textual view of a live chat session (``modulus attach``).

It shows the session's task list and the selected task's transcript, updated live from the
session bus attach stream. It reuses the chat's transcript widget. Detaching only closes
this client's socket; the session never notices.
"""
from __future__ import annotations

import threading
from typing import Any

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.widgets import Static

from modulus.core.resources.runtime.terminal.textual_app import _SelectableRichLog
from modulus.core.session_bus import AttachConnection

MAX_LINES = 2000


class AttachApp(App[None]):
    CSS = """
    Screen { layout: vertical; }
    #tasks { height: auto; max-height: 8; }
    #transcript { height: 1fr; scrollbar-size: 0 0; }
    #status { height: 1; }
    """
    BINDINGS = [
        Binding("ctrl+c", "detach", "Detach", priority=True),
        Binding("ctrl+d", "detach", "Detach", priority=True),
        Binding("tab", "next_task", "Next task", priority=True),
        Binding("shift+tab", "previous_task", "Previous task", priority=True),
        Binding("right", "next_task", show=False),
        Binding("left", "previous_task", show=False),
    ]

    def __init__(self, conn: AttachConnection) -> None:
        super().__init__()
        self.conn = conn
        snap = conn.snapshot
        self.session_id = str(snap.get("session_id", ""))
        self.folder = str(snap.get("folder", ""))
        self.tasks: list[dict[str, Any]] = list(snap.get("tasks") or [])
        self.focused: int = int(snap.get("focused") or (self.tasks[0]["id"] if self.tasks else 1))
        self.lines: dict[int, list[str]] = {int(k): list(v) for k, v in (snap.get("transcripts") or {}).items()}
        if not self.lines and snap.get("transcript"):
            self.lines[self.focused] = list(snap["transcript"])
        self.closed_message = ""
        self._detached = False

    def compose(self) -> ComposeResult:
        yield Static("", id="tasks")
        yield _SelectableRichLog(id="transcript", wrap=True, markup=False, highlight=False, max_lines=MAX_LINES)
        yield Static("", id="status")

    def on_mount(self) -> None:
        self._refresh_tasks()
        self._redraw()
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
            if task == self.focused:
                self._write(str(msg.get("ansi", "")))
        elif kind == "closed":
            self.closed_message = str(msg.get("message", "closed"))
            self.query_one("#status", Static).update(Text(f"Detached: {self.closed_message}. Press ctrl+c to exit."))

    def _write(self, ansi: str) -> None:
        self.query_one("#transcript", _SelectableRichLog).write(Text.from_ansi(ansi))

    def _redraw(self) -> None:
        log = self.query_one("#transcript", _SelectableRichLog)
        log.clear()
        for ansi in self.lines.get(self.focused, []):
            log.write(Text.from_ansi(ansi))

    def _refresh_tasks(self) -> None:
        text = Text()
        for t in self.tasks:
            mark = ">" if t.get("id") == self.focused else " "
            text.append(f"{mark} {t.get('id')} [{t.get('status', '')}] {t.get('title', '')}\n")
        self.query_one("#tasks", Static).update(text)
        self.query_one("#status", Static).update(
            Text(f"attached (read-only) {self.session_id}  {self.folder}  tab: switch task  ctrl+c: detach"))

    def _switch(self, step: int) -> None:
        ids = [int(t["id"]) for t in self.tasks]
        if not ids:
            return
        index = ids.index(self.focused) if self.focused in ids else 0
        self.focused = ids[(index + step) % len(ids)]
        self._refresh_tasks()
        self._redraw()

    def action_next_task(self) -> None:
        self._switch(1)

    def action_previous_task(self) -> None:
        self._switch(-1)

    def action_detach(self) -> None:
        self._detached = True
        self.conn.close()
        self.exit()
