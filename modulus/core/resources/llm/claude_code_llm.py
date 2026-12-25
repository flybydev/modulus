# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Claude Code as a model: an agent's model calls go to `claude -p`, and its tools stay Modulus's.

Claude Code runs its own loop, so a model call can't simply be sent to it. Instead each request starts one
`claude -p` with Claude Code's built-in tools turned off (`--tools ""`), the agent's system prompt in place of
Claude Code's, the agent's model, and the agent's tools offered by a small MCP server here (streamable HTTP on
127.0.0.1, one path per request). When Claude Code calls a tool, the MCP request is held and chat() returns it as
an ordinary tool call; the agent loop runs the tool (with its approvals, sandbox and events), and its next chat()
call answers the held request with the result. When Claude Code answers without a tool, that is the reply, and
the process ends. To the agent it is one more model.

Usage comes from Claude Code's stream (one entry per API call; a call's content arrives in several events with the
same usage, so it is counted once by message id). A refused sign-in (an expired login, an invalid key) is raised as
ClaudeCodeSignInError, which the agent loop treats like any provider's refused credentials: it asks the person to
run `claude /login` and retry, or waits while unattended. Earlier turns of the conversation go in as a transcript at
the start of the request: Claude Code can't be given an assistant's earlier tool calls.
"""
import json
import os
import queue
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from modulus.core.resources.llm.llm import LLM
from modulus.core.resources.llm.messages import LLMResponse, Message, ToolCall, join_system
from modulus.core.resources.provider.claude_code_provider import ClaudeCodeProvider
from modulus.core.resources.tool import ToolSpec

MCP_NAME = "modulus"
# How long a tool may run before Claude Code gives up on it (milliseconds): the agent loop has its own limits
TOOL_TIMEOUT_MS = 24 * 3600 * 1000
# After a tool call arrives, how long to wait for others Claude Code calls alongside it (seconds)
GATHER = 0.3
# A request whose agent stopped calling back (stopped, out of budget) is ended after this long (seconds)
IDLE_LIMIT = 1800
SIGN_IN = re.compile(r"/login|invalid api key|oauth token|authentication_error|not logged in|"
                     r"credentials? (?:have |has )?expired|please log ?in", re.IGNORECASE)


class ClaudeCodeSignInError(RuntimeError):
    """Claude Code's sign-in was refused or expired: `claude /login` fixes it."""
    status_code = 401


