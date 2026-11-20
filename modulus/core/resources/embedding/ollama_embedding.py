from typing import List

from modulus.core.resources.embedding import EmbeddingModel
from modulus.core.resources.provider import OllamaProvider


class OllamaEmbeddingModel(EmbeddingModel):
    def __init__(self, provider: OllamaProvider, model_name: str):
        super().__init__(provider, model_name)
        self.provider = provider
        self.model_name = model_name

    def embed(self, text: str) -> List[float]:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        response = self.provider.get_client().embed(
            model=self.model_name,
            input=texts
        )
        return [list(e) for e in response.embeddings]
