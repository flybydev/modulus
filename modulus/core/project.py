# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A Modulus project is a directory:

    modulus.toml              [vars] for @var:NAME references
    agents/<name>.toml        one agent, with its own providers, LLMs, tools and memories
    flows/<name>.toml         one flow: which agents and nodes run, how their outputs connect, and
                              (with triggers and replies) how people reach it: `modulus run <flow>`

Paths inside these files (prompts, functions, memory folders) are relative to the project directory.

The project commands work on is the one in the current directory, if it has a modulus.toml, and
otherwise the home project: $MODULUS_HOME, or ~/.modulus (see find_root).
"""
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from modulus.core.models import DeploymentConfig, FlowConfig, VarsConfig
from modulus.core.parser import NAME_PATTERN, TomlParser

PROJECT_FILE = "modulus.toml"
# The bundled packs' chat triggers, which the runtime serves itself (as the terminal, web and api
# nodes of deployments before 0.23), and the reply node that answers each
CHAT_TRIGGERS = {"terminal.chat": "terminal", "web.chat": "web", "api.request": "api"}
CHAT_REPLIES = {"terminal.chat": "terminal.reply", "web.chat": "web.reply", "api.request": "api.response"}
HOME_ENV = "MODULUS_HOME"
LAYOUT_FILE = ".modulus.layout.json"
# Each kind of file and the folder it lives in
KIND_DIRS = {"agent": "agents", "flow": "flows", "deployment": "deployments"}
KINDS = ("agent", "flow", "deployment")


def home() -> Path:
    """The home project, where agents, flows and deployments live when no other project is chosen."""
    return Path(os.environ.get(HOME_ENV) or Path.home() / ".modulus").expanduser()


def find_root(explicit: str | Path | None = None) -> Path:
    """The project to work on: the one named, else the current directory if it's a project, else home()."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    if Path(PROJECT_FILE).is_file():
        return Path.cwd()
    return home()


def relative_path(kind: str, name: str = "") -> str:
    """Where a file lives, relative to the project: agents/<name>.toml, or modulus.toml for kind "project"."""
    if kind == "project":
        return PROJECT_FILE
    if "." in name and kind in ("agent", "flow"):
        pack, bare = name.split(".", 1)
        return f"packs/{pack}/{KIND_DIRS[kind]}/{bare}.toml"
    return f"{KIND_DIRS[kind]}/{name}.toml"


def list_names(root: str | Path, kind: str) -> list[str]:
    folder = Path(root) / KIND_DIRS[kind]
    if not folder.is_dir():
        return []
    return sorted(p.stem for p in folder.glob("*.toml") if p.is_file() and NAME_PATTERN.match(p.stem))


