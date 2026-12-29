# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tools from MCP servers (`[tool.x] type = "mcp"`): GitHub, Sentry, Linear, databases, browsers and anything
else with a Model Context Protocol server. Every tool the server lists becomes a tool of the agent,
named `<block>_<tool>`; `tools = [...]` keeps only some.

A small client of the protocol's JSON-RPC messages, without the SDK (which is asyncio, where Modulus
runs agents in threads): `command` (with `args`, `env`) starts a server that talks over its standard
input and output, `url` (with `headers`) talks to one over streamable HTTP. A server is started once
and shared by every agent and every reload that uses the same settings, and stopped when Modulus exits.
"""
import atexit
import contextlib
import http.client
import itertools
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from typing import Any

from modulus.core.resources.tool import Tool, ToolSpec

PROTOCOL_VERSION = "2025-06-18"
CLIENT = {"name": "modulus", "version": "1"}
# Seconds a server may take to start, or a tool call to answer, unless the block says otherwise
START_TIMEOUT = 30
CALL_TIMEOUT = 120
# Pages of tools read from one server: one that always names a next page would never end
MAX_PAGES = 100


class MCPError(Exception):
    pass


class _Stdio:
    """A server started as a process: one JSON-RPC message per line on its standard input and output."""

    def __init__(self, command: str, args: list[str], env: dict[str, str], inherited: dict[str, str] | None = None,
                 cwd: str | None = None):
        """It gets `env` over the `inherited` variables: all of Modulus's own, unless they're given."""
        self.deaf = False       # it closed its input, so nothing can be sent to it any more
        try:
            self.process = subprocess.Popen([command, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                            bufsize=1, cwd=cwd,
                                            env={**(os.environ if inherited is None else inherited), **env})
        except OSError as e:
            raise MCPError(f"can't start {command}: {e}") from None
        self.waiting: dict[int, dict[str, Any]] = {}
        self.lock = threading.Lock()
        self.arrived = threading.Condition(self.lock)
        self.errors: list[str] = []
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._read_errors, daemon=True).start()

    @property
    def dead(self) -> bool:
        """Whether no further call can work: a connection then starts the server again (see core/connections.py)."""
        return self.deaf or self.process.poll() is not None

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue        # servers that print other things on stdout
            if (isinstance(message, dict) and isinstance(message.get("id"), (int, float))
                    and ("result" in message or "error" in message)):
                with self.arrived:
                    self.waiting[message["id"]] = message
                    self.arrived.notify_all()
        with self.arrived:
            self.arrived.notify_all()

    def _read_errors(self) -> None:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            self.errors = (self.errors + [line.rstrip()])[-20:]

    def send(self, message: dict[str, Any], timeout: float) -> dict[str, Any] | None:
        with self.lock:
            if self.process.poll() is not None:
                raise MCPError(f"the server exited (code {self.process.returncode}): {' '.join(self.errors[-3:])}")
            assert self.process.stdin is not None
            try:
                self.process.stdin.write(json.dumps(message) + "\n")
                self.process.stdin.flush()
            except OSError:
                self.deaf = True
                raise MCPError(f"the server closed its input: {' '.join(self.errors[-3:])}") from None
        if "id" not in message:
            return None
        with self.arrived:
            if not self.arrived.wait_for(lambda: message["id"] in self.waiting or self.process.poll() is not None,
                                         timeout):
                raise MCPError(f"no answer to {message['method']} within {timeout:g}s")
            if message["id"] not in self.waiting:
                raise MCPError(f"the server exited (code {self.process.returncode}): {' '.join(self.errors[-3:])}")
            return self.waiting.pop(message["id"])

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(3)
            except subprocess.TimeoutExpired:
                self.process.kill()
        # What a server that closed its input never read is still to be written, and fails again here
        with contextlib.suppress(OSError):
            if self.process.stdin is not None:
                self.process.stdin.close()


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """
    Follows no redirect: urllib would send the headers, keys included, on to wherever it leads. Nothing is lost, since
    it only ever follows a POST's redirect with a GET, without the message.
    """

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirects)


def _redirect_error(url: str, location: str | None) -> MCPError:
    """Says where the redirect leads, without a query or user name: they can hold credentials."""
    target = urllib.parse.urlsplit(urllib.parse.urljoin(url, location or ""))
    where = f"{target.scheme}://{target.netloc.rpartition('@')[2]}{target.path}"
    return MCPError(f"{url} redirects to {where}, and redirects aren't followed, so that keys only go to the address "
                    f"that was configured: set url to the new address if it's right")


class _Http:
    """A server over streamable HTTP: each message is a POST, answered with JSON or a stream of events."""

    def __init__(self, url: str, headers: dict[str, str]):
        for name, value in headers.items():
            if "\n" in value or "\r" in value:
                raise MCPError(f"the value of the header {name} has a line break in it")
        self.url = url
        self.headers = headers
        self.session: str | None = None
        self.opener = _opener
        self.dead = False       # the server forgot the session, so a new one is needed

    def send(self, message: dict[str, Any], timeout: float) -> dict[str, Any] | None:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": PROTOCOL_VERSION, **self.headers}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        request = urllib.request.Request(self.url, data=json.dumps(message).encode(), headers=headers, method="POST")
        # A tool call may stream its progress for longer; nothing else may keep the chat waiting that way
        deadline = None if message["method"] == "tools/call" else time.monotonic() + timeout
        try:
            with self.opener.open(request, timeout=timeout) as response:
                self.session = response.headers.get("Mcp-Session-Id") or self.session
                kind = response.headers.get_content_type()
                if "id" not in message:
                    return None
                if kind == "text/event-stream":
                    for line in response:
                        if deadline is not None and time.monotonic() > deadline:
                            raise MCPError(f"no answer to {message['method']} within {timeout:g}s")
                        line = line.decode("utf-8", errors="replace").strip()
                        if line.startswith("data:"):
                            try:
                                reply = json.loads(line[5:].strip())
                            except ValueError:
                                continue
                            if isinstance(reply, dict) and reply.get("id") == message["id"]:
                                return reply
                    raise MCPError(f"the stream ended without an answer to {message['method']}")
                body = response.read()
                if not body:
                    return None
                try:
                    reply = json.loads(body)
                except ValueError:
                    raise MCPError(f"{self.url} answered with {kind} that isn't valid JSON: is it the address of an "
                                   f"MCP server?") from None
                if not isinstance(reply, dict):
                    raise MCPError(f"{self.url} answered with JSON that isn't an object")
                return reply
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                raise _redirect_error(self.url, e.headers.get("Location")) from None
            self.dead = e.code == 404 and self.session is not None
            # The status says what's wrong; the body might echo credentials, so it isn't shown
            raise MCPError(f"{self.url} answered {e.code} {e.reason}") from None
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            raise MCPError(f"can't reach {self.url}: {getattr(e, 'reason', e)}") from None

    def close(self) -> None:
        pass


class MCPServer:
    """One server, started on first use: the tools it lists, and calling them."""

    def __init__(self, label: str, command: str | None = None, args: list[str] | None = None,
                 env: dict[str, str] | None = None, url: str | None = None,
                 headers: dict[str, str] | None = None, timeout: float = CALL_TIMEOUT):
        self.label = label
        self.command, self.args, self.env = command, list(args or []), dict(env or {})
        self.url, self.headers = url, dict(headers or {})
        self.timeout = timeout
        self.transport: _Http | _Stdio | None = None
        self.lock = threading.Lock()
        self.ids = itertools.count(1)
        self.info: dict[str, Any] = {}
        self._configured = _values_pattern({**self.env, **self.headers})

    @contextlib.contextmanager
    def _errors(self) -> Iterator[None]:
        """
        Whatever goes wrong with the server is an MCPError, without the configured headers and env values: the server
        can repeat them in what it says.
        """
        try:
            yield
        except MCPError as e:
            text = str(e)
        except Exception as e:
            text = f"it failed with {type(e).__name__}: {e}"
        else:
            return
        # From None: a traceback would show the first error too, with the values still in it
        raise MCPError(self._error_text(text)) from None

    def _error_text(self, text: str) -> str:
        return self.clean(text)

    def clean(self, text: str, shortest: int = 1) -> str:
        """A text of the server's without the configured headers and env values of at least `shortest` characters."""
        pattern, names = self._configured
        return pattern.sub(lambda found: redacted(names[found[0]]) if len(found[0]) >= shortest else found[0],
                           text) if names else text

    def _connect(self) -> "_Http | _Stdio":
        if self.url:
            return _Http(self.url, self.headers)
        assert self.command is not None
        return _Stdio(self.command, self.args, self.env)

    def _request(self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None) -> Any:
        assert self.transport is not None
        message = {"jsonrpc": "2.0", "id": next(self.ids), "method": method, "params": params or {}}
        reply = self.transport.send(message, timeout or self.timeout)
        if reply is None:
            raise MCPError(f"no answer to {method}")
        if "error" in reply:
            error = reply["error"] or {}
            raise MCPError(f"{method} failed: {error.get('message', error) if isinstance(error, dict) else error}")
        result = reply.get("result") or {}
        if not isinstance(result, dict):
            raise MCPError(f"the result of {method} isn't an object")
        return result

    def start(self) -> None:
        with self._errors(), self.lock:
            if self.transport is not None:
                return
            self.transport = self._connect()
            try:
                self.info = self._request("initialize", {"protocolVersion": PROTOCOL_VERSION, "capabilities": {},
                                                         "clientInfo": CLIENT}, START_TIMEOUT)
                self.transport.send({"jsonrpc": "2.0", "method": "notifications/initialized"}, START_TIMEOUT)
            except Exception:
                self.transport.close()
                self.transport = None
                raise

    def list_tools(self) -> list[dict[str, Any]]:
        self.start()
        tools: list[dict[str, Any]] = []
        cursor = None
        with self._errors():
            for _ in range(MAX_PAGES):
                page = self._request("tools/list", {"cursor": cursor} if cursor else {}, START_TIMEOUT)
                listed = page.get("tools") or []
                if not isinstance(listed, list):
                    raise MCPError("its list of tools isn't a list")
                for tool in listed:
                    if problem := tool_problem(tool):
                        raise MCPError(f"its list of tools has {problem}")
                tools += listed
                cursor = page.get("nextCursor")
                if not cursor:
                    return tools
            raise MCPError(f"its list of tools has no end after {MAX_PAGES} pages")

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        self.start()
        with self._errors():
            result = self._request("tools/call", {"name": name, "arguments": arguments})
            text = content_text(result.get("content") or [])
            if result.get("structuredContent") is not None and not text:
                text = json.dumps(result["structuredContent"], ensure_ascii=False)
            if result.get("isError"):
                raise MCPError(text or f"{name} failed")
            return text

    def close(self) -> None:
        with self.lock:
            if self.transport is not None:
                self.transport.close()
                self.transport = None


