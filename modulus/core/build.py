# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Builds runtime objects (providers, LLMs, memories, tools, agents, flows) from a parsed project.
Shared by `run`, `apply`, and `verify`.

The provider / LLM / embedding / memory functions take one agent's blocks (Project.agent_resources).
"""
import hashlib
import importlib.util
import os
import re
import sys
from collections.abc import Iterable
from dataclasses import replace
from pathlib import Path
from typing import Any

from modulus.core.models.flow import clean_title
from modulus.core.resources.agent.structured import load_schema
from modulus.core.resources.embedding import EmbeddingModel
from modulus.core.resources.llm import LLM
from modulus.core.resources.llm.prices import price_for
from modulus.core.resources.memory import ConversationStore, LocalConversationMemory, Memory, NotesMemory
from modulus.core.resources.memory.tools import MemoryWriteTool, VectorLookupTool, notes_tools
from modulus.core.resources.provider import Provider
from modulus.core.resources.registry import get_backend
from modulus.core.resources.tool import Function, Tool

# Conversation and notes memories that agents share (`shared = "<name>"`), by that name, across every agent built.
# A conversation: (what its store was built from, the store, {signature: the memory with those reader's settings})
_shared_conversations: dict[str, tuple[str, ConversationStore, dict[str, Memory]]] = {}
_shared_notes: dict[str, Any] = {}

VECTOR_MEMORY_TYPES = {"local"}
CONVERSATION_MEMORY_TYPES = {"conversation"}
NOTES_MEMORY_TYPES = {"notes"}
MEMORY_TYPES = VECTOR_MEMORY_TYPES | CONVERSATION_MEMORY_TYPES | NOTES_MEMORY_TYPES


def read_secret_file(reference: str) -> str | None:
    """
    A value kept in a file: "path" (the file's first line) or "path#NAME" (NAME from a .env file:
    NAME=value lines). None when the file or the name isn't there. ~ is the home folder.
    """
    path, _, name = reference.partition("#")
    try:
        text = open(os.path.expanduser(path.strip()), encoding="utf-8").read()
    except OSError:
        return None
    if not name:
        return next((line.strip() for line in text.splitlines() if line.strip()), None)
    for line in text.splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and key.strip() == name.strip():
            return value.strip().strip("'\"") or None
    return None


def resolve_value(value: str | None, config_data: dict[str, Any], depth: int = 0) -> str | None:
    """
    Resolve `@env:NAME`, `@var:NAME` and `@file:path[#NAME]` references (a var can hold another
    reference, so `PROVIDER_STRONG = "@var:PROVIDER"` works); return other values unchanged.
    """
    if not isinstance(value, str) or depth > 5:
        return value

    if value.startswith("@env:"):
        return os.environ.get(value[len("@env:"):])

    if value.startswith("@file:"):
        return read_secret_file(value[len("@file:"):])

    if value.startswith("@var:"):
        vars_config = config_data.get("vars", {}).get("vars")
        if vars_config is None:
            return None
        return resolve_value(vars_config.values.get(value[len("@var:"):]), config_data, depth + 1)

    return value


def provider_key(provider_config, config_data: dict[str, Any]) -> str | None:
    """
    A provider's API key: its own api_key, else <TYPE>_API_KEY from [vars] (like ANTHROPIC_API_KEY =
    "@file:~/.modulus/.secrets/anthropic.key"), else None, and the provider's SDK looks in its usual
    environment variable.
    """
    if provider_config.api_key:
        return resolve_value(provider_config.api_key, config_data)
    vars_config = config_data.get("vars", {}).get("vars")
    shared = vars_config.values.get(f"{provider_config.type.upper()}_API_KEY") if vars_config else None
    return resolve_value(shared, config_data)


def build_providers(config_data: dict[str, Any]) -> dict[str, Provider]:
    providers = {}
    for name, provider_config in config_data.get("provider", {}).items():
        backend = get_backend(provider_config.type)
        api_key = provider_key(provider_config, config_data)
        # Other settings can come from the environment or [vars] too: base_url = "@var:OLLAMA_URL"; an empty one is unset
        params = {key: resolve_value(value, config_data) for key, value in provider_config.params.items()}
        providers[name] = backend.provider(api_key, {k: v for k, v in params.items() if v not in (None, "")})  # type: ignore[call-arg]  # backend.provider factory
    return providers


def _provider_type(config_data: dict[str, Any], provider_name: str, owner: str) -> str:
    provider_config = config_data.get("provider", {}).get(provider_name)
    if provider_config is None:
        raise ValueError(f"{owner} references non-existent provider '{provider_name}'")
    return provider_config.type


def build_llms(config_data: dict[str, Any], providers: dict[str, Provider]) -> dict[str, LLM]:
    llms = {}
    for name, llm_config in config_data.get("llm", {}).items():
        provider_type = _provider_type(config_data, llm_config.provider, f"LLM '{name}'")
        backend = get_backend(provider_type)
        if backend.llm is None:
            raise NotImplementedError(f"Provider type `{provider_type}` does not support LLMs (llm.{name})")

        main_params = {"temperature": llm_config.temperature, "max_tokens": llm_config.max_tokens}
        # Settings like effort can come from [vars] (effort = "@var:EFFORT_STRONG"); an empty one is unset
        params = {k: resolve_value(v, config_data) for k, v in llm_config.params.items()}
        params = {k: v for k, v in params.items() if v not in (None, "") and k != "fallback"}
        llms[name] = backend.llm(providers[llm_config.provider], llm_config.model, main_params | params)
        vars_config = config_data.get("vars", {}).get("vars")
        llms[name].price = price_for(llm_config.model, llm_config.params, vars_config.prices if vars_config else None)
    # The model an agent turns to when this one fails with an error worth trying again (see Agent)
    for name, llm_config in config_data.get("llm", {}).items():
        fallback = llm_config.params.get("fallback")
        if fallback in llms and fallback != name:
            llms[name].fallback = llms[fallback]
    return llms


def build_embeddings(config_data: dict[str, Any], providers: dict[str, Provider]) -> dict[str, EmbeddingModel]:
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


def memory_path(memory_config, agent: str) -> str | None:
    """Folder a vector memory persists to (relative to the project), or None if it lives in RAM only."""
    if memory_config.persist is False:
        return None
    base = memory_config.params.get("path") or os.path.join(".modulus", "memory", agent, memory_config.name)
    return os.path.join(base, memory_config.namespace) if memory_config.namespace else base


def memory_signature(config_data: dict[str, Any], memory_config) -> str:
    """Everything a memory is built from: two memories with the same signature are interchangeable."""
    embedding = config_data.get("embedding", {}).get(memory_config.embedding or "")
    provider = embedding and config_data.get("provider", {}).get(embedding.provider)
    return repr((memory_config, embedding, provider))


# What a conversation memory shows its own agent, which agents that share the conversation can set differently
_READER_SETTINGS = ("max_turns", "max_history_chars", "tool_result_chars")


def _store_signature(config_data: dict[str, Any], memory_config) -> str:
    """What decides how a shared conversation is kept: memories that agree on it hold the same sessions."""
    kept = {k: v for k, v in memory_config.params.items() if k not in _READER_SETTINGS}
    return memory_signature(config_data, replace(memory_config, params=kept))


def build_memories(config_data: dict[str, Any], embeddings: dict[str, EmbeddingModel], agent: str,
                   reuse: dict[str, Memory] | None = None) -> dict[str, Memory]:
    """
    `reuse` holds memories built earlier for this agent (by `modulus run` before a reload). One whose
    settings haven't changed is kept as it is, so conversations and loaded notes carry over.
    """
    memories: dict[str, Memory] = {}
    for name, memory_config in config_data.get("memory", {}).items():
        params = memory_config.params
        signature = memory_signature(config_data, memory_config)
        previous = (reuse or {}).get(name)
        if previous is not None and getattr(previous, "signature", None) == signature:
            memories[name] = previous
            continue
        if memory_config.type in CONVERSATION_MEMORY_TYPES:
            shared = params.get("shared")
            stored = _store_signature(config_data, memory_config)
            sharing = _shared_conversations.get(str(shared)) if shared else None
            if sharing is None or sharing[0] != stored:
                sharing = (stored, ConversationStore(), {})
            if signature in sharing[2]:
                memories[name] = sharing[2][signature]
                continue
            # Kept on disk only when asked (persist = true): conversations can hold anything people typed
            persist_path = None
            if memory_config.persist:
                persist_path = params.get("path") or os.path.join(".modulus", "memory", "conversations",
                                                                  str(shared) if shared else agent, name)
            memories[name] = LocalConversationMemory(
                name,
                max_turns=int(params.get("max_turns", 20)),
                ttl_minutes=float(params.get("ttl_minutes", 60)),
                shared=bool(shared),
                tool_result_chars=int(params.get("tool_result_chars", 300)),
                path=persist_path,
                max_history_chars=int(params["max_history_chars"]) if params.get("max_history_chars") else None,
                store=sharing[1],
            )
            if shared:
                sharing[2][signature] = memories[name]
                _shared_conversations[str(shared)] = sharing
        elif memory_config.type in NOTES_MEMORY_TYPES:
            shared = params.get("shared")
            existing = _shared_notes.get(str(shared)) if shared else None
            if existing is not None and existing.signature == signature:
                memories[name] = existing
                continue
            notes_path = params.get("path") or os.path.join(
                ".modulus", "memory", "notes", str(shared) if shared else agent, name,
            )
            memories[name] = NotesMemory(
                name,
                notes_path,
                scope=str(params.get("scope", "repo")),
                max_index_lines=int(params.get("max_index_lines", 200)),
                max_index_chars=int(params.get("max_index_chars", 8000)),
                read_only=bool(params.get("read_only", False)),
            )
            if shared:
                _shared_notes[str(shared)] = memories[name]
        elif memory_config.type in VECTOR_MEMORY_TYPES:
            embedder = embeddings.get(memory_config.embedding or "")
            if embedder is None:
                raise ValueError(f"Memory '{name}' needs an `embedding` that names an [embedding.<name>] block")
            # Imported here: it needs numpy, which most projects' agents don't
            from modulus.core.resources.memory import LocalMemory
            memories[name] = LocalMemory(
                name, embedder,
                path=memory_path(memory_config, agent),
                top_k=int(params.get("top_k", 4)),
                min_score=float(params.get("min_score", 0.3)),
                max_items=int(params.get("max_items", 5000)),
                read_only=bool(params.get("read_only", False)),
            )
        else:
            raise NotImplementedError(f"Memory '{name}' has unsupported type `{memory_config.type}` "
                                      f"(available: {', '.join(sorted(MEMORY_TYPES))})")
        memories[name].signature = signature  # type: ignore[attr-defined]  # dynamic memory signature
    return memories


def sync_memory_sources(config_data: dict[str, Any], memories: dict[str, Memory], agent: str = "") -> None:
    """Load each vector memory's `sources` files, skipping ones that haven't changed."""
    for name, memory_config in config_data.get("memory", {}).items():
        sources = memory_config.params.get("sources")
        memory = memories.get(name)
        if not sources:
            continue
        from modulus.core.resources.memory import LocalMemory
        if not isinstance(memory, LocalMemory):
            continue
        stats = memory.sync_sources([str(s) for s in sources])
        print(f"[modulus] memory {agent + '/' if agent else ''}{name}: {stats['files']} source file(s), {stats['updated']} indexed "
              f"({stats['chunks']} chunks), {stats['unchanged']} unchanged, {stats['removed']} removed")


def ollama_models(config_data: dict[str, Any]) -> dict[str, set]:
    """Map each ollama provider name -> set of model names that the agent uses on it."""
    wanted: dict[str, set] = {}
    for section in ("llm", "embedding"):
        for resource in config_data.get(section, {}).values():
            provider_config = config_data.get("provider", {}).get(resource.provider)
            if provider_config is not None and provider_config.type == "ollama":
                wanted.setdefault(resource.provider, set()).add(resource.model)
    return wanted


def ollama_servers(project, agent_names: Iterable[str]) -> list[tuple[Any, set[str], list[str]]]:
    """
    The Ollama servers the agents use, one entry per server address even when several agents
    define a provider for it: (provider, model names, ["agent/provider", ...]).
    """
    servers: dict[str, tuple[Any, set[str], list[str]]] = {}
    for agent_name in agent_names:
        if agent_name not in project.agents:
            continue
        resources = project.agent_resources(agent_name)
        wanted = ollama_models(resources)
        if not wanted:
            continue
        providers = build_providers({**resources, "provider": {n: resources["provider"][n] for n in wanted}})
        for provider_name, models in wanted.items():
            provider = providers[provider_name]
            entry = servers.setdefault(getattr(provider, "host"), (provider, set(), []))
            entry[1].update(models)
            entry[2].append(f"{agent_name}/{provider_name}")
    return list(servers.values())


# ----------------------------
# Prompts, tools, agents and flows
# ----------------------------

def model_family(model: str | None) -> str:
    """The family a model belongs to, from the letters its name starts with: claude, gemini, gpt, qwen, llama."""
    name = (model or "").lower().rsplit("/", 1)[-1]
    match = re.match(r"[a-z]+", name)
    return match.group(0) if match else ""


def load_prompt(value: str, model: str | None = None) -> str:
    """
    Inline prompt text, or the contents of the file after @file:. A file next to it named for the model's family
    (prompts/code.gemini.prompt beside prompts/code.prompt) is added at the end: models differ in what they need
    to be told, and an addendum keeps one prompt to maintain instead of a copy per model.
    """
    if not value.startswith("@file:"):
        return value
    path = Path(value[len("@file:"):])
    text = path.read_text(encoding="utf-8")
    family = model_family(model)
    if family:
        addendum = path.with_name(f"{path.stem}.{family}{path.suffix}")
        if addendum.is_file():
            text = text.rstrip("\n") + "\n\n" + addendum.read_text(encoding="utf-8")
    return text


# Loaded function files: real path -> (modification time, module)
_function_modules: dict[str, tuple[int, Any]] = {}


def load_function(function_path: str):
    """
    Load a function given a path like 'functions/foo.foofn' relative to the project directory,
    without requiring the directory to be in sys.path or a package. The path may be absolute, and its folders
    may have dots in their names; 'functions.foo.foofn', with dots between the folders, works too.
    """
    module_path_str, fn_name = function_path.rsplit('.', 1)
    module_file_path = module_path_str + ".py"
    dotted = module_path_str.replace('.', '/') + ".py"
    if not os.path.isfile(module_file_path) and ("/" not in module_path_str or os.path.isfile(dotted)):
        module_file_path = dotted

    if not os.path.isfile(module_file_path):
        raise FileNotFoundError(f"Module file not found at: {module_file_path}")

    # One module per file, loaded again only when the file changes: tools from the same file share
    # its module-level state (what a file-reading tool read, for the editing tool to check)
    key = os.path.realpath(module_file_path)
    stamp = os.stat(key).st_mtime_ns
    cached = _function_modules.get(key)
    if cached is not None and cached[0] == stamp:
        module = cached[1]
    else:
        mod_name = f"_modulus_fn_{hashlib.sha256(key.encode()).hexdigest()[:12]}"
        spec = importlib.util.spec_from_file_location(mod_name, module_file_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load module spec for: {module_file_path}")
        module = importlib.util.module_from_spec(spec)
        parent_dir = os.path.dirname(key)
        added_path = parent_dir not in sys.path
        if added_path:
            sys.path.insert(0, parent_dir)
        try:
            spec.loader.exec_module(module)
        finally:
            if added_path:
                try:
                    sys.path.remove(parent_dir)
                except ValueError:
                    pass
        _function_modules[key] = (stamp, module)

    fn = getattr(module, fn_name, None)
    if fn is None:
        raise AttributeError(f"Function '{fn_name}' not found in module '{module_file_path}'")
    return fn


def build_tools(config_data: dict[str, Any], memories: dict[str, Memory]) -> dict[str, Tool]:
    tools: dict[str, Tool] = {}
    for name, tool_config in config_data.get("tool", {}).items():
        description = tool_config.params.get("description")
        if tool_config.type == "function":
            function = tool_config.params.get("function")
            if function.startswith("@builtin:"):
                raise NotImplementedError(f"Tool {name} calling builtin functions, not implemented")
            tools[name] = Function(name, load_function(function), description=description)
        elif tool_config.type == "agent":
            # Linked to the built agent by build_flows, once every agent exists
            from modulus.core.resources.agent import AgentTool
            tools[name] = AgentTool(name, tool_config.params.get("agent"), description=description,
                                    read_only=bool(tool_config.params.get("read_only", False)),
                                    isolation=tool_config.params.get("isolation") or None,
                                    background=bool(tool_config.params.get("background", False)),
                                    apply=bool(tool_config.params.get("apply", True)))
        elif tool_config.type in ("vector_lookup", "memory_write"):
            tool_class = VectorLookupTool if tool_config.type == "vector_lookup" else MemoryWriteTool
            tools[name] = tool_class(name, memories[tool_config.params.get("memory")], description=description)  # type: ignore[arg-type]  # VectorMemory
        elif tool_config.type == "notes":
            tools[name] = ToolSet(name, notes_tools(memories[tool_config.params.get("memory")]).values())  # type: ignore[arg-type,assignment]  # NotesMemory, ToolSet
        elif tool_config.type == "mcp":
            from modulus.core.resources.mcp import definition_of, mcp_tools, plain_env
            approve = tool_config.params.get("approve")
            # Which server it is, before the keys are read
            definition = definition_of(*(tool_config.params.get(key) for key in ("command", "args", "env", "url", "headers")))
            # Keys and tokens in env and headers come from @env:, @var: or @file:, never the file itself
            settings = dict(tool_config.params)
            for key in ("env", "headers"):
                settings[key] = {k: str(resolve_value(v, config_data) or "") for k, v in (settings.get(key) or {}).items()}
            settings["plain_env"] = plain_env(tool_config.params.get("env") or {}, settings["env"])
            # One block is a set of tools, used by naming the block
            tools[name] = ToolSet(name, mcp_tools(  # type: ignore[assignment]  # ToolSet
                name, settings, load_function(approve) if approve is not None else None, definition), mcp=True)
        else:
            raise NotImplementedError(f"Tool {name} of type {tool_config.type} is not supported")
    return tools


def _skill_set(params: dict[str, Any]):
    """The skills an agent's `skills` setting names ("all", or a list), searched for on each request."""
    wanted = params.get("skills")
    if not wanted:
        return None
    from modulus.core.skills import SkillSet
    # Relative to the project, like every other path in its files (commands run from the project folder)
    return SkillSet(Path("."), wanted if wanted == "all" else list(wanted), params.get("skill_dirs") or [])


