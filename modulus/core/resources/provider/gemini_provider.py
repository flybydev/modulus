# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from __future__ import annotations

from typing import TYPE_CHECKING

from modulus.core.lazy import LazySDK
from modulus.core.resources.provider.provider import Provider

if TYPE_CHECKING:
    from google import genai
    from google.genai import types
else:
    genai = LazySDK("google.genai", "google-genai")
    types = LazySDK("google.genai.types", "google-genai")

# The most one request may take, in seconds. Google applies it as a deadline for the whole reply, so it's
# generous: stalls are caught much sooner by the LLM (STALL_TIMEOUT in gemini_llm.py)
DEFAULT_TIMEOUT = 900


class GeminiProvider(Provider):
    def __init__(self, api_key: str, params: dict = {}):
        super().__init__()

        self.api_key = api_key
        self._client = None
        self.params = params

    def http_options(self) -> types.HttpOptions:
        """
        A timeout and retries the SDK doesn't have by default: without them a stalled connection waits
        forever. Google applies the timeout (`timeout`, seconds) to the whole reply, so it's long.
        """
        return types.HttpOptions(
            base_url=self.params.get("base_url") or None,
            timeout=int(float(self.params.get("timeout", DEFAULT_TIMEOUT)) * 1000),
            retry_options=types.HttpRetryOptions(attempts=int(self.params.get("max_retries", 4)) + 1),
        )

    def connect(self):
        super().connect()
        self._client = genai.Client(api_key=self.api_key, http_options=self.http_options())

    def get_client(self):
        return self.shared_client()


class VertexProvider(GeminiProvider):
    """
    Gemini through Vertex AI. Signs in with Application Default Credentials (`gcloud auth
    application-default login`, or a service account), or with an express-mode API key when given one.
    """

    def connect(self):
        Provider.connect(self)
        http_options = self.http_options()
        if self.api_key:
            self._client = genai.Client(vertexai=True, api_key=self.api_key, http_options=http_options)
        else:
            # Unset project/location fall back to GOOGLE_CLOUD_PROJECT / GOOGLE_CLOUD_LOCATION
            # An empty value (project = "@var:GCP_PROJECT" with GCP_PROJECT = "") is unset too
            self._client = genai.Client(vertexai=True, project=self.params.get("project") or None,
                                        location=self.params.get("location") or None, http_options=http_options)

    def sign_in_hint(self) -> str:
        if self.api_key:
            return "check the express-mode api_key on its [provider] block"
        return "run `gcloud auth application-default login`"
