import os

from modulus.core.build import (CONVERSATION_MEMORY_TYPES, MEMORY_TYPES, VECTOR_MEMORY_TYPES, build_providers,
                                memory_path, ollama_models)
from modulus.core.parser import TomlParser
from modulus.core.resources.agent import REMEMBER_MODES
from modulus.core.resources.registry import BACKENDS
from modulus.core.resources.tool import TOOL_NAME_PATTERN


def verify_provider(resources, config):
    for resource_name, resource in resources.items():
        backend = BACKENDS.get(resource.type)
        if backend is None:
            print(f"Provider '{resource_name}' has unsupported type '{resource.type}' "
                  f"(available: {', '.join(BACKENDS)})")
            return False

        if backend.requires_api_key and not resource.api_key:
            print(f"Provider '{resource_name}' of type '{resource.type}' requires an 'api_key'")
            return False

    return True


def verify_llm(resources, config):
    for resource_name in resources:
        resource = resources.get(resource_name)

        provider = config.get("provider", {}).get(resource.provider)
        if provider is None:
            print(f"LLM '{resource_name}' references non-existent provider '{resource.provider}'")
            return False

        backend = BACKENDS.get(provider.type)
        if backend is not None and backend.llm is None:
            print(f"LLM '{resource_name}' uses provider '{resource.provider}', "
                  f"but type '{provider.type}' does not support llms")
            return False

    return True


def verify_embedding(resources, config):
    for resource_name in resources:
        resource = resources.get(resource_name)

        provider = config.get("provider", {}).get(resource.provider)
        if provider is None:
            print(f"Embedding '{resource_name}' references non-existent provider '{resource.provider}'")
            return False

        backend = BACKENDS.get(provider.type)
        if backend is not None and backend.embedding is None:
            print(f"Embedding '{resource_name}' uses provider '{resource.provider}', "
                  f"but type '{provider.type}' does not support embeddings")
            return False

    return True

    return True


MEMORY_NUMBERS = {
    "local": {"top_k": int, "min_score": (int, float), "max_items": int},
    "conversation": {"max_turns": int, "ttl_minutes": (int, float)},
}


def verify_memory(resources, config):
    if resources is None:
        return True

    paths = {}
    for resource_name in resources:
        resource = resources.get(resource_name)

        if resource.type not in MEMORY_TYPES:
            print(f"Memory '{resource_name}' has unsupported type '{resource.type}' "
                  f"(available: {', '.join(sorted(MEMORY_TYPES))})")
            return False

        if "embedding_model" in resource.params:
            print(f"Memory '{resource_name}' uses 'embedding_model', which is no longer supported: "
                  f"define an [embedding.<name>] block and set embedding = \"<name>\"")
            return False

        for key, expected in MEMORY_NUMBERS[resource.type].items():
            value = resource.params.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, expected) or value < 0):
                print(f"Memory '{resource_name}' has invalid '{key}': expected a positive number")
                return False

        if resource.type in CONVERSATION_MEMORY_TYPES:
            if resource.embedding is not None:
                print(f"Memory '{resource_name}' is a conversation memory, which doesn't use an embedding")
                return False
            continue

        embedding = resource.embedding

        if embedding is None:
            print(f"Memory '{resource_name}' needs an 'embedding' (the name of an [embedding.<name>] block)")
            return False

        if config.get("embedding", {}).get(embedding) is None:
            print(f"Memory '{resource_name}' references non-existent embedding '{embedding}'")
            return False

        sources = resource.params.get("sources")
        if sources is not None and (not isinstance(sources, list) or not all(isinstance(x, str) for x in sources)):
            print(f"Memory '{resource_name}' has invalid 'sources': expected a list of file paths or globs")
            return False

        path = memory_path(resource)
        if path is not None:
            other = paths.setdefault(os.path.normpath(path), resource_name)
            if other != resource_name:
                print(f"Memories '{other}' and '{resource_name}' would both store their data in '{path}'; "
                      f"give one a different 'path' or 'namespace'")
                return False

    return True

