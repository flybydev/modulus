# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Local HTTP server behind `modulus config`.

Serves the node editor and a small JSON API over the project in the working directory. A file
is named by its kind ("agent", "flow", or "project" for modulus.toml) and name:

    GET  /api/project              the library: every agent and flow, with a summary of each
    GET  /api/mtimes               modification times of the project's files, to notice outside edits
    GET  /api/doc?kind=&name=      blocks, raw text, layout and issues for one file on disk
    POST /api/preview              {kind, name, blocks, renames}: the text (and issues) saving would produce
    POST /api/save                 write blocks to disk; 409 if the file changed since the editor loaded it
    POST /api/create               {kind, name, copy?}: a new file (copy: duplicate another file of that kind)
    POST /api/rename               {kind, from, to}: rename a file, and the flows that use it
    POST /api/delete               {kind, name}
    PUT  /api/layout               {kind, name, layout}: remember node positions in .modulus.layout.json
    GET  /api/file?path=           a text file in the project, e.g. a prompt loaded with @file:
    POST /api/file                 {path, text, mtime}: write it; 409 if it changed since it was read
    GET  /api/running              flows `modulus run` is serving from this project
    POST /api/apply                {deployment?}: reload running flows from the saved files, and
                                   start the project's flows with triggers that aren't running yet
    POST /api/test                 {kind, name, message}: try an agent or flow from the saved files in the
                                   `modulus run` that's serving this project, streaming its progress

The editor only edits files (modulus.editor.project). `modulus run` serves flows; Apply asks a running one to reload
the saved files, and Test asks it to try an agent or flow (see modulus.core.serving.live and
modulus.core.serving.trial_run). The editor passes the request on with the run's token, so the page never sees it.
"""
import functools
import ipaddress
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from modulus.core.parser import NAME_PATTERN
from modulus.core.serving.live import TEST_ROUTE, TOKEN_HEADER, apply_running, running_deployments
from modulus.editor.document import write_blocks
from modulus.editor.project import KINDS, Project, check

STATIC_DIR = Path(__file__).parent / "static"
CONTENT_TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "[::1]"}
MAX_BODY = 10 * 1024 * 1024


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


class Refused(Exception):
    """A request that's answered with an error: its status, and what the page is told."""

    def __init__(self, status: HTTPStatus, error: str = "", **answer: Any):
        super().__init__(error)
        self.status = status
        self.answer = {"error": error} if error else answer


def _file_key(data: dict[str, Any]) -> tuple[str, str]:
    """The kind and name of the file a request is about."""
    kind = data.get("kind", "")
    name = data.get("name", "") if kind != "project" else ""
    if kind != "project" and (kind not in KINDS or not NAME_PATTERN.match(name or "")):
        raise Refused(HTTPStatus.BAD_REQUEST, "bad file")
    return kind, name