class _Request:
    """One `claude -p` run: its process, the tools it may call, and the calls waiting for their results."""

    def __init__(self, token: str, tools: list[ToolSpec]):
        self.token = token
        self.tools = {t.name: t for t in tools}
        self.process: subprocess.Popen | None = None
        self.calls: queue.Queue = queue.Queue()            # (call id, name, arguments) Claude Code made
        self.waiting: dict[str, tuple[threading.Event, list]] = {}   # call id -> (answered, [text, is_error])
        self.events: queue.Queue = queue.Queue()           # Claude Code's stream-json events, then None at its end
        self.usage: dict[str, dict[str, Any]] = {}         # API message id -> its usage, since the last reply
        self.text: list[str] = []
        self.thinking: list[str] = []
        self.model: str | None = None
        self.stderr: list[str] = []
        self.touched = time.monotonic()
        self.workdir = tempfile.mkdtemp(prefix="modulus-claude-code-")

    def end(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
        for answered, box in list(self.waiting.values()):
            box[:] = ["The request ended before the tool ran.", True]
            answered.set()
        shutil.rmtree(self.workdir, ignore_errors=True)


class _Server:
    """The MCP server Claude Code calls the agent's tools through: JSON-RPC over HTTP, one path per request."""

    def __init__(self):
        self.requests: dict[str, _Request] = {}
        self.lock = threading.Lock()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                self.send_response(405)    # no server-initiated stream
                self.end_headers()

            def do_DELETE(self) -> None:
                self.send_response(200)
                self.end_headers()

            def do_POST(self) -> None:
                token = self.path.strip("/").split("/")[-1]
                request = server.requests.get(token)
                try:
                    message = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                except ValueError:
                    message = {}
                if request is None or not isinstance(message, dict):
                    self.send_response(404)
                    self.end_headers()
                    return
                if "id" not in message:    # a notification
                    self.send_response(202)
                    self.end_headers()
                    return
                result = server.answer(request, message)
                body = json.dumps({"jsonrpc": "2.0", "id": message["id"], **result}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.port = self.http.server_address[1]

    def answer(self, request: _Request, message: dict[str, Any]) -> dict[str, Any]:
        method, params = message.get("method"), message.get("params") or {}
        request.touched = time.monotonic()
        if method == "initialize":
            return {"result": {"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                               "capabilities": {"tools": {}}, "serverInfo": {"name": MCP_NAME, "version": "1"}}}
        if method == "tools/list":
            return {"result": {"tools": [{"name": t.name, "description": t.description, "inputSchema": t.parameters}
                                         for t in request.tools.values()]}}
        if method == "tools/call":
            name = str(params.get("name") or "")
            call_id = f"cc_{secrets.token_hex(6)}"
            answered, box = threading.Event(), []
            request.waiting[call_id] = (answered, box)
            request.calls.put((call_id, name, params.get("arguments") or {}))
            answered.wait()
            request.waiting.pop(call_id, None)
            text, is_error = (box + ["", False])[:2] if box else ("", False)
            return {"result": {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}}
        if method == "ping":
            return {"result": {}}
        return {"error": {"code": -32601, "message": f"unknown method {method}"}}

    def url(self, token: str) -> str:
        return f"http://127.0.0.1:{self.port}/mcp/{token}"


_server: _Server | None = None
_server_lock = threading.Lock()


def _the_server() -> _Server:
    global _server
    with _server_lock:
        if _server is None:
            _server = _Server()
        return _server


class ClaudeCodeLLM(LLM):
    def __init__(self, provider: ClaudeCodeProvider, model: str, params: dict | None = None):
        self.provider = provider
        self.model = model
        self.params = params or {}

    def get_model(self) -> str:
        return self.model

    def accepts_images(self) -> bool:
        return False

    def chat(self, messages: list[Message], system: str | None = None, tools: list[ToolSpec] | None = None,
             on_delta: Callable[[str, str], None] | None = None, timeout: float | None = None,
             cancel: threading.Event | None = None) -> LLMResponse:
        server = _the_server()
        self._end_idle(server)
        last = messages[-1] if messages else None
        pending = [r.tool_call_id for r in (last.tool_results or [])] if last is not None and last.role == "tool" else []
        request = next((r for r in server.requests.values() if any(i in r.waiting for i in pending)), None)
        if request is not None and last is not None:
            for result in last.tool_results or []:
                answered, box = request.waiting.get(result.tool_call_id, (None, None))
                if answered is not None and box is not None:
                    box[:] = [result.content, result.is_error]
                    answered.set()
        else:
            request = self._start(server, messages, system, tools or [])
        return self._next(server, request, on_delta, timeout, cancel)

    def _start(self, server: _Server, messages: list[Message], system: str | None, tools: list[ToolSpec]) -> _Request:
        request = _Request(secrets.token_hex(12), tools)
        server.requests[request.token] = request
        config = {"mcpServers": {MCP_NAME: {"type": "http", "url": server.url(request.token)}}}
        config_path = os.path.join(request.workdir, "mcp.json")
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(config, f)
        args = [self.provider.program(), "-p", "--output-format", "stream-json", "--verbose",
                "--model", self.model, "--tools", "", "--mcp-config", config_path, "--strict-mcp-config",
                "--allowedTools", f"mcp__{MCP_NAME}", "--no-session-persistence",
                "--setting-sources", str(self.params.get("setting_sources", "")),
                *[str(a) for a in self.params.get("extra_args") or []]]
        if system:
            args += ["--system-prompt", join_system(system) or ""]
        if self.params.get("effort"):
            args += ["--effort", str(self.params["effort"])]
        env = {**os.environ, "MCP_TOOL_TIMEOUT": str(TOOL_TIMEOUT_MS)}
        request.process = subprocess.Popen(args, cwd=request.workdir, env=env, stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        assert request.process.stdin is not None
        request.process.stdin.write(_prompt(messages))
        request.process.stdin.close()
        threading.Thread(target=_read_events, args=(request,), daemon=True).start()
        return request

    def _next(self, server: _Server, request: _Request, on_delta, timeout: float | None,
              cancel: threading.Event | None) -> LLMResponse:
        """Wait for Claude Code's next tool calls (returned to the loop) or its answer (which ends the request)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        calls: list[ToolCall] = []
        while True:
            if cancel is not None and cancel.is_set():
                self._finish(server, request)
                raise RuntimeError("stopped")
            if deadline is not None and time.monotonic() > deadline:
                self._finish(server, request)
                raise TimeoutError(f"Claude Code didn't answer within {timeout:g}s")
            try:
                call_id, name, arguments = request.calls.get(timeout=0.05)
                calls.append(ToolCall(call_id, name, arguments if isinstance(arguments, dict) else None))
                gather_until = time.monotonic() + GATHER
                while time.monotonic() < gather_until:
                    try:
                        call_id, name, arguments = request.calls.get(timeout=0.05)
                        calls.append(ToolCall(call_id, name, arguments if isinstance(arguments, dict) else None))
                    except queue.Empty:
                        pass
                self._drain(request, on_delta)
                return self._response(request, calls, "tool_use")
            except queue.Empty:
                pass
            done = self._drain(request, on_delta)
            if done is not None:
                self._finish(server, request)
                return done

    def _drain(self, request: _Request, on_delta) -> LLMResponse | None:
        """Read the events so far; the reply once Claude Code has finished, else None."""
        while True:
            try:
                event = request.events.get_nowait()
            except queue.Empty:
                return None
            if event is None:
                code = request.process.wait() if request.process is not None else 0
                problem = "".join(request.stderr).strip()
                if SIGN_IN.search(problem):
                    raise ClaudeCodeSignInError(f"Claude Code's sign-in was refused: {problem[:300]}")
                raise RuntimeError(f"Claude Code stopped without an answer (exit code {code}): "
                                   f"{problem[:300] or 'no output'}")
            kind = event.get("type")
            if kind == "assistant":
                message = event.get("message") or {}
                request.model = message.get("model") or request.model
                if message.get("id") and isinstance(message.get("usage"), dict):
                    request.usage[message["id"]] = message["usage"]
                for block in message.get("content") or []:
                    if block.get("type") == "text" and block.get("text"):
                        request.text.append(block["text"])
                        if on_delta is not None:
                            on_delta("text", block["text"])
                    elif block.get("type") == "thinking" and block.get("thinking"):
                        request.thinking.append(block["thinking"])
                if event.get("error") and SIGN_IN.search(json.dumps(message)):
                    raise ClaudeCodeSignInError(f"Claude Code's sign-in was refused: {_text_of(message)[:300]}")
            elif kind == "result":
                answer = str(event.get("result") or "")
                if event.get("is_error") or str(event.get("subtype") or "success") != "success":
                    if SIGN_IN.search(answer):
                        raise ClaudeCodeSignInError(f"Claude Code's sign-in was refused: {answer[:300]}")
                    raise RuntimeError(f"Claude Code failed ({event.get('subtype')}): {answer[:300] or 'no answer'}")
                request.text = [answer] if answer else request.text[-1:]
                return self._response(request, [], "end_turn")

    def _response(self, request: _Request, calls: list[ToolCall], stop: str) -> LLMResponse:
        usage = list(request.usage.values())
        read = sum(int(u.get("cache_read_input_tokens") or 0) for u in usage)
        written = sum(int(u.get("cache_creation_input_tokens") or 0) for u in usage)
        fresh = sum(int(u.get("input_tokens") or 0) for u in usage)
        response = LLMResponse(text="\n\n".join(request.text) if stop == "tool_use" else (request.text or [""])[-1],
                               tool_calls=calls, stop_reason=stop, thinking="\n\n".join(request.thinking),
                               input_tokens=(fresh + read + written) if usage else None,
                               output_tokens=sum(int(u.get("output_tokens") or 0) for u in usage) if usage else None,
                               cached_input_tokens=read if usage else None, cache_write_tokens=written if usage else None,
                               model=request.model)
        request.usage, request.text, request.thinking = {}, [], []
        return response

    @staticmethod
    def _finish(server: _Server, request: _Request) -> None:
        server.requests.pop(request.token, None)
        request.end()

    @staticmethod
    def _end_idle(server: _Server) -> None:
        for request in list(server.requests.values()):
            if request.waiting and time.monotonic() - request.touched > IDLE_LIMIT:
                server.requests.pop(request.token, None)
                request.end()


def _read_events(request: _Request) -> None:
    process = request.process
    assert process is not None and process.stdout is not None and process.stderr is not None
    stderr = process.stderr
    threading.Thread(target=lambda: request.stderr.extend(stderr), daemon=True).start()
    for line in process.stdout:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            request.events.put(event)
    request.events.put(None)


def _text_of(message: dict[str, Any]) -> str:
    return " ".join(str(b.get("text") or "") for b in message.get("content") or [] if isinstance(b, dict))


def _prompt(messages: list[Message]) -> str:
    """The request for Claude Code: the conversation so far as a transcript, then the newest message."""
    turns = [m for m in messages if m.role in ("user", "assistant", "tool")]
    newest = next((i for i in range(len(turns) - 1, -1, -1) if turns[i].role == "user"), None)
    if newest is None:
        return ""
    lines = []
    for m in turns[:newest]:
        if m.role == "user":
            lines.append(f"The person: {m.content}")
        elif m.role == "assistant":
            calls = ", ".join(c.name for c in m.tool_calls or [])
            lines.append(f"You: {m.content}" + (f" (you called: {calls})" if calls else ""))
        else:
            for r in m.tool_results or []:
                lines.append(f"Result of {r.name}: {r.content[:2000]}")
    current = str(turns[newest].content or "")
    if not lines:
        return current
    return "Earlier in this conversation:\n\n" + "\n\n".join(lines) + "\n\nNow:\n\n" + current