@dataclass
class Project:
    root: Path
    vars: VarsConfig = field(default_factory=lambda: VarsConfig({}))
    agents: dict[str, dict[str, Any]] = field(default_factory=dict)   # name -> {"agent": AgentConfig, "llm": {...}, ...}
    flows: dict[str, FlowConfig] = field(default_factory=dict)
    # Files that couldn't be read: relative path -> what's wrong
    errors: dict[str, str] = field(default_factory=dict)
    active_profile: str | None = None
    # Installed packs' [vars] defaults (pack name -> vars), and path-escape errors in pack files
    pack_vars: dict[str, dict[str, Any]] = field(default_factory=dict)
    pack_errors: list[str] = field(default_factory=list)

    def resolve(self, value: Any, depth: int = 0, extra_vars: dict[str, Any] | None = None) -> Any:
        """`@env:NAME` and `@var:NAME` resolved, following a var that holds another reference (None when unset)."""
        if isinstance(value, str) and value.startswith("@env:"):
            return os.environ.get(value[len("@env:"):])
        if isinstance(value, str) and value.startswith("@var:") and depth <= 5:
            key = value[len("@var:"):]
            if key in self.vars.values:
                target = self.vars.values[key]
            elif extra_vars and key in extra_vars:
                target = extra_vars[key]
            else:
                target = None
            return self.resolve(target, depth + 1, extra_vars=extra_vars)
        return value

    def vars_for(self, name: str) -> VarsConfig:
        """[vars] for an agent or flow: the project's [vars] (and active profile) win over a pack's defaults."""
        if "." in name:
            pack_name = name.split(".", 1)[0]
            defaults = self.pack_vars.get(pack_name)
            if defaults:
                return VarsConfig(
                    values={**defaults, **self.vars.values},
                    prices=self.vars.prices,
                    profiles=self.vars.profiles,
                    state=self.vars.state,
                    budget=self.vars.budget,
                )
        return self.vars

    def agent_resources(self, name: str) -> dict[str, Any]:
        """An agent's blocks plus the project's [vars] (with pack defaults if any), in the shape build functions take."""
        return {**self.agents[name], "vars": {"vars": self.vars_for(name)}}

    def flow_triggers(self, name: str, node_types=None) -> list[str]:
        """The trigger nodes of flow `name`, in file order (empty when it has none, or doesn't exist)."""
        flow = self.flows.get(name)
        if flow is None:
            return []
        if node_types is None:
            from modulus.core.nodes import load_node_types
            node_types = load_node_types(self.root)
        return [step_name for step_name, step in flow.steps.items()
                if not step.is_agent and not step.is_flow
                and (nt := node_types.get(step.type)) is not None and nt.kind == "trigger"]

    def flow_service(self, name: str, node_types=None) -> DeploymentConfig | None:
        """
        What serves flow `name`'s triggers, or None when it has none. Each trigger feeds its own copy
        of the flow without the triggers (registered in `flows` as "<flow>@<trigger>"), starting at
        the nodes the trigger leads to, so the runtime that runs requests, records runs, resumes them
        and talks to the person who asked is the same for every flow.
        """
        triggers = self.flow_triggers(name, node_types)
        if not triggers:
            return None
        flow = self.flows[name]
        from modulus.core.models.deployment import NodeConfig
        from modulus.core.resources.flow.graph import edge_targets
        nodes: dict[str, NodeConfig] = {}
        ports: dict[str, Any] = {}
        body_steps = {k: v for k, v in flow.steps.items() if k not in triggers}
        for trigger in triggers:
            step = flow.steps[trigger]
            key = f"{name}@{trigger}"
            self.flows[key] = FlowConfig(
                name=flow.name, description=flow.description, start=edge_targets(step),
                max_rounds=flow.max_rounds, on_max_rounds=flow.on_max_rounds, isolation=flow.isolation,
                steps=body_steps, params=dict(flow.params),
            )
            chat = CHAT_TRIGGERS.get(step.type)
            if chat is not None:
                # The bundled chats are served by Modulus's own chat and HTTP runtime
                nodes[trigger] = NodeConfig(trigger, chat, params=dict(step.params))
            else:
                nodes[trigger] = NodeConfig(trigger, "node", params={"type": step.type, **step.params})
            nodes[f"{trigger}@flow"] = NodeConfig(f"{trigger}@flow", "flow", inputs=[trigger], params={"flow": key})
            if step.params.get("port") is not None:
                ports[trigger] = step.params["port"]
        params = {k: flow.params[k] for k in ("sweep_every", "one_at_a_time", "keep_runs") if k in flow.params}
        params["ports"] = ports
        params["flow"] = name
        return DeploymentConfig(name=name, port=None, host=str(flow.params.get("host") or "0.0.0.0"),
                                nodes=nodes, params=params)

    def deployment_flows(self, deployment: DeploymentConfig) -> list[str]:
        """The flows a service (see flow_service) runs, and the flows their nodes run."""
        return self.with_subflows(n.flow for n in deployment.nodes.values() if n.type == "flow")

    def with_subflows(self, flow_names) -> list[str]:
        """The flows named, followed by every flow their `flow` steps run, however deep."""
        names = list(dict.fromkeys(flow_names))
        for flow_name in names:   # grows as it goes
            flow = self.flows.get(flow_name)
            if flow is not None:
                names.extend(s.flow for s in flow.steps.values() if s.is_flow and s.flow not in names)
        return names

    def flow_agents(self, flow_names: list[str]) -> list[str]:
        names = []
        for flow_name in self.with_subflows(flow_names):
            flow = self.flows.get(flow_name)
            if flow is not None:
                names.extend(step.agent for step in flow.steps.values() if step.is_agent)
        names = list(dict.fromkeys(names))
        # And the agents their agent tools hand tasks to, however deep
        for name in names:   # grows as it goes
            for tool in self.agents.get(name, {}).get("tool", {}).values():
                target = tool.params.get("agent") if tool.type == "agent" else None
                if isinstance(target, str) and target not in names:
                    names.append(target)
        return names


