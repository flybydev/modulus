# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What ends a request before its answer: someone stopping it, a stall, or a time limit, which waits while a person is asked.

The Guard of a request checks for all of them, and runs the calls that could hang (a model's, a tool's) so that none of
them can keep it from ending.
"""

import contextvars
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from modulus.core.resources.agent.watchdog import StallError, StallWatchdog
from modulus.core.resources.human import PausableClock, pause_on_ask
from modulus.core.resources.llm.llm import CALLER_THREAD

if TYPE_CHECKING:
    from modulus.core.resources.agent.agent import Agent

# How often a call in its own thread is looked at, in seconds
POLL = 0.05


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


class ToolLimit:
    """How long tool calls may take, not counting the time a person is asked something (register it with `pause_on_ask`)."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self._ran = 0.0
        self._looked = time.monotonic()
        self._lock = threading.Lock()
        self._count = 0

    def pause(self) -> None:
        with self._lock:
            self._count += 1

    def resume(self) -> None:
        with self._lock:
            if self._count > 0:
                self._count -= 1

    def reached(self) -> bool:
        """Whether the time is up. The time since the last look counts, unless a person is being asked now."""
        now = time.monotonic()
        with self._lock:
            if self._count == 0:
                self._ran += now - self._looked
        self._looked = now
        return self._ran >= self.seconds


class ToolTimedOut(Exception):
    """A tool call took longer than its limit. The call itself goes on in its thread, and nobody waits for it."""


class _DeadlineShift:
    """Moves the agent's request deadline later by the time `ask_user` waited, so answering slowly isn't a timeout."""

    def __init__(self, agent: "Agent"):
        self._agent = agent
        self._clock = PausableClock()
        self._shifted = 0.0

    def pause(self) -> None:
        self._clock.pause()

    def resume(self) -> None:
        self._clock.resume()
        waited = self._clock.waited
        if self._agent._deadline is not None and waited > self._shifted:
            self._agent._deadline += waited - self._shifted
        self._shifted = waited


class Guard:
    """Ends one request when it was stopped, stalled or ran out of time. The stall watchdog runs only with a `stall_timeout`."""

    def __init__(self, agent: "Agent", warn: Callable[[str], None]):
        self._agent = agent
        stalled = threading.Event()
        # Set on a stop or a stall: for whatever can give up by itself (a model's connection, a wait before a retry)
        self.cancel: Any = None
        if agent.cancel is not None:
            self.cancel = _CombinedEvent(agent.cancel, stalled)
        elif agent.stall_timeout:
            self.cancel = stalled
        self.watchdog: StallWatchdog | None = None
        if agent.stall_timeout and agent.stall_timeout > 0:
            self.watchdog = StallWatchdog(
                agent.stall_timeout,
                on_warn=lambda phase, elapsed: warn(f"no progress for {elapsed:.0f}s (stuck in {phase})"),
                on_abort=lambda phase, elapsed: stalled.set(),
            )

    @contextmanager
    def watching(self) -> Iterator[None]:
        """Watch the request that runs inside. Agents it hands tasks to find the watchdog and the stop on their caller."""
        agent = self._agent
        agent._watchdog, agent._effective_cancel = self.watchdog, self.cancel
        if self.watchdog is not None:
            self.watchdog.start()
        try:
            with pause_on_ask(self.watchdog), pause_on_ask(_DeadlineShift(agent)):
                yield
        finally:
            if self.watchdog is not None:
                self.watchdog.stop()
            agent._watchdog = agent._effective_cancel = None

    def touch(self, phase: str | None = None) -> None:
        """The request made progress, and is at `phase` now (None: where it was)."""
        if self.watchdog is not None:
            self.watchdog.touch(phase)

    @contextmanager
    def paused(self) -> Iterator[None]:
        """A wait inside isn't a stall."""
        if self.watchdog is None:
            yield
            return
        self.watchdog.pause()
        try:
            yield
        finally:
            self.watchdog.resume()

    @property
    def stopped(self) -> bool:
        return self._agent.cancel is not None and self._agent.cancel.is_set()

    @property
    def stall(self) -> StallError | None:
        """The error to end a stalled request with, None while it isn't."""
        if self.watchdog is None or not self.watchdog.stalled:
            return None
        return StallError(self.watchdog.stall_reason or f"stalled for {self._agent.stall_timeout:g}s")

    def check(self) -> None:
        """End the request here when it was stopped or stalled."""
        if self.stopped:
            raise Stopped()
        if (stall := self.stall) is not None:
            raise stall

    def time_left(self) -> float | None:
        """Seconds until the request's time limit, None without one. Raises TimeoutError once it's over."""
        if self._agent._deadline is None:
            return None
        left = self._agent._deadline - time.monotonic()
        if left <= 0:
            raise self.out_of_time()
        return left

    def out_of_time(self) -> TimeoutError:
        return TimeoutError(f"timed out after {self._agent._timeout:g}s")

    def run(self, call: Callable[..., Any], *args, limit: ToolLimit | None = None) -> Any:
        """
        call(*args), in a daemon thread when a watchdog or a `limit` is there to end the wait for it: a model's SDK that
        hangs, or a tool in a deadlock, can't hang the agent. Raises ToolTimedOut at the limit.
        """
        if self.watchdog is None and limit is None:
            return call(*args)
        box: dict[str, Any] = {}
        done = threading.Event()
        with pause_on_ask(limit):
            context = contextvars.copy_context()
        # The call runs in its own thread, but it's made for this one (see CALLER_THREAD)
        context.run(CALLER_THREAD.set, threading.current_thread())

        def work():
            try:
                box["value"] = context.run(call, *args)
            except BaseException as error:
                box["error"] = error
            finally:
                done.set()

        threading.Thread(target=work, daemon=True).start()
        if not self.wait([done], limit):
            raise ToolTimedOut()
        if "error" in box:
            raise box["error"]
        return box["value"]

    def wait(self, done: Sequence[threading.Event], limit: ToolLimit | None = None) -> bool:
        """Wait until all of `done` are set, ending the request on a stop or a stall. False: `limit` came first."""
        poll = POLL if self.watchdog is None else min(POLL, self.watchdog._poll)
        if limit is not None:
            poll = min(poll, max(0.01, limit.seconds / 4))
        for event in done:
            while not event.wait(poll):
                self.check()
                if limit is not None and limit.reached():
                    return False
        self.check()
        return True
