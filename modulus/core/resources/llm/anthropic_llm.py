# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from typing import Any, Dict, List, Optional

from anthropic import NOT_GIVEN

from modulus.core.resources.provider import AnthropicProvider
from modulus.core.resources.llm import LLM
from modulus.core.resources.llm.messages import Message, LLMResponse, ToolCall
from modulus.core.resources.tool import ToolSpec

SAMPLING_PARAMS = ("temperature", "top_p", "top_k")


class AnthropicLLM(LLM):
    def __init__(self, provider: AnthropicProvider, model: str, params: dict = {}):
        super().__init__(provider, model, params)
        self.model = model
        self.provider = provider
        self.params = params

        # The Anthropic API (version 2026-10-21, sent by anthropic SDK 2.x) rejects sampling
        # parameters on every model, so they are not sent.
        ignored = [k for k in SAMPLING_PARAMS if self.params.get(k) is not None]
        if ignored:
            print(f"[modulus] warning: {', '.join(ignored)} ignored for Anthropic model {model}: "
                  f"the Anthropic API no longer accepts sampling parameters")

    def get_model(self):
        return self.model

    @staticmethod
    def _to_messages(messages: List[Message]) -> List[Dict[str, Any]]:
        """Translate neutral messages into Anthropic Messages API messages."""
        out: List[Dict[str, Any]] = []
        for msg in messages:
            if msg.role == "user":
                out.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant":
                blocks: List[Dict[str, Any]] = []
                if msg.content:
                    blocks.append({"type": "text", "text": msg.content})
                for call in msg.tool_calls:
                    blocks.append({"type": "tool_use", "id": call.id, "name": call.name,
                                   "input": call.arguments or {}})
                out.append({"role": "assistant", "content": blocks})
            elif msg.role == "tool":
                # All results for one assistant turn go back in a single user message
                out.append({
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": r.tool_call_id, "content": r.content,
                         "is_error": r.is_error}
                        for r in msg.tool_results
                    ],
                })
        return AnthropicLLM._merge_consecutive(out)

    @staticmethod
    def _merge_consecutive(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Combine back-to-back messages with the same role into one turn of content blocks."""
        def as_blocks(content):
            return [{"type": "text", "text": content}] if isinstance(content, str) else list(content)

        merged: List[Dict[str, Any]] = []
        for m in messages:
            if merged and merged[-1]["role"] == m["role"]:
                merged[-1] = {"role": m["role"], "content": as_blocks(merged[-1]["content"]) + as_blocks(m["content"])}
            else:
                merged.append(m)
        return merged

    @staticmethod
    def _to_tools(tools: List[ToolSpec]) -> List[Dict[str, Any]]:
        return [{"name": t.name, "description": t.description, "input_schema": t.parameters} for t in tools]

    def chat(self, messages: List[Message], system: Optional[str] = None,
             tools: Optional[List[ToolSpec]] = None, on_delta=None, timeout=None) -> LLMResponse:
        # Not streamed yet: on_delta is never called (see LLM.chat)
        max_tokens = self.params.get('max_tokens')
        if max_tokens is None:
            max_tokens = 1024

        response = self.provider.get_client().messages.create(
            timeout=timeout if timeout is not None else NOT_GIVEN,
            messages=self._to_messages(messages),
            system=system or NOT_GIVEN,
            tools=self._to_tools(tools) if tools else NOT_GIVEN,
            model=self.model,
            max_tokens=max_tokens,
        )

        text_parts = []
        tool_calls = []
        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                tool_calls.append(ToolCall(id=block.id, name=block.name,
                                           arguments=block.input if isinstance(block.input, dict) else None,
                                           raw_arguments=None))

        usage = getattr(response, "usage", None)
        return LLMResponse(text="".join(text_parts), tool_calls=tool_calls, stop_reason=response.stop_reason,
                           input_tokens=getattr(usage, "input_tokens", None), output_tokens=getattr(usage, "output_tokens", None))
