# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import anthropic

from modulus.core.resources.provider import Provider


class AnthropicProvider(Provider):
    def __init__(self, api_key: str, params: dict = {}):
        super().__init__()

        self.api_key = api_key
        self._client = None
        self.params = params

    def connect(self):
        super().connect()
        # Without an api_key the SDK finds one itself (ANTHROPIC_API_KEY, or an `ant auth login` profile).
        # Overloaded and rate-limited requests are retried with backoff, a few more times than the SDK's 2
        self._client = anthropic.Anthropic(api_key=self.api_key, base_url=self.params.get("base_url"),
                                           max_retries=int(self.params.get("max_retries", 4)))

    @property
    def first_party(self) -> bool:
        """Talking to Anthropic's own API (not a proxy or gateway at another base_url)."""
        return not self.params.get("base_url")

    def get_client(self):
        if self._client is None:
            self.connect()

        return self._client