def load_project(root: str | Path = ".", overrides: dict[tuple[str, str], str | None] | None = None,
                 strict: bool = False, profile: str | None = None) -> Project:
    """
    Read every file of the project. `overrides` maps (kind, name) to text to use instead of what's on
    disk (None: as if the file didn't exist); the editor checks unsaved changes this way. Files that
    can't be parsed are recorded in `project.errors`, or raised with strict=True. When `profile` is
    given, its [profile.<name>] entries from modulus.toml overlay [vars] before references are resolved.
    """
    root = Path(root)
    overrides = overrides or {}
    parser = TomlParser()
    project = Project(root=root)

    def read(kind: str, name: str) -> str | None:
        if (kind, name) in overrides:
            return overrides[(kind, name)]
        path = root / relative_path(kind, name)
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def attempt(kind: str, name: str, parse) -> None:
        text = read(kind, name)
        if text is None:
            return
        where = relative_path(kind, name)
        try:
            parse(text, where)
        except ValueError as e:
            if strict:
                raise ValueError(f"{where}: {e}") from e
            project.errors[where] = str(e)

    def parse_project(text, where):
        project.vars = parser.parse_project_text(text, where)

    attempt("project", "", parse_project)
    if profile is not None:
        if PROJECT_FILE in project.errors:
            raise ValueError(f"{PROJECT_FILE}: {project.errors[PROJECT_FILE]}")
        if profile not in project.vars.profiles:
            available = ", ".join(sorted(project.vars.profiles))
            hint = f"available: {available}" if available else "no [profile.<name>] tables are defined in modulus.toml"
            raise ValueError(f"Unknown profile '{profile}' ({hint})")
        project.vars.values = {**project.vars.values, **project.vars.profiles[profile]}
        project.active_profile = profile

    for kind in KINDS:
        names = set(list_names(root, kind)) | {n for (k, n) in overrides if k == kind}
        for name in sorted(names):
            if kind == "agent":
                attempt(kind, name, lambda text, where, n=name: project.agents.__setitem__(
                    n, parser.parse_agent_text(n, text, where)))
            elif kind == "flow":
                attempt(kind, name, lambda text, where, n=name: project.flows.__setitem__(
                    n, parser.parse_flow_text(n, text, where)))
            else:
                # Deployments are gone since 0.23: their triggers and replies live in flows
                project.errors[relative_path(kind, name)] = (
                    "deployments are gone in Modulus 0.23: a flow holds its triggers and replies now. "
                    "Turn this one into a flow with `modulus migrate` from Modulus 0.32 (pip install 'flyby-modulus<0.33')")

    # Load installed packs' agents/ and flows/ as "<pack>.<name>" and their pack.toml [vars] defaults
    _load_packs(root, project, parser, strict)

    # A provider's type and a model can come from [vars] or the environment, so one line in
    # modulus.toml switches every agent that uses it (model = "@var:MODEL_STRONG"). A reference
    # that can't be resolved stays as written, for `modulus verify` to point out.
    for agent_name, blocks in project.agents.items():
        extra_vars = project.pack_vars.get(agent_name.split(".", 1)[0]) if "." in agent_name else None
        for config in blocks.get("provider", {}).values():
            config.type = project.resolve(config.type, extra_vars=extra_vars) or config.type
        for section in ("llm", "embedding"):
            for config in blocks.get(section, {}).values():
                config.model = project.resolve(config.model, extra_vars=extra_vars) or config.model

    return project


