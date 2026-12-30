# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import hashlib
import json
from typing import Any

from modulus.core.resources.llm.llm import LLM
from modulus.core.resources.llm.messages import LLMResponse, Message, ToolCall, split_system
from modulus.core.resources.provider.anthropic_provider import AnthropicProvider
from modulus.core.resources.tool import ToolSpec

SAMPLING_PARAMS = ("temperature", "top_p", "top_k")
DEFAULT_MAX_TOKENS = 16000
# Models whose refusals the API can retry on another model itself (`fallbacks: "default"`)
FALLBACK_MODELS = ("claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5")
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Blocks from before a mid-reply fallback that aren't sent back (the model that took over never saw them)
BEFORE_FALLBACK_DROPPED = ("thinking", "redacted_thinking", "tool_use", "server_tool_use")
THINKING_BLOCKS = ("thinking", "redacted_thinking")


class AnthropicLLM(LLM):
    """
    Claude through the Messages API.

    - Prompt caching is on (the 5-minute cache). The request is ordered tools (sorted by name), the
      system prompt's unchanging part, a cache breakpoint, the system prompt's per-request part, then
      the conversation, so a later request reads the tools and unchanging text from the cache even when
      the per-request part differs. Each request also marks its own end as cacheable, so the next
      request in a tool loop reads everything before it.
    - Thinking is adaptive. When someone watches (on_delta), the reply streams with a summary of the
      thinking; `thinking = "off"` sends no thinking setting (for models that don't take adaptive).
      `effort` ("low" ... "max") sets how hard it thinks.
    - An assistant turn goes back to the API exactly as it came (Message.raw), thinking blocks included,
      as the API requires within a request. Some models (Opus 5.6) bind a thinking block to the tools
      and system prompt it was written with and reject it once they change (a tool loaded with
      load_tools, a new per-request system part), so each turn records a key of those (raw["prefix"])
      and its thinking blocks are left out when the request's key differs.
    - On models that support it, a refusal is retried server-side on the model Anthropic recommends for
      that kind of refusal (`fallbacks = "default"`, the default; `fallbacks = "off"` turns it off).
    """

    # The agent hands over the system prompt with its two parts marked (SYSTEM_BOUNDARY)
    caches_system_prefix = True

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
    def _prefix_key(request: dict[str, Any]) -> str:
        """A key of what thinking blocks are bound to besides the conversation: the tools and system text."""
        bound = {"tools": request.get("tools") or [],
                 "system": [b.get("text") for b in request.get("system") or []]}
        return hashlib.sha256(json.dumps(bound, sort_keys=True, default=str).encode()).hexdigest()[:32]

    @staticmethod
    def _to_messages(messages: list[Message], prefix: str | None = None) -> list[dict[str, Any]]:
        """Translate neutral messages into Anthropic Messages API messages. An assistant turn made with
        another prefix (see _prefix_key) goes back without its thinking blocks."""
        out: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "user":
                if msg.images:
                    out.append({"role": "user", "content": [
                        {"type": "image", "source": {"type": "base64", "media_type": i.media_type,
                                                     "data": i.base64()}} for i in msg.images
                    ] + [{"type": "text", "text": msg.content}]})
                else:
                    out.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant":
                if msg.raw and msg.raw.get("provider") == "anthropic":
                    content = msg.raw["content"]
                    made_with = msg.raw.get("prefix")
                    if prefix and made_with and made_with != prefix:
                        content = [b for b in content if b.get("type") not in THINKING_BLOCKS] or content
                    out.append({"role": "assistant", "content": content})
                    continue
                blocks: list[dict[str, Any]] = []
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
                        {"type": "tool_result", "tool_use_id": r.tool_call_id, "is_error": r.is_error,
                         "content": r.content if not r.images else [{"type": "text", "text": r.content}] + [
                             {"type": "image", "source": {"type": "base64", "media_type": i.media_type,
                                                          "data": i.base64()}} for i in r.images]}
                        for r in msg.tool_results
                    ],
                })
        out = AnthropicLLM._merge_consecutive(out)
        # Current Claude models refuse a request that ends with an assistant turn (a prefill)
        if out and out[-1]["role"] == "assistant":
            out.append({"role": "user", "content": "Carry on."})
        return out

    @staticmethod
    def _merge_consecutive(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Combine back-to-back messages with the same role into one turn of content blocks."""
        def as_blocks(content):
            return [{"type": "text", "text": content}] if isinstance(content, str) else list(content)

        merged: list[dict[str, Any]] = []
        for m in messages:
            if merged and merged[-1]["role"] == m["role"]:
                merged[-1] = {"role": m["role"], "content": as_blocks(merged[-1]["content"]) + as_blocks(m["content"])}
            else:
                merged.append(m)
        return merged

    @staticmethod
    def _to_tools(tools: list[ToolSpec]) -> list[dict[str, Any]]:
        # A fixed order, so the tool definitions are the same bytes on every request
        return [{"name": t.name, "description": t.description, "input_schema": t.parameters}
                for t in sorted(tools, key=lambda t: t.name)]

    def _fallbacks(self) -> bool:
        setting = self.params.get("fallbacks", "default")
        return setting not in ("off", False) and self.model in FALLBACK_MODELS and \
            getattr(self.provider, "first_party", True)

    def build_request(self, messages: list[Message], system: str | None, tools: list[ToolSpec] | None,
                      stream: bool, timeout: float | None) -> dict[str, Any]:
        # An hour costs more to write than the usual 5 minutes, and pays off for an agent whose steps often take longer
        # than that (a long test run, a person's answer): a cache that ran out is written again whole
        cache = {"type": "ephemeral", **({"ttl": "1h"} if self.params.get("cache_ttl") == "1h" else {})}
        request: dict[str, Any] = dict(
            model=self.model,
            max_tokens=self.params.get("max_tokens") or DEFAULT_MAX_TOKENS,
            # The end of each request becomes a cache entry the next request in the loop reads from
            cache_control=cache,
        )
        if system:
            static, dynamic = split_system(system)
            blocks = [{"type": "text", "text": static, "cache_control": cache}] if static else []
            if dynamic:
                blocks.append({"type": "text", "text": dynamic})
            request["system"] = blocks
        if tools:
            request["tools"] = self._to_tools(tools)
        # Built after the tools and system prompt, which decide whether earlier thinking can go back
        request["messages"] = self._to_messages(self.without_unsupported_images(messages),
                                                self._prefix_key(request))
        if timeout is not None:
            request["timeout"] = timeout
        if self.params.get("thinking") not in ("off", False):
            # Summarized when someone watches, so the thinking can be shown as it's written
            request["thinking"] = {"type": "adaptive", **({"display": "summarized"} if stream else {})}
        if self.params.get("effort"):
            request["output_config"] = {"effort": self.params["effort"]}
        if self._fallbacks():
            request["betas"] = [FALLBACK_BETA]
            request["fallbacks"] = "default"
        return request

    def chat(self, messages: list[Message], system: str | None = None,
             tools: list[ToolSpec] | None = None, on_delta=None, timeout=None) -> LLMResponse:
        request = self.build_request(messages, system, tools, on_delta is not None, timeout)
        client = self.provider.get_client()
        api = client.beta.messages if "betas" in request else client.messages
        prefix = self._prefix_key(request)
        if on_delta is None:
            return self._with_prefix(self._read(api.create(**request)), prefix)
        # Leaving the `with` closes the connection, also when on_delta raises (the request was stopped)
        with api.stream(**request) as stream:
            for event in stream:
                if event.type == "content_block_delta":
                    if event.delta.type == "thinking_delta" and event.delta.thinking:
                        on_delta("thinking", event.delta.thinking)
                    elif event.delta.type == "text_delta" and event.delta.text:
                        on_delta("text", event.delta.text)
            return self._with_prefix(self._read(stream.get_final_message()), prefix)

    @staticmethod
    def _with_prefix(response: LLMResponse, prefix: str) -> LLMResponse:
        if isinstance(response.raw, dict):
            response.raw["prefix"] = prefix
        return response

    @staticmethod
    def _read(response) -> LLMResponse:
        content = list(response.content)
        # After a fallback mid-reply, what came before the switch is kept only as text
        last_fallback = max((i for i, b in enumerate(content) if b.type == "fallback"), default=None)
        if last_fallback is not None:
            content = [b for i, b in enumerate(content)
                       if i > last_fallback or b.type not in BEFORE_FALLBACK_DROPPED + ("fallback",)]

        text_parts, thinking_parts, tool_calls = [], [], []
        for block in content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "thinking" and getattr(block, "thinking", ""):
                thinking_parts.append(block.thinking)
            elif block.type == "tool_use":
                tool_calls.append(ToolCall(id=block.id, name=block.name,
                                           arguments=block.input if isinstance(block.input, dict) else None,
                                           raw_arguments=None))

        stop_reason = response.stop_reason
        text = "".join(text_parts)
        if stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None)
            text = text or f"[The model declined this request{f' ({category})' if category else ''}]"
            tool_calls = []
        elif stop_reason == "max_tokens" and tool_calls:
            # A tool call cut off by max_tokens may have incomplete arguments: don't run it
            tool_calls = []

        usage = getattr(response, "usage", None)
        cached = getattr(usage, "cache_read_input_tokens", None) or 0
        written = getattr(usage, "cache_creation_input_tokens", None) or 0
        uncached = getattr(usage, "input_tokens", None)
        # input_tokens is only the part not read from or written to the cache: the prompt is all three
        prompt = None if uncached is None else uncached + cached + written
        raw = {"provider": "anthropic",
               "content": [b.model_dump(mode="json", exclude_none=True) for b in content]}
        return LLMResponse(text=text, tool_calls=tool_calls, stop_reason=stop_reason, thinking="\n\n".join(thinking_parts),
                           input_tokens=prompt, output_tokens=getattr(usage, "output_tokens", None),
                           cached_input_tokens=cached, cache_write_tokens=written, raw=raw,
                           model=served if isinstance(served := getattr(response, "model", None), str) else None)
