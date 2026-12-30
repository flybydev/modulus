# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import ast
import os
from collections.abc import Iterator
from pathlib import Path

from modulus.core.build import (
    CONVERSATION_MEMORY_TYPES,
    MEMORY_TYPES,
    NOTES_MEMORY_TYPES,
    VECTOR_MEMORY_TYPES,
    memory_path,
)
from modulus.core.resources.registry import BACKENDS
from modulus.core.resources.tool import TOOL_NAME_PATTERN


def one_of(names, limit: int = 8) -> str:
    """", or use one of: a, b, c" when there are any, to end a message about a name that doesn't exist."""
    names = sorted(names)
    if not names:
        return ""
    shown = ", ".join(names[:limit]) + (f" (and {len(names) - limit} more)" if len(names) > limit else "")
    return f", or use one of: {shown}"


def function_problem(function: str) -> str | None:
    """
    What's wrong with a "functions/<file>.<function>" reference, if anything: its form, a file that
    doesn't exist yet, or a file without that function (found without running the file).
    """
    if "." not in function:
        return f'should name a file and a function, like "functions/tools.{function or "fn"}"'
    module, name = function.rsplit(".", 1)
    if "/" not in module and "." in module:
        # functions.weather.get_weather: the file is a path, so its folders are separated by /
        return (f'"{function}" should be a path, then the function: "{module.replace(".", "/")}.{name}" '
                f'(a / between the folder and the file)')
    if not os.path.isfile(module + ".py"):
        return f"{module}.py doesn't exist yet: create it, with a function {name} in it"
    try:
        tree = ast.parse(Path(module + ".py").read_text(encoding="utf-8"))
    except (OSError, SyntaxError) as e:
        return f"{module}.py can't be read: {e}"
    defined = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    defined += [t.id for n in tree.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)]
    if name not in defined and not any(isinstance(n, (ast.Import, ast.ImportFrom)) and
                                       any((a.asname or a.name) == name for a in n.names) for n in tree.body):
        has = [n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
               and not n.name.startswith("_")]
        return f"{module}.py has no function {name}" + (f" (it has: {', '.join(has)})" if has else "")
    return None


def setting_problem(value) -> str | None:
    """What's wrong with a setting that names a function, whatever its type, if anything."""
    if not isinstance(value, str) or "." not in value:
        return "it should be \"functions/<file>.<function>\""
    return function_problem(value)


def positive_number(value) -> bool:
    """True for a number above 0, and for no value at all (the setting is optional)."""
    return value is None or (isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0)


def provider_key(resource, config):
    """Whether the provider has a key configured: its own api_key, or <TYPE>_API_KEY in [vars] (set or not yet)."""
    defined = config.get("vars", {}).get("vars")
    return resource.api_key or (defined is not None and defined.values.get(f"{resource.type.upper()}_API_KEY"))


def unresolved(value) -> str | None:
    """Why a `@var:` / `@env:` reference left as written (project.resolve couldn't) has no value, or None."""
    if isinstance(value, str) and value.startswith("@var:"):
        return f"modulus.toml's [vars] has no {value[len('@var:'):]}"
    if isinstance(value, str) and value.startswith("@env:"):
        return f"the environment variable {value[len('@env:'):]} isn't set"
    return None


def _setting(value, config):
    """A provider setting with @var: and @env: resolved, as build_providers resolves it."""
    if isinstance(value, str) and value.startswith("@var:"):
        defined = config.get("vars", {}).get("vars")
        return defined.values.get(value[len("@var:"):]) if defined is not None else None
    if isinstance(value, str) and value.startswith("@env:"):
        return os.environ.get(value[len("@env:"):])
    return value


