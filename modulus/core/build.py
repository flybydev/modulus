"""
Builds runtime provider / LLM / embedding objects from parsed config.
Shared by `run`, `apply`, and `verify`.
"""
import os
from typing import Any, Dict, Optional

from modulus.core.resources.registry import get_backend
from modulus.core.resources.provider import Provider
from modulus.core.resources.llm import LLM
from modulus.core.resources.embedding import EmbeddingModel


def resolve_value(value: Optional[str], config_data: Dict[str, Any]) -> Optional[str]:
    """Resolve `@env:NAME` and `@var:NAME` references; return other values unchanged."""
    if not isinstance(value, str):
        return value

    if value.startswith("@env:"):
        return os.environ.get(value[len("@env:"):])

    if value.startswith("@var:"):
        vars_config = config_data.get("vars", {}).get("vars")
        if vars_config is None:
            return None
        return vars_config.values.get(value[len("@var:"):])

    return value


def build_providers(config_data: Dict[str, Any]) -> Dict[str, Provider]:
    providers = {}
    for name, provider_config in config_data.get("provider", {}).items():
        backend = get_backend(provider_config.type)
        api_key = resolve_value(provider_config.api_key, config_data)
        providers[name] = backend.provider(api_key, provider_config.params)
    return providers


def _provider_type(config_data: Dict[str, Any], provider_name: str, owner: str) -> str:
    provider_config = config_data.get("provider", {}).get(provider_name)
    if provider_config is None:
        raise ValueError(f"{owner} references non-existent provider '{provider_name}'")
    return provider_config.type


def build_llms(config_data: Dict[str, Any], providers: Dict[str, Provider]) -> Dict[str, LLM]:
    llms = {}
    for name, llm_config in config_data.get("llm", {}).items():
        provider_type = _provider_type(config_data, llm_config.provider, f"LLM '{name}'")
        backend = get_backend(provider_type)
        if backend.llm is None:
            raise NotImplementedError(f"Provider type `{provider_type}` does not support LLMs (llm.{name})")

        main_params = {"temperature": llm_config.temperature, "max_tokens": llm_config.max_tokens}
        llms[name] = backend.llm(providers[llm_config.provider], llm_config.model, main_params | llm_config.params)
    return llms


def build_embeddings(config_data: Dict[str, Any], providers: Dict[str, Provider]) -> Dict[str, EmbeddingModel]:
    embeddings = {}
    for name, embedding_config in config_data.get("embedding", {}).items():
        provider_type = _provider_type(config_data, embedding_config.provider, f"Embedding '{name}'")
        backend = get_backend(provider_type)
        if backend.embedding is None:
            raise NotImplementedError(
                f"Provider type `{provider_type}` does not support embeddings (embedding.{name})"
            )

        embeddings[name] = backend.embedding(providers[embedding_config.provider], embedding_config.model)
    return embeddings


def ollama_models(config_data: Dict[str, Any]) -> Dict[str, set]:
    """Map each ollama provider name -> set of model names that the config uses on it."""
    wanted: Dict[str, set] = {}
    for section in ("llm", "embedding"):
        for resource in config_data.get(section, {}).values():
            provider_config = config_data.get("provider", {}).get(resource.provider)
            if provider_config is not None and provider_config.type == "ollama":
                wanted.setdefault(resource.provider, set()).add(resource.model)
    return wanted
