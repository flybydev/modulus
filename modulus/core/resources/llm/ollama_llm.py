# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
import threading
import uuid
from typing import Any

from modulus.core.resources.llm.llm import LLM
from modulus.core.resources.llm.messages import LLMResponse, Message, ToolCall
from modulus.core.resources.provider.ollama_provider import OllamaProvider
from modulus.core.resources.tool import ToolSpec

# Keys from the [llm.<name>] block that Ollama accepts as model options
OPTION_KEYS = {
    "temperature", "top_p", "top_k", "min_p", "num_ctx", "seed", "stop",
    "repeat_penalty", "repeat_last_n", "presence_penalty", "frequency_penalty",
}


class OllamaLLM(LLM):
    def __init__(self, provider: OllamaProvider, model: str, params: dict = {}):
        super().__init__(provider, model, params)
        self.model = model
        self.provider = provider
        self.params = params

    def get_model(self):
        return self.model

    def context_window(self) -> int | None:
        num_ctx = self.params.get("num_ctx")
        return int(num_ctx) if isinstance(num_ctx, int) and not isinstance(num_ctx, bool) else None

    def build_options(self) -> dict:
        options = {k: v for k, v in self.params.items() if k in OPTION_KEYS and v is not None}

        # Ollama calls max_tokens "num_predict"
        if self.params.get("max_tokens") is not None:
            options["num_predict"] = self.params["max_tokens"]

        return options

    @staticmethod
    def _to_messages(messages: list[Message], system: str | None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if system:
            out.append({"role": "system", "content": system})

        for msg in messages:
            if msg.role == "user":
                entry: dict[str, Any] = {"role": "user", "content": msg.content}
                if msg.images:
                    entry["images"] = [i.base64() for i in msg.images]
                out.append(entry)
            elif msg.role == "assistant":
                entry = {"role": "assistant", "content": msg.content}
                if msg.tool_calls:
                    entry["tool_calls"] = [
                        {"function": {"name": c.name, "arguments": c.arguments or {}}} for c in msg.tool_calls
                    ]
                out.append(entry)
            elif msg.role == "tool":
                # Ollama has no call ids; results are matched by order and tool name
                for r in msg.tool_results:
                    entry = {"role": "tool", "content": r.content, "tool_name": r.name}
                    if r.images:
                        entry["images"] = [i.base64() for i in r.images]
                    out.append(entry)
        return out

    @staticmethod
    def _to_tools(tools: list[ToolSpec]) -> list[dict[str, Any]]:
        return [
            {"type": "function",
             "function": {"name": t.name, "description": t.description, "parameters": t.parameters}}
            for t in tools
        ]

    def chat(self, messages: list[Message], system: str | None = None,
             tools: list[ToolSpec] | None = None, on_delta=None, timeout=None, cancel=None) -> LLMResponse:
        request = dict(
            model=self.model,
            messages=self._to_messages(self.without_unsupported_images(messages), system),
            tools=self._to_tools(tools) if tools else None,
            options=self.build_options(),
            keep_alive=self.params.get("keep_alive"),
            # For reasoning models (qwen3, deepseek-r1, ...): false skips the hidden reasoning step
            think=self.params.get("think"),
        )
        # A request that can be stopped gets a client of its own, so closing it aborts just this request,
        # also while it waits in Ollama's queue (when no token arrives that could notice the stop)
        client = self.provider.get_client(timeout, own=cancel is not None)
        done = threading.Event()
        if cancel is not None:
            def watch():
                while not done.wait(0.1):
                    if cancel.is_set():
                        client._client.close()
                        return
            threading.Thread(target=watch, daemon=True).start()
        try:
            return self._chat(client, request, on_delta)
        finally:
            done.set()
            if cancel is not None:
                client._client.close()

    def _chat(self, client, request, on_delta) -> LLMResponse:
        if on_delta is None:
            response = client.chat(**request)
            thinking, content = response.message.thinking or "", response.message.content or ""
            raw_calls, done_reason = response.message.tool_calls or [], response.done_reason
            usage = (response.prompt_eval_count, response.eval_count)
        else:
            # Streamed so the thinking and the reply can be shown as they're written
            thinking, content, raw_calls, done_reason, usage = "", "", [], None, (None, None)
            stream = client.chat(**request, stream=True)
            try:
                for chunk in stream:
                    message = chunk.message
                    if message.thinking:
                        thinking += message.thinking
                        on_delta("thinking", message.thinking)
                    if message.content:
                        content += message.content
                        on_delta("text", message.content)
                    raw_calls += message.tool_calls or []
                    done_reason = chunk.done_reason or done_reason
                    if chunk.done:
                        usage = (chunk.prompt_eval_count, chunk.eval_count)
            finally:
                # Close the connection now, not whenever the generator is collected: when on_delta
                # raises (the request was stopped), Ollama stops generating only once it's closed
                stream.close()

        tool_calls = []
        for call in raw_calls:
            arguments = call.function.arguments
            raw = None
            if isinstance(arguments, str):  # some models emit a JSON string instead of an object
                raw = arguments
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError:
                    arguments = None
            tool_calls.append(ToolCall(id=f"call_{uuid.uuid4().hex[:12]}", name=call.function.name,
                                       arguments=dict(arguments) if arguments is not None else None,
                                       raw_arguments=raw))

        if tool_calls:
            stop_reason = "tool_use"
        elif done_reason == "length":
            stop_reason = "max_tokens"
        else:
            stop_reason = "end_turn"

        return LLMResponse(text=content, tool_calls=tool_calls, stop_reason=stop_reason, thinking=thinking,
                           input_tokens=usage[0], output_tokens=usage[1])
