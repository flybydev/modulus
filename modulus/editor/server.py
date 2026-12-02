"""
Local HTTP server behind `modulus config`.

Serves the node editor and a small JSON API over the modulus.toml in the working directory:

    GET  /api/state     blocks, raw text, layout and issues for the file on disk
    POST /api/preview   the TOML text (and issues) that saving a set of blocks would produce
    POST /api/save      write blocks to disk; 409 if the file changed since the editor loaded it
    PUT  /api/layout    remember node positions in .modulus.layout.json

    GET  /api/run       state and new log lines of the `modulus run` process (?since=<line>)
    POST /api/run       {"action": "start" | "stop" | "restart" | "apply"}; start = apply, then run
    POST /api/chat      send {task, body} to the running deployment
    POST /api/memory    {method, path, body}: read or edit the running deployment's memories
"""
import contextlib
import io
import ipaddress
import json
import os
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

from tomlkit.exceptions import ParseError

from modulus.editor.document import read_blocks, write_blocks
from modulus.editor.runner import Runner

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


def check_text(text: str) -> List[str]:
    """Run the same parser and checks as `modulus verify` and return what they report."""
    # Imported here so the editor doesn't pull in the CLI package at import time
    from modulus.cli.commands.verify import verify_config
    from modulus.core.parser import TomlParser

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            verify_config(TomlParser().parse_text(text))
        except (ValueError, ParseError) as e:
            print(e)
    return [line.strip() for line in out.getvalue().splitlines() if line.strip()]


class ConfigFiles:
    def __init__(self, config_path: Path):
        self.config_path = config_path
        self.layout_path = config_path.with_name(".modulus.layout.json")
        self.lock = threading.Lock()

    def mtime(self) -> float:
        return self.config_path.stat().st_mtime if self.config_path.exists() else 0.0

    def text(self) -> str:
        return self.config_path.read_text(encoding="utf-8") if self.config_path.exists() else ""

    def layout(self) -> Dict[str, Any]:
        try:
            return json.loads(self.layout_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def state(self) -> Dict[str, Any]:
        with self.lock:
            text, mtime = self.text(), self.mtime()
        state = {
            "file": self.config_path.name,
            "directory": self.config_path.parent.name,
            "mtime": mtime,
            "text": text,
            "layout": self.layout(),
        }
        try:
            state["blocks"] = read_blocks(text)
            state["issues"] = check_text(text)
        except ParseError as e:
            state["error"] = str(e)
        return state


def make_handler(files: ConfigFiles, runner: Runner, host_check: HostCheck):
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
            length = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(length) or b"{}")

        def _local(self) -> bool:
            # Refuse requests addressed to any other hostname (DNS rebinding); see HostCheck
            if host_check.ok(self.headers.get("Host") or ""):
                return True
            self._send(HTTPStatus.FORBIDDEN, b"forbidden: open the editor by IP address or localhost, "
                       b"or allow this name with --allow-host", "text/plain")
            return False

        def do_GET(self):
            if not self._local():
                return
            path, _, query = self.path.partition("?")
            if path == "/api/run":
                since = int(query.partition("since=")[2] or 0) if "since=" in query else 0
                return self._json(runner.status(since))
            if path == "/api/state":
                return self._json(files.state())
            if path == "/api/mtime":
                return self._json({"mtime": files.mtime()})

            asset = STATIC_DIR / ("index.html" if path == "/" else path.lstrip("/"))
            if asset.resolve().parent != STATIC_DIR.resolve() or not asset.is_file():
                return self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")
            self._send(HTTPStatus.OK, asset.read_bytes(), CONTENT_TYPES.get(asset.suffix, "text/plain"))

        def do_POST(self):
            if not self._local():
                return
            body = self._body()

            if self.path == "/api/preview":
                text = write_blocks(files.text(), body["blocks"], body.get("renames", []))
                return self._json({"text": text, "issues": check_text(text)})

            if self.path == "/api/save":
                with files.lock:
                    if not body.get("force") and files.mtime() != body.get("mtime"):
                        return self._json({"conflict": True}, HTTPStatus.CONFLICT)
                    text = write_blocks(files.text(), body["blocks"], body.get("renames", []))
                    files.config_path.write_text(text, encoding="utf-8")
                return self._json(files.state())

            if self.path == "/api/run":
                if body.get("action") == "stop":
                    runner.stop()
                    return self._json(runner.status())
                if body.get("action") == "restart":
                    runner.stop()
                error = runner.apply() if body.get("action") == "apply" else runner.start()
                if error:
                    return self._json({"error": error}, HTTPStatus.CONFLICT)
                return self._json(runner.status())

            if self.path == "/api/chat":
                return self._json(runner.send(body["task"], body.get("body", {})))

            if self.path == "/api/memory":
                return self._json(runner.memory(body.get("method", "GET"), body.get("path", ""), body.get("body")))

            self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

        def do_PUT(self):
            if not self._local():
                return
            if self.path == "/api/layout":
                files.layout_path.write_text(json.dumps(self._body(), indent=2) + "\n", encoding="utf-8")
                return self._json({"ok": True})
            self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

    return Handler


def serve(config_path: Path, port: int, host: str = "127.0.0.1", allowed_hosts=()) -> ThreadingHTTPServer:
    """
    Serve the editor on host:port. The default, 127.0.0.1, is reachable only from this machine;
    0.0.0.0 makes it reachable from the network, where anyone who can reach it can edit the
    config and start or stop the deployment.
    """
    files = ConfigFiles(config_path.resolve())
    runner = Runner(files.config_path)
    server = ThreadingHTTPServer((host, port), make_handler(files, runner, HostCheck(host, allowed_hosts)))
    server.daemon_threads = True
    server.runner = runner
    return server
