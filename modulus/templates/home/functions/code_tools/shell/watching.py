# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What wakes the task about a command in the background: that it exited, and lines of its output that match a pattern.

Each is registered in the task's inbox before the command starts, so a full inbox means no command. Its `meta` is saved
with the inbox, and gets the command's id and log when it has started.
"""

import re
import select
import threading
import time
from typing import Any

from modulus.core.text import clip_middle


def _can_get_more(output: Any) -> bool:
    """Whether a process still has this pipe open for writing."""
    try:
        poll = select.poll()
        poll.register(output, select.POLLIN)
        return not any(event & (select.POLLHUP | select.POLLERR | select.POLLNVAL) for _, event in poll.poll(0))
    except ValueError:
        return False  # Its reader closed it


class ExitWatch:
    """Wakes the task once the command has exited, with its last lines."""

    def __init__(self, command: str, inbox: Any) -> None:
        self.meta: dict[str, Any] = {"pid": "", "command": command}
        self._inbox = inbox
        self._stopped = threading.Event()
        self._watch, self._generation = inbox.register(self._stopped.set, kind="notify", label=command, meta=self.meta)

    def forget(self) -> None:
        """Take it out of the inbox: the command didn't start."""
        self._watch()

    def cancel(self) -> None:
        self._stopped.set()
        self._watch.end("its command was stopped")

    def follow(self, entry: dict) -> None:
        """Wait for the command of this entry of `background_processes` to exit."""
        threading.Thread(target=self._wait, args=(entry,), daemon=True).start()

    def _wait(self, entry: dict) -> None:
        process = entry["process"]
        try:
            while process.poll() is None:
                if self._stopped.wait(0.1):
                    return
            self._wait_for_output(entry)
            if self._stopped.is_set():
                return
            code = process.returncode
            tail = "".join(entry["output"][-30:]).rstrip()
            tail_text = clip_middle(tail, 4000) if tail else "(no output)"
            msg = (f"[automatic] background {self.meta['pid']} ({entry['command']}) exited {code}; last 30 lines:\n"
                   f"{tail_text}\n[its whole output is in {entry['log']}]")
            self._watch.event(f"exited with code {code}")
            self._inbox.deliver(msg, generation=self._generation)
            self._watch.end(f"its command exited with code {code}")
        except Exception as exc:
            self._watch.fail(exc)

    def _wait_for_output(self, entry: dict) -> None:
        """
        Wait until all the command printed has been read, however long a busy machine takes. Only when something it
        left running has the output open, which may be for good, is a second enough.
        """
        reader, enough = entry["reader"], time.monotonic() + 1.0
        while reader.is_alive() and not self._stopped.is_set():
            reader.join(timeout=0.05)
            if time.monotonic() > enough and _can_get_more(entry["process"].stdout):
                return


class PatternWatch:
    """Wakes the task about lines that match `pattern`, those within `cooldown` seconds of the last ones together."""

    def __init__(self, command: str, pattern: re.Pattern[str], cooldown: float, inbox: Any) -> None:
        self.meta: dict[str, Any] = {"pid": "", "command": command, "pattern": pattern.pattern, "cooldown": float(cooldown)}
        self._command = command
        self._pattern = pattern
        self._cooldown = cooldown
        self._inbox = inbox
        self._lock = threading.Lock()
        self._pending: list[dict[str, Any]] = []
        self._last_delivered: float | None = None
        self._timer: threading.Timer | None = None
        self._cancelled = False
        self.match_count = 0
        self._watch, self._generation = inbox.register(self.cancel, kind="notify_on", label=self.label, meta=self.meta)

    def label(self) -> str:
        with self._lock:
            n = self.match_count
        noun = "match" if n == 1 else "matches"
        return f"{self._command} (/{self._pattern.pattern}/, {n} {noun})"

    def forget(self) -> None:
        """Take it out of the inbox: the command didn't start."""
        self._watch()

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            self._pending.clear()
            timer = self._timer
            self._timer = None
        if timer is not None:
            timer.cancel()
        self._watch.end("its command was stopped")

    def fail(self, error: Exception) -> None:
        with self._lock:
            self._cancelled = True
        self._watch.fail(error)

    def on_line(self, line: str, output: list[str]) -> None:
        text = line.rstrip("\r\n")
        to_deliver: list[dict[str, Any]] | None = None
        with self._lock:
            if self._cancelled:
                return
            for rec in self._pending:
                if len(rec["after"]) < 2:
                    rec["after"].append(text)
            if not self._pattern.search(text):
                return
            self.match_count += 1
            before = [line_item.rstrip("\r\n") for line_item in output[-3:-1]]
            rec = {"line": text, "before": before, "after": []}
            now = time.monotonic()
            if self._last_delivered is None or (now - self._last_delivered) >= self._cooldown:
                self._last_delivered = now
                to_deliver = self._pending + [rec]
                self._pending = []
                if self._timer is not None:
                    self._timer.cancel()
                    self._timer = None
            else:
                self._pending.append(rec)
                if self._timer is None:
                    delay = max(0.0, self._cooldown - (now - self._last_delivered))
                    timer = threading.Timer(delay, self._flush_timer)
                    timer.daemon = True
                    self._timer = timer
                    timer.start()
        if to_deliver is not None:
            self._deliver(to_deliver)

    def _flush_timer(self) -> None:
        try:
            self._flush()
        except Exception as exc:
            self.fail(exc)

    def _flush(self) -> None:
        with self._lock:
            self._timer = None
            if self._cancelled or not self._pending:
                return
            self._last_delivered = time.monotonic()
            to_deliver = list(self._pending)
            self._pending.clear()
        self._deliver(to_deliver)

    def on_eof(self, reason: str) -> None:
        to_deliver: list[dict[str, Any]] | None = None
        with self._lock:
            timer = self._timer
            self._timer = None
            if not self._cancelled and self._pending:
                to_deliver = list(self._pending)
                self._pending.clear()
            self._cancelled = True
        if timer is not None:
            timer.cancel()
        if to_deliver is not None:
            self._deliver(to_deliver)
        self._watch.end(reason)

    def _deliver(self, batch: list[dict[str, Any]]) -> None:
        blocks: list[str] = []
        for rec in batch:
            lines: list[str] = []
            for ctx in rec["before"]:
                lines.append(f"  {ctx}")
            lines.append(f"> {rec['line']}")
            for ctx in rec["after"]:
                lines.append(f"  {ctx}")
            blocks.append("\n".join(lines))
        body = clip_middle("\n---\n".join(blocks), 4000)
        noun = "match" if len(batch) == 1 else "matches"
        msg = (
            f"[automatic] background {self.meta['pid']} ({self._command}) matched "
            f"/{self._pattern.pattern}/ ({len(batch)} {noun}):\n{body}"
        )
        self._watch.event(f"matched: {batch[-1]['line']}")
        self._inbox.deliver(msg, generation=self._generation)
