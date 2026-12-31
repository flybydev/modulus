# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""What each provider's adapter sends for a request, from fake clients."""
import json
from types import SimpleNamespace
from typing import Any

from google.genai import types as genai_types

from modulus.core.resources.llm.anthropic_llm import AnthropicLLM
from modulus.core.resources.llm.gemini_llm import GeminiLLM
from modulus.core.resources.llm.messages import Message
from modulus.core.resources.llm.ollama_llm import OllamaLLM
from modulus.core.resources.llm.openai_llm import OpenAILLM
from modulus.core.resources.tool import ToolSpec


class FakeAnthropicProvider:
    def __init__(self, response: Any):
        self.requests: list[dict[str, Any]] = []
        self._response = response

    def get_client(self) -> Any:
        def create(**kwargs: Any) -> Any:
            self.requests.append(kwargs)
            return self._response

        api = SimpleNamespace(create=create)
        return SimpleNamespace(messages=api, beta=SimpleNamespace(messages=api))


class FakeGeminiProvider:
    def __init__(self, response: Any):
        self.requests: list[dict[str, Any]] = []
        self._response = response

    def get_client(self) -> Any:
        def generate_content_stream(**kwargs: Any):
            self.requests.append(kwargs)
            return iter([self._response])

        return SimpleNamespace(models=SimpleNamespace(generate_content_stream=generate_content_stream))


class FakeOllamaProvider:
    def __init__(self, response: Any):
        self.requests: list[dict[str, Any]] = []
        self._response = response

    def get_client(self, timeout: Any = None, own: bool = False) -> Any:
        def chat(**kwargs: Any) -> Any:
            self.requests.append(kwargs)
            return self._response

        return SimpleNamespace(chat=chat)


class FakeOpenAIProvider:
    def __init__(self, response: Any):
        self.requests: list[dict[str, Any]] = []
        self._response = response

    def get_client(self) -> Any:
        def create(**kwargs: Any) -> Any:
            self.requests.append(kwargs)
            return self._response

        return SimpleNamespace(responses=SimpleNamespace(create=create))


def anthropic_response(text="ok", call=None, tokens=(10, 2), read=0, written=0) -> Any:
    block = ({"type": "tool_use", "id": "call_1", "name": call[0], "input": call[1]} if call
             else {"type": "text", "text": text})
    return SimpleNamespace(
        content=[SimpleNamespace(**block, model_dump=lambda **_: dict(block))],
        stop_reason="tool_use" if call else "end_turn",
        stop_details=None,
        usage=SimpleNamespace(
            input_tokens=tokens[0] - read - written,
            output_tokens=tokens[1],
            cache_read_input_tokens=read,
            cache_creation_input_tokens=written,
        ),
    )


def gemini_response(text="ok", call=None, tokens=(10, 2), read=0, written=0) -> Any:
    part = (genai_types.Part(function_call=genai_types.FunctionCall(id="call_1", name=call[0], args=call[1])) if call
            else genai_types.Part(text=text))
    return genai_types.GenerateContentResponse(
        candidates=[
            genai_types.Candidate(
                content=genai_types.Content(role="model", parts=[part]),
                finish_reason=genai_types.FinishReason.STOP,
            )
        ],
        usage_metadata=genai_types.GenerateContentResponseUsageMetadata(
            prompt_token_count=tokens[0],
            candidates_token_count=tokens[1],
            cached_content_token_count=read,
            thoughts_token_count=0,
        ),
    )


def ollama_response(text="ok", call=None, tokens=(10, 2), read=0, written=0) -> Any:
    calls = [SimpleNamespace(function=SimpleNamespace(name=call[0], arguments=call[1]))] if call else None
    return SimpleNamespace(
        message=SimpleNamespace(role="assistant", content=text, thinking="", tool_calls=calls),
        done_reason="stop",
        prompt_eval_count=tokens[0],
        eval_count=tokens[1],
    )


def openai_response(text="ok", call=None, tokens=(10, 2), read=0, written=0) -> Any:
    return SimpleNamespace(
        output=[SimpleNamespace(type="function_call", call_id="call_1", name=call[0],
                                arguments=json.dumps(call[1]))] if call else [],
        output_text=text,
        status="completed",
        incomplete_details=None,
        usage=SimpleNamespace(
            input_tokens=tokens[0],
            output_tokens=tokens[1],
            input_tokens_details=SimpleNamespace(cached_tokens=read),
        ),
    )


def normalized(obj: Any) -> Any:
    """Convert SDK objects and bytes into deterministic JSON-serializable values."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, bytes):
        return {"__bytes__": obj.decode("utf-8", errors="replace")}
    if hasattr(obj, "model_dump"):
        return normalized(obj.model_dump(mode="json", exclude_none=True))
    if isinstance(obj, dict):
        return {str(k): normalized(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [normalized(v) for v in obj]
    return repr(obj)


def capture_request(provider_name: str, system: str, messages: list[Message], tools: list[ToolSpec] | None) -> Any:
    if provider_name == "openai":
        prov = FakeOpenAIProvider(openai_response())
        llm = OpenAILLM(prov, "gpt-5.4", {"max_tokens": 256})
        llm.chat(messages, system=system, tools=tools)
        return normalized(prov.requests[0])
    if provider_name == "anthropic":
        prov = FakeAnthropicProvider(anthropic_response())
        llm = AnthropicLLM(prov, "claude-sonnet-4-6", {"max_tokens": 256})
        llm.chat(messages, system=system, tools=tools)
        return normalized(prov.requests[0])
    if provider_name == "gemini":
        prov = FakeGeminiProvider(gemini_response())
        llm = GeminiLLM(prov, "gemini-2.5-pro", {"max_tokens": 256})
        llm.chat(messages, system=system, tools=tools)
        return normalized(prov.requests[0])
    if provider_name == "ollama":
        prov = FakeOllamaProvider(ollama_response())
        llm = OllamaLLM(prov, "qwen3:8b", {"max_tokens": 256})
        llm.chat(messages, system=system, tools=tools)
        return normalized(prov.requests[0])
    raise ValueError(provider_name)
