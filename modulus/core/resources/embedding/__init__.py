# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from typing import TYPE_CHECKING

from modulus.core.lazy import lazy_names

from .embedding_model import EmbeddingModel

if TYPE_CHECKING:
    from .gemini_embedding import GeminiEmbeddingModel
    from .ollama_embedding import OllamaEmbeddingModel
    from .openai_embedding import OpenAIEmbeddingModel
    from .vllm_embedding import VLLMEmbeddingModel

# Each module imports its provider's SDK, so only the one in use is loaded
__getattr__ = lazy_names(__name__, {
    "GeminiEmbeddingModel": "gemini_embedding",
    "OllamaEmbeddingModel": "ollama_embedding",
    "OpenAIEmbeddingModel": "openai_embedding",
    "VLLMEmbeddingModel": "vllm_embedding",
})

__all__ = [
    "EmbeddingModel",
    "GeminiEmbeddingModel",
    "OllamaEmbeddingModel",
    "OpenAIEmbeddingModel",
    "VLLMEmbeddingModel",
]
