# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Local HTTP server behind `modulus config`.

Serves the node editor and a small JSON API over the project in the working directory. A file
is named by its kind ("agent", "flow", "deployment", or "project" for modulus.toml) and name:

    GET  /api/project              the library: every agent, flow and deployment, with a summary of each
    GET  /api/mtimes               modification times of the project's files, to notice outside edits
    GET  /api/doc?kind=&name=      blocks, raw text, layout and issues for one file on disk
    POST /api/preview              {kind, name, blocks, renames}: the text (and issues) saving would produce
    POST /api/save                 write blocks to disk; 409 if the file changed since the editor loaded it
    POST /api/create               {kind, name, copy?}: a new file (copy: duplicate another file of that kind)
    POST /api/rename               {kind, from, to}: rename a file, and the flows/deployments that use it
    POST /api/delete               {kind, name}
    PUT  /api/layout               {kind, name, layout}: remember node positions in .modulus.layout.json
    GET  /api/file?path=           a text file in the project, e.g. a prompt loaded with @file:
    POST /api/file                 {path, text, mtime}: write it; 409 if it changed since it was read
    GET  /api/secrets              the names of the project's secrets (never their values)
    POST /api/secrets              {name, value}: keep a secret in .modulus/secrets/, for @secret:NAME
    POST /api/secrets/delete       {name}
    GET  /api/running              deployments `modulus run` is serving from this project
    POST /api/apply                {deployment?}: reload running deployments from the saved files, and
                                   start the project's deployments that aren't running yet
    POST /api/test                 {kind, name, message}: try an agent or flow from the saved files in the
                                   `modulus run` that's serving this project, streaming its progress

