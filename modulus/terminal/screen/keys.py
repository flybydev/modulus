# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Keys, pastes and the mouse wheel in the full-screen chat: which part of it each is for. What isn't for the screen itself
(scrolling, switching tasks, a question, Ctrl+C) goes to the input draft as the sequence a terminal sends for it.
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from rich.text import Text
from textual import events
from textual.widgets import RichLog, Static

from modulus.terminal.commands import settings_commands
from modulus.terminal.dashboard.textual_screen import DashboardScreen
from modulus.terminal.screen.task_questions import TaskQuestions

_KEY_TO_SEQ: dict[str, str] = {
    "escape": "\x1b",
    "up": "\x1b[A",
    "down": "\x1b[B",
    "right": "\x1b[C",
    "left": "\x1b[D",
    "home": "\x1b[H",
    "end": "\x1b[F",
    "delete": "\x1b[3~",
    "backspace": "\x7f",
    "tab": "\t",
    "enter": "\r",
    "shift+enter": "\n",
    "alt+enter": "\n",
    "ctrl+j": "\n",
    "ctrl+o": "\x0f",
    "ctrl+v": "\x16",
    "ctrl+u": "\x15",
    "ctrl+a": "\x01",
    "ctrl+e": "\x05",
    "ctrl+k": "\x0b",
    "ctrl+w": "\x17",
    "ctrl+x": "\x18",
    "ctrl+c": "\x03",
    "ctrl+d": "\x04",
}


def key_sequence(event: events.Key) -> str | None:
    """A key as the terminal sends it, which is what InputMixin._feed_key takes; None for one it has no use for."""
    return _KEY_TO_SEQ.get(event.key) or (event.character if event.is_printable else None) or None


