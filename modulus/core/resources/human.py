# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Asking the person who sent a request a question while it runs, and waiting for the answer: to
approve a command, or to settle something only they know.

The runtime that took the request (the terminal chat) sets an asker for it with `asking(...)`;
tools call `ask_user(...)`. In a deployment whose runs come from a source node, if a downstream sink
defines `ask(reply_to, question, choices, wait_key, config, ctx)` and no live asker is set, the
deployment installs a durable waiter with `waiting(...)`: `ask_user(...)` sends the question through
the sink and raises `Waiting`, checkpointing the agent's pending tool call so the run stops with
status `"waiting"` without holding a thread. When an answer arrives later via
`SourceContext.resume_waiting(wait_key, answer)`, the run resumes from that tool call. A request
with neither a live asker nor an asking sink raises `NoOneToAsk`, which an agent sees as a tool error.

An automatic turn of a terminal chat has a person who isn't there now but will be back. `ask_user(...)` raises
`Unattended` in one; a tool that can go on without the answer calls `ask_later(...)` instead, which keeps the
question in the task's inbox and hands the answer over when the person gives it.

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
import re
import threading
import time
from collections.abc import Callable, Container, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any, Protocol

from modulus.core.resources.inbox import KeptQuestion, current_inbox
from modulus.core.text import clip, numbered

# (question, choices or None) -> the answer: one of the choices, or what the person typed instead
Asker = Callable[[str, list[str] | None], str]
# (question, choices or None) -> wait_key: sends the question through a sink and returns the key to resume with
Waiter = Callable[[str, list[str] | None], str]
Steerer = tuple[Callable[[], list[str]], threading.Event | None]
# What to show, and what to call once the model has replied to it, which gives the notes in it, if any
Shown = tuple[str, Callable[[], str | None]]
# The tool that answers other sessions' questions, and what gives those that wait and the notes (None: none waits)
Questions = tuple[str, Callable[[], Shown | None], Callable[[int], Shown | None]]

class _PauseHook(Protocol):
    def pause(self) -> object: ...
    def resume(self) -> object: ...


_asker: contextvars.ContextVar[Asker | None] = contextvars.ContextVar("modulus_asker", default=None)
_waiter: contextvars.ContextVar[Waiter | None] = contextvars.ContextVar("modulus_waiter", default=None)
_steerer: contextvars.ContextVar[Steerer | None] = contextvars.ContextVar("modulus_steerer", default=None)
_questions: contextvars.ContextVar[Questions | None] = contextvars.ContextVar("modulus_questions", default=None)
# Objects with pause()/resume() (e.g. StallWatchdog, tool-timeout trackers) suspended while waiting on human input
_pause_hooks: contextvars.ContextVar[tuple[_PauseHook, ...]] = contextvars.ContextVar("modulus_pause_hooks", default=())
# A flow node step that may be run again after a durable wait: (key prefix, answers so far, asks made)
_replay: contextvars.ContextVar[tuple[str, dict[str, str], list[int]] | None] = contextvars.ContextVar(
    "modulus_replay", default=None
)
_unattended: contextvars.ContextVar[bool] = contextvars.ContextVar("modulus_unattended", default=False)
_unattended_reporter: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar(
    "modulus_unattended_reporter", default=None
)


# Who is working, for the questions and events that reach the person: {"agent", "role", ...} (see asking_as)
_worker: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar("modulus_worker", default=None)
# Why what the question approves is destructive, while it's being asked
_danger: contextvars.ContextVar[str | None] = contextvars.ContextVar("modulus_danger", default=None)
# What an approval is for, as fields a chat can lay out (the command, where it runs): see ask_user's `details`
_details: contextvars.ContextVar[dict | None] = contextvars.ContextVar("modulus_question_details", default=None)


# Whether a yes has to be the person's own (see only_the_person)
_person_only: contextvars.ContextVar[bool] = contextvars.ContextVar("modulus_person_only", default=False)

