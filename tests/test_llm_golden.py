# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Golden request tests and cross-provider response parity tests for all four LLM adapters."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai import types as genai_types

from modulus.core.resources.llm.anthropic_llm import AnthropicLLM
from modulus.core.resources.llm.gemini_llm import GeminiLLM
from modulus.core.resources.llm.messages import Message, ToolCall, ToolResult
from modulus.core.resources.llm.ollama_llm import OllamaLLM
from modulus.core.resources.llm.openai_llm import OpenAILLM
from modulus.core.resources.tool import ToolSpec, with_purpose

GOLDEN_DIR = Path(__file__).parent / "golden" / "llm"
UPDATE_GOLDEN = os.environ.get("UPDATE_GOLDEN") == "1"

# As an agent offers them to its model: with the purpose argument
TOOLS = [with_purpose(spec) for spec in (
    ToolSpec(
        name="read_file",
        description="Read a file from the workspace.",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    ),
    ToolSpec(
        name="search",
        description="Search for a regex pattern.",
        parameters={
            "type": "object",
            "properties": {"pattern": {"type": "string"}},
            "required": ["pattern"],
        },
    ),
)]


def _cases() -> dict[str, tuple[str, list[Message], list[ToolSpec] | None]]:
    long_prefix = ("You are a careful coding assistant. " * 60).strip()
    return {
        "plain_text": (
            "You are helpful.",
            [
                Message(role="user", content="Hello there."),
                Message(role="assistant", content="Hi! How can I help?"),
                Message(role="user", content="Summarize the plan."),
            ],
            None,
        ),
        "tool_call": (
            "Use tools when needed.",
            [
                Message(role="user", content="Read README.md."),
                Message(
                    role="assistant",
                    content="I will read README.md.",
                    tool_calls=[ToolCall(id="call_1", name="read_file", arguments={"path": "README.md"})],
                ),
                Message(
                    role="tool",
                    tool_results=[ToolResult(tool_call_id="call_1", name="read_file", content="# Modulus\n")],
                ),
            ],
            TOOLS,
        ),
        "parallel_tool_calls": (
            "Batch independent reads.",
            [
                Message(role="user", content="Read two files."),
                Message(
                    role="assistant",
                    content="",
                    tool_calls=[
                        ToolCall(id="call_a", name="read_file", arguments={"path": "a.py"}),
                        ToolCall(id="call_b", name="search", arguments={"pattern": "def main"}),
                    ],
                ),
                Message(
                    role="tool",
                    tool_results=[
                        ToolResult(tool_call_id="call_a", name="read_file", content="print('a')\n"),
                        ToolResult(tool_call_id="call_b", name="search", content="a.py:1: def main():\n"),
                    ],
                ),
            ],
            TOOLS,
        ),
        "tool_error": (
            "Handle tool errors.",
            [
                Message(role="user", content="Read missing.py."),
                Message(
                    role="assistant",
                    content="",
                    tool_calls=[ToolCall(id="call_err", name="read_file", arguments={"path": "missing.py"})],
                ),
                Message(
                    role="tool",
                    tool_results=[
                        ToolResult(
                            tool_call_id="call_err",
                            name="read_file",
                            content="FileNotFoundError: missing.py",
                            is_error=True,
                        )
                    ],
                ),
            ],
            TOOLS,
        ),
        "claude_raw": (
            "Think carefully.",
            [
                Message(role="user", content="What is 2 + 2?"),
                Message(
                    role="assistant",
                    content="4",
                    raw={
                        "provider": "anthropic",
                        "content": [
                            {"type": "thinking", "thinking": "2 + 2 equals 4.", "signature": "sig_abc"},
                            {"type": "text", "text": "4"},
                        ],
                    },
                ),
                Message(role="user", content="And 3 + 3?"),
            ],
            None,
        ),
        "gemini_signature": (
            "Use tools with thought signatures.",
            [
                Message(role="user", content="Check config."),
                Message(
                    role="assistant",
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="call_sig",
                            name="read_file",
                            arguments={"path": "modulus.toml"},
                            signature=b"thought-sig-bytes",
                        )
                    ],
                ),
                Message(
                    role="tool",
                    tool_results=[ToolResult(tool_call_id="call_sig", name="read_file", content="[vars]\n")],
                ),
            ],
            TOOLS,
        ),
        "long_cached_prefix": (
            long_prefix,
            [Message(role="user", content="Give a one-line status.")],
            TOOLS,
        ),
    }


