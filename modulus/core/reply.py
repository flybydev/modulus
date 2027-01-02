# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Where a run's answers go.

A source node sets `reply_to` (a small JSON-serializable object, such as `{"chat": "c1"}`) when it
starts a run. While the run executes, `current_reply_to()` returns that value to flow steps and
agent tools; runs started by nodes without one (api, web, terminal) see None.
"""
from collections.abc import Callable
from contextlib import AbstractContextManager
from contextvars import ContextVar
from typing import Any

from modulus.core.context import bound

_current_reply_to: ContextVar[Any] = ContextVar("modulus_reply_to", default=None)
# False while one request runs without its triggers (`modulus run <flow> -p`): reply nodes pass their
# input on without sending it anywhere, and the answer is printed instead
_replies_on: ContextVar[bool] = ContextVar("modulus_replies_on", default=True)
# Answers the person waiting on the run's connection (a chat, an API request): see SinkContext.answer
_answer: ContextVar[tuple[Callable[[str], None], str | None] | None] = ContextVar("modulus_answer", default=None)


def current_reply_to() -> Any:
    """The active run's reply_to value, or None when the run has none."""
    return _current_reply_to.get()


def with_reply_to(reply_to: Any) -> AbstractContextManager[None]:
    """Bind `reply_to` as the current run's reply_to for the duration of the block."""
    return bound(_current_reply_to, reply_to)


def replies_on() -> bool:
    """Whether reply nodes send what reaches them (False while a request runs with -p)."""
    return _replies_on.get()


def without_replies() -> AbstractContextManager[None]:
    """Run the block with reply nodes passing their input on instead of sending it."""
    return bound(_replies_on, False)


def current_answer(pack: str | None = None) -> Callable[[str], None]:
    """
    What answers the person waiting on the current run, for a reply node of `pack` (does nothing when
    nobody waits, or when the run was started by another pack's chat: a web.reply doesn't answer a
    terminal chat's run).
    """
    bound = _answer.get()
    if bound is None:
        return lambda text: None
    fn, chat = bound
    if pack is not None and chat is not None and pack != chat:
        return lambda text: None
    return fn


def with_answer(answer: Callable[[str], None], chat: str | None = None) -> AbstractContextManager[None]:
    """Bind how a reply node of the `chat` pack (terminal, web, api) answers the person waiting on this run."""
    return bound(_answer, (answer, chat))
