# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
The project's files as the editor sees them: what each agent and flow holds and what's wrong with it, creating, renaming
and deleting them with what refers to them, where their nodes are drawn, and the prompt files beside them.
"""
import json
import threading
from pathlib import Path
from typing import Any

from tomlkit.exceptions import ParseError

from modulus.core.nodes import load_node_types
from modulus.core.parser import NAME_PATTERN
from modulus.core.project import KIND_DIRS, LAYOUT_FILE, PROJECT_FILE, list_names, load_project, relative_path
from modulus.core.verify import verify_project
from modulus.editor.document import read_blocks, write_blocks

# The kinds of file the editor edits
KINDS = ("agent", "flow")

NEW_AGENT = """[agent]
description = ""
llm = "{llm}"
tools = []

{models}"""

DEFAULT_MODELS = """[provider.openai]
type = "openai"
api_key = "@env:OPENAI_API_KEY"

[llm.default]
provider = "openai"
model = "gpt-4o"
"""

NEW_FLOW = '[flow]\ndescription = ""\n'


def check(root: Path, kind: str, name: str, text: str | None = None) -> list[str]:
    """
    Run `modulus verify` on the project (with `text` in place of this file, if given) and return
    the problems in this file.
    """
    overrides: dict[tuple[str, str], str | None] = {} if text is None else {(kind, name): text}
    prefix = relative_path(kind, name) + ": "
    return [p[len(prefix):] for p in verify_project(load_project(root, overrides)) if p.startswith(prefix)]


def _first_provider_and_llm(root: Path) -> tuple | None:
    """
    The [provider] and [llm] blocks of an existing agent as TOML text, and the LLM's name, so a new
    agent starts on the same model.
    """
    for name in list_names(root, "agent"):
        text = (root / relative_path("agent", name)).read_text(encoding="utf-8")
        try:
            blocks = read_blocks(text, "agent")
        except ParseError:
            continue
        agent = next((b for b in blocks if b["section"] == "agent"), None)
        llm = next((b for b in blocks if b["section"] == "llm" and agent and b["name"] == agent["values"].get("llm")),
                   None)
        provider = llm and next((b for b in blocks if b["section"] == "provider"
                                 and b["name"] == llm["values"].get("provider")), None)
        if llm and provider:
            return write_blocks("", [provider, llm], [], "agent"), llm["name"]
    return None


class Project:
    """The project's files, as the editor reads and writes them."""

    def __init__(self, root: Path, focus: str | None = None):
        self.root = root
        # The flow the editor works on (`modulus config <flow>`), if it's limited to one
        self.focus = focus
        self.layout_path = root / LAYOUT_FILE
        self.lock = threading.Lock()

    def path(self, kind: str, name: str = "") -> Path:
        return self.root / relative_path(kind, name)

    def mtime(self, kind: str, name: str = "") -> float:
        path = self.path(kind, name)
        return path.stat().st_mtime if path.exists() else 0.0

    def text(self, kind: str, name: str = "") -> str:
        path = self.path(kind, name)
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def mtimes(self) -> dict[str, float]:
        times = {PROJECT_FILE: self.mtime("project")}
        for kind in KINDS:
            for name in list_names(self.root, kind):
                times[relative_path(kind, name)] = self.mtime(kind, name)
        return times

    def layouts(self) -> dict[str, Any]:
        try:
            data = json.loads(self.layout_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        # One entry per file; older editors saved a single flat layout
        return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}

    def _write_layouts(self, layouts: dict[str, Any]) -> None:
        self.layout_path.write_text(json.dumps(layouts, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def save_layout(self, kind: str, name: str, layout: dict[str, Any]) -> None:
        with self.lock:
            self._write_layouts(self.layouts() | {relative_path(kind, name): layout})

    def doc(self, kind: str, name: str = "") -> dict[str, Any]:
        with self.lock:
            text, mtime = self.text(kind, name), self.mtime(kind, name)
        state = {
            "kind": kind,
            "name": name,
            "file": relative_path(kind, name),
            "exists": self.path(kind, name).exists(),
            "mtime": mtime,
            "text": text,
            "layout": self.layouts().get(relative_path(kind, name), {}),
        }
        try:
            state["blocks"] = read_blocks(text, kind)
            state["issues"] = check(self.root, kind, name)
        except ParseError as e:
            state["error"] = str(e)
        return state

    def library(self) -> dict[str, Any]:
        """Every agent and flow, with what the editor shows about each in its sidebar and menus."""
        project = load_project(self.root)
        node_types = load_node_types(self.root)
        counts: dict[str, int] = {}
        for problem in verify_project(project):
            path = problem.split(": ", 1)[0]
            counts[path] = counts.get(path, 0) + 1

        def entry(kind: str, name: str, **summary) -> dict[str, Any]:
            path = relative_path(kind, name)
            return {"name": name, "file": path, "issues": counts.get(path, 0),
                    "error": project.errors.get(path), **summary}

        agents = []
        for name in list_names(self.root, "agent"):
            config = project.agents.get(name)
            if config is None:
                agents.append(entry("agent", name))
                continue
            agent = config["agent"]
            llm = config.get("llm", {}).get(agent.llm)
            agents.append(entry("agent", name, description=agent.description, model=llm.model if llm else None,
                                tools=agent.tools, memory=agent.memory))

        flows = []
        for name in list_names(self.root, "flow"):
            flow = project.flows.get(name)
            triggers = [{"name": t, "type": flow.steps[t].type, "port": flow.steps[t].params.get("port")}
                        for t in project.flow_triggers(name, node_types)] if flow else []
            flows.append(entry("flow", name, description=flow.description if flow else "",
                               agents=list(dict.fromkeys(s.agent for s in flow.steps.values() if s.is_agent)) if flow else [],
                               flows=list(dict.fromkeys(s.flow for s in flow.steps.values() if s.is_flow)) if flow else [],
                               triggers=triggers))

        focus = None
        if self.focus:
            # The flow's own files: it, the flows it runs (and the flows they run), and their agents
            flows_used = project.with_subflows([self.focus]) if self.focus in project.flows else []
            focus = {"flow": self.focus, "flows": flows_used, "agents": project.flow_agents(flows_used)}

        return {
            "directory": self.root.name,
            "focus": focus,
            "agents": agents,
            "flows": flows,
            "project_issues": counts.get(PROJECT_FILE, 0),
            "vars": sorted(project.vars.values),
            # Steps a flow can run besides agents: what the editor builds their forms from
            "node_types": [t.to_dict() for t in node_types.types.values()],
            "node_errors": node_types.errors,
        }

    # ----------------------------
    # Other files (prompts)
    # ----------------------------

    def text_file(self, path: str) -> Path | None:
        """
        A file the editor may read and write directly: inside the project, and not one of the files
        it edits as graphs (those go through /api/save, which keeps their comments).
        """
        try:
            resolved = (self.root / path).resolve()
            relative = resolved.relative_to(self.root.resolve())
        except (ValueError, OSError):
            return None
        if not relative.parts or relative.parts[0] in (*KIND_DIRS.values(), ".git", ".modulus") \
                or relative.name in (PROJECT_FILE, LAYOUT_FILE) or resolved.is_dir():
            return None
        return resolved

    def read_text_file(self, path: str) -> dict[str, Any] | None:
        resolved = self.text_file(path)
        if resolved is None:
            return None
        exists = resolved.is_file()
        return {"path": path, "exists": exists, "mtime": resolved.stat().st_mtime if exists else 0.0,
                "text": resolved.read_text(encoding="utf-8", errors="replace") if exists else ""}

    # ----------------------------
    # Files
    # ----------------------------

    def _cant_name(self, kind: str, name: str) -> str | None:
        """Why a new file of this kind can't have this name, or None."""
        if not NAME_PATTERN.match(name or ""):
            return "Use letters, digits, - and _ only."
        if self.path(kind, name).exists():
            return f"There's already {'an' if kind == 'agent' else 'a'} {kind} called “{name}”."
        return None

    def create(self, kind: str, name: str, copy: str | None = None) -> str | None:
        """Returns an error message, or None once the file exists."""
        if kind not in KINDS:
            return f"Unknown kind '{kind}'"
        if problem := self._cant_name(kind, name):
            return problem
        path = self.path(kind, name)
        if copy:
            text = self.text(kind, copy)
            if kind == "agent":
                text = self._copy_prompt(text, name)
        elif kind == "agent":
            models = _first_provider_and_llm(self.root)
            text = NEW_AGENT.format(llm=models[1], models=models[0]) if models else \
                NEW_AGENT.format(llm="default", models=DEFAULT_MODELS)
        else:
            text = NEW_FLOW
        with self.lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        if copy:
            layouts = self.layouts()
            if relative_path(kind, copy) in layouts:
                self.save_layout(kind, name, layouts[relative_path(kind, copy)])
        return None

    def _copy_prompt(self, text: str, name: str) -> str:
        """
        A duplicated agent gets its own copy of the prompt file (prompts/<name>.prompt), so editing
        one agent's prompt doesn't change the other's. Returns the new agent file's text.
        """
        try:
            blocks = read_blocks(text, "agent")
        except ParseError:
            return text
        agent = next((b for b in blocks if b["section"] == "agent"), None)
        if agent is None:
            return text
        prompt = agent["values"].get("prompt")
        if not isinstance(prompt, str) or not prompt.startswith("@file:"):
            return text
        source = self.text_file(prompt[len("@file:"):].strip())
        target_path = f"prompts/{name}.prompt"
        target = self.text_file(target_path)
        if source is None or target is None or not source.is_file() or target.exists():
            return text
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        agent["values"]["prompt"] = f"@file:{target_path}"
        return write_blocks(text, blocks, [], "agent")

    def delete(self, kind: str, name: str) -> None:
        with self.lock:
            self.path(kind, name).unlink(missing_ok=True)
            layouts = self.layouts()
            if layouts.pop(relative_path(kind, name), None) is not None:
                self._write_layouts(layouts)

    def rename(self, kind: str, old: str, new: str) -> str | None:
        """Rename a file and update what refers to it: flow nodes and agent tools that use an agent, flow nodes that run a flow."""
        if problem := self._cant_name(kind, new):
            return problem
        with self.lock:
            self.path(kind, old).rename(self.path(kind, new))
            layouts = self.layouts()
            if relative_path(kind, old) in layouts:
                layouts[relative_path(kind, new)] = layouts.pop(relative_path(kind, old))
                self._write_layouts(layouts)

        if kind == "agent":
            self._update_refs("flow", lambda b: b["section"] == "node" and b["values"].get("agent") == old,
                              lambda b: b["values"].__setitem__("agent", new))
            # Agent tools in other agents that hand tasks to it
            self._update_refs("agent", lambda b: b["section"] == "tool" and b["values"].get("type") == "agent"
                              and b["values"].get("agent") == old, lambda b: b["values"].__setitem__("agent", new))
        elif kind == "flow":
            self._update_refs("flow", lambda b: b["section"] == "node" and b["values"].get("flow") == old,
                              lambda b: b["values"].__setitem__("flow", new))
        return None

    def _update_refs(self, kind: str, matches, update) -> None:
        for name in list_names(self.root, kind):
            with self.lock:
                text = self.text(kind, name)
                try:
                    blocks = read_blocks(text, kind)
                except ParseError:
                    continue
                hits = [b for b in blocks if matches(b)]
                if not hits:
                    continue
                for b in hits:
                    update(b)
                self.path(kind, name).write_text(write_blocks(text, blocks, [], kind), encoding="utf-8")
