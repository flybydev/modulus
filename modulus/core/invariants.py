# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Runtime invariants.

Cheap assertions checked on hot paths. With ``MODULUS_STRICT=1`` (set for every
test in ``tests/conftest.py``), a failed invariant raises ``AssertionError``.
Otherwise it prints a warning once per message and records it in the crash log
through ``modulus.core.crash``.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable

_lock = threading.Lock()
_warned: set[str] = set()


def invariant(condition: bool, key: str, detail: str | Callable[[], str] | None = None) -> None:
    """Assert an internal invariant; raise in strict mode, warn once per key and log otherwise."""
    if condition:
        return
    resolved = detail() if callable(detail) else detail
    message = f"{key}: {resolved}" if resolved else key
    if os.environ.get("MODULUS_STRICT") == "1":
        raise AssertionError(f"invariant failed: {message}")
    with _lock:
        if key in _warned:
            return
        _warned.add(key)
    print(f"[modulus] warning: invariant failed: {message}", file=sys.stderr)
    from modulus.core.crash import record_crash

    exc = AssertionError(f"invariant failed: {message}")
    record_crash(AssertionError, exc, None)


def reset_warnings() -> None:
    """Clear the once-per-message warning cache (for tests)."""
    with _lock:
        _warned.clear()
