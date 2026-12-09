# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Background watchdog that detects stalled agent turns and hung tools.

A daemon thread polls the monotonic timestamp of the last recorded progress
(LLM streaming deltas, turn transitions, tool starts/completions, or logs).
When no progress occurs for ``stall_timeout`` seconds it fires ``on_warn``;
when silence reaches ``stall_abort`` seconds (default ``2 * stall_timeout``)
it marks the run stalled and fires ``on_abort`` so the agent can cancel and
recover instead of hanging indefinitely.
"""

import threading
import time
from typing import Callable, Optional


class StallError(TimeoutError):
    """Raised when the watchdog aborts a run that stopped making progress."""


class StallWatchdog:
    """Monitors an active agent run for lack of progress."""

    def __init__(
        self,
        stall_timeout: float,
        *,
        stall_abort: Optional[float] = None,
        on_warn: Optional[Callable[[str, float], None]] = None,
        on_abort: Optional[Callable[[str, float], None]] = None,
        poll_interval: Optional[float] = None,
    ):
        if stall_timeout <= 0:
            raise ValueError("stall_timeout must be positive")
        self.stall_timeout = float(stall_timeout)
        self.stall_abort = float(stall_abort) if stall_abort is not None else self.stall_timeout * 2.0
        if self.stall_abort < self.stall_timeout:
            self.stall_abort = self.stall_timeout
        self._on_warn = on_warn
        self._on_abort = on_abort
        self._poll = (
            float(poll_interval)
            if poll_interval is not None
            else min(1.0, max(0.01, self.stall_timeout / 10.0))
        )

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._last_progress = time.monotonic()
        self._phase = "starting"
        self._warned = False
        self._stalled = False
        self._stall_reason: Optional[str] = None
        self._pause_count = 0
        self._thread: Optional[threading.Thread] = None

    @property
    def stalled(self) -> bool:
        with self._lock:
            return self._stalled

    @property
    def stall_reason(self) -> Optional[str]:
        with self._lock:
            return self._stall_reason

    @property
    def phase(self) -> str:
        with self._lock:
            return self._phase

    @property
    def elapsed(self) -> float:
        with self._lock:
            return time.monotonic() - self._last_progress

    def touch(self, phase: Optional[str] = None) -> None:
        """Record forward progress and optionally update the current phase."""
        with self._lock:
            self._last_progress = time.monotonic()
            self._warned = False
            if phase is not None:
                self._phase = phase

    def pause(self) -> None:
        """Suspend stall detection (e.g. while waiting for human input)."""
        with self._lock:
            self._pause_count += 1

    def resume(self) -> None:
        """Resume stall detection and reset the progress timer."""
        with self._lock:
            if self._pause_count > 0:
                self._pause_count -= 1
            if self._pause_count == 0:
                self._last_progress = time.monotonic()
                self._warned = False

    def start(self) -> "StallWatchdog":
        if self._thread is not None:
            return self
        self._stop.clear()
        with self._lock:
            self._last_progress = time.monotonic()
        self._thread = threading.Thread(target=self._run, name="modulus-stall-watchdog", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.2, self._poll * 2))
        self._thread = None

    def __enter__(self) -> "StallWatchdog":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    def _run(self) -> None:
        while not self._stop.wait(self._poll):
            warn_args = None
            abort_args = None
            with self._lock:
                if self._pause_count > 0 or self._stalled:
                    continue
                elapsed = time.monotonic() - self._last_progress
                phase = self._phase
                if elapsed >= self.stall_abort:
                    self._stalled = True
                    self._stall_reason = f"stalled for {elapsed:.1f}s in {phase}"
                    abort_args = (phase, elapsed)
                elif elapsed >= self.stall_timeout and not self._warned:
                    self._warned = True
                    warn_args = (phase, elapsed)

            if warn_args is not None and self._on_warn is not None:
                try:
                    self._on_warn(*warn_args)
                except Exception:
                    pass
            if abort_args is not None:
                if self._on_abort is not None:
                    try:
                        self._on_abort(*abort_args)
                    except Exception:
                        pass
                return
