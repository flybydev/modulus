# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Where a run's answers go.

A source node sets `reply_to` (a small JSON-serializable object, such as `{"chat": "c1"}`) when it
starts a run. While the run executes, `current_reply_to()` returns that value to flow steps and
agent tools; runs started by nodes without one (api, web, terminal) see None.
"""
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_current_reply_to: ContextVar[Any] = ContextVar("modulus_reply_to", default=None)


def current_reply_to() -> Any:
    """The active run's reply_to value, or None when the run has none."""
    return _current_reply_to.get()


@contextmanager
def with_reply_to(reply_to: Any) -> Iterator[None]:
    """Bind `reply_to` as the current run's reply_to for the duration of the block."""
    token = _current_reply_to.set(reply_to)
    try:
        yield
    finally:
        _current_reply_to.reset(token)
