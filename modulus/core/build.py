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
from modulus.core.resources.memory import LocalConversationMemory, LocalMemory, Memory

VECTOR_MEMORY_TYPES = {"local"}
CONVERSATION_MEMORY_TYPES = {"conversation"}
MEMORY_TYPES = VECTOR_MEMORY_TYPES | CONVERSATION_MEMORY_TYPES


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


def memory_path(memory_config) -> Optional[str]:
    """Folder a vector memory persists to (relative to the config), or None if it lives in RAM only."""
    if memory_config.persist is False:
        return None
    base = memory_config.params.get("path") or os.path.join(".modulus", "memory", memory_config.name)
    return os.path.join(base, memory_config.namespace) if memory_config.namespace else base


def build_memories(config_data: Dict[str, Any], embeddings: Dict[str, EmbeddingModel]) -> Dict[str, Memory]:
    memories: Dict[str, Memory] = {}
    for name, memory_config in config_data.get("memory", {}).items():
        params = memory_config.params
        if memory_config.type in CONVERSATION_MEMORY_TYPES:
            memories[name] = LocalConversationMemory(
                name,
                max_turns=int(params.get("max_turns", 20)),
                ttl_minutes=float(params.get("ttl_minutes", 60)),
            )
        elif memory_config.type in VECTOR_MEMORY_TYPES:
            embedder = embeddings.get(memory_config.embedding or "")
            if embedder is None:
                raise ValueError(f"Memory '{name}' needs an `embedding` that names an [embedding.<name>] block")
            memories[name] = LocalMemory(
                name, embedder,
                path=memory_path(memory_config),
                top_k=int(params.get("top_k", 4)),
                min_score=float(params.get("min_score", 0.3)),
                max_items=int(params.get("max_items", 5000)),
                read_only=bool(params.get("read_only", False)),
            )
        else:
            raise NotImplementedError(f"Memory '{name}' has unsupported type `{memory_config.type}` "
                                      f"(available: {', '.join(sorted(MEMORY_TYPES))})")
    return memories


def sync_memory_sources(config_data: Dict[str, Any], memories: Dict[str, Memory]) -> None:
    """Load each vector memory's `sources` files, skipping ones that haven't changed."""
    for name, memory_config in config_data.get("memory", {}).items():
        sources = memory_config.params.get("sources")
        memory = memories.get(name)
        if not sources or not isinstance(memory, LocalMemory):
            continue
        stats = memory.sync_sources([str(s) for s in sources])
        print(f"[modulus] memory {name}: {stats['files']} source file(s), {stats['updated']} indexed "
              f"({stats['chunks']} chunks), {stats['unchanged']} unchanged, {stats['removed']} removed")


def ollama_models(config_data: Dict[str, Any]) -> Dict[str, set]:
    """Map each ollama provider name -> set of model names that the config uses on it."""
    wanted: Dict[str, set] = {}
    for section in ("llm", "embedding"):
        for resource in config_data.get(section, {}).values():
            provider_config = config_data.get("provider", {}).get(resource.provider)
            if provider_config is not None and provider_config.type == "ollama":
                wanted.setdefault(resource.provider, set()).add(resource.model)
    return wanted