# How the question is put when several wait at once (see BatchItem), and whether others like it may come at the same time
_batch: contextvars.ContextVar["BatchItem | None"] = contextvars.ContextVar("modulus_question_batch", default=None)
_together: contextvars.ContextVar[bool] = contextvars.ContextVar("modulus_asking_together", default=False)

# How a question gives the purpose the model wrote for a call: a claim, in a line of its own after the question's first
AGENT_SAYS = "The agent says:"

ALL_YES = "yes to all"
ALL_SESSION = "yes to all, for this session"
ONE_BY_ONE = "choose one by one"
ALL_NO = "no to all"


@dataclass(frozen=True)
class BatchItem:
    """
    An approval that may be put to the person in one question with others that wait at the same moment: what it is in
    one line, and its own answers for yes, yes for the session (None: it has none, and gets `yes`) and no.
    """
    line: str
    yes: str = "yes"
    session: str | None = None
    no: str = "no"


# Who gave an answer: the person, another session (its id comes after the prefix), or someone Modulus can't tell
PERSON = "person"
FROM_SESSION = "session:"
UNKNOWN = "unknown"


class Answer(str):
    """An answer that says who gave it. Only an asker that knows it was the person says PERSON."""
    by: str

    def __new__(cls, text: str, by: str = UNKNOWN):
        answer = super().__new__(cls, text)
        answer.by = by
        return answer


def answerer(answer: str) -> str:
    """Who gave an answer: UNKNOWN for plain text, from an asker that doesn't say."""
    return answer.by if isinstance(answer, Answer) else UNKNOWN


class BatchedAnswer(Answer):
    """An answer given to several questions at once."""


def batch_question(items: list[BatchItem]) -> tuple[str, list[str]]:
    """The one question for several approvals, and its choices."""
    lines = "\n".join(f"  {i}. {item.line}" for i, item in enumerate(items, 1))
    lasts = any(item.session for item in items)
    return (f"{len(items)} actions need your approval:\n\n{lines}",
            [ALL_YES, *([ALL_SESSION] if lasts else []), ONE_BY_ONE, ALL_NO])


def batch_answers(answer: str, items: list[BatchItem]) -> list[BatchedAnswer] | None:
    """
    Each question's own answer for the one the person gave to all of them. None when they want to choose one by one.
    Anything they typed instead of choosing is the answer to each.
    """
    said, by = answer.strip().lower(), answerer(answer)
    if said == ONE_BY_ONE:
        return None
    if said == ALL_YES:
        return [BatchedAnswer(item.yes, by) for item in items]
    if said == ALL_SESSION:
        return [BatchedAnswer(item.session or item.yes, by) for item in items]
    if said == ALL_NO:
        return [BatchedAnswer(item.no, by) for item in items]
    return [BatchedAnswer(answer, by) for _ in items]


@contextmanager
def asking_together() -> Iterator[None]:
    """The code inside runs tools side by side, so a question from one may be followed by others within moments."""
    token = _together.set(True)
    try:
        yield
    finally:
        _together.reset(token)


def asks_together() -> bool:
    return _together.get()


def batch_item() -> BatchItem | None:
    """For an asker: how the question being asked can be put with others, or None when it's always asked alone."""
    return _batch.get()


class NoOneToAsk(Exception):
    """The request didn't come from anywhere a person can answer (an API call, a text node)."""

    def __init__(self, message: str = "no one can answer questions here: this request didn't come from a terminal chat"):
        super().__init__(message)


class Unattended(NoOneToAsk):
    """The request is running unattended (automatic wake-up or background helper)."""

    def __init__(self, question: str = ""):
        self.question = question
        super().__init__("the person isn't watching this automatic turn: no approval or question may block here")


class QuestionWithdrawn(NoOneToAsk):
    """The question was taken back while it was being asked: no answer comes, and it wasn't declined either."""

    def __init__(self, reason: str = ""):
        self.reason = reason
        super().__init__("the question was withdrawn" + (f": {reason}" if reason else ""))


