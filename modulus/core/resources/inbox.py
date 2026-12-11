# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Delivering automatic wake-up messages back to the interactive task that started a background
watcher or scheduled a timer, and spawning agent-started background tasks, from another thread.

The runtime that owns the task (the interactive terminal chat) binds a ``TaskInbox`` with
``with_inbox(...)`` and a task spawner callback with ``with_spawner(...)``; tools capture them
on the calling thread with ``require_inbox()`` and ``require_spawner()``. Requests without an
interactive terminal chat (``--print``, HTTP API, legacy loop) have neither, and calling them
raises ``NoInbox`` or ``NoTaskSpawner``.
"""

from __future__ import annotations

import contextvars
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

AUTOMATIC_PREFIX = "[automatic]"
AGENT_TASK_PREFIX = "[agent-started"
SESSION_MESSAGE_PREFIX = "[from session "
MAX_PENDING_WAKEUPS = 20
DEFAULT_MAX_AUTO_TURNS_PER_HOUR = 30
DEFAULT_MAX_AUTO_COST_USD = 2.0
DEFAULT_MAX_AGENT_TASKS = 4

TaskSpawner = Callable[[str, str], int]

_inbox: contextvars.ContextVar[TaskInbox | None] = contextvars.ContextVar("modulus_inbox", default=None)
_spawner: contextvars.ContextVar[TaskSpawner | None] = contextvars.ContextVar("modulus_spawner", default=None)

_watcher_seq_lock = threading.Lock()
_watcher_seq = 0


def _next_watcher_id() -> str:
    global _watcher_seq
    with _watcher_seq_lock:
        _watcher_seq += 1
        return f"w{_watcher_seq}"


class NoInbox(Exception):
    """The request didn't come from an interactive terminal task that can receive wake-ups."""

    def __init__(self) -> None:
        super().__init__("no task inbox here: wake-ups are only available in an interactive terminal session")


class NoTaskSpawner(Exception):
    """The request didn't come from an interactive terminal chat that can spawn background tasks."""

    def __init__(self) -> None:
        super().__init__("no task spawner here: starting background tasks is only available in an interactive terminal session")


def is_automatic(text: str) -> bool:
    """True when ``text`` is an automatic wake-up/watcher or inter-session message rather than user input."""
    stripped = text.lstrip()
    return stripped.startswith(AUTOMATIC_PREFIX) or stripped.startswith(SESSION_MESSAGE_PREFIX)


def is_agent_started(text: str) -> bool:
    """True when ``text`` is the initial prompt of an agent-started background task."""
    return text.lstrip().startswith(AGENT_TASK_PREFIX)


@dataclass
class _WatcherEntry:
    id: str
    kind: str
    label: str | Callable[[], str]
    created_at: float
    fire_at: float | None
    cancel: Callable[[], None]


