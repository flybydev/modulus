# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import itertools
from dataclasses import dataclass, field

_ids = itertools.count(1)


def chain_name(chain: "list[Running]") -> str:
    """The names people see for a chain of work, outermost first."""
    inner = [s.label for n, s in enumerate(chain) if not (n and s.repeats)]
    return " › ".join(name for name in inner if name)


@dataclass
class Running:
    """A step that's running, and what it's doing now."""
    flow: str
    step: str
    name: str
    is_agent: bool
    depth: int
    started: float
    # A flow's plumbing (a function, template or reply node), left out of the chat unless it fails
    hidden: bool = False
    # The flow this step runs, if it runs one
    subflow: str | None = None
    # An agent tool's call: its id, which tells it from another call of the same tool, and whether its caller
    # carries on meanwhile
    helper: str | None = None
    background: bool = False
    tool: str | None = None
    tool_args: str = ""
    tool_started: float | None = None
    # Why it made its latest tool call, in the model's words (kept while the model works out what's next)
    purpose: str = ""
    # The step of its own plan it's on, when a tool reports one (report_current_step)
    current_step: str = ""
    # When the model call under way began, or the last tool call ended
    model_started: float | None = None
    log: str | None = None
    thinking: str = ""
    think_started: float | None = None
    think_secs: float | None = None
    text: str = ""
    turn: int = 0
    max_turns: int = 0
    context_used: int = 0
    output_tokens: int = 0
    # Dollars its own model calls cost (agents it hands tasks to count under their own steps)
    cost: float = 0.0
    # Its number, which no other step of this process has, and the step it runs under (a helper's caller, the flow
    # step that runs its flow)
    id: int = field(default_factory=lambda: next(_ids))
    parent: "Running | None" = None
    # When it finished, for one that's still looked at
    ended: float | None = None
    # The name the project gives it for people, None without one; "" for a flow step that isn't shown itself
    title: str | None = None

    @property
    def label(self) -> str:
        """What people see it called. "" when it's what it runs in, or what runs in it, that they know."""
        if self.title is not None:
            return self.title
        # The plumbing of a flow that has a name for people is that flow at work
        return "" if self.hidden and self.parent is not None and self.parent.title is not None else self.name

    @property
    def repeats(self) -> bool:
        """Whether it's called what the flow step around it is, so one name says both."""
        around = self.parent
        return (around is not None and not around.is_agent and bool(self.label) and self.label == around.label
                and (self.title is not None or around.title is not None))

    @property
    def shown_name(self) -> str:
        """
        Its name after the flow steps it runs in, `fixing › fixer`, so it's clear which part of a flow is at work. The
        chat's own step (depth 0) is left out: it's the same for every request.
        """
        chain: list[Running] = [self]
        step = self.parent
        while step is not None and not step.is_agent and step.depth > 0:
            chain.insert(0, step)
            step = step.parent
        return chain_name(chain)

    @property
    def path(self) -> tuple[int, ...]:
        """The ids of the steps it runs under, outermost first, and its own."""
        return (*(self.parent.path if self.parent is not None else ()), self.id)
