# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from typing import TYPE_CHECKING

from modulus.core.lazy import lazy_names

from .llm import LLM
from .messages import LLMResponse, Message, ToolCall, ToolResult

if TYPE_CHECKING:
    from .anthropic_llm import AnthropicLLM
    from .claude_code_llm import ClaudeCodeLLM
    from .gemini_llm import GeminiLLM
    from .ollama_llm import OllamaLLM
    from .openai_llm import OpenAILLM
    from .vllm_llm import VLLMLLM

# Each adapter imports its provider's SDK, so only the one in use is loaded
__getattr__ = lazy_names(__name__, {
    "AnthropicLLM": "anthropic_llm",
    "ClaudeCodeLLM": "claude_code_llm",
    "GeminiLLM": "gemini_llm",
    "OllamaLLM": "ollama_llm",
    "OpenAILLM": "openai_llm",
    "VLLMLLM": "vllm_llm",
})

__all__ = [
    "AnthropicLLM",
    "ClaudeCodeLLM",
    "GeminiLLM",
    "LLM",
    "LLMResponse",
    "Message",
    "OllamaLLM",
    "OpenAILLM",
    "ToolCall",
    "ToolResult",
    "VLLMLLM",
]