class TaskInbox:
    """Thread-safe delivery channel, watcher registry, and automatic-work limiter for one terminal task."""

    def __init__(
        self,
        deliver_fn: Callable[[str], None],
        max_pending: int = MAX_PENDING_WAKEUPS,
        max_turns_per_hour: int = DEFAULT_MAX_AUTO_TURNS_PER_HOUR,
        max_auto_cost: float = DEFAULT_MAX_AUTO_COST_USD,
    ) -> None:
        self._deliver = deliver_fn
        self._max_pending = max_pending
        self.max_turns_per_hour = max_turns_per_hour
        self.max_auto_cost = max_auto_cost
        self._lock = threading.Lock()
        self._pending: dict[str, _WatcherEntry] = {}
        self._closed = False
        self._generation = 0
        self._auto_turn_times: list[float] = []
        self._auto_cost: float = 0.0
        self._paused_notified: bool = False

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    @property
    def auto_cost(self) -> float:
        with self._lock:
            return self._auto_cost

    def check_auto_limit(self, now: float | None = None) -> str | None:
        """Return a human-readable reason if an automatic-work cap is reached, else None."""
        t = time.monotonic() if now is None else now
        cutoff = t - 3600.0
        with self._lock:
            self._auto_turn_times = [ts for ts in self._auto_turn_times if ts > cutoff]
            if self.max_turns_per_hour > 0 and len(self._auto_turn_times) >= self.max_turns_per_hour:
                return f"{self.max_turns_per_hour} per hour reached"
            if self.max_auto_cost > 0 and self._auto_cost >= self.max_auto_cost:
                return f"${self.max_auto_cost:g} automatic cost cap reached"
            self._paused_notified = False
            return None

    def remaining_auto_cost(self) -> float | None:
        """Remaining automatic dollar budget for this task, or None if unlimited."""
        with self._lock:
            if self.max_auto_cost <= 0:
                return None
            return max(0.0, self.max_auto_cost - self._auto_cost)

    def mark_paused_notified(self) -> bool:
        """Return True the first time a pause is reported (False on subsequent calls until reset)."""
        with self._lock:
            if self._paused_notified:
                return False
            self._paused_notified = True
            return True

    def record_auto_turn(self, cost: float = 0.0, now: float | None = None) -> None:
        """Record one completed automatic wake-up turn and its dollar cost."""
        t = time.monotonic() if now is None else now
        cutoff = t - 3600.0
        with self._lock:
            self._auto_turn_times = [ts for ts in self._auto_turn_times if ts > cutoff]
            self._auto_turn_times.append(t)
            if cost > 0:
                self._auto_cost += cost

    def reset_auto_limits(self) -> None:
        """Reset per-task automatic turn and cost counters (e.g. on /new)."""
        with self._lock:
            self._auto_turn_times.clear()
            self._auto_cost = 0.0
            self._paused_notified = False

    def register(
        self,
        cancel_fn: Callable[[], None],
        *,
        kind: str = "watcher",
        label: str | Callable[[], str] = "",
        fire_at: float | None = None,
    ) -> tuple[Callable[[], None], int]:
        """Register a pending wake-up or watcher. Returns ``(unregister, generation)``.

        Raises ``ValueError`` when the inbox is closed or the per-task cap is reached.
        """
        with self._lock:
            if self._closed:
                raise ValueError("task inbox is closed")
            if len(self._pending) >= self._max_pending:
                raise ValueError(f"too many pending wake-ups for this task (limit {self._max_pending})")
            wid = _next_watcher_id()
            gen = self._generation
            self._pending[wid] = _WatcherEntry(
                id=wid,
                kind=kind,
                label=label,
                created_at=time.monotonic(),
                fire_at=fire_at,
                cancel=cancel_fn,
            )

        def unregister() -> None:
            with self._lock:
                self._pending.pop(wid, None)

        return unregister, gen

    def list_watchers(self, now: float | None = None) -> list[dict[str, Any]]:
        """Return a snapshot of pending watchers and scheduled wake-ups for this task."""
        t = time.monotonic() if now is None else now
        with self._lock:
            entries = list(self._pending.values())
        rows: list[dict[str, Any]] = []
        for e in entries:
            remaining = max(0.0, e.fire_at - t) if e.fire_at is not None else None
            lbl = e.label() if callable(e.label) else e.label
            rows.append({
                "id": e.id,
                "kind": e.kind,
                "label": lbl,
                "remaining": remaining,
            })
        return rows

    def cancel(self, watcher_id: str) -> bool:
        """Cancel one pending watcher or wake-up by its ID (e.g. ``w1``)."""
        with self._lock:
            entry = self._pending.pop(watcher_id, None)
        if entry is None:
            return False
        try:
            entry.cancel()
        except Exception:
            pass
        return True

    def deliver(self, text: str, generation: int | None = None) -> bool:
        """Deliver an automatic message to the task. Returns False if closed or superseded by cancel_all."""
        with self._lock:
            if self._closed:
                return False
            if generation is not None and generation != self._generation:
                return False
            deliver_fn = self._deliver
        deliver_fn(text)
        return True

    def cancel_all(self, *, close: bool = False) -> int:
        """Cancel all pending wake-ups/watchers. With ``close=True``, also reject future deliveries."""
        with self._lock:
            self._generation += 1
            if close:
                self._closed = True
            entries = list(self._pending.values())
            self._pending.clear()
        for e in entries:
            try:
                e.cancel()
            except Exception:
                pass
        return len(entries)


def current_inbox() -> TaskInbox | None:
    """Return the active task's inbox, or None outside an interactive terminal task."""
    return _inbox.get()


def require_inbox() -> TaskInbox:
    """Return the active task's inbox, or raise NoInbox when none is bound."""
    inbox = _inbox.get()
    if inbox is None:
        raise NoInbox()
    return inbox


@contextmanager
def with_inbox(inbox: TaskInbox | None) -> Iterator[None]:
    """Bind ``inbox`` for the duration of a request (None: no wake-up delivery available)."""
    token = _inbox.set(inbox)
    try:
        yield
    finally:
        _inbox.reset(token)


def current_spawner() -> TaskSpawner | None:
    """Return the active chat's task spawner, or None outside an interactive terminal chat."""
    return _spawner.get()


def require_spawner() -> TaskSpawner:
    """Return the active chat's task spawner, or raise NoTaskSpawner when none is bound."""
    spawner = _spawner.get()
    if spawner is None:
        raise NoTaskSpawner()
    return spawner


@contextmanager
def with_spawner(spawner: TaskSpawner | None) -> Iterator[None]:
    """Bind ``spawner`` for the duration of a request (None: task spawning unavailable)."""
    token = _spawner.set(spawner)
    try:
        yield
    finally:
        _spawner.reset(token)
