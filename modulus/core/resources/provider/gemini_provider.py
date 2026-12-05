# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from google import genai
from google.genai import types

from modulus.core.resources.provider import Provider


class GeminiProvider(Provider):
    def __init__(self, api_key: str, params: dict = {}):
        super().__init__()

        self.api_key = api_key
        self._client = None
        self.params = params

    def connect(self):
        super().connect()
        base_url = self.params.get("base_url")
        http_options = types.HttpOptions(base_url=base_url) if base_url else None
        self._client = genai.Client(api_key=self.api_key, http_options=http_options)

    def get_client(self):
        if self._client is None:
            self.connect()

        return self._client


class VertexProvider(GeminiProvider):
    """
    Gemini through Vertex AI. Signs in with Application Default Credentials (`gcloud auth
    application-default login`, or a service account), or with an express-mode API key when given one.
    """

    def connect(self):
        Provider.connect(self)
        base_url = self.params.get("base_url")
        http_options = types.HttpOptions(base_url=base_url) if base_url else None
        if self.api_key:
            self._client = genai.Client(vertexai=True, api_key=self.api_key, http_options=http_options)
        else:
            # Unset project/location fall back to GOOGLE_CLOUD_PROJECT / GOOGLE_CLOUD_LOCATION
            self._client = genai.Client(vertexai=True, project=self.params.get("project"),
                                        location=self.params.get("location"), http_options=http_options)
