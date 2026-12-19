# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Node types: the steps a flow can run besides agents. A step picks one with `type`:

    [step.weather]
    type = "http"
    url = "https://api.example.com/weather?city={input|url}"
    next = ["analyst"]

A node type is a folder with two files:

    node.toml   what it is, and the settings it takes:
                    [node]  name, version, description, label, entry ("node.py:run"), requires
                    [[field]]  key, kind, required, default, options, placeholder, hint, template
    node.py     def run(input: str, config: dict, ctx: NodeContext) -> str | anything JSON can encode
                def check(config: dict) -> list of problems     (optional, used by modulus verify)

Field kinds are the editor's: string, text, number, bool, enum, list, dict, secret. `template = true` marks
a field whose text is filled in with {placeholders} (see modulus.core.nodes.text) before run().
`function_path = true` marks a string field naming a function ("functions/file.fn"): the editor
links to its file.
Values like "@env:NAME", "@secret:NAME" and "@var:NAME" are resolved first, as everywhere else in a project.
A `secret` field holds a reference to the project's secret store (see modulus.core.secrets): the editor
shows it as a masked field and keeps the value out of the file.

Modulus ships its own node types in this package's builtin/ folder, in the same format, and a
project can add more in nodes/<name>/. The format is also what a node repository would hand out:
a folder to drop into nodes/, with `version` and `requires` (pip packages) in its manifest.
"""
import importlib.util
import inspect
import os
import re
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tomlkit import parse
from tomlkit.exceptions import ParseError

from modulus.core.nodes.text import TemplateError, check_template, lookup_in, render
from modulus.core.secrets import get_secret

BUILTIN_DIR = Path(__file__).parent / "builtin"
PROJECT_NODES_DIR = "nodes"
MANIFEST = "node.toml"
FIELD_KINDS = ("string", "text", "number", "bool", "enum", "list", "dict", "secret")
# Step settings every type shares, which a node type's fields can't reuse
STEP_KEYS = {"type", "agent", "next", "routes", "retries", "retry_delay", "timeout", "on_error"}
NAME = re.compile(r"^[a-z][a-z0-9_]*$")


class NodeError(Exception):
    """
    A node failed in a way it explains itself (shown without a traceback). retry=False when
    trying again can't help (a 404, a missing file), so the step's `retries` are skipped.
    """

    def __init__(self, message: str, retry: bool = True):
        super().__init__(message)
        self.retry = retry


@dataclass
class NodeContext:
    """What a node can see and do besides its input and settings."""
    flow: str
    step: str
    request: str                                  # the flow's input
    inputs: list[tuple[str, str]]                 # (step, text) for what arrived; "@input" is the flow's input
    outputs: dict[str, str]                       # each step's latest output in this run
    session_id: str | None = None
    root: Path = Path(".")
    vars: dict[str, Any] = field(default_factory=dict)
    timeout: float | None = None               # seconds the step has, if it has a limit
    emit: Callable[[dict[str, Any]], None] = lambda event: None
    input: str = ""
    cancel: threading.Event | None = None      # set when the request is stopped
    # The step's settings as written in the flow (with @var: and @env: filled in, but not {placeholders}):
    # a node can tell a value the project chose from one built from the request
    written: dict[str, Any] = field(default_factory=dict)

    def stopped(self) -> bool:
        """Whether the request was stopped. A node that loops or waits should check it and return early."""
        return self.cancel is not None and self.cancel.is_set()

    def render(self, template: str) -> str:
        """Fill in {input}, {from.step}, {vars.X}, ... (see modulus.core.nodes.text)."""
        values = {"input": self.input, "request": self.request, "session_id": self.session_id or "",
                  "from": self.outputs}
        return render(template, lookup_in(values, dict(os.environ), self.vars))

    def path(self, relative: str) -> Path:
        """A path inside the project. Raises NodeError for one outside it (e.g. "../" from a request)."""
        root = self.root.resolve()
        path = (root / relative).resolve()
        if path != root and root not in path.parents:
            raise NodeError(f"'{relative}' is outside the project", retry=False)
        return path

    def log(self, text: str) -> None:
        """A line for the chat's activity view."""
        self.emit({"event": "log", "text": text})


