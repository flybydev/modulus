# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What a selected shell or monitor shows in place of the transcript, and stopping it from there. The chat and the
attached viewer share it: it draws the rows of the session snapshot (``Background.data``), and gets a shell's output
and the stopping from functions, which in the viewer go through the session's socket.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Any, NamedTuple

from rich.text import Text

from modulus.core.resources.background import monitor_name
from modulus.core.resources.runtime.terminal.formatting import ACCENT, duration
from modulus.core.session_bus import MAX_OUTPUT_LINES

STOP_KEY = "ctrl+x"
# How much of one line of output is shown: a minified file can be a single line of megabytes
LINE_CHARS = 2000
# How often the viewer asks the session for the output of the shell it shows
POLL_SECONDS = 0.5


class Entry(NamedTuple):
    """A shell or a monitor that ↓ can choose."""

    # "shell" or "monitor"
    kind: str
    id: str

    @property
    def label(self) -> str:
        return f"{self.kind} {self.id}"


def _clock(at: float) -> str:
    """The time of day, with the date when it's another day's."""
    then = time.localtime(at)
    return time.strftime("%H:%M:%S" if time.localtime(time.time())[:3] == then[:3] else "%Y-%m-%d %H:%M:%S", then)


def _live(row: dict[str, Any]) -> bool:
    return row.get("status") in ("running", "live")


def _watched(row: dict[str, Any]) -> str:
    """What a monitor watches, in words."""
    watches = row.get("watches") or {}
    kind = row.get("kind")
    if kind == "wakeup":
        parts = [str(watches.get("note") or "")]
        if watches.get("every"):
            parts.append(f"every {duration(watches['every'])}")
        if watches.get("due_at") and _live(row):
            parts.append(f"next at {_clock(watches['due_at'])}")
        return " · ".join(parts)
    if kind == "session":
        return f"session {watches.get('session')}: finished requests, questions, and its end"
    what = f"output matching /{watches['pattern']}/" if watches.get("pattern") else "the exit"
    return f"{what} of {watches.get('process')}: {watches.get('command')}"


@dataclass(frozen=True)
class BackgroundView:
    """A shell or a monitor as it is now, for the transcript's place (a views.View)."""

    entry: Entry
    row: dict[str, Any]
    # A shell's last lines; None when they haven't been read yet
    output: str | None = None
    # How stopping it went, and the keys that apply
    result: str = ""
    keys: str = ""

    @property
    def key(self) -> Hashable:
        """What the lines are made of, so they're drawn again when that changes (the times that tick are in the heading)."""
        return (self.entry, self.output, repr(sorted(self.row.items())))

    def shows(self, item: Any) -> bool:
        return False

    def lines(self, transcript: list[Any]) -> list[Any]:
        return self._shell() if self.entry.kind == "shell" else self._monitor()

    def _shell(self) -> list[Text]:
        lines = [Text.assemble(("$ ", "dim"), (str(self.row.get("command") or ""), "bold"))]
        printed = (self.output or "").rstrip().splitlines()
        if not printed:
            said = "reading its output" if self.output is None else "no output yet" if _live(self.row) else "no output"
            return [*lines, Text(f"({said})", style="dim")]
        return lines + [Text.from_ansi(line[:LINE_CHARS].expandtabs(4)) for line in printed]

    def _monitor(self) -> list[Text]:
        event, ended = self.row.get("last_event"), self.row.get("ended")
        details = [("watches", _watched(self.row)),
                   ("last event", f"{_clock(event['at'])} {event['what']}" if event else
                    "none yet" if _live(self.row) else "none")]
        if ended:
            details.append(("ended", f"{_clock(ended['at'])} {ended['reason']}"))
        return [Text.assemble((f"{label}: ", "dim"), text) for label, text in details]

    def heading(self, cut: set[int]) -> Text:
        """What it is, how it's doing and since when, how stopping it went, and the keys."""
        row = self.row
        since, now = float(row.get("since") or time.time()), time.time()
        if self.entry.kind == "shell":
            name, ended_at = self.entry.label, row.get("ended_at")
            status = "running" if _live(row) else f"exited with code {row.get('code')}"
        else:
            name, ended_at = monitor_name(str(row.get("kind")), row.get("watches") or {}), (row.get("ended") or {}).get("at")
            status = "watching" if _live(row) else "ended"
        took = f" ({duration(now - since)})" if _live(row) else f", ended {_clock(ended_at)}" if ended_at else ""
        line = Text.assemble("  ", (name, f"bold {ACCENT}"), f" · {status}", (f" · since {_clock(since)}{took}", "dim"))
        if self.result:
            line.append(f" · {self.result}", style="bold")
        line.append(f" · {self.keys}", style="dim")
        return line