class Handler(BaseHTTPRequestHandler):
    """
    The editor page's requests about one project. A route takes the query or the JSON body and returns the JSON to answer
    with, None when it has answered itself, or raises Refused.
    """

    def __init__(self, project: Project, host_check: HostCheck, *args: Any):
        self.project = project
        self.host_check = host_check
        super().__init__(*args)     # answers the request

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        path, _, query = self.path.partition("?")
        self._answer(GET_ROUTES.get(path, Handler._asset), lambda: {k: v[0] for k, v in parse_qs(query).items()})

    def do_POST(self):
        self._answer(POST_ROUTES.get(self.path, Handler._not_found), self._body)

    def do_PUT(self):
        if self.path == "/api/layout":
            self._answer(Handler._save_layout, self._body)
        else:
            self._answer(Handler._not_found, dict)

    def _answer(self, route: "Route", read: Callable[[], dict[str, Any]]) -> None:
        # Refuse requests addressed to any other hostname (DNS rebinding); see HostCheck
        if not self.host_check.ok(self.headers.get("Host") or ""):
            self._send(HTTPStatus.FORBIDDEN, b"forbidden: open the editor by IP address or localhost, "
                       b"or allow this name with --allow-host", "text/plain")
            return
        try:
            answer, status = route(self, read()), HTTPStatus.OK
        except Refused as e:
            answer, status = e.answer, e.status
        if answer is not None:
            self._send(status, json.dumps(answer).encode("utf-8"), "application/json")

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if length < 0:
            raise Refused(HTTPStatus.BAD_REQUEST, "invalid Content-Length")
        if length > MAX_BODY:
            raise Refused(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request body too large")
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise Refused(HTTPStatus.BAD_REQUEST, "invalid JSON body") from None
        if not isinstance(data, dict):
            raise Refused(HTTPStatus.BAD_REQUEST, "JSON body must be an object")
        return data

    # ----------------------------
    # The page
    # ----------------------------

    def _asset(self, query: dict[str, Any]) -> None:
        path = self.path.partition("?")[0]
        asset = STATIC_DIR / ("index.html" if path == "/" else path.lstrip("/"))
        if asset.resolve().parent != STATIC_DIR.resolve() or not asset.is_file():
            return self._not_found(query)
        self._send(HTTPStatus.OK, asset.read_bytes(), CONTENT_TYPES.get(asset.suffix, "text/plain"))

    def _not_found(self, data: dict[str, Any]) -> None:
        self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

    # ----------------------------
    # The project's agents and flows
    # ----------------------------

    def _library(self, query: dict[str, Any]) -> dict[str, Any]:
        return self.project.library()

    def _mtimes(self, query: dict[str, Any]) -> dict[str, float]:
        return self.project.mtimes()

    def _doc(self, query: dict[str, Any]) -> dict[str, Any]:
        return self.project.doc(*_file_key(query))

    def _saved_text(self, kind: str, name: str, body: dict[str, Any]) -> str:
        """The file's text with the page's blocks in it."""
        return write_blocks(self.project.text(kind, name), body["blocks"], body.get("renames", []), kind)

    def _preview(self, body: dict[str, Any]) -> dict[str, Any]:
        kind, name = _file_key(body)
        text = self._saved_text(kind, name, body)
        return {"text": text, "issues": check(self.project.root, kind, name, text)}

    def _save(self, body: dict[str, Any]) -> dict[str, Any]:
        kind, name = _file_key(body)
        with self.project.lock:
            if not body.get("force") and self.project.mtime(kind, name) != body.get("mtime"):
                raise Refused(HTTPStatus.CONFLICT, conflict=True)
            text = self._saved_text(kind, name, body)
            path = self.project.path(kind, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return self.project.doc(kind, name)

    def _create(self, body: dict[str, Any]) -> dict[str, Any]:
        kind, name = _file_key(body)
        if error := self.project.create(kind, name, body.get("copy")):
            raise Refused(HTTPStatus.CONFLICT, error)
        return self.project.doc(kind, name)

    def _rename(self, body: dict[str, Any]) -> dict[str, Any]:
        kind, old = body.get("kind"), body.get("from") or ""
        if kind not in KINDS or not NAME_PATTERN.match(old):
            raise Refused(HTTPStatus.BAD_REQUEST, "bad file")
        if error := self.project.rename(kind, old, body.get("to", "")):
            raise Refused(HTTPStatus.CONFLICT, error)
        return {"ok": True}

    def _delete(self, body: dict[str, Any]) -> dict[str, Any]:
        self.project.delete(*_file_key(body))
        return {"ok": True}

    def _save_layout(self, body: dict[str, Any]) -> dict[str, Any]:
        self.project.save_layout(*_file_key(body), body.get("layout", {}))
        return {"ok": True}

    # ----------------------------
    # Its other files (prompts)
    # ----------------------------

    def _read_file(self, query: dict[str, Any]) -> dict[str, Any]:
        data = self.project.read_text_file(query.get("path", ""))
        if data is None:
            raise Refused(HTTPStatus.BAD_REQUEST, "That file can't be opened here")
        return data

    def _write_file(self, body: dict[str, Any]) -> dict[str, Any] | None:
        path = str(body.get("path", ""))
        resolved = self.project.text_file(path)
        if resolved is None or len(body.get("text", "")) > 1_000_000:
            raise Refused(HTTPStatus.BAD_REQUEST, "That file can't be written here")
        with self.project.lock:
            mtime = resolved.stat().st_mtime if resolved.is_file() else 0.0
            if not body.get("force") and mtime != body.get("mtime", 0.0):
                raise Refused(HTTPStatus.CONFLICT, conflict=True)
            resolved.parent.mkdir(parents=True, exist_ok=True)
            resolved.write_text(str(body.get("text", "")), encoding="utf-8")
        return self.project.read_text_file(path)

    # ----------------------------
    # What `modulus run` serves of it
    # ----------------------------

    def _running(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        return [{"deployment": r["deployment"], "port": r["port"]} for r in running_deployments(self.project.root)]

    def _apply(self, body: dict[str, Any]) -> dict[str, Any]:
        return {"results": apply_running(self.project.root, body.get("deployment"))}

    def _test(self, body: dict[str, Any]) -> None:
        """Pass a test on to the running flow and its progress lines back, as they come."""
        running = running_deployments(self.project.root)
        if not running:
            raise Refused(HTTPStatus.CONFLICT, "Nothing is running: start a deployment of this project with "
                                               "modulus run, then test")
        info = running[0]
        request = urllib.request.Request(
            f"http://127.0.0.1:{info['port']}{TEST_ROUTE}", method="POST",
            data=json.dumps({k: body.get(k) for k in ("kind", "name", "message", "session_id")}).encode(),
            headers={"Content-Type": "application/json", TOKEN_HEADER: info["token"]})
        try:
            upstream = urllib.request.urlopen(request, timeout=900)
        except urllib.error.HTTPError as e:
            raise Refused(HTTPStatus.BAD_GATEWAY, f"The running deployment refused the test (HTTP {e.code}): restart "
                                                  f"modulus run if it's older than this editor") from e
        except OSError as e:
            raise Refused(HTTPStatus.BAD_GATEWAY, f"Couldn't reach modulus run on port {info['port']}: "
                                                  f"{getattr(e, 'reason', e)}") from e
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


Route = Callable[[Handler, dict[str, Any]], Any]
GET_ROUTES: dict[str, Route] = {
    "/api/project": Handler._library,
    "/api/mtimes": Handler._mtimes,
    "/api/doc": Handler._doc,
    "/api/file": Handler._read_file,
    "/api/running": Handler._running,
}
POST_ROUTES: dict[str, Route] = {
    "/api/preview": Handler._preview,
    "/api/save": Handler._save,
    "/api/create": Handler._create,
    "/api/rename": Handler._rename,
    "/api/delete": Handler._delete,
    "/api/file": Handler._write_file,
    "/api/apply": Handler._apply,
    "/api/test": Handler._test,
}


def serve(root: Path, port: int, host: str = "127.0.0.1", allowed_hosts=(), focus: str | None = None) -> ThreadingHTTPServer:
    """
    Serve the editor on host:port. The default, 127.0.0.1, is reachable only from this machine;
    0.0.0.0 makes it reachable from the network, where anyone who can reach it can edit the project.
    With `focus`, the sidebar shows that flow's files first, and folds the rest away.
    """
    handler = functools.partial(Handler, Project(root.resolve(), focus), HostCheck(host, allowed_hosts))
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server
