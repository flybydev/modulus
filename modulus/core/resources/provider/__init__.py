# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from typing import TYPE_CHECKING

from modulus.core.lazy import lazy_names

from .provider import Provider

if TYPE_CHECKING:
    from .anthropic_provider import AnthropicProvider, AnthropicVertexProvider
    from .claude_code_provider import ClaudeCodeProvider
    from .gemini_provider import GeminiProvider, VertexProvider
    from .ollama_provider import OllamaProvider
    from .openai_provider import OpenAIProvider
    from .vllm_provider import VLLMProvider

# Each module imports its provider's SDK, so only the one in use is loaded
__getattr__ = lazy_names(__name__, {
    "AnthropicProvider": "anthropic_provider",
    "AnthropicVertexProvider": "anthropic_provider",
    "ClaudeCodeProvider": "claude_code_provider",
    "GeminiProvider": "gemini_provider",
    "OllamaProvider": "ollama_provider",
    "OpenAIProvider": "openai_provider",
    "VLLMProvider": "vllm_provider",
    "VertexProvider": "gemini_provider",
})

__all__ = [
    "AnthropicProvider",
    "AnthropicVertexProvider",
    "ClaudeCodeProvider",
    "GeminiProvider",
    "OllamaProvider",
    "OpenAIProvider",
    "Provider",
    "VLLMProvider",
    "VertexProvider",
]