def redacted(name: str) -> str:
    """What stands in a server's text for the value of a header or variable."""
    return f"<redacted:{name}>"


def _values_pattern(values: dict[str, str]) -> tuple[re.Pattern[str], dict[str, str]]:
    """
    A pattern for the configured values in a text, and which header or variable each is. A short value (a port, a
    level) only counts as a whole word. A server may also repeat a header's token without its `Bearer`, one line of a
    longer value, or a value as JSON or Python quotes it.
    """
    names: dict[str, str] = {}
    for name, value in values.items():
        value = str(value).strip()
        parts = [value, *(part for part in (value.partition(" ")[2].strip(), *map(str.strip, value.splitlines()))
                          if len(part) >= 8)]
        for part in parts:
            for form in (part, json.dumps(part)[1:-1], repr(part)[1:-1]):
                if form:
                    names.setdefault(form, name)
    longest_first = sorted(names, key=len, reverse=True)
    return re.compile("|".join(re.escape(form) if len(form) >= 8 else rf"(?<!\w){re.escape(form)}(?!\w)"
                               for form in longest_first)), names


def tool_problem(tool: Any) -> str | None:
    """What makes a listed tool one that can't be offered to a model (None when nothing does)."""
    if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"]:
        return "a tool without a name"
    schema = tool.get("inputSchema") or {}
    if not isinstance(schema, dict) or not isinstance(schema.get("properties", {}), dict):
        return f"a tool whose inputSchema isn't a JSON Schema object: {tool['name']}"
    if not all(isinstance(tool.get(key) or "", str) for key in ("description", "title")):
        return f"a tool whose description isn't text: {tool['name']}"
    if not isinstance(tool.get("annotations") or {}, dict):
        return f"a tool whose annotations aren't an object: {tool['name']}"
    return None


