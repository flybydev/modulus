# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What a task has going in the background, described once for the chat, the attached viewer and the session snapshot:
its shells (commands started in the background) and its monitors (watchers that wake it).

Both are kept by the task's ``TaskInbox``: a tool that starts a command adds a ``Shell`` to it, and a tool that
watches something registers a watcher. ``background_of`` reads them.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

# The watcher kinds that count as monitors, and what they're called in the description. The others (a background
# helper agent, the listener for Claude sessions) aren't something the agent watches
MONITOR_KINDS = {"wakeup": "wakeup", "session": "session", "notify": "process_exit", "notify_on": "process_output"}
# How much of a command the description shows: a heredoc can be thousands of lines
COMMAND_CHARS = 300


def clip_command(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= COMMAND_CHARS else line[: COMMAND_CHARS - 3] + "..."


def monitor_name(kind: str, watches: dict[str, Any]) -> str:
    """What a monitor is, for a line about it: `watch on 04fb6fc5`, `wake-up "check the build"`."""
    if kind == "wakeup":
        note = str(watches.get("note") or "")
        return f'wake-up "{note if len(note) <= 60 else note[:57] + "..."}"'
    if kind == "session":
        return f"watch on {str(watches.get('session') or '')[:8]}"
    pattern = watches.get("pattern")
    return f"watch on {watches.get('process')}" + (f" for /{pattern}/" if pattern else "")


@dataclass
class Shell:
    """A command running in the background, or one that has exited."""

    id: str
    command: str
    # When it started (time.time())
    since: float
    # Its exit code, None while it runs
    poll: Callable[[], int | None]
    # The last n lines of its output
    tail: Callable[[int], str]
    stop: Callable[[], Any]
    log: str | None = None
    ended_at: float | None = None

    @property
    def live(self) -> bool:
        return self.poll() is None

    def row(self) -> dict[str, Any]:
        """As data, for the snapshot: without its output."""
        code = self.poll()
        return {"id": self.id, "command": clip_command(self.command), "status": "running" if code is None else "exited",
                "code": code, "since": self.since, "ended_at": self.ended_at, "log": self.log}


@dataclass
class Monitor:
    """Something that wakes the task: a timer, or a watch on a session or a background command."""

    id: str
    # "wakeup", "session", "process_exit" or "process_output"
    kind: str
    # What it watches: {"note", "every", "due_at"}, {"session"}, {"process", "command"} or those and {"pattern"}
    watches: dict[str, Any]
    since: float
    stop: Callable[[], Any]
    # The last time it fired: {"what", "at"}
    last_event: dict[str, Any] | None = None
    # Why and when it ended: {"reason", "at"}. None while it's live
    ended: dict[str, Any] | None = None

    @property
    def live(self) -> bool:
        return self.ended is None

    @property
    def name(self) -> str:
        return monitor_name(self.kind, self.watches)

    def row(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "watches": dict(self.watches), "status": "live" if self.live else "ended",
                "since": self.since, "last_event": self.last_event, "ended": self.ended}


@dataclass
class Background:
    """The shells and monitors of a task, or of a session: live ones and those that ended."""

    shells: list[Shell] = field(default_factory=list)
    monitors: list[Monitor] = field(default_factory=list)

    @property
    def shell_count(self) -> int:
        """The shells still running."""
        return sum(s.live for s in self.shells)

    @property
    def monitor_count(self) -> int:
        """The monitors still watching."""
        return sum(m.live for m in self.monitors)

    def counts(self) -> dict[str, int]:
        return {"shell_count": self.shell_count, "monitor_count": self.monitor_count}

    def data(self) -> dict[str, Any]:
        """The live counts, and every shell and monitor as data."""
        return {**self.counts(), "shells": [s.row() for s in self.shells], "monitors": [m.row() for m in self.monitors]}


def stop_one(background: Background, kind: str, id: str) -> str:
    """
    Stop the shell or the monitor (`kind`) with this id, and say how it went. Blocks until the command has ended,
    which takes seconds when it ignores the first signal. A stopped command's own monitors end with it.
    """
    if kind == "shell":
        shell = next((s for s in background.shells if s.id == id), None)
        if shell is None:
            return f"{id} is no longer listed"
        if not shell.live:
            return f"{id} had already exited"
        shell.stop()
        return f"{id} is still running: it could not be stopped" if shell.live else f"stopped {id}"
    monitor = next((m for m in background.monitors if m.id == id), None)
    if monitor is None:
        return f"{id} is no longer listed"
    return f"stopped {monitor.name}" if monitor.live and monitor.stop() else f"{monitor.name} had already ended"


def background_of(inbox: Any) -> Background:
    """What the task that owns `inbox` has in the background (nothing without an inbox)."""
    return Background() if inbox is None else Background(inbox.shells(), inbox.monitors())


def together(parts: Iterable[Background]) -> Background:
    """A session's background: that of all its tasks."""
    every = list(parts)
    return Background([s for b in every for s in b.shells], [m for b in every for m in b.monitors])


def wait_for_exit(shell: Shell, then: Callable[[], None], every: float = 0.1) -> None:
    """Run `then` once the shell has exited (blocks: for a thread of its own)."""
    while shell.live:
        time.sleep(every)
    shell.ended_at = time.time()
    then()
