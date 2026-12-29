# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Node types: the building blocks of flows besides agents and subflows. Each node type declares a
`kind` in node.toml's `[node]` table:

- `"step"` (default): runs on the value that reaches it, picked with `type = "<name>"` in a flow's
  `[node.<name>]` block. Its entry point is `run(input, config, ctx)`.
- `"trigger"`: where work comes into a flow. It serves HTTP routes under `/hooks/<node_name><path>`
  (`routes(config, ctx) -> list[(method, path, handler)]`) and starts runs in the background,
  takes over the terminal (`run(config, ctx)`), or is asked at intervals what is new
  (`poll(config, ctx) -> list[PollEvent]`, see modulus.core.polling). It owns the conversation with whoever started a
  run: optional `ask`, `progress`, `failed` and `notify` get that run's questions and news.
- `"reply"`: where a result goes, reached by a flow's edges and routes like any node. Its entry
  point is `send(reply_to, message, config, ctx)`.

A node type is a folder with two files:

    node.toml   what it is, and the settings it takes:
                    [node]  name, kind ("step" | "trigger" | "reply"), version, description, label,
                            entry ("node.py:run"), requires
                    [[field]]  key, kind, required, default, options, placeholder, hint, template
    node.py     step:   def run(input: str, config: dict, ctx: NodeContext) -> str | JSON
                trigger: def routes(config: dict, ctx: SourceContext) -> list[(method, path, handler)]
                         def run(config: dict, ctx: SourceContext)        (takes over the terminal)
                         def poll(config: dict, ctx: SourceContext) -> list[PollEvent]  (asked at intervals)
                         def ask(reply_to, question, choices, wait_key, config, ctx: SinkContext)  (optional)
                         def progress(reply_to, event: dict, config: dict, ctx: SinkContext)  (optional)
                         def failed(reply_to, error: str, config: dict, ctx: SinkContext)     (optional)
                         def notify(reply_to, text: str, config: dict, ctx: SinkContext)      (optional)
                reply:  def send(reply_to, message: str, config: dict, ctx: SinkContext)
                all:    def check(config: dict) -> list of problems     (optional, used by modulus verify)

Field kinds are the editor's: string, text, number, bool, enum, list, dict. `template = true` marks
a field whose text is filled in with {placeholders} (see modulus.core.nodes.text) before run().
`function_path = true` marks a string field naming a function ("functions/file.fn"): the editor
links to its file.
Values like "@env:NAME" and "@var:NAME" are resolved first, as everywhere else in a project.

Modulus ships its own node types in this package's builtin/ folder, in the same format, and a
project can add more in nodes/<name>/. Installed packs under packs/<pack>/nodes/<type>/ provide
node types named "<pack>.<type>" (e.g. `type = "greet.hello"` in a flow's
`[node.<name>]` blocks), while built-in and project node types keep their bare names.
"""
import importlib.util
import inspect
import json
import os
import re
import threading
import tomllib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from modulus.core.nodes.text import TemplateError, check_template, lookup_in, render

BUILTIN_DIR = Path(__file__).parent / "builtin"
# Packs Modulus ships with (terminal, web, api): their node types are "<pack>.<type>", like an
# installed pack's, without installing anything
BUNDLED_PACKS_DIR = Path(__file__).resolve().parents[2] / "packs"
PROJECT_NODES_DIR = "nodes"
MANIFEST = "node.toml"
NODE_KINDS = ("step", "trigger", "reply")
# Kinds before 0.23, refused with their new name
OLD_KINDS = {"source": "trigger", "sink": "reply"}
FIELD_KINDS = ("string", "text", "number", "bool", "enum", "list", "dict")
# Step settings every type shares, which a node type's fields can't reuse
STEP_KEYS = {"type", "agent", "next", "routes", "retries", "retry_delay", "timeout", "on_error"}
# Settings every polled trigger takes, whether or not its type lists them (see modulus.core.polling)
POLL_SETTINGS = {"every", "at_start", "max_minutes"}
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
    reply_to: Any = None
    # Lets the flow's loops go round max_rounds more times: for an on_max_rounds step that sends the work back
    more_rounds: Callable[[], None] = lambda: None
    # The tools each agent step called in its latest round: [{name, arguments, result, is_error}, ...]
    tool_calls: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # What the steps before this one did, in order: {step, output, ...}, and a flow step's own steps under "trace"
    trace: list[dict[str, Any]] = field(default_factory=list)
    # The names people see for the flow's steps that run an agent or a flow (`title`, else the agent's or step's name)
    titles: dict[str, str] = field(default_factory=dict)

    def stopped(self) -> bool:
        """Whether the request was stopped. A node that loops or waits should check it and return early."""
        return self.cancel is not None and self.cancel.is_set()

    def render(self, template: str) -> str:
        """Fill in {input}, {from.step}, {vars.X}, ... (see modulus.core.nodes.text)."""
        values = {"input": self.input, "request": self.request, "session_id": self.session_id or "",
                  "from": self.outputs, "reply_to": self.reply_to}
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

    def notice(self, text: str) -> None:
        """A line that stays in the chat's transcript: what the person should know, such as where their request went."""
        self.emit({"event": "notice", "text": text})


