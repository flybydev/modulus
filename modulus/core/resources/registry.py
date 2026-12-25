# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Maps a provider `type` (from [provider.<name>] blocks) to the classes that implement it.

To add a backend: implement a Provider, and optionally an LLM and/or EmbeddingModel,
then register them here. `None` means the backend does not support that resource.
"""
from dataclasses import dataclass

from modulus.core.resources.embedding import (
    EmbeddingModel,
    GeminiEmbeddingModel,
    OllamaEmbeddingModel,
    OpenAIEmbeddingModel,
    VLLMEmbeddingModel,
)
from modulus.core.resources.llm import LLM, VLLMLLM, AnthropicLLM, ClaudeCodeLLM, GeminiLLM, OllamaLLM, OpenAILLM
from modulus.core.resources.provider import (
    AnthropicProvider,
    AnthropicVertexProvider,
    ClaudeCodeProvider,
    GeminiProvider,
    OllamaProvider,
    OpenAIProvider,
    Provider,
    VertexProvider,
    VLLMProvider,
)


@dataclass(frozen=True)
class Backend:
    provider: type[Provider]
    llm: type[LLM] | None = None
    embedding: type[EmbeddingModel] | None = None
    requires_api_key: bool = True
    # Environment variables the provider's SDK reads its key from when the block sets no api_key
    key_env: tuple[str, ...] = ()


BACKENDS = {
    "openai": Backend(OpenAIProvider, OpenAILLM, OpenAIEmbeddingModel, key_env=("OPENAI_API_KEY",)),
    "anthropic": Backend(AnthropicProvider, AnthropicLLM, None, requires_api_key=False, key_env=("ANTHROPIC_API_KEY",)),
    "ollama": Backend(OllamaProvider, OllamaLLM, OllamaEmbeddingModel, requires_api_key=False),
    "gemini": Backend(GeminiProvider, GeminiLLM, GeminiEmbeddingModel, key_env=("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "anthropic-vertex": Backend(AnthropicVertexProvider, AnthropicLLM, None, requires_api_key=False),
    "vertex": Backend(VertexProvider, GeminiLLM, GeminiEmbeddingModel, requires_api_key=False),
    # Claude Code on this machine, signed in with `claude /login` (or ANTHROPIC_API_KEY): no key on the block
    "claude_code": Backend(ClaudeCodeProvider, ClaudeCodeLLM, None, requires_api_key=False),
    "vllm": Backend(VLLMProvider, VLLMLLM, VLLMEmbeddingModel, requires_api_key=False, key_env=("VLLM_API_KEY",)),
}


def get_backend(provider_type: str) -> Backend:
    backend = BACKENDS.get(provider_type)
    if backend is None:
        raise NotImplementedError(
            f"Provider type `{provider_type}` is not supported (available: {', '.join(BACKENDS)})"
        )
    return backend
