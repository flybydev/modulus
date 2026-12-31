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

Usage comes from Claude Code's stream. A call's content arrives in several events with the same usage, also after some
of its tool calls were already returned, so it is counted once by message id for the whole request (_Request.count).
Their output tokens are only a placeholder from the start of the call: the result event has the real number for the
request, and its last reply gets what was missing (_Request.settle). Signed in with a claude.ai subscription, calls
cost nothing here; billed to an API key, they cost the model's price (see ClaudeCodeLLM.price). A refused sign-in (an
expired login, an invalid key) is raised as ClaudeCodeSignInError, which the agent loop treats like any provider's
refused credentials: it asks the person to run `claude /login` and retry, or waits while unattended.

With someone watching, Claude Code is asked for its partial messages too (`--include-partial-messages`), so text shows
as it's written: `stream_event` lines carry the API's own streaming events, and each finished block still follows whole,
as an `assistant` event. Only the part of it that wasn't shown yet is passed on (see _Request.unseen), so a Claude Code
that sends no partial messages shows each block when it's done, and one that doesn't know the flag runs without it.

Claude Code keeps each request's session on disk, and every reply names it (Message.raw). A later request whose
messages hold such a reply from the same model resumes that session and sends only what came after it, so the model
still has every tool result it saw. It resumes into a copy (`--fork-session`): the session a reply names never grows
past that reply, so /undo, a retry, or two requests that carry on from the same reply don't see each other's work.
Without a session to resume, earlier turns go in as a transcript at the start of the request: Claude Code can't be
given an assistant's earlier tool calls.

Claude Code shortens that session itself. An agent's compact_at says when (compact_limit), unless the person set it for
Claude Code themselves; its stream says when it did (LLMResponse.compacted).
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
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from modulus.core.resources.llm.llm import LLM, ToolSpec, caller_thread
from modulus.core.resources.llm.messages import Image, LLMResponse, Message, ToolCall, ToolResult, split_system
from modulus.core.resources.provider.claude_code_provider import ClaudeCodeProvider

MCP_NAME = "modulus"
# Names this adapter's replies in Message.raw
PROVIDER = "claude_code"
# How much of each tool result a transcript keeps (characters)
TRANSCRIPT_RESULT_CHARS = 2000
# How long a tool may run before Claude Code gives up on it (milliseconds): the agent loop has its own limits
TOOL_TIMEOUT_MS = 24 * 3600 * 1000
# After a tool call arrives, how long to wait for others Claude Code calls alongside it (seconds)
GATHER = 0.3
# A request is ended when the thread whose agent made it has finished (the agent stopped between calls: Ctrl+C,
# a budget, an error), or after this long without a call either way (seconds); checked every REAP_EVERY seconds
IDLE_LIMIT = 6 * 3600
REAP_EVERY = 30
# The init event's apiKeySource when no API key is used: the login pays
NO_KEY = ("none", "oauth")
FREE = {"input": 0.0, "output": 0.0, "cached_input": 0.0, "cache_write": 0.0}
# Claude Code saves a tool result longer than about 50,000 characters to a file and shows the model only its start,
# expecting it to read the file with its own tools, which are turned off here: the model then calls the tool again,
# and again. Longer results keep their start and end, and say how to get the rest (measured 2026-12-25: 45 KB came
# inline, 50 KB was saved)
MAX_RESULT_CHARS = 40_000
PARTIAL = "--include-partial-messages"
# How Claude Code refuses an option it doesn't know, before it reads the prompt
NO_PARTIAL = re.compile(rf"unknown option\W+{PARTIAL}")
# When Claude Code shortens its session: at this many tokens under the window it's given (its docs: about 367k for 400k,
# 967k for 1M). It caps the window at the model's context
WINDOW = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
WINDOW_MARGIN = 33_000
# The least it's told: shortening earlier costs more than it saves, because reading from the cache is cheap, and the lower
# compact_at of many agents was chosen for providers that don't shorten by themselves
MIN_COMPACT_AT = 200_000
# The person's own ways to set that, which win
OWN_WINDOW_ENV = (WINDOW, "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", "DISABLE_AUTO_COMPACT", "DISABLE_COMPACT")
OWN_WINDOW_ARGS = ("--autocompact", "--settings", "--setting-sources")
# How long what Claude Code sends stays in the prompt cache. On a subscription it's an hour, which costs 2x the input price
# to write instead of 1.25x: too much for an agent that's done in minutes and never carries on (the llm's cache_ttl)
CACHE_TTL = "CLAUDE_CODE_PROMPT_CACHE_TTL"
CACHE_TTLS = ("5m", "1h")
# The person's own ways to set that, which win
OWN_TTL_ENV = (CACHE_TTL, "ENABLE_PROMPT_CACHING_1H", "FORCE_PROMPT_CACHING_5M")
USAGE = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
SIGN_IN = re.compile(r"/login|invalid api key|oauth token|authentication_error|not logged in|"
                     r"credentials? (?:have |has )?expired|please log ?in", re.IGNORECASE)


