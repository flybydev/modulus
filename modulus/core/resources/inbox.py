# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Delivering automatic wake-up messages back to the interactive task that started a background
watcher or scheduled a timer, from another thread.

The runtime that owns the task (the interactive terminal chat) binds a ``TaskInbox`` for the
request with ``with_inbox(...)``; tools capture it on the calling thread with ``require_inbox()``.
Requests without an interactive task (``--print``, HTTP API, legacy loop) have no inbox, and
``require_inbox()`` raises ``NoInbox``.
"""

from __future__ import annotations

import contextvars
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

AUTOMATIC_PREFIX = "[automatic]"
MAX_PENDING_WAKEUPS = 20

_inbox: contextvars.ContextVar[TaskInbox | None] = contextvars.ContextVar("modulus_inbox", default=None)


class NoInbox(Exception):
    """The request didn't come from an interactive terminal task that can receive wake-ups."""

    def __init__(self) -> None:
        super().__init__("no task inbox here: wake-ups are only available in an interactive terminal session")


def is_automatic(text: str) -> bool:
    """True when ``text`` is an automatic wake-up/watcher message rather than user input."""
    return text.lstrip().startswith(AUTOMATIC_PREFIX)


class TaskInbox:
    """Thread-safe delivery channel and pending-watcher registry for one terminal task."""

    def __init__(self, deliver_fn: Callable[[str], None], max_pending: int = MAX_PENDING_WAKEUPS) -> None:
        self._deliver = deliver_fn
        self._max_pending = max_pending
        self._lock = threading.Lock()
        self._pending: dict[int, Callable[[], None]] = {}
        self._next_id = 1
        self._closed = False
        self._generation = 0

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def register(self, cancel_fn: Callable[[], None]) -> tuple[Callable[[], None], int]:
        """Register a pending wake-up or watcher. Returns ``(unregister, generation)``.

        Raises ``ValueError`` when the inbox is closed or the per-task cap is reached.
        """
        with self._lock:
            if self._closed:
                raise ValueError("task inbox is closed")
            if len(self._pending) >= self._max_pending:
                raise ValueError(f"too many pending wake-ups for this task (limit {self._max_pending})")
            wid = self._next_id
            self._next_id += 1
            gen = self._generation
            self._pending[wid] = cancel_fn

        def unregister() -> None:
            with self._lock:
                self._pending.pop(wid, None)

        return unregister, gen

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
            cancels = list(self._pending.values())
            self._pending.clear()
        for fn in cancels:
            try:
                fn()
            except Exception:
                pass
        return len(cancels)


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
