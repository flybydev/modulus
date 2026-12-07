# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Union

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
        not = true                              flips the result
    """
    contains: Optional[str] = None
    regex: Optional[str] = None
    json: Optional[str] = None
    op: Optional[str] = None
    value: Any = None
    function: Optional[str] = None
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
        text = " and ".join(parts) or "always"
        return f"not ({text})" if self.negate else text


@dataclass
class EdgeConfig:
    """One entry of a step's `next`: a step it passes its output to, always, if a condition holds, or otherwise."""
    to: str
    condition: Optional[ConditionConfig] = None
    otherwise: bool = False   # `else = true`: taken when none of the step's conditional edges are

    @property
    def conditional(self) -> bool:
        return self.condition is not None


@dataclass
class RouteConfig:
    label: str
    to: str                          # a step name, or EXIT to end the flow
    when: str = ""                   # shown to the agent so it can pick this route
    contains: Optional[str] = None   # taken without asking the agent when the output contains this
    regex: Optional[str] = None      # ... or matches this
    condition: Optional[ConditionConfig] = None   # ... or passes this (`if = {...}`)

    def __post_init__(self):
        if self.condition is None and (self.contains or self.regex):
            self.condition = ConditionConfig(contains=self.contains or None, regex=self.regex or None)

    @property
    def deterministic(self) -> bool:
        return self.condition is not None


@dataclass
class StepConfig:
    name: str
    agent: str = ""                                          # the agent a step of type "agent" runs
    flow: str = ""                                           # the flow a step of type "flow" runs
    next: List[Union[str, EdgeConfig]] = field(default_factory=list)   # all whose condition holds run
    routes: List[RouteConfig] = field(default_factory=list)  # exactly one is taken
    params: Dict[str, Any] = field(default_factory=dict)     # a node type's settings
    type: str = AGENT_STEP
    # When the step fails: try again `retries` times (waiting retry_delay seconds, doubling each
    # time), then pass the error to `on_error` (a step, or EXIT to end the flow with it as the answer)
    retries: int = 0
    retry_delay: float = 1.0
    timeout: Optional[float] = None
    on_error: Optional[str] = None

    def __post_init__(self):
        self.next = [EdgeConfig(e) if isinstance(e, str) else e for e in self.next]

    @property
    def is_agent(self) -> bool:
        return self.type == AGENT_STEP

    @property
    def is_flow(self) -> bool:
        return self.type == FLOW_STEP


@dataclass
class FlowConfig:
    name: str
    description: str = ""
    start: List[str] = field(default_factory=list)  # empty: every step nothing points to
    max_rounds: int = DEFAULT_MAX_ROUNDS
    # Where a loop cut off by max_rounds goes, instead of ending the flow with whatever came last
    on_max_rounds: Optional[str] = None
    isolation: Optional[str] = None                  # "worktree": run the flow in its own git branch/worktree
    steps: Dict[str, StepConfig] = field(default_factory=dict)
    params: Dict[str, Any] = field(default_factory=dict)