class ClaudeCodeSignInError(RuntimeError):
    """Claude Code's sign-in was refused or expired: `claude /login` fixes it."""
    status_code = 401


class _ResumeFailed(RuntimeError):
    """Claude Code stopped before the model wrote anything: it doesn't know the session it was to resume (any more)."""


class _PartialRefused(RuntimeError):
    """This Claude Code is too old for PARTIAL, and stopped at once."""


# The `claude` programs that refused PARTIAL, for every agent in this process
_without_partial: set[str] = set()
# Sessions shortened in a request that ended before a reply could say so (the person steered, it was stopped), with the
# tokens they had: said by the first reply of a request that resumes one
_unreported: dict[str, int] = {}


class _Request:
    """One `claude -p` run: its process, the tools it may call, and the calls waiting for their results."""

    def __init__(self, token: str, tools: list[ToolSpec]):
        self.token = token
        self.tools = {t.name: t for t in tools}
        self.process: subprocess.Popen | None = None
        self.calls: queue.Queue = queue.Queue()            # (call id, name, arguments) Claude Code made
        self.waiting: dict[str, tuple[threading.Event, list]] = {}   # call id -> (answered, [text, is_error])
        self.events: queue.Queue = queue.Queue()           # Claude Code's stream-json events, then None at its end
        self.usage: dict[str, int] | None = None           # the usage since the last reply, None when none came
        self.counted: dict[str, dict[str, int]] = {}       # API message id -> its usage counted so far
        self.text: list[str] = []
        self.thinking: list[str] = []
        self.compacted: int | None = None     # the tokens its session had when it was shortened since the last reply
        self.partial_id: str | None = None    # the message whose text is streaming in
        self.partial: list[str] = []          # its text blocks shown so far that haven't come whole yet
        self.messages: set[str] = set()       # the ids of the model's messages seen so far
        self.uses = self.returned = 0         # the tool calls seen in them, and those returned to the agent loop
        self.before: set[str] | None = set()  # the messages there were at the last results, None when that's not sure
        self.model: str | None = None
        self.session: str | None = None    # Claude Code's session id, as its stream names it
        self.resumed: str | None = None    # the earlier request's session it carries on from
        self.stderr: list[str] = []
        self.touched = time.monotonic()
        self.owner = caller_thread()
        self.lock = threading.Lock()
        self.closed = False
        self.workdir = tempfile.mkdtemp(prefix="modulus-claude-code-")

    def stream(self, event: dict[str, Any]) -> str:
        """The new text in one of the API's streaming events, kept to compare with the whole block (unseen)."""
        kind = event.get("type")
        message, block, delta = (part if isinstance(part := event.get(key), dict) else {}
                                 for key in ("message", "content_block", "delta"))
        if kind == "message_start":
            self.partial_id, self.partial = message.get("id"), []
            self.messages.update(filter(None, [self.partial_id]))
            # The model has begun: from here on the request isn't started over (see _ResumeFailed)
            self.model = message.get("model") or self.model
        elif kind == "content_block_start" and block.get("type") == "text":
            self.partial.append("")
        elif kind == "content_block_delta" and delta.get("type") == "text_delta":
            text = str(delta.get("text") or "")
            if not self.partial:
                self.partial.append("")
            self.partial[-1] += text
            return text
        return ""

    def unseen(self, message_id: str | None, text: str) -> str:
        """What of a finished text block hasn't been shown: all of it when none of it came as partial messages."""
        if self.partial_id and message_id and self.partial_id != message_id:
            return text
        # A block may come without its outer whitespace, and one with nothing in it doesn't come at all
        same = next((s for s in self.partial if s.strip() and s.strip() == text.strip()), None)
        shown = same or max((s for s in self.partial if text.startswith(s)), key=len, default="")
        if shown:
            self.partial.remove(shown)
        return "" if same else text[len(shown):]

    def count(self, message_id: str, usage: dict[str, Any]) -> None:
        """Add what a message's usage has beyond what was counted for it: its events repeat it, or raise it."""
        self.usage = self.usage or dict.fromkeys(USAGE, 0)
        counted = self.counted.setdefault(message_id, dict.fromkeys(USAGE, 0))
        for key in USAGE:
            more = max(0, int(usage.get(key) or 0) - counted[key])
            counted[key] += more
            self.usage[key] += more

    def settle(self, usage: Any) -> None:
        """Add the output tokens the result event's usage has beyond those counted; its input was counted already."""
        if not self.counted or not isinstance(usage, dict):
            return
        self.usage = self.usage or dict.fromkeys(USAGE, 0)
        counted = sum(c["output_tokens"] for c in self.counted.values())
        self.usage["output_tokens"] += max(0, int(usage.get("output_tokens") or 0) - counted)

    def hold(self, call_id: str) -> tuple[threading.Event, list] | None:
        """Register a tool call waiting for its result; None once the request has ended."""
        with self.lock:
            if self.closed:
                return None
            self.waiting[call_id] = (threading.Event(), [])
            return self.waiting[call_id]

    def answer(self, call_id: str, text: str, is_error: bool, images: list[Image] | None = None) -> None:
        with self.lock:
            held = self.waiting.get(call_id)
        if held is not None:
            held[1][:] = [text, is_error, list(images or [])]
            held[0].set()

    def holds(self, call_ids: list[str]) -> bool:
        with self.lock:
            return any(i in self.waiting for i in call_ids)

    def end(self) -> None:
        """Stop Claude Code, answer its held tool calls so their threads finish, and remove the temporary folder."""
        with self.lock:
            self.closed = True
            held = list(self.waiting.values())
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
        if self.process is not None:
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        for answered, box in held:
            box[:] = ["The request ended before the tool ran.", True]
            answered.set()
        shutil.rmtree(self.workdir, ignore_errors=True)