def _check_inside_pack(path_str: str, display_value: str, pack_name: str, pack_root: Path,
                       where: str, errors: list[str]) -> str | None:
    """Resolve `path_str` inside `pack_root`, returning 'packs/<pack>/<rel>' or recording an error if it escapes."""
    if not path_str or Path(path_str).is_absolute() or path_str.startswith("~"):
        errors.append(
            f"{where}: path '{display_value}' in pack '{pack_name}' points outside the pack folder; "
            f"use a relative path inside packs/{pack_name}/"
        )
        return None
    resolved = (pack_root / path_str).resolve()
    if not resolved.is_relative_to(pack_root):
        errors.append(
            f"{where}: path '{display_value}' in pack '{pack_name}' points outside the pack folder; "
            f"use a relative path inside packs/{pack_name}/"
        )
        return None
    rel = resolved.relative_to(pack_root).as_posix()
    return f"packs/{pack_name}/{rel}" if rel != "." else f"packs/{pack_name}"


def _scope_pack_file_ref(value: str, pack_name: str, pack_root: Path, where: str, errors: list[str]) -> str:
    rest = value[len("@file:"):]
    path_part, sep, frag = rest.partition("#")
    scoped = _check_inside_pack(path_part.strip(), value, pack_name, pack_root, where, errors)
    if scoped is None:
        return value
    return f"@file:{scoped}{sep}{frag}"


def _scope_pack_function(value: str, pack_name: str, pack_root: Path, where: str, errors: list[str]) -> str:
    if value.startswith("@builtin:") or "." not in value:
        return value
    module_part, fn_name = value.rsplit(".", 1)
    scoped = _check_inside_pack(module_part, value, pack_name, pack_root, where, errors)
    return f"{scoped}.{fn_name}" if scoped is not None else value


def _scope_pack_value(value: Any, pack_name: str, pack_root: Path, where: str, errors: list[str]) -> Any:
    if isinstance(value, str) and value.startswith("@file:"):
        return _scope_pack_file_ref(value, pack_name, pack_root, where, errors)
    if isinstance(value, dict):
        return {k: _scope_pack_value(v, pack_name, pack_root, where, errors) for k, v in value.items()}
    if isinstance(value, list):
        return [_scope_pack_value(v, pack_name, pack_root, where, errors) for v in value]
    return value


def _scope_pack_agent(blocks: dict[str, Any], pack_name: str, pack_root: Path, where: str, errors: list[str]) -> None:
    agent = blocks["agent"]
    if isinstance(agent.prompt, str) and agent.prompt.startswith("@file:"):
        agent.prompt = _scope_pack_file_ref(agent.prompt, pack_name, pack_root, where, errors)
    for key in ("context", "turn_context", "max_tool_iterations_function", "connections"):
        if isinstance(agent.params.get(key), str):
            agent.params[key] = _scope_pack_function(agent.params[key], pack_name, pack_root, where, errors)
    if isinstance(agent.params.get("skill_dirs"), list):
        scoped_dirs = []
        for d in agent.params["skill_dirs"]:
            if isinstance(d, str):
                if d.startswith("@cwd") or d.startswith("~"):
                    scoped_dirs.append(d)
                else:
                    scoped = _check_inside_pack(d, d, pack_name, pack_root, where, errors)
                    scoped_dirs.append(scoped if scoped is not None else d)
            else:
                scoped_dirs.append(d)
        agent.params["skill_dirs"] = scoped_dirs
    agent.params = _scope_pack_value(agent.params, pack_name, pack_root, where, errors)

    for tool in blocks.get("tool", {}).values():
        if tool.type == "function" and isinstance(tool.params.get("function"), str):
            tool.params["function"] = _scope_pack_function(tool.params["function"], pack_name, pack_root, where, errors)
        elif tool.type == "mcp" and isinstance(tool.params.get("approve"), str):
            tool.params["approve"] = _scope_pack_function(tool.params["approve"], pack_name, pack_root, where, errors)
        elif tool.type == "agent":
            target = tool.params.get("agent")
            if isinstance(target, str) and target and "." not in target:
                tool.params["agent"] = f"{pack_name}.{target}"
        tool.params = _scope_pack_value(tool.params, pack_name, pack_root, where, errors)

    for provider in blocks.get("provider", {}).values():
        if isinstance(provider.api_key, str) and provider.api_key.startswith("@file:"):
            provider.api_key = _scope_pack_file_ref(provider.api_key, pack_name, pack_root, where, errors)
        provider.params = _scope_pack_value(provider.params, pack_name, pack_root, where, errors)

    for section in ("llm", "embedding", "memory"):
        for cfg in blocks.get(section, {}).values():
            cfg.params = _scope_pack_value(cfg.params, pack_name, pack_root, where, errors)