The editor only edits files. `modulus run` runs deployments; Apply asks a running one to reload
the saved files, and Test asks it to try an agent or flow (see modulus.core.live and
modulus.core.testing). The editor passes the request on with the run's token, so the page never sees it.
"""
import ipaddress
import json
import threading
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from tomlkit.exceptions import ParseError

from modulus.core.live import TEST_ROUTE, TOKEN_HEADER, apply_running, running_deployments
from modulus.core.nodes import load_node_types
from modulus.core.parser import NAME_PATTERN
from modulus.core.project import KIND_DIRS, KINDS, LAYOUT_FILE, PROJECT_FILE, list_names, load_project, relative_path
from modulus.core.secrets import delete_secret, list_secrets, set_secret
from modulus.editor.document import read_blocks, write_blocks

STATIC_DIR = Path(__file__).parent / "static"
CONTENT_TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


class HostCheck:
    """
    Which Host headers the editor answers. Refusing other names blocks DNS rebinding (a web page
    on an attacker's domain re-pointing that domain at this machine). Bare IP addresses can't be
    re-pointed, so they're safe to accept when the editor listens beyond localhost.
    """

    def __init__(self, listen_host: str, allowed_names=()):
        self.remote = not _is_loopback(listen_host)
        self.allowed = {name.lower() for name in allowed_names}

    def ok(self, host_header: str) -> bool:
        host = host_header.strip().lower()
        if host.startswith("["):  # [IPv6]:port
            host = host[: host.find("]") + 1]
        else:
            host = host.rsplit(":", 1)[0]
        if host in LOCAL_HOSTS or host in self.allowed:
            return True
        return self.remote and _is_ip_literal(host)


def _is_loopback(listen_host: str) -> bool:
    if listen_host == "localhost":
        return True
    try:
        return ipaddress.ip_address(listen_host).is_loopback
    except ValueError:
        return False


def check(root: Path, kind: str, name: str, text: str | None = None) -> list[str]:
    """
    Run `modulus verify` on the project (with `text` in place of this file, if given) and return
    the problems in this file.
    """
    # Imported here so the editor doesn't pull in the CLI package at import time
    from modulus.core.verify import verify_project

    overrides = {} if text is None else {(kind, name): text}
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

NEW_FILES = {
    "flow": '[flow]\ndescription = ""\n',
    "deployment": "[deployment]\nport = 8080\n",
}


class Project:
    """The project's files, as the editor reads and writes them."""

    def __init__(self, root: Path, focus: str | None = None):
        self.root = root
        # The deployment the editor works on (`modulus config <deployment>`), if it's limited to one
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

    def save_layout(self, kind: str, name: str, layout: dict[str, Any]) -> None:
        with self.lock:
            layouts = self.layouts()
            layouts[relative_path(kind, name)] = layout
            self.layout_path.write_text(json.dumps(layouts, indent=2, sort_keys=True) + "\n", encoding="utf-8")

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
        """Every agent, flow and deployment, with what the editor shows about each in its sidebar and menus."""
        # Imported here so the editor doesn't pull in the CLI package at import time
        from modulus.core.verify import verify_project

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
            flows.append(entry("flow", name, description=flow.description if flow else "",
                               agents=list(dict.fromkeys(s.agent for s in flow.steps.values() if s.is_agent)) if flow else [],
                               flows=list(dict.fromkeys(s.flow for s in flow.steps.values() if s.is_flow)) if flow else []))

        deployments = []
        for name in list_names(self.root, "deployment"):
            deployment = project.deployments.get(name)
            deployments.append(entry("deployment", name, port=deployment.port if deployment else None,
                                     nodes=[{"name": n.name, "type": n.type, "flow": n.flow if n.type == "flow" else None}
                                            for n in deployment.nodes.values()] if deployment else []))

        focus = None
        if self.focus:
            # The deployment's own files: it, the flows it runs (and the flows they run), and their agents
            config = project.deployments.get(self.focus)
            flows_used = project.deployment_flows(config) if config else []
            focus = {"deployment": self.focus, "flows": flows_used, "agents": project.flow_agents(flows_used)}

        return {
            "directory": self.root.name,
            "focus": focus,
            "agents": agents,
            "flows": flows,
            "deployments": deployments,
            "project_issues": counts.get(PROJECT_FILE, 0),
            "vars": sorted(project.vars.values),
            "secrets": list_secrets(self.root),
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

    def create(self, kind: str, name: str, copy: str | None = None) -> str | None:
        """Returns an error message, or None once the file exists."""
        if kind not in KINDS:
            return f"Unknown kind '{kind}'"
        if not NAME_PATTERN.match(name or ""):
            return "Use letters, digits, - and _ only."
        path = self.path(kind, name)
        if path.exists():
            return f"There's already {'an' if kind == 'agent' else 'a'} {kind} called “{name}”."
        if copy:
            text = self.text(kind, copy)
            if kind == "agent":
                text = self._copy_prompt(text, name)
        elif kind == "agent":
            models = _first_provider_and_llm(self.root)
            text = NEW_AGENT.format(llm=models[1], models=models[0]) if models else \
                NEW_AGENT.format(llm="default", models=DEFAULT_MODELS)
        else:
            text = NEW_FILES[kind]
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
        prompt = agent and agent["values"].get("prompt")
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
        with self.lock:
            layouts = self.layouts()
            if layouts.pop(relative_path(kind, name), None) is not None:
                self.layout_path.write_text(json.dumps(layouts, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def rename(self, kind: str, old: str, new: str) -> str | None:
        """Rename a file and update what refers to it: flow steps and agent tools that use an agent, deployments that run a flow."""
        if not NAME_PATTERN.match(new or ""):
            return "Use letters, digits, - and _ only."
        if self.path(kind, new).exists():
            return f"There's already {'an' if kind == 'agent' else 'a'} {kind} called “{new}”."
        with self.lock:
            self.path(kind, old).rename(self.path(kind, new))
            layouts = self.layouts()
            if relative_path(kind, old) in layouts:
                layouts[relative_path(kind, new)] = layouts.pop(relative_path(kind, old))
                self.layout_path.write_text(json.dumps(layouts, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        if kind == "agent":
            self._update_refs("flow", lambda b: b["section"] == "step" and b["values"].get("agent") == old,
                              lambda b: b["values"].__setitem__("agent", new))
            # Agent tools in other agents that hand tasks to it
            self._update_refs("agent", lambda b: b["section"] == "tool" and b["values"].get("type") == "agent"
                              and b["values"].get("agent") == old, lambda b: b["values"].__setitem__("agent", new))
        elif kind == "flow":
            def runs_old(b):
                return b["section"] == "flow" and (b["values"].get("flow") or b["name"]) == old
            self._update_refs("deployment", runs_old, lambda b: b["values"].__setitem__("flow", new))
            self._update_refs("flow", lambda b: b["section"] == "step" and b["values"].get("flow") == old,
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


def make_handler(project: Project, host_check: HostCheck):
    def doc_key(data: dict[str, Any]):
        kind = data.get("kind", "")
        name = data.get("name", "") if kind != "project" else ""
        if kind != "project" and (kind not in KINDS or not NAME_PATTERN.match(name or "")):
            raise ValueError("bad file")
        return kind, name

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data: Any, status: int = HTTPStatus.OK) -> None:
            self._send(status, json.dumps(data).encode("utf-8"), "application/json")

        def _body(self) -> Any:
            raw_len = self.headers.get("Content-Length") or "0"
            try:
                length = int(raw_len)
            except ValueError:
                self._json({"error": "invalid Content-Length"}, HTTPStatus.BAD_REQUEST)
                return None
            if length < 0:
                self._json({"error": "invalid Content-Length"}, HTTPStatus.BAD_REQUEST)
                return None
            if length > 10 * 1024 * 1024:
                self._json({"error": "request body too large"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return None
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, UnicodeDecodeError):
                self._json({"error": "invalid JSON body"}, HTTPStatus.BAD_REQUEST)
                return None
            if not isinstance(data, dict):
                self._json({"error": "JSON body must be an object"}, HTTPStatus.BAD_REQUEST)
                return None
            return data

        def _local(self) -> bool:
            # Refuse requests addressed to any other hostname (DNS rebinding); see HostCheck
            if host_check.ok(self.headers.get("Host") or ""):
                return True
            self._send(HTTPStatus.FORBIDDEN, b"forbidden: open the editor by IP address or localhost, "
                       b"or allow this name with --allow-host", "text/plain")
            return False

        def _test(self, body: dict[str, Any]) -> None:
            """Pass a test on to the running deployment and its progress lines back, as they come."""
            running = running_deployments(project.root)
            if not running:
                return self._json({"error": "Nothing is running: start a deployment of this project with "
                                            "modulus run, then test"}, HTTPStatus.CONFLICT)
            info = running[0]
            request = urllib.request.Request(
                f"http://127.0.0.1:{info['port']}{TEST_ROUTE}", method="POST",
                data=json.dumps({k: body.get(k) for k in ("kind", "name", "message", "session_id")}).encode(),
                headers={"Content-Type": "application/json", TOKEN_HEADER: info["token"]})
            try:
                upstream = urllib.request.urlopen(request, timeout=900)
            except urllib.error.HTTPError as e:
                return self._json({"error": f"The running deployment refused the test (HTTP {e.code}): restart "
                                            f"modulus run if it's older than this editor"}, HTTPStatus.BAD_GATEWAY)
            except (urllib.error.URLError, OSError) as e:
                return self._json({"error": f"Couldn't reach modulus run on port {info['port']}: "
                                            f"{getattr(e, 'reason', e)}"}, HTTPStatus.BAD_GATEWAY)
            # No length: the lines are passed on as they arrive, and closing the connection ends them
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            with upstream:
                try:
                    for line in upstream:
                        self.wfile.write(line)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass    # the page stopped the test: closing upstream stops it there too
            self.close_connection = True

        def do_GET(self):
            if not self._local():
                return
            path, _, query = self.path.partition("?")
            if path == "/api/project":
                return self._json(project.library())
            if path == "/api/mtimes":
                return self._json(project.mtimes())
            if path == "/api/secrets":
                return self._json({"names": list_secrets(project.root)})
            if path == "/api/running":
                return self._json([{"deployment": r["deployment"], "port": r["port"]}
                                   for r in running_deployments(project.root)])
            if path == "/api/file":
                params = {k: v[0] for k, v in parse_qs(query).items()}
                data = project.read_text_file(params.get("path", ""))
                if data is None:
                    return self._json({"error": "That file can't be opened here"}, HTTPStatus.BAD_REQUEST)
                return self._json(data)
            if path == "/api/doc":
                params = {k: v[0] for k, v in parse_qs(query).items()}
                try:
                    kind, name = doc_key(params)
                except ValueError:
                    return self._json({"error": "bad file"}, HTTPStatus.BAD_REQUEST)
                return self._json(project.doc(kind, name))

            asset = STATIC_DIR / ("index.html" if path == "/" else path.lstrip("/"))
            if asset.resolve().parent != STATIC_DIR.resolve() or not asset.is_file():
                return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
            self._send(HTTPStatus.OK, asset.read_bytes(), CONTENT_TYPES.get(asset.suffix, "text/plain"))

        def do_POST(self):
            if not self._local():
                return
            body = self._body()
            if body is None:
                return
            try:
                kind, name = doc_key(body) if self.path in ("/api/preview", "/api/save", "/api/create",
                                                            "/api/delete") else (body.get("kind"), None)
            except ValueError:
                return self._json({"error": "bad file"}, HTTPStatus.BAD_REQUEST)

            if self.path == "/api/preview":
                text = write_blocks(project.text(kind, name), body["blocks"], body.get("renames", []), kind)
                return self._json({"text": text, "issues": check(project.root, kind, name, text)})

            if self.path == "/api/save":
                with project.lock:
                    if not body.get("force") and project.mtime(kind, name) != body.get("mtime"):
                        return self._json({"conflict": True}, HTTPStatus.CONFLICT)
                    text = write_blocks(project.text(kind, name), body["blocks"], body.get("renames", []), kind)
                    project.path(kind, name).parent.mkdir(parents=True, exist_ok=True)
                    project.path(kind, name).write_text(text, encoding="utf-8")
                return self._json(project.doc(kind, name))

            if self.path == "/api/create":
                error = project.create(kind, name, body.get("copy"))
                if error:
                    return self._json({"error": error}, HTTPStatus.CONFLICT)
                return self._json(project.doc(kind, name))

            if self.path == "/api/rename":
                if kind not in KINDS or not NAME_PATTERN.match(body.get("from") or ""):
                    return self._json({"error": "bad file"}, HTTPStatus.BAD_REQUEST)
                error = project.rename(kind, body["from"], body.get("to", ""))
                if error:
                    return self._json({"error": error}, HTTPStatus.CONFLICT)
                return self._json({"ok": True})

            if self.path == "/api/file":
                path = str(body.get("path", ""))
                resolved = project.text_file(path)
                if resolved is None or len(body.get("text", "")) > 1_000_000:
                    return self._json({"error": "That file can't be written here"}, HTTPStatus.BAD_REQUEST)
                with project.lock:
                    mtime = resolved.stat().st_mtime if resolved.is_file() else 0.0
                    if not body.get("force") and mtime != body.get("mtime", 0.0):
                        return self._json({"conflict": True}, HTTPStatus.CONFLICT)
                    resolved.parent.mkdir(parents=True, exist_ok=True)
                    resolved.write_text(str(body.get("text", "")), encoding="utf-8")
                return self._json(project.read_text_file(path))

            if self.path == "/api/secrets":
                # A value comes in and only the names go out: nothing here ever sends one back
                try:
                    set_secret(str(body.get("name", "")), str(body.get("value", "")), project.root)
                except ValueError as e:
                    return self._json({"error": str(e)}, HTTPStatus.BAD_REQUEST)
                return self._json({"names": list_secrets(project.root)})

            if self.path == "/api/secrets/delete":
                if not delete_secret(str(body.get("name", "")), project.root):
                    return self._json({"error": "There's no such secret"}, HTTPStatus.NOT_FOUND)
                return self._json({"names": list_secrets(project.root)})

            if self.path == "/api/apply":
                return self._json({"results": apply_running(project.root, body.get("deployment"))})

            if self.path == "/api/test":
                return self._test(body)

            if self.path == "/api/delete":
                project.delete(kind, name)
                return self._json({"ok": True})

            self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

        def do_PUT(self):
            if not self._local():
                return
            if self.path == "/api/layout":
                body = self._body()
                if body is None:
                    return
                try:
                    kind, name = doc_key(body)
                except ValueError:
                    return self._json({"error": "bad file"}, HTTPStatus.BAD_REQUEST)
                project.save_layout(kind, name, body.get("layout", {}))
                return self._json({"ok": True})
            self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

    return Handler


def serve(root: Path, port: int, host: str = "127.0.0.1", allowed_hosts=(), focus: str | None = None) -> ThreadingHTTPServer:
    """
    Serve the editor on host:port. The default, 127.0.0.1, is reachable only from this machine;
    0.0.0.0 makes it reachable from the network, where anyone who can reach it can edit the project.
    With `focus`, the sidebar shows that deployment's files first, and folds the rest away.
    """
    server = ThreadingHTTPServer((host, port), make_handler(Project(root.resolve(), focus), HostCheck(host, allowed_hosts)))
    server.daemon_threads = True
    return server
