# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What a coordinator gives a worker with a request, as data beside its text:

    {"files": ["modulus/core/sessions/brief.py", "docs/*.md"], "max_cost": 3, "max_minutes": 60}

`files` are the worker's own while it's at work, as paths or globs in the repository (code_tools/coordination/ownership.py).
`max_cost` (dollars) and `max_minutes` (working time: waits for an answer or a lock don't count) are limits over all
requests of the brief. A brief only ever lowers what the work may spend: its budgets go above the request's own, which stay
in force, and nothing in it allows anything.

    brief, unknown = read(given, text)      # ValueError for a wrong type; `unknown` names the fields it doesn't have
    work = Work(brief)                      # with what was spent on it, kept from one request to the next
    with with_brief(work) as budget:        # one request: `budget` goes above the request's own
        ...
    work.stopped                            # the limit an agent of the request had to stop at, or ""
    work.hold()                             # why what's on the branch must not be merged, also in later requests, or ""

Work that stopped at a limit stays held back until the agent that stopped has finished, under the same brief and so after
its limit was raised, or until somebody says to merge it (`release`). A new brief may be for something else: it takes over
what the one before held back, and only `release` ends that.
"""

from __future__ import annotations

import contextvars
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import Any

from modulus.core.resources.agent.budget import Budget, TimeBudget
from modulus.core.resources.human import PausableClock, pause_on_ask

LIMITS = ("max_cost", "max_minutes")
FIELDS = ("files", *LIMITS)
# How much of the text the system prompt repeats
TEXT_CHARS = 8000
# The part of a limit from which the agents are told that it's near
WARN_AT = 0.8
OWNER = "this brief"
# Heads the contents of the files that a request with a brief has in it: not its sender's words
FILES_HEAD = "## Files sent with this request"
# How many files outside the brief an outcome lists
MAX_OUTSIDE = 50
# In `Work.held` in place of a limit: a brief was saved, and can't be read
UNREADABLE = "unreadable"


@dataclass(frozen=True)
class Brief:
    # The request it came with: goal, tests, what to report
    text: str = ""
    files: tuple[str, ...] = ()
    max_cost: float | None = None
    max_minutes: float | None = None

    def fields(self) -> dict[str, Any]:
        """The fields it has, as they're sent."""
        values = {"files": list(self.files), "max_cost": self.max_cost, "max_minutes": self.max_minutes}
        return {name: value for name, value in values.items() if value}

    def limit(self, name: str) -> str:
        """One of its LIMITS in words."""
        if name == "max_cost":
            return Budget.amount(self.max_cost)
        return f"{TimeBudget.amount(self.max_minutes)} of working time"

    def as_prose(self) -> str:
        """The fields as lines of text, or ""."""
        lines = []
        if self.files:
            lines.append(f"Files that are yours in this job: {', '.join(self.files)}")
        limits = [self.limit(name) for name in LIMITS if getattr(self, name) is not None]
        if limits:
            lines.append(f"Limits, over all requests of this brief: {' and '.join(limits)}")
        return "\n".join(lines)

    def prompt(self) -> str:
        """The brief for a system prompt. Not what was spent: the provider's prompt cache would be lost each time."""
        text = self.text.strip()
        if len(text) > TEXT_CHARS:
            text = f"{text[:TEXT_CHARS]}\n[... cut at {TEXT_CHARS} characters: the rest is in the request it came with]"
        return "\n\n".join(part for part in ("## Your brief", text, self.as_prose()) if part)


def _files(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        raise ValueError("a brief's `files` is a list of paths or globs")
    names = []
    for name in value:
        path = PurePosixPath(name.strip())
        if not path.parts or path.is_absolute() or ".." in path.parts or path.parts[0].startswith("~"):
            raise ValueError(f"a brief's `files` are paths in the repository, relative to its top folder: {name!r} isn't")
        names.append(str(path))
    return tuple(dict.fromkeys(names))


def _limit(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"a brief's `{name}` is a number, not {value!r}")
    # An int of hundreds of digits is no float
    if not 0 < value <= sys.float_info.max:
        raise ValueError(f"a brief's `{name}` is a number of more than 0, not {str(value)[:20]}")
    return float(value)


def read(given: Any, text: str = "") -> tuple[Brief, list[str]]:
    """The brief in a message, and the names of the fields it has that mean nothing here. ValueError says what's wrong."""
    if not isinstance(given, dict):
        raise ValueError("a brief is an object with files, max_cost and max_minutes, all optional")
    limits = {name: _limit(name, given[name]) for name in LIMITS if name in given}
    return Brief(text, _files(given.get("files", [])), **limits), sorted(str(name) for name in given if name not in FIELDS)


@dataclass
class Work:
    """A brief being worked on: what its requests spent so far, and what was added to its limits."""

    brief: Brief
    cost: float = 0.0
    minutes: float = 0.0
    raised: dict[str, float] = field(default_factory=dict)
    # The agents that had to stop at a limit and haven't finished since, by the limit's name, and those of them that
    # stopped in the last request
    cut: dict[str, list[str]] = field(default_factory=dict)
    cut_now: dict[str, list[str]] = field(default_factory=dict)
    # What earlier briefs of the conversation left held back: the limits, or UNREADABLE
    held: list[str] = field(default_factory=list)
    # The dollars that were spent when the last request began, for when it's resumed (Budget.carry)
    began: float = 0.0
    # The files the last request changed that aren't the brief's (code_tools/coordination/ownership.py): `path`, and `owner`, the
    # address of the worker whose it is, if any
    outside: list[dict[str, str]] = field(default_factory=list)
    # The message it came with: given again after a restart, it's the same brief
    id: str = ""
    # Called when it has to be saved, before anything else happens
    on_change: Callable[[], None] | None = field(default=None, repr=False, compare=False)
    # The running request's
    _budgets: dict[str, Budget] = field(default_factory=dict, repr=False, compare=False)
    _lock: Any = field(default_factory=threading.Lock, repr=False, compare=False)

    @property
    def now(self) -> Brief:
        """The brief with its limits as they are now."""
        added = {name: getattr(self.brief, name) + more for name, more in dict(self.raised).items()}
        return replace(self.brief, **added)

    @property
    def stopped(self) -> str:
        """Which of the LIMITS the last request had to stop at, or ""."""
        return next((name for name in LIMITS if self.cut_now.get(name)), "")

    def _open(self) -> list[str]:
        return list(dict.fromkeys([*self.held, *(name for name in LIMITS if self.cut.get(name))]))

    def hold(self) -> str:
        """Why the work on the branch must not be merged, or ""."""
        limits = [name for name in self._open() if name != UNREADABLE]
        if limits:
            return f"the work stopped at its brief's limit ({', '.join(limits)}), and wasn't finished since"
        return "the brief saved with this session can't be read, so whether its work was finished isn't known" \
            if self.held else ""

    @property
    def halfway(self) -> bool:
        """Whether an agent that had to stop in the last request left work open."""
        return any(set(self.cut.get(name, [])) & set(agents) for name, agents in self.cut_now.items())

    def follows(self, before: Work | None) -> None:
        """It replaces `before`, and takes over what that held back."""
        self.held = before._open() if before is not None else []

    def release(self) -> None:
        """Nothing is held back any more: there's no work of before, or somebody said to merge it as it is."""
        with self._lock:
            self.held, self.cut = [], {}
            for budget in self._budgets.values():
                budget.cut.clear()
        self._changed()

    def _changed(self) -> None:
        self.update()
        if self.on_change is not None:
            self.on_change()

    def update(self, ended: bool = False) -> None:
        """Take over how the running request stands, from any thread. `ended`: for the last time."""
        with self._lock:
            budgets = self._budgets
            if budgets:
                self.cost, self.minutes = (budgets[name].spent for name in LIMITS)
                self.cut = {name: sorted(budgets[name].cut) for name in LIMITS if budgets[name].cut}
                self.cut_now = {name: sorted(budgets[name].cut_now) for name in LIMITS if budgets[name].cut_now}
            if ended:
                self._budgets = {}

    def to_dict(self) -> dict[str, Any]:
        self.update()
        return {"text": self.brief.text, **self.brief.fields(), "raised": dict(self.raised),
                "spent": {"cost": self.cost, "minutes": self.minutes}, "cut": dict(self.cut),
                "cut_now": dict(self.cut_now), "held": list(self.held), "began": self.began, "id": self.id}

    def outcome(self) -> dict[str, Any]:
        """What the coordinator is told of it after a request."""
        return {**({"limit_reached": self.stopped} if self.stopped else {}),
                "spent": {"cost": round(self.cost, 4), "minutes": round(self.minutes, 1)},
                **({"outside": self.outside[:MAX_OUTSIDE]} if self.outside else {}),
                **({"outside_count": len(self.outside)} if len(self.outside) > MAX_OUTSIDE else {})}

    def _begin(self, resumed: bool) -> tuple[Budget, PausableClock]:
        def budget(name: str, kind: Any, spent: float, **options: Any) -> Budget:
            def raised(added: float) -> None:
                self.raised[name] = self.raised.get(name, 0.0) + added
                self._changed()
            made = kind(limit=getattr(self.now, name), spent=spent, owner=OWNER, step=getattr(self.brief, name),
                        on_raise=raised, apart=True, warn_at=WARN_AT, **options)
            made.cut.update(self.cut.get(name, []))
            made.cut_now.update(self.cut_now.get(name, []))
            made.on_cut = self._changed
            return made
        if not resumed:
            self.cut_now, self.began, self.outside = {}, self.cost, []
        clock = PausableClock()
        minutes = budget("max_minutes", TimeBudget, self.minutes, clock=clock)
        dollars = budget("max_cost", Budget, self.cost, parent=minutes)
        dollars.began = self.began
        self._budgets = {"max_cost": dollars, "max_minutes": minutes}
        return dollars, clock


def from_dict(saved: Any) -> Work | None:
    """
    Work saved with `to_dict`, or None when none was saved. One that can't be read isn't none: it has no limits, and holds
    back what's on the branch.
    """
    if saved is None:
        return None
    try:
        brief, _ = read({name: saved[name] for name in FIELDS if name in saved}, str(saved.get("text") or ""))
        spent = saved["spent"]
        raised = {name: _limit(name, more) for name, more in saved["raised"].items() if getattr(brief, name) is not None}
        cut, cut_now = ({name: [str(agent) for agent in saved[key][name]] for name in LIMITS if name in saved[key]}
                        for key in ("cut", "cut_now"))
        return Work(brief, float(spent["cost"]), float(spent["minutes"]), raised, cut, cut_now,
                    [str(name) for name in saved["held"]], float(saved["began"]), id=str(saved["id"]))
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError):
        return Work(Brief(), held=[UNREADABLE])


_work: contextvars.ContextVar[Work | None] = contextvars.ContextVar("modulus_brief", default=None)


def current_brief() -> Work | None:
    """The brief of the job this runs in, or None."""
    work = _work.get()
    if work is not None:
        work.update()
    return work


@contextmanager
def with_brief(work: Work | None, resumed: bool = False) -> Iterator[Budget | None]:
    """
    Run one request of a brief: yields the budget that goes above the request's own. None too: what starts inside
    another job's turn doesn't have that one's. `resumed`: it's a request that was interrupted, so what stopped in it did
    so in this one.
    """
    token = _work.set(work)
    try:
        if work is None:
            yield None
            return
        budget, clock = work._begin(resumed)
        with pause_on_ask(clock):
            yield budget
    finally:
        if work is not None:
            work.update(ended=True)
        _work.reset(token)
