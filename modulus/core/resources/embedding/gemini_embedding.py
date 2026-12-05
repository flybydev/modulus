# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from typing import List

from modulus.core.resources.embedding import EmbeddingModel
from modulus.core.resources.provider import GeminiProvider


class GeminiEmbeddingModel(EmbeddingModel):
    def __init__(self, provider: GeminiProvider, model_name: str):
        super().__init__(provider, model_name)
        self.provider = provider
        self.model_name = model_name

    def embed(self, text: str) -> List[float]:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        response = self.provider.get_client().models.embed_content(
            model=self.model_name,
            contents=texts
        )
        return [list(e.values) for e in response.embeddings]
