# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.


from modulus.core.resources.embedding.embedding_model import EmbeddingModel


class OllamaEmbeddingModel(EmbeddingModel):
    def embed(self, text: str) -> list[float]:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        response = self.provider.get_client().embed(
            model=self.model_name,
            input=texts
        )
        return [list(e) for e in response.embeddings]
