# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Telling the terminal what the chat is doing:

- Window/pane title (OSC 0): sets the terminal title to a short blurb while working or waiting for
  input, restores the base title when idle or done, and clears it on exit.
- Program Status (OSC 7501): working while a request runs, blocked while it waits for an answer
  (an approval or a question), done or error when it's finished, idle when it was stopped. A terminal
  can show it on the tab and notify the user, so a chat in a background tab says when it needs them.
- Program Resume (OSC 7577): the command that starts this chat again, so a terminal that restarts
  (after a reboot, or an app update) can reopen it in the same folder. Only when the terminal hands
  the program a token (OSC7577_TOKEN); the token signs each report and is never shown or passed on.

All are escape sequences other terminals ignore. They're only written to an interactive terminal,
and MODULUS_TERMINAL_STATUS=0 turns them off.

Specs: https://www.superlogical.com/rex/docs/build/program-status and .../program-resume
"""
import base64
import hashlib
import os
import sys
import threading
import time
from typing import IO, Any

APP = "modulus"
MSG_BYTES = 2048
TITLE_BYTES = 192
WINDOW_TITLE_CHARS = 72
# Status reports while a request runs: at most this often, unless the state changes
MIN_INTERVAL = 0.5
# Sequences longer than this are discarded whole by the terminal
MAX_SEQUENCE = 4096
RESUME_TOKEN = "OSC7577_TOKEN"


def _one_line(text: str) -> str:
    """One line of printable text with collapsed whitespace."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def _b64(text: str, limit: int) -> str:
    """One line of UTF-8, without control characters, cut to `limit` bytes, in base64."""
    data = _one_line(text).encode("utf-8")[:limit]
    return base64.b64encode(data.decode("utf-8", "ignore").encode("utf-8")).decode("ascii")


def title_sequence(text: str) -> str:
    """An OSC 0 sequence setting the terminal window/pane title (empty string clears it)."""
    clean = _one_line(text)
    # Not clip() from core/text.py: a title has no space before its dots
    if len(clean) > WINDOW_TITLE_CHARS:
        clean = clean[: WINDOW_TITLE_CHARS - 3].rstrip() + "..."
    return f"\x1b]0;{clean}\x07"


def window_title(state: str, msg: str = "", title: str = "") -> str:
    """Short window/pane title for the current state: the base title when idle/done, or a blurb while active."""
    base = _one_line(title) or APP
    detail = _one_line(msg)
    if state in ("working", "blocked", "error") and detail:
        return f"{base}: {detail}"
    return base


def status_sequence(state: str, msg: str = "", title: str = "", kind: str | None = None,
                    progress: int | None = None) -> str:
    """An OSC 7501 report: state, then kind, progress, app, title and msg, the order the spec gives."""
    pairs = [f"state={state}"]
    if kind and state == "blocked":
        pairs.append(f"kind={kind}")
    if progress is not None and state in ("working", "blocked"):
        pairs.append(f"progress={max(0, min(100, int(progress)))}")
    pairs.append(f"app={APP}")
    if title:
        pairs.append(f"title={_b64(title, TITLE_BYTES)}")
    if msg:
        pairs.append(f"msg={_b64(msg, MSG_BYTES)}")
    return f"\x1b]7501;{':'.join(pairs)}\x1b\\"


def resume_sequence(token: str, argv: list[str] | None = None, cwd: str | None = None,
                    pid: int | None = None, now: int | None = None) -> str:
    """An OSC 7577 report: the command (and folder) that starts this program again, or clear without argv."""
    pairs = [f"pid={pid or os.getpid()}", f"time={int(now if now is not None else time.time())}"]
    if argv:
        pairs.append("argv=" + ",".join(base64.b64encode(a.encode("utf-8")).decode("ascii") for a in argv))
        if cwd:
            pairs.append("cwd=" + base64.b64encode(cwd.encode("utf-8")).decode("ascii"))
    else:
        pairs.append("clear=1")
    body = ":".join(pairs)
    mac = hashlib.sha256(f"{body}:{token}".encode()).hexdigest()
    return f"\x1b]7577;{body}:mac={mac}\x1b\\"


def enabled(stream: IO[str]) -> bool:
    if os.environ.get("MODULUS_TERMINAL_STATUS", "").strip().lower() in ("0", "false", "no", "off"):
        return False
    try:
        return stream.isatty()
    except (AttributeError, ValueError):
        return False


