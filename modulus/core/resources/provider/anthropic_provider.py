# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from typing import TYPE_CHECKING

from modulus.core.lazy import LazySDK
from modulus.core.resources.provider.provider import Provider

if TYPE_CHECKING:
    import anthropic
else:
    anthropic = LazySDK("anthropic", "anthropic")


class AnthropicProvider(Provider):
    def __init__(self, api_key: str, params: dict = {}):
        super().__init__()

        self.api_key = api_key
        self._client = None
        self.params = params

    def connect(self):
        super().connect()
        # Without an api_key the SDK finds one itself (ANTHROPIC_API_KEY, or an `ant auth login` profile).
        # Pass None rather than "" so the SDK does not treat an empty var as an explicit credential.
        # Overloaded and rate-limited requests are retried with backoff, a few more times than the SDK's 2
        kwargs = {
            "api_key": self.api_key or None,
            "base_url": self.params.get("base_url"),
            "max_retries": int(self.params.get("max_retries", 4)),
        }
        if not self.api_key and self.params.get("profile"):
            kwargs["profile"] = self.params["profile"]
        self._client = anthropic.Anthropic(**kwargs)

    @property
    def first_party(self) -> bool:
        """Talking to Anthropic's own API (not a proxy or gateway at another base_url)."""
        return not self.params.get("base_url")

    def get_client(self):
        return self.shared_client()

    def sign_in_hint(self) -> str:
        if self.api_key:
            return "check the api_key on its [provider] block (ANTHROPIC_API_KEY, if it reads that)"
        profile = f" --profile {self.params['profile']}" if self.params.get("profile") else ""
        return f"run `ant auth login{profile}` (or set ANTHROPIC_API_KEY)"


class AnthropicVertexProvider(AnthropicProvider):
    """Claude on Google Cloud's Vertex AI: signs in with Application Default Credentials."""

    def connect(self):
        Provider.connect(self)
        kwargs = {
            "project_id": self.params.get("project") or None,
            "region": self.params.get("region") or "global",
            "max_retries": int(self.params.get("max_retries", 4)),
        }
        for key in ("base_url", "access_token"):
            if self.params.get(key):
                kwargs[key] = self.params[key]
        # Looked up on the module at call time; the SDK's stubs don't export it from the top level
        self._client = anthropic.AnthropicVertex(**kwargs)  # pyright: ignore[reportPrivateImportUsage]

    @property
    def first_party(self) -> bool:
        # Vertex has no server-side fallbacks
        return False

    def sign_in_hint(self) -> str:
        return "run `gcloud auth application-default login`"