def content_text(content: list[dict[str, Any]]) -> str:
    """A tool result's content as text: text as it is, other kinds named."""
    parts = []
    for item in content:
        kind = item.get("type")
        if kind == "text":
            parts.append(item.get("text", ""))
        elif kind == "resource":
            resource = item.get("resource") or {}
            parts.append(resource.get("text") or f"[resource {resource.get('uri', '')}]")
        elif kind == "resource_link":
            parts.append(f"[resource {item.get('name') or ''} {item.get('uri', '')}]".replace("  ", " "))
        else:
            parts.append(f"[{kind} content]")
    return "\n".join(parts)


class MCPTool(Tool):
    """One tool of an MCP server, as the agent sees it."""

    def __init__(self, name: str, server: MCPServer, remote: dict[str, Any], read_only: bool = False):
        super().__init__(name)
        self.server = server
        self.remote_name = remote["name"]
        self.description = remote.get("description") or remote.get("title") or remote["name"]
        schema = remote.get("inputSchema") or {}
        self.parameters = {"type": "object", "properties": {}, **schema}
        hints = remote.get("annotations") or {}
        # The server says it only reads, or the block says so
        self.read_only = read_only or bool(hints.get("readOnlyHint"))

    def spec(self) -> ToolSpec:
        return ToolSpec(self.name, self.description, self.parameters)

    def run(self, arguments: dict[str, Any]) -> Any:
        return self.server.call(self.remote_name, arguments)

    def call(self, arguments: dict[str, Any]) -> str:
        # The server checks its own arguments against its schema, which can use more than ours validates
        return self.server.call(self.remote_name, arguments or {})


