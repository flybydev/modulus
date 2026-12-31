# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Out-of-band notifications to get the person's attention from watchers and automatic turns.

Delivery order:
1. Rex CLI notification if available (checked via `rex --help`; Rex does not currently
   expose a `notify` subcommand, so this is a no-op until it does).
2. macOS desktop notification via `osascript` (`display notification` with title
   "modulus" and the session's folder name as subtitle).
3. Terminal OSC status/attention signal via `TerminalReports` (`modulus/terminal/screen/terminal_status.py`).

All delivery goes through `deliver_notification`, which tests fake so `osascript` is
never invoked from tests or CI.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from modulus.core.crash import scrub_secrets

DEFAULT_MAX_PER_HOUR = 10
AUTO_COOLDOWN_SECONDS = 600.0
MAX_TEXT_LENGTH = 240
MAX_SUBTITLE_LENGTH = 80
TITLE = "modulus"


def prepare_notification_text(text: str, max_len: int = MAX_TEXT_LENGTH) -> str:
    """Collapse whitespace, scrub secrets, and clip to `max_len` characters."""
    collapsed = re.sub(r"\s+", " ", (text or "")).strip()
    scrubbed = scrub_secrets(collapsed)
    if len(scrubbed) > max_len:
        return scrubbed[: max_len - 3] + "..."
    return scrubbed


def default_subtitle(cwd: str | Path | None = None) -> str:
    """Return the session's folder name for use as the notification subtitle."""
    raw = str(cwd) if cwd is not None else (os.environ.get("MODULUS_CWD") or os.getcwd())
    name = Path(raw).name or TITLE
    return prepare_notification_text(name, max_len=MAX_SUBTITLE_LENGTH) or TITLE


def _in_test_or_ci() -> bool:
    return bool(os.environ.get("CI") or os.environ.get("PYTEST_CURRENT_TEST"))


def deliver_notification(
    title: str,
    subtitle: str,
    text: str,
    urgency: str = "normal",
    *,
    reports: Any = None,
) -> str:
    """Deliver a notification via available channels. Tests monkeypatch this function."""
    channels: list[str] = []

    # 1. Rex CLI: `rex --help` currently has no `notify` subcommand.

    # 2. macOS notification via osascript (skipped in tests/CI).
    if sys.platform == "darwin" and not _in_test_or_ci():
        osascript = shutil.which("osascript")
        if osascript:
            script = (
                "on run argv\n"
                "  display notification (item 1 of argv) "
                "with title (item 2 of argv) subtitle (item 3 of argv)\n"
                "end run"
            )
            try:
                subprocess.run(
                    [osascript, "-e", script, "--", text, title, subtitle],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                channels.append("osascript")
            except (OSError, subprocess.SubprocessError):
                pass

    # 3. Terminal OSC status/attention signal (always attempted when reports is present).
    if reports is not None:
        state = "blocked" if urgency == "high" else "done"
        kind = "question" if urgency == "high" else None
        try:
            reports.status(state, text, kind=kind, force=True)
            channels.append("osc")
        except Exception:
            pass

    return ", ".join(channels) if channels else "none"


def parse_enabled(raw: str | None) -> bool:
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() not in ("off", "false", "0", "no")


def parse_max_per_hour(raw: str | int | None) -> int:
    if raw is None or not str(raw).strip():
        return DEFAULT_MAX_PER_HOUR
    try:
        value = int(str(raw).strip())
        return max(0, value)
    except ValueError:
        return DEFAULT_MAX_PER_HOUR


class Notifier:
    """Per-chat notification dispatcher with hourly tool cap and per-task auto cooldown."""

    def __init__(
        self,
        *,
        subtitle: str | None = None,
        reports: Any = None,
        enabled: bool = True,
        max_per_hour: int = DEFAULT_MAX_PER_HOUR,
        auto_cooldown: float = AUTO_COOLDOWN_SECONDS,
        publish: Any = None,
    ) -> None:
        # Where a notification also goes as an event (the chat's session bus): a program supervising the session
        # (modulus events, modulus mcp) gets what the person gets, without watching the desktop
        self.publish = publish
        self.subtitle = default_subtitle() if subtitle is None else prepare_notification_text(
            subtitle, max_len=MAX_SUBTITLE_LENGTH
        )
        self.reports = reports
        self.enabled = enabled
        self.max_per_hour = max(0, int(max_per_hour))
        self.auto_cooldown = float(auto_cooldown)
        self._lock = threading.Lock()
        self._tool_timestamps: list[float] = []
        self._auto_last_by_task: dict[int, float] = {}

    def notify_from_tool(
        self,
        text: str,
        urgency: str = "normal",
        *,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Deliver a notification requested by the `notify_person` tool."""
        if not self.enabled:
            return False, "notify_person is disabled (NOTIFY_PERSON = off)"
        level = (urgency or "normal").strip().lower()
        if level not in ("normal", "high"):
            return False, f"invalid urgency {urgency!r}: expected 'normal' or 'high'"
        clean = prepare_notification_text(text)
        if not clean:
            return False, "notification text is empty"

        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            cutoff = ts - 3600.0
            self._tool_timestamps = [t for t in self._tool_timestamps if t > cutoff]
            if len(self._tool_timestamps) >= self.max_per_hour:
                return (
                    False,
                    f"notification cap reached ({self.max_per_hour} per hour); not sent",
                )
            self._tool_timestamps.append(ts)

        deliver_notification(TITLE, self.subtitle, clean, level, reports=self.reports)
        if self.publish is not None:
            try:
                self.publish({"type": "notification", "text": clean, "urgency": level})
            except Exception:
                pass
        return True, f"Notified ({level}): {clean}"

    def notify_auto(
        self,
        task_id: int,
        text: str,
        urgency: str = "high",
        *,
        now: float | None = None,
    ) -> bool:
        """Deliver a chat-initiated notification for an automatic turn (at most once per task per 10m)."""
        if not self.enabled:
            return False
        clean = prepare_notification_text(text)
        if not clean:
            return False

        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            last = self._auto_last_by_task.get(task_id)
            if last is not None and (ts - last) < self.auto_cooldown:
                return False
            self._auto_last_by_task[task_id] = ts

        deliver_notification(TITLE, self.subtitle, clean, urgency, reports=self.reports)
        return True


_notifier: ContextVar[Notifier | None] = ContextVar("modulus_notifier", default=None)


def current_notifier() -> Notifier | None:
    return _notifier.get()


@contextlib.contextmanager
def with_notifier(notifier: Notifier | None) -> Iterator[None]:
    token = _notifier.set(notifier)
    try:
        yield
    finally:
        _notifier.reset(token)
