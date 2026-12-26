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


def _dummy_openai_response() -> Any:
    return SimpleNamespace(
        output=[],
        output_text="ok",
        status="completed",
        incomplete_details=None,
        usage=SimpleNamespace(
            input_tokens=10,
            output_tokens=2,
            input_tokens_details=SimpleNamespace(cached_tokens=0),
        ),
    )


def _dummy_anthropic_response() -> Any:
    block = SimpleNamespace(type="text", text="ok", model_dump=lambda **_: {"type": "text", "text": "ok"})
    return SimpleNamespace(
        content=[block],
        stop_reason="end_turn",
        stop_details=None,
        usage=SimpleNamespace(
            input_tokens=10,
            output_tokens=2,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        ),
    )


def _dummy_gemini_response() -> Any:
    return genai_types.GenerateContentResponse(
        candidates=[
            genai_types.Candidate(
                content=genai_types.Content(role="model", parts=[genai_types.Part(text="ok")]),
                finish_reason=genai_types.FinishReason.STOP,
            )
        ],
        usage_metadata=genai_types.GenerateContentResponseUsageMetadata(
            prompt_token_count=10,
            candidates_token_count=2,
            cached_content_token_count=0,
            thoughts_token_count=0,
        ),
    )


def _dummy_ollama_response() -> Any:
    return SimpleNamespace(
        message=SimpleNamespace(role="assistant", content="ok", thinking="", tool_calls=None),
        done_reason="stop",
        prompt_eval_count=10,
        eval_count=2,
    )


def _capture_request(provider_name: str, system: str, messages: list[Message], tools: list[ToolSpec] | None) -> Any:
    if provider_name == "openai":
        prov = _FakeOpenAIProvider(_dummy_openai_response())
        llm = OpenAILLM(prov, "gpt-5.4", {"max_tokens": 256})
        llm.chat(messages, system=system, tools=tools)
        return _normalize(prov.requests[0])
    if provider_name == "anthropic":
        prov = _FakeAnthropicProvider(_dummy_anthropic_response())
        llm = AnthropicLLM(prov, "claude-sonnet-4-6", {"max_tokens": 256})
        llm.chat(messages, system=system, tools=tools)
        return _normalize(prov.requests[0])
    if provider_name == "gemini":
        prov = _FakeGeminiProvider(_dummy_gemini_response())
        llm = GeminiLLM(prov, "gemini-2.5-pro", {"max_tokens": 256})
        llm.chat(messages, system=system, tools=tools)
        return _normalize(prov.requests[0])
    if provider_name == "ollama":
        prov = _FakeOllamaProvider(_dummy_ollama_response())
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


def test_cross_provider_response_parity_text_and_tokens():
    """All four adapters agree on stop_reason, text, and total input_tokens accounting."""
    msgs = [Message(role="user", content="Say hi.")]

    # Logical answer: content="Hello!", stop_reason="end_turn", total input_tokens=100,
    # output_tokens=15, cached_input_tokens=40 (where supported; Ollama has no cache fields).
    openai_resp = OpenAILLM(
        _FakeOpenAIProvider(
            SimpleNamespace(
                output=[],
                output_text="Hello!",
                status="completed",
                incomplete_details=None,
                usage=SimpleNamespace(
                    input_tokens=100,
                    output_tokens=15,
                    input_tokens_details=SimpleNamespace(cached_tokens=40),
                ),
            )
        ),
        "gpt-5.4",
    ).chat(msgs)

    # Anthropic reports uncached (50) + cache_read (40) + cache_creation (10) = 100 total input_tokens.
    anth_block = SimpleNamespace(type="text", text="Hello!", model_dump=lambda **_: {"type": "text", "text": "Hello!"})
    anthropic_resp = AnthropicLLM(
        _FakeAnthropicProvider(
            SimpleNamespace(
                content=[anth_block],
                stop_reason="end_turn",
                stop_details=None,
                usage=SimpleNamespace(
                    input_tokens=50,
                    output_tokens=15,
                    cache_read_input_tokens=40,
                    cache_creation_input_tokens=10,
                ),
            )
        ),
        "claude-sonnet-4-6",
    ).chat(msgs)

    gemini_resp = GeminiLLM(
        _FakeGeminiProvider(
            genai_types.GenerateContentResponse(
                candidates=[
                    genai_types.Candidate(
                        content=genai_types.Content(role="model", parts=[genai_types.Part(text="Hello!")]),
                        finish_reason=genai_types.FinishReason.STOP,
                    )
                ],
                usage_metadata=genai_types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=100,
                    candidates_token_count=15,
                    cached_content_token_count=40,
                    thoughts_token_count=0,
                ),
            )
        ),
        "gemini-2.5-pro",
    ).chat(msgs)

    ollama_resp = OllamaLLM(
        _FakeOllamaProvider(
            SimpleNamespace(
                message=SimpleNamespace(role="assistant", content="Hello!", thinking="", tool_calls=None),
                done_reason="stop",
                prompt_eval_count=100,
                eval_count=15,
            )
        ),
        "qwen3:8b",
    ).chat(msgs)

    for resp in (openai_resp, anthropic_resp, gemini_resp, ollama_resp):
        assert resp.stop_reason == "end_turn"
        assert resp.text == "Hello!"
        assert resp.tool_calls == []
        assert resp.input_tokens == 100
        assert resp.output_tokens == 15

    # Cache accounting: input_tokens includes cached_input_tokens and cache_write_tokens.
    for resp in (openai_resp, anthropic_resp, gemini_resp):
        assert resp.cached_input_tokens == 40
        assert resp.input_tokens >= (resp.cached_input_tokens or 0) + (resp.cache_write_tokens or 0)
    assert anthropic_resp.cache_write_tokens == 10