@dataclass
class NodeType:
    name: str
    folder: Path
    version: str = "0.0.0"
    label: str = ""
    description: str = ""
    entry: str = "node.py:run"
    requires: list[str] = field(default_factory=list)
    fields: list[dict[str, Any]] = field(default_factory=list)
    builtin: bool = False
    _module: Any = None

    def module(self):
        """node.py, loaded on first use."""
        if self._module is None:
            filename = self.entry.split(":", 1)[0]
            spec = importlib.util.spec_from_file_location(f"modulus_node_{self.name}", self.folder / filename)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self._module = module
        return self._module

    def runner(self) -> Callable:
        name = self.entry.split(":", 1)[1] if ":" in self.entry else "run"
        run = getattr(self.module(), name, None)
        if not callable(run):
            raise NodeError(f"{self.folder / self.entry.split(':', 1)[0]} has no {name}() function")
        return run

    def defaults(self) -> dict[str, Any]:
        return {f["key"]: f["default"] for f in self.fields if "default" in f}

    def check(self, config: dict[str, Any]) -> Iterable[str]:
        """Problems with a step's settings for this type: the manifest's rules, then the node's own check()."""
        for f in self.fields:
            value = config.get(f["key"])
            if value is None:
                if f.get("required"):
                    yield f"needs '{f['key']}'" + (f" ({f['hint']})" if f.get("hint") else "")
                continue
            kind = f.get("kind", "string")
            expected = {"string": str, "text": str, "enum": str, "secret": str, "bool": bool, "list": list, "dict": dict}.get(kind)
            if kind == "secret" and isinstance(value, str):
                # The value itself never belongs in a file someone might share: a reference to where it is does
                if not value.startswith("@"):
                    yield (f"'{f['key']}' is a secret, so it can't be written in the file: use @secret:NAME (the editor's "
                           "masked field saves the value and writes that), or @env:NAME")
                elif value.startswith("@secret:") and not get_secret(value[len("@secret:"):]):
                    yield f"'{f['key']}' refers to the secret {value[len('@secret:'):]}, which isn't set (set it in `modulus config`)"
            elif kind == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))):
                yield f"'{f['key']}' should be a number"
            elif expected and not isinstance(value, expected):
                yield f"'{f['key']}' should be {'text' if expected is str else expected.__name__}"
            elif kind == "enum" and value not in f.get("options", []):
                yield f"'{f['key']}' is '{value}'; use one of {', '.join(map(str, f.get('options', [])))}"
            elif f.get("template"):
                for text in _strings(value):
                    problem = check_template(text)
                    if problem:
                        yield f"'{f['key']}' {problem}"
                        break
        known = {f["key"] for f in self.fields}
        for key in config:
            if key not in known:
                yield f"'{key}' isn't a setting of {self.name} nodes ({', '.join(sorted(known)) or 'it has none'})"
        check = getattr(self.module(), "check", None) if (self.folder / "node.py").is_file() else None
        if callable(check):
            problems: Any = check(config)
            yield from (problems or [])

    def run(self, input_text: str, config: dict[str, Any], ctx: NodeContext) -> str:
        """Fill in template fields, call the node, and turn what it returns into text."""
        from modulus.core.nodes.text import as_text
        settings = {k: _resolve(v, ctx.vars) for k, v in {**self.defaults(), **config}.items()}
        ctx.written = dict(settings)
        for f in self.fields:
            if f.get("template") and f["key"] in settings:
                settings[f["key"]] = _render_all(settings[f["key"]], ctx)
        run = self.runner()
        result = run(input_text, settings, ctx) if len(inspect.signature(run).parameters) >= 3 else run(input_text, settings)
        return as_text(result)

    def to_dict(self) -> dict[str, Any]:
        """For the editor, which builds the step's form from it."""
        return {"name": self.name, "label": self.label or self.name, "version": self.version,
                "description": self.description, "fields": self.fields, "builtin": self.builtin,
                "source": "built-in" if self.builtin else f"{PROJECT_NODES_DIR}/{self.name}"}


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _strings(v)


def _resolve(value: Any, vars: dict[str, Any]) -> Any:
    """@env:NAME, @secret:NAME and @var:NAME values, as everywhere else in a project (missing ones become None)."""
    if isinstance(value, str) and value.startswith("@env:"):
        return os.environ.get(value[len("@env:"):])
    if isinstance(value, str) and value.startswith("@secret:"):
        return get_secret(value[len("@secret:"):])
    if isinstance(value, str) and value.startswith("@var:"):
        return vars.get(value[len("@var:"):])
    if isinstance(value, dict):
        return {k: _resolve(v, vars) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve(v, vars) for v in value]
    return value


