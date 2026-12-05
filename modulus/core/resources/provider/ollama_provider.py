# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from typing import Optional

import ollama

from modulus.core.resources.provider import Provider

DEFAULT_OLLAMA_HOST = "http://localhost:11434"
# Seconds to wait for the list of models
LIST_TIMEOUT = 10


class OllamaProvider(Provider):
    def __init__(self, api_key: Optional[str] = None, params: dict = {}):
        super().__init__()

        self.api_key = api_key
        self._client = None
        self.params = params
        self.host = params.get("base_url", DEFAULT_OLLAMA_HOST)

    def connect(self):
        super().connect()

        # An API key is only needed when Ollama sits behind an authenticating proxy
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
        self._client = ollama.Client(host=self.host, headers=headers)

    def get_client(self, timeout: Optional[float] = None, own: bool = False):
        """
        The shared client, or a client of its own: with a `timeout` (seconds), one that gives up
        after it; with own=True, one the caller may close to abort its request.
        """
        if timeout is not None or own:
            headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else None
            return ollama.Client(host=self.host, headers=headers, timeout=timeout)
        if self._client is None:
            self.connect()

        return self._client

    def list_models(self) -> set:
        """Names of the models currently pulled on the Ollama server."""
        names = set()
        # A server that's down or unreachable fails in seconds, not after the OS gives up on the connection
        for m in self.get_client(timeout=LIST_TIMEOUT).list().models:
            names.add(m.model)
            # "llama3" is stored as "llama3:latest"; accept both spellings
            if m.model.endswith(":latest"):
                names.add(m.model[: -len(":latest")])
        return names

    def has_model(self, model: str) -> bool:
        return model in self.list_models()

    def pull(self, model: str, progress=None):
        """Download a model. `progress(status, completed, total)` is called as it goes, if given."""
        if progress is None:
            return self.get_client().pull(model)
        for update in self.get_client().pull(model, stream=True):
            progress(update.status, update.completed, update.total)