def test_cross_provider_response_parity_tool_call():
    """All four adapters agree on stop_reason='tool_use' and tool call name/arguments."""
    msgs = [Message(role="user", content="Read README.md.")]

    openai_resp = OpenAILLM(
        _FakeOpenAIProvider(
            SimpleNamespace(
                output=[
                    SimpleNamespace(
                        type="function_call",
                        call_id="call_1",
                        name="read_file",
                        arguments='{"path": "README.md"}',
                    )
                ],
                output_text="",
                status="completed",
                incomplete_details=None,
                usage=SimpleNamespace(
                    input_tokens=50,
                    output_tokens=10,
                    input_tokens_details=SimpleNamespace(cached_tokens=0),
                ),
            )
        ),
        "gpt-5.4",
    ).chat(msgs, tools=TOOLS)

    anth_tool = SimpleNamespace(
        type="tool_use",
        id="call_1",
        name="read_file",
        input={"path": "README.md"},
        model_dump=lambda **_: {"type": "tool_use", "id": "call_1", "name": "read_file", "input": {"path": "README.md"}},
    )
    anthropic_resp = AnthropicLLM(
        _FakeAnthropicProvider(
            SimpleNamespace(
                content=[anth_tool],
                stop_reason="tool_use",
                stop_details=None,
                usage=SimpleNamespace(
                    input_tokens=50,
                    output_tokens=10,
                    cache_read_input_tokens=0,
                    cache_creation_input_tokens=0,
                ),
            )
        ),
        "claude-sonnet-4-6",
    ).chat(msgs, tools=TOOLS)

    gemini_resp = GeminiLLM(
        _FakeGeminiProvider(
            genai_types.GenerateContentResponse(
                candidates=[
                    genai_types.Candidate(
                        content=genai_types.Content(
                            role="model",
                            parts=[
                                genai_types.Part(
                                    function_call=genai_types.FunctionCall(
                                        id="call_1",
                                        name="read_file",
                                        args={"path": "README.md"},
                                    )
                                )
                            ],
                        ),
                        finish_reason=genai_types.FinishReason.STOP,
                    )
                ],
                usage_metadata=genai_types.GenerateContentResponseUsageMetadata(
                    prompt_token_count=50,
                    candidates_token_count=10,
                    cached_content_token_count=0,
                    thoughts_token_count=0,
                ),
            )
        ),
        "gemini-2.5-pro",
    ).chat(msgs, tools=TOOLS)

    ollama_resp = OllamaLLM(
        _FakeOllamaProvider(
            SimpleNamespace(
                message=SimpleNamespace(
                    role="assistant",
                    content="",
                    thinking="",
                    tool_calls=[
                        SimpleNamespace(function=SimpleNamespace(name="read_file", arguments={"path": "README.md"}))
                    ],
                ),
                done_reason="stop",
                prompt_eval_count=50,
                eval_count=10,
            )
        ),
        "qwen3:8b",
    ).chat(msgs, tools=TOOLS)

    for resp in (openai_resp, anthropic_resp, gemini_resp, ollama_resp):
        assert resp.stop_reason == "tool_use"
        assert len(resp.tool_calls) == 1
        assert resp.tool_calls[0].name == "read_file"
        assert resp.tool_calls[0].arguments == {"path": "README.md"}
        assert resp.input_tokens == 50
        assert resp.output_tokens == 10
