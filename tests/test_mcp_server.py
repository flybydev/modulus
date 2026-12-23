# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""modulus mcp: the session commands as an MCP server over stdio, for agents like Claude Code."""

import importlib
import io
import json


def _serve(*requests):
    server = importlib.import_module("modulus.cli.commands.mcp_server")
    out = io.StringIO()
    server.serve(io.StringIO("".join(json.dumps(r) + "\n" for r in requests)), out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_it_introduces_itself_and_lists_the_session_tools():
    replies = _serve({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}},
                     {"jsonrpc": "2.0", "method": "notifications/initialized"},
                     {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                     {"jsonrpc": "2.0", "id": 3, "method": "nope"})
    assert [r["id"] for r in replies] == [1, 2, 3]       # nothing for the notification
    assert replies[0]["result"]["serverInfo"]["name"] == "modulus"
    assert replies[0]["result"]["protocolVersion"] == "2025-06-18"
    names = {t["name"] for t in replies[1]["result"]["tools"]}
    assert names == {"modulus_start", "modulus_sessions", "modulus_events", "modulus_questions", "modulus_answer",
                     "modulus_send", "modulus_stop"}
    assert all(t["inputSchema"]["type"] == "object" for t in replies[1]["result"]["tools"])
    assert replies[2]["error"]["code"] == -32601


def test_a_tool_call_returns_the_commands_json(monkeypatch):
    attach = importlib.import_module("modulus.cli.commands.attach")
    monkeypatch.setattr(attach, "list_live_sessions", lambda: [{"session_id": "abc123", "pid": 1, "folder": "/x"}])
    replies = _serve({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                      "params": {"name": "modulus_sessions", "arguments": {}}},
                     {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                      "params": {"name": "modulus_stop", "arguments": {"session": "zzz"}}})
    listed = replies[0]["result"]
    assert not listed["isError"] and json.loads(listed["content"][0]["text"])[0]["session_id"] == "abc123"
    refused = replies[1]["result"]
    assert refused["isError"] and "zzz" in refused["content"][0]["text"]


def test_events_come_in_batches_without_the_streamed_text(monkeypatch):
    server = importlib.import_module("modulus.cli.commands.mcp_server")
    watcher = server.Watcher.__new__(server.Watcher)
    server.Watcher.setup(watcher)
    for msg in ({"type": "snapshot", "session_id": "abc123", "transcript": "x" * 1000},
                {"type": "event", "task": 1, "event": {"event": "delta", "text": "hel"}},
                {"type": "event", "task": 1, "event": {"event": "tool", "name": "run_command"}},
                {"type": "task_done", "task": 1, "status": "done", "result": "ok"}):
        watcher.add(msg)
    got = watcher.take(wait=0.1, limit=2)
    assert [m["type"] for m in got["events"]] == ["snapshot", "event"] and got["more"] == 1
    assert "transcript" not in got["events"][0]
    assert watcher.take(wait=0.1, limit=10)["events"][0]["type"] == "task_done"
