# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from __future__ import annotations

import contextvars
import queue
import threading
import uuid

from modulus.core.resources.llm.llm import LLM
from modulus.core.resources.llm.messages import LLMResponse, Message, ToolCall
from modulus.core.resources.provider.gemini_provider import GeminiProvider, types
from modulus.core.resources.tool import ToolSpec

# Seconds to wait for the first part of a reply before sending the request again (`stall_timeout`; 0
# turns it off). Replies stream with their thinking, so a working request starts sending within seconds;
# Gemini models sometimes sit silent for a minute or more, and a fresh request usually answers in seconds.
# It's watched here, not through the SDK's timeout, which Google applies as a deadline for the whole
# reply (X-Server-Timeout) and would cut long replies off
STALL_TIMEOUT = 15
# Times a request that stalled before sending anything is sent again
STALL_RETRIES = 2
# Times a reply cut short (finish reason CONTINUATION) is carried on
CONTINUATIONS = 3
# Thinking levels Gemini takes; `effort` with one of these sets it
GEMINI_LEVELS = ("minimal", "low", "medium", "high", "xhigh")
# Gemini leaves call ids out; ids we make up start with this and aren't sent back
LOCAL_ID_PREFIX = "gemini_"
# Accepted in place of a thought signature for calls Gemini didn't make in this conversation
# (turns rebuilt from history), which Gemini 3 would otherwise reject
SKIP_SIGNATURE = b"skip_thought_signature_validator"


CARRY_ON = "Carry on."


class _Stalled(Exception):
    """No part of the reply arrived within the stall timeout."""


_END = object()