class Waiting(Exception):
    """
    The run stopped to wait for an external event (a question answered through a sink, or a named
    step lock) without holding a thread.
    """

    def __init__(self, wait_key: str, question: str, choices: list[str] | None = None,
                 step: str | None = None, kind: str = "question", lock: str | None = None):
        self.wait_key = wait_key
        self.question = question
        self.choices = choices
        self.step = step
        self.kind = kind
        self.lock = lock
        if kind == "lock":
            msg = f"waiting for lock {lock!r}"
        elif kind == "budget":
            msg = "waiting for monthly budget"
        else:
            msg = f"waiting for answer to {question!r}"
        super().__init__(msg)


def is_unattended() -> bool:
    """True when running inside an unattended automatic turn."""
    return _unattended.get()


def report_unattended(message: str) -> None:
    """Report an unattended refusal or classifier decision through the active reporter, if any."""
    reporter = _unattended_reporter.get()
    if reporter is not None:
        reporter(message)


def can_ask() -> bool:
    return not _unattended.get() and (_asker.get() is not None or _waiter.get() is not None)


def can_ask_now() -> bool:
    """Whether a person is watching live, so a question can wait in place (no durable `Waiting`)."""
    return not _unattended.get() and _asker.get() is not None


@contextmanager
def asking_as(agent: str | None, role: str | None, **more: Any) -> Iterator[None]:
    """
    Questions and events from the code inside come from `agent` in `role`: the flow step it runs, or the
    tool another agent called it by. A helper also has `helper_task` (what it was asked) and `caller`.
    """
    token = _worker.set({"agent": agent, "role": role, **more})
    try:
        yield
    finally:
        _worker.reset(token)


def worker_info() -> dict[str, Any]:
    """Who is working here: `agent` and `role`, and for a helper `helper_task` and `caller` ({} when unknown)."""
    return dict(_worker.get() or {})


@contextmanager
def only_the_person() -> Iterator[None]:
    """A question asked inside is marked `person_only`: an agent that answers for the person may not say yes to it."""
    token = _person_only.set(True)
    try:
        yield
    finally:
        _person_only.reset(token)


def question_info() -> dict[str, Any]:
    """
    For an asker: who asks (`worker_info`), `destructive` with `danger` (why) for what can't be undone, and
    `person_only` (see only_the_person).
    """
    danger = _danger.get()
    details = _details.get()
    return {**worker_info(), "destructive": danger is not None, **({"danger": danger} if danger else {}),
            **({"approval": dict(details)} if details else {}), **({"person_only": True} if _person_only.get() else {})}


def ask_user(question: str, choices: list[str] | None = None, danger: str | None = None,
             details: dict | None = None, batch: BatchItem | None = None) -> str:
    """
    Ask the person running this request, and wait for the answer. With `choices`, the answer is
    one of them, unless they typed something else (an explanation, "no, do X instead"), which
    comes back as typed. When no live asker is set but a durable waiter is (a deployment run with
    a sink that defines ask()), sends the question and raises Waiting so the run checkpoints and
    stops until the answer arrives. Raises NoOneToAsk when no one is there (or Unattended in
    automatic turns, or QuestionWithdrawn when the question is taken back); a question refused for want of a person
    goes to the active reporter first (unattended_reporter), if there is one. `danger` says why the action it approves
    is destructive, which marks the question. `details` describes what an approval is for (`command`, `where`,
    `needs`, and `purpose`, the agent's own claim), for a chat to lay it out; the question's text still says it all, for askers that only show text. With
    `batch`, a chat may put it in one question with others that wait at the same moment; the answer is then a
    BatchedAnswer.
    """
    if _unattended.get():
        report_unattended(question)
        raise Unattended(question)
    asker = _asker.get()
    if asker is not None:
        token = _danger.set(danger)
        details_token = _details.set(details)
        batch_token = _batch.set(batch)
        try:
            with clocks_paused():
                return asker(question, list(choices) if choices else None)
        finally:
            _batch.reset(batch_token)
            _details.reset(details_token)
            _danger.reset(token)
    waiter = _waiter.get()
    if waiter is not None:
        norm_choices = list(choices) if choices else None
        replay = _replay.get()
        if replay is not None:
            # A node step runs again from the top when its run resumes: the same asks, in the same
            # order, get the same keys, so the ones already answered return their answers
            prefix, answers, asked = replay
            wait_key = f"{prefix}:{asked[0]}"
            asked[0] += 1
            if wait_key in answers:
                return answers[wait_key]
        else:
            wait_key = waiter(question, norm_choices)
        raise Waiting(wait_key, question, norm_choices)
    with suppress(Exception):   # a reporter that fails doesn't change the answer
        report_unattended(question)
    raise NoOneToAsk()