class ToolSet:
    """Several tools under one block's name (an MCP server's): an agent listing the block gets all of them."""

    def __init__(self, name: str, tools: Iterable[Tool], mcp: bool = False):
        self.name = name
        self.tools = list(tools)
        self.mcp = mcp


def _agent_tools(names: list[str], tools: dict[str, Any]) -> dict[str, Tool]:
    """The agent's tools by name. One of an MCP server never takes the place of another tool (see named_tools)."""
    given: list[tuple[Any, bool]] = []
    for name in names:
        tool = tools[name]
        given += [(one, tool.mcp) for one in tool.tools] if isinstance(tool, ToolSet) else [(tool, False)]
    offered = [tool for tool, mcp in given if mcp]
    kept: dict[str, Any] = {}
    if offered:
        from modulus.core.resources.mcp import named_tools
        kept = named_tools(offered, [tool.name for tool, mcp in given if not mcp])
    return {tool.name: tool for tool, mcp in given if not mcp or kept.get(tool.name) is tool}


def build_agent(name: str, config_data: dict[str, Any], reuse_memories: dict[str, Memory] | None = None):
    """Build one agent from its file's blocks. Returns the agent and its memories."""
    # Imported here: the agent module imports the LLM and memory modules this one does
    from modulus.core.resources.agent import DEFAULT_MAX_ITER, Agent

    providers = build_providers(config_data)
    llms = build_llms(config_data, providers)
    embeddings = build_embeddings(config_data, providers)
    memories = build_memories(config_data, embeddings, name, reuse_memories)
    sync_memory_sources(config_data, memories, name)
    tools = build_tools(config_data, memories)

    agent_config = config_data["agent"]
    llm = llms.get(agent_config.llm)
    if llm is None:
        raise ValueError(f"Agent '{name}' uses LLM '{agent_config.llm}', which isn't defined in its file")
    chosen, deferred = _agent_tools(agent_config.tools, tools), agent_config.params.get("deferred_tools")
    if approve := agent_config.params.get("connections"):
        # The MCP servers the person added with /connect. Loaded when needed: there can be many tools
        from modulus.core.connections import connection_tools
        connected = connection_tools(load_function(approve), chosen, config_data)
        chosen, deferred = {**chosen, **connected}, [*(deferred or []), *connected]
    agent = Agent(
        name, llm, load_prompt(agent_config.prompt, model=llm.get_model() if hasattr(llm, "get_model") else None),
        tools=chosen,
        max_iter=agent_config.params.get("max_tool_iterations", DEFAULT_MAX_ITER),
        rounds_function=(load_function(agent_config.params["max_tool_iterations_function"])
                         if agent_config.params.get("max_tool_iterations_function") else None),
        continue_at_limit=agent_config.params.get("continue_at_limit", 0),
        memories=[memories[m] for m in agent_config.memory],
        remember=agent_config.params.get("remember", "exchanges"),
        today=bool(agent_config.params.get("today", True)),
        max_cost=agent_config.params.get("max_cost"),
        context=load_function(agent_config.params["context"]) if agent_config.params.get("context") else None,
        turn_context=(load_function(agent_config.params["turn_context"])
                      if agent_config.params.get("turn_context") else None),
        compact_at=agent_config.params.get("compact_at"),
        compact_llm=llms.get(agent_config.params["compact_llm"]) if agent_config.params.get("compact_llm") else None,
        escalate_llm=llms.get(agent_config.params["escalate_llm"]) if agent_config.params.get("escalate_llm") else None,
        skills=_skill_set(agent_config.params),
        stall_timeout=agent_config.params.get("stall_timeout"),
        tool_timeout=agent_config.params.get("tool_timeout"),
        deferred_tools=deferred,
        output_schema=load_schema(agent_config.params.get("output_schema")),
        hooks=_hook_set() if agent_config.params.get("hooks") else None,
        title=clean_title(agent_config.params.get("title")),
    )
    return agent, memories


