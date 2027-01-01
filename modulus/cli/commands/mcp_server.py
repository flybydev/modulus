# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
`modulus mcp`: the commands for supervising chat sessions (start, events, answer, send, stop) as an MCP server over
stdio, so an agent like Claude Code can hand work to Modulus and watch it as tool calls instead of shell commands.

Each tool runs the same function as its CLI command, with what it prints captured, so the answers match
`modulus start`, `modulus answer` and the rest. Events are the exception: a CLI `modulus events` streams until the
session ends, while a tool call has to return. So the server keeps a watcher per session that collects events
between calls, and `modulus_events` returns those that came since the last call (waiting a little for one when
there are none). Streamed text (`delta` events) is left out: it's the answer arriving word by word.
"""

import contextlib
import importlib
import io
import json
import sys
import threading
import time
from collections import deque
from typing import Any, TextIO

# The module (the package re-exports its function of the same name)
attach = importlib.import_module("modulus.cli.commands.attach")

PROTOCOL_VERSION = "2025-06-18"
# Events a watcher keeps when no one collects them; older ones are dropped
MAX_KEPT_EVENTS = 2000


def _session(description: str = "Session id or prefix (default: the only live session)") -> dict:
    return {"type": "string", "description": description}


TOOLS: list[dict[str, Any]] = [
    {"name": "modulus_start",
     "description": "Start a Modulus code agent chat in the background (no terminal) on a repository, with a task as "
                    "its first message. Returns its session_id. Then call modulus_events to follow it, "
                    "modulus_answer for its questions and approvals, and modulus_stop to end it.",
     "inputSchema": {"type": "object", "properties": {
         "task": {"type": "string", "description": "The first message: what to do"},
         "folder": {"type": "string", "description": "The repository to work in (an absolute path)"},
         "profile": {"type": "string", "description": "A [profile.<name>] from modulus.toml: which models to use"}},
         "required": ["folder"]}},
    {"name": "modulus_sessions",
     "description": "List the live Modulus chat sessions on this machine: session_id, folder, flow, tasks.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "modulus_events",
     "description": "The events of a session since the last call: progress (turns, tool calls), questions and "
                    "approvals with their ids, and task_done with each request's result and cost. Waits up to "
                    "`wait` seconds for one when there are none yet. The first call starts with a snapshot.",
     "inputSchema": {"type": "object", "properties": {
         "session": _session(),
         "wait": {"type": "number", "description": "Seconds to wait for an event (default 30, at most 300)"},
         "limit": {"type": "integer", "description": "The most events to return (default 100)"}}}},
    {"name": "modulus_questions",
     "description": "The questions and approvals a session is waiting on, with their ids and choices.",
     "inputSchema": {"type": "object", "properties": {"session": _session()}}},
    {"name": "modulus_answer",
     "description": "Answer one of a session's questions or approvals by its id: a choice's number, a choice, or "
                    "your own words. Read the question first; an approval runs the command it shows.",
     "inputSchema": {"type": "object", "properties": {
         "session": _session(), "question_id": {"type": "string"}, "answer": {"type": "string"}},
         "required": ["question_id", "answer"]}},
    {"name": "modulus_send",
     "description": "Send a session a message as the person's own (a follow-up request), or a chat command such as "
                    "/budget off or /cost. It never answers an open question.",
     "inputSchema": {"type": "object", "properties": {
         "session": _session(), "text": {"type": "string"},
         "task": {"type": "integer", "description": "The task's number (default: the one on screen)"}},
         "required": ["text"]}},
    {"name": "modulus_stop",
     "description": "End a session the way /quit does: running requests are paused (modulus --resume carries "
                    "them on).",
     "inputSchema": {"type": "object", "properties": {"session": _session()}}},
]


def _captured(fn, *args, **kwargs) -> tuple[int, Any]:
    """Run a CLI command function, returning its exit code and what it printed (JSON lines parsed)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = fn(*args, **kwargs) or 0
    values: list[Any] = []
    for line in out.getvalue().splitlines():
        if not line.strip():
            continue
        try:
            values.append(json.loads(line))
        except ValueError:
            values.append(line.strip())
    return code, values


