# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Maps a provider `type` (from [provider.<name>] blocks) to the classes that implement it.

To add a backend: implement a Provider, and optionally an LLM and/or EmbeddingModel, add them to their packages'
`__init__.py`, then register their names here. `None` means the backend does not support that resource.

The classes are looked up by name when a provider of that type is built, which imports the provider's SDK (or, inside
`sdks_later()`, only checks that it's installed). Code that only asks what a backend supports reads `llm_name` and
`embedding_name`.
"""
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from importlib import import_module
from importlib.util import find_spec
from types import ModuleType
from typing import Any

from modulus.core.resources import embedding as embeddings
from modulus.core.resources import llm as llms
from modulus.core.resources import provider as providers
from modulus.core.resources.embedding import EmbeddingModel
from modulus.core.resources.llm import LLM
from modulus.core.resources.provider import Provider


class MissingSDK(ImportError):
    """The Python package a provider type needs isn't installed."""


# The SDK modules that builds leave for later, or None while they're imported as a backend is built
_later: ContextVar[set[str] | None] = ContextVar("sdks_later", default=None)


@contextmanager
def sdks_later() -> Iterator[set[str]]:
    """Build providers and models without importing their SDKs: gives the modules left to import."""
    modules: set[str] = set()
    token = _later.set(modules)
    try:
        yield modules
    finally:
        _later.reset(token)


def _check_installed(module: str) -> None:
    """Raise what importing a missing module raises, without importing it."""
    if sys.modules.get(module) is None and find_spec(module) is None:
        raise ModuleNotFoundError(f"No module named {module!r}", name=module)


@dataclass(frozen=True)
class Backend:
    provider_name: str
    llm_name: str | None = None
    embedding_name: str | None = None
    # The provider's SDK, as `pip install` knows it
    sdk: str | None = None
    # What it's imported as
    module: str | None = None
    requires_api_key: bool = True
    # Environment variables the provider's SDK reads its key from when the block sets no api_key
    key_env: tuple[str, ...] = ()

    @property
    def provider(self) -> type[Provider]:
        return self._load(providers, self.provider_name)

    @property
    def llm(self) -> type[LLM] | None:
        return self._load(llms, self.llm_name) if self.llm_name else None

    @property
    def embedding(self) -> type[EmbeddingModel] | None:
        return self._load(embeddings, self.embedding_name) if self.embedding_name else None

    def _load(self, package: ModuleType, name: str) -> Any:
        try:
            if self.module is not None:
                later = _later.get()
                if later is None:
                    import_module(self.module)
                else:
                    _check_installed(self.module)
                    later.add(self.module)
            return getattr(package, name)
        except ModuleNotFoundError as e:
            if self.sdk is None or (e.name or "").split(".")[0] == "modulus":
                raise
            raise MissingSDK(f"{name} needs the Python package `{self.sdk}`, which isn't installed or is incomplete "
                             f"({e}): run `pip install '{self.sdk}'` in Modulus's environment", name=e.name) from e


BACKENDS = {
    "openai": Backend("OpenAIProvider", "OpenAILLM", "OpenAIEmbeddingModel", sdk="openai", module="openai",
                      key_env=("OPENAI_API_KEY",)),
    "anthropic": Backend("AnthropicProvider", "AnthropicLLM", None, sdk="anthropic", module="anthropic",
                         requires_api_key=False, key_env=("ANTHROPIC_API_KEY",)),
    "ollama": Backend("OllamaProvider", "OllamaLLM", "OllamaEmbeddingModel", sdk="ollama", module="ollama",
                      requires_api_key=False),
    "gemini": Backend("GeminiProvider", "GeminiLLM", "GeminiEmbeddingModel", sdk="google-genai",
                      module="google.genai", key_env=("GEMINI_API_KEY", "GOOGLE_API_KEY")),
    "anthropic-vertex": Backend("AnthropicVertexProvider", "AnthropicLLM", None, sdk="anthropic[vertex]",
                                module="anthropic", requires_api_key=False),
    "vertex": Backend("VertexProvider", "GeminiLLM", "GeminiEmbeddingModel", sdk="google-genai",
                      module="google.genai", requires_api_key=False),
    # Claude Code on this machine, signed in with `claude /login` (or ANTHROPIC_API_KEY): no key on the block
    "claude_code": Backend("ClaudeCodeProvider", "ClaudeCodeLLM", None, requires_api_key=False),
    "vllm": Backend("VLLMProvider", "VLLMLLM", "VLLMEmbeddingModel", sdk="openai", module="openai",
                    requires_api_key=False, key_env=("VLLM_API_KEY",)),
}


def get_backend(provider_type: str) -> Backend:
    backend = BACKENDS.get(provider_type)
    if backend is None:
        raise NotImplementedError(
            f"Provider type `{provider_type}` is not supported (available: {', '.join(BACKENDS)})"
        )
    return backend