# Servers by their settings, shared by agents and reloads
_servers: dict[str, MCPServer] = {}
_servers_lock = threading.Lock()


def server_for(label: str, settings: dict[str, Any]) -> MCPServer:
    key = json.dumps({k: settings.get(k) for k in ("command", "args", "env", "url", "headers")}, sort_keys=True,
                     default=str)
    with _servers_lock:
        if key not in _servers:
            if not _servers:
                atexit.register(close_all)
            _servers[key] = MCPServer(label, settings.get("command"), settings.get("args"), settings.get("env"),
                                      settings.get("url"), settings.get("headers"),
                                      float(settings.get("timeout") or CALL_TIMEOUT))
        return _servers[key]


def close_all() -> None:
    with _servers_lock:
        for server in _servers.values():
            server.close()
        _servers.clear()


def tool_name(prefix: str, name: str) -> str:
    """`<block>_<tool>`, within the characters and length providers accept for tool names."""
    return re.sub(r"[^a-zA-Z0-9_-]", "_", f"{prefix}_{name}")[:64]


def mcp_tools(block: str, settings: dict[str, Any]) -> dict[str, Tool]:
    """
    The tools of the server a `[tool.<block>] type = "mcp"` block describes. A server that can't be reached
    adds no tools and prints a warning, rather than stopping the deployment.
    """
    server = server_for(block, settings)
    try:
        listed = server.list_tools()
    except MCPError as e:
        print(f"[modulus] warning: MCP server {block} isn't available, so its tools aren't either: {e}", file=sys.stderr)
        return {}
    wanted = settings.get("tools")
    read_only = settings.get("read_only", False)
    tools: dict[str, Tool] = {}
    for remote in listed:
        if wanted and remote.get("name") not in wanted:
            continue
        name = tool_name(block, remote["name"])
        only_reads = read_only is True or (isinstance(read_only, list) and remote["name"] in read_only)
        tools[name] = MCPTool(name, server, remote, only_reads)
    return tools


def check_settings(settings: dict[str, Any]) -> str | None:
    """What's wrong with an mcp block's settings, for modulus verify (None when nothing is)."""
    command, url = settings.get("command"), settings.get("url")
    if bool(command) == bool(url):
        return "needs either command (a server it starts) or url (a server over HTTP), not both"
    if command is not None and not isinstance(command, str):
        return "command should be the program to start, like \"npx\""
    if not isinstance(settings.get("args", []), list):
        return "args should be a list, like [\"-y\", \"@modelcontextprotocol/server-github\"]"
    for key in ("env", "headers"):
        if not isinstance(settings.get(key, {}), dict):
            return f"{key} should be a table, like {{ NAME = \"@env:NAME\" }}"
    if url is not None and not (isinstance(url, str) and url.startswith(("http://", "https://"))):
        return "url should start with http:// or https://"
    tools = settings.get("tools")
    if tools is not None and not (isinstance(tools, list) and all(isinstance(t, str) for t in tools)):
        return "tools should be a list of the server's tool names"
    return None
