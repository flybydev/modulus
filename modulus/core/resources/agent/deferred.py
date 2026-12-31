# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tools on demand. An agent's `deferred_tools` setting names tools that aren't sent with every model call
(their definitions are most of a large prompt). The agent gets one small `load_tools` tool instead; once a
tool is loaded it stays available for the rest of the request, after the always-sent ones, so the
provider's cached prefix holds until a load happens.

Some models take no new tools during a request (LLM.tools_fixed_per_request: Claude Code starts with its list). There
load_tools answers with the definitions, and the model uses a loaded tool through `call_tool`, one small tool that's
there from the start. The agent loop turns such a call into the tool's own as it arrives (`unwrapped`), so approvals,
hooks, traces and a flow's conditions only ever see the real tool.
"""
import json
from typing import Any

from modulus.core.resources.llm.messages import ToolCall
from modulus.core.resources.tool import PURPOSE, Tool, ToolSpec

TOOL_NAME = "load_tools"
CALL_TOOL = "call_tool"
CALL_SPEC = ToolSpec(
    name=CALL_TOOL,
    description="Use a tool you loaded with load_tools: its name, and its arguments as its definition says.",
    parameters={
        "type": "object",
        "properties": {"name": {"type": "string", "description": "The loaded tool's name"},
                       "arguments": {"type": "object", "description": "That tool's own arguments"}},
        "required": ["name", "arguments"],
    },
)


def unwrapped(call: ToolCall) -> ToolCall:
    """The call a `call_tool` call stands for; any other call as it is."""
    if call.name != CALL_TOOL or not isinstance(call.arguments, dict) or not isinstance(call.arguments.get("name"), str):
        return call
    own = call.arguments.get("arguments")
    if isinstance(own, str):
        try:
            own = json.loads(own)
        except ValueError:
            return ToolCall(call.id, call.arguments["name"], None, own, call.signature)
    if not isinstance(own, dict):
        # Models leave it out for a tool that takes nothing. Anything else is told apart by the tool's own check
        own = {} if own is None else {"arguments": own}
    if PURPOSE in call.arguments and PURPOSE not in own:
        own = {**own, PURPOSE: call.arguments[PURPOSE]}
    return ToolCall(call.id, call.arguments["name"], own, call.raw_arguments, call.signature)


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
        from modulus.core.resources.agent.request import running_agent
        names = arguments["names"]
        unknown = [name for name in names if name not in self.deferred]
        if unknown:
            raise ValueError(f"unknown tools: {', '.join(unknown)}. Tools you can load: {', '.join(self.deferred)}")
        agent = running_agent()
        if agent is None:
            raise RuntimeError("load_tools can only be used while an agent is running a request")
        agent.load_tools(names)
        if not agent.tools_fixed:
            return "Loaded: " + ", ".join(names)
        definitions = [json.dumps({"name": spec.name, "description": spec.description, "parameters": spec.parameters},
                                  ensure_ascii=False) for spec in (self.deferred[name].spec() for name in names)]
        return f"Loaded. Use them with {CALL_TOOL}(name, arguments):\n" + "\n".join(definitions)
