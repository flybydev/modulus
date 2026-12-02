# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import difflib
import re
from typing import Callable, Type, TypeVar, Any, Dict, List, cast

from tomlkit import parse

from modulus.core.models import (AgentConfig, DeploymentConfig, EmbeddingConfig, FlowConfig, LLMConfig, MemoryConfig,
                                 NodeConfig, ProviderConfig, RouteConfig, StepConfig, ToolConfig, VarsConfig)
from modulus.core.models.deployment import NODE_TYPES
from modulus.core.models.flow import DEFAULT_MAX_ROUNDS

T = TypeVar('T')

NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")

# The named blocks an agent file can hold besides its [agent] table. Their names are local to the file.
AGENT_SECTIONS = ("provider", "llm", "embedding", "memory", "tool")


def _get_required_opt_typed(
        block_type: str,
        block_name: str,
        opt_tag: str,
        block: Dict[str, Any],
        expected_type: Type[T]
) -> T:
    value = block.get(opt_tag)
    if value is None:
        raise ValueError(f"{block_type}.{block_name} is missing a '{opt_tag}'")

    if not isinstance(value, expected_type):
        raise ValueError(
            f"{block_type}.{block_name} has invalid type for '{opt_tag}': expected {expected_type.__name__}, got {type(value).__name__}"
        )

    return cast(T, value)


def _names(value: Any, owner: str, key: str) -> List[str]:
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


class TomlParser():
    def __init__(self) -> None:
        self.resource_parsers: Dict[str, Callable[[str, Dict[str, Any]], Any]] = {
            "embedding": self.parse_embedding_block,
            "llm": self.parse_llm_block,
            "memory": self.parse_memory_block,
            "provider": self.parse_provider_block,
            "tool": self.parse_tool_block,
        }

    def parse_provider_block(self, name: str, block: Dict[str, Any]) -> ProviderConfig:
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

    def parse_llm_block(self, name: str, block: Dict[str, Any]) -> LLMConfig:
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

    def parse_embedding_block(self, name: str, block: Dict[str, Any]) -> EmbeddingConfig:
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

    def parse_memory_block(self, name: str, block: Dict[str, Any]) -> MemoryConfig:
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

    def parse_tool_block(self, name: str, block: Dict[str, Any]) -> ToolConfig:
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

    def parse_vars_block(self, block: Dict[str, Any]) -> VarsConfig:
        """
        Parse the [vars] block (treated as a single-entry config).
        """
        return VarsConfig(values=dict(block))


    def parse_agent_block(self, name: str, block: Dict[str, Any]) -> AgentConfig:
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

    def parse_route(self, owner: str, route: Any) -> RouteConfig:
        if not isinstance(route, dict):
            raise ValueError(f"{owner} has an invalid route: expected {{ label = \"...\", to = \"...\" }}")
        label = route.get("label")
        to = route.get("to")
        if not isinstance(label, str) or not label:
            raise ValueError(f"{owner} has a route without a 'label'")
        if not isinstance(to, str) or not to:
            raise ValueError(f"{owner} route '{label}' is missing 'to' (a step name, or \"@exit\")")
        return RouteConfig(
            label=label,
            to=to,
            when=str(route.get("when", "")),
            contains=str(route["contains"]) if route.get("contains") else None,
            regex=str(route["regex"]) if route.get("regex") else None,
        )

    def parse_step_block(self, name: str, block: Dict[str, Any]) -> StepConfig:
        """
        Parse a [step.<name>] block of a flow file into a StepConfig instance.
        """
        agent: str = _get_required_opt_typed("step", name, "agent", block, str)
        routes = block.get("routes", [])
        if not isinstance(routes, list):
            raise ValueError(f"step.{name} has invalid type for 'routes': expected a list")
        known_keys = {"agent", "next", "routes"}
        params = {k: v for k, v in block.items() if k not in known_keys}

        return StepConfig(
            name=name,
            agent=agent,
            next=_names(block.get("next"), f"step.{name}", "next"),
            routes=[self.parse_route(f"step.{name}", r) for r in routes],
            params=params,
        )

    def parse_flow_text(self, name: str, text: str, path: str = "flow") -> FlowConfig:
        """
        Parse flows/<name>.toml: a [flow] table and [step.<name>] blocks.
        """
        doc = parse(text).unwrap()
        settings = doc.get("flow", {})
        if not isinstance(settings, dict):
            raise ValueError(f"[flow] in {path} must be a table")
        steps = {}
        for section, blocks in doc.items():
            if section == "step":
                for step_name, block in blocks.items():
                    steps[step_name] = self.parse_step_block(step_name, block)
            elif section != "flow":
                _warn_unknown(section, ("flow", "step"), path)

        max_rounds = settings.get("max_rounds", DEFAULT_MAX_ROUNDS)
        if isinstance(max_rounds, bool) or not isinstance(max_rounds, int):
            raise ValueError(f"flow {name} has invalid 'max_rounds': expected a whole number")
        known_keys = {"description", "start", "max_rounds"}
        return FlowConfig(
            name=name,
            description=str(settings.get("description", "")),
            start=_names(settings.get("start"), f"flow {name}", "start"),
            max_rounds=max_rounds,
            steps=steps,
            params={k: v for k, v in settings.items() if k not in known_keys},
        )

    def parse_node_block(self, node_type: str, name: str, block: Dict[str, Any]) -> NodeConfig:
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
        nodes: Dict[str, NodeConfig] = {}
        for section, blocks in doc.items():
            if section in NODE_TYPES:
                for node_name, block in blocks.items():
                    if node_name in nodes:
                        raise ValueError(f"{path}: [{section}.{node_name}] and [{nodes[node_name].type}.{node_name}] "
                                         f"have the same name; node names must be unique")
                    nodes[node_name] = self.parse_node_block(section, node_name, block)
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

    def parse_agent_text(self, name: str, text: str, path: str = "agent") -> Dict[str, Any]:
        """
        Parse agents/<name>.toml. Returns {"agent": AgentConfig, "provider": {...}, "llm": {...}, ...}
        (the same shape the build functions take, one dict of blocks per section).
        """
        doc = parse(text).unwrap()
        if "agent" not in doc or not isinstance(doc["agent"], dict):
            raise ValueError(f"{path} has no [agent] table")
        results: Dict[str, Any] = {"agent": self.parse_agent_block(name, doc["agent"])}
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
        Parse the project file, modulus.toml. It holds [vars] (values for @var:NAME).
        """
        doc = parse(text).unwrap()
        for section in doc:
            if section != "vars":
                _warn_unknown(section, ("vars",), path)
        return self.parse_vars_block(doc.get("vars", {}))