@dataclass
class HttpResponse:
    """Custom HTTP response returned by a trigger node's route handler."""
    status: int
    body: Any = ""
    headers: dict[str, str] | None = None


@dataclass
class HttpRequest:
    """HTTP request passed to a trigger node's route handler."""
    method: str
    path: str
    headers: dict[str, str]
    query: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


def _safe_path(root: Path, relative: str) -> Path:
    resolved_root = root.resolve()
    path = (resolved_root / relative).resolve()
    if path != resolved_root and resolved_root not in path.parents:
        raise NodeError(f"'{relative}' is outside the project", retry=False)
    return path


@dataclass
class PollEvent:
    """
    Something a trigger's poll() found. The first time its key is seen, a run starts with `message` as its input; the
    same key never starts another. `reply_to` is as for SourceContext.start_run, {"key": key} by default. One with `skip`
    (why, in words) never starts a run, later either: its key is saved with the reason only.
    """
    key: str
    message: str
    reply_to: Any = None
    max_cost: float | None = None
    skip: str = ""


@dataclass
class SourceContext:
    """What a trigger node's routes(), run(), poll() and handlers can see and do."""
    root: Path
    vars: dict[str, Any] = field(default_factory=dict)
    _start_run: Callable[..., str] = field(default=lambda text, reply_to, session_id, max_cost=None, run_id=None: "")
    _resume_waiting: Callable[[str, str], str] = field(
        default=lambda wait_key, answer: (_ for _ in ()).throw(KeyError(wait_key))
    )
    _runs: Callable[[], list[dict[str, Any]]] = field(default=list)
    _stop: Callable[[str], Any] = field(default=lambda run_id: None)
    _log: Callable[[str], None] = field(default=lambda text: None)
    _next_poll: Callable[[float], None] = field(default=lambda seconds: None)
    _claims: Callable[[], dict[str, dict[str, Any]]] = field(default=dict)

    def start_run(self, text: str, reply_to: Any = None, session_id: str | None = None,
                  max_cost: float | None = None, run_id: str | None = None) -> str:
        """
        Create a run record with reply_to and run it in the background, returning its run_id at once. With a
        `run_id` of your own it starts once: when there's a run with that id already, nothing happens.
        """
        return self._start_run(text, reply_to, session_id, max_cost, run_id)

    def next_poll(self, seconds: float) -> None:
        """In poll(): don't ask again for this long (a rate limit), when that's later than `every`; a day at most."""
        self._next_poll(seconds)

    def claims(self) -> dict[str, dict[str, Any]]:
        """
        In poll(): a copy of what's saved for each event key this trigger returned before. One that started a run has
        `run` (its id) and `claimed` (when), one that was skipped has `skipped` (why).
        """
        return self._claims()

    def resume_waiting(self, wait_key: str, answer: str) -> str:
        """Deliver `answer` to the run waiting on `wait_key`, resume it in the background, and return its run_id."""
        return self._resume_waiting(wait_key, answer)

    def runs(self) -> list[dict[str, Any]]:
        """Recent runs of this flow as dicts with at least id, status, step and reply_to."""
        return self._runs()

    def stop(self, run_id: str) -> Any:
        """Stop an active run by ID."""
        return self._stop(run_id)

    def path(self, relative: str) -> Path:
        """A path inside the project. Raises NodeError for one outside it."""
        return _safe_path(self.root, relative)

    def log(self, text: str) -> None:
        self._log(text)