class GeminiLLM(LLM):
    def __init__(self, provider: GeminiProvider, model: str, params: dict = {}):
        super().__init__(provider, model, params)
        self.model = model
        self.provider = provider
        self.params = params

    def get_model(self):
        return self.model

    @staticmethod
    def _to_contents(messages: list[Message]) -> list[types.Content]:
        """Translate neutral messages into Gemini contents."""
        out: list[types.Content] = []
        for msg in messages:
            if msg.role == "user":
                parts = [types.Part(inline_data=types.Blob(mime_type=i.media_type, data=i.data))
                         for i in msg.images] + [types.Part(text=msg.content)]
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
                        # Images go inside the function's response: a separate part would mix with the results
                        parts=[types.FunctionResponsePart(inline_data=types.FunctionResponseBlob(
                            mime_type=i.media_type, data=i.data)) for i in r.images] if r.images else None,
                    ))
                    for r in msg.tool_results
                ]
                role = "user"
            else:
                continue
            if not parts:
                continue
            # Back-to-back turns with the same role become one, except that function results stay in a turn
            # of their own: Gemini refuses a turn mixing them with text (with "Requests ending with a model
            # turn are not supported"), as when the agent adds a note right after a round of results
            def results(parts_):
                return any(p.function_response for p in parts_)
            if out and out[-1].role == role and results(out[-1].parts) == results(parts):
                out[-1] = types.Content(role=role, parts=list(out[-1].parts or []) + parts)
            else:
                out.append(types.Content(role=role, parts=parts))
        # Gemini refuses a request that ends with a model turn ("Requests ending with a model turn are not
        # supported"); whatever led here, ask it to carry on rather than fail the step
        if out and out[-1].role == "model":
            out.append(types.Content(role="user", parts=[types.Part(text=CARRY_ON)]))
        return out

    @staticmethod
    def _wire_id(call_id: str) -> str | None:
        return None if call_id.startswith(LOCAL_ID_PREFIX) else call_id

    @staticmethod
    def _to_tools(tools: list[ToolSpec]) -> list[types.Tool]:
        return [types.Tool(function_declarations=[
            types.FunctionDeclaration(name=t.name, description=t.description, parameters_json_schema=t.parameters)
            for t in tools
        ])]

    def build_config(self, system: str | None, tools: list[ToolSpec] | None, stream: bool,
                     timeout: float | None) -> types.GenerateContentConfig:
        thinking = {k: self.params[k] for k in ("thinking_level", "thinking_budget") if self.params.get(k) is not None}
        # `effort` (the name every adapter takes) is Gemini's thinking level, unless that's set itself
        if "thinking_level" not in thinking and self.params.get("effort") in GEMINI_LEVELS:
            thinking["thinking_level"] = self.params["effort"]
        # The thinking streams too: to show it as it's written, and so a working request is never silent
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
            # The SDK would carry on a reply cut short (finish reason CONTINUATION) by sending a request that
            # ends with the model's turn, which Vertex refuses ("Requests ending with a model turn"); chat()
            # carries it on itself, with a user turn after it
            automatic_continuation=False,
            # HttpOptions.timeout is in milliseconds; Google treats it as a deadline for the whole reply
            http_options=types.HttpOptions(timeout=int(timeout * 1000)) if timeout is not None else None,
        )

    def chat(self, messages: list[Message], system: str | None = None,
             tools: list[ToolSpec] | None = None, on_delta=None, timeout=None) -> LLMResponse:
        request = dict(model=self.model, contents=self._to_contents(self.without_unsupported_images(messages)),
                       config=self.build_config(system, tools, on_delta is not None, timeout))
        response = self._attempts(request, on_delta)
        # A reply cut short to be carried on: ask for the rest, and put the pieces together
        for _ in range(CONTINUATIONS):
            if response.stop_reason != "continuation" or response.tool_calls:
                break
            contents = list(request["contents"]) + [
                types.Content(role="model", parts=[types.Part(text=response.text or " ")]),
                types.Content(role="user", parts=[types.Part(text=CARRY_ON)])]
            more = self._attempts({**request, "contents": contents}, on_delta)
            more.text = response.text + more.text
            more.thinking = "\n\n".join(t for t in (response.thinking, more.thinking) if t)
            more.input_tokens = (response.input_tokens or 0) + (more.input_tokens or 0)
            more.output_tokens = (response.output_tokens or 0) + (more.output_tokens or 0)
            more.cached_input_tokens = (response.cached_input_tokens or 0) + (more.cached_input_tokens or 0)
            response = more
        return response

    def _attempts(self, request, on_delta) -> LLMResponse:
        stall = float(self.params.get("stall_timeout", STALL_TIMEOUT) or 0)
        for attempt in range(STALL_RETRIES + 1):
            try:
                # The last attempt waits as long as it takes: a reply that's slow to start isn't always stalled
                return self._chat(request, on_delta, stall if attempt < STALL_RETRIES else 0)
            except _Stalled:
                continue
        raise RuntimeError("unreachable")

    def _chat(self, request, on_delta, stall: float) -> LLMResponse:
        models = self.provider.get_client().models
        thinking, text, tool_calls = "", "", []
        finish_reason, usage = None, None
        # Always streamed, read in a thread so a reply that doesn't start within `stall` seconds can be
        # given up on (the thread is left to finish, or fail, on its own)
        chunks: queue.Queue = queue.Queue()
        abandon = threading.Event()

        def read():
            stream = None
            try:
                stream = models.generate_content_stream(**request)
                for chunk in stream:
                    chunks.put(chunk)
                    if abandon.is_set():
                        break
                chunks.put(_END)
            except BaseException as e:
                chunks.put(e)
            finally:
                # Closing the connection stops Gemini generating, also when the caller stopped the request
                if stream is not None and hasattr(stream, "close"):
                    stream.close()

        threading.Thread(target=contextvars.copy_context().run, args=(read,), daemon=True).start()

        def receive():
            first = True
            while True:
                try:
                    item = chunks.get(timeout=stall if first and stall else None)
                except queue.Empty:
                    abandon.set()
                    raise _Stalled()
                first = False
                if item is _END:
                    return
                if isinstance(item, BaseException):
                    raise item
                yield item

        try:
            for chunk in receive():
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
            # When on_delta raised (the request was stopped), the reading thread closes the connection
            abandon.set()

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