def _hook_set():
    """The project's hooks.toml (the build runs in the project folder) plus the workspace's own, once approved."""
    from modulus.core.hooks import HookSet
    return HookSet.for_project(".")


def build_flows(project, flow_names: Iterable[str], reuse_memories: dict[str, dict[str, Memory]] | None = None):
    """
    Build the named flows and the agents they use (each agent once, shared between flows).
    Returns (flows, agents, memories) where memories maps agent name -> its memories.
    `reuse_memories` (agent -> memories, from an earlier build) keeps unchanged memories.
    """
    from modulus.core.nodes import load_node_types
    from modulus.core.resources.flow import Flow

    # Flows that steps run are built too, and every flow can reach the others through `flows`
    flow_names = project.with_subflows(flow_names)
    agents, memories = {}, {}
    for agent_name in project.flow_agents(flow_names):
        if agent_name not in project.agents:
            raise ValueError(f"No agent named '{agent_name}' (agents/{agent_name}.toml)")
        agents[agent_name], memories[agent_name] = build_agent(
            agent_name, project.agent_resources(agent_name), (reuse_memories or {}).get(agent_name))

    # Agents that agent tools hand tasks to (flow_agents includes them)
    from modulus.core.resources.agent import AgentTool
    for agent in agents.values():
        for tool in agent.tools.values():
            if isinstance(tool, AgentTool):
                tool.agent = agents[tool.agent_name]

    node_types = load_node_types(project.root)
    flows = {}
    for flow_name in flow_names:
        if flow_name not in project.flows:
            raise ValueError(f"No flow named '{flow_name}' (flows/{flow_name}.toml)")
        flows[flow_name] = Flow(project.flows[flow_name], agents, node_types, project.root,
                                project.vars_for(flow_name).values, flows=flows)
    return flows, agents, memories
