# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import uuid
from typing import Any, Dict, List, Optional

from google.genai import types

from modulus.core.resources.provider import GeminiProvider
from modulus.core.resources.llm import LLM
from modulus.core.resources.llm.messages import Message, LLMResponse, ToolCall
from modulus.core.resources.tool import ToolSpec

# Gemini leaves call ids out; ids we make up start with this and aren't sent back
LOCAL_ID_PREFIX = "gemini_"
# Accepted in place of a thought signature for calls Gemini didn't make in this conversation
# (turns rebuilt from history), which Gemini 3 would otherwise reject
SKIP_SIGNATURE = b"skip_thought_signature_validator"


class GeminiLLM(LLM):
    def __init__(self, provider: GeminiProvider, model: str, params: dict = {}):
        super().__init__(provider, model, params)
        self.model = model
        self.provider = provider
        self.params = params

    def get_model(self):
        return self.model

    @staticmethod
    def _to_contents(messages: List[Message]) -> List[types.Content]:
        """Translate neutral messages into Gemini contents."""
        out: List[types.Content] = []
        for msg in messages:
            if msg.role == "user":
                parts = [types.Part(text=msg.content)]
                role = "user"
            elif msg.role == "assistant":
                parts = [types.Part(text=msg.content)] if msg.content else []
                signed = any(c.signature for c in msg.tool_calls)
                for i, call in enumerate(msg.tool_calls):
                    signature = call.signature or (SKIP_SIGNATURE if i == 0 and not signed else None)
                    parts.append(types.Part(
                        function_call=types.FunctionCall(id=GeminiLLM._wire_id(call.id), name=call.name,
                                                         args=call.arguments or {}),
                        thought_signature=signature,
                    ))
                role = "model"
            elif msg.role == "tool":
                parts = [
                    types.Part(function_response=types.FunctionResponse(
                        id=GeminiLLM._wire_id(r.tool_call_id), name=r.name,
                        response={"error": r.content} if r.is_error else {"output": r.content},
                    ))
                    for r in msg.tool_results
                ]
                role = "user"
            else:
                continue
            if not parts:
                continue
            # Back-to-back turns with the same role become one
            if out and out[-1].role == role:
                out[-1] = types.Content(role=role, parts=list(out[-1].parts) + parts)
            else:
                out.append(types.Content(role=role, parts=parts))
        return out

    @staticmethod
    def _wire_id(call_id: str) -> Optional[str]:
        return None if call_id.startswith(LOCAL_ID_PREFIX) else call_id

    @staticmethod
    def _to_tools(tools: List[ToolSpec]) -> List[types.Tool]:
        return [types.Tool(function_declarations=[
            types.FunctionDeclaration(name=t.name, description=t.description, parameters_json_schema=t.parameters)
            for t in tools
        ])]

    def build_config(self, system: Optional[str], tools: Optional[List[ToolSpec]], stream: bool,
                     timeout: Optional[float]) -> types.GenerateContentConfig:
        thinking = {k: self.params[k] for k in ("thinking_level", "thinking_budget") if self.params.get(k) is not None}
        if stream:
            # Ask for the thinking too, so it can be shown as it's written
            thinking["include_thoughts"] = True
        stop = self.params.get("stop")
        return types.GenerateContentConfig(
            system_instruction=system or None,
            tools=self._to_tools(tools) if tools else None,
            max_output_tokens=self.params.get("max_tokens"),
            temperature=self.params.get("temperature"),
            top_p=self.params.get("top_p"),
            top_k=self.params.get("top_k"),
            seed=self.params.get("seed"),
            stop_sequences=[stop] if isinstance(stop, str) else stop,
            thinking_config=types.ThinkingConfig(**thinking) if thinking else None,
            # HttpOptions.timeout is in milliseconds
            http_options=types.HttpOptions(timeout=int(timeout * 1000)) if timeout is not None else None,
        )

    def chat(self, messages: List[Message], system: Optional[str] = None,
             tools: Optional[List[ToolSpec]] = None, on_delta=None, timeout=None) -> LLMResponse:
        models = self.provider.get_client().models
        request = dict(model=self.model, contents=self._to_contents(messages),
                       config=self.build_config(system, tools, on_delta is not None, timeout))

        thinking, text, tool_calls = "", "", []
        finish_reason, usage = None, None
        # A whole reply is handled as a stream of one chunk
        stream = models.generate_content_stream(**request) if on_delta else iter([models.generate_content(**request)])
        try:
            for chunk in stream:
                usage = chunk.usage_metadata or usage
                if not chunk.candidates:
                    continue
                candidate = chunk.candidates[0]
                finish_reason = candidate.finish_reason or finish_reason
                for part in (candidate.content.parts if candidate.content else None) or []:
                    if part.function_call:
                        call = part.function_call
                        tool_calls.append(ToolCall(id=call.id or f"{LOCAL_ID_PREFIX}{uuid.uuid4().hex[:12]}",
                                                   name=call.name, arguments=dict(call.args or {}),
                                                   signature=part.thought_signature))
                    elif part.text and part.thought:
                        thinking += part.text
                        if on_delta:
                            on_delta("thinking", part.text)
                    elif part.text:
                        text += part.text
                        if on_delta:
                            on_delta("text", part.text)
        finally:
            # Close the connection now: when on_delta raises (the request was stopped), Gemini stops
            # generating only once it's closed
            if hasattr(stream, "close"):
                stream.close()

        if tool_calls:
            stop_reason = "tool_use"
        elif finish_reason == types.FinishReason.MAX_TOKENS:
            stop_reason = "max_tokens"
        elif finish_reason in (None, types.FinishReason.STOP):
            stop_reason = "end_turn"
        else:
            # SAFETY, RECITATION, MALFORMED_FUNCTION_CALL, ...
            stop_reason = finish_reason.name.lower()

        output_tokens = None
        if usage is not None and usage.candidates_token_count is not None:
            output_tokens = usage.candidates_token_count + (usage.thoughts_token_count or 0)
        # prompt_token_count includes the part read from Gemini's (implicit) prompt cache
        return LLMResponse(text=text, tool_calls=tool_calls, stop_reason=stop_reason, thinking=thinking,
                           input_tokens=usage.prompt_token_count if usage is not None else None,
                           output_tokens=output_tokens,
                           cached_input_tokens=usage.cached_content_token_count if usage is not None else None)