@dataclass
class SinkContext:
    """What a node's send(), ask(), progress(), failed() and notify() can see and do."""
    root: Path
    vars: dict[str, Any] = field(default_factory=dict)
    node: str = ""                                 # which node this is, as "flow/node"
    _log: Callable[[str], None] = field(default=lambda text: None)
    _answer: Callable[[str], None] = field(default=lambda text: None)

    def answer(self, text: str) -> None:
        """
        Answer the person waiting on the run's connection (the terminal chat, the chat page, an API
        request). Does nothing for a run nobody waits on, such as one a Discord command started.
        """
        self._answer(text)

    def path(self, relative: str) -> Path:
        """A path inside the project. Raises NodeError for one outside it."""
        return _safe_path(self.root, relative)

    def log(self, text: str) -> None:
        self._log(text)


@dataclass
class NodeType:
    name: str
    folder: Path
    kind: str = "step"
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
            mod_name = f"modulus_node_{self.name.replace('.', '_')}"
            spec = importlib.util.spec_from_file_location(mod_name, self.folder / filename)
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self._module = module
        return self._module

    def load_error(self) -> str | None:
        """Why its Python file can't be loaded (a missing import, say), in one line, or None when it can."""
        try:
            self.module()
        except Exception as e:
            return f"can't be loaded: {type(e).__name__}: {' '.join(str(e).split())}"
        return None

    def runner(self) -> Callable:
        name = self.entry.split(":", 1)[1] if ":" in self.entry else "run"
        run = getattr(self.module(), name, None)
        if not callable(run):
            raise NodeError(f"{self.folder / self.entry.split(':', 1)[0]} has no {name}() function")
        return run

    def defaults(self) -> dict[str, Any]:
        return {f["key"]: f["default"] for f in self.fields if "default" in f}

    def resolve_config(self, config: dict[str, Any], vars: dict[str, Any]) -> dict[str, Any]:
        """Merge defaults with config and resolve @env: and @var: references."""
        return {k: _resolve(v, vars) for k, v in {**self.defaults(), **config}.items()}

    def has_callable(self, name: str) -> bool:
        """Whether this node type's module defines a callable with the given name."""
        return callable(getattr(self.module(), name, None))

    def check(self, config: dict[str, Any]) -> Iterable[str]:
        """Problems with a step's settings for this type: the manifest's rules, then the node's own check()."""
        for f in self.fields:
            value = config.get(f["key"])
            if value is None:
                if f.get("required"):
                    yield f"needs '{f['key']}'" + (f" ({f['hint']})" if f.get("hint") else "")
                continue
            kind = f.get("kind", "string")
            expected = {"string": str, "text": str, "enum": str, "bool": bool, "list": list, "dict": dict}.get(kind)
            if kind == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))):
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
        if self.kind == "trigger" and "port" not in known:
            # Every trigger that serves HTTP listens on a port, whether or not its type lists the setting
            known.add("port")
            port = config.get("port")
            if port is not None and (isinstance(port, bool) or not isinstance(port, int)) \
                    and not (isinstance(port, str) and port.startswith(("@var:", "@env:"))):
                yield "'port' should be a number"
        # verify reports code that can't be loaded, once for the type; a trigger's settings may be a polled one's then
        broken = self.load_error() is not None
        if self.kind == "trigger" and (broken or self.has_callable("poll")):
            known |= POLL_SETTINGS
        for key in config:
            if key not in known:
                yield f"'{key}' isn't a setting of {self.name} nodes ({', '.join(sorted(known)) or 'it has none'})"
        check = getattr(self.module(), "check", None) if not broken and (self.folder / "node.py").is_file() else None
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
        if self.kind == "reply":
            # A reply sends what reaches it where it publishes, and passes it on unchanged (its path ends here)
            from modulus.core.reply import current_answer, replies_on
            answer = current_answer(self.name.split(".", 1)[0] if "." in self.name else None)
            if not replies_on():
                # One request with -p: what would have been sent is the answer printed
                answer(input_text)
                return input_text
            send = getattr(self.module(), "send", None)
            if not callable(send):
                raise NodeError(f"{self.folder / 'node.py'} has no send() function")
            sink_ctx = SinkContext(root=ctx.root, vars=ctx.vars, _answer=answer, node=f"{ctx.flow}/{ctx.step}",
                                   _log=lambda text: print(f"[{ctx.step}] {text}", flush=True))
            send(ctx.reply_to, input_text, settings, sink_ctx)
            return input_text
        if self.kind == "trigger":
            raise NodeError(f"'{self.name}' is a trigger: work comes into a flow through it, so it can't run as a step")
        run = self.runner()
        result = run(input_text, settings, ctx) if len(inspect.signature(run).parameters) >= 3 else run(input_text, settings)
        return as_text(result)

    def to_dict(self) -> dict[str, Any]:
        """For the editor, which builds the step's form from it."""
        pack = self.name.split(".", 1)[0] if "." in self.name else None
        return {"name": self.name, "label": self.label or self.name, "version": self.version, "kind": self.kind,
                "pack": pack, "description": self.description, "fields": self.fields, "builtin": self.builtin,
                "source": "built-in" if self.builtin else (f"packs/{pack}" if pack else f"{PROJECT_NODES_DIR}/{self.name}")}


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
    """@env:NAME and @var:NAME values, as everywhere else in a project (missing ones become None)."""
    if isinstance(value, str) and value.startswith("@env:"):
        return os.environ.get(value[len("@env:"):])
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
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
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
    kind = str(node.get("kind") or "step")
    if kind in OLD_KINDS:
        raise ValueError(f'[node] kind is "{kind}", which is now "{OLD_KINDS[kind]}" (Modulus 0.23)')
    if kind not in NODE_KINDS:
        raise ValueError(f"[node] kind is '{kind}'; use one of {', '.join(NODE_KINDS)}")
    entry = str(node.get("entry", "node.py:run"))
    if not (folder / entry.split(":", 1)[0]).is_file():
        raise ValueError(f"no {entry.split(':', 1)[0]} next to {MANIFEST}")
    return NodeType(
        name=name, folder=folder, kind=kind, version=str(node.get("version", "0.0.0")),
        label=str(node.get("label", "")), description=str(node.get("description", "")), entry=entry,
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


_bundled: dict[str, NodeType] | None = None


def bundled_types() -> dict[str, NodeType]:
    """The node types of the packs Modulus ships with, by qualified name ("web.chat")."""
    global _bundled
    with _builtin_lock:
        if _bundled is None:
            _bundled = {}
            for pack in sorted(BUNDLED_PACKS_DIR.iterdir()) if BUNDLED_PACKS_DIR.is_dir() else []:
                for folder in sorted((pack / PROJECT_NODES_DIR).iterdir()) if (pack / PROJECT_NODES_DIR).is_dir() else []:
                    if (folder / MANIFEST).is_file():
                        nt = read_manifest(folder, builtin=True)
                        nt.name = f"{pack.name}.{nt.name}"
                        _bundled[nt.name] = nt
        return dict(_bundled)


def bundled_pack_names() -> set[str]:
    return {name.split(".", 1)[0] for name in bundled_types()}


def load_node_types(root: Path = Path(".")) -> NodeTypes:
    """The built-in node types, the bundled packs', the project's nodes/<name>/ folders, and installed packs' node types."""
    result = NodeTypes({**builtin_types(), **bundled_types()})
    folder = Path(root) / PROJECT_NODES_DIR
    if folder.is_dir():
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

    packs_dir = Path(root) / "packs"
    if packs_dir.is_dir():
        for pack in sorted(packs_dir.iterdir()):
            if not pack.is_dir() or pack.name.startswith((".", "_")):
                continue
            if pack.name in bundled_pack_names():
                result.errors[f"packs/{pack.name}"] = f"'{pack.name}' is a pack Modulus ships with; give this one another name"
                continue
            pack_nodes = pack / PROJECT_NODES_DIR
            if not pack_nodes.is_dir():
                continue
            for sub in sorted(pack_nodes.iterdir()):
                if not sub.is_dir() or sub.name.startswith((".", "_")):
                    continue
                where = f"packs/{pack.name}/{PROJECT_NODES_DIR}/{sub.name}"
                try:
                    nt = read_manifest(sub)
                    qualified = f"{pack.name}.{nt.name}"
                    nt.name = qualified
                    result.types[qualified] = nt
                except ValueError as e:
                    result.errors[where] = str(e)
    return result


__all__ = ["HttpRequest", "HttpResponse", "NODE_KINDS", "NodeContext", "NodeError", "NodeType", "NodeTypes",
           "SinkContext", "SourceContext", "TemplateError", "builtin_types", "load_node_types",
           "read_manifest", "PROJECT_NODES_DIR", "STEP_KEYS"]
