from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from modulus.core.resources.llm.llm import LLM
from modulus.core.resources.llm.messages import Message, ToolCall, ToolResult
from modulus.core.resources.tool import Tool, ToolArgumentError

DEFAULT_MAX_ITER = 5


@dataclass
class ToolCallRecord:
    """What happened when the agent called a tool (for intermediate output / debugging)."""
    name: str
    arguments: Optional[Dict[str, Any]]
    result: str
    is_error: bool


class Agent:
    def __init__(self, name: str, llm: LLM, prompt: str = None, tools: Dict[str, Tool] = None,
                 max_iter: int = DEFAULT_MAX_ITER):
        self.name = name
        self.llm = llm
        self.prompt = prompt
        self.tools = tools or {}
        # Max number of model turns that may request tools before the agent must answer
        self.max_iter = max_iter
        self.last_tool_calls: List[ToolCallRecord] = []

    def _system_prompt(self, injected_prompt: Optional[str]) -> Optional[str]:
        parts = [p for p in (self.prompt, injected_prompt) if p]
        return "\n\n".join(parts) if parts else None

    def _run_tool(self, call: ToolCall) -> ToolResult:
        tool = self.tools.get(call.name)

        if tool is None:
            content = f"Error: unknown tool '{call.name}'. Available tools: {', '.join(self.tools) or 'none'}"
            return ToolResult(call.id, call.name, content, is_error=True)

        if call.arguments is None:
            content = f"Error: arguments were not valid JSON: {call.raw_arguments!r}"
            return ToolResult(call.id, call.name, content, is_error=True)

        try:
            return ToolResult(call.id, call.name, tool.call(call.arguments))
        except ToolArgumentError as e:
            return ToolResult(call.id, call.name, f"Error: invalid arguments: {e}", is_error=True)
        except Exception as e:
            # Report tool failures to the model so it can recover, rather than crashing the task
            return ToolResult(call.id, call.name, f"Error: {type(e).__name__}: {e}", is_error=True)

    def message(self, input_text: str, injected_prompt: str = None) -> str:
        system = self._system_prompt(injected_prompt)
        tool_specs = [tool.spec() for tool in self.tools.values()]
        messages: List[Message] = [Message(role="user", content=input_text)]
        self.last_tool_calls = []

        # Up to max_iter rounds of tool use, then one final turn without tools to force an answer
        for _ in range(self.max_iter):
            response = self.llm.chat(messages, system=system, tools=tool_specs or None)
            messages.append(response.to_message())

            if not response.tool_calls:
                return response.text

            results = [self._run_tool(call) for call in response.tool_calls]
            for call, result in zip(response.tool_calls, results):
                self.last_tool_calls.append(ToolCallRecord(call.name, call.arguments, result.content, result.is_error))
            messages.append(Message(role="tool", tool_results=results))

        # Out of tool budget: tools stay defined (providers require it when history contains tool
        # calls), but we tell the model to stop calling them and ignore any further calls.
        messages.append(Message(role="user", content=(
            "You have reached the tool call limit. Do not call any more tools; "
            "answer now using the information you have."
        )))
        response = self.llm.chat(messages, system=system, tools=tool_specs or None)
        return response.text or f"[{self.name} stopped after {self.max_iter} rounds of tool calls without answering]"
