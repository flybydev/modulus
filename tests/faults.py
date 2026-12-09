# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Fault-injection and bounded-execution helpers for concurrency and property tests."""

import sys
import threading
import traceback
from collections.abc import Callable
from typing import Any, TypeVar

T = TypeVar("T")


def cancel_after(event: threading.Event, seconds: float) -> threading.Timer:
    """Set `event` after `seconds` on a daemon timer thread."""
    timer = threading.Timer(seconds, event.set)
    timer.daemon = True
    timer.start()
    return timer


def _format_all_thread_stacks() -> str:
    frames = sys._current_frames()
    names = {t.ident: t.name for t in threading.enumerate()}
    parts: list[str] = []
    for tid, frame in frames.items():
        header = f"--- Thread {names.get(tid, 'unknown')} (id={tid}) ---"
        parts.append(header + "\n" + "".join(traceback.format_stack(frame)))
    return "\n".join(parts)


def assert_returns_within(fn: Callable[[], T], seconds: float) -> T:
    """Run `fn()` in a daemon thread and fail with all thread stacks if it does not return in time."""
    box: dict[str, Any] = {}

    def target():
        try:
            box["value"] = fn()
        except BaseException as exc:
            box["error"] = exc

    worker = threading.Thread(target=target, name="assert_returns_within", daemon=True)
    worker.start()
    worker.join(timeout=seconds)
    if worker.is_alive():
        stacks = _format_all_thread_stacks()
        raise AssertionError(
            f"Callable did not return within {seconds:.3f}s; active thread stacks:\n{stacks}"
        )
    if "error" in box:
        raise box["error"]
    return box["value"]
