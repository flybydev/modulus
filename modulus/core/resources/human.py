# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Asking the person who sent a request a question while it runs, and waiting for the answer: to
approve a command, or to settle something only they know.

The runtime that took the request (the terminal chat) sets an asker for it with `asking(...)`;
tools call `ask_user(...)`. A request that came from somewhere no one is watching (an API call, a
text node) has no asker, and ask_user raises NoOneToAsk, which an agent sees as a tool error.

    from modulus.core.resources.human import ask_user

    @function("Delete a branch")
    def delete_branch(name: str) -> str:
        if ask_user(f"Delete branch {name}?", ["yes", "no"]) != "yes":
            return "The user said no"
        ...

The asker is a context variable, so it follows the request into the threads a flow starts for step
timeouts (they run with a copy of the context), and not into other requests.
"""
import contextvars
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Protocol

# (question, choices or None) -> the answer: one of the choices, or what the person typed instead
Asker = Callable[[str, list[str] | None], str]
Steerer = tuple[Callable[[], list[str]], threading.Event | None]

class _PauseHook(Protocol):
    def pause(self) -> object: ...
    def resume(self) -> object: ...


_asker: contextvars.ContextVar[Asker | None] = contextvars.ContextVar("modulus_asker", default=None)
_steerer: contextvars.ContextVar[Steerer | None] = contextvars.ContextVar("modulus_steerer", default=None)
# Objects with pause()/resume() (e.g. StallWatchdog, tool-timeout trackers) suspended while waiting on human input
_pause_hooks: contextvars.ContextVar[tuple[_PauseHook, ...]] = contextvars.ContextVar("modulus_pause_hooks", default=())
_unattended: contextvars.ContextVar[bool] = contextvars.ContextVar("modulus_unattended", default=False)
# What kind of answer the question in flight wants, for askers that can show more than a prompt (the web chat's date picker)
_kind: contextvars.ContextVar[str | None] = contextvars.ContextVar("modulus_ask_kind", default=None)
KINDS = ("datetime",)
_unattended_reporter: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar(
    "modulus_unattended_reporter", default=None
)


class NoOneToAsk(Exception):
    """The request didn't come from anywhere a person can answer (an API call, a text node)."""

    def __init__(self, message: str = "no one can answer questions here: this request didn't come from a terminal chat"):
        super().__init__(message)


class Unattended(NoOneToAsk):
    """The request is running unattended (automatic wake-up, agent-started task, or background helper)."""

    def __init__(self, question: str = ""):
        self.question = question
        super().__init__("the person isn't watching this automatic turn: no approval or question may block here")


def is_unattended() -> bool:
    """True when running inside an unattended automatic turn."""
    return _unattended.get()


def report_unattended(message: str) -> None:
    """Report an unattended refusal or classifier decision through the active reporter, if any."""
    reporter = _unattended_reporter.get()
    if reporter is not None:
        reporter(message)


def can_ask() -> bool:
    return not _unattended.get() and _asker.get() is not None


def ask_kind() -> str | None:
    """The kind of answer the question being asked right now wants (see ask_user), for an asker that can show it."""
    return _kind.get()


def ask_user(question: str, choices: list[str] | None = None, kind: str | None = None) -> str:
    """
    Ask the person running this request, and wait for the answer. With `choices`, the answer is
    one of them, unless they typed something else (an explanation, "no, do X instead"), which
    comes back as typed. Raises NoOneToAsk when no one is there (or Unattended in automatic turns).

    `kind="datetime"` asks for a day and time: the web chat shows a date and time picker and answers
    "YYYY-MM-DDTHH:MM" in the page's local time, and `choices` still appear as buttons beside it (a
    "skip", say). Other askers show the question as usual, so say the format in the question for them.
    """
    if kind is not None and kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}: use one of {', '.join(KINDS)}")
    if _unattended.get():
        report_unattended(question)
        raise Unattended(question)
    asker = _asker.get()
    if asker is None:
        raise NoOneToAsk()
    hooks = _pause_hooks.get()
    for hook in hooks:
        hook.pause()
    token = _kind.set(kind)
    try:
        return asker(question, list(choices) if choices else None)
    finally:
        _kind.reset(token)
        for hook in reversed(hooks):
            hook.resume()


@contextmanager
def pause_on_ask(hook: _PauseHook | None) -> Iterator[None]:
    """Pause `hook` (via .pause()/.resume()) whenever `ask_user` waits for human input."""
    if hook is None:
        yield
        return
    token = _pause_hooks.set((*_pause_hooks.get(), hook))
    try:
        yield
    finally:
        _pause_hooks.reset(token)


@contextmanager
def asking(asker: Asker | None) -> Iterator[None]:
    """Let the code run inside ask the person through `asker` (None: no one to ask)."""
    token = _asker.set(asker)
    try:
        yield
    finally:
        _asker.reset(token)


@contextmanager
def unattended_reporter(reporter: Callable[[str], None] | None) -> Iterator[None]:
    """Bind the reporter for unattended refusals without enabling unattended mode itself."""
    tok_rep = _unattended_reporter.set(reporter)
    try:
        yield
    finally:
        _unattended_reporter.reset(tok_rep)


@contextmanager
def unattended(reporter: Callable[[str], None] | None = None) -> Iterator[None]:
    """Run inside unattended mode so ask_user refuses immediately and reports via `reporter`."""
    tok_flag = _unattended.set(True)
    tok_rep = _unattended_reporter.set(reporter) if reporter is not None else None
    try:
        yield
    finally:
        if tok_rep is not None:
            _unattended_reporter.reset(tok_rep)
        _unattended.reset(tok_flag)


def drain_interjections() -> list[str]:
    """Pop any messages the user queued to interject into the running agent."""
    steerer = _steerer.get()
    if steerer is None:
        return []
    return list(steerer[0]() or [])


def steer_requested() -> bool:
    """True when the user asked to interject immediately (e.g. Ctrl-O) rather than waiting for the turn to end."""
    steerer = _steerer.get()
    if steerer is None or steerer[1] is None:
        return False
    return steerer[1].is_set()


@contextmanager
def steering(drain: Callable[[], list[str]] | None,
             interrupt: threading.Event | None = None) -> Iterator[None]:
    """Let the running agent drain queued user messages mid-run (None: disable steering, e.g. in sub-agents)."""
    token = _steerer.set((drain, interrupt) if drain is not None else None)
    try:
        yield
    finally:
        _steerer.reset(token)


def pick(answer: str, choices: list[str] | None) -> str:
    """
    Read a typed answer against the choices: a number ("2"), a choice ("yes"), or the start of one
    ("y"). Anything else is returned as typed, so the person can explain instead of choosing.
    """
    text = answer.strip()
    if not choices:
        return text
    if text.isdigit() and 1 <= int(text) <= len(choices):
        return choices[int(text) - 1]
    lowered = text.lower()
    exact = [c for c in choices if c.lower() == lowered]
    if exact:
        return exact[0]
    starts = [c for c in choices if lowered and c.lower().startswith(lowered)]
    return starts[0] if len(starts) == 1 else text
