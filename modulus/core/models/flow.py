# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

EXIT = "@exit"
DEFAULT_MAX_ROUNDS = 3


@dataclass
class RouteConfig:
    label: str
    to: str                          # a step name, or EXIT to end the flow
    when: str = ""                   # shown to the agent so it can pick this route
    contains: Optional[str] = None   # taken without asking the agent when the output contains this
    regex: Optional[str] = None      # ... or matches this

    @property
    def deterministic(self) -> bool:
        return bool(self.contains or self.regex)


@dataclass
class StepConfig:
    name: str
    agent: str
    next: List[str] = field(default_factory=list)            # unconditional: all of them run
    routes: List[RouteConfig] = field(default_factory=list)  # conditional: exactly one is taken
    params: Dict[str, Any] = field(default_factory=dict)


@dataclass
class FlowConfig:
    name: str
    description: str = ""
    start: List[str] = field(default_factory=list)  # empty: every step nothing points to
    max_rounds: int = DEFAULT_MAX_ROUNDS
    steps: Dict[str, StepConfig] = field(default_factory=dict)
    params: Dict[str, Any] = field(default_factory=dict)
