# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import difflib
import re
from collections.abc import Callable
from typing import Any, TypeVar, cast

from tomlkit import parse

from modulus.core.models import (
    AgentConfig,
    ConditionConfig,
    DeploymentConfig,
    EdgeConfig,
    EmbeddingConfig,
    FlowConfig,
    LLMConfig,
    MemoryConfig,
    NodeConfig,
    ProviderConfig,
    RouteConfig,
    StepConfig,
    ToolConfig,
    VarsConfig,
)
from modulus.core.models.deployment import NODE_ALIASES, NODE_TYPES
from modulus.core.models.flow import AGENT_STEP, DEFAULT_MAX_ROUNDS, FLOW_STEP

T = TypeVar('T')

NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")

# Comparisons a condition can make on a JSON field
CONDITION_OPS = ("==", "!=", ">", ">=", "<", "<=", "contains", "in", "exists")
CONDITION_KEYS = {"contains", "regex", "json", "op", "value", "function", "tool", "not"}
# Settings every step has, whatever its type; the rest of a step's keys belong to its type
STEP_SETTINGS = {"type", "agent", "flow", "next", "routes", "retries", "retry_delay", "timeout", "on_error", "lock", "lock_ttl",
                 "isolation"}

# The named blocks an agent file can hold besides its [agent] table. Their names are local to the file.
AGENT_SECTIONS = ("provider", "llm", "embedding", "memory", "tool")


def _get_required_opt_typed(
        block_type: str,
        block_name: str,
        opt_tag: str,
        block: dict[str, Any],
        expected_type: type[T]
) -> T:
    value = block.get(opt_tag)
    if value is None:
        raise ValueError(f"{block_type}.{block_name} is missing a '{opt_tag}'")

    if not isinstance(value, expected_type):
        raise ValueError(
            f"{block_type}.{block_name} has invalid type for '{opt_tag}': expected {expected_type.__name__}, got {type(value).__name__}"
        )

    return cast(T, value)


