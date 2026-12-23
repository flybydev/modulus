# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import json
from typing import Any

from modulus.core.resources.llm.llm import LLM
from modulus.core.resources.llm.messages import LLMResponse, Message, ToolCall
from modulus.core.resources.provider.vllm_provider import VLLMProvider
from modulus.core.resources.tool import ToolSpec


def _parse_arguments(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return {}
    # strict=False: models put raw newlines and tabs inside strings (a file's content, say)
    try:
        parsed = json.loads(raw, strict=False)
    except json.JSONDecodeError:
        # vLLM's streaming tool parsers sometimes repeat the closing brace ('{"path": "a.py"}}'):
        # keep the first complete JSON object when what follows it is only stray braces
        try:
            parsed, end = json.JSONDecoder(strict=False).raw_decode(raw.strip())
        except json.JSONDecodeError:
            return None
        if raw.strip()[end:].strip(" \n\t}"):
            return None
    return parsed if isinstance(parsed, dict) else None


def _replay_arguments(call: ToolCall) -> str:
    """A tool call's arguments as sent back in history: vLLM's chat template rejects anything that isn't JSON."""
    if call.raw_arguments:
        try:
            json.loads(call.raw_arguments)
            return call.raw_arguments
        except json.JSONDecodeError:
            pass
    return json.dumps(call.arguments or {})


def _flag(value: Any) -> bool:
    """A setting that may come from [vars] as a string ("false", "0", "no", "off")."""
    if isinstance(value, str):
        return value.strip().lower() not in ("", "false", "0", "no", "off")
    return bool(value)


def _normalize_stop_reason(finish_reason: str | None, has_tool_calls: bool) -> str:
    if has_tool_calls or finish_reason == "tool_calls":
        return "tool_use"
    if finish_reason == "length":
        return "max_tokens"
    return "end_turn"


def _extract_usage(usage: Any) -> tuple[int | None, int | None, int | None]:
    if usage is None:
        return None, None, None
    input_tokens = getattr(usage, "prompt_tokens", None)
    output_tokens = getattr(usage, "completion_tokens", None)
    details = getattr(usage, "prompt_tokens_details", None)
    cached_tokens = getattr(details, "cached_tokens", None) if details is not None else None
    return input_tokens, output_tokens, cached_tokens


class VLLMLLM(LLM):
    def __init__(self, provider: VLLMProvider, model: str, params: dict | None = None):
        super().__init__(provider, model, params or {})
        self.model = model
        self.provider = provider
        self.params = params or {}

    def get_model(self):
        return self.model

    @staticmethod
    def _to_messages(messages: list[Message], system: str | None = None) -> list[dict[str, Any]]:
        """Translate neutral messages into OpenAI Chat Completions messages."""
        items: list[dict[str, Any]] = []
        if system:
            items.append({"role": "system", "content": system})
        for msg in messages:
            if msg.role == "user":
                if msg.images:
                    items.append({"role": "user", "content": [{"type": "text", "text": msg.content}] + [
                        {"type": "image_url", "image_url": {"url": f"data:{i.media_type};base64,{i.base64()}"}}
                        for i in msg.images]})
                else:
                    items.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant":
                entry: dict[str, Any] = {"role": "assistant", "content": msg.content or None}
                if msg.tool_calls:
                    entry["tool_calls"] = [
                        {
                            "id": call.id,
                            "type": "function",
                            "function": {
                                "name": call.name,
                                "arguments": _replay_arguments(call),
                            },
                        }
                        for call in msg.tool_calls
                    ]
                items.append(entry)
            elif msg.role == "tool":
                for result in msg.tool_results:
                    items.append({
                        "role": "tool",
                        "tool_call_id": result.tool_call_id,
                        "content": result.content,
                    })
                # Chat Completions takes only text in a tool message, so a tool's images follow the results
                # in a user turn that says which call they came from
                shown = [r for r in msg.tool_results if r.images]
                if shown:
                    parts: list[dict[str, Any]] = []
                    for result in shown:
                        parts.append({"type": "text", "text": f"Images from tool call {result.tool_call_id}:"})
                        parts += [{"type": "image_url",
                                   "image_url": {"url": f"data:{img.media_type};base64,{img.base64()}"}}
                                  for img in result.images]
                    items.append({"role": "user", "content": parts})
        return items

    @staticmethod
    def _to_tools(tools: list[ToolSpec]) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in tools
        ]

    def _build_kwargs(
        self,
        messages: list[Message],
        system: str | None,
        tools: list[ToolSpec] | None,
        timeout: float | None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": self._to_messages(self.without_unsupported_images(messages), system),
        }
        if tools:
            kwargs["tools"] = self._to_tools(tools)
        if timeout is not None:
            kwargs["timeout"] = timeout
        for key in ("temperature", "max_tokens", "top_p", "seed", "stop"):
            if key in self.params and self.params[key] is not None:
                kwargs[key] = self.params[key]
        extra_body = dict(self.params["extra_body"]) if self.params.get("extra_body") is not None else {}
        thinking = self.params.get("thinking")
        if thinking is not None:
            enable_thinking: bool | None = _flag(thinking)
        elif self.params.get("effort") in ("low", "none"):
            enable_thinking = False
        else:
            enable_thinking = None

        if enable_thinking is not None:
            chat_template_kwargs = dict(extra_body.get("chat_template_kwargs") or {})
            chat_template_kwargs.setdefault("enable_thinking", enable_thinking)
            extra_body["chat_template_kwargs"] = chat_template_kwargs

        if extra_body:
            kwargs["extra_body"] = extra_body
        return kwargs

    def chat(
        self,
        messages: list[Message],
        system: str | None = None,
        tools: list[ToolSpec] | None = None,
        on_delta=None,
        timeout=None,
    ) -> LLMResponse:
        kwargs = self._build_kwargs(messages, system, tools, timeout)
        client = self.provider.get_client()
        try:
            return self._chat(client, kwargs, on_delta)
        except Exception as e:
            # A text-only model refuses images: ask again without them (with a note saying so), and don't send any again
            if getattr(e, "status_code", None) == 400 and self.images_refused(e):
                return self._chat(client, self._build_kwargs(messages, system, tools, timeout), on_delta)
            raise

    def _chat(self, client: Any, kwargs: dict[str, Any], on_delta) -> LLMResponse:
        if on_delta is None:
            response = client.chat.completions.create(**kwargs)
            choice = response.choices[0]
            message = choice.message
            tool_calls = [
                ToolCall(
                    id=tc.id,
                    name=tc.function.name,
                    arguments=_parse_arguments(tc.function.arguments),
                    raw_arguments=tc.function.arguments,
                )
                for tc in (getattr(message, "tool_calls", None) or [])
                if tc.function.name
            ]
            stop_reason = _normalize_stop_reason(choice.finish_reason, bool(tool_calls))
            in_tok, out_tok, cached_tok = _extract_usage(getattr(response, "usage", None))
            thinking = getattr(message, "reasoning_content", None) or getattr(message, "reasoning", None) or ""
            return LLMResponse(
                text=message.content or "",
                thinking=thinking,
                tool_calls=tool_calls,
                stop_reason=stop_reason,
                input_tokens=in_tok,
                output_tokens=out_tok,
                cached_input_tokens=cached_tok,
            )

        kwargs["stream"] = True
        kwargs["stream_options"] = {"include_usage": True}
        stream = client.chat.completions.create(**kwargs)

        text_parts: list[str] = []
        thinking_parts: list[str] = []
        # Tool call chunks arrive indexed; assemble id, name and argument fragments per index
        pending_calls: dict[int, dict[str, str]] = {}
        finish_reason: str | None = None
        usage: Any = None

        try:
            for chunk in stream:
                if getattr(chunk, "usage", None) is not None:
                    usage = chunk.usage
                choices = getattr(chunk, "choices", None) or []
                if not choices:
                    continue
                choice = choices[0]
                if choice.finish_reason is not None:
                    finish_reason = choice.finish_reason
                delta = choice.delta
                if delta is None:
                    continue

                reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                if reasoning:
                    thinking_parts.append(reasoning)
                    on_delta("thinking", reasoning)

                content = getattr(delta, "content", None)
                if content:
                    text_parts.append(content)
                    on_delta("text", content)

                for tc_delta in getattr(delta, "tool_calls", None) or []:
                    idx = getattr(tc_delta, "index", 0)
                    slot = pending_calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if getattr(tc_delta, "id", None):
                        slot["id"] = tc_delta.id
                    fn = getattr(tc_delta, "function", None)
                    if fn is not None:
                        if getattr(fn, "name", None):
                            slot["name"] += fn.name
                        if getattr(fn, "arguments", None):
                            slot["arguments"] += fn.arguments
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()

        tool_calls = [
            ToolCall(
                id=slot["id"] or f"call_{idx}",
                name=slot["name"],
                arguments=_parse_arguments(slot["arguments"]),
                raw_arguments=slot["arguments"] or None,
            )
            # vLLM's qwen3_xml parser streams an empty call between parallel ones: no name, nothing to run
            for idx, slot in sorted(pending_calls.items())
            if slot["name"]
        ]
        stop_reason = _normalize_stop_reason(finish_reason, bool(tool_calls))
        in_tok, out_tok, cached_tok = _extract_usage(usage)
        return LLMResponse(
            text="".join(text_parts),
            thinking="".join(thinking_parts),
            tool_calls=tool_calls,
            stop_reason=stop_reason,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_input_tokens=cached_tok,
        )
