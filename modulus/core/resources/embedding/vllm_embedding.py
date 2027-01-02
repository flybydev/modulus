# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from modulus.core.resources.embedding.openai_embedding import OpenAIEmbeddingModel


class VLLMEmbeddingModel(OpenAIEmbeddingModel):
    """vLLM's embeddings, which it serves through OpenAI's API."""
