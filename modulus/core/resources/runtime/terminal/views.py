# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
What a task's transcript shows: the whole request, or one entry of the agents bar.

A task keeps one list of printed lines. Those an agent caused are `AgentLine`s, which say whose they are, and
choosing an agent filters that list. Lines made for an agent's own view only (what a background helper does, a
helper's full answer) are in the same list, marked `quiet`, and the whole request leaves them out.
"""

from __future__ import annotations

from collections.abc import Hashable, Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from rich.text import Text

from modulus.core.resources.runtime.terminal.formatting import ACCENT


@dataclass(frozen=True)
class AgentLine:
    """A printed line and the agents it belongs to: the one that caused it and those it works for (Running.path)."""

    renderable: Any
    agents: tuple[int, ...]
    quiet: bool = False

    def __rich__(self) -> Any:
        return self.renderable


def unwrap(item: Any) -> Any:
    return item.renderable if isinstance(item, AgentLine) else item


def is_quiet(item: Any) -> bool:
    return isinstance(item, AgentLine) and item.quiet


def whole(items: Iterable[Any]) -> list[Any]:
    """The whole request's transcript."""
    return [unwrap(i) for i in items if not is_quiet(i)]


def trim(items: list[Any], limit: int) -> set[int]:
    """
    Drop the oldest lines beyond `limit`, in place, and return the agents that lost some. Quiet lines have a limit
    of their own, so a busy background helper can't push the request's own transcript out.
    """
    if len(items) <= limit:
        return set()
    quiet = sum(map(is_quiet, items))
    over = {True: quiet - limit, False: len(items) - quiet - limit}
    if max(over.values()) <= 0:
        return set()
    kept: list[Any] = []
    cut: set[int] = set()
    for item in items:
        kind = is_quiet(item)
        if over[kind] > 0:
            over[kind] -= 1
            if isinstance(item, AgentLine):
                cut.update(item.agents)
        else:
            kept.append(item)
    items[:] = kept
    return cut


class View(Protocol):
    """
    What the transcript shows in place of the whole request while an entry of the bar is chosen. An entry that isn't
    an agent can bring lines of its own instead of filtering the task's; it's drawn again when its key changes.
    """

    @property
    def key(self) -> Hashable: ...

    def lines(self, transcript: list[Any]) -> list[Any]: ...

    def shows(self, item: Any) -> bool:
        """Whether a line printed while this is on screen belongs to it."""
        ...

    def heading(self, cut: set[int]) -> Text:
        """Whose view it is and how to leave it; `cut` has the agents whose earliest lines are gone."""
        ...


@dataclass(frozen=True)
class AgentView:
    """One agent's own transcript: what it and the agents it handed work to did."""

    id: int
    name: str
    helper: str | None = None
    finished: bool = False
    # Whether ↓ goes back to the whole request, rather than on to another agent
    last: bool = True
    # Whether shells or monitors come after the last agent
    background: bool = False

    @property
    def key(self) -> Hashable:
        return self.id

    def lines(self, transcript: list[Any]) -> list[Any]:
        return [unwrap(i) for i in transcript if self.shows(i)]

    def shows(self, item: Any) -> bool:
        return isinstance(item, AgentLine) and self.id in item.agents

    def heading(self, cut: set[int]) -> Text:
        line = Text.assemble("  ", (self.name, f"bold {ACCENT}"))
        line.append(f" ({self.helper})" if self.helper else "", style="dim")
        if self.finished:
            line.append(" · finished")
        back = "↓ next agent, then the whole request" if not self.last else \
            "↓ shells and monitors, then the whole request" if self.background and not self.finished else \
            "↓ back to the whole request"
        line.append(f" · {back}", style="dim")
        if self.id in cut:
            line.append(" · earlier lines are missing", style="yellow")
        return line