def _names(value: Any, owner: str, key: str) -> list[str]:
    """A name or a list of names (agent.memory, flow.start, step.next)."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return [str(v) for v in value]
    raise ValueError(f"{owner} has invalid type for '{key}': expected a name or a list of names")


def _warn_unknown(section: str, known, path: str) -> None:
    suggestion = difflib.get_close_matches(section, known, n=1)
    hint = f" (did you mean [{suggestion[0]}.…]?)" if suggestion else ""
    print(f"[modulus] warning: ignoring unknown section [{section}] in {path}{hint}")


class TomlParser:
    def __init__(self) -> None:
        self.resource_parsers: dict[str, Callable[[str, dict[str, Any]], Any]] = {
            "embedding": self.parse_embedding_block,
            "llm": self.parse_llm_block,
            "memory": self.parse_memory_block,
            "provider": self.parse_provider_block,
            "tool": self.parse_tool_block,
        }

    def parse_provider_block(self, name: str, block: dict[str, Any]) -> ProviderConfig:
        """
        Parse a single [provider.<name>] block into an ProviderConfig instance.
        """
        provider_type: str = _get_required_opt_typed("provider", name, "type", block, str)

        api_key = block.get("api_key", None)
        known_keys = {"type", "api_key"}
        params = {k: v for k, v in block.items() if k not in known_keys}

        return ProviderConfig(
            name=name,
            type=provider_type,
            api_key=api_key,
            params=params
        )

    def parse_llm_block(self, name: str, block: dict[str, Any]) -> LLMConfig:
        """
        Parse a single [llm.<name>] block into an LLMConfig instance.
        """
        provider: str = _get_required_opt_typed("llm", name, "provider", block, str)
        model: str = _get_required_opt_typed("llm", name, "model", block, str)

        temperature = block.get("temperature")
        max_tokens = block.get("max_tokens")
        known_keys = {"provider", "model", "temperature", "max_tokens"}
        params = {k: v for k, v in block.items() if k not in known_keys}

        return LLMConfig(
            name=name,
            provider=provider,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            params=params
        )

    def parse_embedding_block(self, name: str, block: dict[str, Any]) -> EmbeddingConfig:
        """
        Parse a single [embedding.<name>] block into an EmbeddingConfig instance.
        """
        provider: str = _get_required_opt_typed("embedding", name, "provider", block, str)
        model: str = _get_required_opt_typed("embedding", name, "model", block, str)
        known_keys = {"provider", "model"}
        params = {k: v for k, v in block.items() if k not in known_keys}

        return EmbeddingConfig(
            name=name,
            provider=provider,
            model=model,
            params=params
        )

    def parse_memory_block(self, name: str, block: dict[str, Any]) -> MemoryConfig:
        """
        Parse a single [memory.<name>] block into an MemoryConfig instance.
        """
        memory_type: str = _get_required_opt_typed("memory", name, "type", block, str)
        persist = block.get("persist")
        namespace = block.get("namespace")
        embedding = block.get("embedding")
        known_keys = {"type", "persist", "namespace", "embedding"}
        params = {k: v for k, v in block.items() if k not in known_keys}

        return MemoryConfig(
            name=name,
            type=memory_type,
            persist=persist,
            namespace=namespace,
            embedding=embedding,
            params=params
        )

    def parse_tool_block(self, name: str, block: dict[str, Any]) -> ToolConfig:
        """
        Parse a single [tool.name] block into an ToolConfig instance.
        """
        tool_type: str = _get_required_opt_typed("tool", name, "type", block, str)
        known_keys = {"type"}
        params = {k: v for k, v in block.items() if k not in known_keys}

        return ToolConfig(
            name=name,
            type=tool_type,
            params=params
        )

    def parse_vars_block(self, block: dict[str, Any]) -> VarsConfig:
        """
        Parse the [vars] block (treated as a single-entry config).
        """
        return VarsConfig(values=dict(block))


    def parse_agent_block(self, name: str, block: dict[str, Any]) -> AgentConfig:
        """
        Parse the [agent] table of agents/<name>.toml into an AgentConfig instance.
        """
        # Optional: an agent without a prompt answers with just its model's defaults
        prompt = block.get("prompt", "")
        if not isinstance(prompt, str):
            raise ValueError(f"agent {name} has invalid type for 'prompt': expected text or \"@file:<path>\"")
        llm: str = _get_required_opt_typed("agent", name, "llm", block, str)
        tools = block.get("tools", [])
        if not isinstance(tools, list):
            raise ValueError(f"agent {name} has invalid type for 'tools': expected a list of names")
        # One memory or a list of them (e.g. a conversation plus a vector store)
        memory = _names(block.get("memory"), f"agent {name}", "memory")

        known_keys = {"prompt", "llm", "tools", "memory", "description"}
        params = {k: v for k, v in block.items() if k not in known_keys}

        return AgentConfig(
            name=name,
            prompt=prompt,
            llm=llm,
            tools=[str(t) for t in tools],
            memory=memory,
            description=str(block.get("description", "")),
            params=params
        )

    def parse_condition(self, owner: str, block: Any) -> ConditionConfig:
        """An `if = { ... }` table (see ConditionConfig)."""
        if not isinstance(block, dict) or not block:
            raise ValueError(f"{owner}: 'if' should be a table like {{ contains = \"text\" }}")
        unknown = set(block) - CONDITION_KEYS
        if unknown:
            raise ValueError(f"{owner}: 'if' has unknown key(s) {', '.join(sorted(unknown))} "
                             f"(use {', '.join(sorted(CONDITION_KEYS))})")
        if not any(k in block for k in ("contains", "regex", "json", "function", "tool")):
            raise ValueError(f"{owner}: 'if' needs contains, regex, json, function or tool")
        op = block.get("op")
        if op is not None and op not in CONDITION_OPS:
            raise ValueError(f"{owner}: 'op' is '{op}'; use one of {' '.join(CONDITION_OPS)}")
        if op is not None and "json" not in block:
            raise ValueError(f"{owner}: 'op' compares a JSON field, so it needs 'json' (the field's path)")
        for key in ("contains", "regex", "json", "function", "tool"):
            if key in block and not isinstance(block[key], str):
                raise ValueError(f"{owner}: '{key}' in 'if' should be text")
        return ConditionConfig(
            contains=block.get("contains"), regex=block.get("regex"), json=block.get("json"),
            op=op, value=block.get("value"), function=block.get("function"), tool=block.get("tool"),
            negate=bool(block.get("not", False)),
        )

    def parse_edge(self, owner: str, edge: Any) -> EdgeConfig:
        """An entry of `next`: a step name, or { to = "...", if = { ... } }, or { to = "...", else = true }."""
        if isinstance(edge, str):
            return EdgeConfig(edge)
        if not isinstance(edge, dict):
            raise ValueError(f"{owner}: each entry of 'next' is a step name or {{ to = \"step\", if = {{ ... }} }}")
        to = edge.get("to")
        if not isinstance(to, str) or not to:
            raise ValueError(f"{owner}: an entry of 'next' is missing 'to' (the step it leads to)")
        unknown = set(edge) - {"to", "if", "else"}
        if unknown:
            raise ValueError(f"{owner}: the edge to '{to}' has unknown key(s) {', '.join(sorted(unknown))} (use to, if, else)")
        if "if" in edge and edge.get("else"):
            raise ValueError(f"{owner}: the edge to '{to}' has both 'if' and 'else'; use one")
        return EdgeConfig(
            to=to,
            condition=self.parse_condition(f"{owner} edge to '{to}'", edge["if"]) if "if" in edge else None,
            otherwise=bool(edge.get("else", False)),
        )

    def parse_route(self, owner: str, route: Any) -> RouteConfig:
        if not isinstance(route, dict):
            raise ValueError(f"{owner} has an invalid route: expected {{ label = \"...\", to = \"...\" }}")
        label = route.get("label")
        to = route.get("to")
        if not isinstance(label, str) or not label:
            raise ValueError(f"{owner} has a route without a 'label'")
        if not isinstance(to, str) or not to:
            raise ValueError(f"{owner} route '{label}' is missing 'to' (a step name, or \"@exit\")")
        condition = None
        if "if" in route:
            condition = self.parse_condition(f"{owner} route '{label}'", route["if"])
        return RouteConfig(
            label=label,
            to=to,
            when=str(route.get("when", "")),
            contains=str(route["contains"]) if route.get("contains") else None,
            regex=str(route["regex"]) if route.get("regex") else None,
            condition=condition,
        )

    def parse_step_block(self, name: str, block: dict[str, Any]) -> StepConfig:
        """
        Parse a [node.<name>] block of a flow file into a StepConfig instance. A node runs an agent
        (`agent = "..."`), another flow (`flow = "..."`) or a node type (`type = "http"`, with that
        type's settings), including triggers and replies.
        """
        owner = f"node.{name}"
        step_type = block.get("type", FLOW_STEP if "flow" in block and "agent" not in block else AGENT_STEP)
        if not isinstance(step_type, str) or not step_type:
            raise ValueError(f"{owner} has invalid 'type': expected a node type's name")
        if step_type == AGENT_STEP:
            agent: str = _get_required_opt_typed("node", name, "agent", block, str)
            if "flow" in block:
                raise ValueError(f"{owner} has both 'agent' and 'flow': a step runs one or the other")
        else:
            if "agent" in block:
                raise ValueError(f"{owner} is a {step_type} step, so it doesn't take an 'agent'")
            agent = ""
        flow = ""
        if step_type == FLOW_STEP:
            flow = _get_required_opt_typed("node", name, "flow", block, str)
        elif "flow" in block:
            raise ValueError(f"{owner} is a {step_type} step, so it doesn't take a 'flow'")
        routes = block.get("routes", [])
        if not isinstance(routes, list):
            raise ValueError(f"{owner} has invalid type for 'routes': expected a list")
        next_ = block.get("next", [])
        if isinstance(next_, (str, dict)):
            next_ = [next_]
        if not isinstance(next_, list):
            raise ValueError(f"{owner} has invalid type for 'next': expected a list")

        retries = block.get("retries", 0)
        if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
            raise ValueError(f"{owner} has invalid 'retries': expected a whole number, 0 or more")
        numbers = {}
        for key in ("retry_delay", "timeout"):
            value = block.get(key)
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0):
                raise ValueError(f"{owner} has invalid '{key}': expected a number of seconds")
            numbers[key] = value
        on_error = block.get("on_error")
        if on_error is not None and (not isinstance(on_error, str) or not on_error):
            raise ValueError(f"{owner} has invalid 'on_error': expected a step name, or \"@exit\"")
        lock = block.get("lock")
        if lock is not None and not isinstance(lock, str):
            raise ValueError(f"{owner} has invalid 'lock': expected a lock name")
        lock_ttl = block.get("lock_ttl")
        if lock_ttl is not None and (isinstance(lock_ttl, bool) or not isinstance(lock_ttl, (int, float))):
            raise ValueError(f"{owner} has invalid 'lock_ttl': expected a positive number of seconds")
        isolation = block.get("isolation")
        if isolation is not None and isolation != "none":
            raise ValueError(f"{owner} has invalid 'isolation': expected 'none' (a node that only reads, so it doesn't "
                             f"need the flow's worktree)")

        return StepConfig(
            name=name,
            agent=agent,
            flow=flow,
            next=[self.parse_edge(owner, e) for e in next_],
            routes=[self.parse_route(owner, r) for r in routes],
            params={k: v for k, v in block.items() if k not in STEP_SETTINGS},
            type=step_type,
            retries=retries,
            retry_delay=float(numbers["retry_delay"]) if numbers["retry_delay"] is not None else 1.0,
            timeout=float(numbers["timeout"]) if numbers["timeout"] else None,
            on_error=on_error,
            lock=lock,
            lock_ttl=float(lock_ttl) if lock_ttl is not None else 600.0,
            isolation=isolation,
        )

    def parse_flow_text(self, name: str, text: str, path: str = "flow") -> FlowConfig:
        """
        Parse flows/<name>.toml: a [flow] table and [node.<name>] blocks.
        """
        doc = parse(text).unwrap()
        settings = doc.get("flow", {})
        if not isinstance(settings, dict):
            raise ValueError(f"[flow] in {path} must be a table")
        steps = {}
        for section, blocks in doc.items():
            if section == "node":
                if not isinstance(blocks, dict):
                    raise ValueError(f"{path}: nodes are [node.<name>] blocks")
                for step_name, block in blocks.items():
                    steps[step_name] = self.parse_step_block(step_name, block)
            elif section == "step":
                # Flow files before 0.23 called their nodes steps
                first = next(iter(blocks), "<name>") if isinstance(blocks, dict) else "<name>"
                raise ValueError(f"[step.{first}] blocks are now [node.{first}] (Modulus 0.23): convert "
                                 f"the project with `modulus migrate` from Modulus 0.32 (pip install 'flyby-modulus<0.33')")
            elif section != "flow":
                _warn_unknown(section, ("flow", "node"), path)

        max_rounds = settings.get("max_rounds", DEFAULT_MAX_ROUNDS)
        if isinstance(max_rounds, bool) or not isinstance(max_rounds, int):
            raise ValueError(f"flow {name} has invalid 'max_rounds': expected a whole number")
        on_max_rounds = settings.get("on_max_rounds")
        if on_max_rounds is not None and (not isinstance(on_max_rounds, str) or not on_max_rounds):
            raise ValueError(f"flow {name} has invalid 'on_max_rounds': expected a step name")
        isolation = settings.get("isolation")
        if isolation is not None and isolation != "worktree":
            raise ValueError(f"flow {name} has invalid 'isolation': expected 'worktree'")
        known_keys = {"description", "start", "max_rounds", "on_max_rounds", "isolation"}
        return FlowConfig(
            name=name,
            description=str(settings.get("description", "")),
            start=_names(settings.get("start"), f"flow {name}", "start"),
            max_rounds=max_rounds,
            on_max_rounds=on_max_rounds,
            isolation=isolation,
            steps=steps,
            params={k: v for k, v in settings.items() if k not in known_keys},
        )

    def parse_node_block(self, node_type: str, name: str, block: dict[str, Any]) -> NodeConfig:
        return NodeConfig(
            name=name,
            type=node_type,
            inputs=_names(block.get("input"), f"{node_type}.{name}", "input"),
            params={k: v for k, v in block.items() if k != "input"},
        )

    def parse_deployment_text(self, name: str, text: str, path: str = "deployment") -> DeploymentConfig:
        """
        Parse deployments/<name>.toml: a [deployment] table and node blocks ([api.x], [flow.x], ...).
        """
        doc = parse(text).unwrap()
        settings = doc.get("deployment", {})
        if not isinstance(settings, dict):
            raise ValueError(f"[deployment] in {path} must be a table")
        nodes: dict[str, NodeConfig] = {}
        for section, blocks in doc.items():
            if section in NODE_TYPES or section in NODE_ALIASES:
                for node_name, block in blocks.items():
                    if node_name in nodes:
                        raise ValueError(f"{path}: [{section}.{node_name}] and [{nodes[node_name].type}.{node_name}] "
                                         f"have the same name; node names must be unique")
                    nodes[node_name] = self.parse_node_block(NODE_ALIASES.get(section, section), node_name, block)
            elif section != "deployment":
                _warn_unknown(section, ("deployment",) + NODE_TYPES, path)

        port = settings.get("port")
        if port is not None and (isinstance(port, bool) or not isinstance(port, int)):
            raise ValueError(f"deployment {name} has invalid 'port': expected a number")
        known_keys = {"port", "host"}
        return DeploymentConfig(
            name=name,
            port=port,
            host=str(settings.get("host", "0.0.0.0")),
            nodes=nodes,
            params={k: v for k, v in settings.items() if k not in known_keys},
        )

    def parse_agent_text(self, name: str, text: str, path: str = "agent") -> dict[str, Any]:
        """
        Parse agents/<name>.toml. Returns {"agent": AgentConfig, "provider": {...}, "llm": {...}, ...}
        (the same shape the build functions take, one dict of blocks per section).
        """
        doc = parse(text).unwrap()
        if "agent" not in doc or not isinstance(doc["agent"], dict):
            raise ValueError(f"{path} has no [agent] table")
        results: dict[str, Any] = {"agent": self.parse_agent_block(name, doc["agent"])}
        for section, blocks in doc.items():
            if section == "agent":
                continue
            if section not in self.resource_parsers:
                _warn_unknown(section, ("agent",) + AGENT_SECTIONS, path)
                continue
            results[section] = {block_name: self.resource_parsers[section](block_name, block)
                                for block_name, block in blocks.items()}
        return results

    def parse_project_text(self, text: str, path: str = "modulus.toml") -> VarsConfig:
        """
        Parse the project file, modulus.toml. It holds [vars] (values for @var:NAME) and [prices]
        (what models cost, see modulus.core.resources.llm.prices).
        """
        from modulus.core.resources.llm.prices import PRICE_KEYS

        doc = parse(text).unwrap()
        known_sections = ("vars", "prices", "setup", "profile", "state", "budget", "packs", "pack_settings",
                          "telemetry")
        for section in doc:
            if section not in known_sections:
                _warn_unknown(section, known_sections, path)
        config = self.parse_vars_block(doc.get("vars", {}))
        state = doc.get("state", {})
        if not isinstance(state, dict):
            raise ValueError('[state] must be a table like backend = "local"')
        config.state = dict(state)
        telemetry = doc.get("telemetry", {})
        if not isinstance(telemetry, dict):
            raise ValueError('[telemetry] must be a table like endpoint = "http://localhost:4318"')
        config.telemetry = dict(telemetry)
        budget = doc.get("budget", {})
        if not isinstance(budget, dict):
            raise ValueError("[budget] must be a table like monthly = 50.0")
        config.budget = dict(budget)
        for model, price in doc.get("prices", {}).items():
            numbers = isinstance(price, dict) and all(
                isinstance(v, (int, float)) and not isinstance(v, bool) for v in price.values())
            if not numbers or not {"input", "output"} <= set(price) or not set(price) <= set(PRICE_KEYS):
                raise ValueError(f'[prices] "{model}" must be like {{ input = 0.5, output = 3.0 }} (dollars per '
                                 f"million tokens; also cached_input and cache_write)")
            config.prices[model] = {k: float(v) for k, v in price.items()}
        profiles = doc.get("profile", {})
        if not isinstance(profiles, dict):
            raise ValueError("[profile] must contain named tables like [profile.gemini]")
        for name, values in profiles.items():
            if not isinstance(values, dict) or not all(isinstance(v, str) for v in values.values()):
                raise ValueError(f'[profile.{name}] must be a table of string [vars] overrides, e.g. MODEL_MID = "..."')
            config.profiles[name] = dict(values)
        return config