class _HTTPServer(ThreadingHTTPServer):
    # Claude Code can make many tool calls at once, a connection each: past the default of 5 waiting, some are late or lost
    request_queue_size = 128
    daemon_threads = True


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
                request = server.get(token)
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

        self.http = _HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.port = self.http.server_address[1]
        threading.Thread(target=self._reap, daemon=True).start()

    def add(self, request: _Request) -> None:
        with self.lock:
            self.requests[request.token] = request

    def get(self, token: str) -> _Request | None:
        with self.lock:
            return self.requests.get(token)

    def holding(self, call_ids: list[str]) -> _Request | None:
        """The request a tool call result belongs to, by the ids of the calls it holds."""
        with self.lock:
            requests = list(self.requests.values())
        return next((r for r in requests if r.holds(call_ids)), None)

    def finish(self, request: _Request) -> None:
        with self.lock:
            self.requests.pop(request.token, None)
        request.end()

    def _reap(self) -> None:
        """End requests whose agent is gone (its thread finished) or that have sat idle for IDLE_LIMIT."""
        while True:
            time.sleep(REAP_EVERY)
            self.reap_once()

    def reap_once(self) -> None:
        with self.lock:
            requests = list(self.requests.values())
        for request in requests:
            if not request.owner.is_alive() or time.monotonic() - request.touched > IDLE_LIMIT:
                self.finish(request)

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
            held = request.hold(call_id)
            if held is None:
                return {"result": {"content": [{"type": "text", "text": "The request has ended."}], "isError": True}}
            answered, box = held
            request.calls.put((call_id, name, params.get("arguments") or {}))
            answered.wait()
            with request.lock:
                request.waiting.pop(call_id, None)
            text, is_error, images = (box + ["", False, []])[:3] if box else ("", False, [])
            # A tool's images (read_file of a screenshot) go to the model with its text, as MCP image content
            content = [{"type": "text", "text": _fit(str(text))}] + [
                {"type": "image", "data": i.base64(), "mimeType": i.media_type} for i in images]
            return {"result": {"content": content, "isError": bool(is_error)}}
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
    # Claude Code holds the conversation in its own session, and compacts it itself
    manages_context = True
    tools_fixed_per_request = True

    def __init__(self, provider: ClaudeCodeProvider, model: str, params: dict | None = None):
        self.provider = provider
        self.model = model
        self.params = params or {}
        self._price: dict[str, float] | None = None
        # Whether Claude Code said, as its last request started, that an API key pays
        self._key_pays = False

    @property
    def price(self) -> dict[str, float] | None:  # type: ignore[override]
        """Zero while a claude.ai subscription pays, else the price build_llms set. May run `claude auth status` once."""
        return FREE if not self._key_pays and self.provider.subscription() else self._price

    @price.setter
    def price(self, price: dict[str, float] | None) -> None:
        self._price = price

    @property
    def subscription(self) -> bool:  # type: ignore[override]
        return not self._key_pays and self.provider.known_subscription()

    def get_model(self) -> str:
        return self.model

    def accepts_images(self) -> bool:
        return True

    def takes_whole(self, results: list[ToolResult]) -> bool:
        """Whether the process that made these calls still waits for them. One that takes over gets the results cut."""
        request = _the_server().holding([r.tool_call_id for r in results])
        if request is None:
            return False
        request.touched = time.monotonic()      # it isn't ended for having been idle before they're sent
        return True

    def compact_limit(self, compact_at: int | None) -> int | None:
        """
        The tokens at which Claude Code is told to shorten its session for an agent's `compact_at`; None when that's
        left to Claude Code: without one (or 0), or when the person set it for Claude Code themselves.
        """
        args = [str(a).split("=", 1)[0] for a in self.params.get("extra_args") or []]
        if not compact_at or any(os.environ.get(name) for name in OWN_WINDOW_ENV) \
                or any(a in OWN_WINDOW_ARGS for a in args) or str(self.params.get("setting_sources") or "").strip():
            return None
        return max(compact_at, MIN_COMPACT_AT)

    def chat(self, messages: list[Message], system: str | None = None, tools: list[ToolSpec] | None = None,
             on_delta: Callable[[str, str], None] | None = None, timeout: float | None = None,
             cancel: threading.Event | None = None, compact_at: int | None = None) -> LLMResponse:
        server = _the_server()
        last = messages[-1] if messages else None
        pending = [r.tool_call_id for r in (last.tool_results or [])] if last is not None and last.role == "tool" else []
        request = server.holding(pending) if pending else None
        if request is not None and last is not None:
            request.touched = time.monotonic()
            request.owner = caller_thread()
            # The events can be behind the calls: a message that comes to light later may be older than these results
            request.before = set(request.messages) if request.uses >= request.returned else None
            for result in last.tool_results or []:
                request.answer(result.tool_call_id, result.content, result.is_error, result.images)
        else:
            session, since = _resumable(messages, self.model)
            # The person's message came in with the tool results: the request that waits for them is replaced
            replaced = server.holding([r.tool_call_id for m in since for r in m.tool_results or []])
            if replaced is not None:
                server.finish(replaced)

            def start(session: str | None) -> _Request:
                return self._start(server, _since(since) if session else _prompt(messages), system, tools or [], session,
                                   _new_images(since, every=True) if session else _new_images(messages),
                                   partial=on_delta is not None, compact_at=compact_at)
            request = start(session)
            # Each can happen once, and only before the model wrote anything
            for _ in range(2):
                try:
                    return self._next(server, request, on_delta, timeout, cancel)
                except _PartialRefused:
                    _without_partial.add(self.provider.program())
                except _ResumeFailed:
                    session = None
                except BaseException:
                    server.finish(request)
                    raise
                server.finish(request)
                request = start(session)
        try:
            return self._next(server, request, on_delta, timeout, cancel)
        except BaseException:
            # Failed, stopped or timed out: nothing will call back for this request
            if request.compacted is not None and request.session:
                _unreported[request.session] = request.compacted
            server.finish(request)
            raise

    def _start(self, server: _Server, prompt: str, system: str | None, tools: list[ToolSpec],
               session: str | None = None, images: list[Image] | None = None, partial: bool = False,
               compact_at: int | None = None) -> _Request:
        """
        Run Claude Code on `prompt` and the person's `images`, carrying on from `session` when there is one, with
        its text as it's written when `partial`, shortening its session at `compact_at` (see compact_limit).
        """
        request = _Request(secrets.token_hex(12), tools)
        server.add(request)
        try:
            self._launch(server, request, prompt, system, session, images or [], partial, compact_at)
        except BaseException:
            server.finish(request)
            raise
        return request

    def _launch(self, server: _Server, request: _Request, prompt: str, system: str | None,
                session: str | None, images: list[Image], partial: bool, compact_at: int | None) -> None:
        # Claude Code gives up on a call after 5 minutes without output, and one waiting for the person or for a lock
        # another session holds can well take longer. Its error message says to set the server's own timeout for that
        # (not confirmed against a real Claude Code yet)
        config = {"mcpServers": {MCP_NAME: {"type": "http", "url": server.url(request.token),
                                            "timeout": TOOL_TIMEOUT_MS}}}
        config_path = os.path.join(request.workdir, "mcp.json")
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(config, f)
        program = self.provider.program()
        args = [program, "-p", "--output-format", "stream-json", "--verbose",
                "--model", self.model, "--tools", "", "--mcp-config", config_path, "--strict-mcp-config",
                "--allowedTools", f"mcp__{MCP_NAME}",
                "--setting-sources", str(self.params.get("setting_sources", "")),
                *[str(a) for a in self.params.get("extra_args") or []]]
        if partial and program not in _without_partial:
            args.append(PARTIAL)
        if session:
            request.resumed = session
            request.compacted = _unreported.get(session)
            args += ["--resume", session, "--fork-session"]
        else:
            request.session = str(uuid.uuid4())
            args += ["--session-id", request.session]
        # Only the part of the system prompt that stays the same goes in as Claude Code's system prompt: it comes
        # first in every request, so a part that changes (the workspace's state, the date) would make the whole
        # request miss the prompt cache, the resumed session's history included. The changing part goes with the
        # new message instead, which is sent uncached anyway
        static, dynamic = split_system(system)
        if static:
            args += ["--system-prompt", static]
        if dynamic.strip():
            prompt = f"{dynamic.strip()}\n\n{prompt}"
        if self.params.get("effort"):
            args += ["--effort", str(self.params["effort"])]
        if images:
            # Images go as content blocks of a message in Claude Code's stream-json input: plain text can't carry them
            args += ["--input-format", "stream-json"]
            content = [{"type": "image", "source": {"type": "base64", "media_type": i.media_type, "data": i.base64()}}
                       for i in images] + [{"type": "text", "text": prompt}]
            prompt = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
        env = {**os.environ, "MCP_TOOL_TIMEOUT": str(TOOL_TIMEOUT_MS)}
        ttl = self.params.get("cache_ttl")
        if ttl in CACHE_TTLS and not any(os.environ.get(name) for name in OWN_TTL_ENV):
            env[CACHE_TTL] = ttl
        limit = self.compact_limit(compact_at)
        if limit is not None:
            env[WINDOW] = str(limit + WINDOW_MARGIN)
        request.process = subprocess.Popen(args, cwd=_session_folder(self.model), env=env, stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        assert request.process.stdin is not None
        try:
            request.process.stdin.write(prompt)
            request.process.stdin.close()
        except BrokenPipeError:
            pass    # it stopped before reading: _drain says why, from its output
        threading.Thread(target=_read_events, args=(request,), daemon=True).start()

    def _next(self, server: _Server, request: _Request, on_delta, timeout: float | None,
              cancel: threading.Event | None) -> LLMResponse:
        """Wait for Claude Code's next tool calls (returned to the loop) or its answer (which ends the request)."""
        deadline = None if timeout is None else time.monotonic() + timeout
        calls: list[ToolCall] = []
        while True:
            if cancel is not None and cancel.is_set():
                raise RuntimeError("stopped")
            if deadline is not None and time.monotonic() > deadline:
                raise TimeoutError(f"Claude Code didn't answer within {timeout:g}s")
            try:
                call_id, name, arguments = request.calls.get(timeout=0.05)
                calls.append(ToolCall(call_id, name, arguments if isinstance(arguments, dict) else None))
                gather_until = time.monotonic() + GATHER
                while True:
                    try:
                        # Those that are there already come along, however late this thread gets to look
                        call_id, name, arguments = request.calls.get(timeout=max(0, gather_until - time.monotonic()))
                    except queue.Empty:
                        break
                    calls.append(ToolCall(call_id, name, arguments if isinstance(arguments, dict) else None))
                self._drain(request, on_delta)
                return self._response(request, calls, "tool_use")
            except queue.Empty:
                pass
            done = self._drain(request, on_delta)
            if done is not None:
                server.finish(request)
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
                if request.model is None and NO_PARTIAL.search(problem):
                    raise _PartialRefused(problem[:300])
                if request.resumed and request.model is None:
                    raise _ResumeFailed(problem[:300])
                raise RuntimeError(f"Claude Code stopped without an answer (exit code {code}): "
                                   f"{_ends(problem) or 'no output'}")
            kind = event.get("type")
            if kind == "system" and event.get("subtype") == "init":
                request.session = event.get("session_id") or request.session
                self._key_pays = str(event.get("apiKeySource") or "none") not in NO_KEY
            elif kind == "system" and event.get("subtype") == "compact_boundary":
                about = event.get("compact_metadata")
                before = about.get("pre_tokens") if isinstance(about, dict) else None
                request.compacted = before if isinstance(before, int) else 0
            elif kind == "rate_limit_event":
                self.provider.note_rate_limit(event.get("rate_limit_info"))
            elif kind == "stream_event":
                text = request.stream(event["event"]) if isinstance(event.get("event"), dict) else ""
                if text and on_delta is not None:
                    on_delta("text", text)
            elif kind == "assistant":
                message = event.get("message") or {}
                request.model = message.get("model") or request.model
                request.messages.update(filter(None, [message.get("id")]))
                request.uses += sum(block.get("type") == "tool_use" for block in message.get("content") or [])
                if message.get("id") and isinstance(message.get("usage"), dict):
                    request.count(message["id"], message["usage"])
                for block in message.get("content") or []:
                    if block.get("type") == "text" and block.get("text"):
                        request.text.append(block["text"])
                        text = request.unseen(message.get("id"), block["text"])
                        if text and on_delta is not None:
                            on_delta("text", text)
                    elif block.get("type") == "thinking" and block.get("thinking"):
                        request.thinking.append(block["thinking"])
                if event.get("error") and SIGN_IN.search(json.dumps(message)):
                    raise ClaudeCodeSignInError(f"Claude Code's sign-in was refused: {_text_of(message)[:300]}")
            elif kind == "result":
                answer = str(event.get("result") or "")
                if event.get("is_error") or str(event.get("subtype") or "success") != "success":
                    if SIGN_IN.search(answer):
                        raise ClaudeCodeSignInError(f"Claude Code's sign-in was refused: {answer[:300]}")
                    if request.resumed and request.model is None:
                        raise _ResumeFailed(answer[:300])
                    raise RuntimeError(f"Claude Code failed ({event.get('subtype')}): {answer[:300] or 'no answer'}")
                request.session = event.get("session_id") or request.session
                request.text = [answer] if answer else request.text[-1:]
                request.settle(event.get("usage"))
                return self._response(request, [], "end_turn")

    def _response(self, request: _Request, calls: list[ToolCall], stop: str) -> LLMResponse:
        usage = request.usage
        request.returned += len(calls)
        # A call can be from a message whose earlier calls were answered already: the model wrote it before those results
        replied = stop != "tool_use" or (request.before is not None and bool(request.messages - request.before))
        read, written = (usage["cache_read_input_tokens"], usage["cache_creation_input_tokens"]) if usage else (None, None)
        response = LLMResponse(text="\n\n".join(request.text) if stop == "tool_use" else (request.text or [""])[-1],
                               tool_calls=calls, stop_reason=stop, thinking="\n\n".join(request.thinking),
                               input_tokens=sum(usage[key] for key in USAGE[:3]) if usage else None,
                               output_tokens=usage["output_tokens"] if usage else None,
                               cached_input_tokens=read, cache_write_tokens=written,
                               model=request.model, compacted=request.compacted, replied=replied,
                               raw={"provider": PROVIDER, "session": request.session, "model": self.model}
                               if request.session else None)
        request.usage, request.text, request.thinking, request.compacted = None, [], [], None
        if request.resumed:
            _unreported.pop(request.resumed, None)
        return response


def _read_events(request: _Request) -> None:
    process = request.process
    assert process is not None and process.stdout is not None and process.stderr is not None
    stderr = process.stderr
    reader = threading.Thread(target=lambda: request.stderr.extend(stderr), daemon=True)
    reader.start()
    for line in process.stdout:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            request.events.put(event)
    # All of stderr first: an early exit's reason (a refused sign-in) is read from it
    reader.join(timeout=10)
    request.events.put(None)


# These two shorten by themselves: an LLM adapter doesn't import core/text.py (see test_import_boundaries)
def _ends(problem: str) -> str:
    """What a long error output starts and ends with: a traceback names its exception last."""
    return problem if len(problem) <= 900 else f"{problem[:300]}\n[...]\n{problem[-600:]}"


def _fit(text: str) -> str:
    """A tool result short enough for Claude Code to show the model whole: the start and the end of a longer one."""
    if len(text) <= MAX_RESULT_CHARS:
        return text
    keep = MAX_RESULT_CHARS // 2
    cut = len(text) - 2 * keep
    return (f"{text[:keep]}\n\n[... {cut} characters cut from the middle: the result is longer than can be shown at once. "
            f"Don't call the tool again the same way; ask for less (read_file with offset and limit, a narrower "
            f"search or path)]\n\n{text[-keep:]}")


def _text_of(message: dict[str, Any]) -> str:
    return " ".join(str(b.get("text") or "") for b in message.get("content") or [] if isinstance(b, dict))


def _session_folder(model: str) -> str:
    """Where Claude Code runs for `model`, the same every time: it finds a session by the folder it ran in."""
    user = f"-{os.getuid()}" if hasattr(os, "getuid") else ""
    folder = os.path.join(tempfile.gettempdir(), f"modulus-claude-code{user}", re.sub(r"[^A-Za-z0-9_-]", "-", model))
    os.makedirs(os.path.dirname(folder), mode=0o700, exist_ok=True)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    return folder


def _new_images(messages: list[Message], every: bool = False) -> list[Image]:
    """
    The images the person attached that go with this request: those of the newest message, or with `every`, of each
    message given (what a resumed session hasn't seen). Earlier ones in a transcript are left out.
    """
    users = [m for m in messages if m.role == "user"]
    return [i for m in (users if every else users[-1:]) for i in (m.images or [])]


def _resumable(messages: list[Message], model: str) -> tuple[str | None, list[Message]]:
    """The latest session of `model` that a reply in `messages` names, with the messages after it; else None and all."""
    for i in range(len(messages) - 1, -1, -1):
        raw = messages[i].raw if messages[i].role == "assistant" else None
        if raw and raw.get("provider") == PROVIDER and raw.get("model") == model and raw.get("session"):
            return str(raw["session"]), messages[i + 1:]
    return None, messages


def _since(messages: list[Message]) -> str:
    """What a resumed session hasn't seen: the newest message, after any tool results and turns before it."""
    if messages and messages[-1].role == "user":
        earlier, current = messages[:-1], messages[-1].content
    else:
        earlier, current = messages, "Carry on."
    if not earlier:
        return current
    return "Since your last message here:\n\n" + "\n\n".join(_transcript(earlier)) + "\n\nNow:\n\n" + current


def _prompt(messages: list[Message]) -> str:
    """The request for Claude Code: the conversation so far as a transcript, then the newest message."""
    turns = [m for m in messages if m.role in ("user", "assistant", "tool")]
    newest = next((i for i in range(len(turns) - 1, -1, -1) if turns[i].role == "user"), None)
    if newest is None:
        return ""
    lines = _transcript(turns[:newest])
    current = str(turns[newest].content or "")
    if not lines:
        return current
    return "Earlier in this conversation:\n\n" + "\n\n".join(lines) + "\n\nNow:\n\n" + current


def _transcript(messages: list[Message]) -> list[str]:
    lines = []
    for m in messages:
        if m.role == "user":
            lines.append(f"The person: {m.content}")
        elif m.role == "assistant":
            calls = ", ".join(c.name for c in m.tool_calls or [])
            lines.append(f"You: {m.content}" + (f" (you called: {calls})" if calls else ""))
        else:
            for r in m.tool_results or []:
                lines.append(f"Result of {r.name}: {r.content[:TRANSCRIPT_RESULT_CHARS]}")
    return lines
