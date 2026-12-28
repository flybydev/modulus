# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import os
from typing import TYPE_CHECKING

from modulus.core.lazy import LazySDK
from modulus.core.resources.provider.provider import Provider

if TYPE_CHECKING:
    import openai
else:
    openai = LazySDK("openai", "openai")

DEFAULT_VLLM_BASE_URL = "http://localhost:8000/v1"
# The OpenAI SDK requires a non-empty api_key even when vLLM runs without auth
DEFAULT_VLLM_API_KEY = "EMPTY"
# Default timeout (seconds) so a stalled server does not hang a request forever
DEFAULT_TIMEOUT = 120.0
DEFAULT_MAX_RETRIES = 2


class VLLMProvider(Provider):
    self_hosted = True

    def __init__(self, api_key: str | None = None, params: dict | None = None):
        super().__init__()

        self.params = params or {}
        self.api_key = api_key or os.environ.get("VLLM_API_KEY") or DEFAULT_VLLM_API_KEY
        self.base_url = self.params.get("base_url") or DEFAULT_VLLM_BASE_URL
        self._client = None

    def connect(self):
        super().connect()
        timeout = self.params.get("timeout", DEFAULT_TIMEOUT)
        max_retries = self.params.get("max_retries", DEFAULT_MAX_RETRIES)
        self._client = openai.OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=timeout,
            max_retries=max_retries,
        )

    def get_client(self):
        return self.shared_client()
