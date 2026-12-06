# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Maps a provider `type` (from [provider.<name>] blocks) to the classes that implement it.

To add a backend: implement a Provider, and optionally an LLM and/or EmbeddingModel,
then register them here. `None` means the backend does not support that resource.
"""
from dataclasses import dataclass
from typing import Optional, Tuple, Type

from modulus.core.resources.provider import Provider, OpenAIProvider, AnthropicProvider, OllamaProvider, GeminiProvider, VertexProvider
from modulus.core.resources.llm import LLM, OpenAILLM, AnthropicLLM, OllamaLLM, GeminiLLM
from modulus.core.resources.embedding import EmbeddingModel, OpenAIEmbeddingModel, OllamaEmbeddingModel, GeminiEmbeddingModel


@dataclass(frozen=True)
class Backend:
    provider: Type[Provider]
    llm: Optional[Type[LLM]] = None
    embedding: Optional[Type[EmbeddingModel]] = None
    requires_api_key: bool = True
    # Environment variables the provider's SDK reads its key from when the block sets no api_key
    key_env: Tuple[str, ...] = ()


BACKENDS = {
    "openai": Backend(OpenAIProvider, OpenAILLM, OpenAIEmbeddingModel, key_env=("OPENAI_API_KEY",)),
    "anthropic": Backend(AnthropicProvider, AnthropicLLM, None, requires_api_key=False, key_env=("ANTHROPIC_API_KEY",)),
    "ollama": Backend(OllamaProvider, OllamaLLM, OllamaEmbeddingModel, requires_api_key=False),
    "gemini": Backend(GeminiProvider, GeminiLLM, GeminiEmbeddingModel, key_env=("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "vertex": Backend(VertexProvider, GeminiLLM, GeminiEmbeddingModel, requires_api_key=False),
}


def get_backend(provider_type: str) -> Backend:
    backend = BACKENDS.get(provider_type)
    if backend is None:
        raise NotImplementedError(
            f"Provider type `{provider_type}` is not supported (available: {', '.join(BACKENDS)})"
        )
    return backend