def ask_later(question: str, choices: list[str] | None, on_answer: Callable[[KeptQuestion, str], str], *,
              key: str = "", danger: str | None = None, details: dict | None = None,
              batch: BatchItem | None = None) -> KeptQuestion | None:
    """
    In an unattended turn of a chat, keep a question for when the person is back, without waiting for it. None when
    there's no such chat, so no one to keep it for. Their answer goes to `on_answer`, which returns what to tell the
    task: it arrives as an automatic message that starts a new turn. A question whose `key` (default: its text) is
    already waiting isn't kept twice. `danger`, `details` and `batch` are as for `ask_user`.
    """
    inbox = current_inbox()
    if not _unattended.get() or inbox is None:
        return None
    danger_token, details_token = _danger.set(danger), _details.set(details)
    try:
        info = question_info()
    finally:
        _details.reset(details_token)
        _danger.reset(danger_token)
    return inbox.keep_question(KeptQuestion(key or question, question, list(choices) if choices else None, on_answer,
                                            info, batch=batch))


class PausableClock:
    """
    Seconds since it started, not counting the time `ask_user` spent waiting for the person, or any other wait
    inside `clocks_paused()`: a step's `timeout` limits the work, not how long someone takes to answer or a lock
    another session holds takes to come free (register it with `pause_on_ask`).
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._start = time.monotonic()
        self._count = 0
        self._since = 0.0
        self._waited = 0.0

    def pause(self) -> None:
        with self._lock:
            if self._count == 0:
                self._since = time.monotonic()
            self._count += 1

    def resume(self) -> None:
        with self._lock:
            if self._count > 0:
                self._count -= 1
                if self._count == 0:
                    self._waited += time.monotonic() - self._since

    @property
    def waited(self) -> float:
        """Seconds spent waiting (for answers, or in `clocks_paused()`) so far."""
        with self._lock:
            return self._waited + (time.monotonic() - self._since if self._count else 0.0)

    def elapsed(self) -> float:
        return time.monotonic() - self._start - self.waited


@contextmanager
def pause_on_ask(hook: _PauseHook | None) -> Iterator[None]:
    """Pause `hook` (via .pause()/.resume()) whenever `ask_user` waits for human input, or in `clocks_paused()`."""
    if hook is None:
        yield
        return
    token = _pause_hooks.set((*_pause_hooks.get(), hook))
    try:
        yield
    finally:
        _pause_hooks.reset(token)


@contextmanager
def clocks_paused() -> Iterator[None]:
    """
    Stop every time limit around the code running inside (the flow step's, the agent's, the tool call's, the stall
    watchdog's), for a wait that isn't its own work: a person's answer, or a lock another session holds.
    """
    hooks = _pause_hooks.get()
    for hook in hooks:
        hook.pause()
    try:
        yield
    finally:
        for hook in reversed(hooks):
            hook.resume()


@contextmanager
def replaying(prefix: str, answers: dict[str, str] | None) -> Iterator[None]:
    """
    Run a flow node step so that a durable question it asks can be answered: when the run resumes,
    the step runs again and `ask_user` returns the answers recorded for the asks it already made.
    `prefix` must be unique to the run and the step's round.
    """
    token = _replay.set((prefix, dict(answers or {}), [0]))
    try:
        yield
    finally:
        _replay.reset(token)


@contextmanager
def asking(asker: Asker | None) -> Iterator[None]:
    """Let the code run inside ask the person through `asker` (None: no one to ask)."""
    token = _asker.set(asker)
    try:
        yield
    finally:
        _asker.reset(token)


@contextmanager
def waiting(waiter: Waiter | None) -> Iterator[None]:
    """Let `ask_user` become durable through `waiter` when no live asker is set."""
    token = _waiter.set(waiter)
    try:
        yield
    finally:
        _waiter.reset(token)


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


@contextmanager
def answering(tool: str, waiting: Callable[[], Shown | None],
              notes: Callable[[int], Shown | None] = lambda questions: None) -> Iterator[None]:
    """
    Show the running agent the questions of other sessions that come while it works, when it has `tool`, and after them the
    `notes`, which are told how many characters the questions take.
    """
    token = _questions.set((tool, waiting, notes))
    try:
        yield
    finally:
        _questions.reset(token)


def questions_for(tools: Container[str]) -> tuple[str, Callable[[], str]] | None:
    """The questions and notes for an agent with these tools (none: it gets nothing), and what to call once they're read."""
    found = _questions.get()
    if found is None or not tools:
        return None
    tool, waiting, notes = found
    asked = waiting() if tool in tools else None
    given = [one for one in (asked, notes(len(asked[0]) if asked else 0)) if one is not None]
    if not given:
        return None
    return "\n\n".join(text for text, _ in given), lambda: "\n\n".join(filter(None, [read() for _, read in given]))


def question_kind(choices: list[str] | None) -> str:
    """"approval" when the choices are yes or no (a tool asking permission), else "question"."""
    return "approval" if choices and any(c.lower().startswith("yes") for c in choices) else "question"


def ends_with_question(answer: str) -> bool:
    """Whether an agent's answer ends with a question, also one with its choices listed under it."""
    lines = [line.strip() for line in answer.splitlines() if line.strip()]
    while len(lines) > 1 and re.match(r"(?:[-*+]|\w[.)])\s", lines[-1]) and "?" not in lines[-1]:
        lines.pop()
    return bool(lines) and lines[-1].rstrip("*_`\"') ").endswith("?")


def question_summary(question: str, limit: int = 200) -> str:
    """
    A question in one line, for a program listing many (an approval's question holds the whole command, which
    can be a long script): its first line, and for an approval the command's first line, then how many more. What the
    agent says it's for is left out, so it can't push the command out of the line.
    The full question is always there too: nothing is approved unseen.
    """
    lines = [line.strip() for line in (question or "").splitlines() if line.strip()]
    if not lines:
        return ""
    if len(lines) > 1 and lines[1].startswith(AGENT_SAYS):
        del lines[1]
    shown = [lines[0]]
    if len(lines) > 1 and lines[1].startswith("$ "):
        shown.append(lines[1])
    command_lines = next((i for i, line in enumerate(lines) if line.startswith(("Needs your approval",
                                                                                 "Destructive:", "Warning:"))),
                         len(lines))
    rest = max(0, command_lines - len(shown))
    text = " ".join(shown) + (f" (+{rest} more lines)" if rest else "")
    return clip(text, limit)


def pick(answer: str, choices: list[str] | None) -> str:
    """
    Read a typed answer against the choices: a number ("2"), a choice ("yes"), or the start of one
    ("y"). Anything else is returned as typed, so the person can explain instead of choosing.
    """
    text = answer.strip()
    if not choices:
        return text
    if (choice := numbered(text, choices)) is not None:
        return choice
    lowered = text.lower()
    exact = [c for c in choices if c.lower() == lowered]
    if exact:
        return exact[0]
    starts = [c for c in choices if lowered and c.lower().startswith(lowered)]
    return starts[0] if len(starts) == 1 else text