def format_multi_task_status(
    tasks: list[dict[str, Any]],
    focused_id: int | None = None,
    message: str = "",
) -> tuple[str, str, str | None]:
    """Build (state, text, kind) for OSC 7501 / OSC 0 from a TaskManager snapshot.

    Reflects the focused task, appends a count of other working/waiting tasks
    (e.g. "Working · 2 more tasks, 1 needs approval"), and keeps 'blocked'
    authoritative whenever any task is waiting for approval.
    """
    if not tasks:
        return ("idle", "Ready", None)

    focused = None
    if focused_id is not None:
        focused = next((t for t in tasks if t.get("id") == focused_id), None)
    if focused is None:
        focused = next((t for t in tasks if t.get("focused")), tasks[0])

    fid = focused.get("id")
    other_waiting = sum(1 for t in tasks if t.get("id") != fid and t.get("status") == "waiting")
    other_running = sum(1 for t in tasks if t.get("id") != fid and t.get("status") == "running")
    other_active = other_running + other_waiting

    suffix = ""
    if other_active > 0:
        more = f"{other_active} more task" if other_active == 1 else f"{other_active} more tasks"
        if other_waiting > 0:
            suffix = f"{more}, {other_waiting} needs approval"
        else:
            suffix = more

    fstatus = focused.get("status")
    if fstatus == "waiting":
        base = message or "a task needs you"
        text = f"{base} · {suffix}" if suffix else base
        return ("blocked", text, "permission")

    if other_waiting > 0:
        if fstatus == "running":
            base = message or focused.get("doing") or "Working"
            return ("blocked", f"{base} · {suffix}", "permission")
        base = "a task needs you"
        text = f"{base} · {suffix}" if other_active > 1 else base
        return ("blocked", text, "permission")

    if fstatus == "running":
        base = message or focused.get("doing") or "Working"
        text = f"{base} · {suffix}" if suffix else base
        return ("working", text, None)

    if other_running > 0:
        return ("working", f"Ready · {suffix}", None)

    return ("idle", "Ready", None)


class TerminalReports:
    """
    The chat's reports to the terminal. Status calls are safe from any thread (the request runs in
    another one); repeats are dropped and frequent changes of message are spaced out.
    """

    def __init__(self, stream: IO[str] | None = None, title: str = ""):
        self.stream = stream or sys.stdout
        self.on = enabled(self.stream)
        self.title = title
        self.lock = threading.Lock()
        self._last = None
        self._last_at = 0.0
        self._pending = None
        self._timer: threading.Timer | None = None
        # Taken out of the environment so programs the chat starts (code's commands) never see it
        self._token = os.environ.pop(RESUME_TOKEN, None)

    def _write(self, sequence: str) -> None:
        if len(sequence.encode("utf-8")) > MAX_SEQUENCE:
            return
        try:
            self.stream.write(sequence)
            self.stream.flush()
        except (OSError, ValueError):
            self.on = False

    def status(self, state: str, msg: str = "", kind: str | None = None, force: bool = False) -> None:
        if not self.on:
            return
        with self.lock:
            report = (state, msg, kind)
            now = time.monotonic()
            self._pending = None
            if report == self._last:
                return
            # Same state, new message: not more than every MIN_INTERVAL (a state change always goes). A
            # report held back goes out when the interval is over, unless a newer one replaced it
            wait = MIN_INTERVAL - (now - self._last_at)
            if not force and self._last and self._last[0] == state and wait > 0:
                self._pending = report
                if self._timer is None or not self._timer.is_alive():
                    timer = threading.Timer(wait, self._flush)
                    timer.daemon = True
                    self._timer = timer
                    timer.start()
                return
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._send(report, now)

    def multi_task_status(
        self,
        tasks: list[dict[str, Any]],
        focused_id: int | None = None,
        message: str = "",
        *,
        force: bool = False,
    ) -> None:
        """Report multi-task status through the single MIN_INTERVAL throttle."""
        state, text, kind = format_multi_task_status(tasks, focused_id=focused_id, message=message)
        self.status(state, text, kind=kind, force=force)

    def _send(self, report, now: float) -> None:
        self._last, self._last_at = report, now
        state, msg, kind = report
        self._write(status_sequence(state, msg, self.title, kind))
        self._write(title_sequence(window_title(state, msg, self.title)))

    def _flush(self) -> None:
        with self.lock:
            self._timer = None
            if self._pending is not None and self._pending != self._last:
                self._send(self._pending, time.monotonic())
            self._pending = None

    def clear_status(self) -> None:
        if self.on:
            with self.lock:
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None
                self._last, self._pending = None, None
                self._write("\x1b]7501;state=clear\x1b\\")
                self._write(title_sequence(""))

    @property
    def can_resume(self) -> bool:
        return self.on and bool(self._token)

    def resume(self, argv: list[str], cwd: str | None) -> None:
        """Tell the terminal how to start this chat again."""
        if self.can_resume and self._token is not None:
            self._write(resume_sequence(self._token, argv, cwd))

    def clear_resume(self) -> None:
        """The user left on purpose: nothing to start again."""
        if self.can_resume and self._token is not None:
            self._write(resume_sequence(self._token))


def restart_command(project: str, deployment: str) -> list[str]:
    """The command that starts this deployment's chat again: the modulus that's running, on this project."""
    program = sys.argv[0] if sys.argv else ""
    if os.path.basename(program) == "modulus" and os.path.isfile(program):
        start = [os.path.abspath(program)]
    else:
        start = [sys.executable, "-m", "modulus.main"]
    return start + ["--project", os.path.abspath(project), "run", deployment, "--no-open"]