class ChatKeys(TaskQuestions):
    """The part of the full-screen chat that takes what the person does with keyboard and mouse."""

    # When Ctrl+C was last pressed with nothing to stop: again within two seconds quits
    _interrupted_at: float

    if TYPE_CHECKING:
        # ModulusTerminalApp (textual_app.py)
        @property
        def _worker_busy(self) -> bool: ...
        @property
        def _active_event(self) -> Any: ...
        def _request_quit(self) -> None: ...
        def focus_task(self, task_id: int) -> bool: ...
        def write_transcript(self, renderable: Any) -> None: ...
        def _handle_idle_enter(self) -> None: ...

    def _scroll_btw(self, delta: float) -> bool:
        """Scroll the /btw box when its answer overflows; True if it handled the event."""
        layout = self._btw_layout
        if layout is None:
            return False
        with self.chat._input_lock:
            self.chat._view.scroll_btw(delta, layout["total"], layout["window"])
        self._refresh_bottom()
        return True

    def _over_btw(self, event: events.MouseEvent) -> bool:
        layout = self._btw_layout
        if layout is None:
            return False
        try:
            region = self.query_one("#live-area", Static).region
        except Exception:
            return False
        # The box is the last thing in the dock, so it fills the bottom rows of the live area.
        return region.bottom - layout["rows"] <= event.screen_y < region.bottom

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self._scroll_by_wheel(event, -self.scroll_sensitivity_y)

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self._scroll_by_wheel(event, self.scroll_sensitivity_y)

    def _scroll_by_wheel(self, event: events.MouseEvent, lines: float) -> None:
        """Forward wheel events that bubble past #bottom-dock / #live-area to #transcript."""
        try:
            log = self.query_one("#transcript", RichLog)
            if event.widget is log:
                return
            if self._over_btw(event) and self._scroll_btw(lines):
                event.stop()
                return
            log.scroll_relative(y=lines, animate=False)
            event.stop()
        except Exception:
            pass

    def on_paste(self, event: events.Paste) -> None:
        event.stop()
        text = event.text or ""
        if not text:
            return
        if (asked := self._sync_question()) is not None:
            if not self._too_early(asked):
                self._question_buf += text
                self._refresh_bottom()
            return
        self.chat._edit_key("paste", printable=True)       # a paste replaces the selection, as typing does
        self.chat._feed_key("\x1b[200~" + text + "\x1b[201~")
        self._refresh_bottom()

    def on_key(self, event: events.Key) -> None:
        # Scroll an overflowing /btw box a line at a time; every other key still goes to the input.
        if event.key in ("shift+up", "shift+down") and self._btw_layout is not None and self._pending_question is None:
            event.stop()
            self._scroll_btw(-1 if event.key == "shift+up" else 1)
            return

        # Scroll transcript with PageUp / PageDown
        if event.key == "pageup":
            event.stop()
            self.query_one("#transcript", RichLog).scroll_page_up()
            return
        if event.key == "pagedown":
            event.stop()
            self.query_one("#transcript", RichLog).scroll_page_down()
            return

        # The chat's next mode (the code agent's: how actions are approved), also while a reply runs or a question waits
        if event.key == "shift+tab" and not isinstance(self.screen, DashboardScreen) \
                and settings_commands.cycle_mode(self.chat):
            event.stop()
            self._refresh_bottom()
            return

        # Word moves (Ctrl+arrows; Option+arrows switch tasks), Shift selection and readline's kill keys in the draft
        if self._pending_question is None and self.chat._edit_key(event.key, printable=bool(event.is_printable)):
            event.stop()
            self._refresh_bottom()
            return

        # Switch tasks with Alt+Left / Alt+Right (works even while a task has a pending question)
        if event.key == "alt+left":
            event.stop()
            task = self.chat.tasks.previous()
            self.focus_task(task.id)
            return
        if event.key == "alt+right":
            event.stop()
            task = self.chat.tasks.next()
            self.focus_task(task.id)
            return

        # Allow Ctrl+Q to reach Textual's action_quit binding even when a question is pending
        if event.key == "ctrl+q":
            return

        # A question that was about to come on screen by itself comes before this key, which it then ignores
        if event.key not in ("ctrl+c", "ctrl+d"):
            self._put_kept_questions()

        # Handle pending ask_user question
        if self._pending_question is not None:
            event.stop()
            self._handle_question_key(event)
            return

        # Handle Ctrl+C via action_help_quit (Textual's system binding) so it never
        # triggers Textual's stacking toast notifications or runs twice.
        if event.key == "ctrl+c":
            return

        # Handle Ctrl+D when idle and draft is empty
        if event.key == "ctrl+d":
            event.stop()
            with self.chat._input_lock:
                empty = not self.chat._draft
            if not self._worker_busy and empty:
                self._request_quit()
            return

        seq = key_sequence(event)
        if seq is None:
            return
        event.stop()

        # Pressing Enter while a task is selected in the task list focuses it
        if seq == "\r":
            with self.chat._input_lock:
                sel_tid = self.chat._selected_task if not self.chat._draft.strip() else None
            if sel_tid is not None:
                self.focus_task(sel_tid)
                return

        # When idle and pressing Enter, submit directly instead of queuing
        if not self._worker_busy and seq == "\r":
            self._handle_idle_enter()
            return

        prev_focused = self.chat.tasks.focused
        self.chat._feed_key(seq)
        if self.chat.tasks.focused != prev_focused:
            self.focus_task(self.chat.tasks.focused)
            return
        act = self.chat.tasks.current.activity
        if act is not None:
            self.chat._drain_immediate_commands(act)
        self._refresh_bottom()

    def action_help_quit(self) -> None:
        """Override Textual's built-in Ctrl+C toast popup with Modulus quit/stop handling."""
        if isinstance(self.screen, DashboardScreen):
            self.screen.dismiss(None)
            return
        if (asked := self._pending_question) is not None:
            self._resolve_pending_question("", asked)
            return
        # With text selected in the draft, Ctrl+C copies it rather than stopping or quitting
        selected = self.chat._selected_draft_text()
        if selected:
            self.copy_to_clipboard(selected)
            self.chat._sel_anchor = None
            self._refresh_bottom()
            return
        # And so does a mouse selection, in the transcript or the input area
        try:
            dragged = self.screen.get_selected_text()
        except Exception:
            dragged = None
        if dragged:
            self.copy_to_clipboard(dragged)
            self.screen.clear_selection()
            self.notify("Copied", timeout=1.5)
            return
        if self._active_event is not None:
            ev = self._active_event
            if ev.cancel.is_set():
                if not ev.error:
                    ev.error = {"stopped": True, "message": "Stopped by user"}
            else:
                ev.cancel.set()
                if self.chat._active_activity is not None:
                    self.chat._active_activity.stopping = True
            self._refresh_bottom()
            return
        now = time.monotonic()
        if now - self._interrupted_at < 2.0:
            self._begin_quit()
            return
        cleared = False
        with self.chat._input_lock:
            if self.chat._draft:
                self.chat._draft = ""
                self.chat._cursor = 0
                self.chat._history_idx = None
                self.chat._slash_idx = 0
                self.chat._slash_dismissed = False
                cleared = True
        if cleared:
            self._refresh_bottom()
        self._interrupted_at = now
        self.write_transcript(Text("  Press Ctrl+C again to quit", style="dim"))