def _render_all(value: Any, ctx: NodeContext) -> Any:
    """Fill in templates in a value, and in the strings inside a table or list."""
    if isinstance(value, str):
        return ctx.render(value)
    if isinstance(value, dict):
        return {k: _render_all(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [_render_all(v, ctx) for v in value]
    return value


def read_manifest(folder: Path, builtin: bool = False) -> NodeType:
    """A node type from its folder. Raises ValueError for a manifest that's missing or wrong."""
    path = folder / MANIFEST
    if not path.is_file():
        raise ValueError(f"no {MANIFEST}")
    try:
        doc = parse(path.read_text(encoding="utf-8")).unwrap()
    except ParseError as e:
        raise ValueError(str(e)) from e
    node = doc.get("node")
    if not isinstance(node, dict):
        raise ValueError("no [node] table")
    name = str(node.get("name") or folder.name)
    if name != folder.name:
        raise ValueError(f"[node] name is '{name}' but the folder is '{folder.name}'; they must match")
    if not NAME.match(name):
        raise ValueError(f"'{name}' isn't a valid node type name (lowercase letters, digits and _)")
    fields = doc.get("field", [])
    if not isinstance(fields, list):
        raise ValueError("fields are [[field]] tables")
    seen = set()
    for f in fields:
        if not isinstance(f, dict) or not isinstance(f.get("key"), str):
            raise ValueError("every [[field]] needs a key")
        if f["key"] in STEP_KEYS:
            raise ValueError(f"field '{f['key']}' is a setting every step has; name it something else")
        if f["key"] in seen:
            raise ValueError(f"two fields are called '{f['key']}'")
        seen.add(f["key"])
        if f.get("kind", "string") not in FIELD_KINDS:
            raise ValueError(f"field '{f['key']}' has kind '{f.get('kind')}'; use one of {', '.join(FIELD_KINDS)}")
        f.setdefault("kind", "string")
    entry = str(node.get("entry", "node.py:run"))
    if not (folder / entry.split(":", 1)[0]).is_file():
        raise ValueError(f"no {entry.split(':', 1)[0]} next to {MANIFEST}")
    return NodeType(
        name=name, folder=folder, version=str(node.get("version", "0.0.0")), label=str(node.get("label", "")),
        description=str(node.get("description", "")), entry=entry,
        requires=[str(r) for r in node.get("requires", [])], fields=fields, builtin=builtin,
    )


@dataclass
class NodeTypes:
    types: dict[str, NodeType] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)    # folder (relative to the project) -> problem

    def get(self, name: str) -> NodeType | None:
        return self.types.get(name)

    def __contains__(self, name: str) -> bool:
        return name in self.types


_builtin: dict[str, NodeType] | None = None
_builtin_lock = threading.Lock()


def builtin_types() -> dict[str, NodeType]:
    global _builtin
    with _builtin_lock:
        if _builtin is None:
            _builtin = {folder.name: read_manifest(folder, builtin=True)
                        for folder in sorted(BUILTIN_DIR.iterdir()) if (folder / MANIFEST).is_file()}
        return dict(_builtin)


def load_node_types(root: Path = Path(".")) -> NodeTypes:
    """The built-in node types plus the project's nodes/<name>/ folders."""
    result = NodeTypes(builtin_types())
    folder = Path(root) / PROJECT_NODES_DIR
    if not folder.is_dir():
        return result
    for sub in sorted(folder.iterdir()):
        if not sub.is_dir() or sub.name.startswith((".", "_")):
            continue
        where = f"{PROJECT_NODES_DIR}/{sub.name}"
        if sub.name in result.types:
            result.errors[where] = f"'{sub.name}' is a built-in node type; give this one another name"
            continue
        try:
            result.types[sub.name] = read_manifest(sub)
        except ValueError as e:
            result.errors[where] = str(e)
    return result


__all__ = ["NodeContext", "NodeError", "NodeType", "NodeTypes", "TemplateError", "builtin_types", "load_node_types",
           "read_manifest", "PROJECT_NODES_DIR", "STEP_KEYS"]
