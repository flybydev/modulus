# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Golden request tests and cross-provider response parity tests for all four LLM adapters."""

from __future__ import annotations

import json
import os

import pytest

from modulus.core.resources.llm.anthropic_llm import AnthropicLLM
from modulus.core.resources.llm.gemini_llm import GeminiLLM
from modulus.core.resources.llm.messages import Message, ToolCall, ToolResult
from modulus.core.resources.llm.ollama_llm import OllamaLLM
from modulus.core.resources.llm.openai_llm import OpenAILLM
from modulus.core.resources.tool import ToolSpec, with_purpose
from tests.support.llm_requests import (
    FakeAnthropicProvider,
    FakeGeminiProvider,
    FakeOllamaProvider,
    FakeOpenAIProvider,
    anthropic_response,
    capture_request,
    gemini_response,
    ollama_response,
    openai_response,
)
from tests.support.paths import TESTS

GOLDEN_DIR = TESTS / "golden" / "llm"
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


# --- Fake provider clients ---


# Each provider's reply: `text`, or a `call` (a tool's name and arguments). `read` of the input tokens came from
# the cache and `written` went into it; only Anthropic counts those apart from its input_tokens.


CASES = _cases()


@pytest.mark.parametrize("provider_name", ["openai", "anthropic", "gemini", "ollama"])
@pytest.mark.parametrize("case_name", sorted(CASES.keys()))
def test_llm_adapter_request_golden(provider_name: str, case_name: str):
    system, messages, tools = CASES[case_name]
    actual = capture_request(provider_name, system, messages, tools)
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
    "openai": _answer(OpenAILLM, FakeOpenAIProvider, openai_response, "gpt-5.4"),
    "anthropic": _answer(AnthropicLLM, FakeAnthropicProvider, anthropic_response, "claude-sonnet-4-6"),
    "gemini": _answer(GeminiLLM, FakeGeminiProvider, gemini_response, "gemini-2.5-pro"),
    "ollama": _answer(OllamaLLM, FakeOllamaProvider, ollama_response, "qwen3:8b"),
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