def verify_provider(resources, config) -> Iterator[str]:
    for resource_name, resource in resources.items():
        backend = BACKENDS.get(resource.type)
        if unresolved(resource.type):
            yield f"Provider '{resource_name}' sets type = \"{resource.type}\", but {unresolved(resource.type)}"
        elif backend is None:
            yield (f"Provider '{resource_name}' has unsupported type '{resource.type}' "
                   f"(available: {', '.join(BACKENDS)})")
        elif resource.type == "vertex" and not resource.api_key and not _setting(resource.params.get("project"), config) \
                and not os.environ.get("GOOGLE_CLOUD_PROJECT"):
            # Without a project the request fails when it's made, deep inside a flow
            via = f" ({resource.params['project'][len('@var:'):]} in modulus.toml)" \
                if str(resource.params.get("project", "")).startswith("@var:") else ""
            yield (f"Provider '{resource_name}' of type 'vertex' needs a Google Cloud project: set project{via}, "
                   f"or GOOGLE_CLOUD_PROJECT in the environment")
        elif resource.type == "anthropic-vertex" and not resource.api_key \
                and not _setting(resource.params.get("project"), config) \
                and not os.environ.get("GOOGLE_CLOUD_PROJECT") and not os.environ.get("ANTHROPIC_VERTEX_PROJECT_ID"):
            via = f" ({resource.params['project'][len('@var:'):]} in modulus.toml)" \
                if str(resource.params.get("project", "")).startswith("@var:") else ""
            yield (f"Provider '{resource_name}' of type 'anthropic-vertex' needs a Google Cloud project: set project{via}, "
                   f"or GOOGLE_CLOUD_PROJECT / ANTHROPIC_VERTEX_PROJECT_ID in the environment")
        elif resource.type == "anthropic":
            import sys

            from modulus.core import setup_detect
            setup_mod = sys.modules.get("modulus.cli.setup")
            signed_in = getattr(setup_mod, "anthropic_signed_in", None) or setup_detect.anthropic_signed_in
            has_env = any(os.environ.get(k) for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"))
            has_profile = bool(_setting(resource.params.get("profile"), config))
            # Asked last: it imports the SDK, which takes longer than the rest of the checks
            if not provider_key(resource, config) and not has_env and not has_profile and not signed_in():
                yield (f"Provider '{resource_name}' of type 'anthropic' requires an 'api_key', "
                       f"ANTHROPIC_API_KEY in modulus.toml's [vars] or the environment, or `ant auth login`")
        elif backend.requires_api_key and not provider_key(resource, config) and not any(os.environ.get(k) for k in backend.key_env):
            also = f" (or set {' or '.join(backend.key_env)} in the environment)" if backend.key_env else ""
            yield (f"Provider '{resource_name}' of type '{resource.type}' requires an 'api_key', or "
                   f"{resource.type.upper()}_API_KEY in modulus.toml's [vars]{also}")
        defined = config.get("vars", {}).get("vars")
        for key, value in resource.params.items():
            if isinstance(value, str) and value.startswith("@var:") and defined is not None and \
                    value[len("@var:"):] not in defined.values:
                yield (f"Provider '{resource_name}' sets {key} = \"{value}\", but modulus.toml's [vars] "
                       f"has no {value[len('@var:'):]}")


def verify_llm(resources, config) -> Iterator[str]:
    for resource_name, resource in resources.items():
        fallback = resource.params.get("fallback")
        if fallback is not None and (fallback == resource_name or fallback not in resources):
            yield (f"LLM '{resource_name}' has fallback = {fallback!r}, which "
                   + ("is itself" if fallback == resource_name else "isn't an [llm.<name>] block in this file")
                   + ": name another [llm.<name>] block")
        if unresolved(resource.model):
            yield f"LLM '{resource_name}' sets model = \"{resource.model}\", but {unresolved(resource.model)}"
        provider = config.get("provider", {}).get(resource.provider)
        if provider is None:
            yield (f"LLM '{resource_name}' references non-existent provider '{resource.provider}': add a "
                   f"[provider.{resource.provider}] block{one_of(config.get('provider', {}))}")
            continue
        backend = BACKENDS.get(provider.type)
        if backend is not None and backend.llm_name is None:
            yield (f"LLM '{resource_name}' uses provider '{resource.provider}', "
                   f"but type '{provider.type}' does not support llms")


def verify_embedding(resources, config) -> Iterator[str]:
    for resource_name, resource in resources.items():
        if unresolved(resource.model):
            yield f"Embedding '{resource_name}' sets model = \"{resource.model}\", but {unresolved(resource.model)}"
        provider = config.get("provider", {}).get(resource.provider)
        if provider is None:
            yield (f"Embedding '{resource_name}' references non-existent provider '{resource.provider}': add a "
                   f"[provider.{resource.provider}] block{one_of(config.get('provider', {}))}")
            continue
        backend = BACKENDS.get(provider.type)
        if backend is not None and backend.embedding_name is None:
            yield (f"Embedding '{resource_name}' uses provider '{resource.provider}', "
                   f"but type '{provider.type}' does not support embeddings")


MEMORY_NUMBERS = {
    "local": {"top_k": int, "min_score": (int, float), "max_items": int},
    "conversation": {"max_turns": int, "ttl_minutes": (int, float)},
    "notes": {"max_index_lines": int, "max_index_chars": int},
}


def verify_memory(resources, config, agent: str = "", paths=None) -> Iterator[str]:
    # Folders vector memories store data in, across every agent: two memories can't share one
    paths = {} if paths is None else paths
    for resource_name, resource in resources.items():
        if resource.type not in MEMORY_TYPES:
            yield (f"Memory '{resource_name}' has unsupported type '{resource.type}' "
                   f"(available: {', '.join(sorted(MEMORY_TYPES))})")
            continue

        if "embedding_model" in resource.params:
            yield (f"Memory '{resource_name}' uses 'embedding_model', which is no longer supported: "
                   f"define an [embedding.<name>] block and set embedding = \"<name>\"")
            continue

        bad_number = next((key for key, expected in MEMORY_NUMBERS[resource.type].items()
                           if (value := resource.params.get(key)) is not None
                           and (isinstance(value, bool) or not isinstance(value, expected) or value < 0)), None)
        if bad_number:
            yield f"Memory '{resource_name}' has invalid '{bad_number}': expected a positive number"
            continue

        if resource.type in CONVERSATION_MEMORY_TYPES:
            if resource.embedding is not None:
                yield f"Memory '{resource_name}' is a conversation memory, which doesn't use an embedding"
            continue

        if resource.type in NOTES_MEMORY_TYPES:
            if resource.embedding is not None:
                yield f"Memory '{resource_name}' is a notes memory, which doesn't use an embedding"
            scope = resource.params.get("scope")
            if scope is not None and scope not in ("repo", "global"):
                yield f"Memory '{resource_name}' has invalid scope '{scope}': expected 'repo' or 'global'"
            continue

        embedding = resource.embedding
        if embedding is None:
            yield f"Memory '{resource_name}' needs an 'embedding' (the name of an [embedding.<name>] block)"
            continue
        if config.get("embedding", {}).get(embedding) is None:
            yield f"Memory '{resource_name}' references non-existent embedding '{embedding}'"
            continue

        sources = resource.params.get("sources")
        if sources is not None and (not isinstance(sources, list) or not all(isinstance(x, str) for x in sources)):
            yield f"Memory '{resource_name}' has invalid 'sources': expected a list of file paths or globs"
            continue

        path = memory_path(resource, agent)
        if path is not None:
            owner = f"{agent}/{resource_name}" if agent else resource_name
            other = paths.setdefault(os.path.normpath(path), owner)
            if other != owner:
                yield (f"Memories '{other}' and '{owner}' would both store their data in '{path}'; "
                       f"give one a different 'path' or 'namespace'")


def verify_tool(resources, config) -> Iterator[str]:
    for resource_name, resource in resources.items():
        if not TOOL_NAME_PATTERN.match(resource_name):
            yield (f"Tool '{resource_name}' has an invalid name: tool names may only contain "
                   f"letters, digits, '_' and '-' (max 64 characters)")
            continue

        if resource.type not in ["function", "api", "vector_lookup", "memory_write", "notes", "agent", "mcp"]:
            yield f"Tool '{resource_name}' references unavailable type '{resource.type}'"
            continue

        if resource.type == "mcp":
            from modulus.core.resources.mcp import check_settings
            problem = check_settings(resource.params)
            if problem:
                yield f"MCP tool '{resource_name}' {problem}"
            approve = resource.params.get("approve")
            if approve is not None and (problem := setting_problem(approve)):
                yield f"MCP tool '{resource_name}' has approve = {approve!r}, which can't be used: {problem}"

        if resource.type == "function":
            function = resource.params.get("function")
            if not isinstance(function, str) or "." not in function:
                yield f"Tool '{resource_name}' needs a 'function' like \"functions/foo.foofn\""
                continue
            problem = None if function.startswith("@builtin:") else function_problem(function)
            if problem:
                yield f"Tool '{resource_name}' runs {function}, but {problem}"

        if resource.type in ("vector_lookup", "memory_write"):
            memory = resource.params.get("memory")
            if memory is None:
                yield f"Tool '{resource_name}' of type '{resource.type}' needs a 'memory'"
                continue
            memory_config = config.get("memory", {}).get(memory)
            if memory_config is None:
                yield f"Tool '{resource_name}' references non-existent memory '{memory}'"
            elif memory_config.type not in VECTOR_MEMORY_TYPES:
                yield (f"Tool '{resource_name}' of type '{resource.type}' needs a vector memory, "
                       f"but '{memory}' is a {memory_config.type} memory")

        if resource.type == "notes":
            memory = resource.params.get("memory")
            if memory is None:
                yield f"Tool '{resource_name}' of type 'notes' needs a 'memory'"
                continue
            memory_config = config.get("memory", {}).get(memory)
            if memory_config is None:
                yield f"Tool '{resource_name}' references non-existent memory '{memory}'"
            elif memory_config.type not in NOTES_MEMORY_TYPES:
                yield (f"Tool '{resource_name}' of type 'notes' needs a notes memory, "
                       f"but '{memory}' is a {memory_config.type} memory")


def verify_prompt(prompt: str) -> bool:
    if prompt.startswith("@file:"):
        file_path = prompt[len("@file:"):]
        return os.path.isfile(file_path)
    return True