class BackgroundPane:
    """The shells and monitors that can be chosen after the agents: what each shows, and stopping the chosen one."""

    def __init__(self, data: Callable[[], dict[str, Any]], output: Callable[[str, int], str | None],
                 stop: Callable[[Entry], str | None] | None) -> None:
        """
        `data` gives the task's shells and monitors (Background.data), and `output` a shell's last lines. `stop` stops
        an entry and says how it went, or None when that comes later through `stopped`; it may block. No `stop`: the
        entries can only be looked at.
        """
        self._data = data
        self._output = output
        self._stop = stop
        self._lock = threading.Lock()
        self._stopping: set[Entry] = set()
        # How stopping an entry went, shown in its view
        self._results: dict[Entry, str] = {}
        # The order when ↓ came to the first entry: one that ends while it's shown keeps its place, or ↓ would skip others
        self._order: list[Entry] = []

    def _rows(self) -> dict[Entry, dict[str, Any]]:
        """Shells then monitors; of each, the live ones first, so ↓ reaches them before what's over."""
        data, order = self._data(), self._order
        rows: dict[Entry, dict[str, Any]] = {}
        for kind in ("shell", "monitor"):
            of_kind = [(Entry(kind, str(row["id"])), row) for row in data.get(f"{kind}s") or []]
            rows.update(sorted(of_kind, key=lambda item: (order.index(item[0]) if item[0] in order else len(order),
                                                          not _live(item[1]))))
        return rows

    def entries(self) -> list[Entry]:
        """What ↓ goes through after the agents, those that ended included (until /new clears them)."""
        return list(self._rows())

    def after(self, entry: Entry | None) -> Entry | None:
        """The entry ↓ goes to from this one, or from the last agent (None). None: back to the whole request."""
        if entry is None:
            self._order = []
            self._order = self.entries()
            return next(iter(self._order), None)
        entries = self.entries()
        at = entries.index(entry) + 1 if entry in entries else len(entries)
        return entries[at] if at < len(entries) else None

    def view(self, entry: Entry) -> BackgroundView | None:
        """The entry as it is now; None once it's no longer listed."""
        rows = self._rows()
        row = rows.get(entry)
        if row is None:
            return None
        with self._lock:
            stopping, result = entry in self._stopping, self._results.get(entry, "")
        keys = "↓ back to the whole request" if entry == list(rows)[-1] else "↓ next"
        if stopping:
            result = "stopping"
        elif self._stop is not None and _live(row):
            keys = f"{STOP_KEY} stops it · {keys}"
        output = self._output(entry.id, MAX_OUTPUT_LINES) if entry.kind == "shell" else None
        return BackgroundView(entry, row, output, result, keys)

    def stop(self, entry: Entry) -> bool:
        """
        Stop this entry, in a thread: a command that ignores the first signal takes seconds. False when there's
        nothing to do: it's over, it's being stopped, or this pane only looks.
        """
        stop, row = self._stop, self._rows().get(entry)
        if stop is None or row is None or not _live(row):
            return False
        with self._lock:
            if entry in self._stopping:
                return False
            self._stopping.add(entry)
            self._results.pop(entry, None)

        def run() -> None:
            try:
                result = stop(entry)
            except Exception as exc:
                result = f"could not stop {entry.id}: {exc}"
            if result is not None:
                self.stopped(entry, result)

        threading.Thread(target=run, name=f"stop-{entry.id}", daemon=True).start()
        return True

    def stopped(self, entry: Entry, result: str) -> None:
        """How stopping it went."""
        with self._lock:
            self._stopping.discard(entry)
            self._results[entry] = result

    def give_up(self, reason: str) -> None:
        """No word will come on what's being stopped: the session refused, or is gone."""
        with self._lock:
            for entry in self._stopping:
                self._results[entry] = f"could not stop {entry.id}: {reason}"
            self._stopping.clear()


class PolledOutput:
    """
    A shell's output for the viewer, which has to ask the session for it. Drawing never waits: a call gives what
    the last answer said (None before the first), and asks again in a thread when that's old.
    """

    def __init__(self, fetch: Callable[[str, int], str], every: float = POLL_SECONDS) -> None:
        self._fetch = fetch
        self._every = every
        self._lock = threading.Lock()
        self._known: dict[str, str] = {}
        self._asked: dict[str, float] = {}
        self._asking: set[str] = set()

    def __call__(self, shell: str, lines: int) -> str | None:
        now = time.monotonic()
        with self._lock:
            due = shell not in self._asking and now - self._asked.get(shell, float("-inf")) >= self._every
            if due:
                self._asking.add(shell)
                self._asked[shell] = now
            known = self._known.get(shell)
        if due:
            threading.Thread(target=self._ask, args=(shell, lines), name=f"output-{shell}", daemon=True).start()
        return known

    def _ask(self, shell: str, lines: int) -> None:
        try:
            answer, failed = self._fetch(shell, lines), False
        except Exception as exc:
            answer, failed = f"(its output could not be read: {exc})", True
        with self._lock:
            self._asking.discard(shell)
            # What was read before says more than that the session is gone, which the viewer says itself
            if not failed or shell not in self._known:
                self._known[shell] = answer
