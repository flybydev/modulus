# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from dataclasses import dataclass, field
from typing import Any

EXIT = "@exit"
DEFAULT_MAX_ROUNDS = 3
# A step's `type` when it runs an agent; any other type is a node type (see modulus.core.nodes)
AGENT_STEP = "agent"
# A step's `type` when it runs another flow of the project, as if it were one step
FLOW_STEP = "flow"


@dataclass
class ConditionConfig:
    """
    A test on a step's output. Every key given must hold:

        contains = "CLAIM"                      the output contains this (any case)
        regex = "^ok\\b"                        the output matches this (any case)
        json = "risk", op = ">", value = 0.8    a field of the output, read as JSON
        function = "functions/checks.urgent"    a Python function returns something truthy
        tool = "hand_over"                      the step's agent called this tool, and the call succeeded: unlike the
                                                answer's text, a model can't write that
        not = true                              flips the result
    """
    contains: str | None = None
    regex: str | None = None
    json: str | None = None
    op: str | None = None
    value: Any = None
    function: str | None = None
    tool: str | None = None
    negate: bool = False

    def describe(self) -> str:
        parts = []
        if self.contains is not None:
            parts.append(f'contains "{self.contains}"')
        if self.regex is not None:
            parts.append(f"matches /{self.regex}/")
        if self.json is not None:
            op = self.op or ("==" if self.value is not None else "exists")
            parts.append(f"{self.json} {op}" + (f" {self.value!r}" if op != "exists" else ""))
        if self.function is not None:
            parts.append(f"{self.function}()")
        if self.tool is not None:
            parts.append(f"called {self.tool}")
        text = " and ".join(parts) or "always"
        return f"not ({text})" if self.negate else text


@dataclass
class EdgeConfig:
    """One entry of a step's `next`: a step it passes its output to, always, if a condition holds, or otherwise."""
    to: str
    condition: ConditionConfig | None = None
    otherwise: bool = False   # `else = true`: taken when none of the step's conditional edges are

    @property
    def conditional(self) -> bool:
        return self.condition is not None


@dataclass
class RouteConfig:
    label: str
    to: str                          # a step name, or EXIT to end the flow
    when: str = ""                   # shown to the agent so it can pick this route
    contains: str | None = None   # taken without asking the agent when the output contains this
    regex: str | None = None      # ... or matches this
    condition: ConditionConfig | None = None   # ... or passes this (`if = {...}`)

    def __post_init__(self):
        if self.condition is None and (self.contains or self.regex):
            self.condition = ConditionConfig(contains=self.contains or None, regex=self.regex or None)

    @property
    def deterministic(self) -> bool:
        return self.condition is not None


def clean_title(title: Any) -> str | None:
    """A display name from a project's file on one line, without control characters. None when it isn't text."""
    if not isinstance(title, str):
        return None
    return " ".join("".join(c if c.isprintable() else " " for c in title).split())


@dataclass
class StepConfig:
    name: str
    agent: str = ""                                          # the agent a step of type "agent" runs
    flow: str = ""                                           # the flow a step of type "flow" runs
    next: list[str | EdgeConfig] = field(default_factory=list)   # all whose condition holds run
    routes: list[RouteConfig] = field(default_factory=list)  # exactly one is taken
    params: dict[str, Any] = field(default_factory=dict)     # a node type's settings
    type: str = AGENT_STEP
    # When the step fails: try again `retries` times (waiting retry_delay seconds, doubling each
    # time), then pass the error to `on_error` (a step, or EXIT to end the flow with it as the answer)
    retries: int = 0
    retry_delay: float = 1.0
    timeout: float | None = None
    on_error: str | None = None
    lock: str | None = None
    lock_ttl: float = 600.0
    # "none": in a flow with isolation = "worktree", this step only reads, so it doesn't need the worktree
    isolation: str | None = None

    def __post_init__(self):
        self.next = [EdgeConfig(e) if isinstance(e, str) else e for e in self.next]

    @property
    def is_agent(self) -> bool:
        return self.type == AGENT_STEP

    @property
    def is_flow(self) -> bool:
        return self.type == FLOW_STEP

    @property
    def title(self) -> str | None:
        """
        The name people see for a step that runs an agent or a flow, None without one. "" is for a flow step that isn't
        shown itself, only what runs in it. Other node types may have a `title` setting of their own.
        """
        title = clean_title(self.params.get("title")) if self.is_agent or self.is_flow else None
        return title if title or self.is_flow else None


@dataclass
class FlowConfig:
    name: str
    description: str = ""
    start: list[str] = field(default_factory=list)  # empty: every step nothing points to
    max_rounds: int = DEFAULT_MAX_ROUNDS
    # Where a loop cut off by max_rounds goes, instead of ending the flow with whatever came last
    on_max_rounds: str | None = None
    isolation: str | None = None                  # "worktree": run the flow in its own git branch/worktree
    steps: dict[str, StepConfig] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
