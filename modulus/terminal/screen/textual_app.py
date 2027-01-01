# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The full-screen chat, a Textual app around a TerminalChat: starting and ending with it, the focused task's transcript,
the bottom of the screen, and starting what the person (or an automatic message) sends. Its other parts are its base
classes: keys and mouse (`keys.py`), the tasks' questions (`task_questions.py`) and what the bottom of the screen shows
(`bottom_dock.py`).
"""
from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.message import Message
from textual.messages import InBandWindowResize
from textual.widgets import RichLog, Static

from modulus.core.resources.inbox import is_automatic
from modulus.terminal.dashboard.inspector import apply_dashboard_action
from modulus.terminal.dashboard.textual_screen import DashboardScreen
from modulus.terminal.screen import listening
from modulus.terminal.screen.activity import Activity
from modulus.terminal.screen.background_pane import BackgroundView
from modulus.terminal.screen.bottom_dock import EXPECTED_SECONDS
from modulus.terminal.screen.console import TextualConsoleProxy
from modulus.terminal.screen.formatting import chat_theme, match_slash_commands
from modulus.terminal.screen.keys import ChatKeys
from modulus.terminal.screen.selectable import SelectableRichLog, SelectableStatic, put_on_clipboard
from modulus.terminal.screen.views import View, trim, whole
from modulus.terminal.sessions import addressing
from modulus.terminal.sessions.reporting import Reporting, next_queued
from modulus.terminal.sessions.sent import AttachedText
from modulus.terminal.tasks.task import TRANSCRIPT_MAX_ITEMS, TaskConsole

try:
    from textual.drivers.linux_driver import LinuxDriver as _LinuxDriver
except ImportError:  # Windows has no Linux driver
    _LinuxDriver = None


if _LinuxDriver is not None:

    class CellMouseDriver(_LinuxDriver):
        """Linux driver that keeps mouse reports in cells.

        Textual turns on pixel mouse reports (SGR 1016) and in-band resizes when a terminal
        supports them, then converts back by a pixel-to-cell ratio. Where that ratio is off
        the wheel lands on the wrong widget, so the /btw box could not be hit reliably.
        Cell reports are exact, and resizes still arrive by SIGWINCH.
        """

        def _enable_in_band_window_resize(self) -> None:
            pass

        def _enable_mouse_pixels(self) -> None:
            pass

        def process_message(self, message: Message) -> None:
            # A terminal that supports in-band resizes (Rex, Ghostty, kitty) answers Textual's query, and Textual
            # then ignores SIGWINCH, waiting for in-band reports that this driver never turned on. The app kept its
            # first size, so a pane moved to a phone drew a wide screen into a narrow one, frame over frame
            if isinstance(message, InBandWindowResize):
                return
            super().process_message(message)


class ModulusTerminalApp(ChatKeys):
    """Full-screen Textual app hosting TerminalChat with identical Rich styling."""

    def copy_to_clipboard(self, text: str) -> None:
        # Every copy (Ctrl+C or Cmd+C on a selection, Textual's own included) also reaches the system clipboard
        put_on_clipboard(self, text)

    def get_driver_class(self):
        driver = super().get_driver_class()
        if _LinuxDriver is not None and driver is _LinuxDriver:
            return CellMouseDriver
        return driver

    CSS = """
    Screen {
        background: transparent;
        color: ansi_default;
        layout: vertical;
        padding: 0;
        margin: 0;
        overflow: hidden;
    }
    #transcript {
        width: 1fr;
        height: 1fr;
        background: transparent;
        color: ansi_default;
        border: none;
        padding: 0;
        margin: 0;
        overflow-x: hidden;
        scrollbar-size: 0 0;
    }
    #view-line {
        display: none;
        height: auto;
        background: transparent;
    }
    #bottom-dock {
        width: 1fr;
        height: auto;
        max-height: 85%;
        background: transparent;
        padding: 0;
        margin: 0;
    }
    #live-area {
        width: 1fr;
        height: auto;
        background: transparent;
        padding: 0;
        margin: 0;
    }
    """

    def __init__(self, chat: Any) -> None:
        super().__init__(ansi_color=True)
        self.chat = chat
        self._orig_console = chat.console
        self._proxy_console = TextualConsoleProxy(self, chat.console)
        self._interrupted_at = float("-inf")
        self._question_lock = getattr(chat, "_input_lock", None) or threading.RLock()
        self._question_buf = ""
        self._busy_tasks: set[int] = set()
        self._user_quit = False
        self._main_thread_id = threading.get_ident()
        self._last_reflow_width: int = 0
        self._transcript_gen: int = 0
        # What #transcript shows: an entry of the agents bar, or None for the whole request (see _sync_view)
        self._shown_view: View | None = None
        chat._on_inbox_deliver = self._on_inbox_deliver

    @property
    def _worker_busy(self) -> bool:
        return self._focused_task_busy()

    def _focused_task_busy(self) -> bool:
        with self.chat._input_lock:
            task = self.chat.tasks.current
            return task.id in self._busy_tasks or task.status in ("running", "waiting")

    @property
    def _active_event(self) -> Any:
        chat = getattr(self, "chat", None)
        if chat is not None and hasattr(chat, "tasks"):
            return chat.tasks.current.event
        return getattr(self, "_fallback_active_event", None)

    @_active_event.setter
    def _active_event(self, value: Any) -> None:
        chat = getattr(self, "chat", None)
        if chat is not None and hasattr(chat, "tasks"):
            chat.tasks.current.event = value
        else:
            self._fallback_active_event = value

    # ---------- starting and ending ----------

    def compose(self) -> ComposeResult:
        log = SelectableRichLog(
            id="transcript",
            highlight=False,
            markup=False,
            auto_scroll=True,
            wrap=True,
            min_width=1,
        )
        # Keep keyboard focus off RichLog so ScrollView's up/down bindings never
        # hijack input history or cursor movement when the user clicks the pane.
        log.can_focus = False
        yield Static("", id="view-line")
        yield log
        with Vertical(id="bottom-dock"):
            yield SelectableStatic("", id="live-area")

    def on_mount(self) -> None:
        self._main_thread_id = threading.get_ident()
        # Every console that draws the transcript gets the chat's Markdown styles (inline code colored, not bold)
        for console in {id(c): c for c in (self.console, self._proxy_console, self._orig_console)}.values():
            try:
                console.push_theme(chat_theme())
            except Exception:
                pass
        self.chat.console = self._proxy_console
        self.chat._textual_app = self
        self._last_reflow_width = self.size.width
        self.chat.banner()
        # "Update available" under the prompt: from the last answer PyPI gave, asked again at most once a day
        from modulus.core import updates

        updates.running()
        self._update_notice = updates.notice()
        self._notice_checked = time.monotonic()
        updates.check_in_background(then=lambda: setattr(self, "_update_notice", updates.notice()))
        addressing.take(self.chat)
        self.chat._restore_tasks()
        self._start_session_bus()
        # Every task listens for Claude Code sessions from the start (CLAUDE_LISTEN), not only once it has run
        for task in list(self.chat.tasks.tasks.values()):
            self.chat._ensure_task_inbox(task)
        self.chat.listening = listening.start(self.chat)
        self._refresh_bottom()
        self.set_interval(0.08, self._tick)
        if self.chat.first_message:
            first, self.chat.first_message = self.chat.first_message, None
            self.call_after_refresh(self._send_first_message, first)

    def _send_first_message(self, text: str) -> None:
        """The message the chat was started with, sent as if the person had typed it."""
        self.chat._record_history(text)
        self.write_transcript(Text("> " + "\n  ".join(text.splitlines() or [text]), style="bold"))
        self._refresh_bottom()
        if text := self.chat.without_agents_scope(text):
            self._dispatch_text(text, task=self.chat.tasks.current)

    def on_unmount(self) -> None:
        self.chat._tell_closing()
        asking, self.chat.listening = self.chat.listening, None
        if asking is not None:
            asking.stop()
        self._stop_session_bus()
        addressing.release(self.chat)
        self._cancel_all_inboxes()
        self.chat._on_inbox_deliver = None
        self.chat.console = self._orig_console
        self.chat._textual_app = None

    def _start_session_bus(self) -> None:
        self._session_bus = None
        if os.environ.get("MODULUS_DISABLE_SESSION_BUS"):
            return
        from modulus.core.sessions.server import SessionBusServer

        deployment_name = self.chat.deployment.name if self.chat.deployment else ""
        folder = os.environ.get("MODULUS_CWD") or os.getcwd()
        server = SessionBusServer(
            session_id=self.chat.session_id,
            deployment=deployment_name,
            folder=folder,
            on_message=self.chat.deliver_session_message,
            tasks=self.chat._session_bus_tasks(),
            snapshot=self.chat.attach_snapshot,
            on_input=self.chat.deliver_attached_input,
            on_answer=self.answer_question,
            on_stop=self.chat.stop_background,
            on_output=self.chat.shell_output,
            reports_to=self.chat.reports_to,
            keeps=True,
            on_withdraw=self.chat.sent.withdraw,
            conversation=self.chat.conversation,
            was=addressing.was(self.chat),
            name=self.chat.name,
        )
        try:
            server.start()
            self._session_bus = server
            self.chat.reporting = Reporting(self.chat, self)
            self.chat.reporting.start()
        except OSError as exc:
            self._session_bus = None
            self.chat.console.print(
                Text(f"[modulus] warning: session messaging unavailable: {exc}", style="yellow")
            )

    def _stop_session_bus(self) -> None:
        reporting, self.chat.reporting = self.chat.reporting, None
        if reporting is not None:
            reporting.stop()
        bus = getattr(self, "_session_bus", None)
        self._session_bus = None
        if bus is not None:
            bus.stop()

    def _restart_session_bus(self) -> None:
        self._stop_session_bus()
        self._start_session_bus()
        if self.chat.listening is not None:
            self.chat.listening.wake()

    def _working_task_count(self) -> int:
        chat = getattr(self, "chat", None)
        if chat is None or not hasattr(chat, "tasks"):
            return 0
        return sum(
            1
            for t in list(chat.tasks.tasks.values())
            if t.status in ("running", "waiting") or t.id in self._busy_tasks
        )

    def _request_quit(self) -> None:
        """Ask once before quitting if any task is still working; otherwise quit immediately."""
        from modulus.core.git import merge_queue

        working, merges = self._working_task_count(), merge_queue.going()
        if working == 0 and not merges:
            self._begin_quit()
            return
        noun = "1 task is" if working == 1 else f"{working} tasks are"
        pronoun = "it" if working == 1 else "them"
        asked = [f"{noun} working; quit and pause {pronoun}?"] if working else []
        if merges:
            asked.append(f"{merge_queue.going_line(merges)}; quit and leave {'it' if len(merges) == 1 else 'them'} "
                         f"unmerged?")
        with self._question_lock:
            self._quit_confirm = {
                "question": " ".join(asked),
                "choices": ["yes", "no"],
                "done": threading.Event(),
            }
            self._question_buf = ""
        self._refresh_bottom()

    def _begin_quit(self) -> None:
        """Mark an intentional quit, cancel all active runs and pending questions, and exit."""
        self._quit_confirm = None
        self._user_quit = True
        if self._active_event is not None:
            self._active_event.cancel.set()
        chat = getattr(self, "chat", None)
        if chat is not None and hasattr(chat, "tasks"):
            for t in list(chat.tasks.tasks.values()):
                if t.event is not None:
                    t.event.cancel.set()
        self._cancel_all_questions()
        self._cancel_all_inboxes()
        self.exit(True)

    async def action_quit(self) -> None:
        """Mark Ctrl+Q as an intentional user quit so session-resume cleanup runs."""
        self._begin_quit()

    def _cancel_all_inboxes(self) -> None:
        chat = getattr(self, "chat", None)
        if chat is None:
            return
        chat._save_session_tasks()
        for t in list(chat.tasks.tasks.values()):
            if getattr(t, "inbox", None) is not None:
                t.inbox.cancel_all(close=True)

    # ---------- the transcript ----------

    @property
    def _transcript_items(self) -> list[Any]:
        return self.chat.tasks.current.transcript

    def on_resize(self, event: events.Resize) -> None:
        if event.size.width != self._last_reflow_width:
            self._last_reflow_width = event.size.width
            self._reflow_transcript(event.size.width)
        self._refresh_bottom()

    def _transcript_width(self, width: int | None = None) -> int:
        w = width if width is not None else self.size.width
        if w <= 0:
            w = self._orig_console.width
        return max(20, w - 1)

    def _reflow_transcript(self, width: int | None = None) -> None:
        try:
            log = self.query_one("#transcript", RichLog)
        except Exception:
            return
        at_bottom = log.is_vertical_scroll_end
        target_w = self._transcript_width(width)
        log.clear()
        for item in self._shown_items(self._transcript_items):
            log.write(item, width=target_w, shrink=True, scroll_end=False)
        if at_bottom:
            log.scroll_end(animate=False)

    class _TranscriptWrite(Message):
        def __init__(self, renderable: Any, append: bool = True, gen: int | None = None) -> None:
            super().__init__()
            self.renderable = renderable
            self.append = append
            self.gen = gen

    class _TranscriptClear(Message):
        pass

    def on_modulus_terminal_app__transcript_write(self, message: _TranscriptWrite) -> None:
        if message.gen is not None and message.gen != self._transcript_gen:
            return
        self._write_transcript_now(message.renderable, append=message.append)

    def on_modulus_terminal_app__transcript_clear(self, _message: _TranscriptClear) -> None:
        self.chat.tasks.current.forget_transcript()
        try:
            self.query_one("#transcript", RichLog).clear()
        except Exception:
            pass

    def _hand_over(self, message: Message, handler: Callable[[Any], None]) -> None:
        """Handle `message` at once on the main thread, or post it there from another. A closing chat takes none."""
        if threading.get_ident() == self._main_thread_id:
            handler(message)
            return
        try:
            self.post_message(message)
        except Exception:
            pass

    def write_transcript(self, renderable: Any) -> None:
        self._hand_over(self._TranscriptWrite(renderable), self.on_modulus_terminal_app__transcript_write)

    def write_transcript_only(self, renderable: Any, gen: int | None = None) -> None:
        """Write a renderable to the RichLog without appending to task.transcript (already recorded)."""
        self._hand_over(self._TranscriptWrite(renderable, append=False, gen=gen),
                        self.on_modulus_terminal_app__transcript_write)

    def _write_transcript_now(self, renderable: Any, append: bool = True) -> None:
        if append:
            self._transcript_items.append(renderable)
            trim(self._transcript_items, TRANSCRIPT_MAX_ITEMS)
        try:
            log = self.query_one("#transcript", RichLog)
            at_bottom = log.is_vertical_scroll_end or getattr(log, "follow_tail", False)
            log.write(renderable, width=self._transcript_width(), shrink=True, scroll_end=at_bottom)
        except Exception:
            pass

    def clear_transcript(self) -> None:
        self._hand_over(self._TranscriptClear(), self.on_modulus_terminal_app__transcript_clear)

    # ---------- what's on screen: a task, one of its agents or shells, the dashboard ----------

    def open_dashboard(self) -> None:
        def _push() -> None:
            self.push_screen(DashboardScreen(self.chat), callback=self._on_dashboard_closed)

        if threading.get_ident() == self._main_thread_id:
            _push()
        else:
            self.call_from_thread(_push)

    def _on_dashboard_closed(self, action: dict[str, Any] | None) -> None:
        apply_dashboard_action(self.chat, action)
        self._refresh_bottom()

    def _focus_task_on_main(self, task_id: int) -> bool:
        """Atomically focus task_id, bump transcript generation, copy transcript, and repaint."""
        with self.chat._input_lock:
            if task_id not in self.chat.tasks.tasks:
                return False
            self.chat._put_back_queued()
            task = self.chat.tasks.focus(task_id)
            if task is None:
                return False
            self.chat._selected_task = None
            self._transcript_gen += 1
            self._shown_view = task.view
            items = self._shown_items(task.transcript)
        with self._question_lock:
            self._question_buf = ""
        self._repaint_transcript(items)
        self._put_kept_questions()
        asked = self._pending_question
        if asked is not None and "kept" in asked and asked is not self._shown_question:
            asked["expected"] = time.monotonic() + EXPECTED_SECONDS     # they came to this task: the pause is enough
        self._refresh_bottom()
        self.chat._update_task_reports()
        return True

    def focus_task(self, task_id: int) -> bool:
        """Focus task_id, repaint #transcript from its transcript, and refresh the dock."""
        if task_id not in self.chat.tasks.tasks:
            return False
        if threading.get_ident() == self._main_thread_id:
            return self._focus_task_on_main(task_id)
        try:
            return bool(self.call_from_thread(self._focus_task_on_main, task_id))
        except Exception:
            return False

    def _shown_items(self, transcript: list[Any]) -> list[Any]:
        view = self._shown_view
        return whole(transcript) if view is None else view.lines(transcript)

    def _sync_view(self) -> None:
        """Show what's chosen in the agents bar: the whole request, or one entry's own transcript with whose it is."""
        task = self.chat.tasks.current
        act = task.activity
        if isinstance(act, Activity) and task.picked is None:
            task.view = act.view()
        task.refresh_view()
        items, follow = None, True
        with self.chat._input_lock:
            view, shown = task.view, self._shown_view
            self._shown_view = view
            if (view and view.key) != (shown and shown.key):
                # As for a switch to another task: lines on their way to the screen are in the store already
                self._transcript_gen += 1
                items = self._shown_items(task.transcript)
                # More output of the shell that's shown: someone who scrolled back in it stays there
                follow = not (isinstance(view, BackgroundView) and isinstance(shown, BackgroundView)
                              and view.entry == shown.entry)
            heading = view.heading(task.cut) if view is not None else None
        if items is not None:
            self._repaint_transcript(items, follow)
        try:
            line = self.query_one("#view-line", Static)
        except Exception:
            return      # the chat is closing: its widgets go one by one
        if heading is not None:
            line.update(heading)
        line.display = heading is not None

    def _repaint_transcript(self, items: list[Any], follow: bool = True) -> None:
        """Draw these lines, and go to the last one; without `follow` only when it was on screen before."""
        try:
            log = self.query_one("#transcript", RichLog)
        except Exception:
            return
        w = self._transcript_width()
        at = None if follow or log.is_vertical_scroll_end else log.scroll_y
        log.clear()
        for item in items:
            log.write(item, width=w, shrink=True, scroll_end=False)
        if at is None:
            log.scroll_end(animate=False)
        else:
            log.scroll_to(y=at, animate=False)

    # ---------- the bottom of the screen ----------

    def _background_counts(self) -> dict[str, int]:
        """The focused task's live shells and monitors, for the bar."""
        return self.chat.background(self.chat.tasks.current).counts()

    def _background_chosen(self) -> str:
        """The shell or monitor that's shown, for the bar."""
        picked = self.chat.tasks.current.picked
        return picked.label if picked is not None else ""

    def _tick(self) -> None:
        chat = self.chat
        # A newer Modulus installed while this chat runs (modulus update elsewhere) shows as /restart, checked twice a minute
        if time.monotonic() - getattr(self, "_notice_checked", 0.0) > 30:
            from modulus.core import updates
            self._notice_checked = time.monotonic()
            self._update_notice = updates.notice()
        act = chat.tasks.current.activity
        if act is not None:
            chat._drain_immediate_commands(act)
        else:
            # Drain any immediate commands queued while idle
            with chat._input_lock:
                imm = chat._immediate_commands.popleft() if chat._immediate_commands else None
            if imm is not None:
                self._dispatch_text(chat._pastes.expand(imm).strip())
        self._start_queued()
        self._put_kept_questions()
        self._refresh_bottom()
        chat.publish_agents()

    def _refresh_bottom(self) -> None:
        try:
            live_area = self.query_one("#live-area", Static)
        except Exception:
            return
        self._sync_view()
        before, asked = self._shown_question, self._sync_question()
        if asked is not before:
            self.chat._publish_tasks()      # a viewer goes by the task's status to show a kept question
        if asked is not None:
            self._btw_layout = None
            live_area.update(self._render_question_panel(asked))
            return
        act = self.chat.tasks.current.activity
        # A mouse selection in the input area would be wiped by the next redraw: while idle, hold the redraw
        # until it's copied or cleared (a running reply keeps its status line moving)
        if act is None and live_area in self.screen.selections and not self._input_changed_since_select():
            return
        self._held_input = None
        if act is not None:
            act.input_box = self._snapshot_input
            act.background_counts = self._background_counts
            act.background_chosen = self._background_chosen()
            live_area.update(act._render())
            self._btw_layout = act.btw_layout
        else:
            live_area.update(self._render_idle_bottom())

    def _input_changed_since_select(self) -> bool:
        """Whether the draft or the mode changed since a selection in the input area began (then the selection goes)."""
        with self.chat._input_lock:
            now = (self.chat._draft, self.chat._cursor, len(self.chat._queued), self.chat.tasks.focused,
                   listening.status_text(self.chat))
        held = getattr(self, "_held_input", None)
        if held is None:
            self._held_input = now
            return False
        if held != now:
            self.screen.clear_selection()
            return True
        return False

    # ---------- starting what was sent ----------

    @staticmethod
    def _format_queued_transcript(text: str) -> Text:
        lines = text.splitlines() or [text]
        if is_automatic(text):
            return Text("auto> " + "\n      ".join(lines), style="dim cyan")
        line = Text("> " + "\n  ".join(lines), style="bold")
        if isinstance(text, AttachedText):
            line.append("  [attached]", style="dim")
        return line

    def _take_queued(self, task: Any, text: str) -> str:
        """Write a queued message that starts now to its task's transcript, and return it with its pastes in full."""
        if text.strip():
            TaskConsole(self.chat, task).print(self._format_queued_transcript(text))
        return self.chat._pastes.expand(text).strip()

    class _InboxDeliver(Message):
        def __init__(self, task: Any) -> None:
            super().__init__()
            self.task = task

    def _on_inbox_deliver(self, task: Any) -> None:
        """Marshal inbox delivery onto the Textual main thread."""
        msg = self._InboxDeliver(task)
        if getattr(self, "is_running", False):
            try:
                self.post_message(msg)
            except Exception:
                pass
        else:
            self.on_modulus_terminal_app__inbox_deliver(msg)

    def on_modulus_terminal_app__inbox_deliver(self, message: _InboxDeliver) -> None:
        """Dispatch a queued automatic wake-up if ``task`` is idle and has no open question."""
        task = message.task
        with self.chat._input_lock:
            if self._user_quit or getattr(self, "_quit_confirm", None) is not None:
                return
            if task.id not in self.chat.tasks.tasks:
                return
            if (
                task.id in self._busy_tasks
                or task.status in ("running", "waiting")
                or (task.thread is not None and task.thread.is_alive())
                or task.held_by_question()
            ):
                return
            next_text = next_queued(self.chat, task)
        self._refresh_bottom()
        if next_text is not None:
            self._dispatch_text(self._take_queued(task, next_text), task=task)

    def _start_queued(self) -> None:
        """
        Start what waits on idle tasks. A task's own worker takes the next message when it ends, but one can still
        be left: queued just as the worker ended, or while a run resumed at startup was going. A stopped task keeps
        its queue, and so does one whose queued message is being edited.
        """
        with self.chat._input_lock:
            for task in self.chat.tasks.tasks.values():
                self.chat.release_held(task)
            waiting = [t for t in self.chat.tasks.tasks.values()
                       if t.queued and t.status != "stopped" and t.selected_queued is None]
        for task in waiting:
            self.on_modulus_terminal_app__inbox_deliver(self._InboxDeliver(task))

    def _handle_idle_enter(self) -> None:
        chat = self.chat
        handled = False
        raw = ""
        with chat._input_lock:
            # If slash autocomplete popup is open, accept the highlighted command
            # unless the user already typed a complete shorthand command like /q or /dash.
            if (
                chat._history_idx is None
                and chat._draft.startswith("/")
                and not chat._slash_dismissed
                and chat._draft.strip().lower() not in ("/q", "/dash")
            ):
                matches = match_slash_commands(chat._draft)
                if matches and chat._draft.strip() != matches[chat._slash_idx % len(matches)][0]:
                    chosen = matches[chat._slash_idx % len(matches)][0]
                    chat._draft = chosen + " "
                    chat._cursor = len(chat._draft)
                    chat._slash_dismissed = True
                    handled = True
            if not handled:
                raw = chat._draft
                chat._draft = ""
                chat._cursor = 0
                chat._history_idx = None
                chat._history_saved = ""
                chat._slash_idx = 0
                chat._slash_dismissed = False

        if handled:
            self._refresh_bottom()
            return

        chat.tasks.current.show_whole()     # where the answer goes
        text = raw.strip()
        if not text:
            target = chat.tasks.current
            with chat._input_lock:
                queued_text = next_queued(chat, target) if target.status != "stopped" else None
            if queued_text is not None and queued_text.strip():
                self.write_transcript(self._format_queued_transcript(queued_text))
            self._refresh_bottom()
            if queued_text is not None:
                self._dispatch_text(chat._pastes.expand(queued_text).strip(), task=target)
            return
        expanded = chat._pastes.expand(text).strip()
        chat._record_history(expanded)
        target = chat.tasks.current
        self.write_transcript(Text("> " + "\n  ".join(text.splitlines()), style="bold"))
        self._refresh_bottom()
        self._dispatch_text(expanded, task=target)

    def _dispatch_text(self, text: str, task: Any = None) -> None:
        if not text:
            return
        # Handle /dashboard directly on the Textual main thread
        if text.lower() in ("/dashboard", "/dash"):
            self.open_dashboard()
            return
        if text.lower() in ("/quit", "/exit", "/q"):
            self._request_quit()
            return

        target = task if task is not None else self.chat.tasks.current
        with self.chat._input_lock:
            self._busy_tasks.add(target.id)
            if not text.startswith(("/", "!")):
                target.status = "running"

        thread = threading.Thread(target=self._work_on, args=(target, text), daemon=True)
        with self.chat._input_lock:
            target.thread = thread
        thread.start()

    def _work_on(self, task: Any, text: str) -> None:
        """Handle a message on its task's own thread, and then the ones queued on the task meanwhile."""
        waiting: str | None = text
        try:
            while waiting is not None:
                try:
                    keep_going = self.chat.handle(text, task=task)
                except TypeError:
                    keep_going = self.chat.handle(text)
                if not keep_going:
                    self._user_quit = True
                    self.call_from_thread(self.exit, True)
                    return
                with self.chat._input_lock:
                    if task.status == "stopped" or task.held_by_question():
                        return
                    waiting = next_queued(self.chat, task)
                if waiting is not None:
                    text = self._take_queued(task, waiting)
        finally:
            following: str | None = None
            notice: list[str] | None = None
            with self.chat._input_lock:
                self._busy_tasks.discard(task.id)
                if task.status == "running":
                    task.status = "idle"
                if not self._user_quit and task.status != "stopped" and not task.held_by_question():
                    following = next_queued(self.chat, task)
                if following is None:
                    notice = self.chat._idle_notice(task)
            self.refresh_soon()
            if notice is not None:
                self.chat._push_idle(task, notice)
            if following is None:
                # Its workers' state is read from the entry, and the outcome is told already
                self.chat._notify_session_bus_tasks()
            else:
                self._dispatch_text(self._take_queued(task, following), task=task)