def _scope_pack_flow(flow: FlowConfig, pack_name: str, pack_root: Path, where: str, errors: list[str]) -> None:
    for step in flow.steps.values():
        if step.is_agent and step.agent and "." not in step.agent:
            step.agent = f"{pack_name}.{step.agent}"
        elif step.is_flow and step.flow and "." not in step.flow:
            step.flow = f"{pack_name}.{step.flow}"
        elif step.type == "function" and isinstance(step.params.get("function"), str):
            step.params["function"] = _scope_pack_function(step.params["function"], pack_name, pack_root, where, errors)
        step.params = _scope_pack_value(step.params, pack_name, pack_root, where, errors)
        for edge in step.next:
            # A plain step name has no condition to scope
            if isinstance(edge, str):
                continue
            if edge.condition and isinstance(edge.condition.function, str):
                edge.condition.function = _scope_pack_function(
                    edge.condition.function, pack_name, pack_root, where, errors)
        for route in step.routes:
            if route.condition and isinstance(route.condition.function, str):
                route.condition.function = _scope_pack_function(
                    route.condition.function, pack_name, pack_root, where, errors)


def _load_packs(root: Path, project: Project, parser: TomlParser, strict: bool) -> None:
    packs_dir = root / "packs"
    if not packs_dir.is_dir():
        return
    from modulus.core.packs import PackError, read_pack_manifest

    for pack_dir in sorted(packs_dir.iterdir()):
        if not pack_dir.is_dir() or not NAME_PATTERN.match(pack_dir.name):
            continue
        pack_name = pack_dir.name
        pack_root = pack_dir.resolve()
        if (pack_dir / "pack.toml").is_file():
            try:
                manifest = read_pack_manifest(pack_dir)
                if manifest.vars:
                    project.pack_vars[pack_name] = dict(manifest.vars)
            except PackError:
                pass   # verify_packs reports malformed pack.toml

        for bare in list_names(pack_dir, "agent"):
            full_name = f"{pack_name}.{bare}"
            where = relative_path("agent", full_name)
            text = (pack_dir / KIND_DIRS["agent"] / f"{bare}.toml").read_text(encoding="utf-8")
            try:
                blocks = parser.parse_agent_text(full_name, text, where)
            except ValueError as e:
                if strict:
                    raise ValueError(f"{where}: {e}") from e
                project.errors[where] = str(e)
                continue
            _scope_pack_agent(blocks, pack_name, pack_root, where, project.pack_errors)
            project.agents[full_name] = blocks

        for bare in list_names(pack_dir, "flow"):
            full_name = f"{pack_name}.{bare}"
            where = relative_path("flow", full_name)
            text = (pack_dir / KIND_DIRS["flow"] / f"{bare}.toml").read_text(encoding="utf-8")
            try:
                flow = parser.parse_flow_text(full_name, text, where)
            except ValueError as e:
                if strict:
                    raise ValueError(f"{where}: {e}") from e
                project.errors[where] = str(e)
                continue
            _scope_pack_flow(flow, pack_name, pack_root, where, project.pack_errors)
            project.flows[full_name] = flow