def verify_tool(resources, config):
    if resources is None:
        return True

    for resource_name in resources:
        resource = resources.get(resource_name)

        if not TOOL_NAME_PATTERN.match(resource_name):
            print(f"Tool '{resource_name}' has an invalid name: tool names may only contain "
                  f"letters, digits, '_' and '-' (max 64 characters)")
            return False

        if resource.type not in ["function", "api", "vector_lookup", "memory_write"]:
            print(f"Tool '{resource_name}' references unavailable type '{resource.type}'")
            return False

        if resource.type == "function":
            function = resource.params.get("function")
            if not isinstance(function, str) or "." not in function:
                print(f"Tool '{resource_name}' needs a 'function' like \"functions/foo.foofn\"")
                return False
            module_path = function.rsplit(".", 1)[0]
            if not function.startswith("@builtin:") and not os.path.isfile(module_path + ".py"):
                print(f"Tool '{resource_name}' references missing file '{module_path}.py'")
                return False

        if resource.type in ("vector_lookup", "memory_write"):
            memory = resource.params.get("memory")
            if memory is None:
                print(f"Tool '{resource_name}' of type '{resource.type}' needs a 'memory'")
                return False
            memory_config = config.get("memory", {}).get(memory)
            if memory_config is None:
                print(f"Tool '{resource_name}' references non-existent memory '{memory}'")
                return False
            if memory_config.type not in VECTOR_MEMORY_TYPES:
                print(f"Tool '{resource_name}' of type '{resource.type}' needs a vector memory, "
                      f"but '{memory}' is a {memory_config.type} memory")
                return False

    return True


def verify_prompt(prompt: str) -> bool:
    if prompt.startswith("@file:"):
        file_path = prompt[len("@file:"):]
        return os.path.isfile(file_path)
    return True


def verify_agent(resources, config):
    if resources is None:
        return True

    for resource_name in resources:
        resource = resources.get(resource_name)

        llm = resource.llm

        if config.get("llm", {}).get(llm) is None:
            print(f"Agent '{resource_name}' references non-existent LLM '{llm}'")
            return False

        tools = resource.tools

        for tool in tools:
            if config.get("tool", {}).get(tool) is None:
                print(f"Agent '{resource_name}' references non-existent tool '{tool}'")
                return False

        conversations = 0
        for memory in resource.memory:
            memory_config = config.get("memory", {}).get(memory)
            if memory_config is None:
                print(f"Agent '{resource_name}' references non-existent memory '{memory}'")
                return False
            conversations += memory_config.type in CONVERSATION_MEMORY_TYPES

        if conversations > 1:
            print(f"Agent '{resource_name}' has more than one conversation memory; use one")
            return False

        remember = resource.params.get("remember")
        if remember is not None and remember not in REMEMBER_MODES:
            print(f"Agent '{resource_name}' has invalid 'remember' value '{remember}' "
                  f"(use {' or '.join(repr(m) for m in REMEMBER_MODES)})")
            return False

        prompt = resource.prompt
        if not verify_prompt(prompt):
            print(f"Agent '{resource_name}' has invalid prompt: {prompt}")
            return False

    return True


def verify_task(resources, config):
    if resources is None:
        return True

    for resource_name in resources:
        resource = resources.get(resource_name)

        flow = resource.flow

        for agent in flow:
            if config.get("agent", {}).get(agent) is None:
                print(f"Task '{resource_name}' references non-existent agent '{agent}'")
                return False

    return True


def verify_deployment(resources, config):
    if resources is None:
        return True

    for resource_name in resources:
        resource = resources.get(resource_name)

        expose = resource.expose

        for task in expose:
            task = task.removeprefix("task.")
            if config.get("task", {}).get(task) is None:
                print(f"Deployment '{resource_name}' references non-existent expose task '{task}'")
                return False

    return True


def verify_ollama_online(config) -> bool:
    """Check that every Ollama server is reachable and has the models the config uses."""
    wanted = ollama_models(config)
    if not wanted:
        return True

    providers = build_providers(config)
    ok = True
    for provider_name, models in wanted.items():
        provider = providers[provider_name]
        try:
            available = provider.list_models()
        except Exception as e:
            print(f"Provider '{provider_name}': cannot reach Ollama at {provider.host} ({e})")
            ok = False
            continue

        for model in sorted(models - available):
            print(f"Provider '{provider_name}': model '{model}' is not pulled (run `modulus apply`)")
            ok = False

    return ok


def verify_config(config) -> bool:
    """Run every offline check against a parsed config, printing the first problem in each section."""
    verified = True
    for resource_type, resources in config.items():
        if resource_type == "llm":
            verified = verified and verify_llm(resources, config)
        elif resource_type == "memory":
            verified = verified and verify_memory(resources, config)
        elif resource_type == "embedding":
            verified = verified and verify_embedding(resources, config)
        elif resource_type == "tool":
            verified = verified and verify_tool(resources, config)
        elif resource_type == "agent":
            verified = verified and verify_agent(resources, config)
        elif resource_type == "task":
            verified = verified and verify_task(resources, config)
        elif resource_type == "deployment":
            verified = verified and verify_deployment(resources, config)
        elif resource_type == "provider":
            verified = verified and verify_provider(resources, config)

    return verified


def verify(online: bool = False):
    config_file = "modulus.toml"
    parser = TomlParser()
    config = parser.parse(config_file)
    verified = verify_config(config)

    if verified and online:
        verified = verify_ollama_online(config)

    if not verified:
        print("\nModulus config file is not valid")
    else:
        print("\nModulus config file is valid")
