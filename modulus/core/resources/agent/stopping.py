# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What ends a request before its answer: someone stopping it, a stall, or a time limit, which waits while a person is asked."""

import threading
import time
from typing import Any

from modulus.core.resources.human import PausableClock


class Stopped(Exception):
    """Someone stopped the request (the Stop button, or the page that asked went away)."""

    def __init__(self, message: str = "Stopped"):
        super().__init__(message)


class _CombinedEvent:
    """Read-only Event-like view that is set when any constituent event is set."""

    def __init__(self, *events: threading.Event | None):
        self._events = [e for e in events if e is not None]

    def is_set(self) -> bool:
        return any(e.is_set() for e in self._events)

    def wait(self, timeout: float | None = None) -> bool:
        """Like Event.wait: True once any constituent is set, else False after `timeout` (a retry's pause uses it)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            left = None if deadline is None else deadline - time.monotonic()
            if left is not None and left <= 0:
                return False
            time.sleep(0.05 if left is None else min(0.05, left))
        return True


class _TimerPause:
    """Tracks whether a tool is waiting on human input so tool_timeout pauses too."""

    def __init__(self):
        self._lock = threading.Lock()
        self._count = 0

    def pause(self) -> None:
        with self._lock:
            self._count += 1

    def resume(self) -> None:
        with self._lock:
            if self._count > 0:
                self._count -= 1

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._count > 0


class _DeadlineShift:
    """Moves the agent's request deadline later by the time `ask_user` waited, so answering slowly isn't a timeout."""

    def __init__(self, agent: Any):
        self._agent = agent
        self._clock = PausableClock()
        self._shifted = 0.0

    def pause(self) -> None:
        self._clock.pause()

    def resume(self) -> None:
        self._clock.resume()
        waited = self._clock.waited
        if getattr(self._agent, "_deadline", None) is not None and waited > self._shifted:
            self._agent._deadline += waited - self._shifted
        self._shifted = waited
