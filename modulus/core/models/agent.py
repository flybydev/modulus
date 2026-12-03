# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from dataclasses import dataclass, field
from typing import Dict, List, Any


@dataclass
class AgentConfig:
    name: str
    llm: str
    prompt: str = ""
    tools: List[str] = field(default_factory=list)
    memory: List[str] = field(default_factory=list)
    description: str = ""
    params: Dict[str, Any] = field(default_factory=dict)
