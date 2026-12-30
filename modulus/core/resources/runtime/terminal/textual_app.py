# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Full-screen Textual application for Modulus terminal chat.

Preserves the exact Rich visual style of TerminalChat (banner, transcript,
Activity spinner/tools, input chrome, /btw, /parallel, and /dashboard) while
running in Textual's alternate screen with smooth scrolling and resize handling.
"""
from __future__ import annotations

import contextvars
import io
import os
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from rich.console import Console, Group
from rich.panel import Panel
from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.message import Message
from textual.messages import InBandWindowResize
from textual.selection import Selection
from textual.strip import Strip
from textual.widgets import RichLog, Static

from modulus.core.resources.human import AGENT_SAYS, ONE_BY_ONE, question_kind, question_summary
from modulus.core.resources.runtime.dashboard.inspector import apply_dashboard_action
from modulus.core.resources.runtime.dashboard.textual_screen import DashboardScreen
from modulus.core.resources.runtime.terminal import addressing, listening, settings_commands
from modulus.core.resources.runtime.terminal.activity import Activity, background_bar, hint_line
from modulus.core.resources.runtime.terminal.background_pane import BackgroundView
from modulus.core.resources.runtime.terminal.formatting import (
    ACCENT,
    CODE_STYLE,
    _match_slash_commands,
    chat_theme,
    inline_markdown,
)
from modulus.core.resources.runtime.terminal.reporting import Reporting, next_queued, workers_behind
from modulus.core.resources.runtime.terminal.sent import AttachedText
from modulus.core.resources.runtime.terminal.task import REQUEST_STOPPED, TRANSCRIPT_MAX_ITEMS, cancel_asked
from modulus.core.resources.runtime.terminal.views import View, trim, whole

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


# Selected text: reversed, so it stays readable whatever its colors (a theme's selection color can match the text's)
SELECTED = Style(reverse=True)
# Seconds a question left by an automatic turn takes no keys after it came on screen, and after each key it ignored:
# someone who had started typing doesn't approve something with the next digit
KEPT_QUESTION_PAUSE = 0.6
# Seconds after the person asked for a question (/watchers ask, say) in which it counts as expected when it shows
EXPECTED_SECONDS = 2.0


def _highlight(line: Strip, span: tuple[int, int] | None) -> Strip:
    """`line` with the cells in `span` (start, end; end -1 for the rest of the line) shown as selected."""
    if span is None:
        return line
    start, end = span
    if end == -1:
        end = line.cell_length
    if start >= end:
        return line
    before = line.crop(0, start) if start > 0 else Strip([], 0)
    chosen = line.crop(start, end)
    selected = Strip(Segment.apply_style(chosen._segments, post_style=SELECTED), chosen.cell_length)
    after = line.crop(end) if end < line.cell_length else Strip([], 0)
    return Strip.join([before, selected, after])


def _with_selection(widget: Any, line: Strip, y: int) -> Strip:
    """A widget's line with its selection painted and every cell's offset, so the mouse can select it."""
    selection = widget.text_selection
    if selection is not None:
        line = _highlight(line, selection.get_span(y))
    return line.apply_offsets(0, y)


def _copy(app: Any, text: str) -> None:
    """
    Put text on the clipboard. The terminal is asked (OSC 52, which reaches the person's machine over SSH too), and
    on this machine the system's own tool does it as well, since many terminals ignore OSC 52.
    """
    import shutil
    import subprocess

    App.copy_to_clipboard(app, text)
    if os.environ.get("SSH_CONNECTION"):
        return
    for command in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]):
        if shutil.which(command[0]):
            try:
                subprocess.run(command, input=text.encode("utf-8"), timeout=2, check=False)
            except (OSError, subprocess.SubprocessError):
                continue
            return


class _SelectableStatic(Static):
    """The input area: what it shows can be selected with the mouse and copied, like the transcript."""

    def update(self, content: Any = "", *, layout: bool = True) -> None:
        self._shown = content
        super().update(content, layout=layout)

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        shown = getattr(self, "_shown", None)
        if shown is None:
            return None
        console = Console(width=max(self.size.width, 1), record=True, file=io.StringIO(), color_system=None)
        console.print(shown)
        text = "\n".join(line.rstrip() for line in console.export_text().splitlines())
        return selection.extract(text), "\n"

    def selection_updated(self, selection: Selection | None) -> None:
        self.refresh()

    def render_line(self, y: int) -> Strip:
        # Rich content carries no positions, so a drag can't be mapped onto it: give each cell its offset (as the
        # transcript does), and paint the selected part
        return _with_selection(self, super().render_line(y), y)


class _SelectableRichLog(RichLog):
    """RichLog with Textual text selection and highlight support."""

    # Whether the view follows new output. Only scrolling changes it, so a burst
    # of writes (whose layout hasn't caught up yet) can't make us lose the bottom.
    follow_tail = True

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        self.follow_tail = self.max_scroll_y - new_value <= 1

    def on_resize(self, _event: events.Resize) -> None:
        # Lower or narrower, the same position is further from the last line
        if self.follow_tail:
            self.scroll_end(animate=False)

    def get_selection(self, selection: Selection) -> tuple[str, str] | None:
        text = "\n".join(line.text for line in self.lines)
        return selection.extract(text), "\n"

    def selection_updated(self, selection: Selection | None) -> None:
        self._line_cache.clear()
        self.refresh()

    def _render_line(self, y: int, scroll_x: int, width: int) -> Strip:
        if y >= len(self.lines):
            return Strip.blank(width, self.rich_style)

        selection = self.text_selection
        key = (y + self._start_line, scroll_x, width, self._widest_line_width)
        if selection is None and key in self._line_cache:
            return self._line_cache[key]

        line = self.lines[y]
        if selection is not None:
            line = _highlight(line, selection.get_span(y))

        line = line.crop_extend(scroll_x, scroll_x + width, self.rich_style)
        line = line.apply_offsets(scroll_x, y)

        if selection is None:
            self._line_cache[key] = line
        return line


# What a command prints, kept as text too for a program that sent it (`modulus send`)
_captured: contextvars.ContextVar[list[io.StringIO] | None] = contextvars.ContextVar("modulus_captured", default=None)


@contextmanager
def capture_output() -> Iterator[io.StringIO]:
    """Also collect, as plain text, what the code inside prints to the chat's console."""
    buf = io.StringIO()
    held = [buf]
    token = _captured.set(held)
    try:
        yield buf
    finally:
        held.clear()    # a task the command started has a copy of this context: it stops collecting
        _captured.reset(token)


def output_is_captured() -> bool:
    """Whether the running command's output goes back to a program that sent it (capture_output)."""
    return bool(_captured.get())


class _TextualConsoleProxy:
    """Routes TerminalChat.console.print() into Textual's RichLog transcript."""

    def __init__(self, app: ModulusTerminalApp, base: Console) -> None:
        self._app = app
        self._base = base

    @property
    def width(self) -> int:
        try:
            w = self._app.size.width
            if w > 0:
                return w
        except Exception:
            pass
        return self._base.width

    @property
    def height(self) -> int:
        try:
            h = self._app.size.height
            if h > 0:
                return h
        except Exception:
            pass
        return self._base.height

    @property
    def is_terminal(self) -> bool:
        return True

    @property
    def file(self):
        return self._base.file

    def print(self, *objects: Any, sep: str = " ", end: str = "\n", style: str | None = None, **kwargs: Any) -> None:
        if not objects:
            renderable: Any = Text("")
        elif len(objects) == 1:
            obj = objects[0]
            if isinstance(obj, str):
                renderable = Text(obj, style=style or "")
            else:
                renderable = obj
        else:
            parts: list[Any] = []
            for i, obj in enumerate(objects):
                if i > 0 and sep:
                    parts.append(sep)
                parts.append(obj if isinstance(obj, (str, Text)) else str(obj))
            renderable = Text.assemble(*parts)
            if style:
                renderable.stylize(style)
        for captured in _captured.get() or []:
            Console(file=captured, force_terminal=False, color_system=None, width=200).print(renderable)
        self._app.write_transcript(renderable)

    def clear(self) -> None:
        self._app.clear_transcript()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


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


class ModulusTerminalApp(App[bool]):
    """Full-screen Textual app hosting TerminalChat with identical Rich styling."""

    def copy_to_clipboard(self, text: str) -> None:
        # Every copy (Ctrl+C or Cmd+C on a selection, Textual's own included) also reaches the system clipboard
        _copy(self, text)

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
        self._proxy_console = _TextualConsoleProxy(self, chat.console)
        self._interrupted_at = float("-inf")
        self._question_lock = getattr(chat, "_input_lock", None) or threading.RLock()
        self._question_buf: str = ""
        self._busy_tasks: set[int] = set()
        self._user_quit = False
        self._main_thread_id = threading.get_ident()
        self._idle_activity = Activity(self._proxy_console, chat.show_thinking, chat.reports)
        self._last_reflow_width: int = 0
        self._transcript_gen: int = 0
        # What #transcript shows: an entry of the agents bar, or None for the whole request (see _sync_view)
        self._shown_view: View | None = None
        self._btw_layout: dict[str, int] | None = None
        chat._on_inbox_deliver = self._on_inbox_deliver

    @property
    def _worker_busy(self) -> bool:
        return self._focused_task_busy()

    def _focused_task_busy(self) -> bool:
        with self.chat._input_lock:
            task = self.chat.tasks.current
            return task.id in self._busy_tasks or task.status in ("running", "waiting")

    def _task_questions(self) -> deque[dict[str, Any]]:
        chat = getattr(self, "chat", None)
        if chat is not None and hasattr(chat, "tasks"):
            return chat.tasks.current.questions
        q = getattr(self, "_fallback_questions", None)
        if q is None:
            q = deque()
            self._fallback_questions = q
        return q

    @property
    def _transcript_items(self) -> list[Any]:
        chat = getattr(self, "chat", None)
        if chat is not None and hasattr(chat, "tasks"):
            return chat.tasks.current.transcript
        items = getattr(self, "_fallback_transcript_items", None)
        if items is None:
            items = []
            self._fallback_transcript_items = items
        return items

    @_transcript_items.setter
    def _transcript_items(self, value: list[Any]) -> None:
        chat = getattr(self, "chat", None)
        if chat is not None and hasattr(chat, "tasks"):
            chat.tasks.current.transcript = value
        else:
            self._fallback_transcript_items = value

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

    # The question on screen when it was last drawn or got a key (see _sync_question)
    _shown_question: dict[str, Any] | None = None
    # Whether a key is being taken as an answer: the person is reading, so they expect the question that follows it
    _answering = False

    @property
    def _pending_question(self) -> dict[str, Any] | None:
        """The question to show. One kept from an automatic turn stays open while it can't be shown (_kept_shows)."""
        if getattr(self, "_quit_confirm", None) is not None:
            return self._quit_confirm
        return next((asked for asked in list(self._task_questions()) if "kept" not in asked or self._kept_shows()), None)

    def _kept_shows(self) -> bool:
        """Whether there's room for a kept question: no turn runs, and the person isn't writing or on the dashboard."""
        with self.chat._input_lock:
            if self.chat._draft or self._focused_task_busy():
                return False
        return not any(isinstance(screen, DashboardScreen) for screen in self.screen_stack)

    def _sync_question(self) -> dict[str, Any] | None:
        """
        The question to show, noting when it's another one than before: what was typed for that one is put aside until
        it's back. A kept question that comes on screen by itself (not `expected`, which holds until a time) is `unseen`
        until a first key.
        """
        with self._question_lock:
            asked, before = self._pending_question, self._shown_question
            if asked is before:
                return asked
            if before is not None:
                before["typed"] = self._question_buf
            self._question_buf = asked.pop("typed", "") if asked is not None else ""
            self._shown_question = asked
            if asked is not None and ("kept" in asked or (before is not None and "kept" in before)):
                now = asked["put_at"] = time.monotonic()
                expected = now < asked.pop("expected", 0.0) or self._answering
                asked["unseen"] = "kept" in asked and not expected
        return asked

    def _too_early(self, asked: dict[str, Any]) -> bool:
        """
        Whether a key (or paste) may have been meant for something else than this question, and is ignored: the first
        one after it came by itself, and any that comes within the pause, which each ignored one starts again.
        """
        now = time.monotonic()
        early = bool(asked.get("unseen")) or now - asked.get("put_at", float("-inf")) < KEPT_QUESTION_PAUSE
        if early:
            asked["unseen"], asked["put_at"] = False, now
            self._refresh_bottom()
        return early

    @_pending_question.setter
    def _pending_question(self, value: dict[str, Any] | None) -> None:
        q = self._task_questions()
        if value is None:
            if q:
                q.popleft()
        elif q:
            q[0] = value
        else:
            q.append(value)

    @property
    def _question_queue(self) -> deque[dict[str, Any]]:
        q = self._task_questions()
        return deque(list(q)[1:])

    @_question_queue.setter
    def _question_queue(self, value: deque[dict[str, Any]]) -> None:
        q = self._task_questions()
        head = q[0] if q else None
        q.clear()
        if head is not None:
            q.append(head)
        q.extend(value)

    def compose(self) -> ComposeResult:
        log = _SelectableRichLog(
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
            yield _SelectableStatic("", id="live-area")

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
        from modulus.core.session_bus import SessionBusServer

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

    class _RefreshBottom(Message):
        pass

    def on_modulus_terminal_app__transcript_write(self, message: _TranscriptWrite) -> None:
        if message.gen is not None and message.gen != self._transcript_gen:
            return
        self._write_transcript_now(message.renderable, append=message.append)

    def on_modulus_terminal_app__transcript_clear(self, _message: _TranscriptClear) -> None:
        self._clear_transcript_now()

    def on_modulus_terminal_app__refresh_bottom(self, _message: _RefreshBottom) -> None:
        self._refresh_bottom()

    def write_transcript(self, renderable: Any) -> None:
        if threading.get_ident() == self._main_thread_id:
            self._write_transcript_now(renderable, append=True)
        else:
            try:
                self.post_message(self._TranscriptWrite(renderable, append=True))
            except Exception:
                pass

    def write_transcript_only(self, renderable: Any, gen: int | None = None) -> None:
        """Write a renderable to the RichLog without appending to task.transcript (already recorded)."""
        if threading.get_ident() == self._main_thread_id:
            if gen is not None and gen != self._transcript_gen:
                return
            self._write_transcript_now(renderable, append=False)
        else:
            try:
                self.post_message(self._TranscriptWrite(renderable, append=False, gen=gen))
            except Exception:
                pass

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
        if threading.get_ident() == self._main_thread_id:
            self._clear_transcript_now()
        else:
            try:
                self.post_message(self._TranscriptClear())
            except Exception:
                pass

    def _clear_transcript_now(self) -> None:
        chat = getattr(self, "chat", None)
        if chat is not None and hasattr(chat, "tasks"):
            chat.tasks.current.forget_transcript()
        else:
            self._transcript_items.clear()
        try:
            log = self.query_one("#transcript", RichLog)
            log.clear()
        except Exception:
            pass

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

    def _task_questions_for(self, task_id: int | None = None) -> deque[dict[str, Any]]:
        chat = getattr(self, "chat", None)
        if chat is not None and hasattr(chat, "tasks"):
            if task_id is not None and task_id in chat.tasks.tasks:
                return chat.tasks.tasks[task_id].questions
            return chat.tasks.current.questions
        if not hasattr(self, "_fallback_questions"):
            self._fallback_questions: deque[dict[str, Any]] = deque()
        return self._fallback_questions

    def request_user_answer(self, asked: dict[str, Any], task_id: int | None = None, first: bool = False) -> None:
        """
        Queue an ask_user prompt on its task (shown in the dock when that task is focused); `first` puts it before
        those that wait.
        """
        tid = task_id if task_id is not None else asked.get("task_id")
        chat = getattr(self, "chat", None)
        counted = chat.tasks.tasks.get(tid) if chat is not None and tid is not None else None
        if counted is not None and counted.activity is not None:
            counted.activity.questions += 1
        if tid is None and getattr(self, "chat", None) is not None:
            tid = self.chat.tasks.current.id
        asked["task_id"] = tid
        asked.setdefault("id", uuid.uuid4().hex[:8])
        asked.setdefault("answered", False)
        with self._question_lock:
            q = self._task_questions_for(tid)
            if tid is None or tid == self.chat.tasks.focused:
                if not q:
                    self._question_buf = ""
            task = chat.tasks.tasks.get(tid) if chat is not None and tid is not None else None
            if task is not None:
                # Just after another one went, the rest of that pause holds for this one
                asked["put_at"] = max(asked.get("put_at", task.gone_at), task.gone_at)
            if first:
                q.appendleft(asked)
            else:
                q.append(asked)
        chat = getattr(self, "chat", None)
        if chat is not None:
            chat.publish_attach({"type": "question", **self._question_info(asked, tid)})
        if threading.get_ident() == self._main_thread_id:
            self._refresh_bottom()
        else:
            try:
                self.post_message(self._RefreshBottom())
            except Exception:
                pass

    def _question_info(self, asked: dict[str, Any], task_id: int | None) -> dict[str, Any]:
        chat = getattr(self, "chat", None)
        task = chat.tasks.tasks.get(task_id) if chat is not None and task_id is not None else None
        return {"id": asked.get("id"), "task_id": task_id, "question": asked.get("question", ""),
                "summary": question_summary(asked.get("question", "")),
                "choices": asked.get("choices"), "kind": question_kind(asked.get("choices")),
                "task_title": task.title if task is not None else "", "agent": None, "role": None,
                "destructive": False, **(asked.get("from") or {}),
                **({"kept": True} if "kept" in asked else {}),
                # A question that puts several approvals: each one's own question, in full
                **({"batch": [one["question"] for one in asked["batch"]]} if asked.get("batch") else {})}

    def open_questions(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        """Unanswered questions of every task, each with what it's published as."""
        with self._question_lock:
            tasks = list(self.chat.tasks.tasks.values())
            return [(a, self._question_info(a, t.id)) for t in tasks for a in t.questions if not a.get("answered")]

    def pending_question_infos(self) -> list[dict[str, Any]]:
        """Unanswered questions of every task, for the attach snapshot."""
        return [info for _, info in self.open_questions()]

    def answer_question(self, question_id: str, text: str, sender: str = "") -> bool:
        """
        Answer a specific question by id (from an attached viewer, or the agent of the session `sender`). False if it was
        already answered.
        """
        with self._question_lock:
            found = next((a for t in self.chat.tasks.tasks.values() for a in t.questions
                          if a.get("id") == question_id), None)
        if found is None:
            return False
        return self._resolve_pending_question(text, asked=found, sender=sender, elsewhere=True)

    def _resolve_pending_question(self, answer: str, asked: dict[str, Any] | None = None, sender: str = "",
                                  elsewhere: bool = False) -> bool:
        """Answer a question (default: the focused task's current one); whoever gets there first wins.

        `elsewhere` says that the answer isn't from this chat's keyboard. Returns False when the question was already
        answered, so two answerers can't collide.
        """
        asked = asked if asked is not None else self._pending_question
        chat = getattr(self, "chat", None)
        task = chat.tasks.tasks.get(asked.get("task_id")) if chat is not None and asked is not None else None
        if task is not None and asked is not None and (
                "kept" in asked or (asked.get("batch") and answer.strip().lower() == ONE_BY_ONE)):
            # Until each is put by itself, none of them is on screen: a withdrawal waits for that. A kept one is off the
            # screen before the inbox has its answer, and mustn't be put again in between
            with task.putting:
                return self._resolve(answer, asked, sender, elsewhere)
        return self._resolve(answer, asked, sender, elsewhere)

    def _resolve(self, answer: str, asked: dict[str, Any] | None, sender: str = "", elsewhere: bool = False) -> bool:
        confirm_quit: bool | None = None
        with self._question_lock:
            quitting = getattr(self, "_quit_confirm", None)
            if quitting is not None and (asked is None or asked is quitting):
                self._quit_confirm = None
                self._question_buf = ""
                confirm_quit = answer.strip().lower() in ("yes", "y")
            else:
                if asked is None:
                    q = self._task_questions()
                    if not q:
                        return False
                    asked = q[0]
                if asked.get("answered"):
                    return False
                was_shown = self._pending_question is asked
                asked["answer"], asked["answered_by"] = answer, sender
                asked["answered"] = True
                chat = getattr(self, "chat", None)
                holders = [t.questions for t in chat.tasks.tasks.values()] if chat is not None else []
                holders.append(self._task_questions_for(asked.get("task_id")))
                for held in holders:
                    if asked in held:
                        held.remove(asked)
                if was_shown:
                    self._question_buf = ""
                    if elsewhere and chat is not None:
                        chat.tasks.current.question_gone()
        if confirm_quit is not None:
            if confirm_quit:
                self._begin_quit()
            else:
                self._refresh_bottom()
            return True
        # Not the quit confirmation, so the branch above found the question (or returned)
        assert asked is not None
        asked["done"].set()
        if getattr(self, "chat", None) is not None:
            self.chat.publish_attach({"type": "question_answered", "id": asked.get("id")})
        if asked.get("then") is not None:
            asked["then"](answer)
        chat = getattr(self, "chat", None)
        if chat is not None and (task := chat.tasks.tasks.get(asked.get("task_id"))) is not None:
            chat.put_gathered(task)
        if threading.get_ident() == self._main_thread_id:
            self._refresh_bottom()
        else:
            try:
                self.post_message(self._RefreshBottom())
            except Exception:
                pass
        return True

    def refresh_soon(self) -> None:
        """Redraw the bottom dock, from any thread."""
        try:
            self.post_message(self._RefreshBottom())
        except Exception:
            pass

    def cancel_task_questions(self, task_id: int) -> None:
        """
        Release what a request of task_id waits for, on screen or held back, and refresh the bottom dock. Questions
        kept from automatic turns stay: no request waits for them.
        """
        removed = False
        cancelled_ids: list[Any] = []
        with self._question_lock:
            q = self._task_questions_for(task_id)
            head = q[0] if q else None
            keep: deque[dict[str, Any]] = deque()
            task = self.chat.tasks.tasks.get(task_id)
            if task is not None:
                for held in task.gathering:
                    cancel_asked(held)
                task.gathering.clear()
            for asked in q:
                if asked.get("task_id", task_id) == task_id and "kept" not in asked:
                    cancelled_ids.append(asked.get("id"))
                    cancel_asked(asked)
                    removed = True
                else:
                    keep.append(asked)
            if removed:
                q.clear()
                q.extend(keep)
                if task_id == self.chat.tasks.focused and head is not None:
                    self._question_buf = ""
        if removed:
            self.chat.questions_withdrawn(cancelled_ids, REQUEST_STOPPED)
            if threading.get_ident() == self._main_thread_id:
                self._refresh_bottom()
            else:
                try:
                    self.post_message(self._RefreshBottom())
                except Exception:
                    pass

    def _cancel_all_questions(self) -> None:
        """Release all pending and queued ask_user prompts across every task so tool threads exit."""
        pending: list[dict[str, Any]] = []
        chat = getattr(self, "chat", None)
        if chat is not None and hasattr(chat, "tasks"):
            for t in list(chat.tasks.tasks.values()):
                with t.putting, self._question_lock:
                    pending.extend([*t.questions, *t.gathering])
                    t.questions.clear()
                    t.gathering.clear()
        with self._question_lock:
            if hasattr(self, "_fallback_questions") and self._fallback_questions:
                pending.extend(self._fallback_questions)
                self._fallback_questions.clear()
            self._question_buf = ""
        for asked in pending:
            cancel_asked(asked)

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
        from modulus.core import merge_queue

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

    def _focus_task_on_main(self, task_id: int) -> bool:
        """Atomically focus task_id, bump transcript generation, copy transcript, and repaint."""
        with self.chat._input_lock:
            if task_id not in self.chat.tasks.tasks:
                return False
            if self.chat._selected_queued is not None:
                self.chat._commit_selected_queued(delete_if_empty=False)
                self.chat._selected_queued = None
                self.chat._draft, self.chat._saved_draft = self.chat._saved_draft, ""
                self.chat._cursor = len(self.chat._draft)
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

    def _put_kept_questions(self) -> bool:
        """
        Put what automatic turns of the focused task asked to the person, as soon as it can be shown. Every tick looks,
        so it doesn't matter what it waited for. True when there was something to put.
        """
        chat = self.chat
        if self._user_quit or self._pending_question is not None or not self._kept_shows():
            return False
        task = chat.tasks.current
        if task.inbox is None or all(kept.put_off for kept in task.inbox.kept_questions()):
            return False
        # Another thread is answering or withdrawing one: the next tick looks again, rather than the screen waiting
        if not task.putting.acquire(blocking=False):
            return False
        try:
            return chat.put_kept_questions(task) > 0
        finally:
            task.putting.release()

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

    def _snapshot_input(self) -> tuple[str, list[str], int | None, dict[str, Any]]:
        chat = self.chat
        with chat._input_lock:
            tasks_snap = chat.tasks.snapshot() if len(chat.tasks.tasks) > 1 else []
            return (
                chat._draft,
                list(chat._queued),
                chat._selected_queued,
                {
                    "cursor": chat._cursor,
                    "selection": chat._draft_selection(),
                    "slash_idx": chat._slash_idx,
                    "slash_dismissed": chat._slash_dismissed,
                    "history_pos": (chat._history_idx + 1, len(chat._history)) if chat._history_idx is not None else None,
                    "btw": chat._view.btw_snapshot(),
                    "tasks": tasks_snap,
                    "selected_task": chat._selected_task,
                    "focused_task": chat.tasks.focused,
                    "mode": listening.status_text(chat),
                },
            )

    def _wrapped_height(self, parts: list[Any], width: int) -> int:
        total = 0
        for part in parts:
            plain = part.plain if isinstance(part, Text) else str(part)
            total += len(Text(plain).wrap(self.console, width)) or 1
        return total

    def _fit_question(self, q: str, tail_lines: list[Any]) -> Any:
        """The question text, cut to its first and last lines when the dock can't hold it.

        The dock is capped at 85% of the screen, so the options and hint (tail_lines) keep
        their rows and the question gets what is left. ctrl+o prints the full text.
        """
        width = max(10, self.size.width - 4)
        # Two border rows, then the options, input and hint rows.
        room = int(self.size.height * 0.85) - 2 - self._wrapped_height(tail_lines, width)
        shown = inline_markdown(q, style="bold")
        body = list(shown.wrap(self.console, width)) if q else []
        room = max(room, 3)
        if len(body) <= room:
            return shown
        keep = room - 1
        head = (keep + 1) // 2
        tail = keep - head
        hidden = len(body) - keep
        marker = Text(f"... {hidden} more lines (ctrl+o to view all)", style="dim")
        parts = [*body[:head], marker, *(body[len(body) - tail :] if tail else [])]
        return Group(*parts)

    def _approval_body(self, approval: dict[str, Any], tail_lines: list[Any]) -> list[Any]:
        """
        An approval laid out to be read at a glance: what the agent says it's for, where it runs, the command as highlighted
        shell code (cut to its first and last lines when it can't fit), what's destructive about it, and what needs approving.
        """
        from rich.syntax import Syntax

        width = max(10, self.size.width - 4)
        parts: list[Any] = [Text(f"{AGENT_SAYS} {approval['purpose']}")] if approval.get("purpose") else []
        if approval.get("where"):
            parts.append(Text.assemble(("in ", "dim"), (str(approval["where"]), "bold")))
        notes: list[Any] = []
        if approval.get("danger"):
            notes.append(Text(f"Destructive: {approval['danger']}", style="bold red"))
        needs = [str(n) for n in approval.get("needs") or []]
        if needs:
            line = Text("Needs your approval: ", style="dim")
            for i, name in enumerate(needs):
                line.append(", " if i else "")
                line.append(name, style=CODE_STYLE)
            notes.append(line)
        if approval.get("hint"):
            notes.append(inline_markdown(str(approval["hint"]), style="dim"))
        room = int(self.size.height * 0.85) - 2 - self._wrapped_height(parts + tail_lines, width) - len(notes) - 2
        room = max(room, 3)
        lines = str(approval.get("command") or "").splitlines() or [""]
        if len(lines) > room:
            head = (room - 1 + 1) // 2
            tail = room - 1 - head
            hidden = len(lines) - head - tail
            lines = [*lines[:head], f"# ... {hidden} more lines (ctrl+o to view all)", *(lines[-tail:] if tail else [])]
        parts.append(Text(""))
        parts.append(Syntax("\n".join(lines), "bash", theme="ansi_dark", background_color="default",
                            word_wrap=True, padding=(0, 2)))
        parts.append(Text(""))
        return parts + notes

    def _render_question_panel(self, asked: dict[str, Any]) -> Any:
        q = asked["question"]
        choices = asked.get("choices") or []
        tail_lines: list[Any] = [Text.assemble(f"  {i}. ", inline_markdown(ch)) for i, ch in enumerate(choices, 1)]
        if choices and len(choices) <= 9:
            num_hint = "1" if len(choices) == 1 else f"1-{len(choices)}"
            hint = f"press {num_hint} to choose, or type answer · enter submits"
        elif choices:
            hint = "type number or answer · enter submits"
        else:
            hint = "type answer · enter submits"
        if asked.get("unseen"):
            hint = f"press any key first, then answer: {hint}"
        if "kept" in asked:
            hint += f" · esc leaves {'them' if asked.get('batch') else 'it'} for later"
        if asked.get("batch"):
            hint += " · ctrl+o shows each in full"
        tail_lines.append(Text(""))
        tail_lines.append(Text.assemble(("> ", "bold"), self._question_buf, ("█", "dim")))
        tail_lines += [Text(hint, style="dim"), *workers_behind(self.chat, asked)]
        who = asked.get("from") or {}
        approval = who.get("approval")
        if approval:
            lines: list[Any] = self._approval_body(approval, tail_lines) + tail_lines
        else:
            lines = [self._fit_question(q, tail_lines)] + tail_lines
        with self._question_lock:
            waiting = len(self._question_queue) + len(self.chat.tasks.current.gathering)
        if approval:
            title = approval.get("title") or f"Run a {'destructive ' if who.get('destructive') else ''}command"
        elif asked.get("batch"):
            title = "Approvals"
        else:
            title = "Destructive command" if who.get("destructive") else "Question"
        if who.get("agent"):
            sep = " · " if approval else " from "
            title += f"{sep}{who['agent']}" + (f" ({who['role']})" if who.get("caller") else "")
        if waiting:
            title += f" (1 of {waiting + 1})"
        return Panel(Group(*lines), border_style=ACCENT, title=title, padding=(0, 1))

    def _render_idle_bottom(self) -> Any:
        box = self._snapshot_input()
        meta = box[3]
        self._idle_activity.input_box = self._snapshot_input
        # Render the exact same input chrome as Activity, with the idle hint line
        chrome = self._idle_activity._render_input_chrome(box)
        # Replace the busy hint line ("enter queues message...") with the idle hint
        has_tasks = bool(meta.get("tasks"))
        idle_hint = getattr(self, "_idle_hint", None) or (
            "enter sends · shift+enter newline · alt+←/→ switch task · ↓ tasks · /help commands · ctrl+d quits"
            if has_tasks
            else "enter sends · shift+enter newline · /help commands · ctrl+d quits"
        )
        for i, part in enumerate(chrome):
            if isinstance(part, Text) and "queues message" in part.plain:
                chrome[i] = hint_line(idle_hint, meta.get("mode"))
                notice = getattr(self, "_update_notice", None)
                if notice:
                    chrome.insert(i, Text(notice, style="yellow"))
                break
        behind = background_bar(self._background_counts(), self._background_chosen())
        # An open /btw box is sized to fill the dock, and a line more would cut off its bottom
        if behind is not None and not meta.get("btw"):
            chrome.insert(0, behind)
        return Group(*chrome)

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
            self._btw_layout = self._idle_activity.btw_layout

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
        # Forward wheel events that bubble past #bottom-dock / #live-area to #transcript.
        try:
            log = self.query_one("#transcript", RichLog)
            if event.widget is log:
                return
            if self._over_btw(event) and self._scroll_btw(-self.scroll_sensitivity_y):
                event.stop()
                return
            log.scroll_relative(y=-self.scroll_sensitivity_y, animate=False)
            event.stop()
        except Exception:
            pass

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        # Forward wheel events that bubble past #bottom-dock / #live-area to #transcript.
        try:
            log = self.query_one("#transcript", RichLog)
            if event.widget is log:
                return
            if self._over_btw(event) and self._scroll_btw(self.scroll_sensitivity_y):
                event.stop()
                return
            log.scroll_relative(y=self.scroll_sensitivity_y, animate=False)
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

        # Translate key to sequence for InputMixin._feed_key
        seq = _KEY_TO_SEQ.get(event.key)
        if seq is None and event.character and event.is_printable:
            seq = event.character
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

    @staticmethod
    def _format_queued_transcript(text: str) -> Text:
        from modulus.core.resources.inbox import is_automatic

        lines = text.splitlines() or [text]
        if is_automatic(text):
            return Text("auto> " + "\n      ".join(lines), style="dim cyan")
        line = Text("> " + "\n  ".join(lines), style="bold")
        if isinstance(text, AttachedText):
            line.append("  [attached]", style="dim")
        return line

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
                return
            except Exception:
                return
        self.on_modulus_terminal_app__inbox_deliver(msg)

    def on_modulus_terminal_app__inbox_deliver(self, message: _InboxDeliver) -> None:
        """Dispatch a queued automatic wake-up if ``task`` is idle and has no open question."""
        from modulus.core.resources.runtime.terminal.task import _TaskConsole

        task = message.task
        next_text: str | None = None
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
            if next_text.strip():
                _TaskConsole(self.chat, task).print(self._format_queued_transcript(next_text))
            expanded = self.chat._pastes.expand(next_text).strip()
            self._dispatch_text(expanded, task=task)

    def _cancel_all_inboxes(self) -> None:
        chat = getattr(self, "chat", None)
        if chat is None:
            return
        chat._save_session_tasks()
        for t in list(chat.tasks.tasks.values()):
            if getattr(t, "inbox", None) is not None:
                t.inbox.cancel_all(close=True)

    async def action_quit(self) -> None:
        """Mark Ctrl+Q as an intentional user quit so session-resume cleanup runs."""
        self._begin_quit()

    def _handle_question_key(self, event: events.Key) -> None:
        # The answer goes to this one, also when it's withdrawn meanwhile and another takes its place
        asked = self._sync_question()
        if asked is None or self._too_early(asked):
            return
        self._answering = True
        try:
            self._answer_with_key(event, asked)
        finally:
            self._answering = False

    def _answer_with_key(self, event: events.Key, asked: dict[str, Any]) -> None:
        choices = asked.get("choices") or []
        if (
            choices
            and len(choices) <= 9
            and not self._question_buf
            and event.character
            and event.character.isdigit()
        ):
            idx = int(event.character) - 1
            if 0 <= idx < len(choices):
                self._resolve_pending_question(choices[idx], asked)
                return
        if event.key == "enter":
            ans = self._question_buf.strip()
            if choices and ans.isdigit():
                idx = int(ans) - 1
                if 0 <= idx < len(choices):
                    ans = choices[idx]
            self._resolve_pending_question(ans, asked)
            return
        elif event.key == "backspace":
            self._question_buf = self._question_buf[:-1]
            self._refresh_bottom()
        elif event.key == "escape":
            self._resolve_pending_question("", asked)
            return
        elif event.key == "ctrl+o":
            try:
                log = self.query_one("#transcript", RichLog)
                shown = [one["question"] for one in asked.get("batch") or [asked]]
                log.write(Text("\n\n".join(shown)), width=self._transcript_width(), shrink=True)
            except Exception:
                pass
        elif event.character and event.is_printable:
            self._question_buf += event.character
            self._refresh_bottom()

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
                matches = _match_slash_commands(chat._draft)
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
            queued_text: str | None = None
            target = chat.tasks.current
            with chat._input_lock:
                if target.status != "stopped":
                    queued_text = next_queued(chat, target)
            if queued_text is not None:
                if queued_text.strip():
                    self.write_transcript(self._format_queued_transcript(queued_text))
                expanded_q = chat._pastes.expand(queued_text).strip()
                self._refresh_bottom()
                self._dispatch_text(expanded_q, task=target)
                return
            self._refresh_bottom()
            return
        expanded = chat._pastes.expand(text).strip()
        chat._record_history(expanded)
        lines = text.splitlines() or [text]
        target = chat.tasks.current
        self.write_transcript(Text("> " + "\n  ".join(lines), style="bold"))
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

        def _invoke_handle(msg: str) -> bool:
            try:
                return self.chat.handle(msg, task=target)
            except TypeError:
                return self.chat.handle(msg)

        def _run() -> None:
            from modulus.core.resources.runtime.terminal.task import _TaskConsole

            try:
                keep_going = _invoke_handle(text)
                if not keep_going:
                    self._user_quit = True
                    self.call_from_thread(self.exit, True)
                    return
                # Drain any messages queued on this task while its turn was running
                while True:
                    with self.chat._input_lock:
                        if target.status == "stopped" or target.held_by_question():
                            break
                        next_text = next_queued(self.chat, target)
                    if next_text is None:
                        break
                    if next_text.strip():
                        _TaskConsole(self.chat, target).print(self._format_queued_transcript(next_text))
                    expanded = self.chat._pastes.expand(next_text).strip()
                    if not _invoke_handle(expanded):
                        self._user_quit = True
                        self.call_from_thread(self.exit, True)
                        return
            finally:
                following: str | None = None
                notice: list[str] | None = None
                with self.chat._input_lock:
                    self._busy_tasks.discard(target.id)
                    if target.status == "running":
                        target.status = "idle"
                    if not self._user_quit and target.status != "stopped" and not target.held_by_question():
                        following = next_queued(self.chat, target)
                    if following is None:
                        notice = self.chat._idle_notice(target)
                try:
                    self.post_message(self._RefreshBottom())
                except Exception:
                    pass
                if notice is not None:
                    self.chat._push_idle(target, notice)
                if following is None:
                    # Its workers' state is read from the entry, and the outcome is told already
                    self.chat._notify_session_bus_tasks()
                if following is not None:
                    if following.strip():
                        _TaskConsole(self.chat, target).print(self._format_queued_transcript(following))
                    expanded = self.chat._pastes.expand(following).strip()
                    self._dispatch_text(expanded, task=target)

        thread = threading.Thread(target=_run, daemon=True)
        with self.chat._input_lock:
            target.thread = thread
        thread.start()
