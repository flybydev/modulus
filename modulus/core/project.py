# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
A Modulus project is a directory:

    modulus.toml              [vars] for @var:NAME references
    agents/<name>.toml        one agent, with its own providers, LLMs, tools and memories
    flows/<name>.toml         one flow: which agents run, and how their outputs connect
    deployments/<name>.toml   one deployment: flows wired to API endpoints, chat pages, text and outputs

Paths inside these files (prompts, functions, memory folders) are relative to the project directory.

The project commands work on is the one in the current directory, if it has a modulus.toml, and
otherwise the home project: $MODULUS_HOME, or ~/.modulus (see find_root).
"""
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tomlkit.exceptions import ParseError

from modulus.core.models import DeploymentConfig, FlowConfig, VarsConfig
from modulus.core.parser import NAME_PATTERN, TomlParser
from modulus.core.secrets import get_secret

PROJECT_FILE = "modulus.toml"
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
    deployments: dict[str, DeploymentConfig] = field(default_factory=dict)
    # Files that couldn't be read: relative path -> what's wrong
    errors: dict[str, str] = field(default_factory=dict)
    active_profile: str | None = None

    def resolve(self, value: Any, depth: int = 0) -> Any:
        """`@env:NAME`, `@secret:NAME` and `@var:NAME` resolved, following a var that holds another reference (None when unset)."""
        if isinstance(value, str) and value.startswith("@env:"):
            return os.environ.get(value[len("@env:"):])
        if isinstance(value, str) and value.startswith("@secret:"):
            return get_secret(value[len("@secret:"):], self.root)
        if isinstance(value, str) and value.startswith("@var:") and depth <= 5:
            return self.resolve(self.vars.values.get(value[len("@var:"):]), depth + 1)
        return value

    def agent_resources(self, name: str) -> dict[str, Any]:
        """An agent's blocks plus the project's [vars], in the shape the build functions take."""
        return {**self.agents[name], "vars": {"vars": self.vars}}

    def deployment(self, name: str | None = None) -> DeploymentConfig:
        """The named deployment, or the default one: "default" if there is one, else the only one."""
        if name is not None:
            if name not in self.deployments:
                raise ValueError(f"No deployment named '{name}' (deployments: {', '.join(self.deployments) or 'none'})")
            return self.deployments[name]
        if "default" in self.deployments:
            return self.deployments["default"]
        if len(self.deployments) == 1:
            return next(iter(self.deployments.values()))
        if not self.deployments:
            raise ValueError(f"This project has no deployments. Add one to {KIND_DIRS['deployment']}/")
        raise ValueError(f"Say which deployment to run: {', '.join(self.deployments)}")

    def deployment_flows(self, deployment: DeploymentConfig) -> list[str]:
        """The flows a deployment runs, and the flows their steps run."""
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
        except (ValueError, ParseError) as e:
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
                attempt(kind, name, lambda text, where, n=name: project.deployments.__setitem__(
                    n, parser.parse_deployment_text(n, text, where)))

    # A provider's type and a model can come from [vars] or the environment, so one line in
    # modulus.toml switches every agent that uses it (model = "@var:MODEL_STRONG"). A reference
    # that can't be resolved stays as written, for `modulus verify` to point out.
    for blocks in project.agents.values():
        for config in blocks.get("provider", {}).values():
            config.type = project.resolve(config.type) or config.type
        for section in ("llm", "embedding"):
            for config in blocks.get(section, {}).values():
                config.model = project.resolve(config.model) or config.model

    return project
