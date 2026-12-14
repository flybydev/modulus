# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tools on demand. An agent's `deferred_tools` setting names tools that aren't sent with every model call
(their definitions are most of a large prompt). The agent gets one small `load_tools` tool instead; once a
tool is loaded it stays available for the rest of the request, after the always-sent ones, so the
provider's cached prefix holds until a load happens.
"""
from typing import Any

from modulus.core.resources.tool import Tool, ToolSpec

TOOL_NAME = "load_tools"


def purpose(tool: Tool) -> str:
    """The first line of a tool's description."""
    lines = [line.strip() for line in tool.spec().description.splitlines() if line.strip()]
    return lines[0] if lines else "no description"


class LoadTools(Tool):
    def __init__(self, deferred: dict[str, Tool]):
        super().__init__(TOOL_NAME)
        self.deferred = deferred
        listing = "\n".join(f"- {name}: {purpose(tool)}" for name, tool in deferred.items())
        self._spec = ToolSpec(
            name=TOOL_NAME,
            description=("Make tools available that aren't loaded yet. A tool must be loaded before it can be "
                         "used, and stays available for the rest of the request. Tools you can load:\n" + listing),
            parameters={
                "type": "object",
                "properties": {"names": {"type": "array", "items": {"type": "string"},
                                         "description": "Names of the tools to load"}},
                "required": ["names"],
                "additionalProperties": False,
            },
        )

    def spec(self) -> ToolSpec:
        return self._spec

    def run(self, arguments: dict[str, Any]) -> str:
        from modulus.core.resources.agent.loop import running_agent
        names = arguments["names"]
        unknown = [name for name in names if name not in self.deferred]
        if unknown:
            raise ValueError(f"unknown tools: {', '.join(unknown)}. Tools you can load: {', '.join(self.deferred)}")
        agent = running_agent()
        if agent is None:
            raise RuntimeError("load_tools can only be used while an agent is running a request")
        agent.load_tools(names)
        return "Loaded: " + ", ".join(names)