def _normalize(obj: Any) -> Any:
    """Convert SDK objects and bytes into deterministic JSON-serializable values."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, bytes):
        return {"__bytes__": obj.decode("utf-8", errors="replace")}
    if hasattr(obj, "model_dump"):
        return _normalize(obj.model_dump(mode="json", exclude_none=True))
    if isinstance(obj, dict):
        return {str(k): _normalize(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_normalize(v) for v in obj]
    return repr(obj)


# --- Fake provider clients ---


class _FakeOpenAIProvider:
    def __init__(self, response: Any):
        self.requests: list[dict[str, Any]] = []
        self._response = response

    def get_client(self) -> Any:
        def create(**kwargs: Any) -> Any:
            self.requests.append(kwargs)
            return self._response

        return SimpleNamespace(responses=SimpleNamespace(create=create))


class _FakeAnthropicProvider:
    def __init__(self, response: Any):
        self.requests: list[dict[str, Any]] = []
        self._response = response

    def get_client(self) -> Any:
        def create(**kwargs: Any) -> Any:
            self.requests.append(kwargs)
            return self._response

        api = SimpleNamespace(create=create)
        return SimpleNamespace(messages=api, beta=SimpleNamespace(messages=api))


class _FakeGeminiProvider:
    def __init__(self, response: Any):
        self.requests: list[dict[str, Any]] = []
        self._response = response

    def get_client(self) -> Any:
        def generate_content_stream(**kwargs: Any):
            self.requests.append(kwargs)
            return iter([self._response])

        return SimpleNamespace(models=SimpleNamespace(generate_content_stream=generate_content_stream))


class _FakeOllamaProvider:
    def __init__(self, response: Any):
        self.requests: list[dict[str, Any]] = []
        self._response = response

    def get_client(self, timeout: Any = None, own: bool = False) -> Any:
        def chat(**kwargs: Any) -> Any:
            self.requests.append(kwargs)
            return self._response

        return SimpleNamespace(chat=chat)


# Each provider's reply: `text`, or a `call` (a tool's name and arguments). `read` of the input tokens came from
# the cache and `written` went into it; only Anthropic counts those apart from its input_tokens.


def _openai_response(text="ok", call=None, tokens=(10, 2), read=0, written=0) -> Any:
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


def _anthropic_response(text="ok", call=None, tokens=(10, 2), read=0, written=0) -> Any:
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


def _gemini_response(text="ok", call=None, tokens=(10, 2), read=0, written=0) -> Any:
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


def _ollama_response(text="ok", call=None, tokens=(10, 2), read=0, written=0) -> Any:
    calls = [SimpleNamespace(function=SimpleNamespace(name=call[0], arguments=call[1]))] if call else None
    return SimpleNamespace(
        message=SimpleNamespace(role="assistant", content=text, thinking="", tool_calls=calls),
        done_reason="stop",
        prompt_eval_count=tokens[0],
        eval_count=tokens[1],
    )


def _capture_request(provider_name: str, system: str, messages: list[Message], tools: list[ToolSpec] | None) -> Any:
    if provider_name == "openai":
        prov = _FakeOpenAIProvider(_openai_response())
        llm = OpenAILLM(prov, "gpt-5.4", {"max_tokens": 256})
        llm.chat(messages, system=system, tools=tools)
        return _normalize(prov.requests[0])
    if provider_name == "anthropic":
        prov = _FakeAnthropicProvider(_anthropic_response())
        llm = AnthropicLLM(prov, "claude-sonnet-4-6", {"max_tokens": 256})
        llm.chat(messages, system=system, tools=tools)
        return _normalize(prov.requests[0])
    if provider_name == "gemini":
        prov = _FakeGeminiProvider(_gemini_response())
        llm = GeminiLLM(prov, "gemini-2.5-pro", {"max_tokens": 256})
        llm.chat(messages, system=system, tools=tools)
        return _normalize(prov.requests[0])
    if provider_name == "ollama":
        prov = _FakeOllamaProvider(_ollama_response())
        llm = OllamaLLM(prov, "qwen3:8b", {"max_tokens": 256})
        llm.chat(messages, system=system, tools=tools)
        return _normalize(prov.requests[0])
    raise ValueError(provider_name)


CASES = _cases()


@pytest.mark.parametrize("provider_name", ["openai", "anthropic", "gemini", "ollama"])
@pytest.mark.parametrize("case_name", sorted(CASES.keys()))
def test_llm_adapter_request_golden(provider_name: str, case_name: str):
    system, messages, tools = CASES[case_name]
    actual = _capture_request(provider_name, system, messages, tools)
    golden_path = GOLDEN_DIR / provider_name / f"{case_name}.json"

    if UPDATE_GOLDEN:
        golden_path.parent.mkdir(parents=True, exist_ok=True)
        golden_path.write_text(json.dumps(actual, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return

    assert golden_path.is_file(), f"Missing golden file {golden_path}; run with UPDATE_GOLDEN=1"
    expected = json.loads(golden_path.read_text(encoding="utf-8"))
    assert actual == expected


def _answer(llm, provider, response, model):
    """Asks `model` something, and gives what its adapter makes of the reply `response` builds."""
    return lambda tools, **reply: llm(provider(response(**reply)), model).chat(
        [Message(role="user", content="Read README.md.")], tools=tools)


ANSWERS = {
    "openai": _answer(OpenAILLM, _FakeOpenAIProvider, _openai_response, "gpt-5.4"),
    "anthropic": _answer(AnthropicLLM, _FakeAnthropicProvider, _anthropic_response, "claude-sonnet-4-6"),
    "gemini": _answer(GeminiLLM, _FakeGeminiProvider, _gemini_response, "gemini-2.5-pro"),
    "ollama": _answer(OllamaLLM, _FakeOllamaProvider, _ollama_response, "qwen3:8b"),
}


@pytest.mark.parametrize("provider_name", ANSWERS)
def test_providers_replies_give_the_same_response(provider_name):
    """All four adapters agree on stop_reason, text, tool calls and total input_tokens."""
    answer = ANSWERS[provider_name]
    said = answer(None, text="Hello!", tokens=(100, 15), read=40, written=10)
    assert (said.stop_reason, said.text, said.tool_calls) == ("end_turn", "Hello!", [])
    # What was read from the cache or written to it is part of the input tokens; Ollama has no cache fields
    assert (said.input_tokens, said.output_tokens) == (100, 15)
    if provider_name != "ollama":
        assert said.cached_input_tokens == 40 and 40 + (said.cache_write_tokens or 0) <= 100
    if provider_name == "anthropic":
        assert said.cache_write_tokens == 10

    called = answer(TOOLS, text="", call=("read_file", {"path": "README.md"}), tokens=(50, 10))
    [call] = called.tool_calls
    assert (called.stop_reason, call.name, call.arguments) == ("tool_use", "read_file", {"path": "README.md"})
    assert (called.input_tokens, called.output_tokens) == (50, 10)