class Watcher:
    """Collects one session's events between tool calls."""

    def __init__(self, session_id: str):
        self.setup()
        self.session_id = session_id
        from modulus.core.sessions.bus import AttachConnection
        self.conn = AttachConnection(session_id, interactive=False)
        self.add(dict(self.conn.snapshot, type="snapshot"))
        threading.Thread(target=self._read, daemon=True).start()

    def setup(self) -> None:
        self.events: deque = deque(maxlen=MAX_KEPT_EVENTS)
        self.arrived = threading.Condition()
        self.closed = False

    def _read(self) -> None:
        for msg in self.conn.messages():
            self.add(msg)
        with self.arrived:
            self.closed = True
            self.arrived.notify_all()

    def add(self, msg: dict) -> None:
        if msg.get("type") == "event" and (msg.get("event") or {}).get("event") == "delta":
            return
        from modulus.core.sessions.bus import TRANSCRIPT_KEYS
        msg = {k: v for k, v in msg.items() if k not in TRANSCRIPT_KEYS}
        with self.arrived:
            self.events.append(msg)
            self.arrived.notify_all()

    def take(self, wait: float, limit: int) -> dict:
        deadline = time.monotonic() + max(0.0, wait)
        with self.arrived:
            while not self.events and not self.closed and time.monotonic() < deadline:
                self.arrived.wait(deadline - time.monotonic())
            taken = [self.events.popleft() for _ in range(min(limit, len(self.events)))]
            return {"events": taken, "more": len(self.events), "ended": self.closed and not self.events}


_watchers: dict[str, Watcher] = {}


def _events(session: str | None, wait: float, limit: int) -> tuple[bool, Any]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        entry, _ = attach._pick_live_session(session)
    if entry is None:
        return True, out.getvalue().strip()
    sid = str(entry["session_id"])
    watcher = _watchers.get(sid)
    if watcher is None or watcher.closed:
        try:
            watcher = _watchers[sid] = Watcher(sid)
        except OSError as exc:
            return True, f"could not attach to {sid}: {exc}"
    return False, dict(watcher.take(min(float(wait), 300.0), max(1, int(limit))), session_id=sid)


def call_tool(name: str, args: dict) -> tuple[bool, Any]:
    """Run a tool: (is_error, value to return as JSON text)."""
    session = args.get("session") or None
    if name == "modulus_events":
        return _events(session, float(args.get("wait", 30)), int(args.get("limit", 100)))
    if name == "modulus_start":
        code, values = _captured(attach.start, args.get("task") or None, folder=args.get("folder"),
                                 profile=args.get("profile") or None)
    elif name == "modulus_sessions":
        code, values = _captured(attach.events, list_only=True)
        return bool(code), values
    elif name == "modulus_questions":
        code, values = _captured(attach.answer_question, session)
        return bool(code), values
    elif name == "modulus_answer":
        code, values = _captured(attach.answer_question, session, str(args.get("question_id") or ""),
                                 str(args.get("answer") or ""))
    elif name == "modulus_send":
        code, values = _captured(attach.send, session, str(args.get("text") or ""), task=args.get("task"))
    elif name == "modulus_stop":
        code, values = _captured(attach.stop, session)
    else:
        return True, f"unknown tool {name!r}"
    value = values[0] if len(values) == 1 else values
    return bool(code), value


def _reply(request: dict) -> dict | None:
    method, rid = request.get("method"), request.get("id")
    if rid is None:
        return None     # a notification
    params = request.get("params") or {}
    if method == "initialize":
        from modulus.core.version import modulus_version
        result: Any = {"protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                       "capabilities": {"tools": {}},
                       "serverInfo": {"name": "modulus", "version": modulus_version() or "unknown"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        try:
            is_error, value = call_tool(str(params.get("name")), params.get("arguments") or {})
        except Exception as exc:     # a tool's failure is the caller's to read, not the end of the server
            is_error, value = True, f"{type(exc).__name__}: {exc}"
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        result = {"content": [{"type": "text", "text": text}], "isError": is_error}
    else:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def serve(stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
    """Answer MCP requests, one JSON object per line, until stdin ends."""
    # New names: assigning sys.stdin (typed partly Any) back to the Optional parameters keeps them Optional
    reader: TextIO = stdin or sys.stdin
    writer: TextIO = stdout or sys.stdout
    for line in reader:
        if not line.strip():
            continue
        try:
            request = json.loads(line)
        except ValueError:
            reply: dict | None = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = _reply(request) if isinstance(request, dict) else None
        if reply is not None:
            writer.write(json.dumps(reply) + "\n")
            writer.flush()
