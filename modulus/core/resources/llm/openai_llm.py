# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
from typing import Any

from modulus.core.resources.llm.llm import LLM
from modulus.core.resources.llm.messages import LLMResponse, Message, ToolCall
from modulus.core.resources.provider.openai_provider import OpenAIProvider, openai
from modulus.core.resources.tool import ToolSpec


class OpenAILLM(LLM):
    def __init__(self, provider: OpenAIProvider, model: str, params: dict = {}):
        super().__init__(provider, model, params)
        self.model = model
        self.provider = provider
        self.params = params

    def get_model(self):
        return self.model

    @staticmethod
    def _to_input(messages: list[Message]) -> list[dict[str, Any]]:
        """Translate neutral messages into Responses API input items."""
        items: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "user":
                if msg.images:
                    items.append({"role": "user", "content": [{"type": "input_text", "text": msg.content}] + [
                        {"type": "input_image", "image_url": f"data:{i.media_type};base64,{i.base64()}"}
                        for i in msg.images]})
                else:
                    items.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant":
                if msg.content:
                    items.append({"role": "assistant", "content": msg.content})
                for call in msg.tool_calls:
                    items.append({
                        "type": "function_call",
                        "call_id": call.id,
                        "name": call.name,
                        "arguments": call.raw_arguments or json.dumps(call.arguments or {}),
                    })
            elif msg.role == "tool":
                for result in msg.tool_results:
                    items.append({
                        "type": "function_call_output",
                        "call_id": result.tool_call_id,
                        "output": result.content if not result.images else [{"type": "input_text", "text": result.content}] + [
                            {"type": "input_image", "image_url": f"data:{i.media_type};base64,{i.base64()}"}
                            for i in result.images],
                    })
        return items

    @staticmethod
    def _to_tools(tools: list[ToolSpec]) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "name": t.name,
                "description": t.description,
                "parameters": t.parameters,
                # Strict mode requires every property to be required; our schemas allow defaults
                "strict": False,
            }
            for t in tools
        ]

    def chat(self, messages: list[Message], system: str | None = None,
             tools: list[ToolSpec] | None = None, on_delta=None, timeout=None) -> LLMResponse:
        # Not streamed yet: on_delta is never called (see LLM.chat)
        response = self.provider.get_client().responses.create(
            timeout=timeout if timeout is not None else openai.NOT_GIVEN,
            input=self._to_input(self.without_unsupported_images(messages)),
            model=self.model,
            instructions=system or openai.NOT_GIVEN,
            tools=self._to_tools(tools) if tools else openai.NOT_GIVEN,
            # temperature=self.params.get('temperature', openai.NOT_GIVEN),
            max_output_tokens=self.params.get('max_tokens') or openai.NOT_GIVEN,
            top_p=self.params.get('top_p', openai.NOT_GIVEN),
        )

        tool_calls = []
        for item in response.output:
            if item.type != "function_call":
                continue
            try:
                arguments = json.loads(item.arguments) if item.arguments else {}
            except json.JSONDecodeError:
                arguments = None
            tool_calls.append(ToolCall(id=item.call_id, name=item.name, arguments=arguments,
                                       raw_arguments=item.arguments))

        if tool_calls:
            stop_reason = "tool_use"
        elif response.status == "incomplete" and response.incomplete_details and \
                response.incomplete_details.reason == "max_output_tokens":
            stop_reason = "max_tokens"
        else:
            stop_reason = "end_turn"

        usage = getattr(response, "usage", None)
        # input_tokens includes the part read from OpenAI's prompt cache, which costs less
        cached = getattr(getattr(usage, "input_tokens_details", None), "cached_tokens", None)
        return LLMResponse(text=response.output_text or "", tool_calls=tool_calls, stop_reason=stop_reason,
                           input_tokens=getattr(usage, "input_tokens", None), output_tokens=getattr(usage, "output_tokens", None),
                           cached_input_tokens=cached)
